from src.core.base_game_task import BaseGameTask
from src.home.harvest import claim_home
from src.home.inventory import HomeInventory
from src.home.orders.board import OrderBoard
from src.home.orders.planner import inventory_items
from src.home.orders.scheduler import OrderProduction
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
        if not scan.orders:
            return

        kiln = self.config.get("使用元素石炉转换", False)
        wanted = inventory_items(scan.orders, kiln=kiln) - scan.known_stock.keys()
        stock = HomeInventory(self).scan(wanted)
        stock.update(scan.known_stock)
        production = OrderProduction(self)
        accepted, jobs = production.prepare(scan.orders, stock, kiln)
        self.log_info(f"Reserved {len(accepted)}/{len(scan.orders)} orders, batches: {jobs}")
        if jobs:
            production.run(jobs, stock)
        submitted = scan.submitted
        if accepted:
            delivery = board.scan(
                deliver_limit=len(accepted), on_submit=lambda n: self.info_set(counter, scan.submitted + n)
            )
            submitted += delivery.submitted
            if delivery.submitted < len(accepted):
                self.log_warning("Some planned orders could not be delivered")
        self.log_info(f"Home orders delivered: {submitted}")
