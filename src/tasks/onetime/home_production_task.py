"""Dispatch a recipe queue and report confirmed production quantities."""

from src.core.base_game_task import BaseGameTask
from src.data.home_production_queue import (
    QUEUE_KEY,
    InvalidProductionQueue,
    ProductionEntry,
    ProductionStatus,
    migrate_production_rows,
    parse_production_queue,
)
from src.home.queue import QueueRunner
from src.icons import Icons


class HomeProductionTask(BaseGameTask):
    repeat_config_key = "循环运行"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.name = self.tr("生产队列")
        self.description = self.tr("按所选配方在家园建筑中安排生产。")
        self.icon = Icons.Task
        self.default_config = {QUEUE_KEY: [], self.repeat_config_key: False}
        self.config_description = {self.repeat_config_key: "等待空位并继续排产，已排产数量跨轮累计。"}
        self.config_type = {QUEUE_KEY: {"type": "home_production_queue"}}
        self.production_progress: tuple[tuple[tuple[str, str, int], str, str, str], ...] = ()

    def load_config(self):
        super().load_config()
        self.config[QUEUE_KEY] = migrate_production_rows(self.config[QUEUE_KEY])

    def info_clear(self):
        super().info_clear()
        self.production_progress = ()

    def _configured_entries(self):
        return self.production_entries(self.config.get(QUEUE_KEY, []))

    def production_entries(self, rows) -> list[ProductionEntry]:
        try:
            return parse_production_queue(rows)
        except InvalidProductionQueue as exc:
            raise ValueError(exc.message(self.tr)) from exc

    def _publish_progress(self, entries):
        progress = []
        for index, entry in enumerate(entries, 1):
            count = f"{entry.scheduled} / {entry.quantity}"
            if entry.scheduled == entry.quantity:
                status = f"✓ {self.tr('已排产')}"
            elif entry.status is ProductionStatus.UNCONFIRMED:
                status = self.tr("批次待核对")
            elif entry.scheduled:
                status = self.tr("已排产")
            else:
                status = self.tr("待生产")
            reason = self.tr(entry.status.value) if entry.status not in (None, ProductionStatus.UNCONFIRMED) else ""
            progress.append((entry.selection, count, status, reason))
            if self.production_progress[index - 1 : index] != (progress[-1],):
                name = self.tr(entry.recipe.name)
                self.info_set(f"{index}. {name}", " · ".join(filter(None, (count, status, reason))))
        self.production_progress = tuple(progress)

    def run(self):
        entries = self._configured_entries()
        repeat = bool(self.config.get(self.repeat_config_key, False))
        self.production_progress = ()
        QueueRunner(self).run(entries, repeat=repeat, publish=self._publish_progress)
