"""Backpack and order IDs from the same release as the full home recipe catalog."""

import json
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

from src.data.home_buildings import HOME_DIR, ITEM_DIR
from src.data.home_recipes import RECIPES_BY_ID


@dataclass(frozen=True, slots=True)
class BackpackItem:
    name: str
    tab: int
    grade: int
    rarity: int
    icon: Path


def _load():
    data = json.loads((HOME_DIR / "orders/orders.json").read_text(encoding="utf-8"))
    items = {int(key): BackpackItem(**{**row, "icon": ITEM_DIR / row["icon"]}) for key, row in data["items"].items()}
    demands = defaultdict(set)
    for tier, materials in data["orders"].values():
        # Even two-material ordinary orders are submitted by button state only.
        if tier == 1:
            continue
        ((item, count),) = materials
        demands[tier, count].add(item)
    return items, dict(demands)


BACKPACK_ITEMS, ORDER_DEMANDS = _load()

# A terminal selection identifies the actual backpack stack, including its grade.
# Equipment, construction and currencies use different ID namespaces.
ITEM_RECIPES = {
    product.item.item_id: recipe
    for recipe in RECIPES_BY_ID.values()
    if recipe.buildings
    for product in recipe.products
    if product.item.item_type == 3 and product.item.item_id in BACKPACK_ITEMS
}
CRAFTS_BY_BUILDING = defaultdict(dict)
for _recipe in ITEM_RECIPES.values():
    for _building in _recipe.buildings:
        CRAFTS_BY_BUILDING[_building][_recipe.recipe_id] = _recipe
