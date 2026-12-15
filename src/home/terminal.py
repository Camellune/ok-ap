"""Durable terminal ledger. Only a complete backpack scan can change stock or credit a request."""

import json
import time
from collections import Counter
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import RLock

from src.core.user_data import HOME_TERMINAL_FILE
from src.data.home_orders import BACKPACK_ITEMS, ITEM_RECIPES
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

    @property
    def remaining(self):
        return self.quantity - self.done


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

    @property
    def pending(self):
        return [r for r in self.requests if r.remaining]

    def request(self, item, quantity, source="manual", *, kiln=False):
        if item not in ITEM_RECIPES or type(quantity) is not int or quantity <= 0:
            raise ValueError("Invalid crafting request")
        self.requests.append(Request(item, quantity, source, kiln=kiln))

    def snapshot(self, counts):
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
        # An unacknowledged click stays reserved until a real increase or explicit cancellation.
        for active in (self.running, self.uncertain):
            received = active & gains
            active -= received
            gains -= received
        # Attribute each unit to at most one request, in confirmation order.
        gains = +self.delta
        for request in self.requests:
            n = min(request.remaining, gains[request.item])
            request.done += n
            gains[request.item] -= n
        self.requests = self.pending

    def replenish(self, issued: set[int]):
        """Run at most once per item per operation, even across multiple dependency scans."""
        if not self.updated or self.stale:
            return
        busy = {r.item for r in self.pending} | self.running.keys() | self.uncertain.keys()
        for item, rule in self.rules.items():
            if rule.enabled and item not in issued and item not in busy and self.stock[item] < rule.threshold:
                self.request(item, rule.quantity, "rule", kiln=rule.kiln)
                issued.add(item)

    def order(self, targets, *, kiln):
        """Reserve the board's full demand but issue only the uncovered quantities."""
        self.delivery = Counter(targets)
        requested = Counter()
        for req in self.pending:
            requested[req.item] += req.remaining
        for key, count in (self.delivery - self.stock - requested).items():
            self.request(key, count, "board", kiln=kiln)

    def schedule(self, particles=None):
        # Only a planning copy is debited. Keep the scanned amounts intact for the next delta.
        available = self.stock - self.delivery
        if particles is not None:
            available[PARTICLES] = particles
        plan = Plan()
        # Plan whole groups when possible so flexible ingredients never take a
        # mandatory stack. A blocked request must not starve independent work.
        pending = self.pending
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
            if not isinstance(data, dict) or data.get("version") != 1:
                raise ValueError("Invalid terminal file")
            state = TerminalState(
                updated=data["updated"],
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
            if (
                type(state.updated) not in (float, int)
                or state.updated < 0
                or type(state.stale) is not bool
                or any(
                    k not in ITEM_RECIPES
                    or not _valid_amount(v.threshold)
                    or not _valid_amount(v.quantity)
                    or type(v.enabled) is not bool
                    or type(v.kiln) is not bool
                    for k, v in state.rules.items()
                )
                or any(
                    r.item not in ITEM_RECIPES
                    or type(r.quantity) is not int
                    or type(r.done) is not int
                    or type(r.kiln) is not bool
                    or r.quantity <= 0
                    or not 0 <= r.done <= r.quantity
                    or r.source not in ("board", "manual", "rule")
                    for r in state.requests
                )
                or any(k not in BACKPACK_ITEMS or type(v) is not int for k, v in state.delta.items())
                or any(
                    k not in BACKPACK_ITEMS or type(v) is not int or v < 0
                    for table in (state.stock, state.running, state.uncertain, state.delivery)
                    for k, v in table.items()
                )
            ):
                raise ValueError("Invalid terminal data")
            # Older files also stored completed requests. Drop them after validation.
            state.requests = state.pending
            return state

    @contextmanager
    def edit(self):
        with self._lock:
            state = self.read()
            yield state
            self.path.parent.mkdir(exist_ok=True, parents=True)
            data = {
                "version": 1,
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
                    output.write(json.dumps(data, separators=(",", ":")).encode())
                temp.replace(self.path)
            finally:
                if temp is not None:
                    temp.unlink(missing_ok=True)


terminal_store = TerminalStore()
