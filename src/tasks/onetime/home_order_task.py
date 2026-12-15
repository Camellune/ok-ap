from src.core.base_game_task import BaseGameTask
from src.home.harvest import claim_home
from src.home.orders.board import OrderBoard
from src.home.scheduler import TerminalRunner
from src.home.terminal import terminal_store
from src.icons import Icons


class HomeOrderTask(BaseGameTask):
    scroll_cursor_delay = 0.06
    once_sleep_time = 0.45

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.name = "一键家园订单"
        self.description = "提交家园订单，并在材料充足时安排建筑并行制作。"
        self.icon = Icons.Task
        self.default_config = {"提交普通订单": False, "使用元素石炉转换": False}

    def run(self):
        counter = self.tr("已提交订单")
        self.info_set(counter, 0)
        claim_home(self)
        board = OrderBoard(self)
        scan = board.scan(
            ordinary=self.config.get("提交普通订单", False),
            on_submit=lambda n: self.info_set(counter, n),
        )
        state = terminal_store.read()
        if not scan.orders and not state.pending and not any(r.enabled for r in state.rules.values()):
            if state.updated:
                with terminal_store.edit() as state:
                    state.stale = True
            return
        try:
            count = TerminalRunner(self).fulfil_orders(scan.orders, kiln=self.config.get("使用元素石炉转换", False))
            if count:
                # Delivery invalidates the snapshot. Defer the next scan until it is needed.
                with terminal_store.edit() as state:
                    state.stale = True
                delivery = board.scan(
                    deliver_limit=count, on_submit=lambda n: self.info_set(counter, scan.submitted + n)
                )
                if delivery.submitted < count:
                    self.log_warning("Some planned orders could not be delivered")
        finally:
            with terminal_store.edit() as state:
                state.delivery.clear()
        self.log_info("Home order processing finished")
