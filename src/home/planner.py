"""Plan backpack item requests. No screenshots, clocks, or mutable inventory here."""

from collections import Counter
from dataclasses import dataclass, field
from itertools import combinations

from src.data.home_buildings import HomeBuilding
from src.data.home_orders import BACKPACK_ITEMS, ITEM_RECIPES

# The nine currencies are interchangeable and only visible in the kiln picker.
PARTICLES = -1


@dataclass(frozen=True, slots=True)
class Order:
    item: int
    quantity: int


@dataclass(frozen=True, slots=True)
class Batch(Order):
    inputs: tuple[tuple[int, int], ...]

    @property
    def recipe(self):
        return ITEM_RECIPES[self.item]

    @property
    def seconds(self):
        return self.recipe.seconds * self.quantity

    def available(self, stock):
        costs = Counter()
        for key, count in self.inputs:
            costs[key] += count
        return min([self.quantity, *(stock.get(i, 0) // cost for i, cost in costs.items())])


@dataclass(slots=True)
class Plan:
    used: Counter[int] = field(default_factory=Counter)
    missing: Counter[int] = field(default_factory=Counter)
    jobs: list[Batch] = field(default_factory=list)
    # Existing end products reserved for delivery, never used as ingredients.
    kept: Counter[int] = field(default_factory=Counter)
    targets: Counter[int] = field(default_factory=Counter)

    @property
    def production(self):
        result = Counter()
        for job in self.jobs:
            result[job.item] += job.quantity
        return result


def plan_items(orders, stock, *, extra=True, kiln=False, buildings=None) -> Plan:
    """Reserve shared materials once. Manual requests specify additional units.

    A board order instead requests an absolute quantity including existing stock.
    Every current backpack recipe produces one unit per run, at the chosen grade.
    """
    available = Counter(stock)
    plan = Plan()
    for order in orders:
        if order.quantity <= 0:
            raise ValueError("Quantity must be positive")
        plan.targets[order.item] += order.quantity
    if not extra:
        plan.kept = available & plan.targets
        plan.targets -= plan.kept
        available -= plan.kept

    batches = Counter()

    def require(item, quantity, parents):
        if parents:
            used = min(available[item], quantity)
            if used:
                available[item] -= used
                plan.used[item] += used
                quantity -= used
        if not quantity:
            return
        recipe = ITEM_RECIPES.get(item)
        if (
            not recipe
            or item in parents
            or ((parents or not extra) and not kiln and HomeBuilding.ELEMENTAL_KILN in recipe.buildings)
            or (buildings is not None and not any(b in buildings for b in recipe.buildings))
        ):
            plan.missing[item] += quantity
            return
        grade = BACKPACK_ITEMS[item].grade
        inputs = []
        for slot in recipe.ingredients:
            first = slot.options[0]
            if first.item.item_type == 10:
                key, cost = PARTICLES, first.count
                plan.used[key] += cost * quantity
                if key in stock:
                    short = max(0, cost * quantity - available[key])
                    if short:
                        plan.missing[key] += short
                    available[key] = max(0, available[key] - cost * quantity)
            elif slot.material_group:
                # Allocate interchangeable woods and herbs after all fixed costs.
                inputs.append(None)
                continue
            else:
                option = next(o for o in slot.options if o.grade == grade) if slot.affects_quality else first
                key, cost = option.item.item_id, option.count
                require(key, cost * quantity, parents | {item})
            inputs.append((key, cost))
        batches[item, tuple(inputs)] += quantity

    for item, quantity in plan.targets.items():
        require(item, quantity, set())

    for (item, inputs), quantity in batches.items():
        # Split only at a change of ingredient, never once per unit requested.
        while quantity:
            count = quantity
            chosen = list(inputs)
            costs = Counter()
            missing = Counter()
            for index, slot in enumerate(ITEM_RECIPES[item].ingredients):
                if inputs[index] is not None:
                    continue
                option = next(
                    (o for o in slot.options if available[o.item.item_id] - costs[o.item.item_id] >= o.count), None
                )
                if option is None:
                    first = slot.options[0]
                    missing[first.item.item_id] += first.count
                    chosen[index] = (first.item.item_id, first.count)
                    continue
                key = option.item.item_id
                chosen[index] = key, option.count
                costs[key] += option.count
                count = min(count, available[key] // costs[key])
            for key, cost in costs.items():
                available[key] -= count * cost
                plan.used[key] += count * cost
            for key, cost in missing.items():
                plan.missing[key] += count * cost
            plan.jobs.append(Batch(item, count, tuple(chosen)))
            quantity -= count
    return plan


def plan_orders(orders, stock, *, kiln=False, buildings=None):
    """Choose the most complete cards (at most 15), retaining board order on ties."""

    def candidate(cards):
        return plan_items(cards, stock, extra=False, kiln=kiln, buildings=buildings)

    possible = [o for o in orders if o.quantity > 0 and not candidate([o]).missing]
    for size in range(len(possible), 0, -1):
        for group in combinations(possible, size):
            plan = candidate(group)
            if not plan.missing:
                return list(group), plan
    return [], Plan()
