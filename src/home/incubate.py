"""孵化桩补蛋。每次开工只点击一次，确认空位减少后再选下一颗。"""

import re

from ok import WaitFailedException

from src.data.feature_list import FeatureList
from src.home.hatch import HatchCollector
from src.home.production import count_idle_slots
from src.home.reading import clean
from src.image.home_hatch import Egg, has_card_cost, scroll_position, visible_eggs


class HatchIncubator(HatchCollector):
    MAX_EGG_SCROLLS = 18

    def __init__(self, task, *, include_special: bool = False):
        super().__init__(task)
        self.include_special = include_special
        self.started = 0
        self._occupied_prefix = 0

    def process_building(self) -> None:
        super().process_building()
        # 只有本桩的蛋移到最前面。去掉本桩状态条和不孵的特殊蛋后，之前顺序放入的蛋仍占据列表前部。
        self._occupied_prefix = self.started
        frame, free = self._queue()
        for _ in range(free):
            if not self._start_next(frame, free):
                break
            frame, free = self._queue(after_start=free)
            self.started += 1
            self.task.logger.info(f"自动孵蛋：已放入 {self.started} 颗，本桩剩余 {free} 个空位")

    def _queue(self, *, after_start: int | None = None):
        """连续两帧确认空位。点击开始后才允许处理星结卡弹窗，并要求恰好减少一个空位。"""
        task = self.task
        toggled = confirmed = False
        previous = None
        for frame in task.loop(10, raise_if_time_out=False):
            if frame is not None and self.nav.on_building(frame, self.building) and not self._notice_visible(frame):
                free = count_idle_slots(task, frame)
                if free == previous and (after_start is None or free == after_start - 1):
                    return frame, free
                previous = free
            else:
                previous = None
                if (
                    after_start is not None
                    and frame is not None
                    and not confirmed
                    and (action := self._card_action(frame))
                ):
                    if action.name == FeatureList.confirm_button_2:
                        task.click(action, after_sleep=0)
                        confirmed = True
                    elif not toggled:
                        task.click(action, after_sleep=0)
                        toggled = True
            task.sleep(0.12)
        if after_start is not None:
            raise WaitFailedException(task.tr("未能确认孵化已开始，已停止放入奇波蛋。"))
        raise WaitFailedException(task.tr("无法确认孵化桩的空位。"))

    def _start_next(self, frame, free: int) -> bool:
        task = self.task
        if (scroll_position(frame) or 0) > 3:
            task.scroll_relative(0.44, 0.49, 100, after_sleep=0.4)
            frame, current = self._queue()
            if current != free or (scroll_position(frame) or 0) > 3:
                raise WaitFailedException(task.tr("无法确认孵化桩的空位。"))
        for page in range(self.MAX_EGG_SCROLLS + 1):
            position = scroll_position(frame)
            eggs = [e for e in visible_eggs(frame) if not e.busy and (self.include_special or not e.special)]
            for egg in eggs[self._occupied_prefix if page == 0 else 0 :]:
                if self._preview(egg, free):
                    task.click(0.82, 0.838, after_sleep=0)
                    return True
                # 运行前已被其他桩占用的蛋只有在预览时才能判断。本桩补下一颗时不再预览它。
                if page == 0:
                    self._occupied_prefix += 1
            if position is None or page == self.MAX_EGG_SCROLLS:
                break
            # 每次滚动不到三行，留出被上下边缘裁掉的格子。不能靠蛋壳图案判断触底。
            task.scroll_relative(0.44, 0.49, -12, after_sleep=0.4)
            frame, current = self._queue()
            if current != free or scroll_position(frame) == position:
                break
        return False

    def _matches_text(self, frame, area, key):
        text = clean("".join(b.name for b in self.task.ocr(*area, frame=frame, threshold=0.6)))
        return any(re.search(p, text) for p in self.task.lang.home_production.matchers_for_all_locales(key))

    def _preview(self, egg: Egg, free: int) -> bool:
        """别的桩占用时，蛋架没有状态条。只允许在当前选中格和右页都明确可开工时提交。"""
        task = self.task
        if not egg.selected:
            task.click(egg.x / 1920, egg.y / 1080, after_sleep=0.25)
        for frame in task.loop(3, raise_if_time_out=False):
            if frame is not None and self.nav.on_building(frame, self.building) and not self._notice_visible(frame):
                selected = next((e for e in visible_eggs(frame) if e.selected), None)
                if selected and selected.x == egg.x and abs(selected.y - egg.y) < 4:
                    if selected.busy or (selected.special and not self.include_special) or not has_card_cost(frame):
                        return False
                    if count_idle_slots(task, frame) == free and self._matches_text(
                        frame, (0.774, 0.811, 0.875, 0.864), "start_hatching"
                    ):
                        return True
            task.sleep(0.12)
        raise WaitFailedException(task.tr("未能确认选中的奇波蛋可以孵化。"))

    def _card_action(self, frame):
        """正文可能被卡片图标分成两段。只在新帧同时读到消耗提示和勾选标记时返回确认。"""
        task = self.task
        confirm = task.find_one(
            FeatureList.confirm_button_2, box=task.box_of_screen(0.565, 0.58, 0.61, 0.65), frame=frame
        )
        if not confirm:
            return None
        check = task.find_one(
            [FeatureList.dialog_remember_uncheck, FeatureList.dialog_remember_check],
            box=task.box_of_screen(0.34, 0.494, 0.49, 0.534),
            frame=frame,
        )
        if not check:
            return None
        if not self._matches_text(frame, (0.27, 0.443, 0.73, 0.502), "hatch_card_prompt"):
            return None
        return confirm if check.name == FeatureList.dialog_remember_check else check
