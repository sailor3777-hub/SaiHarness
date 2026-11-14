import sys
from pathlib import Path

from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication

from core import db, diag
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
    diag.install(db.DB_PATH.parent / "crash.log")
    _own_taskbar_id()
    app = QApplication(sys.argv)
    app.setWindowIcon(QIcon(str(ICON)))
    themes.apply(themes.saved_key(), save=False)
    win = MainWindow()
    win.show()
    if any(c["kind"] == "Anthropic" for c in db.list_connections()):
        from core import anthropic_api
        anthropic_api.preload()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
