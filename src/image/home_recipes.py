"""Match transparent item textures in the production list and the selected recipe pane."""

import cv2
import numpy as np
from ok.feature.Box import Box

from src.data.home_buildings import ITEM_DIR, HomeBuilding
from src.data.home_orders import BACKPACK_ITEMS, ORDER_RECIPES
from src.data.home_recipes import RECIPES_BY_BUILDING, HomeRecipe
from src.image.home_items import color_error, crop, detail_area, item_score, item_template

# All dimensions refer to a 1080p game frame, including the transparent margin of the texture.
INGREDIENT_COUNTS = ((0.676, 0.373), (0.703, 0.469), (0.777, 0.496), (0.840, 0.489))
RECIPE_GRID = (0.245, 0.155, 0.627, 0.861)
_DETAIL = (1573, 311, 144)
_INGREDIENTS = ((1298, 361, 66), (1349, 466, 66))


def _card_scores(gray, icon, side, *, ignore_center):
    template, mask = item_template(icon, side, gray=True, ignore_center=ignore_center)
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
    texture, mask = item_template(icon, side)
    threshold = 0.56 if compact else 0.70
    cards = []
    for _ in range(8):
        _, score, _, (u, v) = cv2.minMaxLoc(scores)
        if score < threshold:
            break
        # Luminance alone cannot separate similarly shaded lumber and ingots.
        confidence = score - color_error(area, texture, mask, u, v)
        if confidence >= 0.44:
            cards.append(Box(x + u, y + v, side, side, confidence=confidence))
        radius = side // 2
        scores[max(0, v - radius) : v + radius + 1, max(0, u - radius) : u + radius + 1] = 0
    return sorted(cards, key=lambda card: card.confidence, reverse=True)


def _distinguish_ingredients(frame, expected: HomeRecipe, other: HomeRecipe):
    # Some outputs (the two compasses) share the exact same texture.
    checked = False
    for placement, slot, other_slot in zip(_INGREDIENTS, expected.ingredients, other.ingredients, strict=False):
        name, rival = slot.icon, other_slot.icon
        if not name or not rival or name == rival:
            continue
        area = detail_area(frame, placement)
        score = item_score(area, ITEM_DIR / name)
        if score < 0.70 or score < item_score(area, ITEM_DIR / rival) + 0.03:
            return False
        checked = True
    return checked


def matches_recipe_detail(frame, expected: HomeRecipe, building: HomeBuilding) -> bool:
    if building is HomeBuilding.ELEMENTAL_KILN:
        icon = _recipe_icon(expected)
        return bool(icon and building in expected.buildings and item_score(detail_area(frame, _DETAIL), icon) >= 0.70)
    choices = RECIPES_BY_BUILDING.get(building, {}).values()
    if not expected.icon or expected not in choices:
        return False
    detail = detail_area(frame, _DETAIL)
    score = item_score(detail, ITEM_DIR / expected.icon)
    if score < 0.70:
        return False
    for other in choices:
        if other.recipe_id == expected.recipe_id:
            continue
        if other.icon == expected.icon:
            if not _distinguish_ingredients(frame, expected, other):
                return False
        elif other.icon and item_score(detail, ITEM_DIR / other.icon) >= score - 0.03:
            return False
    return True


def _level(frame, x, y):
    return np.median(crop(frame, x - 0.002, y - 0.002, x + 0.002, y + 0.002))


def material_choice_info(frame):
    """Locate the selected material's magnifier in the substitution dialog."""
    if not (
        _level(frame, 0.198, 0.257) > 228
        and _level(frame, 0.797, 0.287) > 228
        and 194 < _level(frame, 0.624, 0.680) < 236
        and _level(frame, 0.775, 0.691) < 95
    ):
        return None
    left, top = 0.321, 0.469
    strip = cv2.cvtColor(crop(frame, left, top, 0.788, 0.520), cv2.COLOR_BGR2GRAY)
    _, _, components, _ = cv2.connectedComponentsWithStats((strip < 167).astype(np.uint8))
    height, width = frame.shape[:2]
    icons = [
        (left + (x + w / 2) / width, top + (y + h / 2) / height)
        for x, y, w, h, area in components[1:]
        if 0.025 * height < h < 0.036 * height and 0.88 < w / h < 1.12 and 0.58 < area / (w * h) < 0.87
    ]
    return icons[0] if len(icons) == 1 else None


def material_slot_selected(frame, x: int) -> bool:
    """Check the gold top border of the requested slot on a 1920×1080 picker frame."""
    strip = frame[354:397, x - 36 : x + 36]
    hsv = cv2.cvtColor(strip, cv2.COLOR_BGR2HSV)
    gold = cv2.inRange(hsv, np.array([12, 32, 190]), np.array([35, 255, 255]))
    return bool((gold > 0).mean(axis=1).max() > 0.5)


def has_red_ingredient_count(frame):
    height, width = frame.shape[:2]
    for x, y in INGREDIENT_COUNTS:
        number = crop(frame, x - 0.035, y - 0.012, x + 0.035, y + 0.012)
        hue, saturation, brightness = cv2.split(cv2.cvtColor(number, cv2.COLOR_BGR2HSV))
        red = ((hue <= 9) | (hue >= 173)) & (saturation >= 108) & (brightness >= 175)
        _, _, glyphs, _ = cv2.connectedComponentsWithStats(red.astype("uint8"))
        # Only count red marks with the size of a digit. Nearby ingredient artwork can also be red.
        if any(
            top > 0
            and top + h < number.shape[0]
            and width * 0.001 <= w <= width * 0.013
            and height * 0.007 <= h <= height * 0.021
            and area >= 0.16 * w * h
            for _, top, w, h, area in glyphs[1:]
        ):
            return True
    return False
