"""从 PC 热更新资源生成家园配方、无损物品图标和预计算建筑模板。"""

from __future__ import annotations

import argparse
import csv
import json
import re
import sys
import tempfile
from collections import Counter, defaultdict
from contextlib import contextmanager
from pathlib import Path

import cv2
import numpy as np

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.data.home_buildings import HOME_DIR, ITEM_DIR
from src.data.home_recipe_ids import RECIPE_IDS
from src.image.home_buildings import compile_building_template, decode_building_template
from tools.game_assets import TableArchive, configure_unitypy, decode_texture2d
from tools.game_cdn import GameResources, add_cdn_arguments

DEFAULT_OUTPUT = HOME_DIR
ITEMS = ITEM_DIR.relative_to(HOME_DIR)
SUPPORTED_RECIPE_IDS = frozenset(RECIPE_IDS.values())
ICON_DIRECTORY = "UI/Icon/Item/"
BUILDING_DIRECTORY = "UI/Icon/HomeBuilding/"
ANIMATION_DIRECTORY = "UI/Texture/FrameTexture/"
ICON_SIZE = 252


def _parts(value):
    return [tuple(map(int, part.split("#"))) for part in str(value).split("|") if part]


def _ids(value):
    return [int(part) for part in str(value).split("|") if part]


class RecipeCatalog:
    """Resolve IDs using the game's reward, material, production and localization tables."""

    def __init__(self, archive: TableArchive, lang: str):
        self.archive = archive
        self.lang = lang
        self.reward_tables = {r["id"]: r["tableName"] for r in self.rows("reward_type")}
        self.indexes = {}
        self.buildings = {}
        groups = {r["groupId"]: r["type"] for r in self.rows("home_building_group")}
        tabs = {r["id"]: r["homeManageTab"] for r in self.rows("home_building_type")}
        for row in self.rows("home_building"):
            building = {"name": self.name("home_building", row["id"])}
            self.buildings[row["id"]] = building
            # Keep every ID, but only managed buildings have cards to recognise.
            if not tabs[groups[row["groupId"]]]:
                continue
            if not row["buildingPixelIcon"]:
                raise ValueError(f"缺少管理页建筑图标 {row['id']}")
            building["icon"] = row["buildingPixelIcon"]
            if row["frameTexture"]:
                source = self.row("frame_texture", row["frameTexture"])
                building["animation"] = {
                    "image": source["frameImage"],
                    "columns": source["column"],
                    "rows": source["row"],
                    "frames": source["frameNum"],
                }
        # Several mines reuse both the idle icon and the entire work cycle.
        # The first entry of their collection preview identifies the ore even
        # when the floating reward shows a secondary drop.
        appearances = Counter(b["icon"] for b in self.buildings.values() if "icon" in b)
        for row in self.rows("home_building_homecollection"):
            building = self.buildings[row["id"]]
            plan_id = int(row["planID"])
            building["collection_plan"] = plan_id
            if "icon" in building and appearances[building["icon"]] > 1:
                plan = self.row("home_building_collectionplan", plan_id)
                first = self.row("products_collection", _ids(plan["products"])[0])
                (item,) = self.items(first["dropShow"])
                building["preview_icon"] = self.row(self.reward_tables[item["type"]], item["id"])["icon"]
        self.production_groups = defaultdict(list)
        for row in self.rows("home_building_production"):
            building = self.buildings[row["id"]]
            building.update(
                production_group=row["groupId"],
                production_type=row["type"],
                list_type=row["productListype"],
                tabs=_ids(row["tab"]),
            )
            # Zero is the placeholder group, also used by the non-production hatchery.
            if row["groupId"]:
                self.production_groups[row["groupId"]].append({"id": row["id"], "name": building["name"]})
        self.choices = defaultdict(list)
        for row in self.rows("products_material_group"):
            (entry,) = self.items(row["material"])
            self.choices[row["materialGroupId"]].append(entry)
        self.food_groups = {r["id"]: _parts(r["includeItems"]) for r in self.rows("food_material_group")}
        self.quality = {}
        for row in self.rows("products_multi_quality"):
            for grade, product_id in _parts(row["productId"]):
                if product_id in self.quality:
                    raise ValueError(f"重复品质配方 {product_id}")
                self.quality[product_id] = (row, grade)
        self.drops = defaultdict(list)
        for row in self.rows("drop"):
            self.drops[row["dropId"]].append(row)

    def rows(self, table):
        return self.archive.get_table(table).rows

    def row(self, table, ident):
        if table not in self.indexes:
            self.indexes[table] = {r["id"]: r for r in self.rows(table)}
        return self.indexes[table][ident]

    def name(self, table, ident):
        row = self.row(table, ident)
        value = self.archive.get_localized_field(
            self.archive.get_table(table), self.archive.get_lang_map(table, self.lang), row, "name"
        )
        if not value:
            raise ValueError(f"缺少名称 {table}/{ident} ({self.lang})")
        return value

    def item(self, kind, ident, count):
        table = self.reward_tables[kind]
        if table == "accessory_customed":
            name = self.name("accessory", self.row(table, ident)["accessoryId"])
        else:
            name = self.name(table, ident)
        return {"type": kind, "id": ident, "name": name, "count": count}

    def items(self, encoded):
        return [self.item(*part) for part in _parts(encoded)]

    def ingredients(self, row, quality=None):
        ingredients = self.items(row["material"])
        for group in _ids(row["materialSelect"]):
            if not self.choices[group]:
                raise ValueError(f"找不到可选原料组 {group}")
            ingredients.append({"material_group": group, "options": self.choices[group]})
        if quality:
            for field in ("calculateNeedMaterial", "uncalculateNeedMaterial"):
                for group, count in _parts(quality[field]):
                    options = [
                        {**self.item(3, ident, count), "grade": grade} for ident, grade in self.food_groups[group]
                    ]
                    if not options:
                        raise ValueError(f"料理原料组 {group} 为空")
                    ingredients.append(
                        {"food_group": group, "affects_quality": field == "calculateNeedMaterial", "options": options}
                    )
        if not ingredients:
            raise ValueError(f"配方 {row['id']} 没有原料")
        return ingredients

    def _base(self, row, quality=None):
        groups = _ids(row["group"])
        buildings = [b for group in groups for b in self.production_groups.get(group, [])]
        quick = bool(row.get("isQuickProduct"))
        if any(g and g not in self.production_groups for g in groups) and not quick:
            raise ValueError(f"配方 {row['id']} 的生产组未映射建筑 {groups}")
        return {
            "id": row["id"],
            "groups": groups,
            "buildings": buildings,
            "portable": quick,
            "ingredients": self.ingredients(row, quality),
        }

    def recipes(self):
        """Group the game's products rows into recipes while retaining each output's source row."""
        recipes = {}
        skipped = []
        for row in sorted(self.rows("products"), key=lambda r: r["id"]):
            if not row["rewardId"] and not row["type"]:
                skipped.append(row["id"])
                continue
            (output,) = self.items(row["rewardId"])
            quality, grade = self.quality.get(row["id"], (None, None))
            key = ("quality", quality["id"]) if quality else ("single", row["id"])
            if key not in recipes:
                recipe = self._base(row, quality)
                recipe["name"] = self.name("products_multi_quality", quality["id"]) if quality else output["name"]
                recipe["tab_id"] = row["tabId"]
                if quality:
                    recipe["quality_id"] = quality["id"]
                if output["type"] == 3 and row["id"] in SUPPORTED_RECIPE_IDS:
                    recipe["icon"] = self.row("common_item", output["id"])["icon"]
                recipe["outputs"] = []
                recipes[key] = recipe
            recipe = recipes[key]
            if quality:
                if (
                    recipe["groups"] != _ids(row["group"])
                    or recipe["tab_id"] != row["tabId"]
                    or recipe["portable"] != bool(row.get("isQuickProduct"))
                    or ("icon" in recipe and recipe["icon"] != self.row("common_item", output["id"])["icon"])
                    or recipe["ingredients"] != self.ingredients(row, quality)
                ):
                    raise ValueError(f"不同品质的配方结构不一致 {row['id']}")
                output["grade"] = grade
            output["product_id"] = row["id"]
            recipe["outputs"].append(output)
        seen = {out["product_id"] for r in recipes.values() for out in r["outputs"]}
        if self.quality.keys() - seen or len(seen) + len(skipped) != len(self.rows("products")):
            raise ValueError("配方 ID 重复或品质配方缺失")
        return list(recipes.values()), skipped

    def drop_items(self, drop_id, parents=()):
        if drop_id in parents or not self.drops[drop_id]:
            raise ValueError(f"锻造掉落表缺失或循环引用 {drop_id}")
        for row in self.drops[drop_id]:
            if self.reward_tables[row["type"]] == "drop":
                yield from self.drop_items(row["itemId"], (*parents, drop_id))
            else:
                item = self.item(row["type"], row["itemId"], row["minValue"])
                if row["minValue"] != row["maxValue"]:
                    item["max_count"] = row["maxValue"]
                yield item

    def forging_recipes(self):
        for row in self.rows("accessory_product"):
            yield {
                **self._base(row),
                "name": self.name("accessory_product", row["id"]),
                "difficulty": row["difficulty"],
                "targeting_cost": self.items(row["locateCost"]),
                "drop_id": row["dropId"],
                "possible_outputs": list(self.drop_items(row["dropId"])),
            }


def write_csv(data, dest: Path):
    def label(item):
        return f"{item['name']}×{item['count']}"

    dest.parent.mkdir(parents=True, exist_ok=True)
    with dest.open("w", encoding="utf-8-sig", newline="") as fp:
        writer = csv.writer(fp)
        writer.writerow(
            [
                "来源",
                "配方 ID",
                "配方",
                "建筑或方式",
                "原料（每组任选其一）",
                "锻造难度",
                "定向附加消耗",
                "产出或可能掉落",
            ]
        )
        for table, recipes in (("products", data["recipes"]), ("accessory_product", data["forging_recipes"])):
            for r in recipes:
                places = [b["name"] for b in r["buildings"]]
                if r["portable"]:
                    places.append("快捷生产")
                inputs = [
                    " / ".join(label(option) for option in item.get("options", [item])) for item in r["ingredients"]
                ]
                writer.writerow(
                    [
                        table,
                        r["id"],
                        r["name"],
                        "、".join(places) or "未配置生产建筑",
                        "；".join(inputs),
                        r.get("difficulty", ""),
                        "、".join(map(label, r.get("targeting_cost", []))),
                        "、".join(map(label, r.get("outputs") or r["possible_outputs"])),
                    ]
                )


class HomeTextures:
    """Decode only referenced textures. Full-size building art never needs to be written to disk."""

    def __init__(self, resources: GameResources):
        self.resources = resources
        self.unity = configure_unitypy()
        self.roots = {
            ICON_DIRECTORY: "Assets/Arts/",
            BUILDING_DIRECTORY: "Assets/Arts/",
            ANIMATION_DIRECTORY: "Assets/ResourcesAssets/",
        }
        self.assets = {prefix: resources.assets_by_prefix(root + prefix) for prefix, root in self.roots.items()}

    @contextmanager
    def _image(self, name, prefix):
        if not re.fullmatch(prefix + r"[\w-]+\.png", name):
            raise ValueError(f"未知的家园纹理路径 {name}")
        asset = self.assets[prefix][self.roots[prefix] + name]
        with decode_texture2d(self.unity, self.resources.read_bundle(asset), name) as image:
            if image.mode != "RGBA" or not image.getbbox():
                raise ValueError(f"无效的家园纹理 {name} {image.mode}")
            yield image

    def item(self, name: str, folder: Path) -> str:
        file = folder / Path(name).with_suffix(".webp").name
        if not file.exists():
            with self._image(name, ICON_DIRECTORY) as image:
                if image.size != (ICON_SIZE, ICON_SIZE):
                    raise ValueError(f"物品图标尺寸变化 {name} {image.size}")
                # Keep RGB values under zero alpha. The matcher resizes before applying the alpha mask.
                image.save(file, format="WEBP", lossless=True, exact=True, method=4)
                decoded = cv2.imdecode(np.fromfile(file, np.uint8), cv2.IMREAD_UNCHANGED)
                if decoded is None or not np.array_equal(decoded, cv2.cvtColor(np.asarray(image), cv2.COLOR_RGBA2BGRA)):
                    raise ValueError(f"物品图标无损校验失败 {name}")
        return file.name

    def sprites(self, icon, animation):
        with self._image(icon, BUILDING_DIRECTORY) as image:
            idle = cv2.cvtColor(np.asarray(image), cv2.COLOR_RGBA2BGRA)
        if not animation:
            return [idle]
        name = animation["image"]
        cols, rows, count = animation["columns"], animation["rows"], animation["frames"]
        with self._image(name, ANIMATION_DIRECTORY) as image:
            if min(cols, rows, count) < 1 or count > cols * rows or image.width % cols or image.height % rows:
                raise ValueError(f"建筑动画尺寸或帧数变化 {name} {image.size} {animation}")
            sheet = cv2.cvtColor(np.asarray(image), cv2.COLOR_RGBA2BGRA)
            w, h = image.width // cols, image.height // rows
        # Static icons have extra transparent padding above and to the right.
        frames = [idle[-h:, :w]]
        for index in range(count):
            x, y = index % cols * w, index // cols * h
            cell = sheet[y : y + h, x : x + w]
            if not cell[:, :, 3].any():
                raise ValueError(f"建筑动画空帧 {name} {index}")
            frames.append(cell)
        return frames


def _export_textures(resources, recipes, buildings, stage):
    source = HomeTextures(resources)
    icons = stage / ITEMS
    templates = stage / "buildings/templates"
    for folder in (icons, templates):
        folder.mkdir(parents=True)
    for recipe in recipes:
        if icon := recipe.get("icon"):
            recipe["icon"] = source.item(icon, icons)

    compiled = {}
    for building in buildings.values():
        if preview := building.get("preview_icon"):
            building["preview_icon"] = source.item(preview, icons)
        if not (icon := building.pop("icon", None)):
            continue
        animation = building.pop("animation", None)
        if icon not in compiled:
            ref, data = compile_building_template(source.sprites(icon, animation))
            decode_building_template(ref, data)
            (templates / ref.name).write_bytes(data)
            compiled[icon] = animation, ref
        previous, ref = compiled[icon]
        if previous != animation:
            raise ValueError(f"建筑动画分帧不一致 {icon}")
        building.update(template=ref.name, animation_frames=ref.frames)
    if not compiled or not any(icons.iterdir()):
        raise ValueError("缺少家园纹理，取消更新")


def _order_icons(home):
    index = home / "orders/orders.json"
    if not index.is_file():
        return set()
    items = json.loads(index.read_text(encoding="utf-8"))["items"]
    files = set()
    for row in items.values():
        icon = Path(row["icon"])
        if re.fullmatch(r"[\w-]+\.webp", icon.name):
            files.add(ITEMS / icon.name)
            if icon.parent == Path("orders/icons"):
                files.add(icon)
    return files


def _managed_files(recipes, buildings, *, legacy=False):
    """Only files referenced by our snapshots may be replaced or retired."""
    files = set()

    def item(name, old_folder):
        filename = Path(name).name
        if filename.endswith(".webp"):
            files.add(ITEMS / filename)
        if legacy:
            files.add(Path(old_folder) / filename)

    for recipe in recipes:
        if icon := recipe.get("icon"):
            item(icon, "recipes/icons")
    for record in buildings.values():
        if template := record.get("template"):
            files.add(Path("buildings/templates") / Path(template).name)
        if preview := record.get("preview_icon"):
            item(preview, "buildings/icons")
        # Migrate the previous PNG export, including its idle icons and sheets.
        if icon := record.get("icon"):
            files.add(Path("buildings/icons") / Path(icon).name)
        if animation := record.get("animation"):
            files.add(Path("buildings/animations") / Path(animation["image"]).name)
    return {p for p in files if re.fullmatch(r"[\w-]+\.(?:png|webp|bin)", p.name)}


def extract_recipes(resources: GameResources, output: Path, csv_path: Path | None = None):
    if not resources.archive.languages:
        raise ValueError("资源表没有可用的本地化语言")
    lang = resources.archive.languages[0]
    catalog = RecipeCatalog(resources.archive, lang)
    recipes, skipped = catalog.recipes()
    metadata = {"server": resources.server, "version": resources.version, "language": lang}
    data = {
        **metadata,
        "icon_size": ICON_SIZE,
        "skipped_empty_product_rows": skipped,
        "recipes": recipes,
        "forging_recipes": list(catalog.forging_recipes()),
    }
    catalogs = {
        "recipes/recipes.json": data,
        "buildings/buildings.json": {**metadata, "buildings": catalog.buildings},
    }
    if not data["forging_recipes"]:
        raise ValueError("缺少锻造配方，取消更新")
    old = {}
    for path in catalogs:
        if (output / path).is_file():
            old.update(json.loads((output / path).read_text(encoding="utf-8")))
    previous = _managed_files(old.get("recipes", []), old.get("buildings", {}), legacy=True)
    # Orders are refreshed separately. Their icons must survive a recipe-only update.
    previous -= _order_icons(output)

    # Validate both catalogs and all referenced textures before publishing either.
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output) as tmp:
        stage = Path(tmp)
        _export_textures(resources, recipes, catalog.buildings, stage)
        current = _managed_files(recipes, catalog.buildings)
        for path, document in catalogs.items():
            (stage / path).parent.mkdir(parents=True, exist_ok=True)
            (stage / path).write_text(
                json.dumps(document, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n"
            )
        for path in current:
            (output / path).parent.mkdir(parents=True, exist_ok=True)
            (stage / path).replace(output / path)
        for path in catalogs:
            (output / path).parent.mkdir(parents=True, exist_ok=True)
            (stage / path).replace(output / path)
        for obsolete in previous - current:
            (output / obsolete).unlink(missing_ok=True)
        legacy = output / "buildings/animations"
        if legacy.is_dir() and not any(legacy.iterdir()):
            legacy.rmdir()
    if csv_path:
        write_csv(data, csv_path)
    print(
        f"{resources.source} / {lang}：{len(recipes)} 组配方，"
        f"{sum(len(r['outputs']) for r in recipes)} 条产出，{len(data['forging_recipes'])} 条锻造，"
        f"{sum(p.suffix == '.webp' for p in current)} 张无损图标，"
        f"{sum(p.suffix == '.bin' for p in current)} 份建筑模板，跳过无产出行 {skipped}"
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    add_cdn_arguments(parser)
    parser.add_argument("--output", type=Path, help="默认更新国服项目数据，日服默认仅导出到缓存目录")
    parser.add_argument("--csv", type=Path, help="另存便于人工核对的配方清单")
    args = parser.parse_args()
    resources = GameResources.from_args(args)
    output = args.output or (DEFAULT_OUTPUT if args.server == "cn" else resources.directory / "home")
    extract_recipes(resources, output, args.csv)


if __name__ == "__main__":
    main()
