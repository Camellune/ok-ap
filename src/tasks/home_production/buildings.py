"""Execute individual production requests in home buildings."""

import re

import cv2
from cv2.typing import MatLike
from ok import WaitFailedException

from src.core.base_game_task import BaseGameTask
from src.data.feature_list import FeatureList
from src.data.home_buildings import HomeBuilding
from src.data.home_production_queue import ProductionEntry, ProductionStatus
from src.data.home_recipes import RECIPES_BY_BUILDING, HomeRecipe
from src.data.page import PageNotFoundError, page_home_building
from src.image.home_recipes import RECIPE_GRID, find_recipe_cards, matches_recipe_detail
from src.image.stability import hamming_distance, perceptual_hash
from src.tasks.home_orders.interface import OrderReadError, clean, crop, item_name, ratio
from src.tasks.onetime.home_building_task import HomeBuildingTask

QUALITY_SWITCH = (0.636, 0.483, 0.827, 0.546)
INGREDIENT_COUNTS = ((0.676, 0.373), (0.703, 0.469), (0.777, 0.496), (0.840, 0.489))
QUANTITY_ROW_Y = 0.762
QUEUE_CLAIM_BOX = (0.210, 0.490, 0.248, 0.883)
QUEUE_SLOT_CENTERS = tuple(0.540 + index * 0.092 for index in range(HomeBuildingTask.QUEUE_CAPACITY))
MAX_RECIPE_SCROLLS = 18
PRODUCTION_BUILDING_FEATURES = [building.template for building in RECIPES_BY_BUILDING]
RECIPE_TABS = {1008: "merchandise", 1009: "adventure"}
RECIPE_TAB_BOX = (0.245, 0.143, 0.627, 0.190)
RECIPE_TAB_FEATURES = {
    "merchandise": [
        FeatureList.home_recipe_tab_merchandise,
        FeatureList.home_recipe_tab_merchandise_active,
    ],
    "adventure": [
        FeatureList.home_recipe_tab_adventure,
        FeatureList.home_recipe_tab_adventure_active,
    ],
    "all_recipes": [
        FeatureList.home_recipe_tab_all,
        FeatureList.home_recipe_tab_all_active,
        FeatureList.pot_category_all_activated,
    ],
}


class RecipeNotFoundError(OrderReadError):
    """The requested recipe could not be located in the building."""


class ProductionBuildingTask(HomeBuildingTask):
    """One building type, operating within the scheduler's existing task run."""

    BUILDING_GRID = (0.0880, 0.1213, 0.7995, 0.8694)
    BUILDING_DETAIL_BOX = (0.10, 0.30, 0.23, 0.49)
    BUILDING_DETAIL_THRESHOLD = 0.6

    def __init__(self, scheduler: BaseGameTask, building: HomeBuilding):
        super().__init__(scheduler.executor, scheduler._app)
        if building not in RECIPES_BY_BUILDING:
            raise ValueError(f"Unsupported production building: {building}")
        self.building = HomeBuilding(building)
        self._scheduler = scheduler
        self._entry: ProductionEntry | None = None

    @property
    def paused(self):
        return self._scheduler.paused

    def active_time(self) -> float:
        return self._scheduler.active_time()

    def _on_building(self, frame: MatLike) -> bool:
        if self._ui_page_appear_in_frame(page_home_building, frame):
            return False
        if self._matches_building_detail(frame, self.building.template):
            return True
        # Assigned workers overlap the building artwork. For a partial match require
        # both a real queue and a clear lead over every other building.
        return (
            self._production_queue_visible(frame)
            and self._matches_building_detail(frame, self.building.template, threshold=0.50)
            and not self._matches_building_detail(
                frame, [f for f in PRODUCTION_BUILDING_FEATURES if f != self.building.template], threshold=0.45
            )
        )

    def _matches_building_detail(
        self, frame: MatLike, features: FeatureList | list[FeatureList], threshold: float = BUILDING_DETAIL_THRESHOLD
    ) -> bool:
        return (
            self.find_one(
                features,
                box=self.box_of_screen(*self.BUILDING_DETAIL_BOX),
                threshold=threshold,
                frame=frame,
            )
            is not None
        )

    def _return_to_building_list(self):
        frame = self._next_production_frame()
        if self._ui_page_appear_in_frame(page_home_building, frame):
            return
        if self._production_queue_visible(frame) or self._matches_building_detail(frame, PRODUCTION_BUILDING_FEATURES):
            self.send_key("esc", after_sleep=0.6)
        if not self.ui_ensure(page_home_building):
            raise OrderReadError("Could not reach Building Management")

    def _log_read_failure(self, entry: ProductionEntry, error: Exception):
        entry.status = ProductionStatus.READ_FAILED
        self.log_warning(f"{self.building}: {error}")

    def produce(self, entry: ProductionEntry) -> None:
        """Try available buildings for this recipe and record the result on the entry."""
        self._entry = entry
        try:
            self._produce_entry(entry)
        except (PageNotFoundError, WaitFailedException, OrderReadError) as exc:
            self._log_read_failure(entry, exc)
        finally:
            self._entry = None

    def _produce_entry(self, entry: ProductionEntry) -> None:
        found = self._on_building(self._next_production_frame())
        if found:
            self.process_building()
            if not entry.needs_batch:
                return
        self._return_to_building_list()

        for tiles in self._building_scan_pages():
            for index, cell in enumerate(sorted(tiles, reverse=True)):
                # Returning from the detail panel can update the grid.
                if index:
                    tiles = self._find_row_buildings()
                if (target := tiles.get(cell)) is None:
                    continue
                found = True
                try:
                    self.click_box(target)
                    self.wait_building_open()
                except WaitFailedException as exc:
                    self._log_read_failure(entry, exc)
                else:
                    self.process_building()
                    if not entry.needs_batch:
                        return
                self._return_to_building_list()
        if not found:
            entry.status = ProductionStatus.BUILDING_NOT_FOUND

    def _scroll_building_list(self, *, down: bool) -> bool:
        """Move two rows; report whether the grid stayed at the same boundary."""
        area = self.box_of_screen(*self.BUILDING_GRID)
        before = perceptual_hash(area.crop_frame(self._next_production_frame()))
        self.scroll_relative(0.5, 0.5, -18 if down else 18, after_sleep=0.2)
        after = perceptual_hash(area.crop_frame(self._next_production_frame()))
        return hamming_distance(before, after) <= 3

    def _building_scan_pages(self):
        """Check the current page before restarting the list scan from the top."""
        yield self._find_row_buildings()
        started_at_top = self._scroll_building_list(down=False)
        if not started_at_top:
            for _ in range(self.MAX_SCROLLS - 1):
                if self._scroll_building_list(down=False):
                    break
        for page in range(self.MAX_SCROLLS):
            if (page or started_at_top) and self._scroll_building_list(down=True):
                return
            yield self._find_row_buildings()

    def process_building(self) -> None:
        """Process the current recipe in a verified building detail panel."""
        entry = self._entry
        if entry is None:
            raise OrderReadError("No recipe was assigned to this building")
        try:
            self._schedule_in_building(entry)
        except OrderReadError as exc:
            self._log_read_failure(entry, exc)

    def _require_building(self, frame):
        if not self._on_building(frame):
            raise OrderReadError("The production building changed")

    def _wait_queue(self, label, accept=None):
        previous = None

        def read(frame):
            nonlocal previous
            self._require_building(frame)
            free = self._count_idle_slots(frame)
            assert free is not None
            stable = free == previous
            previous = free
            return stable and (accept is None or accept(frame, free))

        frame = self._wait_view(read, label)
        assert previous is not None
        return frame, previous

    def _make_room(self):
        """Return a frame with a free slot, and whether collection changed inventory."""
        frame, free = self._wait_queue("production queue slots")
        if free:
            return frame, False

        area = self.box_of_screen(*QUEUE_CLAIM_BOX)
        if not self._wait_click_claim(area, after_sleep=0):
            return None, False
        frame, available = self._wait_queue("a free slot after collection", lambda _frame, count: count > free)
        self.log_info(f"{self.building}: Collected production, free slots {free} -> {available}")
        return frame, True

    def _enqueue_in_building(self, entry: ProductionEntry) -> int | None:
        """Return the confirmed batch size, zero for red ingredients, or None if the batch is unconfirmed."""
        recipe = entry.recipe
        remaining = entry.quantity - entry.scheduled
        may_have_started = False
        free_before = 0

        def queue_ready(frame):
            nonlocal free_before
            count = self._count_idle_slots(frame)
            if count is None:
                raise OrderReadError("Screenshot timed out while reading production queue slots")
            free_before = count
            return free_before > 0

        def verify_recipe(frame):
            if not self._on_recipe(frame, recipe):
                return False
            if not recipe.selectable_quality:
                return True
            control = self._quality_control(frame)
            return control is not None and control[0] == "high"

        def record_start(_actual):
            nonlocal may_have_started
            may_have_started = True

        def confirm(actual):
            index = self.QUEUE_CAPACITY - free_before
            self._wait_queue(
                "new production slot",
                lambda frame, free: free == free_before - 1 and self._new_slot_quantity(frame, index) == actual,
            )
            entry.scheduled += actual

        try:
            actual = self._enqueue_batch(
                remaining,
                verify=verify_recipe,
                before_start=record_start,
                queue_ready=queue_ready,
                after_start=confirm,
            )
        except OrderReadError as exc:
            if may_have_started:
                entry.status = ProductionStatus.UNCONFIRMED
                self.log_warning(f"{self.building}: {exc}")
                return None
            raise
        if actual:
            entry.status = None
            self.log_info(f"Queued {self.building}: {recipe.name} x{actual} (remaining {remaining})")
        return actual

    def _mark_material_shortage(self, entry):
        entry.status = ProductionStatus.OUT_OF_MATERIALS
        self.log_info(f"{self.building}: {entry.recipe.name} has insufficient ingredients")

    def _schedule_in_building(self, entry):
        selectable_quality = entry.recipe.selectable_quality
        previous_selection_lacked_materials = False
        retry_at_scheduled_count = None
        batches_started = 0
        while entry.needs_batch and batches_started < self.QUEUE_CAPACITY:
            frame, collected = self._make_room()
            if frame is None:
                entry.status = ProductionStatus.BUSY
                return
            if collected:
                previous_selection_lacked_materials = False
                retry_at_scheduled_count = None

            try:
                frame = self._open_recipe(frame, entry.recipe)
            except RecipeNotFoundError as exc:
                self.log_warning(f"{self.building} / {entry.recipe_key}: {exc}")
                entry.status = ProductionStatus.RECIPE_NOT_FOUND
                return

            if selectable_quality:
                frame = self._refresh_quality(entry.recipe, "high")
            selection_lacks_materials = self._has_red_ingredient_count(frame)
            if not selection_lacks_materials:
                actual = self._enqueue_in_building(entry)
                if actual is None:
                    return
                selection_lacks_materials = actual == 0
                if actual:
                    batches_started += 1
            if selection_lacks_materials and (not selectable_quality or previous_selection_lacked_materials):
                self._mark_material_shortage(entry)
                return

            if not selectable_quality or not entry.needs_batch or batches_started >= self.QUEUE_CAPACITY:
                continue

            # Another refresh can use different stock once a batch starts or products are collected.
            if selection_lacks_materials and retry_at_scheduled_count == entry.scheduled:
                raise OrderReadError("Ingredient counts became red again after restoring high quality priority")
            frame = self._refresh_quality(entry.recipe, "low")
            low_selection_lacks_materials = self._has_red_ingredient_count(frame)
            if low_selection_lacks_materials and selection_lacks_materials:
                self._mark_material_shortage(entry)
                return
            if selection_lacks_materials:
                retry_at_scheduled_count = entry.scheduled
            previous_selection_lacked_materials = low_selection_lacks_materials

    def _words(self, frame, region):
        h, w = frame.shape[:2]
        return [(b.name, b.center()[0] / w, b.center()[1] / h) for b in self.ocr(*region, frame=frame, threshold=0.55)]

    def _text(self, frame, region):
        words = sorted(self._words(frame, region), key=lambda word: word[1])
        return clean("".join(word for word, _, _ in words))

    def _wait_view(self, check, label, timeout=5):
        reason = None
        for frame in self.loop(timeout, raise_if_time_out=False):
            if frame is None:
                continue
            try:
                if check(frame):
                    return frame
            except OrderReadError as exc:
                reason = exc
            self.sleep(0.10)
        raise OrderReadError(f"Timed out waiting for {label}") from reason

    def _production_match(self, key, text):
        original = clean(text).casefold()
        name = item_name(text).casefold()
        spellings = (original, name) if original != name else (name,)
        for match in self.lang.home_production.matchers_for_all_locales(key):
            if isinstance(match, re.Pattern):
                if any(match.fullmatch(spelling) for spelling in spellings):
                    return True
            elif name == item_name(match).casefold():
                return True
        return False

    def _on_recipe(self, frame, recipe: HomeRecipe):
        return self._on_building(frame) and matches_recipe_detail(frame, recipe, self.building)

    def _next_production_frame(self):
        frame = self.next_frame()
        if frame is None:
            raise OrderReadError("Screenshot timed out while reading home production")
        return frame

    def _scroll_views(self, region, scroll, limit):
        """Yield the initial view and each changed view, including the last page."""
        previous = None
        for index in range(limit + 1):
            frame = self._next_production_frame()
            fingerprint = perceptual_hash(crop(frame, *region))
            if previous is not None and hamming_distance(previous, fingerprint) <= 2:
                return
            yield frame
            previous = fingerprint
            if index < limit:
                scroll()

    def _select_visible_recipe(self, frame, recipe: HomeRecipe):
        for card in find_recipe_cards(frame, recipe, self.building):
            self.click_box(card, after_sleep=0)
            try:
                return self._wait_view(lambda current: self._on_recipe(current, recipe), recipe.name, 1.5)
            except OrderReadError:
                continue
        return None

    def _search_recipe_panel(self, frame, recipe: HomeRecipe, *, selection_checked=False):
        if not selection_checked and self._on_recipe(frame, recipe):
            return frame
        if (selected := self._select_visible_recipe(frame, recipe)) is not None:
            return selected
        # Round the calibrated wheel steps down to keep the next row clear of the viewport edge.
        if self.building.compact_cards:
            page_scroll = -18  # Four rows of square cards.
        elif self.building.tabs:
            page_scroll = -16  # Four rows of wide cards below a tab bar.
        else:
            page_scroll = -21  # Five rows of wide cards.
        for _ in self._scroll_views(
            RECIPE_GRID,
            lambda: self.scroll_relative(0.46, 0.49, 90, after_sleep=0.35),
            MAX_RECIPE_SCROLLS,
        ):
            pass
        views = self._scroll_views(
            RECIPE_GRID,
            lambda: self.scroll_relative(0.46, 0.49, page_scroll, after_sleep=0.30),
            MAX_RECIPE_SCROLLS,
        )
        for current in views:
            if self._on_recipe(current, recipe):
                return current
            if (selected := self._select_visible_recipe(current, recipe)) is not None:
                return selected
        return None

    def _open_recipe(self, frame, recipe: HomeRecipe):
        if self._on_recipe(frame, recipe):
            return frame

        # Workbench recipes target their own tab. Cooking can reuse the
        # current page before falling back to the all-recipes tab.
        required_tab = RECIPE_TABS.get(recipe.tab_id)
        if required_tab is None:
            selected = self._search_recipe_panel(frame, recipe, selection_checked=True)
            if selected is not None:
                return selected
            if self.building in (HomeBuilding.COOKING_POT, HomeBuilding.COOKING_SHOP):
                required_tab = "all_recipes"

        if required_tab is not None:
            hit = self.find_one(RECIPE_TAB_FEATURES[required_tab], box=self.box_of_screen(*RECIPE_TAB_BOX), frame=frame)
            if hit is None:
                raise RecipeNotFoundError(f"The required recipe tab could not be read: {required_tab}")
            height, width = frame.shape[:2]
            x, y = hit.center()
            self.click(x / width, y / height, after_sleep=0.45)
            if (selected := self._search_recipe_panel(self._next_production_frame(), recipe)) is not None:
                return selected

        raise RecipeNotFoundError(f"Recipe details could not be verified: {recipe.name}")

    def _quality_control(self, frame):
        for label, x, y in self._words(frame, QUALITY_SWITCH):
            if self._production_match("prefer_high_quality", label):
                return "high", x, y
            if self._production_match("prefer_low_quality", label):
                return "low", x, y
        return None

    def _quantity(self, frame):
        value = self._text(frame, (0.730, 0.747, 0.797, 0.789))
        if value.isdecimal():
            return int(value)
        # A slim digit can touch the standard crop's top edge on cooking panels.
        value = self._text(frame, (0.730, 0.735, 0.798, 0.789))
        return int(value) if value.isdecimal() else None

    def _refresh_quality(self, recipe: HomeRecipe, target):
        control = None

        def at_priority(frame, priority=None):
            nonlocal control
            if not self._on_recipe(frame, recipe):
                return False
            found = self._quality_control(frame)
            if found is None or (priority is not None and found[0] != priority):
                return False
            control = found
            return True

        frame = self._wait_view(at_priority, "ingredient quality control")
        assert control is not None
        if control[0] == target:
            if target == "low":
                return frame
            priorities = ("low", "high")
        else:
            priorities = (target,)
        for priority in priorities:
            self.click(*control[1:], after_sleep=0.30)
            frame = self._wait_view(
                lambda frame, expected=priority: at_priority(frame, expected), f"{priority} ingredient quality priority"
            )
        return frame

    @staticmethod
    def _has_red_ingredient_count(frame):
        height, width = frame.shape[:2]
        for x, y in INGREDIENT_COUNTS:
            number = crop(frame, x - 0.035, y - 0.012, x + 0.035, y + 0.012)
            hue, saturation, brightness = cv2.split(cv2.cvtColor(number, cv2.COLOR_BGR2HSV))
            red = ((hue <= 9) | (hue >= 173)) & (saturation >= 108) & (brightness >= 175)
            _, _, glyphs, _ = cv2.connectedComponentsWithStats(red.astype("uint8"))
            # Only count red marks with the size of a digit. Nearby ingredient artwork can also be red.
            if any(
                top > 0
                and top + h < number.shape[0]
                and width * 0.001 <= w <= width * 0.013
                and height * 0.007 <= h <= height * 0.021
                and area >= 0.16 * w * h
                for _, top, w, h, area in glyphs[1:]
            ):
                return True
        return False

    def _wait_quantity_preview(self, verify, limit=None):
        previous = None

        def settled(frame):
            nonlocal previous
            number = None
            if verify(frame):
                number = 0 if self._has_red_ingredient_count(frame) else (self._quantity(frame) or None)
            if number is not None and limit is not None and number > limit:
                number = None
            unchanged = number is not None and number == previous
            previous = number
            return unchanged

        frame = self._wait_view(settled, "production quantity preview")
        assert previous is not None
        return frame, previous

    def _enqueue_batch(self, remaining, *, verify, before_start, queue_ready, after_start):
        self.click(0.865, QUANTITY_ROW_Y, after_sleep=0.4)
        frame, actual = self._wait_quantity_preview(verify)
        if actual > remaining:
            self.click(0.765, QUANTITY_ROW_Y)
            for digit in str(remaining):
                self.send_key(digit)
            self.send_key("enter", after_sleep=0.4)
            frame, actual = self._wait_quantity_preview(verify, limit=remaining)
        if actual == 0:
            return 0
        try:
            has_free_slot = queue_ready(frame)
        except OrderReadError:
            # Retry a transient queue read only while the same batch is still ready.
            self._wait_view(
                lambda current: (
                    verify(current)
                    and self._quantity(current) == actual
                    and not self._has_red_ingredient_count(current)
                    and queue_ready(current)
                ),
                "the same production quantity with a free slot",
            )
        else:
            if not has_free_slot:
                raise OrderReadError("Production queue changed before confirming the batch")
        before_start(actual)
        self.click(0.820, 0.839)
        after_start(actual)
        return actual

    def _new_slot_quantity(self, frame, index):
        y = QUEUE_SLOT_CENTERS[index]
        region = (0.150, y - 0.016, 0.208, y + 0.018)
        number = ratio(self._text(frame, region))
        if number is None:
            count = crop(frame, region[0], region[1], 0.196, region[3])
            count = cv2.resize(count, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)
            text = self._text(count, (0, 0, 1, 1))
            number = ratio(text)
            # A completed batch can display the same number on both sides of the slash.
            if (
                number is None
                and (repeated := re.fullmatch(r"([1-9]\d{0,4})1\1", text))
                and self.find_one(
                    FeatureList.home_hatch_collect,
                    box=self.box_of_screen(QUEUE_CLAIM_BOX[0], y - 0.05, QUEUE_CLAIM_BOX[2], y + 0.04),
                    frame=frame,
                )
            ):
                number = repeated[1], int(repeated[1])
        if number is not None and number[0].isdecimal() and int(number[0]) <= number[1]:
            return number[1]
        return None
