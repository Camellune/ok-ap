# 日常配置页模块
from __future__ import annotations

from collections import OrderedDict

from ok import BaseTask, ConfigOption, Icon
from ok.ui.qt.kit.buttons import Button
from ok.ui.qt.kit.cards import SettingRow
from ok.ui.qt.kit.inputs import ComboBox
from ok.ui.qt.kit.labels import Label
from ok.ui.qt.kit.switch import Switch
from ok.ui.qt.settings.config_section import ConfigSection
from ok.ui.qt.widget.CustomTab import CustomTab
from PySide6.QtWidgets import QHBoxLayout, QVBoxLayout, QWidget

from src.tasks.daily.daily_feature import DailyFeature

daily_task_class = None
try:
    from src.tasks.onetime.daily_task import DailyTask

    daily_task_class = DailyTask
except ImportError:
    pass


class DailyConfigTab(CustomTab):
    HIDDEN_KEYS = {"多账户模式", "多账户独立配置", "账号列表"}

    def __init__(self):
        super().__init__()
        self._loaded_once = False
        self._building = False
        self.daily_task: BaseTask | None = None
        self.sub_task_map: dict[str, BaseTask] = {}
        self.switch_map: dict[str, Switch] = {}
        self._editor_cards: OrderedDict[str, ConfigSection] = OrderedDict()
        self.current_sub_key = ""
        self.current_card: ConfigSection | None = None
        self._build_ui()

    @property
    def name(self):
        return "日常配置"

    @property
    def add_after_default_tabs(self):
        return False

    @property
    def icon(self):
        return Icon.APPLICATION

    def showEvent(self, event):
        super().showEvent(event)
        if not self._loaded_once and self.executor is not None:
            self._loaded_once = True
            self.refresh_from_source()
        elif self.executor is not None:
            self.sync_from_source()

    def _build_ui(self):
        tip_widget = QWidget()
        tip_layout = QVBoxLayout(tip_widget)
        tip_layout.setContentsMargins(0, 0, 0, 0)
        tip = Label(
            self.tr(
                "勾选要纳入一键日常的子任务，点选任务后可在下方单独配置它的参数。"
                "开关和参数会直接写入各任务的配置文件，重启后依然生效。"
            )
        )
        tip.setWordWrap(True)
        tip_layout.addWidget(tip)
        self.add_card(self.tr("日常配置中心"), tip_widget)

        switch_widget = QWidget()
        self.switch_layout = QVBoxLayout(switch_widget)
        self.switch_layout.setContentsMargins(0, 0, 0, 0)
        self.switch_layout.setSpacing(6)
        self.add_card(self.tr("子任务开关"), switch_widget)

        selector_widget = QWidget()
        selector_layout = QHBoxLayout(selector_widget)
        selector_layout.setContentsMargins(0, 0, 0, 0)
        self.sub_selector = ComboBox()
        self.sub_selector.setMinimumWidth(280)
        selector_layout.addWidget(self.sub_selector)
        self.reset_button = Button(self.tr("恢复该任务默认参数"), variant="secondary")
        selector_layout.addWidget(self.reset_button)
        selector_layout.addStretch(1)
        self.add_card(self.tr("单任务配置"), selector_widget)

        editor_widget = QWidget()
        self.editor_layout = QVBoxLayout(editor_widget)
        self.editor_layout.setContentsMargins(0, 0, 0, 0)
        self.editor_layout.setSpacing(8)
        self.editor_empty_label = Label(self.tr("请先选择一个子任务"))
        self.editor_layout.addWidget(self.editor_empty_label)
        self.add_card(self.tr("任务参数"), editor_widget)

        status_widget = QWidget()
        status_layout = QVBoxLayout(status_widget)
        status_layout.setContentsMargins(0, 0, 0, 0)
        self.status_label = Label(self.tr("就绪"))
        self.status_label.setWordWrap(True)
        status_layout.addWidget(self.status_label)
        self.add_card(self.tr("状态"), status_widget)

        self.sub_selector.currentTextChanged.connect(self.on_sub_changed)
        self.reset_button.clicked.connect(self.reset_current_config)

    def sync_from_source(self):
        self._building = True
        try:
            self._resolve_tasks()
            self._render_switches()
            self._rebuild_selector()
            self._render_editor()
        finally:
            self._building = False

    def refresh_from_source(self):
        self.sync_from_source()

    def _resolve_tasks(self):
        self.daily_task = None
        self.sub_task_map = {}
        if self.executor is None:
            return
        tasks = list(getattr(self.executor, "onetime_tasks", []) or [])
        for task in tasks:
            if daily_task_class is not None and isinstance(task, daily_task_class):
                self.daily_task = task
        if self.daily_task is None:
            return
        features = []
        for value in vars(self.daily_task).values():
            if isinstance(value, DailyFeature):
                features.append(value)
        for feature in features:
            for task in tasks:
                if isinstance(task, feature.task_class):
                    self.sub_task_map[feature.switch_key] = task
                    break

    def _set_switch_value(self, switch: Switch, value: bool):
        if switch.isChecked() != bool(value):
            switch.setChecked(bool(value))

    def _render_switches(self):
        while self.switch_layout.count():
            item = self.switch_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        self.switch_map = {}
        if self.daily_task is None:
            self.switch_layout.addWidget(Label(self.tr("未找到一键日常任务")))
            return
        for switch_key, sub_task in self.sub_task_map.items():
            row = SettingRow(self.tr(switch_key), getattr(sub_task, "description", "") or "", control_width=80)
            switch = Switch()
            switch.setFixedWidth(56)
            enabled = bool(self.daily_task.config.get(switch_key, False))
            self._set_switch_value(switch, enabled)
            switch.toggled.connect(lambda checked, key=switch_key: self.on_switch_toggled(key, checked))
            row.set_control(switch)
            self.switch_layout.addWidget(row)
            self.switch_map[switch_key] = switch

    def on_switch_toggled(self, switch_key: str, checked: bool):
        if self._building or self.daily_task is None:
            return
        self.daily_task.config[switch_key] = bool(checked)
        self.daily_task.config.save_file()
        self._set_status(self.tr("已更新日常开关：{key}").format(key=switch_key))

    def _rebuild_selector(self):
        current = self.sub_selector.currentText()
        displays = [f"{self.tr(key)} ({task.__class__.__name__})" for key, task in self.sub_task_map.items()]
        self.sub_selector.blockSignals(True)
        try:
            if [self.sub_selector.itemText(i) for i in range(self.sub_selector.count())] != displays:
                self.sub_selector.clear()
                for display in displays:
                    self.sub_selector.addItem(display)
            if current in displays:
                self.sub_selector.setCurrentText(current)
        finally:
            self.sub_selector.blockSignals(False)

    def _current_sub_key(self) -> str:
        display = self.sub_selector.currentText().strip()
        for key in self.sub_task_map:
            if display == f"{self.tr(key)} ({self.sub_task_map[key].__class__.__name__})":
                return key
        return ""

    def on_sub_changed(self, _):
        if self._building:
            return
        self._render_editor()

    def _render_editor(self):
        if self.current_card is not None:
            self.current_card.hide()
            self.current_card = None
        self.current_sub_key = ""
        key = self._current_sub_key()
        task = self.sub_task_map.get(key)
        if task is None:
            self.editor_empty_label.setText(self.tr("请先选择一个子任务"))
            self.editor_empty_label.show()
            return
        self.editor_empty_label.hide()

        if key in self._editor_cards:
            card = self._editor_cards[key]
            self._editor_cards.move_to_end(key)
            card.show()
            self.editor_layout.addWidget(card)
            self.current_card = card
            self.current_sub_key = key
            return

        editable_keys = [
            k
            for k in list((task.config or {}).keys()) + list((task.default_config or {}).keys())
            if k not in self.HIDDEN_KEYS and not str(k).startswith("_")
        ]
        editable_keys = list(dict.fromkeys(editable_keys))
        if not editable_keys:
            self.editor_empty_label.setText(self.tr("该任务暂无可编辑的参数"))
            self.editor_empty_label.show()
            return

        option = ConfigOption(
            getattr(task, "name", task.__class__.__name__),
            default=dict(getattr(task, "default_config", {}) or {}),
            description="",
            config_description=dict(getattr(task, "config_description", {}) or {}),
            config_type={
                k: v for k, v in dict(getattr(task, "config_type", {}) or {}).items() if k in editable_keys
            },
        )
        card = ConfigSection(task.config, option)
        for widget in card.config_widget_by_key.values():
            widget.value_changed.connect(lambda *_: self._save_sub_config(task))
        card.reset_button.clicked.connect(lambda: self._save_sub_config(task))
        card.title_label.setText(f"{self.tr(key)} - {task.__class__.__name__}")
        card.show()
        self.editor_layout.addWidget(card)
        self._editor_cards[key] = card
        self.current_card = card
        self.current_sub_key = key

    def _save_sub_config(self, task: BaseTask):
        task.config.save_file()
        self._set_status(self.tr("已保存任务参数：{name}").format(name=getattr(task, "name", "")))

    def reset_current_config(self):
        task = self.sub_task_map.get(self.current_sub_key)
        if task is None:
            self._set_status(self.tr("请先选择一个子任务"))
            return
        for key in list((task.config or {}).keys()):
            if key in self.HIDDEN_KEYS or str(key).startswith("_"):
                continue
            if key in (task.default_config or {}):
                task.config[key] = task.default_config[key]
        task.config.save_file()
        self._editor_cards.pop(self.current_sub_key, None)
        self._render_editor()
        self._set_status(self.tr("已恢复默认参数：{key}").format(key=self.current_sub_key))

    def _set_status(self, text: str):
        self.status_label.setText(text)
