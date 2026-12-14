"""逐桩领取已孵化的奇波，并按列表顺序填充空位。"""

from src.core.account_override_mixin import AccountOverrideMixin
from src.core.base_game_task import BaseGameTask
from src.home.incubate import HatchIncubator
from src.icons import Icons


class HomeIncubateTask(BaseGameTask):
    sub_task_config_name = "HomeIncubateTask"
    sub_task_default_config = {"孵化带特殊标志的蛋": False}
    sub_task_config_description = {
        "孵化带特殊标志的蛋": "关闭时跳过右上角带特殊标志的奇波蛋。开启后按列表顺序一起孵化。",
    }
    _account_override_provider = None
    scroll_cursor_delay = 0.1

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.name = "自动孵蛋"
        self.description = "逐桩领取已孵化的奇波，按列表顺序用星结卡孵蛋，跳过已在孵化或排队的蛋。"
        self.icon = Icons.Task
        self.default_config.update(self.sub_task_default_config)
        self.config_description.update(self.sub_task_config_description)

    def _include_special(self) -> bool:
        key = "孵化带特殊标志的蛋"
        config = self.config if self.config is not None else self.default_config
        enabled = config.get(key, False) is True
        if self._account_override_provider is not None:
            overrides = self._account_override_provider(self.sub_task_config_name) or {}
            if key in overrides:
                return AccountOverrideMixin._coerce_override_value(enabled, overrides[key]) is True
        return enabled

    def run(self):
        incubator = HatchIncubator(self, include_special=self._include_special())
        incubator.run()
        self.info_set(self.tr("本次放入的奇波蛋"), incubator.started)
