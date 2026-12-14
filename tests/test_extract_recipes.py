import csv
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from PIL import Image

from src.data.home_buildings import RECIPE_DIR, HomeBuilding
from src.data.home_recipes import RECIPE_IDS
from tools.extract_recipes import ICON_SIZE, RecipeCatalog, extract_recipes, write_csv
from tools.game_cdn import RELEASES


class RecipeDataTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = json.loads((RECIPE_DIR / "recipes.json").read_text(encoding="utf-8"))
        cls.recipes = {r["id"]: r for r in cls.data["recipes"]}

    def test_snapshot_includes_every_output_and_its_sources(self):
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
        records = self.data["buildings"]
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
        self.assertIsNone(HomeBuilding.DRY_FIELD.feature)
        with self.assertRaises(ValueError):
            _ = HomeBuilding.DRY_FIELD.template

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
        expected = {Path(r["icon"]).name for r in self.recipes.values() if "icon" in r}
        directory = RECIPE_DIR / "icons"
        self.assertEqual({p.name for p in directory.iterdir()}, expected)
        self.assertEqual(self.data["icon_size"], ICON_SIZE)
        for file in directory.iterdir():
            with self.subTest(icon=file.name), Image.open(file) as image:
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


class RecipeExtractorTests(unittest.TestCase):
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
    def test_failed_refresh_preserves_existing_files(self, decode, catalog, unity):
        resources = Mock(server="cn", version="test")
        resources.archive.languages = ["chs"]
        icons = ["UI/Icon/Item/a.png", "UI/Icon/Item/b.png"]
        resources.assets_by_prefix.return_value = {"Assets/Arts/" + i: i for i in icons}
        catalog.return_value.recipes.return_value = ([{"icon": i, "outputs": []} for i in icons], [])
        catalog.return_value.forging_recipes.return_value = [{"id": 1}]
        decode.side_effect = [Image.new("RGBA", (252, 252), "red"), Image.new("RGBA", (32, 32), "red")]
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp)
            (output / "icons").mkdir()
            (output / "icons/a.png").write_bytes(b"previous")
            original = '{"products":[]}'
            (output / "recipes.json").write_text(original, encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "尺寸"):
                extract_recipes(resources, output)
            self.assertEqual((output / "recipes.json").read_text(encoding="utf-8"), original)
            self.assertEqual((output / "icons/a.png").read_bytes(), b"previous")
            self.assertFalse((output / "icons/b.png").exists())
