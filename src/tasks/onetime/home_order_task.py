from src.core.base_game_task import BaseGameTask
from src.icons import Icons
from src.tasks.home_orders.board import OrderBoard
from src.tasks.home_orders.inventory import HomeInventory
from src.tasks.home_orders.planner import inventory_items
from src.tasks.home_orders.production import OrderProduction
from src.tasks.onetime.home_daily_task import HomeDailyTask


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
        self.info_set(self.tr("已提交订单"), 0)
        self.get_task_by_class(HomeDailyTask).claim()
        board = OrderBoard(self)
        orders = board.scan(ordinary=self.config.get("提交普通订单", False))
        if not orders:
            return

        kiln = self.config.get("使用元素石炉转换", False)
        wanted = inventory_items(orders, kiln=kiln) - board.pending_stock.keys()
        stock = HomeInventory(self).scan(wanted)
        stock.update(board.pending_stock)
        production = OrderProduction(self)
        accepted, jobs = production.prepare(orders, stock, kiln)
        self.log_info(f"Reserved {len(accepted)}/{len(orders)} orders, batches: {jobs}")
        if jobs:
            production.run(jobs, stock)
        if accepted:
            before = board.submitted
            board.scan(deliver_only=True, limit=len(accepted))
            if board.submitted - before < len(accepted):
                self.log_warning("Some planned orders could not be delivered")
        self.log_info(f"Home orders delivered: {board.submitted}")
