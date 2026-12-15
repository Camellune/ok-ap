"""Read the backpack's nine-column grid without opening individual item panels."""

from collections import defaultdict
from dataclasses import dataclass
from functools import cache

import cv2
import numpy as np

from src.data.home_orders import BACKPACK_ITEMS
from src.image.home_items import item_score, item_texture

# All food subtypes share the first (all food) tab.
TABS = {31: (526, 258), 32: (702, 258), 33: (879, 258), 34: (1054, 258), 203: (526, 363)}
COLUMNS = (313, 432, 551, 671, 790, 909, 1028, 1148, 1267)
RARITY_BGR = np.array([(173, 159, 134), (129, 210, 38), (255, 170, 52), (255, 81, 140), (41, 182, 255)])


def backpack_tab(item: int) -> int:
    tab = BACKPACK_ITEMS[item].tab
    return 203 if tab in (204, 206) else tab


def active_tab(frame):
    for tab, (x, y) in TABS.items():
        if (frame[y - 13 : y + 13, 175:202, 2] > 185).sum() > 100 and (
            frame[177:201, x - 13 : x + 13, 2] > 185
        ).sum() > 100:
            return tab
    return None


def _vector(image):
    small = cv2.resize(image, (24, 24), interpolation=cv2.INTER_AREA).astype(np.float32)
    if small.shape[2] == 4:
        small = (small[:, :, :3] - 232) * (small[:, :, 3:] / 255)
    else:
        small -= 232
    # Ignore the rarity strip, stars, and the food category tag.
    small[:5, :5] = 0
    flat = small[:21].flatten()
    return flat / max(cv2.norm(flat), 1.0)


@cache
def _gallery(tab):
    groups = defaultdict(list)
    for key, item in BACKPACK_ITEMS.items():
        if backpack_tab(key) == tab:
            groups[item.icon].append(key)
    return tuple(groups.values()), np.stack([_vector(item_texture(path)) for path in groups])


def _grade(frame, x, y):
    strip = frame[y + 80 : y + 91, x - 28 : x + 28].astype(np.int16)
    blue, green, red = cv2.split(strip)
    stars = (blue - red > 14) & (blue > green - 3) & (red < 215)
    columns = np.flatnonzero(stars.sum(axis=0) >= 2)
    return round((columns[-1] - columns[0] + 1) / 8.5) if columns.size else 0


def _rows(frame):
    # The last scroll is clamped. Locate the top edge of the first card in
    # each complete row independently of both item art and rarity colour.
    side = frame[:, 269:358, 1][:, np.r_[:12, 77:89]].mean(axis=1)
    edges = np.flatnonzero((side[1:] > 155) & (side[:-1] <= 155)) + 1
    rows = []
    for y in edges:
        if (
            230 <= y <= 810
            and (not rows or y - rows[-1] > 110)
            and side[y - 7 : y - 2].mean() < 140
            and side[y + 3 : y + 16].mean() > 155
        ):
            rows.append(int(y))
    # The selected card has a three pixel highlight around its edges.
    if len(rows) > 1 and rows[1] - rows[0] > 134:
        rows[0] = rows[1] - 133
    elif len(rows) == 1 and rows[0] < 236:
        rows[0] += 3
    return rows


@dataclass(frozen=True, slots=True)
class Cell:
    x: int
    y: int
    items: tuple[int, ...]

    def number(self, frame):
        return frame[self.y + 98 : self.y + 119, self.x - 37 : self.x + 38]


def grid(frame, tab):
    """Return matched item cells and wheel ticks to the next unread row."""
    rows = _rows(frame)
    cards = []
    for y in rows:
        for x in COLUMNS:
            if frame[y + 8 : y + 76, x - 46 : x - 37, 1].mean() < 145:
                break
            cards.append((x, y))
    if not cards:
        return [], 0

    groups, vectors = _gallery(tab)
    samples = np.stack([_vector(frame[y - 1 : y + 94, x - 47 : x + 48]) for x, y in cards])
    scores = cv2.gemm(samples, vectors, 1, np.empty((0, 0), np.float32), 0, flags=cv2.GEMM_2_T)
    cells = []
    for (x, y), row in zip(cards, scores, strict=True):
        best, other = np.argsort(row)[-2:][::-1]
        # The card edge and the icon can be a couple of pixels out of sync
        # during a tab change. Keep the same cutoff and still verify with
        # the masked template below when only an offset matches.
        if row[best] < 0.77 and not any(
            vectors[best] @ _vector(frame[y - 1 + dy : y + 94 + dy, x - 47 : x + 48]) >= 0.77 for dy in (2, -2)
        ):
            continue
        if row[best] < 0.92 or row[best] - row[other] < 0.025:
            area = frame[y - 5 : y + 98, x - 51 : x + 52]
            first, second = sorted(
                ((item_score(area, BACKPACK_ITEMS[groups[i][0]].icon), i) for i in (best, other)), reverse=True
            )
            if first[0] < 0.58 or first[0] - second[0] < 0.045:
                continue
            best = first[1]
        group = groups[best]
        if len({BACKPACK_ITEMS[key].rarity for key in group}) > 1:
            bar = frame[y + 94 : y + 96, x + 30 : x + 42].mean(axis=(0, 1))
            rarity = np.linalg.norm(RARITY_BGR - bar, axis=1).argmin()
            group = [key for key in group if BACKPACK_ITEMS[key].rarity == rarity]
        if any(BACKPACK_ITEMS[key].grade for key in group):
            grade = _grade(frame, x, y)
            group = [key for key in group if BACKPACK_ITEMS[key].grade == grade]
        if group:
            cells.append(Cell(x, y, tuple(group)))
    # A wheel tick moves about 33 reference pixels. If the first row was clipped
    # there can be four complete rows instead of five. Never skip the partial row.
    next_top = rows[-1] + 133
    more = cards[-1][0] == COLUMNS[-1] and (
        next_top + 5 > 925 or frame[next_top + 5 : next_top + 17, 268:279, 1].mean() > 155
    )
    return cells, 4 * len(rows) if more else 0
