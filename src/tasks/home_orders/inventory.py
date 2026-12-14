"""Bulk backpack reads shared by home orders and other home tasks."""

from collections import Counter

import cv2

from src.data.home_orders import BACKPACK_ITEMS
from src.data.page import page_menu
from src.image.home_inventory import TABS, active_tab, backpack_tab, grid, reference_frame
from src.tasks.home_orders.interface import OrderReadError, clean, item_name

COMPASS_NAMES = {1830001: "praise_compass", 1830002: "fertility_compass"}


def recognize(task, strips):
    """The locations are known, so skip the text detector and batch the recognizer."""
    if not strips:
        return []
    engine = task.executor.ocr_lib()
    if hasattr(engine, "text_recognizer"):
        return [clean(text) if score >= 0.80 else "" for text, score in engine.text_recognizer(strips)]
    return [clean("".join(box.name for box in task.ocr(0, 0, 1, 1, frame=strip))) for strip in strips]


class HomeInventory:
    def __init__(self, task):
        self.task = task

    def _wait(self, tab=None):
        previous = None
        for frame in self.task.loop(4, raise_if_time_out=False):
            if frame is not None:
                image = reference_frame(frame)
                current = active_tab(image)
                if current and tab is None:
                    return image
                if current and current == tab:
                    # The tab lights up before its cards finish sliding into position.
                    sample = image[241:912:8, 265:1310:8]
                    if previous is not None and cv2.absdiff(previous, sample).mean() < 1.0:
                        return image
                    previous = sample.copy()
                    self.task.sleep(0.035)
        raise OrderReadError(f"Backpack tab did not open: {tab}")

    def _select(self, tab, current):
        x, y = TABS[tab]
        if TABS[current][1] != y:
            self.task.click(187 / 1920, y / 1080, after_sleep=0.16)
            current = active_tab(self._wait())
        if current != tab:
            self.task.click(x / 1920, 190 / 1080, after_sleep=0.23)
        else:
            self.task.sleep(0.22)
        return self._wait(tab)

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
        raise OrderReadError(f"Unreadable item in backpack: {cell.items}")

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
        raise OrderReadError(f"Backpack tab {tab} did not settle")

    def scan(self, items=None) -> Counter[int]:
        """Read all catalogued home items by default. Missing keys have count zero."""
        wanted = set(BACKPACK_ITEMS if items is None else items)
        tabs = {backpack_tab(i) for i in wanted}
        stock = Counter()
        if not tabs:
            return stock
        if not self.task.ui_ensure(page_menu):
            raise OrderReadError("Game menu did not open")
        self.task.click(0.598, 0.902, after_sleep=0.25)
        current = active_tab(self._wait())
        try:
            for tab in TABS:
                if tab in tabs:
                    image = self._select(tab, current)
                    self._read_tab(tab, image, {i for i in wanted if backpack_tab(i) == tab}, stock)
                    current = tab
        finally:
            self.task.send_key("esc", after_sleep=0.18)
        return stock
