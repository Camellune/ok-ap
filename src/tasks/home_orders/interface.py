"""Shared home production UI parsing and material selection checks."""

import re
import unicodedata

import cv2
import numpy as np
from opencc import OpenCC

_SIMPLIFY = OpenCC("t2s")


class OrderReadError(RuntimeError):
    """A game view could not be verified well enough to change the order or queue."""


def clean(text):
    return "".join(unicodedata.normalize("NFKC", text).split())


def item_name(text):
    # The OCR can alternate between simplified and traditional glyphs for the same label.
    return _SIMPLIFY.convert(clean(text))


def ratio(text):
    match = re.fullmatch(r"([\d,.]+[KkMm万萬]?)\/(\d+)", clean(text))
    if match and int(match[2]) > 0:
        return match[1], int(match[2])
    return None


def crop(frame, left, top, right, bottom):
    h, w = frame.shape[:2]
    return frame[round(top * h) : round(bottom * h), round(left * w) : round(right * w)]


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
