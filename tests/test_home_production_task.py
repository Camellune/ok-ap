import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import cast
from unittest.mock import Mock, call, patch

import cv2
import numpy as np
from ok import TaskDisabledException
from ok.feature.Box import Box
from ok.feature.FeatureSet import FeatureSet
from ok.ui.qt.tasks import config_form
from ok.ui.qt.tasks.config_editors import SwitchEditor
from ok.ui.qt.tasks.tasks_page import TaskDetail
from ok.util.config import Config
from PySide6.QtWidgets import QApplication, QSpinBox

from src.config import config
from src.data.feature_list import FeatureList
from src.data.home_buildings import BUILDING_DIR, ITEM_DIR, HomeBuilding
from src.data.home_production_queue import (
    MAX_REQUESTED_QUANTITY,
    QUEUE_KEY,
    ProductionEntry,
    ProductionStatus,
    empty_production_row,
    production_row_building,
    production_selection,
)
from src.data.home_recipes import HOME_RECIPES, RECIPES_BY_BUILDING
from src.data.lang import get_lang_accessor
from src.data.page import PageNotFoundError
from src.gui import production_queue_editor
from src.home.buildings import BuildingNavigator
from src.home.production import (
    QUALITY_SWITCH,
    QUANTITY_ROW_Y,
    QUEUE_CAPACITY,
    RECIPE_TAB_FEATURES,
    InsufficientMaterials,
    ProductionPanel,
    RecipeNotFoundError,
    StartedBatch,
)
from src.home.queue import QueueRunner
from src.home.reading import HomeReadError
from src.patches import cascade_dropdown_patch
from src.tasks.onetime.home_production_task import HomeProductionTask
from tests.test_home_fixtures import fixture_frame, screen_executor

ORNAMENT = "spirit_horn_ornament"


class ProductionQueueTests(unittest.TestCase):
    def setUp(self):
        executor = Mock(config=config, locale="zh_CN", pause_start=None, text_fix={}, ocr_po_translation=None)
        executor.method.width, executor.method.height = 1920, 1080
        executor.device_manager.supported_ratio = 16 / 9
        self.task = HomeProductionTask(executor, Mock(tr=str))
        self.task.config = {}
        self.task.lang = get_lang_accessor("zh_CN")
        self.task.tr = lambda message: message
        self.info_updates = Mock()
        self.task.info_set = self.info_updates
        self.runner = QueueRunner(self.task)
        self.worker = self.building(HomeBuilding.WORKSHOP)

    def building(self, kind):
        return ProductionPanel(self.runner.nav, kind)

    @property
    def queue_config(self):
        return cast("dict[str, list[dict[str, str | int]]]", self.task.config)

    def test_independent_task_catalog_and_legacy_row(self):
        self.assertIn(["src.tasks.onetime.home_production_task", "HomeProductionTask"], config["onetime_tasks"])
        self.assertFalse(self.task.default_config[self.task.repeat_config_key])
        self.assertEqual(self.task.default_config[QUEUE_KEY], [])
        self.assertEqual(len(RECIPES_BY_BUILDING), 13)
        self.assertEqual(len(HOME_RECIPES), 107)
        self.assertEqual(HOME_RECIPES["charcoal"].buildings, (HomeBuilding.FURNACE, HomeBuilding.SMELTERY))
        self.assertEqual(HOME_RECIPES["void_iron_ingot"].buildings, (HomeBuilding.SMELTERY,))
        self.assertNotIn("elemental_kiln", RECIPES_BY_BUILDING)
        self.assertNotIn("hardwood", HOME_RECIPES)
        self.assertEqual(HOME_RECIPES["wheat_flour"].buildings, (HomeBuilding.MILL,))
        self.assertEqual(
            HOME_RECIPES["golden_wheat_bread"].buildings, (HomeBuilding.COOKING_POT, HomeBuilding.COOKING_SHOP)
        )
        self.assertIn(HomeBuilding.COOKING_POT, HOME_RECIPES["small_popo_cake"].buildings)
        self.assertNotIn("medium_popo_cake", HOME_RECIPES)
        self.assertNotIn("large_popo_cake", HOME_RECIPES)
        self.assertNotIn("tomato_baked_eggs", HOME_RECIPES)
        for key in ("rolled_omelette", "friendship_dumplings"):
            self.assertEqual(HOME_RECIPES[key].buildings, (HomeBuilding.COOKING_POT, HomeBuilding.COOKING_SHOP))
            self.assertEqual(production_row_building({"product": key}), HomeBuilding.COOKING_SHOP)
        for key in RECIPES_BY_BUILDING:
            worker = self.building(key)
            self.assertIs(worker.building, key)
            assert key.template is not None
            self.assertTrue((BUILDING_DIR / "templates" / key.template.name).is_file())
        for recipe in HOME_RECIPES.values():
            assert recipe.icon is not None
            self.assertTrue((ITEM_DIR / recipe.icon).is_file())
        self.queue_config[QUEUE_KEY] = [{"product": ORNAMENT, "maximum": True, "quantity": 3}]
        self.assertEqual(self.task._configured_entries(), [ProductionEntry(HomeBuilding.WORKSHOP, ORNAMENT, 3)])

    def test_persisted_keys_are_resolved_at_the_queue_boundary(self):
        row = {"building": "workshop", "product": ORNAMENT, "quantity": 2}
        (entry,) = self.task.production_entries([json.loads(json.dumps(row))])
        self.assertIs(entry.building, HomeBuilding.WORKSHOP)
        self.assertIs(type(entry.selection[0]), str)
        self.assertEqual(entry.selection, ("workshop", ORNAMENT, 2))
        self.assertIs(entry.recipe, HOME_RECIPES[ORNAMENT])
        self.assertEqual({**production_selection(*entry.selection[:2]), "quantity": entry.quantity}, row)
        self.assertEqual(json.loads(json.dumps(entry.building)), "workshop")
        for key in ("forge", "hatch_station", "dry_field", "unknown_building"):
            with self.subTest(building=key), self.assertRaisesRegex(ValueError, "选择建筑"):
                self.task.production_entries([{**row, "building": key}])
        with self.assertRaises(ValueError):
            self.building(HomeBuilding.FORGE)

    def test_recipe_selection_does_not_accept_item_ids_or_output_rows(self):
        recipe = HOME_RECIPES["wheat_flour"]
        output = recipe.products[1]
        for invalid in (recipe.recipe_id, output.product_id, output.item.item_id, output.item.name, "400102", []):
            with self.subTest(value=invalid), self.assertRaisesRegex(ValueError, "选择配方"):
                self.task.production_entries([{"building": "mill", "product": invalid, "quantity": 1}])

    def test_blank_and_incompatible_selections(self):
        rows = self.queue_config[QUEUE_KEY] = [empty_production_row()]
        with self.assertRaisesRegex(ValueError, "选择建筑"):
            self.task._configured_entries()
        rows[0].update(building=HomeBuilding.WORKBENCH, product=ORNAMENT)
        with self.assertRaisesRegex(ValueError, "选择配方"):
            self.task._configured_entries()
        rows[0].update(product="softwood_board")
        self.assertEqual(self.task._configured_entries()[0].quantity, 1)
        rows[0].update(quantity=MAX_REQUESTED_QUANTITY)
        self.assertEqual(self.task._configured_entries()[0].quantity, MAX_REQUESTED_QUANTITY)
        rows[0].update(quantity=MAX_REQUESTED_QUANTITY + 1)
        with self.assertRaisesRegex(ValueError, "无效"):
            self.task._configured_entries()

    def test_quality_switch_refreshes_without_changing_quantity(self):
        panel = self.building(HomeBuilding.COOKING_POT)
        self.task.click = Mock()
        self.task.sleep = Mock()
        panel.on_recipe = Mock(return_value=True)
        panel._quantity = Mock(side_effect=AssertionError("Refreshing quality should leave the quantity alone"))
        high = [("优先高品质食材", 0.685, 0.510)]
        low = [("低品質食材を優先", 0.686, 0.510)]
        for target, frames, clicks in (
            ("high", [[low], [low, high]], [call(0.686, 0.510, after_sleep=0.30)]),
            (
                "high",
                [[high], [high, low], [low, high]],
                [call(0.685, 0.510, after_sleep=0.30), call(0.686, 0.510, after_sleep=0.30)],
            ),
            ("low", [[high], [high, low]], [call(0.685, 0.510, after_sleep=0.30)]),
            ("low", [[low]], []),
        ):
            with self.subTest(target=target, initial=frames[0]):
                self.task.click.reset_mock()
                self.task.loop = Mock(side_effect=frames)
                panel._words = Mock(side_effect=lambda frame, region: frame if region == QUALITY_SWITCH else [])
                panel.refresh_quality(HOME_RECIPES["golden_wheat_bread"], target)
                self.assertEqual(self.task.click.call_args_list, clicks)

    def test_cooking_checks_red_before_reading_max(self):
        panel = self.building(HomeBuilding.COOKING_SHOP)
        self.runner._make_room = Mock(return_value=(object(), False))
        panel.open_recipe = Mock()
        panel.on_recipe = Mock(return_value=True)
        panel._quality_control = lambda frame: (frame, 0.685, 0.510)

        for selections, maximum, failure in (
            ([("high", False)], 3, None),
            ([("high", True), ("low", False), ("high", False)], 3, None),
            ([("high", True), ("low", True)], None, None),
            ([("high", True), ("low", False), ("high", True)], None, "after restoring high quality"),
        ):
            with self.subTest(selections=selections, maximum=maximum):
                entry = ProductionEntry(HomeBuilding.COOKING_SHOP, "rolled_omelette", 10, scheduled=7)
                steps = Mock()
                red_checks = iter(red for _, red in selections)

                def refresh(_recipe, priority):
                    steps.switch(priority)
                    return priority

                def has_red(frame):
                    steps.check_red(frame)
                    return next(red_checks)

                panel.refresh_quality = Mock(side_effect=refresh)
                panel.has_red_ingredient_count = Mock(side_effect=has_red)

                def enqueue(recipe, remaining, *, selection_ok, **_kwargs):
                    steps.enqueue(remaining)
                    self.assertTrue(selection_ok("high"))
                    self.assertFalse(selection_ok("low"))
                    assert maximum is not None
                    return StartedBatch(0, maximum, 0)

                panel.start_batch = Mock(side_effect=enqueue)
                if failure:
                    with self.assertRaisesRegex(HomeReadError, failure):
                        self.runner._schedule_in_building(panel, entry)
                else:
                    self.runner._schedule_in_building(panel, entry)
                expected = []
                for priority, _ in selections:
                    expected.extend((call.switch(priority), call.check_red(priority)))
                if maximum is not None:
                    expected.append(call.enqueue(3))
                self.assertEqual(steps.mock_calls, expected)
                self.assertEqual(entry.scheduled, 7 + (maximum or 0))
                self.assertEqual(entry.status is ProductionStatus.OUT_OF_MATERIALS, maximum is None and failure is None)

    def test_next_cooking_batch_refreshes_after_the_previous_batch_is_queued(self):
        panel = self.building(HomeBuilding.COOKING_SHOP)
        panel.open_recipe = Mock()

        for colors, collections, shortage in (
            ([False, False, False], [False, False], False),
            ([False, True, True], [False, False], True),
            ([False, True, False], [False, False], False),
            ([False, True, True, False, False], [False, True, False], False),
        ):
            with self.subTest(colors=colors, collections=collections):
                entry = ProductionEntry(HomeBuilding.COOKING_SHOP, "rolled_omelette", 5)
                steps = Mock()
                red_checks = iter(colors)
                self.runner._make_room = Mock(side_effect=[(object(), collected) for collected in collections])

                def refresh(_recipe, priority):
                    steps.switch(priority, entry.scheduled)
                    return priority

                def has_red(frame):
                    steps.check_red(frame, entry.scheduled)
                    return next(red_checks)

                def enqueue(recipe, remaining, **_kwargs):
                    actual = min(remaining, 3)
                    steps.queued(actual)
                    return StartedBatch(0, actual, 0)

                panel.refresh_quality = Mock(side_effect=refresh)
                panel.has_red_ingredient_count = Mock(side_effect=has_red)
                panel.start_batch = Mock(side_effect=enqueue)
                self.runner._schedule_in_building(panel, entry)

                expected = [
                    call.switch("high", 0),
                    call.check_red("high", 0),
                    call.queued(3),
                    call.switch("low", 3),
                    call.check_red("low", 3),
                    call.switch("high", 3),
                    call.check_red("high", 3),
                ]
                if len(colors) > 3:
                    expected.extend(
                        (
                            call.switch("low", 3),
                            call.check_red("low", 3),
                            call.switch("high", 3),
                            call.check_red("high", 3),
                        )
                    )
                if not shortage:
                    expected.append(call.queued(2))
                self.assertEqual(steps.mock_calls, expected)
                self.assertEqual(entry.scheduled, 3 if shortage else 5)
                self.assertEqual(entry.status is ProductionStatus.OUT_OF_MATERIALS, shortage)

    def test_station_stops_switching_quality_after_its_last_batch(self):
        panel = self.building(HomeBuilding.COOKING_SHOP)
        entry = ProductionEntry(HomeBuilding.COOKING_SHOP, "rolled_omelette", QUEUE_CAPACITY + 1)
        self.runner._make_room = Mock(return_value=(object(), False))
        panel.open_recipe = Mock()
        panel.refresh_quality = Mock()
        panel.has_red_ingredient_count = Mock(return_value=False)

        panel.start_batch = Mock(return_value=StartedBatch(0, 1, 0))
        self.runner._schedule_in_building(panel, entry)

        expected = ["high", "low"] * (QUEUE_CAPACITY - 1) + ["high"]
        self.assertEqual(panel.refresh_quality.call_args_list, [call(entry.recipe, mode) for mode in expected])
        self.assertEqual(entry.scheduled, QUEUE_CAPACITY)

    def test_ordinary_recipe_with_red_ingredients_skips_max(self):
        panel = self.building(HomeBuilding.WORKSHOP)
        entry = ProductionEntry(HomeBuilding.WORKSHOP, ORNAMENT, 10)
        frame = object()
        self.runner._make_room = Mock(return_value=(frame, False))
        panel.open_recipe = Mock(return_value=frame)
        panel.refresh_quality = Mock()
        panel.has_red_ingredient_count = Mock(return_value=True)
        panel.start_batch = Mock()

        self.runner._schedule_in_building(panel, entry)
        panel.open_recipe.assert_called_once_with(frame, entry.recipe)
        panel.has_red_ingredient_count.assert_called_once_with(frame)
        panel.refresh_quality.assert_not_called()
        panel.start_batch.assert_not_called()
        self.assertIs(entry.status, ProductionStatus.OUT_OF_MATERIALS)

    def test_red_ingredients_after_max_use_the_shortage_flow(self):
        for building, recipe_key, qualities in (
            (HomeBuilding.WEAVERY, "cloud_cotton_cloth", []),
            (HomeBuilding.COOKING_SHOP, "warming_stew", ["high", "low"]),
        ):
            with self.subTest(building=building):
                panel = self.building(building)
                frame, low = object(), object()
                entry = ProductionEntry(building, recipe_key, 1)
                self.runner._make_room = Mock(return_value=(frame, False))
                panel.open_recipe = Mock(return_value=frame)
                panel.refresh_quality = Mock(side_effect=[frame, low])
                panel.has_red_ingredient_count = Mock(side_effect=lambda value: value is low)
                panel._wait_quantity_preview = Mock(return_value=(frame, 0))
                self.task.click = Mock()

                self.runner._process_building(panel, entry)

                self.task.click.assert_called_once_with(0.865, QUANTITY_ROW_Y, after_sleep=0.4)
                self.assertEqual(
                    panel.refresh_quality.call_args_list, [call(entry.recipe, quality) for quality in qualities]
                )
                self.assertEqual(entry.scheduled, 0)
                self.assertIs(entry.status, ProductionStatus.OUT_OF_MATERIALS)

    def test_load_config_keeps_numbers_and_discards_legacy_mode_and_placeholders(self):
        saved = {"product": ORNAMENT, "quantity": 3, "maximum": True}
        partial = {**empty_production_row(), "building": HomeBuilding.WORKBENCH}
        retired = [
            {"building": HomeBuilding.WORKBENCH, "product": recipe_key, "quantity": 5}
            for recipe_key in ("shalulu_ritual_weapon", "shalulu_ritual_bonfire", "world_tree_wedge")
        ]
        retired.append({"building": HomeBuilding.COOKING_POT, "product": "tomato_baked_eggs", "quantity": 2})
        retired.extend(
            [
                {**empty_production_row(), "building": "elemental_kiln"},
                {"building": "elemental_kiln", "product": "void_iron_ore", "quantity": 9},
                {"product": "hard_stone", "quantity": 4},
            ]
        )
        with TemporaryDirectory() as folder, patch.object(Config, "config_folder", folder):
            path = Path(folder, "HomeProductionTask.json")
            legacy_rows = [
                {**saved, "continuous": True},
                *retired,
                {**empty_production_row(), "continuous": False},
                partial,
            ]
            path.write_text(json.dumps({QUEUE_KEY: legacy_rows}), encoding="utf-8")
            self.task.load_config()
            self.assertEqual(self.queue_config[QUEUE_KEY], [saved, partial])
            self.assertEqual(
                json.loads(path.read_text(encoding="utf-8")),
                {QUEUE_KEY: [saved, partial], self.task.repeat_config_key: False},
            )

    def test_editor_removal_and_native_reset_clear_saved_queue_and_old_progress(self):
        app = QApplication.instance() or QApplication(["test", "-platform", "offscreen"])
        with (
            TemporaryDirectory() as folder,
            patch.object(Config, "config_folder", folder),
            patch.object(config_form, "config_editor", config_form.config_editor),
            patch.object(cascade_dropdown_patch, "_PATCH_INSTALLED", False),
        ):
            cascade_dropdown_patch.install_cascade_dropdown_patch()
            self.task.load_config()
            row = {**empty_production_row(), "building": HomeBuilding.WORKSHOP, "product": ORNAMENT}
            self.queue_config[QUEUE_KEY] = [row]
            self.task._publish_progress([ProductionEntry(HomeBuilding.WORKSHOP, ORNAMENT, 1, scheduled=1)])
            self.task.info["1. 灵角摆饰"] = "1 / 1"
            detail = TaskDetail()
            detail.show_task(self.task, is_trigger=False)
            self.addCleanup(app.processEvents)
            self.addCleanup(detail.deleteLater)
            assert detail.form is not None
            editor = detail.form.config_widget_by_key[QUEUE_KEY]
            switch = detail.form.config_widget_by_key[self.task.repeat_config_key]
            self.assertIsInstance(switch, SwitchEditor)
            self.assertFalse(switch.switch_button.isChecked())
            switch.switch_button.click()
            self.assertTrue(self.task.config[self.task.repeat_config_key])
            self.assertEqual(editor._entries[0].quantity.value(), 1)
            editor.add_button.click()
            self.assertEqual(len(editor._entries), 2)
            self.assertEqual(self.queue_config[QUEUE_KEY], [row])
            self.assertFalse(editor.add_button.isEnabled())
            editor._entries[1].remove.click()
            self.assertEqual(self.task.info["1. 灵角摆饰"], "1 / 1")

            editor._entries[0].remove.click()
            self.assertEqual(self.queue_config[QUEUE_KEY], [])
            self.assertFalse(self.task.info)
            placeholder = editor._entries[0]
            submenu = {action.text(): action.menu() for action in placeholder.recipe.menu.actions()}
            workbench, workshop = submenu["工作台"], submenu["工作室"]
            self.assertEqual([workbench.title(), workshop.title()], ["工作台", "工作室"])
            self.assertEqual(len(submenu["磨坊"].actions()), 7)
            self.assertIn(
                (HomeBuilding.COOKING_POT, "golden_wheat_bread"),
                [action.data() for action in submenu["烹饪锅"].actions()],
            )
            self.assertIn(
                (HomeBuilding.COOKING_SHOP, "rolled_omelette"),
                [action.data() for action in submenu["料理铺"].actions()],
            )
            self.assertEqual(
                {action.data()[1] for action in submenu["熔炉"].actions()},
                {"charcoal", "wind_copper_ingot", "bronze_ingot", "dust_stone_brick"},
            )
            self.assertNotIn((HomeBuilding.WORKBENCH, ORNAMENT), [action.data() for action in workbench.actions()])
            ornament = next(
                action for action in workshop.actions() if action.data() == (HomeBuilding.WORKSHOP, ORNAMENT)
            )
            workshop.menuAction().hover()
            self.assertEqual(self.queue_config[QUEUE_KEY], [])
            changes = []
            editor.value_changed.connect(changes.append)
            ornament.trigger()
            self.assertEqual(changes, [[row]])
            self.assertEqual(placeholder.recipe.currentText(), "工作室 / 灵角摆饰")
            self.assertTrue(ornament.isChecked())
            self.assertEqual(placeholder.quantity.buttonSymbols(), QSpinBox.ButtonSymbols.NoButtons)
            placeholder.quantity_field.plus_button.click()
            self.assertEqual(self.queue_config[QUEUE_KEY][0]["quantity"], MAX_REQUESTED_QUANTITY)
            placeholder.quantity_field.minus_button.click()
            self.assertEqual(self.queue_config[QUEUE_KEY][0]["quantity"], 1)
            self.task._publish_progress([ProductionEntry(HomeBuilding.WORKSHOP, ORNAMENT, 1, scheduled=1)])
            self.task.info["1. 灵角摆饰"] = "1 / 1"
            detail.reset_button.click()
            placeholder.quantity.setValue(2)
            path = Path(folder, "HomeProductionTask.json")
            self.assertEqual(
                json.loads(path.read_text(encoding="utf-8")), {QUEUE_KEY: [], self.task.repeat_config_key: False}
            )
            self.assertFalse(switch.switch_button.isChecked())
            self.assertEqual(self.task.production_progress, ())
            self.assertFalse(self.task.info)
            self.assertEqual(len(editor._entries), 1)
            self.assertEqual(editor._entries[0].recipe.currentIndex(), -1)

    def test_named_plan_restores_priority_quantity_and_repeat_after_reset(self):
        app = QApplication.instance() or QApplication(["test", "-platform", "offscreen"])
        with (
            TemporaryDirectory() as folder,
            patch.object(Config, "config_folder", folder),
            patch.object(production_queue_editor, "PRODUCTION_PLANS_FILE", Path(folder, "production_plans.json")),
            patch.object(production_queue_editor, "choose_plan_name", return_value="常用"),
            patch.object(config_form, "config_editor", config_form.config_editor),
            patch.object(cascade_dropdown_patch, "_PATCH_INSTALLED", False),
        ):
            cascade_dropdown_patch.install_cascade_dropdown_patch()
            self.task.load_config()
            self.queue_config[QUEUE_KEY] = [
                {"building": HomeBuilding.WORKSHOP, "product": ORNAMENT, "quantity": 2},
                {"building": HomeBuilding.WORKBENCH, "product": "softwood_board", "quantity": 5},
            ]
            detail = TaskDetail()
            detail.show_task(self.task, is_trigger=False)
            self.addCleanup(app.processEvents)
            self.addCleanup(detail.deleteLater)
            assert detail.form is not None
            editor = detail.form.config_widget_by_key[QUEUE_KEY]
            switch = detail.form.config_widget_by_key[self.task.repeat_config_key]
            editor.load_button.click()
            self.assertEqual(editor.message.text(), "尚未保存生产方案。")
            editor._entries[1].more_menu.actions()[0].trigger()
            saved = list(self.queue_config[QUEUE_KEY])
            self.assertEqual(saved[0]["product"], "softwood_board")
            switch.switch_button.click()
            editor.save_button.click()
            saved_plan = {"常用": {"queue": saved, "repeat": True}}
            self.assertEqual(json.loads(editor.plans_file.read_text(encoding="utf-8")), saved_plan)

            editor._entries[0].quantity.setValue(10)
            with patch.object(production_queue_editor, "confirm_overwrite", return_value=False) as confirm:
                editor.save_button.click()
                confirm.assert_called_once_with(editor, "常用")
            self.assertEqual(json.loads(editor.plans_file.read_text(encoding="utf-8")), saved_plan)
            detail.reset_button.click()
            self.assertEqual(self.queue_config[QUEUE_KEY], [])
            self.assertFalse(switch.switch_button.isChecked())
            editor.load_button.click()
            self.assertEqual(self.queue_config[QUEUE_KEY], saved)
            self.assertTrue(switch.switch_button.isChecked())

            legacy_rows = [{**row, "continuous": True} for row in saved]
            legacy_rows.insert(1, {"building": HomeBuilding.WORKBENCH, "product": "world_tree_wedge", "quantity": 1})
            editor.plans_file.write_text(json.dumps({"常用": {"queue": legacy_rows}}), encoding="utf-8")
            editor.load_button.click()
            self.assertEqual(self.queue_config[QUEUE_KEY], saved)
            self.assertFalse(switch.switch_button.isChecked())
            self.assertEqual(editor._entries[0].quantity.value(), 5)
            self.assertEqual(editor._entries[1].quantity.value(), 2)
            self.task._publish_progress([ProductionEntry(HomeBuilding.WORKBENCH, "softwood_board", 5, scheduled=5)])
            editor.load_button.click()
            self.assertEqual(self.task.production_progress, ())
            self.assertEqual(editor._entries[0].quantity.value(), 5)

            editor.plans_file.write_text('{"常用":{"queue":[]}}', encoding="utf-8")
            editor.load_button.click()
            self.assertIn("格式有误", editor.message.text())
            self.assertEqual(self.queue_config[QUEUE_KEY], saved)

    def test_recipe_location_uses_the_icon_and_verifies_each_candidate(self):
        panel = self.building(HomeBuilding.COOKING_SHOP)
        frame = object()
        weaker = Box(560, 350, 52, 40, confidence=0.82)
        stronger = Box(688, 350, 52, 40, confidence=0.96)
        panel._words = Mock(side_effect=AssertionError("Recipe locations must not use OCR"))
        self.task.click_box = Mock()
        panel.wait_view = Mock(side_effect=[HomeReadError("Different recipe"), frame])
        with patch("src.home.production.find_recipe_cards", return_value=[stronger, weaker]) as find:
            self.assertIs(panel._select_visible_recipe(frame, HOME_RECIPES["small_popo_cake"]), frame)
        find.assert_called_once_with(frame, HOME_RECIPES["small_popo_cake"], HomeBuilding.COOKING_SHOP)
        self.assertEqual(
            self.task.click_box.call_args_list, [call(stronger, after_sleep=0), call(weaker, after_sleep=0)]
        )

    def test_cooking_searches_the_open_page_before_looking_for_the_all_tab(self):
        panel = self.building(HomeBuilding.COOKING_SHOP)
        recipe = HOME_RECIPES["wheat_and_thigh_layers"]
        initial, all_recipes, selected = np.zeros((1080, 1920, 3), dtype=np.uint8), object(), object()
        tab = Box(688, 165, 32, 34)
        all_click = call(704 / 1920, 182 / 1080, after_sleep=0.45)
        panel.on_recipe = Mock(return_value=False)
        self.task.find_one = Mock(return_value=tab)
        panel._words = Mock(side_effect=AssertionError("Tab locations must not use OCR"))
        self.task.click = Mock()
        panel.next_frame = Mock(return_value=all_recipes)
        panel._search_recipe_panel = Mock(return_value=selected)
        self.assertIs(panel.open_recipe(initial, recipe), selected)
        self.task.find_one.assert_not_called()
        self.task.click.assert_not_called()
        panel._search_recipe_panel.assert_called_once_with(initial, recipe, selection_checked=True)

        panel._search_recipe_panel.reset_mock()
        panel._search_recipe_panel.side_effect = [None, selected]
        self.assertIs(panel.open_recipe(initial, recipe), selected)
        self.assertEqual(self.task.find_one.call_args.args, (RECIPE_TAB_FEATURES["all_recipes"],))
        self.assertEqual(self.task.click.call_args_list, [all_click])
        self.assertEqual(
            panel._search_recipe_panel.call_args_list,
            [call(initial, recipe, selection_checked=True), call(all_recipes, recipe)],
        )

        self.task.click.reset_mock()
        self.task.find_one.return_value = None
        panel._search_recipe_panel.side_effect = [None]
        with self.assertRaisesRegex(RecipeNotFoundError, "all_recipes"):
            panel.open_recipe(initial, recipe)
        self.task.click.assert_not_called()

    def test_recipe_search_scrolls_by_visible_rows_and_checks_the_bottom_page(self):
        first = np.full((64, 96, 3), 40, dtype=np.uint8)
        middle = first.copy()
        middle[13:28, 28:52] = 170
        last = first.copy()
        last[30:52, 26:43] = 200
        initial = object()
        for building, recipe_key, tabbed, page_scroll in (
            (HomeBuilding.COOKING_SHOP, "small_popo_cake", True, -18),
            (HomeBuilding.MILL, "salt", False, -16),
            (HomeBuilding.RESONANCE, "unopened_special_memory", True, -16),
            (HomeBuilding.SMELTERY, "charcoal", False, -21),
        ):
            with self.subTest(building=building):
                panel = self.building(building)
                panel.on_recipe = Mock(return_value=False)
                panel._select_visible_recipe = Mock(return_value=None)
                panel.next_frame = Mock(side_effect=[last, middle, first, first.copy(), first, last, last.copy()])
                self.task.scroll_relative = Mock()

                self.assertEqual(building.has_recipe_tabs, tabbed)
                self.assertIsNone(panel._search_recipe_panel(initial, HOME_RECIPES[recipe_key]))
                up = call(0.46, 0.49, 90, after_sleep=0.35)
                down = call(0.46, 0.49, page_scroll, after_sleep=0.30)
                self.assertEqual(self.task.scroll_relative.call_args_list, [up, up, up, down, down])
                self.assertEqual(panel._select_visible_recipe.call_count, 3)
                self.assertIs(panel._select_visible_recipe.call_args.args[0], last)

    def test_resonance_searches_the_open_all_page_without_switching_tabs(self):
        panel = self.building(HomeBuilding.RESONANCE)
        recipe = HOME_RECIPES["precious_starbond_card"]
        initial, selected = object(), object()
        panel.on_recipe = Mock(return_value=False)
        panel._words = Mock()
        self.task.click = Mock()
        panel._search_recipe_panel = Mock(return_value=selected)
        self.assertIs(panel.open_recipe(initial, recipe), selected)
        panel._search_recipe_panel.assert_called_once_with(initial, recipe, selection_checked=True)

        panel._search_recipe_panel.reset_mock()
        panel._search_recipe_panel.return_value = None
        with self.assertRaisesRegex(RecipeNotFoundError, "Recipe details"):
            panel.open_recipe(initial, recipe)
        panel._search_recipe_panel.assert_called_once_with(initial, recipe, selection_checked=True)
        panel._words.assert_not_called()
        self.task.click.assert_not_called()

    def test_cooking_quantity_retries_with_more_margin_when_ocr_misses_the_digit(self):
        self.worker._text = Mock(side_effect=["", "1"])
        self.assertEqual(self.worker._quantity(None), 1)
        self.assertEqual(
            self.worker._text.call_args_list,
            [call(None, (0.730, 0.747, 0.797, 0.789)), call(None, (0.730, 0.735, 0.798, 0.789))],
        )

    def test_grid_uses_first_valid_frame_even_when_target_is_absent(self):
        grid = cv2.imread("ok_templates/home_buildings_idle.png")
        book = cv2.imread("ok_templates/home_recipes_workbench_default_0.png")
        assert grid is not None and book is not None
        # The tab is already visible while the recipe book still covers the middle columns.
        closing = grid.copy()
        closing[:, 490:1490] = book[:, 490:1490]
        for kind, expected in ((HomeBuilding.COOKING_POT, {(0, 1)}), (HomeBuilding.FURNACE, set())):
            with self.subTest(building=kind):
                panel = self.building(kind)
                self.task.find_one = Mock(side_effect=[None, True, True])
                frames = iter([None, np.zeros_like(grid), closing, grid, "unused"])
                self.task.loop = Mock(return_value=frames)
                panel._words = Mock(side_effect=AssertionError("A visible icon needs no building name"))
                self.assertEqual(set(panel.nav.cards(panel.building)), expected)
                self.assertEqual(next(frames), "unused")

    def test_unchanged_queue_cannot_confirm_a_new_batch(self):
        entry = ProductionEntry(HomeBuilding.WORKSHOP, ORNAMENT, 2)
        panel = self.worker
        self.task.loop = Mock(return_value=[object(), object()])
        self.task.sleep = Mock()
        self.task.click = Mock()
        self.task.next_frame = Mock(return_value=object())
        panel.on_building = Mock(return_value=True)
        panel.open_recipe = Mock()
        panel.has_red_ingredient_count = Mock(return_value=False)
        panel.count_idle_slots = Mock(return_value=3)
        panel.slot_quantity = Mock(return_value=2)
        panel._wait_quantity_preview = Mock(return_value=(object(), 2))
        self.runner._make_room = Mock(return_value=(object(), False))
        with patch("src.home.queue.ProductionPanel", return_value=panel):
            self.runner.produce(entry)
        self.assertIs(entry.status, ProductionStatus.UNCONFIRMED)
        self.assertFalse(entry.needs_batch)
        self.assertEqual(entry.scheduled, 0)
        self.assertEqual(self.task.click.call_args_list.count(call(0.820, 0.839)), 1)
        panel.slot_quantity.assert_not_called()

    def test_new_batch_reads_only_the_newly_occupied_slot(self):
        panel = self.building(HomeBuilding.MILL)
        entry = ProductionEntry(HomeBuilding.MILL, "tomato_sauce", 1)
        preview, unchanged, transitioning, stable = (object() for _ in range(4))
        panel._require_building = Mock()
        panel.count_idle_slots = Mock(side_effect=[3, 3, 2, 2])
        panel.slot_quantity = Mock(return_value=1)
        panel._wait_quantity_preview = Mock(return_value=(preview, 1))
        self.task.loop = Mock(return_value=[unchanged, transitioning, stable])
        self.task.sleep = Mock()
        self.task.click = Mock()
        self.runner._enqueue_in_building(panel, entry)
        self.assertEqual(entry.scheduled, 1)
        panel.slot_quantity.assert_called_once_with(stable, 1)

    def test_waits_for_a_preexisting_batch_to_finish_when_the_queue_is_full(self):
        panel = self.building(HomeBuilding.WORKSHOP)
        frame = object()
        panel.wait_queue = Mock(return_value=(frame, 0))
        self.task.wait_click_feature = Mock(return_value=False)
        self.task.box_of_screen = Mock()
        self.assertEqual(self.runner._make_room(panel), (None, False))
        panel.wait_queue.assert_called_once_with("production queue slots")
        self.task.wait_click_feature.assert_called_once_with(
            FeatureList.home_hatch_collect,
            box=self.task.box_of_screen.return_value,
            time_out=0.25,
            raise_if_not_found=False,
            after_sleep=0,
        )

    def test_one_click_confirms_multiple_finished_batches_collected_at_the_cooking_shop(self):
        panel = self.building(HomeBuilding.COOKING_SHOP)
        frames = [object() for _ in range(5)]
        self.task.loop = Mock(side_effect=[frames[:2], frames[2:]])
        panel._require_building = Mock()
        panel.count_idle_slots = Mock(side_effect=[0, 0, 0, 2, 2])
        self.task.wait_click_feature = Mock(return_value=True)
        self.task.box_of_screen = Mock()
        self.task.sleep = Mock()
        panel.slot_quantity = Mock()

        self.assertEqual(self.runner._make_room(panel), (frames[-1], True))
        self.task.wait_click_feature.assert_called_once_with(
            FeatureList.home_hatch_collect,
            box=self.task.box_of_screen.return_value,
            time_out=0.25,
            raise_if_not_found=False,
            after_sleep=0,
        )
        panel.slot_quantity.assert_not_called()

    def test_worker_tries_both_visible_buildings_when_the_first_is_busy(self):
        entry = ProductionEntry(HomeBuilding.WORKBENCH, "softwood_board", 2)
        first, next_tile, refreshed = (object() for _ in range(3))
        nav = self.runner.nav
        self.task.next_frame = Mock(return_value=object())
        nav.on_building = Mock(return_value=False)
        nav.ensure_list = Mock()
        nav.scroll = Mock(return_value=True)
        nav.cards = Mock(side_effect=[{(1, 0): first, (0, 0): next_tile}, {(0, 0): refreshed}])
        nav.open = Mock()
        outcomes = iter((ProductionStatus.BUSY, None))

        def schedule(panel, row):
            self.assertIs(row, entry)
            self.assertIs(panel.building, entry.building)
            row.status = next(outcomes)
            if row.status is None:
                row.scheduled = row.quantity

        self.runner._process_building = Mock(side_effect=schedule)
        self.runner.produce(entry)
        self.assertFalse(entry.needs_batch)
        self.assertEqual(nav.open.call_args_list, [call(entry.building, first), call(entry.building, refreshed)])
        self.assertEqual(nav.cards.call_count, 2)
        nav.scroll.assert_not_called()

    def test_scan_falls_back_to_the_top_only_after_checking_the_current_page(self):
        entry = ProductionEntry(HomeBuilding.WORKSHOP, ORNAMENT, 1)
        self.task.next_frame = Mock(return_value=object())
        nav = self.runner.nav
        nav.on_building = Mock(return_value=False)
        nav.ensure_list = Mock()
        target = object()
        calls = Mock()
        calls.tiles.side_effect = [{}, {}, {(1, 0): target}]
        calls.scroll.side_effect = [False, True, False]
        nav.cards = calls.tiles
        nav.scroll = calls.scroll
        nav.open = calls.open
        self.runner._process_building = Mock(side_effect=lambda panel, row: setattr(row, "scheduled", row.quantity))
        self.runner.produce(entry)
        self.assertFalse(entry.needs_batch)
        self.assertEqual(
            calls.mock_calls,
            [
                call.tiles(entry.building),
                call.scroll(down=False),
                call.scroll(down=False),
                call.tiles(entry.building),
                call.scroll(down=True),
                call.tiles(entry.building),
                call.open(entry.building, target),
            ],
        )

    def test_scan_moves_down_without_rechecking_the_current_top_page(self):
        nav = self.runner.nav
        nav.cards = Mock(side_effect=[{}, {}])
        nav.scroll = Mock(side_effect=[True, False, True])
        self.assertEqual(list(self.runner._building_scan_pages(HomeBuilding.WORKSHOP)), [{}, {}])
        self.assertEqual(nav.scroll.call_args_list, [call(down=False), call(down=True), call(down=True)])

    def test_repeat_retries_missing_recipes_after_other_entries_in_original_order(self):
        task = self.task
        first = ProductionEntry(HomeBuilding.COOKING_SHOP, "wheat_and_thigh_layers", 1)
        second = ProductionEntry(HomeBuilding.WORKSHOP, ORNAMENT, 1)
        task.config[task.repeat_config_key] = True
        task._configured_entries = Mock(return_value=[first, second])
        task.loop = Mock(return_value=[None, None, None])
        task.sleep = Mock()
        events = []

        def produce(entry):
            events.append(entry.recipe)
            if events == [first.recipe]:
                entry.status = ProductionStatus.RECIPE_NOT_FOUND
            else:
                entry.scheduled += 1
                entry.status = None

        with patch.object(QueueRunner, "produce", side_effect=produce):
            task.run()
        self.assertEqual(events, [first.recipe, second.recipe, first.recipe])
        task.sleep.assert_called_once_with(8)

    def test_pause_and_cancellation_stay_on_the_running_task(self):
        entry = ProductionEntry(HomeBuilding.WORKSHOP, ORNAMENT, 1)
        self.task.loop = Mock(return_value=[None])
        self.task._paused = True
        self.task.executor.sleep.side_effect = TaskDisabledException()
        self.runner.produce = Mock()
        with self.assertRaises(TaskDisabledException):
            self.runner.run([entry], repeat=True, publish=Mock())
        self.task.executor.check_enabled.assert_called_once()
        self.task.executor.sleep.assert_called_once_with(0.1)
        self.runner.produce.assert_not_called()

    def test_cancellation_during_confirmation_is_not_a_read_failure(self):
        panel = self.worker
        self.task.click = Mock()
        panel._wait_quantity_preview = Mock(return_value=(object(), 1))
        panel.count_idle_slots = Mock(return_value=2)
        panel.wait_queue = Mock(side_effect=TaskDisabledException())
        with self.assertRaises(TaskDisabledException):
            panel.start_batch(HOME_RECIPES[ORNAMENT], 1, quantity_mode="maximum")
        self.assertEqual(self.task.click.call_args_list.count(call(0.820, 0.839)), 1)

    def test_disabled_repeat_checks_each_recipe_once_even_if_queues_are_busy(self):
        task = self.task
        first = ProductionEntry(HomeBuilding.COOKING_SHOP, "wheat_and_thigh_layers", 1)
        second = ProductionEntry(HomeBuilding.COOKING_SHOP, "warming_stew", 1)
        task._configured_entries = Mock(return_value=[first, second])
        task.loop = Mock(return_value=[None, None, None])
        task.sleep = Mock()
        with patch.object(
            QueueRunner, "produce", side_effect=lambda row: setattr(row, "status", ProductionStatus.BUSY)
        ) as produce:
            task.run()
        self.assertEqual(produce.call_args_list, [call(first), call(second)])
        task.sleep.assert_not_called()

    def test_queue_read_failure_requests_a_retry_without_remembering_the_building(self):
        panel = self.building(HomeBuilding.COOKING_SHOP)
        entry = ProductionEntry(HomeBuilding.COOKING_SHOP, "warming_stew", 2)
        self.runner._make_room = Mock(side_effect=HomeReadError("queue not available"))
        self.assertIsNone(self.runner._process_building(panel, entry))
        self.assertIs(entry.status, ProductionStatus.READ_FAILED)
        self.assertTrue(entry.needs_batch)

    def test_workbench_and_workshop_only_search_the_recipe_tab(self):
        initial, tab_frame = np.zeros((1080, 1920, 3), dtype=np.uint8), object()
        for building, recipe_key, tab in (
            (HomeBuilding.WORKBENCH, "soft_fleece_scarf", "merchandise"),
            (HomeBuilding.WORKBENCH, "large_seeking_totem", "adventure"),
            (HomeBuilding.WORKSHOP, ORNAMENT, "merchandise"),
            (HomeBuilding.WORKSHOP, "fengrang_compass", "adventure"),
        ):
            with self.subTest(building=building, recipe_key=recipe_key):
                panel = self.building(building)
                entry = ProductionEntry(building, recipe_key, 2)
                self.runner._make_room = Mock(return_value=(initial, False))
                panel.on_recipe = Mock(return_value=False)
                panel._search_recipe_panel = Mock(return_value=None)
                panel.next_frame = Mock(return_value=tab_frame)
                self.task.find_one = Mock(return_value=Box(898, 165, 36, 34))
                panel._words = Mock(side_effect=AssertionError("Tab locations must not use OCR"))
                self.task.click = Mock()
                self.runner._process_building(panel, entry)
                self.task.click.assert_called_once_with(916 / 1920, 182 / 1080, after_sleep=0.45)
                self.assertEqual(self.task.find_one.call_args.args, (RECIPE_TAB_FEATURES[tab],))
                panel._search_recipe_panel.assert_called_once_with(tab_frame, entry.recipe)
                self.assertIs(entry.status, ProductionStatus.RECIPE_NOT_FOUND)
                self.assertTrue(entry.needs_batch)

                self.task.find_one.return_value = None
                self.task.click.reset_mock()
                panel._search_recipe_panel.reset_mock()
                entry.status = None
                self.runner._process_building(panel, entry)
                self.task.click.assert_not_called()
                panel._search_recipe_panel.assert_not_called()
                self.assertIs(entry.status, ProductionStatus.RECIPE_NOT_FOUND)
                self.assertTrue(entry.needs_batch)

    def test_progress_counts_confirmed_quantities_and_stops_at_the_scheduled_goal(self):
        task = self.task
        self.queue_config[QUEUE_KEY] = [{"building": HomeBuilding.WORKSHOP, "product": ORNAMENT, "quantity": 2}]
        task.config[task.repeat_config_key] = True
        task.sleep = Mock()
        task.loop = Mock(return_value=[None, None, None])

        for batch_size, partial_updates in ((1, ["1 / 2 · 已排产"]), (2, [])):
            with self.subTest(batch_size=batch_size):

                def produce(entry):
                    self.assertTrue(entry.needs_batch)
                    entry.scheduled += batch_size

                self.info_updates.reset_mock()
                task.sleep.reset_mock()
                with patch.object(QueueRunner, "produce", side_effect=produce):
                    task.run()
                self.assertEqual(task.sleep.call_count, len(partial_updates))
                self.assertEqual(
                    [event.args[1] for event in self.info_updates.call_args_list],
                    ["0 / 2 · 待生产", *partial_updates, "2 / 2 · ✓ 已排产"],
                )

    def test_large_target_uses_a_numeric_goal_and_stops_scheduling_at_it(self):
        entry = ProductionEntry(HomeBuilding.WORKSHOP, ORNAMENT, MAX_REQUESTED_QUANTITY, scheduled=12)
        self.task._publish_progress([entry])
        self.assertEqual(self.task.production_progress[0][1:3], (f"12 / {MAX_REQUESTED_QUANTITY}", "已排产"))
        self.assertTrue(entry.needs_batch)
        entry.scheduled = MAX_REQUESTED_QUANTITY
        self.assertFalse(entry.needs_batch)

    def test_matching_open_building_can_be_reused_without_scanning(self):
        entry = ProductionEntry(HomeBuilding.WORKSHOP, ORNAMENT, 1)
        nav = self.runner.nav
        self.task.next_frame = Mock(return_value=object())
        nav.on_building = Mock(return_value=True)
        self.runner._process_building = Mock(side_effect=lambda panel, row: setattr(row, "scheduled", row.quantity))
        nav.ensure_list = Mock()
        nav.scroll = Mock()
        self.runner.produce(entry)
        self.assertFalse(entry.needs_batch)
        self.runner._process_building.assert_called_once()
        nav.ensure_list.assert_not_called()
        nav.scroll.assert_not_called()

    def test_opening_management_failure_does_not_scroll_or_click(self):
        nav = self.runner.nav
        self.task.next_frame = Mock(return_value=np.zeros((1080, 1920, 3), np.uint8))
        nav.on_building = Mock(return_value=False)
        nav.list_visible = Mock(return_value=False)
        nav.queue_visible = Mock(return_value=False)
        nav.scroll = Mock()
        self.task.click_box = Mock()
        for ui_ensure in (Mock(return_value=False), Mock(side_effect=PageNotFoundError("Unknown page"))):
            self.task.ui_ensure = ui_ensure
            entry = ProductionEntry(HomeBuilding.WORKSHOP, ORNAMENT, 1)
            self.runner.produce(entry)
            self.assertIs(entry.status, ProductionStatus.READ_FAILED)
            self.assertTrue(entry.needs_batch)
        nav.scroll.assert_not_called()
        self.task.click_box.assert_not_called()

    def test_missing_screenshot_is_a_production_read_error(self):
        panel = self.worker
        self.task.next_frame = Mock(return_value=None)
        scroll = Mock()
        with self.assertRaisesRegex(HomeReadError, "Screenshot timed out"):
            next(panel._scroll_views((0, 0, 1, 1), scroll, 1))
        scroll.assert_not_called()

    def test_max_batches_respect_the_remaining_target_and_never_open_materials(self):
        panel = self.worker
        frame = object()
        for remaining, previews, expected, extra_clicks, keys in (
            (700, [(frame, 500)], 500, [], []),
            (
                3,
                [(frame, 26), (frame, 3)],
                3,
                [call(0.765, QUANTITY_ROW_Y)],
                [call("3"), call("enter", after_sleep=0.4)],
            ),
            (10, [(frame, 1)], 1, [], []),
            (3, [(frame, 0)], 0, [], []),
            (
                3,
                [(frame, 26), (frame, 0)],
                0,
                [call(0.765, QUANTITY_ROW_Y)],
                [call("3"), call("enter", after_sleep=0.4)],
            ),
        ):
            with self.subTest(remaining=remaining, previews=previews):
                panel._wait_quantity_preview = Mock(side_effect=previews)
                self.task.click = Mock()
                self.task.send_key = Mock()
                panel.count_idle_slots = Mock(return_value=4)
                panel.wait_queue = Mock()
                recipe = HOME_RECIPES[ORNAMENT]
                clicks = [call(0.865, QUANTITY_ROW_Y, after_sleep=0.4), *extra_clicks]
                if expected:
                    result = panel.start_batch(recipe, remaining, quantity_mode="maximum")
                    self.assertEqual(result.quantity, expected)
                    clicks.append(call(0.820, 0.839))
                    panel.wait_queue.assert_called_once()
                else:
                    with self.assertRaises(InsufficientMaterials):
                        panel.start_batch(recipe, remaining, quantity_mode="maximum")
                    panel.wait_queue.assert_not_called()
                self.assertEqual(self.task.click.call_args_list, clicks)
                self.assertEqual(self.task.send_key.call_args_list, keys)

    def test_batch_rechecks_transient_queue_reads_before_clicking_start(self):
        panel = self.worker
        preview, retry = object(), object()
        self.task.loop = Mock(return_value=[retry])
        self.task.sleep = Mock()
        self.task.click = Mock()
        panel._wait_quantity_preview = Mock(return_value=(preview, 3))
        panel._quantity = Mock(return_value=3)
        panel.on_recipe = Mock(return_value=True)
        panel.has_red_ingredient_count = Mock(return_value=False)
        panel.count_idle_slots = Mock(side_effect=[HomeReadError("Could not read an occupied queue slot"), 2])
        panel.wait_queue = Mock()
        result = panel.start_batch(
            HOME_RECIPES[ORNAMENT], 3, quantity_mode="maximum", selection_ok=lambda f: f is retry
        )
        self.assertEqual((result.quantity, result.slot), (3, 2))
        self.task.loop.assert_called_once()
        self.assertEqual(panel.count_idle_slots.call_args_list, [call(preview), call(retry)])
        self.assertEqual(
            self.task.click.call_args_list, [call(0.865, QUANTITY_ROW_Y, after_sleep=0.4), call(0.820, 0.839)]
        )
        panel.wait_queue.assert_called_once()

    def test_queue_retry_cannot_start_a_batch_when_the_preview_quantity_changes(self):
        panel = self.worker
        preview, retry = object(), object()
        self.task.loop = Mock(return_value=[retry])
        self.task.sleep = Mock()
        self.task.click = Mock()
        panel._wait_quantity_preview = Mock(return_value=(preview, 3))
        panel._quantity = Mock(return_value=2)
        panel.on_recipe = Mock(return_value=True)
        panel.has_red_ingredient_count = Mock(return_value=False)
        panel.count_idle_slots = Mock(side_effect=HomeReadError("Could not read an occupied queue slot"))
        panel.wait_queue = Mock()

        with self.assertRaisesRegex(HomeReadError, "same production quantity"):
            panel.start_batch(HOME_RECIPES[ORNAMENT], 3, quantity_mode="maximum")
        panel.count_idle_slots.assert_called_once_with(preview)
        self.task.click.assert_called_once_with(0.865, QUANTITY_ROW_Y, after_sleep=0.4)
        panel.wait_queue.assert_not_called()

    def test_quantity_preview_waits_for_quantity_and_red_counts_to_settle(self):
        panel = self.worker
        frames = [(9, False), (3, True), (3, False), (3, False)]
        self.task.loop = Mock(return_value=frames)
        self.task.sleep = Mock()
        panel._quantity = lambda frame: frame[0]
        panel.has_red_ingredient_count = lambda frame: frame[1]
        self.assertEqual(panel._wait_quantity_preview(lambda _frame: True, limit=3), (frames[-1], 3))

    def test_red_counts_confirm_shortage_without_reading_or_changing_quantity(self):
        panel = self.worker
        frame = object()
        self.task.loop = Mock(return_value=[frame, frame])
        self.task.sleep = Mock()
        panel.has_red_ingredient_count = Mock(return_value=True)
        panel._quantity = Mock(side_effect=AssertionError("Red counts are sufficient evidence of a shortage"))
        self.assertEqual(panel._wait_quantity_preview(lambda _frame: True), (frame, 0))
        panel._quantity.assert_not_called()

    def test_red_ingredient_count_is_detected_in_the_actual_cooking_panel(self):
        frame = fixture_frame("ingredient_shortage.png", 1225, 335)
        for size in ((1920, 1080), (1280, 720)):
            with self.subTest(size=size):
                self.assertTrue(self.worker.has_red_ingredient_count(cv2.resize(frame, size)))
        # The tomatoes themselves are red as well. Their artwork must not trigger a shortage.
        frame[492:522, 1280:1420] = 0
        self.assertFalse(self.worker.has_red_ingredient_count(frame))

    def test_new_slot_reads_quantity_with_slash_recovery(self):
        panel = self.worker
        frame = np.zeros((1080, 1920, 3), dtype=np.uint8)
        for reads, completed, expected in (
            (["0/28"], False, 28),
            (["019", "0/9"], False, 9),
            (["92192", "92192"], True, 92),
            (["92192", "92192"], False, None),
        ):
            with self.subTest(reads=reads, completed=completed):
                panel._text = Mock(side_effect=reads)
                self.task.find_one = Mock(return_value=object() if completed else None)
                self.task.box_of_screen = Mock()
                self.assertEqual(panel.slot_quantity(frame, 2), expected)
                self.assertEqual(panel._text.call_args_list[0].args[0].shape, frame.shape)
                if len(reads) == 2:
                    self.assertNotEqual(panel._text.call_args_list[-1].args[0].shape, frame.shape)


class ProductionScreenTest(unittest.TestCase):
    def setUp(self):
        executor = screen_executor()
        # ty: ignore[invalid-argument-type]  ok-script 3.0.23 运行时接收拆分模板配置。
        executor.feature_set = FeatureSet(debug=False, coco_json=None, **config["template_matching"])
        self.task = HomeProductionTask(executor, Mock())
        self.task.lang = get_lang_accessor("zh_CN")

    def building(self, kind):
        return ProductionPanel(BuildingNavigator(self.task), kind)

    def test_templates_find_building_cells(self):
        for kind, filename, cell in (
            (HomeBuilding.WORKSHOP, "home_buildings_idle.png", (1, 2)),
            (HomeBuilding.FURNACE, "screenshot_20261127_221128.png", (1, 1)),
            (HomeBuilding.TANNING_TABLE, "screenshot_20261213_010652.png", (0, 0)),
            (HomeBuilding.SPINNING_WHEEL, "screenshot_20261213_010652.png", (0, 3)),
        ):
            with self.subTest(kind=kind):
                panel = self.building(kind)
                frame = cv2.imread(f"ok_templates/{filename}")
                self.task.loop = Mock(return_value=[frame])
                self.assertIn(cell, panel.nav.cards(panel.building))

    def test_free_slot_template_matches_all_four_furnace_slots(self):
        panel = self.building(HomeBuilding.FURNACE)
        frame = fixture_frame("ja_furnace.jpg", 60, 149)
        self.assertEqual(panel.count_idle_slots(frame), QUEUE_CAPACITY)

    def test_occupied_smeltery_needs_a_queue_and_no_conflicting_building(self):
        panel = self.building(HomeBuilding.SMELTERY)
        frame = fixture_frame("assigned_smeltery.png", 152, 312)
        self.assertTrue(panel.on_building(frame))
        self.assertFalse(self.building(HomeBuilding.FURNACE).on_building(frame))
        with patch.object(panel.nav, "queue_visible", return_value=False):
            self.assertFalse(panel.on_building(frame))
        for other in RECIPES_BY_BUILDING:
            if other != panel.building:
                self.assertFalse(self.building(other).on_building(frame), other)

    def test_returns_from_another_building_before_the_start_button_appears(self):
        panel = self.building(HomeBuilding.WORKSHOP)
        frame = fixture_frame("ja_furnace.jpg", 60, 149)
        # The title and icon can appear before the dark start button is drawn.
        frame[900:930, 1300:1600] = 230
        self.task.next_frame = Mock(return_value=frame)
        self.task.loop = Mock(return_value=[None, cv2.imread("ok_templates/home_buildings_idle.png")])
        self.task.send_key = Mock()
        self.task.ui_ensure = Mock(return_value=True)

        self.assertTrue(self.building(HomeBuilding.FURNACE).on_building(frame))
        self.assertFalse(panel.on_building(frame))
        panel.nav.ensure_list()
        self.task.send_key.assert_called_once_with("esc", after_sleep=0)
        self.task.ui_ensure.assert_not_called()

        self.task.next_frame.return_value = cv2.imread("ok_templates/home_buildings_idle.png")
        self.task.send_key.reset_mock()
        self.task.ui_ensure.reset_mock()
        panel.nav.ensure_list()
        self.task.send_key.assert_not_called()
        self.task.ui_ensure.assert_not_called()

    def test_returns_from_detail_with_only_the_shared_queue_template(self):
        panel = self.building(HomeBuilding.WORKSHOP)
        frame = fixture_frame("ja_furnace.jpg", 60, 149)
        self.task.next_frame = Mock(return_value=frame)
        self.task.loop = Mock(return_value=[None, cv2.imread("ok_templates/home_buildings_idle.png")])
        self.task.send_key = Mock()
        self.task.ui_ensure = Mock(return_value=True)

        self.assertTrue(panel.nav.queue_visible(frame))
        panel.nav.ensure_list()

        self.task.send_key.assert_called_once_with("esc", after_sleep=0)
        self.task.ui_ensure.assert_not_called()

    def test_furnace_recipes_use_the_first_card_row_without_a_tab(self):
        panel = self.building(HomeBuilding.FURNACE)
        self.task.lang = get_lang_accessor("ja_JP")
        frame = fixture_frame("ja_furnace.jpg", 60, 149)
        self.task.ocr = Mock(side_effect=AssertionError("Recipe verification must not use OCR"))
        self.task.click_box = Mock()
        self.task.scroll_relative = Mock()
        panel.wait_view = Mock(return_value=frame)

        self.assertTrue(panel.on_building(frame))
        self.assertFalse(self.building(HomeBuilding.WORKSHOP).on_building(frame))
        self.assertTrue(panel.on_recipe(frame, HOME_RECIPES["wind_copper_ingot"]))
        self.assertFalse(panel.on_recipe(frame, HOME_RECIPES["dust_stone_brick"]))
        panel.on_recipe = Mock(wraps=panel.on_recipe)
        self.assertIs(panel.open_recipe(frame, HOME_RECIPES["charcoal"]), frame)
        panel.on_recipe.assert_called_once_with(frame, HOME_RECIPES["charcoal"])
        self.task.click_box.assert_called_once()
        card = self.task.click_box.call_args.args[0]
        self.assertLess(card.center()[1] / 1080, 0.242)
        self.task.scroll_relative.assert_not_called()
