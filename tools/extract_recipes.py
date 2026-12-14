"""从 PC 热更新资源生成家园配方表及物品识别用的透明原图。"""

from __future__ import annotations

import argparse
import csv
import json
import re
import sys
import tempfile
from collections import defaultdict
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools.game_assets import TableArchive, configure_unitypy, decode_texture2d
from tools.game_cdn import GameResources, add_cdn_arguments

DEFAULT_OUTPUT = Path(__file__).resolve().parents[1] / "assets" / "home_recipes"
ICON_DIRECTORY = "UI/Icon/Item/"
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
        self.buildings = {
            row["id"]: {"name": self.name("home_building", row["id"])} for row in self.rows("home_building")
        }
        self.production_groups = defaultdict(list)
        for row in self.rows("home_building_production"):
            building = self.buildings[row["id"]]
            building.update(production_group=row["groupId"], list_type=row["productListype"], tabs=_ids(row["tab"]))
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
                if output["type"] == 3:
                    recipe["icon"] = self.row("common_item", output["id"])["icon"]
                recipe["outputs"] = []
                recipes[key] = recipe
            recipe = recipes[key]
            if quality:
                if (
                    recipe["groups"] != _ids(row["group"])
                    or recipe["tab_id"] != row["tabId"]
                    or recipe["portable"] != bool(row.get("isQuickProduct"))
                    or recipe["icon"] != self.row("common_item", output["id"])["icon"]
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


def extract_recipes(resources: GameResources, output: Path, csv_path: Path | None = None):
    if not resources.archive.languages:
        raise ValueError("资源表没有可用的本地化语言")
    lang = resources.archive.languages[0]
    catalog = RecipeCatalog(resources.archive, lang)
    recipes, skipped = catalog.recipes()
    data = {
        "server": resources.server,
        "version": resources.version,
        "language": lang,
        "icon_size": ICON_SIZE,
        "buildings": catalog.buildings,
        "skipped_empty_product_rows": skipped,
        "recipes": recipes,
        "forging_recipes": list(catalog.forging_recipes()),
    }
    icons = sorted({r["icon"] for r in recipes if "icon" in r})
    if not icons or not data["forging_recipes"]:
        raise ValueError("缺少物品图标或锻造配方，取消更新")
    assets = resources.assets_by_prefix("Assets/Arts/" + ICON_DIRECTORY)
    unity = configure_unitypy()
    output.mkdir(parents=True, exist_ok=True)
    target = output / "icons"
    target.mkdir(exist_ok=True)
    old_catalog = output / "recipes.json"
    old_icons = set()
    if old_catalog.exists():
        old = json.loads(old_catalog.read_text(encoding="utf-8"))
        old_recipes = old["recipes"] if "recipes" in old else old["products"]
        old_icons = {Path(r["icon"]).name for r in old_recipes if "icon" in r}

    # Validate the complete new snapshot before publishing any files.
    with tempfile.TemporaryDirectory(dir=output) as tmp:
        stage = Path(tmp)
        for icon in icons:
            if not re.fullmatch(ICON_DIRECTORY + r"[\w-]+\.png", icon):
                raise ValueError(f"未知的物品图标路径 {icon}")
            asset = assets["Assets/Arts/" + icon]
            with decode_texture2d(unity, resources.read_bundle(asset), icon) as image:
                if image.mode != "RGBA" or image.size != (ICON_SIZE, ICON_SIZE) or not image.getbbox():
                    raise ValueError(f"物品图标格式或尺寸变化 {icon} {image.mode} {image.size}")
                image.save(stage / Path(icon).name)
        new_icons = {path.name for path in stage.iterdir()}
        (stage / "recipes.json").write_text(
            json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n"
        )
        for name in sorted(new_icons):
            (stage / name).replace(target / name)
        (stage / "recipes.json").replace(old_catalog)
        for name in old_icons - new_icons:
            if re.fullmatch(r"[\w-]+\.png", name):
                (target / name).unlink(missing_ok=True)
    if csv_path:
        write_csv(data, csv_path)
    print(
        f"{resources.source} / {lang}：{len(recipes)} 组配方，"
        f"{sum(len(r['outputs']) for r in recipes)} 条产出，{len(data['forging_recipes'])} 条锻造，"
        f"{len(icons)} 张物品图，跳过无产出行 {skipped}"
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    add_cdn_arguments(parser)
    parser.add_argument("--output", type=Path, help="默认更新国服项目数据，日服默认仅导出到缓存目录")
    parser.add_argument("--csv", type=Path, help="另存便于人工核对的配方清单")
    args = parser.parse_args()
    resources = GameResources.from_args(args)
    output = args.output or (DEFAULT_OUTPUT if args.server == "cn" else resources.directory / "home_recipes")
    extract_recipes(resources, output, args.csv)


if __name__ == "__main__":
    main()
