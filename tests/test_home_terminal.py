import json
import unittest
from collections import Counter
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
from unittest.mock import ANY, Mock, call, patch

import cv2
from ok import og
from ok.core.start_controller import StartController
from ok.ui.qt.kit.buttons import Button
from ok.ui.qt.kit.dialogs import Dialog
from ok.ui.qt.kit.inputs import NumberBox
from ok.ui.qt.tasks.tasks_page import task_status, visible_tasks
from PySide6.QtCore import QCoreApplication, QEvent, Qt
from PySide6.QtWidgets import QApplication, QLineEdit

from src.config import config
from src.data.home_orders import BACKPACK_ITEMS, ITEM_RECIPES
from src.gui.home_item_grid import KEY, matches_item
from src.gui.home_terminal_tab import HomeTerminalTab
from src.home.orders.board import BoardScan
from src.home.planner import Batch, Order, plan_items
from src.home.production import BatchUnconfirmed
from src.home.reading import HomeReadError
from src.home.scheduler import TerminalRunner
from src.home.terminal import Rule, TerminalState, TerminalStore, terminal_store
from src.home.workshop import Running, Workshop
from src.image.home_recipes import product_grade
from src.tasks.onetime.home_inventory_task import HomeInventoryTask, HomeProductionTask
from src.tasks.onetime.home_order_task import HomeOrderTask

WOOD, BOARD, CARVING = 300000, 350000, 1200001
STONE, BRICK = 301000, 351000


class TerminalPlanningTests(unittest.TestCase):
    def test_all_backpack_outputs_are_selectable_including_variants(self):
        self.assertEqual(len(ITEM_RECIPES), 324)
        for key, recipe in ITEM_RECIPES.items():
            with self.subTest(key=key):
                self.assertIn(key, BACKPACK_ITEMS)
                product = next(p for p in recipe.products if p.item.item_id == key)
                self.assertEqual(product.count, 1)
                plan = plan_items([Order(key, 3)], {})
                self.assertEqual(plan.production[key], 3)
                self.assertTrue(plan.missing)

    def test_exact_grade_does_not_spend_other_stacks(self):
        plan = plan_items([Order(9000102, 1)], {1400101: 100, 1400102: 4, 400102: 6})
        self.assertEqual(plan.used, {1400102: 4, 400102: 6})
        self.assertEqual(plan.production, {9000102: 1, 1400102: 2})
        self.assertFalse(plan.missing)
        frame = cv2.imread("ok_templates/home_recipes_cooking_shop_all_recipes_2_retake.png")
        assert frame is not None
        self.assertEqual(product_grade(frame), 1)
        self.assertEqual(product_grade(cv2.resize(frame, (1280, 720))), 1)

    def test_preview_is_extra_and_reserves_shared_materials(self):
        state = TerminalState()
        state.snapshot({CARVING: 50, BOARD: 3, WOOD: 6})
        self.assertEqual(state.preview(CARVING, 1).production, {CARVING: 1, BOARD: 2})
        self.assertEqual(state.preview(CARVING, 1).used, {WOOD: 6, BOARD: 3})
        self.assertFalse(state.requests)
        state.request(CARVING, 1)
        self.assertEqual(state.preview(BOARD, 1).missing, {WOOD: 3})
        self.assertEqual(state.stock, {CARVING: 50, BOARD: 3, WOOD: 6})

    def test_consume_each_gain_once_and_keep_negative_changes(self):
        state = TerminalState()
        state.snapshot({BOARD: 10, WOOD: 42})
        self.assertFalse(state.delta)
        state.request(BOARD, 3)
        state.request(BOARD, 4)
        state.running[BOARD] = 5
        state.snapshot({BOARD: 14})
        self.assertEqual(state.delta, {BOARD: 4, WOOD: -42})
        self.assertEqual(state.running, {BOARD: 1})
        self.assertEqual([(r.quantity, r.done) for r in state.requests], [(4, 1)])
        state.snapshot({BOARD: 11})
        self.assertEqual(state.delta, {BOARD: -3})
        self.assertEqual(state.running, {BOARD: 1})
        self.assertEqual([(r.quantity, r.done) for r in state.requests], [(4, 1)])
        state.snapshot({BOARD: 14})
        self.assertFalse(state.requests)
        self.assertFalse(state.running)

    def test_rules_use_strict_threshold_and_fixed_quantity_once_per_operation(self):
        state = TerminalState()
        state.rules = {BOARD: Rule(5, 2), BRICK: Rule(1, 3, False)}
        issued = set()
        state.replenish(issued)
        self.assertFalse(state.requests)
        state.snapshot({BOARD: 5})
        state.replenish(issued)
        self.assertFalse(state.requests)
        state.snapshot({BOARD: 1})
        state.replenish(issued)
        state.replenish(set())
        self.assertEqual([(r.item, r.quantity, r.source) for r in state.pending], [(BOARD, 2, "rule")])
        state.snapshot({BOARD: 3})
        state.replenish(issued)
        self.assertFalse(state.pending)
        state.replenish(set())
        self.assertEqual(len(state.pending), 1)

    def test_existing_requests_cover_order_deficit_and_keep_delivery_stock(self):
        state = TerminalState()
        state.snapshot({BOARD: 1, WOOD: 30})
        state.request(BOARD, 2)
        state.order({BOARD: 4}, kiln=False)
        self.assertEqual([(r.source, r.quantity) for r in state.pending], [("manual", 2), ("board", 1)])
        state.request(CARVING, 1)
        self.assertEqual(state.schedule().production, {BOARD: 8, CARVING: 1})
        state.snapshot({BOARD: 9, WOOD: 6})
        self.assertEqual(state.schedule().used, {BOARD: 5})
        self.assertEqual(state.stock[BOARD], 9)

    def test_cancel_clears_requests_and_reservations_preserving_rules(self):
        state = TerminalState()
        state.snapshot({})
        state.request(BOARD, 1)
        state.snapshot({BOARD: 1})
        state.rules[BRICK] = Rule(3, 5)
        state.order({BRICK: 3}, kiln=False)
        state.uncertain[BRICK] = 1
        state.running[BRICK] = 2
        state.cancel_pending()
        self.assertFalse(state.requests or state.uncertain or state.running or state.delivery)
        self.assertEqual(state.rules[BRICK].quantity, 5)
        self.assertTrue(state.stale)

    def test_chinese_only_phonetic_mixed_and_substring_search(self):
        for query in ("软木", "ruanmuban", "RMB", "ru木b", "rmuban", "mu b", "软m板"):
            self.assertTrue(matches_item("软木板", query, chinese=True), query)
        self.assertTrue(matches_item("軟木板", "rmb", chinese=True))
        self.assertTrue(matches_item("重建", "chongj", chinese=True))
        self.assertFalse(matches_item("软木板", "rmb", chinese=False))
        self.assertTrue(matches_item("Golden Wheat", "WHE", chinese=False))
        self.assertFalse(matches_item("软木板", "rmz", chinese=True))


class StoreTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = TerminalStore(Path(folder.name) / "home/terminal.json")

    def test_legacy_completed_requests_disappear_without_changing_partial_progress(self):
        with self.store.edit() as state:
            state.snapshot({BOARD: 8})
            state.rules[BOARD] = Rule(5, 2)
            state.request(BOARD, 4)
            state.snapshot({BOARD: 9})
        data = json.loads(self.store.path.read_text(encoding="utf8"))
        data["requests"].insert(0, {"item": BRICK, "quantity": 2, "source": "rule", "done": 2})
        self.store.path.write_text(json.dumps(data), encoding="utf8")
        self.assertEqual(self.store.read(), state)
        with self.store.edit() as update:
            update.snapshot({BOARD: 12})
        saved = json.loads(self.store.path.read_text(encoding="utf8"))
        self.assertEqual(saved["requests"], [])
        self.assertEqual(self.store.read().rules, state.rules)

    def test_legacy_delivery_count_is_not_permission_to_click_an_unknown_card(self):
        with self.store.edit() as state:
            state.order({BRICK: 70}, kiln=False, followup=[Order(BRICK, 70)])
        data = json.loads(self.store.path.read_text(encoding="utf8"))
        data.pop("delivery_orders")
        self.store.path.write_text(json.dumps(data), encoding="utf8")
        self.assertEqual(self.store.read().deliver_after, 0)
        self.assertEqual(self.store.read().delivery, {BRICK: 70})
        data["delivery_orders"] = [{"item": BRICK, "quantity": 71}]
        self.store.path.write_text(json.dumps(data), encoding="utf8")
        with self.assertRaises(ValueError):
            self.store.read()

    def test_atomic_roundtrip_and_failed_edit(self):
        with self.store.edit() as state:
            state.snapshot({WOOD: 26})
            state.snapshot({WOOD: 20})
            state.rules[BOARD] = Rule(15, 10)
            state.request(BOARD, 3)
            state.uncertain[BOARD] = 3
        self.assertEqual(TerminalStore(self.store.path).read(), state)
        with self.assertRaises(ValueError), self.store.edit() as update:
            update.snapshot({WOOD: -1})
        self.assertEqual(self.store.read(), state)
        self.store.path.write_text("broken", encoding="utf8")
        with self.assertRaises(ValueError), self.store.edit():
            self.fail("Corrupt state must not be overwritten")
        self.assertEqual(self.store.path.read_text(encoding="utf8"), "broken")

    def test_reject_invalid_persisted_inputs_before_triggering_production(self):
        with self.store.edit() as state:
            state.snapshot({WOOD: 21})
            state.rules[BOARD] = Rule(5, 4)
        valid = json.loads(self.store.path.read_text(encoding="utf8"))
        for invalid in (
            {"delta": {BOARD: "5"}},
            {"rules": {BOARD: {"threshold": 5, "quantity": 4, "enabled": "false"}}},
            {"updated": -1},
        ):
            with self.subTest(invalid=invalid):
                self.store.path.write_text(json.dumps(valid | invalid), encoding="utf8")
                with self.assertRaises(ValueError):
                    self.store.read()


class RunnerTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = TerminalStore(Path(temp.name) / "state.json")
        self.task = Mock(config={}, tr=str)
        self.task.loop.side_effect = lambda *a, **k: range(100)
        self.task.active_time.return_value = 1.0
        self.runner = TerminalRunner(self.task, self.store)
        self.claim = self.enterContext(patch("src.home.scheduler.claim_home"))
        self.scan = self.enterContext(patch("src.home.scheduler.HomeInventory")).return_value.scan
        self.worker = Mock()
        self.worker.remaining.return_value = 0
        self.worker.enqueue.side_effect = self._enqueue
        self.runner._open = Mock(return_value=self.worker)
        self.nav = Mock(MAX_SCROLLS=1)
        self.nav.cards.return_value = {(1, 0): Mock()}
        self.runner.nav = self.nav
        self.started = []

    def _enqueue(self, job, before_start):
        job = replace(job, quantity=min(3, job.quantity))
        before_start(job.quantity)
        self.started.append((job.item, job.quantity))
        return Running(job, 0, 0.0)

    def test_dependent_waves_merge_parallel_outputs_and_capped_batches(self):
        with self.store.edit() as state:
            state.snapshot({WOOD: 15, STONE: 6})
            state.request(CARVING, 1)
            state.request(BRICK, 2)
        self.scan.side_effect = [Counter({BOARD: 5, BRICK: 2}), Counter({CARVING: 1, BRICK: 2})]
        self.worker.remaining.side_effect = [1, 0, 0, 0, 0]
        self.runner.run()
        self.assertCountEqual(self.started[:3], [(BOARD, 3), (BOARD, 2), (BRICK, 2)])
        self.assertEqual(self.started[3:], [(CARVING, 1)])
        self.assertEqual(self.claim.call_count, 2)
        self.assertEqual(self.scan.call_args_list, [call(), call()])
        result = self.store.read()
        self.assertFalse(result.pending)
        self.assertFalse(result.running)
        self.assertEqual(result.delta, {BOARD: -5, CARVING: 1})

    def test_manual_refresh_collects_before_one_scan_and_applies_rules(self):
        with self.store.edit() as state:
            state.snapshot({BOARD: 51})
            state.rules[BOARD] = Rule(50, 1)
        events = []
        self.claim.side_effect = lambda task: events.append("claim")

        def scan():
            events.append("scan")
            return Counter({WOOD: 3}) if len(events) == 2 else Counter({BOARD: 1})

        self.scan.side_effect = scan
        task = HomeInventoryTask(Mock(), Mock(tr=str))
        with patch("src.tasks.onetime.home_inventory_task.TerminalRunner", return_value=self.runner) as runner:
            task.run()
        runner.assert_called_once_with(task)
        self.assertEqual(events, ["claim", "scan"])
        self.assertFalse(self.started)
        self.assertEqual(self.store.read().pending[0].item, BOARD)
        self.assertEqual(self.store.read().rules[BOARD], Rule(50, 1))

    def test_unconfirmed_click_survives_restart_and_never_fakes_credit(self):
        with self.store.edit() as state:
            state.snapshot({WOOD: 9})
            state.request(BOARD, 3)

        def fail(job, before_start):
            before_start(job.quantity)
            raise BatchUnconfirmed()

        self.worker.enqueue.side_effect = fail
        with self.assertRaises(BatchUnconfirmed):
            self.runner.run()
        state = self.store.read()
        self.assertEqual(state.stock, {WOOD: 9})
        self.assertEqual(state.uncertain, {BOARD: 3})
        self.scan.return_value = Counter({WOOD: 9})
        with self.assertRaises(HomeReadError):
            self.runner.run(refresh=True)
        self.worker.enqueue.assert_called_once()
        self.scan.return_value = Counter({BOARD: 3})
        self.runner.run(refresh=True)
        self.assertFalse(self.store.read().pending)
        self.worker.enqueue.assert_called_once()

    def test_ready_slot_without_positive_delta_stays_uncredited(self):
        with self.store.edit() as state:
            state.snapshot({WOOD: 9})
            state.request(BOARD, 3)
        self.scan.return_value = Counter({WOOD: 9})
        with self.assertRaises(HomeReadError):
            self.runner.run()
        self.assertEqual(self.store.read().running, {BOARD: 3})
        self.assertEqual(self.store.read().requests[0].done, 0)
        self.worker.enqueue.assert_called_once()

    def test_failed_scan_preserves_last_good_counts(self):
        with self.store.edit() as state:
            state.snapshot({WOOD: 18})
        self.scan.side_effect = HomeReadError()
        with self.assertRaises(HomeReadError):
            self.runner.run(refresh=True)
        self.assertEqual(self.store.read().stock, {WOOD: 18})
        self.assertTrue(self.store.read().stale)

    def test_order_issues_only_required_amount_and_shares_baseline(self):
        board = Mock()
        board.scan.side_effect = [BoardScan([Order(BRICK, 70)], 0), BoardScan([], 1)]
        self.scan.side_effect = [Counter({BRICK: 69, STONE: 3}), Counter({BRICK: 70})]
        with (
            patch("src.tasks.onetime.home_order_task.claim_home") as initial,
            patch("src.tasks.onetime.home_order_task.OrderBoard", return_value=board),
            patch("src.tasks.onetime.home_order_task.terminal_store", self.store),
            patch("src.tasks.onetime.home_order_task.TerminalRunner", return_value=self.runner),
        ):
            HomeOrderTask.run(self.task)
        initial.assert_called_once_with(self.task)
        self.claim.assert_not_called()
        self.assertEqual(self.scan.call_count, 1)
        self.assertFalse(self.started)
        self.assertEqual(self.store.read().pending[0].quantity, 1)
        board.scan.assert_called_once_with(ordinary=False, on_submit=ANY)
        self.assertFalse(self.store.read().stale)
        self.assertEqual(self.store.read().delivery, {BRICK: 70})

    def test_followup_reserves_full_accepted_cards_including_existing_stock(self):
        self.scan.return_value = Counter({BRICK: 69, STONE: 3})
        accepted = Order(BRICK, 70)
        self.runner.fulfil_orders([accepted, Order(BRICK, 900)], kiln=False, followup=True)
        state = self.store.read()
        self.assertEqual(state.delivery_orders, [accepted])
        self.assertEqual(state.deliver_after, 1)
        self.assertEqual(state.delivery, {BRICK: 70})
        self.assertEqual(state.pending[0].quantity, 1)

    def test_reopen_confirmed_wave_does_not_reissue(self):
        with self.store.edit() as state:
            state.snapshot({WOOD: 3})
            state.request(BOARD, 1)
        visit = self.runner.advance(threshold=0)
        self.assertGreater(visit.check_at, 0)
        self.assertEqual(len(self.store.read().slots), 1)
        self.worker.remaining.return_value = 1
        again = self.runner.advance(should_yield=lambda: False, wake=True)
        self.assertGreater(again.check_at, 0)
        self.worker.remaining.return_value = 0
        self.scan.return_value = Counter({BOARD: 1})
        self.runner.advance(should_yield=lambda: False, wake=True)
        self.assertFalse(self.store.read().pending)
        self.assertFalse(self.store.read().slots)
        self.assertEqual(self.started, [(BOARD, 1)])

    def test_ambiguous_delta_after_a_deferred_visit_needs_review(self):
        with self.store.edit() as state:
            state.snapshot({WOOD: 3})
            state.request(BOARD, 1)
        self.runner.advance(threshold=0)
        self.scan.return_value = Counter({BOARD: 2})
        with self.assertRaises(HomeReadError):
            self.runner.advance(should_yield=lambda: False, wake=True)
        state = self.store.read()
        self.assertTrue(state.running)
        self.assertFalse(state.slots)
        self.assertEqual(len(state.pending), 1)
        self.assertEqual(self.started, [(BOARD, 1)])

    def test_revisit_identifies_the_second_workbench_without_reissuing(self):
        with self.store.edit() as state:
            state.snapshot({WOOD: 3})
            state.request(BOARD, 1)
        self.runner.advance(threshold=0)
        first, second = Mock(), Mock()
        self.nav.cards.return_value = {(0, 0): first, (1, 1): second}
        self.worker.matches_slots.side_effect = [False, True]
        self.scan.return_value = Counter({BOARD: 1})
        del self.runner._open
        with patch("src.home.scheduler.Workshop", return_value=self.worker):
            self.runner.advance(wake=True)
        self.assertEqual([c.args[1] for c in self.nav.open.call_args_list], [first, second, second])
        self.assertFalse(self.store.read().pending)
        self.assertEqual(self.started, [(BOARD, 1)])

    def test_ambiguous_workbenches_do_not_collect_or_clear_the_receipt(self):
        with self.store.edit() as state:
            state.snapshot({WOOD: 3})
            state.request(BOARD, 1)
        self.runner.advance(threshold=0)
        before = self.store.read()
        self.nav.cards.return_value = {(0, 0): Mock(), (1, 1): Mock()}
        for match in (True, False):
            self.worker.matches_slots.return_value = match
            with self.subTest(match=match), self.assertRaises(HomeReadError):
                self.runner.advance(wake=True)
            self.assertEqual(self.store.read(), before)
        self.claim.assert_not_called()
        self.scan.assert_not_called()
        self.assertEqual(self.started, [(BOARD, 1)])

    def test_slot_match_requires_same_product_and_quantity_in_every_slot(self):
        panel = Mock()
        worker = Workshop(panel)
        rows = [Running(Batch(BOARD, 2, ()), 0, 0), Running(Batch(CARVING, 1, ()), 1, 0)]
        frame = object()
        panel.wait_queue.return_value = frame, 3
        self.assertFalse(worker.matches_slots(rows))
        panel.slot_quantity.assert_not_called()
        panel.wait_queue.return_value = frame, 2
        panel.slot_quantity.return_value = None
        with self.assertRaises(HomeReadError):
            worker.matches_slots(rows)
        with patch("src.home.workshop.detail_area"), patch("src.home.workshop.item_score") as score:
            panel.slot_quantity.side_effect = [2, 3, 2, 1, 2, 1]
            score.side_effect = [0.91, 0.91, 0.15, 0.91, 0.91]
            self.assertFalse(worker.matches_slots(rows))
            self.assertFalse(worker.matches_slots(rows))
            self.assertTrue(worker.matches_slots(rows))
            self.assertEqual(score.call_args.args[1], BACKPACK_ITEMS[CARVING].icon)

    def test_queue_order_is_idempotent(self):
        with self.store.edit() as state:
            state.snapshot({})
            self.assertTrue(state.queue_order("x", "1", BOARD, 1))
            self.assertFalse(state.queue_order("x", "2", BOARD, 1))
            state.snapshot({BOARD: 1})
        with self.store.edit() as state:
            self.assertTrue(state.queue_order("x", "1", BOARD, 1))
            self.assertFalse(state.pending)
            self.assertTrue(state.queue_order("x", "2", BOARD, 1))

    def test_empty_board_never_opens_inventory(self):
        with (
            patch("src.tasks.onetime.home_order_task.claim_home"),
            patch("src.tasks.onetime.home_order_task.OrderBoard") as board,
            patch("src.tasks.onetime.home_order_task.terminal_store", self.store),
        ):
            board.return_value.scan.return_value = BoardScan([], 0)
            HomeOrderTask.run(self.task)
        self.scan.assert_not_called()
        self.assertFalse(self.store.path.exists())

    def test_kiln_rechecks_actual_currency_before_consuming_anything(self):
        self.scan.return_value = Counter({303004: 9, 350006: 1})
        self.worker.particle_stock.return_value = 2
        self.assertEqual(self.runner.fulfil_orders([Order(353005, 1)], kiln=True), 0)
        self.worker.particle_stock.assert_called_once_with(ITEM_RECIPES[303007], 3)
        self.worker.enqueue.assert_not_called()
        self.claim.assert_not_called()

    def test_no_available_slots_do_not_trigger_another_scan(self):
        with self.store.edit() as state:
            state.snapshot({STONE: 3})
            state.request(BRICK, 1)
        self.worker.enqueue.side_effect = None
        self.worker.enqueue.return_value = None
        with self.assertRaises(HomeReadError):
            self.runner.run()
        self.scan.assert_not_called()
        self.assertEqual(self.store.read().pending[0].remaining, 1)


class TerminalGuiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(["terminal-test", "-platform", "offscreen"])

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = TerminalStore(Path(temp.name) / "state.json")
        with self.store.edit() as state:
            state.snapshot({WOOD: 60})
        self.tab = HomeTerminalTab(self.store)
        self.tab.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
        self.tab.resize(860, 630)
        self.tab.show()
        self.addCleanup(self.close_tab)
        self.app.processEvents()

    def close_tab(self):
        self.tab.close()
        self.tab.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def inventory_task(self):
        # Keep the real task-page launch and cancellation paths, without starting the game.
        with patch("ok.core.start_controller.Handler"):
            controller = StartController({}, Event())
        app = SimpleNamespace(tr=str, start_controller=controller)
        executor = Mock(current_task=None, current_job=None, exclusive_owner=None, pause_start=None, paused=False)
        executor.trigger_tasks = []
        executor.waiting_for_task.return_value = None
        task = HomeInventoryTask(executor, app)
        executor.onetime_tasks = [task, HomeProductionTask(executor, app)]
        executor.get_task_by_class.side_effect = {type(t): t for t in executor.onetime_tasks}.__getitem__
        self.executor = executor
        self.tab.executor = executor
        self.enterContext(patch.object(og, "app", app))
        self.enterContext(patch.object(og, "executor", executor))
        self.enterContext(patch.object(terminal_store, "path", self.store.path))
        return task, controller

    def queue_pending_task(self, controller):
        # A running trigger lets the controller enqueue without accessing a real device.
        self.executor.current_task = object()
        controller.handler.post.call_args.args[0]()

    def test_update_button_queues_registered_task_once_and_stops_pending_launch(self):
        task, controller = self.inventory_task()
        self.assertIn([HomeInventoryTask.__module__, HomeInventoryTask.__name__], config["onetime_tasks"])
        self.assertIn(task, visible_tasks(self.tab.executor)[0])
        self.assertEqual(task.name, self.tab.refresh.text())
        self.executor.device_manager.capture_method = None
        self.tab.refresh.click()
        self.tab._launch(True)
        self.tab._tick()
        self.assertTrue(controller.is_task_pending(task))
        self.assertEqual(self.tab.message.text(), task_status(task, self.tab.executor)[0])
        self.assertTrue(self.tab.stop.isVisible())
        self.assertFalse(self.tab.refresh.isVisible())
        controller.handler.post.assert_called_once()
        self.executor.submit.assert_not_called()
        self.tab.stop.click()
        self.assertFalse(controller.is_task_pending(task))
        self.tab._tick()
        self.assertTrue(self.tab.refresh.isVisible())
        self.assertFalse(self.tab.stop.isVisible())

    def test_task_page_update_is_visible_and_stoppable_in_terminal(self):
        task, controller = self.inventory_task()
        controller.start(task)
        self.queue_pending_task(controller)
        self.assertTrue(task.enabled)
        self.tab._tick()
        self.assertTrue(self.tab.stop.isVisible())
        self.assertEqual(self.tab.message.text(), task_status(task, self.tab.executor)[0])
        task.running = True
        self.tab._tick()
        self.assertEqual(self.tab.message.text(), "正在收集并扫描背包…")
        self.tab.stop.click()
        self.assertFalse(task.enabled)
        task.running = False
        self.tab._tick()
        self.assertTrue(self.tab.refresh.isVisible())

    def test_continue_uses_existing_stock_without_forcing_a_scan(self):
        _, controller = self.inventory_task()
        production = self.executor.onetime_tasks[1]
        with (
            patch.object(production, "ensure_main") as ensure,
            patch("src.home.scheduler.claim_home") as collect,
            patch("src.tasks.onetime.home_inventory_task.RuntimeStore"),
        ):
            self.tab._launch(False)
            self.assertTrue(controller.is_task_pending(production))
            production.run()
            ensure.assert_called_once()
            collect.assert_not_called()
            with self.assertRaises(ValueError):
                production.run()
        self.tab.stop.click()
        self.assertFalse(controller.is_task_pending(production))
        self.executor.submit.assert_not_called()

    def test_registered_editor_grid_and_pinyin(self):
        self.assertIn(["src.gui.home_terminal_tab", "HomeTerminalTab"], config["custom_tabs"])
        self.assertIn("HomeProductionTask", [task[1] for task in config["onetime_tasks"]])
        self.assertEqual(self.tab.tabs.keys(), ["inventory", "details", "rules"])
        grid = self.tab.grid
        self.assertEqual(grid.count(), len(BACKPACK_ITEMS))
        self.assertGreaterEqual(grid.visualItemRect(grid.item(0)).height(), 100)
        self.tab.search.setText("ruanmub")
        found = {grid.item(i).data(KEY) for i in range(grid.count()) if not grid.item(i).isHidden()}
        self.assertIn(BOARD, found)
        self.assertNotIn(WOOD, found)

    def test_terminal_preserves_tab_and_text_cursors(self):
        for key in ("inventory", "details", "rules"):
            self.assertEqual(self.tab.tabs.item(key).cursor().shape(), Qt.CursorShape.PointingHandCursor)
        for widget in (self.tab.grid, self.tab.grid.viewport(), self.tab.mode, self.tab.refresh):
            self.assertEqual(widget.cursor().shape(), Qt.CursorShape.ArrowCursor)
        self.assertEqual(self.tab.search.cursor().shape(), Qt.CursorShape.IBeamCursor)

    def test_only_unfinished_requests_remain_in_details(self):
        self.tab.tabs.set_current("details")
        with self.store.edit() as state:
            state.request(BOARD, 2)
            state.request(BOARD, 3)
            state.snapshot({BOARD: 3})
        self.tab._tick()
        self.assertEqual(self.tab.history.rowCount(), 1)
        self.assertEqual(self.tab.history.item(0, 2).text(), "1 / 3")
        with self.store.edit() as state:
            state.snapshot({BOARD: 5})
        self.tab._tick()
        self.assertEqual(self.tab.history.rowCount(), 0)
        self.assertEqual(self.tab.details.rowCount(), 0)
        self.assertFalse(self.tab.continue_button.isEnabled())

    def test_partial_delivery_shows_the_remaining_reservation_even_without_crafting_requests(self):
        card = Order(BOARD, 3)
        with self.store.edit() as state:
            state.snapshot({BOARD: 6})
            state.order({BOARD: 6}, kiln=False, followup=[card, card])
            state.confirm_delivery(card)
        self.tab.tabs.set_current("details")
        self.tab._tick()
        self.assertEqual(self.tab.history.rowCount(), 0)
        self.assertEqual(self.tab.details.rowCount(), 1)
        self.assertEqual(self.tab.details.item(0, 4).text(), "订单预留 3")
        self.assertIn("未全部确认交付", self.tab.caption.text())

    def test_two_step_confirmation_and_cancel(self):
        item = next(
            self.tab.grid.item(i) for i in range(self.tab.grid.count()) if self.tab.grid.item(i).data(KEY) == BOARD
        )
        opened = []

        def choose(dialog):
            opened.append(dialog.title_label.text())
            self.assertFalse(self.store.read().requests)
            if len(opened) == 1:
                next(button for button in dialog.findChildren(Button) if button.text() == "+10").click()
            return True

        with (
            patch.object(Dialog, "exec", autospec=True, side_effect=[True, False]),
            patch.object(self.tab, "_launch") as launch,
        ):
            self.tab._choose(item)
            launch.assert_not_called()
        with (
            patch.object(Dialog, "exec", autospec=True, side_effect=choose),
            patch.object(self.tab, "_ready", return_value=True),
            patch.object(self.tab, "_launch") as launch,
        ):
            self.tab._choose(item)
            self.assertEqual(len(opened), 2)
            self.assertEqual(self.store.read().pending[0].quantity, 11)
            launch.assert_not_called()
            self.assertEqual(self.tab.tabs.current_key(), "details")
            self.assertEqual(self.tab.history.rowCount(), 1)

    def test_missing_inputs_block_confirmation_and_recheck_after_stock_change(self):
        def reject(dialog):
            self.assertFalse(dialog.ok_button.isEnabled())
            return False

        with patch.object(Dialog, "exec", autospec=True, side_effect=reject):
            self.tab._plan_dialog(BRICK, 1)
        plan = self.tab.state.preview(BOARD, 2)
        with self.store.edit() as state:
            state.snapshot({WOOD: 3})
        with patch.object(self.tab, "_ready", return_value=True), patch.object(self.tab, "_launch") as launch:
            self.tab._submit(BOARD, 2, plan)
            launch.assert_not_called()
        self.assertFalse(self.store.read().requests)

    def test_stale_inventory_returns_to_review_without_submitting(self):
        task, controller = self.inventory_task()
        with self.store.edit() as state:
            state.stale = True
        self.tab._tick()
        with patch.object(Dialog, "exec", return_value=True):
            self.tab._plan_dialog(BOARD, 6, True)
        self.assertTrue(controller.is_task_pending(task))
        self.queue_pending_task(controller)
        with (
            patch("src.home.scheduler.claim_home") as collect,
            patch("src.home.scheduler.HomeInventory.scan", return_value=Counter({WOOD: 18})) as scan,
        ):
            task.run()
            task.disable()
            collect.assert_called_once_with(task)
            scan.assert_called_once_with()
        with patch.object(self.tab, "_plan_dialog", return_value=False) as review:
            self.tab._tick()
            review.assert_called_once_with(BOARD, 6, True)
        self.assertEqual(self.tab.state.stock, {WOOD: 18})
        self.assertFalse(self.store.read().requests)

    def test_failed_update_does_not_reopen_the_plan(self):
        task, controller = self.inventory_task()
        with self.store.edit() as state:
            state.stale = True
        self.tab._tick()
        with patch.object(Dialog, "exec", return_value=True):
            self.tab._plan_dialog(BOARD, 1)
        self.queue_pending_task(controller)
        with (
            patch("src.home.scheduler.claim_home", side_effect=HomeReadError("no inventory")),
            self.assertRaises(HomeReadError),
        ):
            task.run()
        task.disable()
        task.info_set("Error", "no inventory")
        with patch.object(self.tab, "_plan_dialog") as review:
            self.tab._tick()
            review.assert_not_called()
        self.assertEqual(self.tab.message.text(), "no inventory")
        self.assertTrue(self.tab.refresh.isVisible())
        self.assertFalse(self.store.read().requests)

    def test_add_edit_disable_and_delete_rule(self):
        def create(dialog):
            dialog.findChild(QLineEdit).setText("ruanmub")
            fields = dialog.findChildren(NumberBox)
            fields[0].setValue(4)
            fields[1].setValue(32)
            return True

        with patch.object(Dialog, "exec", autospec=True, side_effect=create):
            self.tab._rule_dialog()
        self.assertEqual(self.store.read().rules, {BOARD: Rule(4, 32)})

        def disable(dialog):
            from PySide6.QtWidgets import QCheckBox

            dialog.findChildren(QCheckBox)[0].setChecked(False)
            return True

        with patch.object(Dialog, "exec", autospec=True, side_effect=disable):
            self.tab._rule_dialog(BOARD)
        self.assertFalse(self.store.read().rules[BOARD].enabled)

        def delete(dialog):
            dialog.choice = "delete"
            return False

        with patch.object(Dialog, "exec", autospec=True, side_effect=delete):
            self.tab._rule_dialog(BOARD)
        self.assertEqual(self.store.read().rules, {})
