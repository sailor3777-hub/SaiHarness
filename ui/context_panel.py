from pathlib import Path

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QTabWidget, QLabel, QPlainTextEdit,
    QFormLayout, QDoubleSpinBox, QSpinBox, QLineEdit, QComboBox, QPushButton,
    QHBoxLayout, QGridLayout, QMessageBox, QScrollArea, QFrame, QFileDialog,
)

from core import db, profile_io
from core.agent import identity
from core.agent.manager import AgentManager
from core.mcp_manager import McpManager
from core.memory import DEFAULT_RULES
from ui.agent_panel import AgentPanel
from ui.backup_menu import BackupMenu
from ui.connection_panel import ConnectionPanel
from ui.files_panel import FilesPanel
from ui.memory_panel import MemoryPanel
from ui.ssh_panel import SshPanel
from ui.telegram_panel import TelegramPanel
from ui.tools_panel import ToolsPanel
from ui.web_panel import WebPanel
from worker import ModelListRequest

SUMMARY_SYSTEM_MAX = 80
MAX_STEPS_LIMIT = 500  # long agent tasks (browser, desktop) take 50+ rounds
PROFILE_DIR_SETTING = "profile_io_dir"  # app_settings: the folder of the last profile export/import
PROFILE_FILTER = f"SaiHarness profile (*{profile_io.SUFFIX});;JSON (*.json);;All files (*)"


def _profile_dir() -> str:
    folder = db.get_setting(PROFILE_DIR_SETTING)
    return folder if folder and Path(folder).is_dir() else str(Path.home())


def _remember_profile_dir(path) -> None:
    db.set_setting(PROFILE_DIR_SETTING, str(Path(path).parent))


class ModelBuilder(QWidget):
    """Model profile settings. Saved profiles are chosen on the Model tab."""

    saved = Signal(str)

    def __init__(self):
        super().__init__()
        self._connections: dict = {}
        self.models_req = ModelListRequest(self)
        self.models_req.succeeded.connect(self._on_models)
        self.models_req.failed.connect(self.fetch_status_set)
        self.models_req.busy_changed.connect(self._on_busy)

        self.name = QLineEdit()
        self.name.setPlaceholderText("Profile name")
        self.connection = QComboBox()
        self.base_model = QComboBox()
        self.base_model.setEditable(True)
        self.base_model.setInsertPolicy(QComboBox.NoInsert)
        self.refresh_btn = QPushButton("Refresh")
        self.fetch_status = QLabel("")
        self.fetch_status.setWordWrap(True)
        self.system_prompt = QPlainTextEdit()
        self.system_prompt.setPlaceholderText("System prompt")
        self.temperature = QDoubleSpinBox()
        self.temperature.setRange(0.0, 2.0)
        self.temperature.setSingleStep(0.1)
        self.temperature.setValue(0.7)
        self.max_tokens = QSpinBox()
        self.max_tokens.setRange(1, 131072)
        self.max_tokens.setValue(2048)
        self.max_steps = QSpinBox()
        self.max_steps.setRange(1, MAX_STEPS_LIMIT)
        self.max_steps.setValue(db.DEFAULT_MAX_STEPS)
        self.max_steps.setToolTip(
            "How many rounds of tool calls the model may make in one reply. Every round sends the whole "
            "context again, so large values load the model and the context window."
        )
        self.memory = QPlainTextEdit()
        self.memory.setPlaceholderText("Memory / notes")
        self.memory_rules = QPlainTextEdit()
        self.memory_rules.setPlaceholderText("How the agent should use long-term memory")
        self.memory_rules.setToolTip(
            "Applies when the memory_* tools are enabled in the chat (Tools tab): what to save and when, how "
            "to search. This is part of the agent's personality, rewrite it as you like. Reset: clear the field and save.")
        self.agent_description = QLineEdit()
        self.agent_description.setPlaceholderText("What this profile does as a subagent, in one line")
        self.agent_description.setToolTip(
            "Shown to the main model in the agents catalog when this profile is enabled as an agent on the Tools tab. "
            "Empty: the start of the system prompt is used.")
        self.status = QLabel("")
        self.status.setWordWrap(True)
        self.save_btn = QPushButton("Save")
        self.import_btn = QPushButton("Import Model")
        self.import_btn.setToolTip("Fill the form from a profile file made by \"Export Model\" on the Model tab. "
                                   "Nothing is saved until you press Save.")

        model_row = QHBoxLayout()
        model_row.addWidget(self.base_model, 1)
        model_row.addWidget(self.refresh_btn)

        form = QFormLayout(self)
        form.addRow("Name", self.name)
        form.addRow("Connection", self.connection)
        form.addRow("Base model", model_row)
        form.addRow(self.fetch_status)
        form.addRow("System", self.system_prompt)
        form.addRow("Temperature", self.temperature)
        form.addRow("Max tokens", self.max_tokens)
        form.addRow("Tool steps", self.max_steps)
        form.addRow("Memory", self.memory)
        form.addRow("Memory rules", self.memory_rules)
        form.addRow("As an agent", self.agent_description)
        bottom = QHBoxLayout()
        bottom.addWidget(self.status, 1)
        bottom.addWidget(self.import_btn)
        bottom.addWidget(self.save_btn)
        form.addRow(bottom)

        self.save_btn.clicked.connect(self._save)
        self.import_btn.clicked.connect(self._import)
        self.refresh_btn.clicked.connect(self.refresh_models)
        self.connection.currentIndexChanged.connect(lambda _i: self.refresh_models())
        self.reload_connections()

    # --- connections and the model list ---

    def reload_connections(self):
        """Re-read connections from the DB, keeping the selection if the connection still exists."""
        keep = self.connection.currentText()
        self._connections = {r["name"]: r for r in db.list_connections()}
        self.connection.blockSignals(True)
        self.connection.clear()
        self.connection.addItems(self._connections)
        if keep in self._connections:
            self.connection.setCurrentText(keep)
        self.connection.blockSignals(False)
        self.refresh_models()

    def refresh_models(self):
        conn = self._connections.get(self.connection.currentText())
        if conn is None:
            self.models_req.cancel()
            msg = "No connections. Create one on the Connection tab." if not self._connections else ""
            self.fetch_status.setText(msg)
            return
        self.fetch_status.setText("Loading the model list...")
        self.models_req.start(conn["url"], conn["api_key"])

    def fetch_status_set(self, message: str):
        self.fetch_status.setText(message)

    def _on_models(self, models: list):
        current = self.base_model.currentText()
        self.base_model.clear()
        self.base_model.addItems(models)
        self.base_model.setCurrentText(current)
        self.fetch_status.setText(f"Models on the server: {len(models)}")

    def _on_busy(self, busy: bool):
        self.refresh_btn.setEnabled(not busy)

    def wait_threads(self):
        self.models_req.wait()

    # --- profile ---

    def load(self, p):
        self.name.setText(p["name"])
        idx = self.connection.findText(p["connection"])
        self.connection.setCurrentIndex(idx)  # -1 if the connection was deleted
        self.base_model.setCurrentText(p["base_model"])
        self.system_prompt.setPlainText(p["system_prompt"])
        self.temperature.setValue(p["temperature"])
        self.max_tokens.setValue(p["max_tokens"])
        self.max_steps.setValue(p["max_steps"])
        self.memory.setPlainText(p["memory"])
        self.memory_rules.setPlainText(p["memory_rules"] or DEFAULT_RULES)
        self.agent_description.setText(p["agent_description"])
        note = ""
        if idx < 0:
            note = f" (connection \"{p['connection']}\" not found, choose another one)" if p["connection"] else \
                " (choose a connection)"
        self.status.setText(f"Editing: {p['name']}{note}")

    def _save(self):
        name = self.name.text().strip()
        connection = self.connection.currentText()
        base = self.base_model.currentText().strip()
        if not self._connections:
            self.status.setText("Create a connection on the Connection tab first")
            return
        if not name or not connection or not base:
            self.status.setText("A name, a connection and a base model are required")
            return
        rules = self.memory_rules.toPlainText().strip()
        db.save_profile(
            name, connection, base, self.system_prompt.toPlainText(), self.temperature.value(),
            self.max_tokens.value(), self.memory.toPlainText(), self.max_steps.value(),
            "" if rules == DEFAULT_RULES.strip() else rules,  # unchanged rules are not copied: an update of the default text will reach them
            agent_description=" ".join(self.agent_description.text().split()),
        )
        self.status.setText(f"Saved: {name}")
        self.saved.emit(name)

    # --- import ---

    def _ask_import_path(self) -> str:
        path, _f = QFileDialog.getOpenFileName(self, "Import Model", _profile_dir(), PROFILE_FILTER)
        return path

    def _import(self):
        path = self._ask_import_path()
        if not path:
            return
        try:
            p = profile_io.import_file(path)
        except profile_io.ProfileFileError as e:
            self.status.setText(f"Import failed: {e}")
            return
        _remember_profile_dir(path)
        self.load(p)
        notes = []
        if p["connection"] and self.connection.findText(p["connection"]) < 0:
            info = p["connection_info"]
            where = f" ({info.get('kind') or '?'}, {info['url']})" if info.get("url") else ""
            notes.append(f"connection \"{p['connection']}\"{where} not found, choose another one or create it")
        elif not p["connection"]:
            notes.append("choose a connection")
        if db.get_profile(p["name"]) is not None:
            notes.append(f"a profile \"{p['name']}\" already exists: Save will overwrite it, change the name to keep both")
        text = f"Imported: {p['name']}. Check the fields and press Save."
        if notes:
            text += "\n" + "\n".join(f"• {n[0].upper()}{n[1:]}." for n in notes)
        self.status.setText(text)


class ModelSelector(QWidget):
    """Choosing a ready model profile."""

    edit_requested = Signal(object)
    user_changed = Signal(str)  # the user chose a profile (not programmatically)
    profiles_changed = Signal()  # the profile list was re-read from the DB

    def __init__(self):
        super().__init__()
        layout = QFormLayout(self)
        self.profile = QComboBox()
        self.lock_note = QLabel("")
        self.lock_note.setWordWrap(True)
        self.summary = QLabel("")
        self.summary.setWordWrap(True)
        self.edit_btn = QPushButton("Edit")
        self.delete_btn = QPushButton("Delete")
        self.export_btn = QPushButton("Export Model")
        self.export_btn.setToolTip("Save this profile with all Model Builder settings to a file. "
                                   "The connection is stored by name and address, without the API key.")
        self.io_status = QLabel("")
        self.io_status.setWordWrap(True)
        self.edit_btn.clicked.connect(self._edit)
        self.delete_btn.clicked.connect(self._delete)
        self.export_btn.clicked.connect(self._export)
        buttons = QGridLayout()
        buttons.addWidget(self.edit_btn, 0, 0)
        buttons.addWidget(self.delete_btn, 0, 1)
        buttons.addWidget(self.export_btn, 1, 0)
        layout.addRow("Model", self.profile)
        layout.addRow(self.lock_note)
        layout.addRow(self.summary)
        layout.addRow(buttons)
        layout.addRow(self.io_status)
        self.profile.currentIndexChanged.connect(self._show_summary)
        self.profile.activated.connect(lambda _i: self.user_changed.emit(self.profile.currentText()))
        self.reload()

    def select(self, name: str):
        """Select a profile programmatically (without user_changed)."""
        if name in self._profiles and self.profile.currentText() != name:
            self.profile.blockSignals(True)
            self.profile.setCurrentText(name)
            self.profile.blockSignals(False)
            self._show_summary()

    def set_locked(self, locked: bool, note: str = ""):
        self.profile.setEnabled(not locked)
        self.lock_note.setText(note if locked else "")

    def _edit(self):
        p = self.current_profile()
        if p is not None:
            self.edit_requested.emit(p)

    def _delete(self):
        p = self.current_profile()
        if p is None:
            return
        answer = QMessageBox.question(self, "Delete profile", f"Delete the profile \"{p['name']}\"?")
        if answer == QMessageBox.Yes:
            db.delete_profile(p["name"])
            self.reload()

    def _ask_export_path(self, default_name: str) -> str:
        path, _f = QFileDialog.getSaveFileName(self, "Export Model", str(Path(_profile_dir()) / default_name),
                                               PROFILE_FILTER)
        return path

    def _export(self):
        p = self.current_profile()
        if p is None:
            return
        path = self._ask_export_path(profile_io.file_name(p["name"]))
        if not path:
            return
        conn = db.get_connection(p["connection"]) if p["connection"] else None
        try:
            written = profile_io.export_file(path, p, conn)
        except OSError as e:
            self.io_status.setText(f"Export failed: {e.strerror or e}")
            return
        _remember_profile_dir(written)
        self.io_status.setText(f"Exported \"{p['name']}\" to {written}")

    def reload(self, select: str | None = None):
        self._profiles = {r["name"]: r for r in db.list_profiles()}
        self._connection_names = {r["name"] for r in db.list_connections()}
        current = select or self.profile.currentText()
        self.profile.blockSignals(True)
        self.profile.clear()
        self.profile.addItems(self._profiles)
        if current in self._profiles:
            self.profile.setCurrentText(current)
        self.profile.blockSignals(False)
        self._show_summary()
        if select:  # a new or edited profile was chosen by the user (from Model Builder): remember it as the choice
            self.user_changed.emit(select)
        self.profiles_changed.emit()

    def current_profile(self):
        return self._profiles.get(self.profile.currentText())

    def _show_summary(self):
        p = self.current_profile()
        self.edit_btn.setEnabled(p is not None)
        self.delete_btn.setEnabled(p is not None)
        self.export_btn.setEnabled(p is not None)
        self.io_status.setText("")  # an export note belongs to the profile it was made for
        if p is None:
            self.summary.setText("No profiles. Create them on the Model Builder tab.")
            return
        if not p["connection"]:
            conn = "not set"
        elif p["connection"] in self._connection_names:
            conn = p["connection"]
        else:
            conn = f"{p['connection']} (deleted)"
        system = " ".join(p["system_prompt"].split())
        if len(system) > SUMMARY_SYSTEM_MAX:
            system = system[:SUMMARY_SYSTEM_MAX] + "…"
        memory = len(p["memory"].strip())
        self.summary.setText(
            f"Connection: {conn}\nModel: {p['base_model']}\nTemperature: {p['temperature']}\n"
            f"Max tokens: {p['max_tokens']}\nTool steps: {p['max_steps']}\nSystem: {system or '(empty)'}\n"
            f"Memory: {f'{memory} chars' if memory else '(empty)'}"
        )


class _Tabs(QTabWidget):
    """Tabs whose pages sit in scroll areas: the panel can be made as narrow as the user wants,
    a page wider than the panel gets a scroll bar instead of holding the splitter."""

    def __init__(self):
        super().__init__()
        self.setUsesScrollButtons(True)  # the tab bar scrolls instead of setting the minimum width

    def addTab(self, page: QWidget, label: str) -> int:
        area = QScrollArea()
        area.setWidget(page)
        area.setWidgetResizable(True)
        area.setFrameShape(QFrame.NoFrame)
        area.setMinimumWidth(0)
        return super().addTab(area, label)

    def page(self, index: int) -> QWidget:
        return self.widget(index).widget()

    def show_page(self, page: QWidget):
        for i in range(self.count()):
            if self.page(i) is page:
                self.setCurrentIndex(i)
                return


class ContextPanel(QWidget):
    def __init__(self, mcp_config: Path | None = None, connect_mcp: bool = True):
        super().__init__()
        layout = QVBoxLayout(self)
        title = QLabel("Context")
        title.setObjectName("title")
        tabs = _Tabs()
        self.tabs = tabs

        self.files_panel = FilesPanel()
        tabs.addTab(self.files_panel, "Files")

        self.mcp = McpManager(log_dir=db.DB_PATH.parent / "logs")
        self._identity = identity.ensure_identity(db.DB_PATH.parent / "agent")
        self.agent = AgentManager.from_identity(self._identity, str(db.DB_PATH))
        self.tools_panel = ToolsPanel(self.mcp, mcp_config or db.DB_PATH.parent / "mcp.json",
                                      auto_connect=connect_mcp, agent=self.agent)
        tabs.addTab(self.tools_panel, "Tools")

        self.web_panel = WebPanel()
        tabs.addTab(self.web_panel, "Web")

        self.memory_panel = MemoryPanel()
        tabs.addTab(self.memory_panel, "Memory")

        self.agent_panel = AgentPanel(self.agent, self._identity)
        tabs.addTab(self.agent_panel, "Agent")

        self.ssh_panel = SshPanel(lambda name, args: self.mcp.call("toolbox", name, args, 20))
        tabs.addTab(self.ssh_panel, "SSH")

        self.telegram_panel = TelegramPanel()
        tabs.addTab(self.telegram_panel, "Telegram")
        self.tools_panel.catalog_changed.connect(lambda: self.telegram_panel.set_states(self.tools_panel.states))

        self.model_selector = ModelSelector()
        tabs.addTab(self.model_selector, "Model")

        self.connections = ConnectionPanel()
        tabs.addTab(self.connections, "Connection")

        self.builder = ModelBuilder()
        self.builder.saved.connect(lambda name: self.model_selector.reload(select=name))
        tabs.addTab(self.builder, "Model Builder")

        def on_connections_changed():
            self.builder.reload_connections()
            self.model_selector.reload()

        self.connections.changed.connect(on_connections_changed)

        def edit(profile):
            self.builder.load(profile)
            tabs.show_page(self.builder)

        self.model_selector.edit_requested.connect(edit)

        self.backup_menu = BackupMenu()
        header = QHBoxLayout()
        header.addWidget(title)
        header.addStretch(1)
        header.addWidget(self.backup_menu)
        layout.addLayout(header)
        layout.addWidget(tabs)

    def shutdown(self):
        """Wait for background requests before closing the window."""
        self.telegram_panel.service.stop()
        self.backup_menu.wait_threads()
        self.builder.wait_threads()
        self.connections.wait_threads()
        self.files_panel.wait_threads()
        self.tools_panel.wait_threads()
        self.web_panel.wait_threads()
        self.mcp.shutdown()
        self.agent.shutdown()
