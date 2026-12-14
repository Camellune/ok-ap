import csv
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import cv2
import numpy as np
from PIL import Image

from src.data.home_buildings import BUILDING_DIR, HOME_DIR, ITEM_DIR, BuildingTemplate, HomeBuilding
from src.data.home_recipes import RECIPE_DIR, RECIPE_IDS
from src.image.home_buildings import compile_building_template, decode_building_template
from tools.extract_home_orders import extract_orders
from tools.extract_recipes import ICON_SIZE, RecipeCatalog, extract_recipes, write_csv
from tools.game_cdn import RELEASES


class RecipeDataTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = json.loads((RECIPE_DIR / "recipes.json").read_text(encoding="utf-8"))
        cls.building_data = json.loads((BUILDING_DIR / "buildings.json").read_text(encoding="utf-8"))
        cls.recipes = {r["id"]: r for r in cls.data["recipes"]}

    def test_snapshot_includes_every_output_and_its_sources(self):
        self.assertNotIn("buildings", self.data)
        self.assertNotIn("recipes", self.building_data)
        for key in ("server", "version", "language"):
            self.assertEqual(self.building_data[key], self.data[key])
        self.assertEqual(
            (self.data["server"], self.data["version"], self.data["language"]), ("cn", RELEASES["cn"].version, "chs")
        )
        self.assertEqual(self.data["skipped_empty_product_rows"], [710021])
        self.assertEqual(len(self.recipes), 244)
        outputs = [o["product_id"] for r in self.recipes.values() for o in r["outputs"]]
        self.assertEqual(len(outputs), 444)
        self.assertEqual(len(set(outputs)), len(outputs))
        self.assertEqual(len(set(RECIPE_IDS.values())), len(RECIPE_IDS))
        self.assertTrue(set(RECIPE_IDS.values()) <= self.recipes.keys())
        self.assertEqual(len(self.data["forging_recipes"]), 22)
        for recipe in [*self.recipes.values(), *self.data["forging_recipes"]]:
            with self.subTest(recipe=recipe["id"]):
                self.assertTrue(recipe["buildings"] or recipe["portable"] or recipe["id"] == 710028)
                self.assertTrue(recipe["ingredients"])
                for ingredient in recipe["ingredients"]:
                    options = ingredient.get("options", [ingredient])
                    self.assertTrue(options)
                    for item in options:
                        self.assertTrue(item["name"])
                        self.assertGreater(item["count"], 0)
                self.assertTrue(recipe.get("outputs") or recipe.get("possible_outputs"))

    def test_enum_covers_the_entire_building_table_and_all_recipe_references(self):
        records = self.building_data["buildings"]
        self.assertCountEqual([str(b.game_id) for b in HomeBuilding], records.keys())
        self.assertEqual(sum("production_group" in record for record in records.values()), 19)
        for building in HomeBuilding:
            self.assertIs(HomeBuilding.from_id(building.game_id), building)
            self.assertIs(HomeBuilding(building.value), building)
            self.assertTrue(building.display_name)
        for recipe in [*self.recipes.values(), *self.data["forging_recipes"]]:
            for reference in recipe["buildings"]:
                building = HomeBuilding.from_id(reference["id"])
                self.assertEqual(building.display_name, reference["name"])
                self.assertIn(records[str(building.game_id)]["production_group"], recipe["groups"])
        self.assertEqual(HomeBuilding.HATCH_STATION.display_name, "孵化桩")
        self.assertEqual(HomeBuilding.FORGE.display_name, "锻造铺")
        self.assertEqual(HomeBuilding.DRY_FIELD.display_name, "旱田")
        self.assertIsNone(HomeBuilding.DRY_FIELD.template)
        self.assertIsNone(HomeBuilding.KIBO_DINING_TABLE.template)

    def test_only_managed_buildings_have_templates_and_all_phases(self):
        previews, templates = set(), set()
        frames = 0
        for building in HomeBuilding:
            with self.subTest(building=building):
                row = self.building_data["buildings"][str(building.game_id)]
                managed = "production_group" in row or "collection_plan" in row or building is HomeBuilding.FARM_HUT
                self.assertEqual(bool(building.template), managed)
                self.assertNotIn("icon", row)
                self.assertNotIn("animation", row)
                if not building.template:
                    self.assertIsNone(building.preview_icon)
                    continue
                ref = building.template
                templates.add(ref.name)
                frames += ref.frames
                data = (BUILDING_DIR / "templates" / ref.name).read_bytes()
                template = decode_building_template(ref, data)
                self.assertTrue(np.isfinite(template.kernel).all())
                self.assertAlmostEqual(float(template.weights.sum()), 1, places=5)
                if building.preview_icon:
                    previews.add(building.preview_icon)
                    with Image.open(ITEM_DIR / building.preview_icon) as icon:
                        self.assertEqual((icon.format, icon.mode, icon.size), ("WEBP", "RGBA", (252, 252)))
        self.assertEqual({p.name for p in (BUILDING_DIR / "templates").iterdir()}, templates)
        self.assertFalse(list(BUILDING_DIR.rglob("*.png")))
        self.assertEqual((len(previews), len(templates), frames), (4, 24, 684))
        self.assertEqual(HomeBuilding.ARMOR_BENCH.template, HomeBuilding.WORKBENCH.template)

    def test_building_template_rejects_bad_headers_and_payloads(self):
        sprite = np.asarray(_test_image())
        ref, data = compile_building_template([sprite])
        decode_building_template(ref, data)
        for invalid in (b"", b"old!" + data[4:], data[:-1], data + b"extra", data[:-2] + b"xx"):
            with self.assertRaises(ValueError):
                decode_building_template(ref, invalid)
        for bad in (BuildingTemplate("wrong.bin", 0), BuildingTemplate(ref.name, 1)):
            with self.assertRaises(ValueError):
                decode_building_template(bad, data)
        with self.assertRaises(ValueError):
            compile_building_template([sprite] * 258)

    def test_compiled_template_preserves_fractional_colors_and_animation_weights(self):
        # Reproduce the live calculation without needing any downloaded game packs.
        sprites = np.repeat(np.asarray(_test_image(124))[None], 7, axis=0)
        sprites[1:, 30:60, 30:60, 1] = 73
        sprites[2:4, 40:80, 40:80, 3] = 0
        ref, data = compile_building_template(list(sprites))
        restored = decode_building_template(ref, data)
        frames = np.array([cv2.resize(s, (62, 56), interpolation=cv2.INTER_AREA) for s in sprites], np.float32)
        colors = np.ascontiguousarray(frames[..., :3])
        mean = colors.mean(axis=0)
        stable = (frames[..., 3] > 200).mean(axis=0) >= 0.85
        expected = stable.astype(np.float32) / (1 + (colors.std(axis=0).mean(axis=2) / 20) ** 2)
        np.testing.assert_array_equal(restored.color, mean.astype(np.uint8))
        np.testing.assert_array_equal(restored.gray, cv2.cvtColor(mean, cv2.COLOR_BGR2GRAY))
        np.testing.assert_array_equal(restored.mask, expected)

    def test_alternatives_buildings_and_quality(self):
        bronze = self.recipes[304006]
        self.assertEqual([b["name"] for b in bronze["buildings"]], ["熔炉", "熔炼铺"])
        self.assertEqual(
            [(i["name"], i["count"]) for i in bronze["ingredients"]], [("闪锡矿", 2), ("木炭", 1), ("风铜矿", 1)]
        )
        self.assertEqual(bronze["outputs"][0]["name"], "青铜锭")
        choices = self.recipes[301002]["ingredients"][0]["options"]
        self.assertEqual([(i["name"], i["count"]) for i in choices], [("软木", 1), ("硬木", 1)])
        bread = self.recipes[9100101]
        self.assertEqual([r["grade"] for r in bread["outputs"]], [1, 2, 3, 4, 5])
        self.assertEqual({i["count"] for i in bread["ingredients"][0]["options"]}, {6})
        self.assertFalse(self.recipes[710028]["buildings"])
        forge = self.data["forging_recipes"][0]
        self.assertEqual(forge["buildings"][0]["name"], "锻造铺")
        self.assertEqual(forge["targeting_cost"][0]["name"], "织造图谱")
        self.assertTrue(all(r["type"] == 33 for r in forge["possible_outputs"]))

    def test_icon_directory_contains_only_the_referenced_source_textures(self):
        self.assertCountEqual([r["id"] for r in self.recipes.values() if "icon" in r], RECIPE_IDS.values())
        recipes = {self.recipes[ident]["icon"] for ident in RECIPE_IDS.values()}
        self.assertEqual(len(recipes), 106)
        previews = {r["preview_icon"] for r in self.building_data["buildings"].values() if "preview_icon" in r}
        items = json.loads((HOME_DIR / "orders/orders.json").read_text(encoding="utf-8"))["items"]
        expected = recipes | previews | {r["icon"] for r in items.values()}
        self.assertEqual(ITEM_DIR, HOME_DIR / "items")
        self.assertEqual({p.name for p in ITEM_DIR.iterdir()}, expected)
        self.assertEqual(set(HOME_DIR.rglob("*.webp")), {ITEM_DIR / name for name in expected})
        self.assertEqual(self.data["icon_size"], ICON_SIZE)
        for file in ITEM_DIR.iterdir():
            with self.subTest(icon=file.name), Image.open(file) as image:
                self.assertEqual((file.suffix, image.format), (".webp", "WEBP"))
                self.assertEqual((image.mode, image.size), ("RGBA", (252, 252)))
                self.assertEqual(image.getextrema()[-1], (0, 255))

    def test_csv_is_a_view_of_both_tables(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "recipes.csv"
            write_csv(self.data, path)
            with path.open(encoding="utf-8-sig", newline="") as file:
                rows = list(csv.reader(file))
        self.assertEqual(len(rows), 267)
        self.assertIn("软木×1 / 硬木×1", next(r for r in rows if r[1] == "301002"))
        self.assertEqual(rows[-1][0], "accessory_product")


def _test_image(size=ICON_SIZE):
    image = Image.new("RGBA", (size, size), (7, 13, 17, 0))
    image.paste("red", (10, 10, size - 10, size - 10))
    image.paste("blue", (10, 10, size // 2, size // 2))
    return image


class RecipeExtractorTests(unittest.TestCase):
    @patch("tools.extract_recipes.configure_unitypy")
    @patch("tools.extract_recipes.decode_texture2d")
    def test_refresh_reads_only_used_textures_and_prunes_only_previous_exports(self, decode, unity):
        item = "UI/Icon/Item/selected.png"
        building = "UI/Icon/HomeBuilding/managed.png"
        sheet = "UI/Texture/FrameTexture/sheet.png"
        product = {"group": "0", "type": 1, "tabId": 1, "material": "3#1#1", "materialSelect": ""}
        tables = {
            "reward_type": [{"id": 3, "tableName": "common_item"}],
            "home_building_group": [{"groupId": i, "type": i} for i in (1, 2)],
            "home_building_type": [{"id": 1, "homeManageTab": 2}, {"id": 2, "homeManageTab": 0}],
            "home_building": [
                {"id": 1, "groupId": 1, "buildingPixelIcon": building, "frameTexture": 1},
                {"id": 2, "groupId": 2, "buildingPixelIcon": "UI/Icon/HomeBuilding/field.png", "frameTexture": 0},
            ],
            "frame_texture": [{"id": 1, "frameImage": sheet, "column": 1, "row": 1, "frameNum": 1}],
            "products": [
                {**product, "id": RECIPE_IDS["charcoal"], "rewardId": "3#1#1"},
                {**product, "id": 999999, "rewardId": "3#2#1"},
            ],
            "common_item": [{"id": 1, "icon": item}, {"id": 2, "icon": "UI/Icon/Item/unused.png"}],
        }
        resources = Mock(server="cn", version="test", source="test")
        resources.archive.languages = ["chs"]
        resources.assets_by_prefix.return_value = {
            "Assets/Arts/" + item: item,
            "Assets/Arts/" + building: building,
            "Assets/ResourcesAssets/" + sheet: sheet,
        }
        decode.side_effect = lambda *_: _test_image()
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp)
            for folder in ("recipes/icons", "buildings/icons", "buildings/animations"):
                (output / folder).mkdir(parents=True)
                (output / folder / "old.png").touch()
            (output / "recipes/icons/other.png").write_bytes(b"unrelated")
            (output / "recipes/icons/obsolete.webp").touch()
            (output / "items").mkdir()
            (output / "items/shared.webp").write_bytes(b"still in the backpack")
            (output / "items/retired.webp").touch()
            (output / "orders").mkdir()
            (output / "orders/orders.json").write_text('{"items":{"1":{"icon":"shared.webp"}}}', encoding="utf-8")
            (output / "buildings/templates").mkdir()
            (output / "buildings/templates/obsolete.bin").touch()
            (output / "recipes/recipes.json").write_text(
                '{"recipes":[{"icon":"old.png"},{"icon":"obsolete.webp"},{"icon":"shared.webp"},{"icon":"retired.webp"}]}',
                encoding="utf-8",
            )
            (output / "buildings/buildings.json").write_text(
                '{"buildings":{"1":{"icon":"old.png","animation":{"image":"old.png"}},"2":{"template":"obsolete.bin"}}}',
                encoding="utf-8",
            )
            with (
                patch.object(RecipeCatalog, "rows", side_effect=lambda name: tables.get(name, [])),
                patch.object(RecipeCatalog, "name", return_value="test"),
                patch.object(RecipeCatalog, "forging_recipes", return_value=[{"id": 1}]),
            ):
                extract_recipes(resources, output)
            self.assertCountEqual([c.args[0] for c in resources.read_bundle.call_args_list], [item, building, sheet])
            self.assertEqual((output / "recipes/icons/other.png").read_bytes(), b"unrelated")
            self.assertEqual(list(output.rglob("*.png")), [output / "recipes/icons/other.png"])
            self.assertCountEqual(
                output.rglob("*.webp"), [output / "items/selected.webp", output / "items/shared.webp"]
            )
            self.assertEqual((output / "items/shared.webp").read_bytes(), b"still in the backpack")
            with Image.open(output / "items/selected.webp") as image:
                self.assertEqual(image.tobytes(), _test_image().tobytes())
            (file,) = output.rglob("*.bin")
            self.assertEqual(file.parent, output / "buildings/templates")
            rows = json.loads((output / "buildings/buildings.json").read_text(encoding="utf-8"))["buildings"]
            self.assertEqual(rows["1"], {"name": "test", "template": file.name, "animation_frames": 1})
            self.assertEqual(rows["2"], {"name": "test"})

    @patch("tools.extract_recipes.configure_unitypy")
    @patch("tools.extract_home_orders.RecipeCatalog")
    @patch("tools.extract_recipes.decode_texture2d")
    def test_orders_share_recipe_and_mine_icons_and_prune_only_unused_items(self, decode, catalog, unity):
        resources = Mock(server="cn", version="test")
        common = {
            i: {"id": i, "bagType": 3, "subType": 33, "itemGrade": 0, "rarity": 0, "icon": f"UI/Icon/Item/{name}.png"}
            for i, name in enumerate(("recipe", "mine", "new", "new"), 1)
        }
        tables = {
            "common_item": list(common.values()),
            "home_exchange_order": [{"orderID": 1, "orderLevel": 2, "orderNeedMaterials": "3#1#2"}],
        }
        catalog.return_value.rows.side_effect = lambda name: tables.get(name, [])
        catalog.return_value.row.side_effect = lambda table, key: common[key]
        catalog.return_value.name.return_value = "test"
        resources.assets_by_prefix.return_value = {"Assets/Arts/UI/Icon/Item/new.png": "new"}
        decode.return_value = _test_image()
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp)
            for folder in ("items", "recipes", "buildings", "orders/icons"):
                (output / folder).mkdir(parents=True)
            for name in ("recipe", "mine", "retired", "unrelated"):
                (output / "items" / f"{name}.webp").write_bytes(name.encode())
            (output / "orders/icons/legacy.webp").touch()
            meta = {"server": "cn", "version": "test", "language": "chs"}
            files = {
                "recipes/recipes.json": {"recipes": [{"icon": "recipe.webp", "outputs": [], "ingredients": []}]},
                "buildings/buildings.json": {"buildings": {"1": {"preview_icon": "mine.webp"}}},
                "orders/orders.json": {
                    "items": {"1": {"icon": "retired.webp"}, "2": {"icon": "orders/icons/legacy.webp"}}
                },
            }
            for filename, data in files.items():
                (output / filename).write_text(json.dumps(meta | data), encoding="utf-8")
            extract_orders(resources, output)
            resources.read_bundle.assert_called_once_with("new")
            items = json.loads((output / "orders/orders.json").read_text(encoding="utf-8"))["items"]
            self.assertEqual([r["icon"] for r in items.values()], ["recipe.webp", "mine.webp", "new.webp", "new.webp"])
            self.assertEqual(
                {p.relative_to(output).as_posix() for p in output.rglob("*.webp")},
                {"items/recipe.webp", "items/mine.webp", "items/new.webp", "items/unrelated.webp"},
            )

    def test_nested_drop_tables_and_recursion_guard(self):
        tables = {
            "reward_type": [{"id": 27, "tableName": "drop"}, {"id": 33, "tableName": "accessory_customed"}],
            "drop": [
                {"dropId": 1, "type": 27, "itemId": 2},
                {"dropId": 2, "type": 33, "itemId": 123, "minValue": 1, "maxValue": 2},
            ],
        }
        with patch.object(RecipeCatalog, "rows", side_effect=lambda name: tables.get(name, [])):
            catalog = RecipeCatalog(Mock(), "chs")
        with patch.object(catalog, "item", return_value={"id": 123, "count": 1}):
            self.assertEqual(list(catalog.drop_items(1)), [{"id": 123, "count": 1, "max_count": 2}])
        catalog.drops[2] = [{"type": 27, "itemId": 1}]
        with self.assertRaisesRegex(ValueError, "循环"):
            list(catalog.drop_items(1))

    @patch("tools.extract_recipes.configure_unitypy")
    @patch("tools.extract_recipes.RecipeCatalog")
    @patch("tools.extract_recipes.decode_texture2d")
    def test_invalid_animation_does_not_publish_any_texture(self, decode, catalog, unity):
        resources = Mock(server="cn", version="test")
        resources.archive.languages = ["chs"]
        icon = "UI/Icon/Item/item.png"
        building = "UI/Icon/HomeBuilding/icon.png"
        sheet = "UI/Texture/FrameTexture/animation.png"
        resources.assets_by_prefix.return_value = {
            "Assets/Arts/" + icon: icon,
            "Assets/Arts/" + building: building,
            "Assets/ResourcesAssets/" + sheet: sheet,
        }
        catalog.return_value.recipes.return_value = ([{"icon": icon, "outputs": []}], [])
        catalog.return_value.forging_recipes.return_value = [{"id": 1}]
        catalog.return_value.buildings = {
            1: {"icon": building, "animation": {"image": sheet, "columns": 2, "rows": 1, "frames": 2}}
        }
        invalid = Image.new("RGBA", (224, 112))
        invalid.paste("red", (0, 0, 112, 112))
        decode.side_effect = [_test_image(), _test_image(120), invalid]
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp)
            old = output / "buildings/icons/icon.png"
            old.parent.mkdir(parents=True)
            old.write_bytes(b"previous")
            with self.assertRaisesRegex(ValueError, "空帧"):
                extract_recipes(resources, output)
            self.assertEqual(old.read_bytes(), b"previous")
            self.assertFalse((output / "items/item.webp").exists())
            self.assertFalse(list(output.rglob("*.bin")))
            self.assertFalse((output / "recipes/recipes.json").exists())
            self.assertFalse((output / "buildings/buildings.json").exists())

    @patch("tools.extract_recipes.configure_unitypy")
    @patch("tools.extract_recipes.RecipeCatalog")
    @patch("tools.extract_recipes.decode_texture2d")
    def test_failed_refresh_preserves_existing_files(self, decode, catalog, unity):
        resources = Mock(server="cn", version="test")
        resources.archive.languages = ["chs"]
        icons = ["UI/Icon/Item/a.png", "UI/Icon/Item/b.png"]
        resources.assets_by_prefix.return_value = {"Assets/Arts/" + i: i for i in icons}
        catalog.return_value.recipes.return_value = ([{"icon": i, "outputs": []} for i in icons], [])
        catalog.return_value.forging_recipes.return_value = [{"id": 1}]
        catalog.return_value.buildings = {
            1: {"icon": "UI/Icon/HomeBuilding/icon.png", "animation": {"image": "UI/Texture/FrameTexture/sheet.png"}}
        }
        decode.side_effect = [_test_image(), _test_image(32)]
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp)
            (output / "recipes").mkdir()
            (output / "items").mkdir()
            (output / "items/a.webp").write_bytes(b"previous")
            original = '{"recipes":[{"icon":"a.webp"}]}'
            (output / "recipes/recipes.json").write_text(original, encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "尺寸"):
                extract_recipes(resources, output)
            self.assertEqual((output / "recipes/recipes.json").read_text(encoding="utf-8"), original)
            self.assertEqual((output / "items/a.webp").read_bytes(), b"previous")
            self.assertFalse((output / "items/b.webp").exists())
