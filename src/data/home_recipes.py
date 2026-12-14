"""Home recipes, ingredient requirements and the products they can yield."""

from dataclasses import dataclass, field
from pathlib import Path

from src.data.home_buildings import HomeBuilding, home_catalog


@dataclass(frozen=True, slots=True)
class Item:
    """An item's identity is scoped to its reward type, independent of its role in a recipe."""

    item_type: int
    item_id: int
    name: str = field(compare=False)
    icon: str | None = field(compare=False)


@dataclass(frozen=True, slots=True)
class Ingredient:
    """One way to satisfy a material requirement, with its own required count."""

    item: Item
    count: int
    grade: int | None


@dataclass(frozen=True, slots=True)
class IngredientSlot:
    """Every slot is required. The options within a slot are alternatives."""

    options: tuple[Ingredient, ...]
    material_group: int | None
    food_group: int | None
    affects_quality: bool | None

    @property
    def icon(self) -> str | None:
        # A slot can identify a recipe only if the current choice cannot change its icon.
        icons = {option.item.icon for option in self.options}
        return icons.pop() if len(icons) == 1 else None


@dataclass(frozen=True, slots=True)
class Product:
    """One output variant. Only ordinary production has a source row in the products table."""

    item: Item
    count: int
    product_id: int | None
    grade: int | None
    max_count: int | None


@dataclass(frozen=True, slots=True)
class _Recipe:
    recipe_id: int
    name: str
    buildings: tuple[HomeBuilding, ...]
    group_ids: tuple[int, ...]
    portable: bool
    ingredients: tuple[IngredientSlot, ...]


@dataclass(frozen=True, slots=True)
class HomeRecipe(_Recipe):
    """One production card, potentially covering multiple output grades."""

    products: tuple[Product, ...]
    tab_id: int
    quality_id: int | None

    @property
    def selectable_quality(self) -> bool:
        return self.quality_id is not None

    @property
    def icon(self) -> str | None:
        # The extractor checks that every grade shares the same texture.
        return self.products[0].item.icon


@dataclass(frozen=True, slots=True)
class ForgingRecipe(_Recipe):
    """A drop pool and an optional targeting cost, separate from guaranteed ingredients."""

    difficulty: int
    drop_id: int
    possible_products: tuple[Product, ...]
    targeting_cost: tuple[Ingredient, ...]


class _RecipeLoader:
    def __init__(self, rows: list[dict]):
        self._items: dict[tuple[int, int], Item] = {}
        self._icons = {
            (output["type"], output["id"]): Path(row["icon"]).name
            for row in rows
            if "icon" in row
            for output in row["outputs"]
        }

    def item(self, row: dict) -> Item:
        key = row["type"], row["id"]
        if key not in self._items:
            self._items[key] = Item(*key, row["name"], self._icons.get(key))
        return self._items[key]

    def ingredient(self, row: dict) -> Ingredient:
        return Ingredient(self.item(row), row["count"], row.get("grade"))

    def slot(self, row: dict) -> IngredientSlot:
        options = tuple(self.ingredient(option) for option in row.get("options", (row,)))
        if not options:
            raise ValueError(f"Empty ingredient group: {row}")
        return IngredientSlot(options, row.get("material_group"), row.get("food_group"), row.get("affects_quality"))

    def product(self, row: dict) -> Product:
        return Product(self.item(row), row["count"], row.get("product_id"), row.get("grade"), row.get("max_count"))

    def common_fields(self, row: dict) -> dict:
        return {
            "recipe_id": row["id"],
            "name": row["name"],
            "buildings": tuple(HomeBuilding.from_id(b["id"]) for b in row["buildings"]),
            "group_ids": tuple(row["groups"]),
            "portable": row["portable"],
            "ingredients": tuple(self.slot(material) for material in row["ingredients"]),
        }

    def recipe(self, row: dict) -> HomeRecipe:
        return HomeRecipe(
            **self.common_fields(row),
            products=tuple(self.product(output) for output in row["outputs"]),
            tab_id=row["tab_id"],
            quality_id=row.get("quality_id"),
        )

    def forging_recipe(self, row: dict) -> ForgingRecipe:
        return ForgingRecipe(
            **self.common_fields(row),
            difficulty=row["difficulty"],
            drop_id=row["drop_id"],
            possible_products=tuple(self.product(output) for output in row["possible_outputs"]),
            targeting_cost=tuple(self.ingredient(cost) for cost in row["targeting_cost"]),
        )


def _load_recipes() -> tuple[dict[int, HomeRecipe], dict[int, ForgingRecipe]]:
    data = home_catalog()
    loader = _RecipeLoader(data["recipes"])
    # These IDs come from different game tables and have independent namespaces.
    recipes = {row["id"]: loader.recipe(row) for row in data["recipes"]}
    forging = {row["id"]: loader.forging_recipe(row) for row in data["forging_recipes"]}
    return recipes, forging


RECIPES_BY_ID, FORGING_RECIPES_BY_ID = _load_recipes()

# Stable queue keys for the subset supported by the game UI automation.
RECIPE_IDS = {
    "softwood_board": 302001,
    "chick_woodcarving": 800001,
    "mini_wolf_god_figurine": 800002,
    "leather_kadori_ornament": 800003,
    "forest_mirror_wooden_drum": 800011,
    "floating_tone_wind_chime": 800013,
    "carved_jewelry_box": 800018,
    "light_feather_tin_crown": 800021,
    "cipher_ring_ornament": 800023,
    "condensed_crystal_orb": 800025,
    "soft_fleece_scarf": 800026,
    "colorful_feather_crown": 800029,
    "hardwood_board": 302002,
    "carousel_music_box": 800005,
    "patchwork_leather_landscape": 800007,
    "silver_garden_sculpture": 800008,
    "guli_stove": 800012,
    "rite_of_justice_ornament": 800015,
    "jointed_rockhoof_toy": 800016,
    "stained_glass_ornament": 800017,
    "condensed_glow_pendant": 800022,
    "new_sprout_incense": 800024,
    "spirit_horn_ornament": 800027,
    "sharp_beak_seal": 800028,
    "large_seeking_totem": 180009,
    "small_seeking_totem": 180010,
    "large_sensing_lantern": 180013,
    "small_sensing_lantern": 180014,
    "enzan_compass": 180100,
    "fengrang_compass": 180101,
    "charcoal": 301002,
    "wind_copper_ingot": 304001,
    "bronze_ingot": 304006,
    "dust_stone_brick": 306001,
    "mirror_iron_ingot": 304003,
    "void_iron_ingot": 304005,
    "hard_stone_brick": 306002,
    "rough_leather": 308001,
    "fine_leather": 308002,
    "moon_hemp_cloth": 309002,
    "cloud_cotton_cloth": 309001,
    "ancestral_spirit_droplet": 1600022,
    "ancestral_spirit_rain": 1600023,
    "precious_starbond_card": 501004,
    "distinguished_starbond_card": 501005,
    "radiant_starbond_card": 501006,
    "exceptional_starbond_card": 501007,
    "gilded_starbond_card": 501008,
    "flawless_starbond_card": 501009,
    "unopened_ordinary_memory": 502001,
    "unopened_special_memory": 502002,
    "unopened_precious_memory": 502003,
    "salt": 400701,
    "wheat_flour": 400101,
    "moon_potato_mash": 400201,
    "wolf_pepper_powder": 400301,
    "tomato_sauce": 400401,
    "corn_flour": 400501,
    "pie_flour": 400601,
    "golden_wheat_bread": 9100101,
    "corn_pancake": 9100201,
    "surprise_popcorn": 9100301,
    "poultry_wrap": 9100401,
    "charcoal_grilled_meat": 9100501,
    "creamy_mashed_potatoes": 9100701,
    "tomato_braised_steak": 9101101,
    "moon_potato_stew": 9101201,
    "wolffang_moon_potato": 9101301,
    "shalulu_skewers": 9101401,
    "sweet_pickles": 9101501,
    "carrot_rib_soup": 9101701,
    "savory_omelette": 9101901,
    "small_popo_cake": 9102001,
    "luluca_remedy": 9102101,
    "luluca_nutritious_meal": 9102201,
    "starborn_vegetable_meatballs": 9102301,
    "refreshing_salad": 9102401,
    "wheatfield_breeze": 9102501,
    "fluffy_cloud_candy": 9102801,
    "autumn_country_pie": 9102901,
    "round_pumpkin_bun": 9103001,
    "two_tone_pie_candy": 9103101,
    "lucky_sweet_cake": 9103301,
    "tomato_honey": 9103401,
    "golden_red_honey": 9103501,
    "juicy_meat_stew": 9103601,
    "flying_swallow_souffle": 9103701,
    "crispy_pie_pastry": 9103801,
    "swift_runner": 9104001,
    "honey_moon_potato": 9104101,
    "three_flower_dew": 9104201,
    "fiery_red_fruit": 9104301,
    "overflowing_granary": 9104401,
    "sizzling_salt_baked_meat": 9104501,
    "overnight_wheat": 9104601,
    "honey_pancakes": 9105601,
    "wheat_milk_breakfast": 9105701,
    "rolled_omelette": 9100601,
    "tomato_juice": 9100801,
    "tomato_meatballs": 9100901,
    "warming_stew": 9101001,
    "rich_tomato_noodles": 9101601,
    "wheat_and_thigh_layers": 9101801,
    "harvest_blessing": 9102601,
    "jack_pumpkin_cake": 9102701,
    "friendship_dumplings": 9103201,
    "pearl_mashed_potato": 9103901,
}


HOME_RECIPES = {key: RECIPES_BY_ID[recipe_id] for key, recipe_id in RECIPE_IDS.items()}


def _index_by_building() -> dict[HomeBuilding, dict[str, HomeRecipe]]:
    by_building = {}
    for building in HomeBuilding:
        choices = {key: recipe for key, recipe in HOME_RECIPES.items() if building in recipe.buildings and recipe.icon}
        if choices and building.feature is not None:
            by_building[building] = choices
    return by_building


RECIPES_BY_BUILDING = _index_by_building()
