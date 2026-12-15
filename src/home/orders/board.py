"""Read each board row once. Submitted cards leave holes until the board is reopened."""

import re
from collections.abc import Callable
from dataclasses import dataclass

import cv2

from src.data.page import page_home_order
from src.home.planner import Order
from src.home.reading import HomeReadError, clean, ratio, recognize
from src.image.home_items import reference_frame
from src.image.home_order_board import board_row


@dataclass(slots=True)
class BoardScan:
    orders: list[Order]
    submitted: int


class OrderBoard:
    def __init__(self, task):
        self.task = task

    def _count(self, frame):
        (text,) = recognize(self.task, [frame[95:124, 1256:1330]])
        if not re.fullmatch(r"\d+/\d+", text):
            # Long translations can shift the counter relative to the centered title.
            words = self.task.ocr(0.55, 0.08, 0.76, 0.126, frame=frame, threshold=0.55)
            text = clean("".join(b.name for b in sorted(words, key=lambda b: b.center()[0])))
        if (match := re.search(r"(\d+)/(\d+)", text)) and 0 <= int(match[1]) <= int(match[2]) <= 15:
            return int(match[1])
        return None

    def _wait_count(self, expected=None):
        for frame in self.task.loop(6, raise_if_time_out=False):
            if frame is None or not self.task._ui_page_appear_in_frame(page_home_order, frame):
                continue
            image = reference_frame(frame)
            count = self._count(image)
            if count is not None and (expected is None or count == expected):
                return count
            self.task.sleep(0.12)
        raise HomeReadError(f"Could not confirm order count (expected {expected})")

    def _row(self, row, size, previous_y=None):
        previous = None
        for frame in self.task.loop(3, raise_if_time_out=False):
            if frame is None:
                continue
            image = reference_frame(frame)
            cards = board_row(image)
            # A partial scroll can still show four badges. Check the row's final position
            # and wait for the animation to stop before reading its quantity strips.
            if (
                len(cards) == size
                and len({c.x for c in cards}) == size
                and all(268 <= c.y <= 346 or (row and 565 <= c.y <= 622) for c in cards)
                and (previous_y is None or abs(cards[0].y - previous_y) > 3)
            ):
                sample = image[180:900:8, 635:1840:8]
                if previous is not None and cv2.absdiff(sample, previous).mean() < 1.2:
                    return image, cards
                previous = sample.copy()
            self.task.sleep(0.04)
        raise HomeReadError(f"Could not verify order row {row + 1} ({size} cards)")

    def _orders(self, frame, cards):
        targets = [card for card in cards if card.tier > 1 and not card.ready]
        labels = recognize(self.task, [card.quantity(frame) for card in targets])
        for card, text in zip(targets, labels, strict=True):
            amount = ratio(text)
            if (
                amount
                and amount[0].isdecimal()
                and int(amount[0]) < amount[1]
                and (item := card.identify(frame, amount[1]))
            ):
                yield Order(item, amount[1])
                continue
            raise HomeReadError(f"Unknown tier {card.tier} order at {card.x}, {card.y}: {text!r}")

    def scan(
        self,
        *,
        ordinary=False,
        planned: list[Order] | None = None,
        on_delivery: Callable[[Order], None] | None = None,
        on_submit: Callable[[int], None] | None = None,
    ) -> BoardScan:
        """On a return visit, only submit freshly identified cards still in the plan."""
        pending = list(planned) if planned is not None else None
        if pending == []:
            return BoardScan([], 0)
        if not self.task.ui_ensure(page_home_order):
            raise HomeReadError("Could not open the order board")
        initial = remaining = self._wait_count()
        orders = []
        previous_y = None
        for offset in range(0, initial, 4):
            if offset:
                self.task.scroll_relative(0.665, 0.5, -15, after_sleep=0.22)
            image, cards = self._row(offset // 4, min(4, initial - offset), previous_y)
            previous_y = cards[0].y
            if pending is None:
                orders.extend(self._orders(image, cards))
            for card in cards:
                if not card.ready or (card.tier == 1 and (pending is not None or not ordinary)):
                    continue
                # Another delivery in the row can spend the same stack.
                current = self.task.next_frame()
                if current is None or not self.task._ui_page_appear_in_frame(page_home_order, current):
                    raise HomeReadError("Left the order board before delivery")
                frame = reference_frame(current)
                visible = board_row(frame)
                ready = next(
                    (
                        c
                        for c in visible
                        if c.x == card.x and abs(c.y - card.y) <= 3 and c.tier == card.tier and c.ready
                    ),
                    None,
                )
                if ready is None:
                    if card.tier > 1 and pending is None:
                        updated = [c for c in visible if c.x == card.x and c.tier == card.tier and not c.ready]
                        orders.extend(self._orders(frame, updated))
                    continue
                order = None
                if pending is not None:
                    (label,) = recognize(self.task, [ready.quantity(frame)])
                    amount = ratio(label)
                    if (
                        not amount
                        or (amount[0].isdecimal() and int(amount[0]) < amount[1])
                        or not (item := ready.identify(frame, amount[1]))
                    ):
                        continue
                    order = Order(item, amount[1])
                    if order not in pending:
                        continue
                self.task.click(*ready.button, after_sleep=0.8)
                remaining = self._wait_count(remaining - 1)
                if pending is not None and order is not None:
                    pending.remove(order)
                    if on_delivery is not None:
                        on_delivery(order)
                if on_submit is not None:
                    on_submit(initial - remaining)
                if pending == []:
                    return BoardScan([], initial - remaining)

        return BoardScan(orders, initial - remaining)
