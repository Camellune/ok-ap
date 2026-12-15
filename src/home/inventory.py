"""Bulk backpack reads shared by home orders and other home tasks."""

from collections import Counter

import cv2

from src.data.home_orders import BACKPACK_ITEMS
from src.data.page import page_menu
from src.home.reading import HomeReadError, item_name, recognize
from src.image.home_inventory import TABS, active_tab, backpack_tab, grid
from src.image.home_items import reference_frame

COMPASS_NAMES = {1830001: "praise_compass", 1830002: "fertility_compass"}


class HomeInventory:
    def __init__(self, task):
        self.task = task

    def _open(self):
        if not self.task.ui_ensure(page_menu):
            raise HomeReadError("Game menu did not open")
        # The icon appears before the menu accepts input when leaving home.
        # Only click again if the same entry is still visible in a fresh frame.
        next_click = 0
        for frame in self.task.loop(5, raise_if_time_out=False):
            if frame is None:
                continue
            if self.task._ui_page_appear_in_frame(page_menu, frame):
                if self.task.active_time() >= next_click:
                    self.task.click(0.598, 0.902, after_sleep=0.25)
                    next_click = self.task.active_time() + 0.75
            elif tab := active_tab(reference_frame(frame)):
                return tab
            self.task.sleep(0.05)
        raise HomeReadError("Backpack did not open")

    def _wait(self, tab, *, select=False):
        x, y = TABS[tab]
        next_click = 0
        baseline = None
        stable_since = 0
        for frame in self.task.loop(4, raise_if_time_out=False):
            if frame is None:
                baseline = None
                continue
            image = reference_frame(frame)
            current = active_tab(image)
            now = self.task.active_time()
            if current != tab:
                baseline = None
                if select and current and now >= next_click:
                    # Only switch categories from a recognized backpack tab.
                    target = (187, y) if TABS[current][1] != y else (x, 190)
                    self.task.click(target[0] / 1920, target[1] / 1080, after_sleep=0.23)
                    next_click = now + 0.75
            else:
                # Two consecutive captures may show the same animation frame.
                # Compare against a fixed sample throughout the settling interval.
                sample = image[241:912:8, 265:1310:8]
                if baseline is None or cv2.absdiff(baseline, sample).mean() >= 1.0:
                    baseline = sample.copy()
                    stable_since = now
                elif now - stable_since >= 0.18:
                    return image
            self.task.sleep(0.05)
        raise HomeReadError(f"Backpack tab did not open: {tab}")

    def _inspect(self, cell):
        """Only identical artwork (the two compasses) or a bad number needs a click."""
        self.task.click(cell.x / 1920, (cell.y + 47) / 1080, after_sleep=0.18)
        for frame in self.task.loop(2, raise_if_time_out=False):
            if frame is None:
                continue
            key = cell.items[0]
            if len(cell.items) > 1:
                title = item_name("".join(b.name for b in self.task.ocr(0.711, 0.317, 0.929, 0.373, frame=frame)))
                match = [
                    k
                    for k in cell.items
                    if any(
                        item_name(s) == title
                        for s in self.task.lang.home_order.matchers_for_all_locales(COMPASS_NAMES[k])
                    )
                ]
                if len(match) != 1:
                    continue
                key = match[0]
            (text,) = recognize(self.task, [reference_frame(frame)[211:244, 1367:1500]])
            if text.isdecimal() and int(text):
                return key, int(text)
        raise HomeReadError(f"Unreadable item in backpack: {cell.items}")

    def _read_tab(self, tab, image, wanted, stock):
        previous = None
        for page, _ in enumerate(self.task.loop(45, yield_frame=False, raise_if_time_out=False)):
            signature = cv2.resize(image[235:919, 260:1320], (144, 90), interpolation=cv2.INTER_AREA)
            if previous is not None and cv2.absdiff(previous, signature).mean() < 1.5:
                return
            previous = signature
            cells, ticks = grid(image, tab)
            pending = [c for c in cells if not wanted.isdisjoint(c.items)]
            counts = recognize(self.task, [cell.number(image) for cell in pending])
            for cell, text in zip(pending, counts, strict=True):
                if len(cell.items) == 1 and text.isdecimal() and int(text):
                    key, quantity = cell.items[0], int(text)
                else:
                    key, quantity = self._inspect(cell)
                # The bottom page can overlap a previous one. Each ID has one stack.
                if key in wanted:
                    stock[key] = quantity
                    wanted.remove(key)
            self.task.log_debug(
                f"Backpack tab {tab}, page {page + 1}: {len(cells)} home items, {len(pending)} relevant"
            )
            if not ticks or not wanted:
                return
            self.task.scroll_relative(0.42, 0.65, -ticks, after_sleep=0.19)
            image = self._wait(tab)
        raise HomeReadError(f"Backpack tab {tab} did not settle")

    def scan(self, items=None) -> Counter[int]:
        """Read all catalogued home items by default. Missing keys have count zero."""
        wanted = set(BACKPACK_ITEMS if items is None else items)
        tabs = {backpack_tab(i) for i in wanted}
        stock = Counter()
        if not tabs:
            return stock
        self._open()
        try:
            for tab in TABS:
                if tab in tabs:
                    image = self._wait(tab, select=True)
                    self._read_tab(tab, image, {i for i in wanted if backpack_tab(i) == tab}, stock)
        finally:
            self.task.send_key("esc", after_sleep=0.18)
        return stock
