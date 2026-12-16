"""Search and display backpack stacks using the bundled transparent item art."""

import unicodedata
from functools import lru_cache

from ok.ui.qt.kit.theme import theme
from PySide6.QtCore import QRect, QSize, Qt
from PySide6.QtGui import QFont, QIcon, QPainter, QPen
from PySide6.QtWidgets import QListView, QListWidget, QListWidgetItem, QStyle, QStyledItemDelegate

from src.data.home_orders import BACKPACK_ITEMS, FOOD_PRIORITIES, TERMINAL_RECIPES, output_ids

KEY = Qt.ItemDataRole.UserRole


def _normalize(text):
    return "".join(unicodedata.normalize("NFKC", text).casefold().split()).replace("ü", "v")


@lru_cache(maxsize=2048)
def _syllables(name):
    from pypinyin import Style, pinyin

    return tuple({char, *pinyin(char, style=Style.NORMAL, heteronym=True, strict=False)[0]} for char in name)


def matches_item(name, query, *, chinese):
    """Allow any syllable prefix, including initials and literal Chinese, in one search."""
    query, name = _normalize(query), _normalize(name)
    if query in name:
        return True
    if not chinese or not any("a" <= c <= "z" for c in query):
        return False
    positions = set()
    for options in _syllables(name):
        positions.add(0)
        next_positions = set()
        for start in positions:
            for syllable in options:
                for end, letter in enumerate(syllable, start + 1):
                    if query[end - 1] != letter:
                        break
                    if end == len(query):
                        return True
                    next_positions.add(end)
        positions = next_positions
    return False


def priority_names(widget):
    high = widget.tr("优先高品质食材")
    low = widget.tr("优先低品质食材")
    return {
        key: widget.tr(TERMINAL_RECIPES[key].name) + " · " + (high if priority == "high" else low)
        for key, priority in FOOD_PRIORITIES.items()
    }


@lru_cache(maxsize=640)
def item_icon(key):
    return QIcon(str(BACKPACK_ITEMS[output_ids(key)[0]].icon))


class _StackDelegate(QStyledItemDelegate):
    def sizeHint(self, option, index):
        grid = self.parent()
        assert isinstance(grid, QListView)
        return grid.gridSize()

    def paint(self, painter, option, index):
        key = index.data(KEY)
        name = index.data()
        count, change, craft = index.data(KEY + 1)
        selected = option.state & QStyle.StateFlag.State_Selected
        hover = option.state & QStyle.StateFlag.State_MouseOver
        box = option.rect.adjusted(4, 4, -4, -4)
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        painter.setBrush(theme.color("control_hover" if hover else "surface"))
        painter.setPen(QPen(theme.color("accent" if selected or hover else "border"), 1.5 if selected else 1))
        painter.drawRoundedRect(box, 10, 10)
        x, y = box.center().x(), box.y()
        item_icon(key).paint(painter, QRect(x - 27, y + 7, 54, 54))

        def label(rect, text, role, size, strong=False, align=Qt.AlignmentFlag.AlignCenter):
            font = QFont(option.font)
            font.setPixelSize(size)
            font.setBold(strong)
            painter.setFont(font)
            painter.setPen(theme.color(role))
            painter.drawText(
                rect, align, painter.fontMetrics().elidedText(text, Qt.TextElideMode.ElideRight, rect.width())
            )

        if key in TERMINAL_RECIPES:
            label(QRect(box.right() - 21, y + 3, 18, 18), "+", "accent", 16, True)
        if key in FOOD_PRIORITIES:
            name, _, craft = name.rpartition(" · ")
        elif grade := BACKPACK_ITEMS[key].grade:
            # Keep grades visible even when a localized item name has to be elided.
            name = name.removesuffix(f"  {grade}★")
            label(QRect(box.right() - 24, y + 25, 24, 18), f"{grade}★", "warning", 11, True)
        if change:
            label(
                QRect(box.x() + 6, y + 5, box.width() // 2, 16),
                f"{change:+}",
                "success" if change > 0 else "warning",
                11,
                True,
                Qt.AlignmentFlag.AlignLeft,
            )
        label(box.adjusted(5, 59, -5, -27), name, "text", 13)
        if count or key not in TERMINAL_RECIPES:
            label(box.adjusted(3, 80, -3, -5), f"{count:,}" if count is not None else "—", "text_secondary", 13, True)
        else:
            label(box.adjusted(3, 80, -3, -5), craft, "accent", 12, True)
        painter.restore()


class ItemGrid(QListWidget):
    def __init__(self):
        super().__init__()
        self.setViewMode(QListView.ViewMode.IconMode)
        self.setResizeMode(QListView.ResizeMode.Adjust)
        self.setMovement(QListView.Movement.Static)
        self.setVerticalScrollMode(QListView.ScrollMode.ScrollPerPixel)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
        self.setUniformItemSizes(True)
        self.setMouseTracking(True)
        self.setSpacing(0)
        self.setGridSize(QSize(112, 116))
        self.setItemDelegate(_StackDelegate(self))
        self.setStyleSheet("QListWidget {background: transparent; border: none;}")
        self.setMinimumHeight(150)

    def keyPressEvent(self, event):
        if (
            event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter)
            and self.currentItem()
            and not self.currentItem().isHidden()
        ):
            self.itemClicked.emit(self.currentItem())
            return
        super().keyPressEvent(event)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        width = max(1, self.viewport().width() - 1)
        size = QSize(width // max(1, width // 112), 116)
        if self.gridSize() != size:
            self.setGridSize(size)

    def populate(self, names, state, craft, inventory):
        self.clear()
        for key in sorted(names, key=lambda k: (-state.stock[k], k not in TERMINAL_RECIPES)):
            count = state.stock[key] if state.updated else None
            item = QListWidgetItem(names[key])
            item.setData(KEY, key)
            item.setData(KEY + 1, (count, state.delta[key], craft))
            tip = [names[key]]
            if key not in FOOD_PRIORITIES:
                tip.append(inventory + "  " + (str(count) if count is not None else "—"))
            if key in TERMINAL_RECIPES:
                tip.append(craft)
            item.setToolTip("  ·  ".join(tip))
            self.addItem(item)

    def filter_items(self, text, chinese, mode=0):
        total = 0
        for row in range(self.count()):
            item = self.item(row)
            key = item.data(KEY)
            visible = (
                (mode != 1 or key in TERMINAL_RECIPES)
                and (mode != 2 or bool(item.data(KEY + 1)[0]))
                and (
                    matches_item(item.text(), text, chinese=chinese)
                    or (
                        chinese and key in BACKPACK_ITEMS and matches_item(BACKPACK_ITEMS[key].name, text, chinese=True)
                    )
                )
            )
            item.setHidden(not visible)
            total += int(visible)
        return total
