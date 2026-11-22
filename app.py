import sys
from pathlib import Path

from PySide6.QtCore import QTimer
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication, QMessageBox

from core import backup, db, diag
from ui import themes
from ui.main_window import MainWindow

ICON = Path(__file__).resolve().parent / "ui" / "icon.ico"


def _own_taskbar_id():
    """Without its own AppUserModelID the taskbar groups the window under
    pythonw.exe and shows the Python icon instead of ours."""
    if sys.platform == "win32":
        try:
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("SaiHarness")
        except (AttributeError, OSError):
            pass


def main():
    restored = backup.apply_pending(db.DB_PATH.parent)  # before anything opens the data folder (crash.log included)
    diag.install(db.DB_PATH.parent / "crash.log")
    _own_taskbar_id()
    app = QApplication(sys.argv)
    app.setWindowIcon(QIcon(str(ICON)))
    themes.apply(themes.saved_key(), save=False)
    win = MainWindow()
    win.show()
    if restored:
        box = QMessageBox.information if restored["ok"] else QMessageBox.warning
        QTimer.singleShot(0, lambda: box(win, "Import", restored["message"]))
    if any(c["kind"] == "Anthropic" for c in db.list_connections()):
        from core import anthropic_api
        anthropic_api.preload()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
