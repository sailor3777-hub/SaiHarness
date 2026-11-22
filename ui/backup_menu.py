"""The "⋯" menu in the Context header: Export/Backup, Import, Deploy package (logic in core/backup.py)."""
from pathlib import Path

from PySide6.QtCore import Signal, Qt
from PySide6.QtWidgets import (
    QToolButton, QMenu, QDialog, QVBoxLayout, QLabel, QCheckBox, QDialogButtonBox, QFileDialog, QMessageBox,
)

from core import backup, db
from worker import AsyncCall

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DIR_SETTING = "backup_dir"  # app_settings: the folder of the last backup / package
FILTER = "Zip archive (*.zip);;All files (*)"
WORK_TIMEOUT_MS = 10 * 60 * 1000

WARNING = (
    "<b>The {what} contains ALL of the harness's information, unencrypted:</b>"
    "<ul>"
    "<li>connections with their <b>API keys</b>;</li>"
    "<li>the <b>Telegram bot token</b>;</li>"
    "<li>the remote agents' <b>CA private key</b>: whoever has it can pose as this harness to your agents;</li>"
    "<li>all chats, model profiles, long-term memory, notes and settings.</li>"
    "</ul>"
    "Anyone who gets the file can read all of it. Keep it private, do not upload it to shared places, "
    "delete copies you no longer need."
)


class WarningDialog(QDialog):
    """The warning before an export: "Understood" goes on, a checkbox decides about chat images."""

    def __init__(self, parent, what: str, images_bytes: int):
        super().__init__(parent)
        self.setWindowTitle("Unencrypted export")
        text = QLabel(WARNING.format(what=what))
        text.setWordWrap(True)
        text.setTextFormat(Qt.RichText)
        self.images = QCheckBox(f"Include chat images ({images_bytes / 1_048_576:.1f} MB)")
        self.images.setChecked(True)
        buttons = QDialogButtonBox()
        self.ok_btn = buttons.addButton("Understood", QDialogButtonBox.AcceptRole)
        buttons.addButton(QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        layout.addWidget(text)
        layout.addWidget(self.images)
        layout.addWidget(buttons)
        self.setMinimumWidth(460)


class _Work(AsyncCall):
    def timeout_ms(self, args) -> int:
        return WORK_TIMEOUT_MS


class BackupMenu(QToolButton):
    restart_requested = Signal()  # an import was staged: the app must restart to apply it
    status = Signal(str)          # a line for the user (shown in the window's status line)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setText("⋯")
        self.setToolTip("Backup, import, deploy package")
        self.setPopupMode(QToolButton.InstantPopup)
        self.setObjectName("backupMenu")
        self.setStyleSheet("QToolButton::menu-indicator { image: none; width: 0px; }")
        self.setMinimumWidth(32)
        menu = QMenu(self)
        self.export_action = menu.addAction("Export/Backup…", self.export_backup)
        self.import_action = menu.addAction("Import…", self.import_backup)
        menu.addSeparator()
        self.deploy_action = menu.addAction("Deploy package…", self.deploy_package)
        self.setMenu(menu)
        self.work = _Work(self._run, self)
        self.work.succeeded.connect(self._done)
        self.work.failed.connect(lambda e: self._finish(f"Failed: {e}", ok=False))
        self.work.busy_changed.connect(lambda busy: [a.setEnabled(not busy) for a in
                                                     (self.export_action, self.import_action, self.deploy_action)])
        self.last_message = ""

    # --- the places tests replace ---

    def ask_warning(self, what: str) -> tuple[bool, bool]:
        """(go on, include images)."""
        dlg = WarningDialog(self.window(), what, backup.images_size(self.data_dir))
        ok = dlg.exec() == QDialog.Accepted
        return ok, dlg.images.isChecked()

    def ask_save_path(self, title: str, default_name: str) -> str:
        path, _f = QFileDialog.getSaveFileName(self.window(), title, str(Path(self._folder()) / default_name), FILTER)
        return path

    def ask_open_path(self) -> str:
        path, _f = QFileDialog.getOpenFileName(self.window(), "Import backup", self._folder(), FILTER)
        return path

    def confirm_import(self, manifest: dict) -> bool:
        text = (f"{backup.describe(manifest)}\n\n"
                "ALL current data (chats, profiles, connections, memory, settings) will be replaced by the backup. "
                f"The current data is kept in {backup.backup_root(self.data_dir)}\\pre-import-<time>.\n\n"
                "The program restarts to do this; a reply in progress is stopped. Continue?")
        return QMessageBox.question(self.window(), "Import backup", text) == QMessageBox.Yes

    def show_message(self, ok: bool, text: str):
        (QMessageBox.information if ok else QMessageBox.warning)(self.window(), "Backup", text)

    # --- actions ---

    @property
    def data_dir(self) -> Path:
        return db.DB_PATH.parent

    def _folder(self) -> str:
        folder = db.get_setting(DIR_SETTING)
        return folder if folder and Path(folder).is_dir() else str(Path.home())

    def export_backup(self):
        self._start("backup", "backup", "Export/Backup")

    def deploy_package(self):
        self._start("package", "deploy package", "Deploy package")

    def _start(self, kind: str, what: str, title: str):
        if self.work.busy:
            return
        ok, images = self.ask_warning(what)
        if not ok:
            return
        path = self.ask_save_path(title, backup.default_name(kind))
        if not path:
            return
        db.set_setting(DIR_SETTING, str(Path(path).parent))
        self.status.emit(f"{title}: writing {path}…")
        self.work.start(kind, path, images)

    def _run(self, kind: str, path: str, images: bool):
        if kind == "package":
            manifest = backup.make_package(PROJECT_ROOT, self.data_dir, path, images)
        else:
            manifest = backup.make_backup(self.data_dir, path, PROJECT_ROOT, images)
        return kind, path, manifest

    def _done(self, result):
        kind, path, manifest = result
        size = Path(path).stat().st_size / 1_048_576
        if kind == "package":
            text = (f"Deploy package written: {path} ({size:.1f} MB)\n\n{backup.describe(manifest)}\n\n"
                    "Unpack it on the other computer and run SaiHarness\\Run.cmd: Python and the packages are "
                    "installed and the data is restored on the first start.")
        else:
            text = f"Backup written: {path} ({size:.1f} MB)\n\n{backup.describe(manifest)}"
        self._finish(text, ok=True)

    def _finish(self, text: str, ok: bool):
        self.last_message = text
        self.status.emit(text.split("\n", 1)[0])
        self.show_message(ok, text)

    def import_backup(self):
        if self.work.busy:
            return
        path = self.ask_open_path()
        if not path:
            return
        db.set_setting(DIR_SETTING, str(Path(path).parent))
        try:
            manifest = backup.read_manifest(path)
        except backup.BackupError as e:
            self._finish(f"Import failed: {e}", ok=False)
            return
        if not self.confirm_import(manifest):
            return
        try:
            backup.stage_restore(path, self.data_dir)
        except (backup.BackupError, OSError) as e:
            self._finish(f"Import failed: {e}", ok=False)
            return
        self.last_message = "Import staged, restarting"
        self.restart_requested.emit()

    def wait_threads(self):
        self.work.wait(WORK_TIMEOUT_MS)
