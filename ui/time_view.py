"""The Time view of the middle panel: scheduled tasks (the Chats / Time selector in the left panel switches to it).

Left: the form of a task (date and time, or week days and time; model; tools; Telegram; enabled; prompt). Right: the
Overview list with Edit / Delete. The tasks themselves are run by ui.scheduler.Scheduler; logic in core.schedule.
"""
from datetime import datetime, timedelta

from PySide6.QtCore import QDate, QTime, Qt, Signal
from PySide6.QtGui import QBrush, QColor
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDateEdit, QFormLayout, QHBoxLayout, QLabel, QListWidget, QListWidgetItem, QMessageBox,
    QPlainTextEdit, QPushButton, QSplitter, QTimeEdit, QVBoxLayout, QWidget,
)

from core import db, schedule
from core.tools import DEFAULT_CHAT_TOOLS
from ui import themes
from ui.tool_tree import ToolTree

PREVIEW_CHARS = 60


def _preview(text: str) -> str:
    text = " ".join(text.split())
    return text if len(text) <= PREVIEW_CHARS else text[:PREVIEW_CHARS - 1] + "…"


class TimeView(QWidget):
    tasks_changed = Signal()           # a task was saved or deleted: the scheduler re-reads them
    open_chat_requested = Signal(int)  # double click on a task with a result: open its chat

    def __init__(self):
        super().__init__()
        self.editing: int | None = None  # the id of the task loaded by Edit; None: Save adds a new one

        title = QLabel("Time")
        title.setObjectName("title")
        self.title = title

        # --- the form ---
        self.date = QDateEdit()
        self.date.setCalendarPopup(True)
        self.date.setDisplayFormat("yyyy-MM-dd")
        self.time = QTimeEdit()
        self.time.setDisplayFormat("HH:mm:ss")
        self.days: list[QCheckBox] = []
        days_row = QHBoxLayout()
        days_row.setContentsMargins(0, 0, 0, 0)
        for name in schedule.DAY_NAMES:
            box = QCheckBox(name)
            box.toggled.connect(self._sync_date)
            self.days.append(box)
            days_row.addWidget(box)
        days_row.addStretch(1)
        self.model = QComboBox()
        self.enabled = QCheckBox("Enabled")
        self.telegram = QCheckBox("Send the result to Telegram")
        self.telegram.setToolTip("The bot is started if it is not running (the token and allowed ids are set on the "
                                 "Telegram tab); the result goes to every allowed id")
        self.tools = ToolTree("Tools")
        form = QFormLayout()
        form.addRow("Date", self.date)
        form.addRow("Time", self.time)
        form.addRow("Week days", days_row)
        form.addRow("Model", self.model)
        flags = QHBoxLayout()
        flags.addWidget(self.enabled)
        flags.addWidget(self.telegram)
        flags.addStretch(1)
        form.addRow(flags)
        left = QWidget()
        left_layout = QVBoxLayout(left)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.addLayout(form)
        left_layout.addWidget(self.tools, 1)

        # --- the Overview ---
        overview_title = QLabel("Overview")
        overview_title.setObjectName("title")
        self.overview = QListWidget()
        self.overview.setWordWrap(True)  # a row is three lines; long ones wrap instead of a horizontal scroll bar
        self.overview.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.overview.setResizeMode(QListWidget.Adjust)
        self.overview.setToolTip("Double click: open the chat with the last result")
        self.edit_btn = QPushButton("Edit")
        self.delete_btn = QPushButton("Delete")
        buttons = QHBoxLayout()
        buttons.addWidget(self.edit_btn)
        buttons.addWidget(self.delete_btn)
        right = QWidget()
        right_layout = QVBoxLayout(right)
        right_layout.setContentsMargins(0, 0, 0, 0)
        right_layout.addWidget(overview_title)
        right_layout.addWidget(self.overview, 1)
        right_layout.addLayout(buttons)

        top = QSplitter(Qt.Horizontal)
        top.addWidget(left)
        top.addWidget(right)
        top.setChildrenCollapsible(False)
        top.setSizes([400, 360])

        self.prompt = QPlainTextEdit()
        self.prompt.setPlaceholderText("Prompt: what the model should do at this time")
        prompt_box = QWidget()
        prompt_layout = QVBoxLayout(prompt_box)
        prompt_layout.setContentsMargins(0, 0, 0, 0)
        prompt_label = QLabel("Prompt")
        prompt_label.setObjectName("title")
        prompt_layout.addWidget(prompt_label)
        prompt_layout.addWidget(self.prompt, 1)
        split = QSplitter(Qt.Vertical)
        split.addWidget(top)
        split.addWidget(prompt_box)
        split.setChildrenCollapsible(False)
        split.setSizes([480, 220])

        self.save_btn = QPushButton("Save")
        self.new_btn = QPushButton("New")
        self.new_btn.setToolTip("Clear the form for a new task")
        self.status = QLabel("")
        self.status.setObjectName("status")
        self.status.setWordWrap(True)
        bottom = QHBoxLayout()
        bottom.addWidget(self.save_btn)
        bottom.addWidget(self.new_btn)
        bottom.addWidget(self.status, 1)

        layout = QVBoxLayout(self)
        layout.addWidget(title)
        layout.addWidget(split, 1)
        layout.addLayout(bottom)

        self.save_btn.clicked.connect(self.save)
        self.new_btn.clicked.connect(self.clear_form)
        self.edit_btn.clicked.connect(self.edit_selected)
        self.delete_btn.clicked.connect(self.delete_selected)
        self.overview.itemDoubleClicked.connect(self._open_result)
        self.overview.currentItemChanged.connect(lambda *_: self._sync_buttons())
        themes.bus.changed.connect(lambda _theme: self.reload())

        self.reload_profiles()
        self.clear_form()
        self.reload()

    # --- filling ---

    def reload_profiles(self):
        """The Model list from the profiles in the DB (keeps the chosen one when it still exists)."""
        chosen = self.model.currentText()
        self.model.blockSignals(True)
        self.model.clear()
        self.model.addItems([p["name"] for p in db.list_profiles()])
        if chosen:
            self.model.setCurrentIndex(max(0, self.model.findText(chosen)))
        self.model.blockSignals(False)

    def set_tool_states(self, states: dict):
        self.tools.set_states(states)

    def reload(self, now: datetime | None = None):
        """Re-read the Overview from the DB, keeping the selected task."""
        now = now or datetime.now()
        keep = self.selected_id()
        self.overview.blockSignals(True)
        self.overview.clear()
        dim = QBrush(QColor(themes.current().dim))
        for task in schedule.list_tasks():
            item = QListWidgetItem(self._row_text(task, now))
            item.setData(Qt.UserRole, task.id)
            item.setToolTip(task.prompt)
            if not task.enabled:
                item.setForeground(dim)
            self.overview.addItem(item)
            if task.id == keep:
                self.overview.setCurrentItem(item)
        self.overview.blockSignals(False)
        self._sync_buttons()

    @staticmethod
    def _row_text(task: schedule.Task, now: datetime) -> str:
        state = schedule.STATUS_TEXT.get(task.status, task.status)
        if not task.enabled:
            state = "off"
        elif task.repeating and task.status in (schedule.WAITING, schedule.DONE, schedule.ERROR, schedule.STOPPED):
            nxt = schedule.next_run(task, now)
            if nxt is not None:
                state += f" · next {schedule.DAY_NAMES[nxt.weekday()]} {nxt:%Y-%m-%d %H:%M:%S}"
        if task.note:
            state += f" ({task.note})"
        tg = " · Telegram" if task.telegram else ""
        return f"{task.when_text()} · {task.profile}{tg}\n{_preview(task.prompt)}\n{state}"

    def selected_id(self) -> int | None:
        item = self.overview.currentItem()
        return item.data(Qt.UserRole) if item is not None else None

    def _sync_buttons(self):
        has = self.selected_id() is not None
        self.edit_btn.setEnabled(has)
        self.delete_btn.setEnabled(has)

    def _sync_date(self):
        self.date.setEnabled(not any(b.isChecked() for b in self.days))  # week days make the task repeating

    # --- the form ---

    def clear_form(self):
        self.editing = None
        start = datetime.now() + timedelta(minutes=5)
        self.date.setDate(QDate(start.year, start.month, start.day))
        self.time.setTime(QTime(start.hour, start.minute, 0))
        for box in self.days:
            box.setChecked(False)
        self.enabled.setChecked(True)
        self.telegram.setChecked(False)
        self.tools.set_checked(set(DEFAULT_CHAT_TOOLS))
        self.prompt.clear()
        self.save_btn.setText("Save")
        self.status.setText("")
        self._sync_date()

    def form_task(self) -> schedule.Task:
        return schedule.Task(
            id=self.editing,
            run_date=self.date.date().toString("yyyy-MM-dd"),
            run_time=self.time.time().toString("HH:mm:ss"),
            weekdays=[i for i, box in enumerate(self.days) if box.isChecked()],
            profile=self.model.currentText(),
            tools=sorted(self.tools.checked),
            prompt=self.prompt.toPlainText().strip(),
            telegram=self.telegram.isChecked(),
            enabled=self.enabled.isChecked(),
        )

    def load_task(self, task: schedule.Task):
        self.editing = task.id
        if task.run_date:
            d = QDate.fromString(task.run_date, "yyyy-MM-dd")
            if d.isValid():
                self.date.setDate(d)
        t = QTime.fromString(task.run_time, "HH:mm:ss")
        if t.isValid():
            self.time.setTime(t)
        for i, box in enumerate(self.days):
            box.setChecked(i in task.weekdays)
        self.reload_profiles()
        idx = self.model.findText(task.profile)
        if idx < 0:  # the profile was deleted: show it, Save refuses until another one is chosen
            self.model.addItem(task.profile)
            idx = self.model.findText(task.profile)
        self.model.setCurrentIndex(idx)
        self.enabled.setChecked(task.enabled)
        self.telegram.setChecked(task.telegram)
        self.tools.set_checked(set(task.tools))
        self.prompt.setPlainText(task.prompt)
        self.save_btn.setText("Save changes")
        self.status.setText(f"Editing the task {task.when_text()}")
        self._sync_date()

    def save(self) -> bool:
        task = self.form_task()
        if task.profile and db.get_profile(task.profile) is None:
            self.status.setText(f"There is no profile \"{task.profile}\": choose another model")
            return False
        try:
            task_id = schedule.save_task(task)
        except schedule.ScheduleError as e:
            self.status.setText(str(e))
            return False
        was_edit = self.editing is not None
        self.clear_form()
        self.status.setText("Task updated" if was_edit else "Task saved")
        self.reload()
        self._select(task_id)
        self.tasks_changed.emit()
        return True

    def _select(self, task_id: int):
        for i in range(self.overview.count()):
            if self.overview.item(i).data(Qt.UserRole) == task_id:
                self.overview.setCurrentRow(i)
                return

    def edit_selected(self):
        task_id = self.selected_id()
        task = schedule.get_task(task_id) if task_id is not None else None
        if task is not None:
            self.load_task(task)

    def delete_selected(self, confirm: bool = True):
        task_id = self.selected_id()
        task = schedule.get_task(task_id) if task_id is not None else None
        if task is None:
            return
        if confirm and QMessageBox.question(
                self, "Delete the task", f"Delete the task {task.when_text()}?\n\n{_preview(task.prompt)}\n\n"
                "Chats with its results stay.") != QMessageBox.Yes:
            return
        schedule.delete_task(task_id)
        if self.editing == task_id:
            self.clear_form()
        self.reload()
        self.tasks_changed.emit()

    def _open_result(self, item):
        task = schedule.get_task(item.data(Qt.UserRole))
        if task is not None and task.last_chat is not None and db.get_chat(task.last_chat) is not None:
            self.open_chat_requested.emit(task.last_chat)
        elif task is not None:
            self.status.setText("This task has no result yet")

    def showEvent(self, event):
        super().showEvent(event)
        self.reload_profiles()  # profiles may have been added in Model Builder
        self.reload()
