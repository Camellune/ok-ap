"""Select and confirm a login before exposing that account to the daily runner."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from src.data.feature_list import FeatureList
from src.image.frame_processes import make_hsv_isolator
from src.image.hsv_config import HSVRange
from src.tasks.account.account_scope_store import parse_account_list_text, resolve_account_id
from src.tasks.account.context import AccountScope
from src.tasks.account.session import switching_accounts

if TYPE_CHECKING:
    from src.core.base_game_task import BaseGameTask
else:
    BaseGameTask = object


class AccountMixin(BaseGameTask):
    """为任务提供多账户轮次执行能力与账号级配置覆盖。

    任务类声明 ``support_multi_account = True``，初始化时调用 ``_init_account_config()``。
    只有 ``login_flow()`` 核对成功后，才为本轮绑定账号配置。
    """

    def _init_account_config(self):
        """注册多账户相关配置。必须在 ``super().__init__`` 之后调用。"""
        self.current_user = ""
        self.current_account_id = ""
        self._logged_in = False

        self.default_config.update(
            {
                "多账户模式": False,
                "多账户独立配置": False,
                "账号列表": "\n",
            }
        )
        self.config_description.update(
            {
                "多账户模式": ("开启后按账号列表逐个切换账号执行"),
                "多账户独立配置": ("开启后同一任务可为不同账号使用不同参数\n在「账号配置」页为每个账号设置要覆盖的项"),
                "账号列表": ("每行一个账号，切换顺序即执行顺序"),
            }
        )
        if not hasattr(self, "config_type") or self.config_type is None:
            self.config_type = {}
        self.config_type["多账户模式"] = {
            "sub_configs": {True: ["多账户独立配置", "账号列表"]},
        }

    def resolve_account_id(self, username: str) -> str:
        """返回账号的稳定唯一标识（``acc_xxxxxxxxxxxx``）。

        走 ``account_scope_store`` 的注册表，账号名不变则 ID 跨会话不变；
        需要自定义 ID 规则时可重写本方法。
        """
        return resolve_account_id(username, create_if_missing=True) or username

    def get_account_list(self):
        """Parse the same list format as the account editor, once per distinct identity."""
        entries = parse_account_list_text(self.config_str("账号列表"))
        accounts = {}
        for entry in entries:
            username = entry["username"]
            uid = self.resolve_account_id(username)
            accounts.setdefault(uid, {"account_id": uid, "username": username})
        return list(accounts.values())

    def login_flow(self, username: str) -> bool:
        """Select exactly one literal account. A main-screen check alone cannot prove a switch."""
        switch = self.find_one(FeatureList.account_switch) if self.find_one(FeatureList.login_in) else None
        if not switch:
            logout = self.find_one(FeatureList.login_out, mask_function=make_hsv_isolator(HSVRange.WHITE))
            if not logout:
                self.log_info(self.tr("请返回游戏登录页，等待切换账号。"), notify=True)
                logout = self.wait_feature(feature=FeatureList.login_out, time_out=120)
            if not logout or not self.active_and_send_mouse_delta(0, 0, activate=True, only_activate=True):
                return False
            self.click_at_box(logout)
            if not self.wait_click_feature(
                feature=FeatureList.confirm_button_2,
                settle_time=1,
                box=self.box_of_screen(0.5756, 0.6126, 0.5932, 0.6420),
            ):
                return False
            switch = self.wait_feature(feature=FeatureList.account_switch)
        if not switch:
            return False
        self.click_at_box(switch)
        pattern = re.escape(username)
        if re.fullmatch(r"1[0-9]{10}", username):
            pattern += rf"|{username[:3]}[*＊]{{4}}{username[-4:]}"
        identity = re.compile(rf"^\s*(?:{pattern})\s*$")
        matches = self.wait_ocr(
            match=identity,
            box=self.box_of_screen(0.3702, 0.5390, 0.604, 0.7178),
        )
        if not matches or len(matches) != 1:
            return False
        self.click_at_box(matches[0])
        if not (login := self.wait_feature(feature=FeatureList.login_in)):
            return False
        selected = self.wait_ocr(match=identity, box=self.box_of_screen(0.399, 0.431, 0.605, 0.522))
        if not selected or len(selected) != 1:
            return False
        self.click_at_box(login)
        return True

    def iter_multi_account_context(
        self,
        repeat_times: int = 1,
        empty_accounts_message: str | None = None,
        account_log_suffix: str = "",
    ):
        if not self.config.get("多账户模式", False):
            for index in range(repeat_times):
                yield index, repeat_times
            return

        accounts = self.get_account_list()
        if not accounts:
            if empty_accounts_message:
                self.log_info(empty_accounts_message, notify=True)
            return

        ctx = vars(self).get("queue_context")
        options = ctx.member.options if ctx else {}
        independent = self.config.get("多账户独立配置", False)
        with switching_accounts(self, ctx):
            for index, account in enumerate(accounts):
                username = account["username"]
                self.log_info(
                    self.tr("开始第 {idx}/{total} 个账号({suffix}){log_suffix}").format(
                        idx=index + 1, total=len(accounts), suffix=username[-4:], log_suffix=account_log_suffix
                    )
                )
                self._logged_in = False
                if self.login_flow(username) is not True:
                    raise RuntimeError(self.tr("未能确认切换账号，已停止日常任务。"))
                scope = AccountScope.load(account["account_id"], username=username, independent=independent)
                with self.use_account(scope, options=options):
                    yield index, len(accounts)
