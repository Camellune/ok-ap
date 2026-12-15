"""Update the home terminal from a fresh collection and backpack scan."""

import time

from src.core.base_game_task import BaseGameTask
from src.home.scheduler import TerminalRunner
from src.icons import Icons


class HomeInventoryTask(BaseGameTask):
    scroll_cursor_delay = 0.06
    once_sleep_time = 0.45

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.name = "更新背包库存"
        self.description = "一键收集家园并扫描背包，按补货规则下单，继续制作未完成的请求。"
        self.icon = Icons.Task
        self.completed_runs = 0

    def run(self):
        TerminalRunner(self).run(refresh=True)
        # A cancelled launch also goes idle. Only a successful run can reopen a plan.
        self.completed_runs += 1

    def continue_production(self, store):
        # Editor jobs do not go through the one-time task login hook.
        self._logged_in = False
        self.ensure_main()
        TerminalRunner(self, store).run()

    def active_time(self):
        job = getattr(self.executor, "current_job", None)
        if job is not None and job.ignore_pause and self.executor.is_executor_thread():
            return time.monotonic()
        return super().active_time()
