"""Scheduling policy for the user-configured home production queue."""

import math
from collections.abc import Callable

from ok import WaitFailedException

from src.core.base_game_task import BaseGameTask
from src.data.home_buildings import HomeBuilding
from src.data.home_production_queue import ProductionEntry, ProductionStatus
from src.data.page import PageNotFoundError
from src.home.buildings import BuildingNavigator
from src.home.production import (
    QUEUE_CAPACITY,
    BatchUnconfirmed,
    InsufficientMaterials,
    ProductionPanel,
    RecipeNotFoundError,
)
from src.home.reading import HomeReadError


class QueueRunner:
    def __init__(self, task: BaseGameTask):
        self.task = task
        self.nav = BuildingNavigator(task)

    def run(self, entries: list[ProductionEntry], *, repeat: bool, publish: Callable[[list[ProductionEntry]], None]):
        publish(entries)
        pending = entries
        for _ in self.task.loop(math.inf, yield_frame=False):
            next_round = []
            for entry in pending:
                self.task.executor.check_enabled()
                if self.task.paused:
                    self.task.executor.sleep(0.1)
                self.produce(entry)
                if entry.needs_batch:
                    next_round.append(entry)
                publish(entries)
            if not repeat or not next_round:
                return
            pending = next_round
            self.task.sleep(8)

    def _log_read_failure(self, entry: ProductionEntry, error: Exception):
        entry.status = ProductionStatus.READ_FAILED
        self.task.log_warning(f"{entry.building}: {error}")

    def produce(self, entry: ProductionEntry):
        panel = ProductionPanel(self.nav, entry.building)
        try:
            self._produce_entry(panel, entry)
        except BatchUnconfirmed as exc:
            entry.status = ProductionStatus.UNCONFIRMED
            self.task.log_warning(f"{entry.building}: {exc}")
        except (PageNotFoundError, WaitFailedException, HomeReadError) as exc:
            self._log_read_failure(entry, exc)

    def _produce_entry(self, panel: ProductionPanel, entry: ProductionEntry):
        found = panel.on_building(panel.next_frame())
        if found:
            self._process_building(panel, entry)
            if not entry.needs_batch:
                return
        self.nav.ensure_list()

        for tiles in self._building_scan_pages(entry.building):
            for index, cell in enumerate(sorted(tiles, reverse=True)):
                # Returning from the detail panel can update the grid.
                if index:
                    tiles = self.nav.cards(entry.building)
                if (target := tiles.get(cell)) is None:
                    continue
                found = True
                try:
                    self.nav.open(entry.building, target)
                except WaitFailedException as exc:
                    self._log_read_failure(entry, exc)
                else:
                    self._process_building(panel, entry)
                    if not entry.needs_batch:
                        return
                self.nav.ensure_list()
        if not found:
            entry.status = ProductionStatus.BUILDING_NOT_FOUND

    def _building_scan_pages(self, building: HomeBuilding):
        """Check the current page before restarting the list scan from the top."""
        yield self.nav.cards(building)
        started_at_top = self.nav.scroll(down=False)
        if not started_at_top:
            for _ in range(self.nav.MAX_SCROLLS - 1):
                if self.nav.scroll(down=False):
                    break
        for page in range(self.nav.MAX_SCROLLS):
            if (page or started_at_top) and self.nav.scroll(down=True):
                return
            yield self.nav.cards(building)

    def _process_building(self, panel: ProductionPanel, entry: ProductionEntry):
        try:
            self._schedule_in_building(panel, entry)
        except HomeReadError as exc:
            self._log_read_failure(entry, exc)

    def _make_room(self, panel: ProductionPanel):
        """Only manual queues may claim old jobs to free up space."""
        frame, free = panel.wait_queue("production queue slots")
        if free:
            return frame, False
        if not panel.claim_finished():
            return None, False
        frame, available = panel.wait_queue("a free slot after collection", lambda _frame, count: count > free)
        self.task.log_info(f"{panel.building}: Collected production, free slots {free} -> {available}")
        return frame, True

    def _enqueue_in_building(self, panel: ProductionPanel, entry: ProductionEntry) -> None:
        remaining = entry.quantity - entry.scheduled
        started = panel.start_batch(
            entry.recipe,
            remaining,
            quantity_mode="maximum",
            selection_ok=panel.high_quality_selected if entry.recipe.selectable_quality else None,
        )
        entry.scheduled += started.quantity
        entry.status = None
        self.task.log_info(f"Queued {entry.building}: {entry.recipe.name} x{started.quantity} (remaining {remaining})")

    def _mark_material_shortage(self, entry):
        entry.status = ProductionStatus.OUT_OF_MATERIALS
        self.task.log_info(f"{entry.building}: {entry.recipe.name} has insufficient ingredients")

    def _schedule_in_building(self, panel: ProductionPanel, entry: ProductionEntry):
        selectable_quality = entry.recipe.selectable_quality
        previous_selection_lacked_materials = False
        retry_at_scheduled_count = None
        batches_started = 0
        while entry.needs_batch and batches_started < QUEUE_CAPACITY:
            frame, collected = self._make_room(panel)
            if frame is None:
                entry.status = ProductionStatus.BUSY
                return
            if collected:
                previous_selection_lacked_materials = False
                retry_at_scheduled_count = None

            try:
                frame = panel.open_recipe(frame, entry.recipe)
            except RecipeNotFoundError as exc:
                self.task.log_warning(f"{entry.building} / {entry.recipe_key}: {exc}")
                entry.status = ProductionStatus.RECIPE_NOT_FOUND
                return

            if selectable_quality:
                frame = panel.refresh_quality(entry.recipe, "high")
            selection_lacks_materials = panel.has_red_ingredient_count(frame)
            if not selection_lacks_materials:
                try:
                    self._enqueue_in_building(panel, entry)
                except InsufficientMaterials:
                    selection_lacks_materials = True
                else:
                    batches_started += 1
            if selection_lacks_materials and (not selectable_quality or previous_selection_lacked_materials):
                self._mark_material_shortage(entry)
                return

            if not selectable_quality or not entry.needs_batch or batches_started >= QUEUE_CAPACITY:
                continue

            # Another refresh can use different stock once a batch starts or products are collected.
            if selection_lacks_materials and retry_at_scheduled_count == entry.scheduled:
                raise HomeReadError("Ingredient counts became red again after restoring high quality priority")
            frame = panel.refresh_quality(entry.recipe, "low")
            low_selection_lacks_materials = panel.has_red_ingredient_count(frame)
            if low_selection_lacks_materials and selection_lacks_materials:
                self._mark_material_shortage(entry)
                return
            if selection_lacks_materials:
                retry_at_scheduled_count = entry.scheduled
            previous_selection_lacked_materials = low_selection_lacks_materials
