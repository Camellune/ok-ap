"""Production queue state, row validation and compatibility with saved plans."""

from dataclasses import dataclass
from enum import Enum

from src.data.home_buildings import HomeBuilding
from src.data.home_recipes import HOME_RECIPES, RECIPES_BY_BUILDING, HomeRecipe

MAX_REQUESTED_QUANTITY = 99999
QUEUE_KEY = "家园生产队列"
# Existing configs and named plans persist the recipe key under this field.
_RECIPE_FIELD = "product"
_REMOVED_RECIPES = (
    "shalulu_ritual_weapon",
    "shalulu_ritual_bonfire",
    "world_tree_wedge",
    "tomato_baked_eggs",
    "hardwood",
    "bright_tin_ore",
    "mirror_iron_ore",
    "void_iron_ore",
    "starbond_shard",
    "hard_stone",
    "intact_hide",
)


class ProductionStatus(Enum):
    BUSY = "建筑忙碌"
    READ_FAILED = "无法读取建筑队列"
    BUILDING_NOT_FOUND = "未找到建筑"
    RECIPE_NOT_FOUND = "未找到配方"
    OUT_OF_MATERIALS = "原材料不足以再制作 1 件"
    UNCONFIRMED = "批次待核对"


@dataclass
class ProductionEntry:
    building: HomeBuilding
    recipe_key: str
    quantity: int
    scheduled: int = 0
    status: ProductionStatus | None = None

    @property
    def recipe(self) -> HomeRecipe:
        return HOME_RECIPES[self.recipe_key]

    @property
    def selection(self) -> tuple[str, str, int]:
        return self.building.value, self.recipe_key, self.quantity

    @property
    def needs_batch(self):
        return self.scheduled < self.quantity and self.status in (
            None,
            ProductionStatus.BUSY,
            ProductionStatus.READ_FAILED,
            ProductionStatus.RECIPE_NOT_FOUND,
        )


def production_selection(building: str, recipe_key: str) -> dict[str, str]:
    return {"building": building, _RECIPE_FIELD: recipe_key}


def empty_production_row():
    return {**production_selection("", ""), "quantity": 1}


def production_row_recipe_key(row: dict) -> str:
    key = row.get(_RECIPE_FIELD)
    return key if isinstance(key, str) else ""


def migrate_production_rows(rows):
    """Keep stored quantities and discard retired recipes from older queues."""
    if not isinstance(rows, list):
        return rows
    blank = empty_production_row()
    migrated = []
    for row in rows:
        if isinstance(row, dict):
            if row.get("building") == HomeBuilding.ELEMENTAL_KILN or production_row_recipe_key(row) in _REMOVED_RECIPES:
                continue
            if "continuous" in row:
                row = {key: value for key, value in row.items() if key != "continuous"}
        if row != blank:
            migrated.append(row)
    return migrated


def production_row_building(row) -> str:
    """Recognize the building of supported recipes saved before the building selector."""
    building = row.get("building")
    if isinstance(building, str):
        return building
    key = production_row_recipe_key(row)
    recipe = HOME_RECIPES.get(key)
    # Both used to be shop-only in queues without a building field.
    if key in ("rolled_omelette", "friendship_dumplings"):
        return HomeBuilding.COOKING_SHOP.value
    return recipe.buildings[0].value if recipe and recipe.buildings else ""


class InvalidProductionQueue(ValueError):
    def __init__(self, field: str, position: int = 0):
        super().__init__(f"Invalid production queue field {field} at row {position}")
        self.field = field
        self.position = position

    def message(self, tr) -> str:
        if self.field == "queue":
            return tr("请先选择家园配方并填写数量。")
        if self.field == "building":
            return tr("请为队列第 {number} 项选择建筑。").format(number=self.position)
        if self.field == "recipe":
            return tr("请为队列第 {number} 项选择配方。").format(number=self.position)
        return tr("生产队列含有无效的配方或数量。")


def parse_production_queue(rows) -> list[ProductionEntry]:
    if not isinstance(rows, list) or not rows:
        raise InvalidProductionQueue("queue")
    entries = []
    for position, row in enumerate(rows, 1):
        if not isinstance(row, dict):
            raise InvalidProductionQueue("row", position)
        key = production_row_building(row)
        if key not in RECIPES_BY_BUILDING:
            raise InvalidProductionQueue("building", position)
        building = HomeBuilding(key)
        recipe_key = production_row_recipe_key(row)
        if recipe_key not in RECIPES_BY_BUILDING[building]:
            raise InvalidProductionQueue("recipe", position)
        quantity = row.get("quantity", 1)
        if type(quantity) is not int or not 1 <= quantity <= MAX_REQUESTED_QUANTITY:
            raise InvalidProductionQueue("quantity", position)
        entries.append(ProductionEntry(building, recipe_key, quantity))
    return entries
