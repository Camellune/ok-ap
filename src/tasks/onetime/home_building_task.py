"""家园建筑列表扫描与任务基类。"""

from typing import Final

from cv2.typing import MatLike
from ok import WaitFailedException
from ok.feature.Box import Box

from src.core.base_game_task import BaseGameTask
from src.data.feature_list import FeatureList
from src.data.home_buildings import HomeBuilding
from src.data.home_recipes import RECIPES_BY_BUILDING
from src.data.page import page_home, page_main
from src.image.home_buildings import BUILDING_GRID, building_grid_clear, find_building_cards, matches_building_detail
from src.image.stability import hamming_distance, perceptual_hash


class HomeBuildingTask(BaseGameTask):
    """扫描并处理家园建筑。

    家园建筑扫描流程：
    ├─ 进入建筑管理
    ├─ 每轮扫描可见建筑
    │  ├─ _find_row_buildings 单帧识别所有可见行
    │  ├─ 按行列倒序逐个调用 _visit_building
    │  │  ├─ 点击建筑，等待生产队列出现
    │  │  ├─ 调用子类处理建筑
    │  │  └─ 返回建筑管理
    │  ├─ 每处理完一个建筑计数一次，达到数量上限立即停止
    │  └─ 向下滚动两行，画面未移动则停止
    └─ 扫描结束后返回主界面
    """

    MAX_SCROLLS: Final = 5
    IDLE_SLOT_BOX = (0.105, 0.510, 0.165, 0.866)
    QUEUE_CAPACITY = 4
    MAX_BUILDINGS: int
    building: HomeBuilding

    def _production_queue_visible(self, frame) -> bool:
        """用队列折角确认当前帧仍是建筑详情页。"""
        return (
            frame is not None
            and self.find_one(
                FeatureList.home_production_queue,
                box=self.box_of_screen(0.175, 0.65, 0.26, 0.81),
                threshold=0.8,
                frame=frame,
            )
            is not None
        )

    def _on_building(self, frame) -> bool:
        # 列表滚动时也会经过同一坐标，队列和建筑必须在同一帧内出现。
        return self._production_queue_visible(frame) and matches_building_detail(frame, self.building)

    def wait_building_open(self, pre_action=None) -> None:
        """翻书完成并确认目标建筑后即可操作。"""
        self.wait_until(
            lambda: self._on_building(self.frame),
            time_out=10,
            pre_action=pre_action,
            raise_if_not_found=True,
        )

    def _count_idle_slots(self, frame: MatLike | None) -> int | None:
        """统计空位模板的命中数，缺少画面时返回 None。"""
        if frame is None:
            return None
        return len(
            self.find_feature(
                FeatureList.home_production_idle,
                box=self.box_of_screen(*self.IDLE_SLOT_BOX),
                frame=frame,
                limit=self.QUEUE_CAPACITY,
            )
        )

    def process_building(self) -> None:
        """处理已打开的建筑，由子类实现。"""
        raise NotImplementedError

    def _wait_click_claim(self, area: Box, time_out: float = 0.25, after_sleep: float = 0):
        """等待家园建筑详情中的领取篮子出现并点击。

        Args:
            area: 搜索领取篮子的区域。
            time_out: 等待篮子出现的最长时间，单位为秒。
            after_sleep: 点击后等待的时间，单位为秒。

        Returns:
            找到篮子并点击时为 True，超时未找到时为 False。
        """
        return self.wait_click_feature(
            FeatureList.home_hatch_collect,
            box=area,
            time_out=time_out,
            raise_if_not_found=False,
            after_sleep=after_sleep,
        )

    def _building_list_visible(self, frame) -> bool:
        return frame is not None and self.find_one(FeatureList.home_building_check, frame=frame) is not None

    def _building_list_ready(self, frame) -> bool:
        return self._building_list_visible(frame) and building_grid_clear(frame)

    def _building_list_frame(self):
        """返回时右侧页签先于详情面板淡出，等到卡片之间露出纸面再读列表。"""
        for frame in self.loop(5, raise_if_time_out=False):
            if self._building_list_ready(frame):
                return frame
        raise WaitFailedException("Building Management did not appear")

    def _find_row_buildings(self) -> dict[tuple[int, int], Box]:
        """第一张有效列表帧即返回，包括没有目标建筑的情况。"""
        return find_building_cards(self._building_list_frame(), self.building)

    def _close_building(self) -> None:
        self.send_key("esc", after_sleep=0)
        self._building_list_frame()

    def _return_to_building_list(self) -> None:
        """复用已打开的列表，从生产详情返回，或从家园主页点击管理入口。"""
        frame = self.next_frame()
        if frame is None:
            raise WaitFailedException("Missing frame while opening Building Management")
        if self._building_list_visible(frame):
            return
        if self._production_queue_visible(frame) or any(matches_building_detail(frame, b) for b in RECIPES_BY_BUILDING):
            self._close_building()
            return
        if not self.ui_ensure(page_home):
            raise WaitFailedException("Could not reach home")
        self.wait_click_feature(FeatureList.home_building_manage, time_out=10, raise_if_not_found=True, after_sleep=0)

    def _visit_building(self, station: Box) -> None:
        """进入建筑，处理后返回建筑管理。

        Args:
            station: 建筑模板匹配框。
        """

        retry_at = 0.0

        def enter():
            nonlocal retry_at
            now = self.active_time()
            if now >= retry_at and self._building_list_ready(self.frame):
                self.click_box(station, after_sleep=0)
                retry_at = now + 1

        self.wait_building_open(pre_action=enter)
        self.logger.info(f"建筑扫描：已进入坐标 {station.center()} 的建筑")
        self.process_building()
        self._close_building()

    def _scroll_to_next_row_at_end(self) -> bool:
        """向下滚动两行，并判断列表是否已到末尾。

        Returns:
            bool: 滚动前后的列表画面近似不变时返回 True。
        """
        area = self.box_of_screen(*BUILDING_GRID)
        before = perceptual_hash(area.crop_frame(self.next_frame()))
        self.scroll_relative(0.5, 0.5, -18, after_sleep=0.2)
        after = perceptual_hash(area.crop_frame(self.next_frame()))
        return hamming_distance(before, after) <= 3

    def run(self) -> None:
        """遍历建筑列表，处理目标建筑并返回主界面。"""
        self._return_to_building_list()
        matched = 0
        for scroll_index in range(self.MAX_SCROLLS):
            self.logger.info(f"建筑扫描：检查第 {scroll_index + 1} 屏")
            stations = self._find_row_buildings()
            # 末尾画面可能与上一屏重叠，倒数第二行可能已识别过，因此先处理最后一行。
            for indices in sorted(stations, reverse=True):
                self._visit_building(stations[indices])
                matched += 1
                if matched >= self.MAX_BUILDINGS:
                    break
            if matched >= self.MAX_BUILDINGS or self._scroll_to_next_row_at_end():
                self.logger.info("建筑扫描：结束")
                break
        else:
            self.logger.warning(f"建筑扫描：达到 {self.MAX_SCROLLS} 次滚动上限")
        self._building_list_frame()
        self.send_key("esc", after_sleep=0)
        self.ui_ensure(page_main)
