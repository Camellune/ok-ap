"""Durable terminal ledger. Only a complete backpack scan can change stock or credit a request."""

import json
import math
import os
import time
from collections import Counter
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import RLock
from uuid import uuid4

from PySide6.QtCore import QLockFile

from src.core.user_data import HOME_TERMINAL_FILE
from src.data.home_buildings import HomeBuilding
from src.data.home_orders import BACKPACK_ITEMS, FOOD_PRIORITIES, TERMINAL_RECIPES, output_ids, stock_count
from src.home.planner import PARTICLES, Order, Plan, plan_items

MAX_QUANTITY = 99999


@dataclass(slots=True)
class Rule:
    threshold: int
    quantity: int
    enabled: bool = True
    kiln: bool = False


@dataclass(slots=True)
class Request:
    item: int
    quantity: int
    source: str
    done: int = 0
    kiln: bool = False

    owner: str = ""

    @property
    def remaining(self):
        return self.quantity - self.done


@dataclass(slots=True)
class Slot:
    building: str
    index: int
    item: int
    quantity: int
    started: float
    baseline: float
    observed: int = 0
    id: str = field(default_factory=lambda: uuid4().hex)


@dataclass(slots=True)
class TerminalState:
    updated: float = 0
    stale: bool = False
    stock: Counter[int] = field(default_factory=Counter)
    delta: Counter[int] = field(default_factory=Counter)
    rules: dict[int, Rule] = field(default_factory=dict)
    requests: list[Request] = field(default_factory=list)
    running: Counter[int] = field(default_factory=Counter)
    uncertain: Counter[int] = field(default_factory=Counter)
    delivery: Counter[int] = field(default_factory=Counter)

    slots: list[Slot] = field(default_factory=list)
    next_check: float = 0
    receipts: dict[str, str] = field(default_factory=dict)
    issued: list[int] = field(default_factory=list)
    account: str = ""
    deliver_after: int = 0
    delivery_orders: list[Order] = field(default_factory=list)

    def rebind(self, account):
        if account == self.account:
            return
        if self.pending or self.running or self.slots or self.uncertain or self.delivery or self.deliver_after:
            raise ValueError("Unsettled home requests")
        self.account = account
        self.updated = 0
        self.stale = True
        self.stock.clear()
        self.delta.clear()
        self.requests.clear()
        self.issued.clear()
        self.receipts.clear()
        self.next_check = 0

    def queue_order(self, member, operation, item, quantity, *, kiln=False):
        if self.receipts.get(member) == operation:
            return True
        if any(r.owner == member for r in self.pending):
            return False
        self.request(item, quantity, "queue", kiln=kiln)
        self.requests[-1].owner = member
        self.receipts[member] = operation
        return True

    @property
    def pending(self):
        return [r for r in self.requests if r.remaining]

    def request(self, item, quantity, source="manual", *, kiln=False):
        if (
            item not in TERMINAL_RECIPES
            or (source == "board" and item in FOOD_PRIORITIES)
            or type(quantity) is not int
            or quantity <= 0
        ):
            raise ValueError("Invalid crafting request")
        self.requests.append(Request(item, quantity, source, kiln=kiln))

    def snapshot(self, counts, *, verified_only=False):
        if any(k not in BACKPACK_ITEMS or type(v) is not int or v < 0 for k, v in counts.items()):
            raise ValueError("Invalid inventory")
        new = Counter(counts)
        self.delta = Counter()
        if self.updated:
            self.delta.update(new)
            self.delta.subtract(self.stock)
            self.delta = Counter({k: v for k, v in self.delta.items() if v})
        self.stock = new
        self.updated = time.time()
        self.stale = False
        gains = +self.delta
        credits = Counter()
        # A priority batch may arrive in several real stacks. Assign those
        # gains once, before making any remaining gains available to requests.
        for active in (self.running, self.uncertain):
            if verified_only and active is self.uncertain:
                continue
            for key in sorted(active, key=lambda k: k in FOOD_PRIORITIES):
                if verified_only and stock_count(gains, key) != active[key]:
                    continue
                for actual in output_ids(key):
                    received = min(active[key], gains[actual])
                    active[key] -= received
                    gains[actual] -= received
                    credits[key] += received
                if not active[key]:
                    del active[key]
        if not verified_only:
            credits.update(gains)
        # Attribute each unit to at most one request, in confirmation order.
        if not self.running:
            self.slots.clear()
            self.next_check = 0
        elif self.slots:
            # A new inventory baseline invalidates the old slot evidence.
            self.slots.clear()
            self.next_check = 0
        for request in self.requests:
            n = min(request.remaining, credits[request.item])
            request.done += n
            credits[request.item] -= n
        self.requests = self.pending

    def replenish(self, issued: set[int]):
        """Run at most once per item per operation, even across multiple dependency scans."""
        if not self.updated or self.stale:
            return
        busy = {r.item for r in self.pending} | self.running.keys() | self.uncertain.keys()
        for item, rule in self.rules.items():
            if (
                rule.enabled
                and item not in issued
                and item not in busy
                and stock_count(self.stock, item) < rule.threshold
            ):
                self.request(item, rule.quantity, "rule", kiln=rule.kiln)
                issued.add(item)

    def order(self, targets, *, kiln, followup=()):
        """Reserve the board's full demand but issue only the uncovered quantities."""
        if any(key not in BACKPACK_ITEMS for key in targets):
            raise ValueError("Invalid delivery item")
        self.delivery = Counter(targets)
        self.delivery_orders = list(followup)
        self.deliver_after = len(self.delivery_orders)
        requested = Counter()
        for req in self.pending:
            requested[req.item] += req.remaining
        for key, count in (self.delivery - self.stock - requested).items():
            self.request(key, count, "board", kiln=kiln)

    def confirm_delivery(self, order):
        """Only a counted submission can release one matching card's reservation."""
        self.delivery_orders.remove(order)
        self.deliver_after = 0
        self.delivery -= Counter({order.item: order.quantity})
        self.stale = True

    def schedule(self, particles=None):
        # Only a planning copy is debited. Keep the scanned amounts intact for the next delta.
        available = self.stock - self.delivery
        if particles is not None:
            available[PARTICLES] = particles
        plan = Plan()
        # Plan whole groups when possible so flexible ingredients never take a
        # mandatory stack. A blocked request must not starve independent work.
        # The per-request fallback must give fixed ingredients the same
        # precedence as the combined plan, even if another request is blocked.
        pending = sorted(self.pending, key=lambda r: r.item in FOOD_PRIORITIES)
        groups = [(r.kiln, [Order(r.item, r.remaining)]) for r in pending]
        if pending and len({r.kiln for r in pending}) == 1:
            combined = plan_items([o for _, orders in groups for o in orders], available, kiln=pending[0].kiln)
            if not combined.missing:
                return combined
        for kiln, orders in groups:
            part = plan_items(orders, available, kiln=kiln)
            plan.targets.update(part.targets)
            plan.missing.update(part.missing)
            if part.missing:
                continue
            plan.used.update(part.used)
            plan.jobs.extend(part.jobs)
            available.subtract(part.used)
            if particles is None:
                available.pop(PARTICLES, None)
        return plan

    def preview(self, item, quantity, *, kiln=False):
        available = self.stock - self.delivery - self.schedule().used
        return plan_items([Order(item, quantity)], available, kiln=kiln)

    def cancel_pending(self):
        self.requests.clear()
        self.running.clear()
        self.uncertain.clear()
        self.delivery.clear()
        self.delivery_orders.clear()
        self.deliver_after = 0
        self.issued.clear()
        self.slots.clear()
        self.next_check = 0
        self.stale = True


def _counts(values):
    return Counter({int(k): v for k, v in values.items()})


def _valid_amount(n):
    return type(n) is int and 0 < n <= MAX_QUANTITY


class TerminalStore:
    """Short transactions shared between the Qt thread and executor. Never hold a lock during game I/O."""

    def __init__(self, path: Path = HOME_TERMINAL_FILE):
        self.path = path
        self._lock = RLock()

    def read(self) -> TerminalState:
        with self._lock:
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                return TerminalState()
            if not isinstance(data, dict) or data.get("version") not in (1, 2):
                raise ValueError("Invalid terminal file")
            state = TerminalState(
                updated=data["updated"],
                slots=[Slot(**row) for row in data.get("slots", [])],
                next_check=data.get("next_check", 0),
                receipts=data.get("receipts", {}),
                issued=data.get("issued", []),
                account=data.get("account", ""),
                deliver_after=data.get("deliver_after", 0),
                delivery_orders=[Order(**row) for row in data.get("delivery_orders", [])],
                stale=data["stale"],
                rules={int(key): Rule(**value) for key, value in data["rules"].items()},
                requests=[Request(**r) for r in data["requests"]],
                **{key: _counts(data[key]) for key in ("stock", "delta", "running", "uncertain", "delivery")},
            )
            try:
                # The GUI formats this value using the local system clock.
                time.localtime(state.updated)
            except (OSError, OverflowError, TypeError, ValueError) as error:
                raise ValueError("Invalid terminal timestamp") from error
            reserved = Counter()
            for order in state.delivery_orders:
                if type(order.item) is not int or order.item not in BACKPACK_ITEMS or not _valid_amount(order.quantity):
                    raise ValueError("Invalid delivery order")
                reserved[order.item] += order.quantity
            if (
                type(state.updated) not in (float, int)
                or state.updated < 0
                or type(state.stale) is not bool
                or type(state.deliver_after) is not int
                or state.deliver_after < 0
                or len(state.delivery_orders) > 15
                or (state.delivery_orders and reserved != state.delivery)
                or ("delivery_orders" in data and state.deliver_after not in (0, len(state.delivery_orders)))
                or not isinstance(state.account, str)
                or len({row.id for row in state.slots}) != len(state.slots)
                or any(
                    not isinstance(row.id, str) or not row.id or row.baseline != state.updated for row in state.slots
                )
                or not isinstance(state.receipts, dict)
                or any(not isinstance(v, str) for v in state.receipts.values())
                or not isinstance(state.issued, list)
                or any(k not in TERMINAL_RECIPES for k in state.issued)
                or type(state.next_check) not in (int, float)
                or not math.isfinite(state.next_check)
                or state.next_check < 0
                or any(
                    row.item not in TERMINAL_RECIPES
                    or not _valid_amount(row.quantity)
                    or type(row.observed) is not int
                    or not 0 <= row.observed <= row.quantity
                    or type(row.index) is not int
                    or not 0 <= row.index < 4
                    or HomeBuilding(row.building) not in TERMINAL_RECIPES[row.item].buildings
                    or not all(
                        type(v) in (float, int) and math.isfinite(v) and v >= 0 for v in (row.started, row.baseline)
                    )
                    for row in state.slots
                )
                or (
                    state.slots
                    and any(
                        sum(s.quantity for s in state.slots if s.item == item) != state.running[item]
                        for item in state.running.keys() | {s.item for s in state.slots}
                    )
                )
                or any(
                    k not in TERMINAL_RECIPES
                    or not _valid_amount(v.threshold)
                    or not _valid_amount(v.quantity)
                    or type(v.enabled) is not bool
                    or type(v.kiln) is not bool
                    for k, v in state.rules.items()
                )
                or any(
                    r.item not in TERMINAL_RECIPES
                    or (r.source == "board" and r.item in FOOD_PRIORITIES)
                    or type(r.quantity) is not int
                    or type(r.done) is not int
                    or type(r.kiln) is not bool
                    or r.quantity <= 0
                    or not 0 <= r.done <= r.quantity
                    or not isinstance(r.owner, str)
                    or r.source not in ("board", "manual", "rule", "queue")
                    for r in state.requests
                )
                or any(k not in BACKPACK_ITEMS or type(v) is not int for k, v in state.delta.items())
                or any(
                    k not in allowed or type(v) is not int or v < 0
                    for table, allowed in (
                        (state.stock, BACKPACK_ITEMS),
                        (state.delivery, BACKPACK_ITEMS),
                        (state.running, TERMINAL_RECIPES),
                        (state.uncertain, TERMINAL_RECIPES),
                    )
                    for k, v in table.items()
                )
            ):
                raise ValueError("Invalid terminal data")
            # Older files also stored completed requests. Drop them after validation.
            state.requests = state.pending
            if not state.delivery_orders:
                # Legacy v2 only recorded a count. Keep the reservation for a
                # manual board scan, never spend it on unidentified cards.
                state.deliver_after = 0
            return state

    @contextmanager
    def _write_lock(self):
        self.path.parent.mkdir(exist_ok=True, parents=True)
        lock = QLockFile(str(self.path) + ".lock")
        if not lock.tryLock(1000):
            raise BlockingIOError(str(self.path))
        try:
            yield
        finally:
            lock.unlock()

    @contextmanager
    def edit(self):
        with self._lock, self._write_lock():
            state = self.read()
            yield state
            self.path.parent.mkdir(exist_ok=True, parents=True)
            data = {
                "version": 2,
                "account": state.account,
                "receipts": state.receipts,
                "issued": state.issued,
                "slots": [asdict(row) for row in state.slots],
                "next_check": state.next_check,
                "deliver_after": state.deliver_after,
                "delivery_orders": [asdict(order) for order in state.delivery_orders],
                "updated": state.updated,
                "stale": state.stale,
                "rules": {k: asdict(v) for k, v in state.rules.items()},
                "requests": [asdict(r) for r in state.requests],
                "stock": state.stock,
                "delta": state.delta,
                "running": state.running,
                "uncertain": state.uncertain,
                "delivery": state.delivery,
            }
            temp = None
            try:
                with NamedTemporaryFile(dir=self.path.parent, delete=False) as output:
                    temp = Path(output.name)
                    output.write(json.dumps(data, separators=(",", ":"), allow_nan=False).encode())
                    output.flush()
                    os.fsync(output.fileno())
                temp.replace(self.path)
            finally:
                if temp is not None:
                    temp.unlink(missing_ok=True)


terminal_store = TerminalStore()
