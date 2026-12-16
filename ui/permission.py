import itertools
import json
import textwrap
import threading

from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QCheckBox, QMessageBox

from core import db
from core.browser import AUTO_ALLOW_KEY as BROWSER_AUTO_ALLOW, is_browser_tool
from core.computer import AUTO_ALLOW_KEY as COMPUTER_AUTO_ALLOW, is_computer_tool

LINE_WIDTH = 100  # longer lines are not shown: the window fits the longest line and would go off screen
VALUE_PREVIEW_MAX = 700  # how many characters of one argument to show in the window
ARG_LABELS = {  # readable argument labels for the confirmation window
    "toolbox.fs_replace": {"path": "File", "old": "Was", "new": "Will be"},
    "toolbox.fs_write": {"path": "File", "content": "Text", "overwrite": "Replace existing", "append": "Add to the end",
                         "encoding": "Encoding"},
    "toolbox.notes_write":{"name": "Note", "content": "Text"},
    "toolbox.web_extract": {"url": "Address", "char_limit": "Character limit"},
    "toolbox.shell_run": {"command": "PowerShell command", "cwd": "Folder"},
    "toolbox.shell_stop": {"run_id": "Command number"},
    "toolbox.docx_write": {"path": "File", "markdown": "Text (Markdown)", "overwrite": "Replace existing"},
    "toolbox.memory_save": {"topic": "Topic", "title": "Title", "text": "What to remember"},
    "toolbox.memory_delete": {"id": "Entry number"},
    "toolbox.xlsx_write": {"path": "File", "sheets": "Sheets", "overwrite": "Replace existing"},
    "toolbox.browser_open": {"url": "Address", "new_tab": "New tab"},
    "toolbox.browser_click": {"ref": "Element", "x": "X", "y": "Y", "double": "Double click", "button": "Button"},
    "toolbox.browser_type": {"text": "Text", "ref": "Into element", "clear": "Clear first", "submit": "Press Enter"},
    "toolbox.browser_key": {"keys": "Keys"},
    "toolbox.browser_nav": {"action": "Action"},
    "toolbox.computer_click": {"ref": "Element", "x": "X", "y": "Y", "button": "Button", "double": "Double click"},
    "toolbox.computer_type": {"text": "Text", "ref": "Into element", "clear": "Replace the field's text"},
    "toolbox.computer_key": {"keys": "Keys"},
    "toolbox.computer_scroll": {"ref": "Element", "x": "X", "y": "Y", "direction": "Direction",
                                "amount": "Wheel notches"},
    "toolbox.computer_drag": {"x1": "From X", "y1": "From Y", "x2": "To X", "y2": "To Y"},
    "toolbox.computer_open": {"app": "Program / file / address"},
    "toolbox.ssh_connect": {"host": "Host", "user": "User", "port": "Port"},
    "toolbox.ssh_run": {"command": "Command (bash)", "session": "Session", "cwd": "Folder"},
    "toolbox.ssh_stop": {"run_id": "Command number"},
    "toolbox.ssh_write": {"path": "Remote file", "content": "Text", "session": "Session", "overwrite": "Replace existing",
                          "append": "Add to the end"},
    "toolbox.ssh_upload": {"local_path": "From (this computer)", "remote_path": "To (server)", "session": "Session",
                           "overwrite": "Replace existing"},
    "toolbox.ssh_download": {"remote_path": "From (server)", "local_path": "To (this computer)", "session": "Session",
                             "overwrite": "Replace existing"},
}
COMPUTER_WARNING = ("The agent will use the real mouse and keyboard of this computer: it can open any program, type "
                    "anywhere, delete files and send messages. Stop it with Ctrl+Alt+Esc or by moving the mouse to "
                    "the top left corner of the screen.")
COMPUTER_AUTO_TEXT = ("Auto Allow computer use: ALL the agent's mouse and keyboard actions run without asking, until "
                      "you turn it off (on the agent banner or the Tools tab). Use only while you watch the screen.")
FULL_ARGUMENTS = {("toolbox.shell_run", "command"), ("toolbox.ssh_run", "command")}  # the command is shown in full: its tail must not hide behind "…"


def _wrap(text: str) -> str:
    """Long lines are wrapped at words (words longer than a line are cut); the text itself is not changed."""
    lines = []
    for line in text.split("\n"):
        lines.extend(textwrap.wrap(line, LINE_WIDTH, replace_whitespace=False, drop_whitespace=False) or [""])
    return "\n".join(lines)


def format_arguments(tool_id: str, arguments: dict) -> str:
    """Call arguments for the confirmation window: multi-line values as a block, without JSON escaping."""
    labels = ARG_LABELS.get(tool_id, {})
    parts = []
    for key, value in arguments.items():
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        if len(text) > VALUE_PREVIEW_MAX and (tool_id, key) not in FULL_ARGUMENTS:
            text = text[:VALUE_PREVIEW_MAX] + f"… ({len(text) - VALUE_PREVIEW_MAX} more chars)"
        label = labels.get(key, key)
        if "\n" in text or len(text) > 60:
            parts.append(f"{label}:\n" + "\n".join("    " + line for line in text.split("\n")))
        else:
            parts.append(f"{label}: {text}")
    return _wrap("\n\n".join(parts)) if parts else "(no arguments)"


class PermissionBroker(QObject):
    """A bridge between the worker thread and the window: the thread asks to confirm a call and waits for the user's answer."""

    asked = Signal(int, str, str)  # request id, tool, arguments to show
    ssh_asked = Signal(int, dict)  # request id, what core.ssh.gate wants to show

    def __init__(self, parent_widget=None, timeout: float = 300.0):
        super().__init__(parent_widget)
        self._parent_widget = parent_widget
        self._timeout = timeout
        self._ids = itertools.count(1)
        self._pending: dict[int, list] = {}  # id -> [Event, answer]
        self.browser_box: QMessageBox | None = None  # the open browser confirmation (tests answer it)
        self.computer_box: QMessageBox | None = None  # the open computer-use confirmation (tests answer it)
        self.ssh_dialog = None  # the open SSH connection window (tests answer it)
        self._lock = threading.Lock()
        self.asked.connect(self._on_asked)
        self.ssh_asked.connect(self._on_ssh_asked)

    def ask(self, tool_id: str, arguments: dict, cancel: threading.Event | None = None, who: str = "") -> bool:
        """From the worker thread: True if the user allowed it. Cancelling generation or a timeout means refusal.
        who: the agent that makes the call (a subagent), shown before the tool name."""
        rid = next(self._ids)
        event = threading.Event()
        with self._lock:
            self._pending[rid] = [event, False]
        title = f"Agent {who} → {tool_id}" if who else tool_id
        self.asked.emit(rid, title, format_arguments(tool_id, arguments))
        waited = 0.0
        while not event.wait(0.2):
            waited += 0.2
            if (cancel is not None and cancel.is_set()) or waited >= self._timeout:
                break
        with self._lock:
            answer = self._pending.pop(rid, [None, False])[1]
        return bool(answer) and event.is_set()

    def ask_ssh(self, info: dict, cancel: threading.Event | None = None) -> dict | None:
        """From the worker thread: the SSH connection window (host key, password). The answer, or None if cancelled."""
        rid = next(self._ids)
        event = threading.Event()
        with self._lock:
            self._pending[rid] = [event, None]
        self.ssh_asked.emit(rid, info)
        waited = 0.0
        while not event.wait(0.2):
            waited += 0.2
            if (cancel is not None and cancel.is_set()) or waited >= self._timeout:
                break
        with self._lock:
            answer = self._pending.pop(rid, [None, None])[1]
        return answer if event.is_set() else None

    def _on_ssh_asked(self, rid: int, info: dict):
        from ui.ssh_panel import SshConnectDialog
        answer = None
        try:
            dialog = SshConnectDialog(info, self._parent_widget)
            self.ssh_dialog = dialog
            try:
                if dialog.exec() == SshConnectDialog.Accepted:
                    answer = dialog.answer()
            finally:
                self.ssh_dialog = None
        finally:
            with self._lock:
                entry = self._pending.get(rid)
                if entry is not None:
                    entry[1] = answer
                    entry[0].set()

    def _on_asked(self, rid: int, tool_id: str, text: str):
        """In the main thread: shows the question and passes the answer to the waiting thread."""
        allowed = False
        try:
            name = tool_id.rsplit(".", 1)[-1]
            if is_browser_tool(name):
                allowed = self._ask_browser(tool_id, text)
            elif is_computer_tool(name):
                allowed = self._ask_computer(tool_id, text)
            else:
                reply = QMessageBox.question(
                    self._parent_widget, "Allow the tool call?", f"{tool_id}\n\n{text}",
                    QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
                )
                allowed = reply == QMessageBox.Yes
        finally:  # the window did not open or crashed: the thread gets a refusal at once instead of waiting for the timeout
            with self._lock:
                entry = self._pending.get(rid)
                if entry is not None:
                    entry[1] = allowed
                    entry[0].set()

    def _ask_browser(self, tool_id: str, text: str) -> bool:
        """A browser action: Allow (this once) or Deny, and the Auto Allow box (no more questions for browser actions,
        until it is turned off here, in the browser window or by its banner)."""
        box = QMessageBox(QMessageBox.Question, "Allow the browser action?", f"{tool_id}\n\n{text}",
                          parent=self._parent_widget)
        allow = box.addButton("Allow", QMessageBox.AcceptRole)
        box.addButton("Deny", QMessageBox.RejectRole)
        box.setDefaultButton(allow)
        auto = QCheckBox("Auto Allow: the agent's browser actions run without asking (you can watch them in the "
                         "browser window and pause it there)")
        box.setCheckBox(auto)
        self.browser_box = box  # tests find and answer the open window here
        try:
            box.exec()
        finally:
            self.browser_box = None
        allowed = box.clickedButton() is allow
        if allowed and auto.isChecked():
            db.set_setting(BROWSER_AUTO_ALLOW, "1")
        return allowed

    def _ask_computer(self, tool_id: str, text: str) -> bool:
        """A desktop action (mouse / keyboard): Allow (this once) or Deny, and its own Auto Allow box with a sterner
        warning than the browser's; the box is unchecked every time."""
        box = QMessageBox(QMessageBox.Warning, "Allow the agent to use the computer?",
                          f"{tool_id}\n\n{text}\n\n{COMPUTER_WARNING}", parent=self._parent_widget)
        allow = box.addButton("Allow", QMessageBox.AcceptRole)
        deny = box.addButton("Deny", QMessageBox.RejectRole)
        box.setDefaultButton(deny)
        auto = QCheckBox(COMPUTER_AUTO_TEXT)
        auto.setStyleSheet("color:#e04050;font-weight:bold;")
        box.setCheckBox(auto)
        self.computer_box = box
        try:
            box.exec()
        finally:
            self.computer_box = None
        allowed = box.clickedButton() is allow
        if allowed and auto.isChecked():
            db.set_setting(COMPUTER_AUTO_ALLOW, "1")
        return allowed
