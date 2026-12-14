"""Stable home building identities shared by navigation, production and the queue editor."""

import json
from enum import StrEnum, auto, unique
from functools import cache
from pathlib import Path

from src.data.feature_list import FeatureList

RECIPE_DIR = Path(__file__).resolve().parents[2] / "assets" / "home_recipes"


@cache
def home_catalog() -> dict:
    return json.loads((RECIPE_DIR / "recipes.json").read_text(encoding="utf-8"))


@unique
class HomeBuilding(StrEnum):
    """The lowercase member name is the persisted key. The numeric ID comes from home_building."""

    game_id: int
    feature: FeatureList | None

    def __new__(cls, key: str, game_id: int, feature: FeatureList | None = None):
        member = str.__new__(cls, key)
        member._value_ = key
        member.game_id = game_id
        member.feature = feature
        return member

    # Declaration order also determines the order in the production menu.
    WORKBENCH = auto(), 10000, FeatureList.home_building_crafting_table
    WORKSHOP = auto(), 20231, FeatureList.home_building_workshop
    FURNACE = auto(), 20041, FeatureList.home_building_furnace
    SMELTERY = auto(), 20201, FeatureList.home_building_smeltery
    TANNING_TABLE = auto(), 20071, FeatureList.home_building_tanning_table
    TANNERY = auto(), 20211, FeatureList.home_building_tannery
    SPINNING_WHEEL = auto(), 20081, FeatureList.home_building_spinning_wheel
    WEAVERY = auto(), 20221, FeatureList.home_building_weavery
    ALCHEMY = auto(), 90011, FeatureList.home_building_alchemy
    RESONANCE = auto(), 110011, FeatureList.home_building_resonance
    MILL = auto(), 20141, FeatureList.home_building_mill
    COOKING_POT = auto(), 100011, FeatureList.home_building_pot
    COOKING_SHOP = auto(), 20271, FeatureList.home_building_kitchen

    ELEMENTAL_KILN = auto(), 20091, FeatureList.home_building_elemental_kiln
    FORGE = auto(), 20241, FeatureList.home_building_forge
    HATCH_STATION = auto(), 30231, FeatureList.home_hatch_station
    WEAPON_BENCH = auto(), 20051
    ARMOR_BENCH = auto(), 20101
    ARMOR_SHOP = auto(), 20251

    KIBO_DINING_TABLE = auto(), 10011
    DRY_FIELD = auto(), 20161
    FARM_HUT = auto(), 20171
    FERTILE_FIELD = auto(), 20331
    SAPSTONE_BOAT = auto(), 30051
    CAMPFIRE_PILLAR = auto(), 30061
    BRAZIER = auto(), 30071
    WOODEN_CART = auto(), 30081
    SPIRIT_DRUM = auto(), 30091
    SHALULU_FISH_STALL = auto(), 30101
    LILAC_PLANTER = auto(), 30111
    EMERGENCY_FOOD = auto(), 30121
    ROCKING_HORSE = auto(), 30131
    STRAIGHT_LAMP = auto(), 30141
    STUMP_MEETING = auto(), 30151
    OWL_TOTEM = auto(), 30161
    WOLF_GOD_TRIBUTE = auto(), 30171
    HONEY_FLOWER_PLANTER = auto(), 30181
    WILD_BERRY_PLANTER = auto(), 30191
    TILTED_LAMP = auto(), 30201
    CURVED_LAMP = auto(), 30211
    MUSHROOM_STUMP = auto(), 30221
    KIBO_SHRINE = auto(), 30241
    GATHERING_STATION = auto(), 30261
    SHALULU_DORM = auto(), 50011
    FRIS_DORM = auto(), 50021
    TRADING_POST = auto(), 60011
    ELEMENTAL_STAR_WEDGE = auto(), 80011
    ORCHARD = auto(), 130011
    WIND_COPPER_MINE = auto(), 130021
    STARLIGHT_MINE = auto(), 130031
    ELEMENTAL_ALTAR = auto(), 130041
    FEEDING_POINT = auto(), 130051
    KIBO_DISPLAY = auto(), 130101
    BRIGHT_TIN_MINE = auto(), 130111
    MIRROR_IRON_MINE = auto(), 130121
    VOID_IRON_MINE = auto(), 130131
    FLAME_TOTEM = auto(), 140001
    WIND_TOTEM = auto(), 140002
    ROCK_TOTEM = auto(), 140003
    VERDANT_TOTEM = auto(), 140004
    FROST_TOTEM = auto(), 140005
    WAVE_TOTEM = auto(), 140006
    THUNDER_TOTEM = auto(), 140007
    LIGHT_TOTEM = auto(), 140008
    DARK_TOTEM = auto(), 140009
    VITALITY_TOTEM = auto(), 140010

    @classmethod
    def from_id(cls, game_id: int) -> "HomeBuilding":
        return _BY_ID[game_id]

    @property
    def template(self) -> FeatureList:
        if self.feature is None:
            raise ValueError(f"No building template for {self.value}")
        return self.feature

    @property
    def _record(self) -> dict:
        return home_catalog()["buildings"][str(self.game_id)]

    @property
    def display_name(self) -> str:
        return self._record["name"]

    @property
    def compact_cards(self) -> bool:
        return self._record.get("list_type") == 1

    @property
    def tabs(self) -> tuple[int, ...]:
        return tuple(self._record.get("tabs", ()))

    @property
    def has_recipe_tabs(self) -> bool:
        # The mill has one category and does not show a tab selector.
        return len(self.tabs) > 1


_BY_ID = {building.game_id: building for building in HomeBuilding}
