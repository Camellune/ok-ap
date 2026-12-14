"""Match transparent item textures in the production list and the selected recipe pane."""

from functools import lru_cache

import cv2
import numpy as np
from ok.feature.Box import Box

from src.data.home_buildings import ITEM_DIR, HomeBuilding
from src.data.home_orders import BACKPACK_ITEMS, ORDER_RECIPES
from src.data.home_recipes import RECIPES_BY_BUILDING, HomeRecipe

# All dimensions refer to a 1080p game frame, including the transparent margin of the texture.
RECIPE_GRID = (0.245, 0.155, 0.627, 0.861)
_DETAIL = (1573, 311, 144)
_INGREDIENTS = ((1298, 361, 66), (1349, 466, 66))


@lru_cache(maxsize=128)
def _texture(path):
    image = cv2.imdecode(np.fromfile(path, np.uint8), cv2.IMREAD_UNCHANGED)
    if image is None or image.ndim != 3 or image.shape[2] != 4:
        raise ValueError(f"Invalid recipe texture: {path}")
    return image


@lru_cache(maxsize=384)
def _template(path, side, *, gray=False, ignore_center=False):
    icon = cv2.resize(_texture(path), (side, side), interpolation=cv2.INTER_AREA)
    mask = (icon[:, :, 3] > 230).astype(np.uint8)
    if ignore_center:
        # A padlock obscures the center of locked resonance cards.
        cv2.circle(mask, (side // 2, side // 2), round(side * 0.21), 0, -1)
    if not mask.any():
        raise ValueError(f"Empty opaque region in recipe texture: {path}")
    return (cv2.cvtColor(icon, cv2.COLOR_BGRA2GRAY) if gray else icon[:, :, :3].copy()), mask


def _color_error(area, texture, mask, x, y):
    side = len(texture)
    region = area[y : y + side, x : x + side, :3]
    return cv2.norm(region, texture, cv2.NORM_L1, mask) / (3 * 255 * cv2.countNonZero(mask))


def _card_scores(gray, icon, side, *, ignore_center):
    template, mask = _template(icon, side, gray=True, ignore_center=ignore_center)
    # Masked correlation with a minimum contrast. Plain normalized matching also
    # reports very high scores on the almost uniform backgrounds of other cards.
    weights = mask.astype(np.float32)
    count = weights.sum()
    centered = (template - (template * weights).sum() / count) * weights
    centered /= max(np.linalg.norm(centered), 1e-6)
    total = cv2.matchTemplate(gray, weights, cv2.TM_CCORR)
    squares = cv2.matchTemplate(gray * gray, weights, cv2.TM_CCORR)
    energy = squares - total * total / count
    scores = cv2.matchTemplate(gray, centered, cv2.TM_CCORR)
    scores /= np.sqrt(np.maximum(energy, count * 8**2))
    return scores


def _recipe_icon(recipe):
    if recipe.icon:
        return ITEM_DIR / recipe.icon
    if HomeBuilding.ELEMENTAL_KILN in recipe.buildings and recipe in ORDER_RECIPES.values():
        return BACKPACK_ITEMS[recipe.products[0].item.item_id].icon
    return None


def find_recipe_cards(frame, recipe: HomeRecipe, building: HomeBuilding):
    icon = _recipe_icon(recipe)
    if not icon or building not in recipe.buildings:
        return []
    compact = building.compact_cards
    height, width = frame.shape[:2]
    left, top, right, bottom = RECIPE_GRID
    side = round((78 if compact else 116) * height / 1080)
    # Include transparent edges of icons in the first row under the tab bar.
    x, y = round(width * left), round(height * (0.225 if building.has_recipe_tabs else top)) - side // 8
    area = frame[y : round(height * bottom), x : round(width * right)]
    if side < 1 or min(area.shape[:2]) < side:
        return []
    # Unavailable recipes can be desaturated. Only the detail check can confirm a selection.
    gray = cv2.cvtColor(area, cv2.COLOR_BGR2GRAY).astype(np.float32)
    scores = _card_scores(gray, icon, side, ignore_center=False)
    if building is HomeBuilding.RESONANCE:
        np.maximum(scores, _card_scores(gray, icon, side, ignore_center=True), out=scores)
    texture, mask = _template(icon, side)
    threshold = 0.56 if compact else 0.70
    cards = []
    for _ in range(8):
        _, score, _, (u, v) = cv2.minMaxLoc(scores)
        if score < threshold:
            break
        # Luminance alone cannot separate similarly shaded lumber and ingots.
        confidence = score - _color_error(area, texture, mask, u, v)
        if confidence >= 0.44:
            cards.append(Box(x + u, y + v, side, side, confidence=confidence))
        radius = side // 2
        scores[max(0, v - radius) : v + radius + 1, max(0, u - radius) : u + radius + 1] = 0
    return sorted(cards, key=lambda card: card.confidence, reverse=True)


def _detail_area(frame, placement):
    x, y, size = placement
    height, width = frame.shape[:2]
    cx, cy = round(x * width / 1920), round(y * height / 1080)
    radius = round((size // 2 + 8) * height / 1080)
    region = frame[cy - radius : cy + radius, cx - radius : cx + radius, :3]
    side = size // 2 + 8
    return cv2.resize(region, (side, side), interpolation=cv2.INTER_AREA)


def _score(area, path):
    texture, mask = _template(path, area.shape[0] - 8)
    scores = cv2.matchTemplate(area, texture, cv2.TM_CCOEFF_NORMED, mask=mask)
    # Masked normalization can produce NaN or infinity in flat areas.
    scores[~np.isfinite(scores) | (scores > 1.001)] = 0
    _, score, _, (x, y) = cv2.minMaxLoc(scores)
    return score - _color_error(area, texture, mask, x, y)


def matches_collection_preview(frame, icon: str) -> bool:
    """The first item in the collection preview is fixed, unlike the harvest bubble."""
    return _score(_detail_area(frame, (350, 595, 80)), ITEM_DIR / icon) >= 0.70


def _distinguish_ingredients(frame, expected: HomeRecipe, other: HomeRecipe):
    # Some outputs (the two compasses) share the exact same texture.
    checked = False
    for placement, slot, other_slot in zip(_INGREDIENTS, expected.ingredients, other.ingredients, strict=False):
        name, rival = slot.icon, other_slot.icon
        if not name or not rival or name == rival:
            continue
        area = _detail_area(frame, placement)
        score = _score(area, ITEM_DIR / name)
        if score < 0.70 or score < _score(area, ITEM_DIR / rival) + 0.03:
            return False
        checked = True
    return checked


def matches_recipe_detail(frame, expected: HomeRecipe, building: HomeBuilding) -> bool:
    if building is HomeBuilding.ELEMENTAL_KILN:
        icon = _recipe_icon(expected)
        return bool(icon and building in expected.buildings and _score(_detail_area(frame, _DETAIL), icon) >= 0.70)
    choices = RECIPES_BY_BUILDING.get(building, {}).values()
    if not expected.icon or expected not in choices:
        return False
    detail = _detail_area(frame, _DETAIL)
    score = _score(detail, ITEM_DIR / expected.icon)
    if score < 0.70:
        return False
    for other in choices:
        if other.recipe_id == expected.recipe_id:
            continue
        if other.icon == expected.icon:
            if not _distinguish_ingredients(frame, expected, other):
                return False
        elif other.icon and _score(detail, ITEM_DIR / other.icon) >= score - 0.03:
            return False
    return True
