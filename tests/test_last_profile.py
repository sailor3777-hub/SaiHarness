"""The profile chosen last is remembered across restarts: a new chat does not fall back to the first profile by name."""
import pathlib, sys, tempfile, time
from PySide6.QtWidgets import QApplication
from core import db

ok_all = True
def check(name, cond, extra=""):
    global ok_all
    ok_all &= bool(cond)
    print(("OK   " if cond else "FAIL ") + name + (f"  [{extra}]" if extra and not cond else ""))

tmp = pathlib.Path(tempfile.mkdtemp())
db.DB_PATH = pathlib.Path(sys.argv[1]) if len(sys.argv) > 1 else tmp / "t.db"
db.save_profile("Alpha", "", "m", "", 0.5, 100, "")
db.save_profile("Zed", "", "m", "", 0.5, 100, "")

app = QApplication([])
from ui.main_window import MainWindow, LAST_PROFILE_KEY

def window():
    w = MainWindow(mcp_config=tmp / "mcp.json")
    for _ in range(20): app.processEvents()
    return w

w = window(); sel = w.selector
check("first start, nothing remembered: the first profile by name", sel.profile.currentText() == "Alpha", sel.profile.currentText())
sel.profile.setCurrentText("Zed"); sel.profile.activated.emit(sel.profile.currentIndex())   # what a click in the list does
check("the user's choice is saved in app_settings", db.get_setting(LAST_PROFILE_KEY) == "Zed", db.get_setting(LAST_PROFILE_KEY))
w.close()

w = window(); sel = w.selector
check("after a restart the last profile is selected", sel.profile.currentText() == "Zed", sel.profile.currentText())
w.new_chat(); w._refresh_lock()
check("a new chat gets the last profile", w._current_profile()["name"] == "Zed", w._current_profile()["name"])
w.close()

db.set_setting(LAST_PROFILE_KEY, "Deleted")
w = window(); sel = w.selector
check("a remembered profile that no longer exists is ignored", sel.profile.currentText() == "Alpha", sel.profile.currentText())
w.close()
print("ALL OK" if ok_all else "SOME FAILED")
