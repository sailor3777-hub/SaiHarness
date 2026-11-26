"""The Chats / Time selector in the left panel switches the middle panel between the dialog and the Time view."""
import pathlib
import sys
import tempfile

from core import db

tmp = pathlib.Path(tempfile.mkdtemp())
db.DB_PATH = pathlib.Path(sys.argv[1]) if len(sys.argv) > 1 else tmp / "t.db"

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402

app = QApplication([])

from ui import themes  # noqa: E402
from ui.chat_list import MODE_CHATS, MODE_TIME  # noqa: E402
from ui.main_window import MainWindow  # noqa: E402

ok_all = True


def check(name, cond, extra=""):
    global ok_all
    ok_all &= bool(cond)
    print(("OK   " if cond else "FAIL ") + name + (f"  [{extra}]" if extra and not cond else ""))


def pump():
    for _ in range(10):
        app.processEvents()


def click(widget):
    QTest.mouseClick(widget, Qt.LeftButton)
    pump()


def click_row(view, item):
    """A real click on a row of a list or tree (emits itemClicked like the user's click)."""
    rect = view.visualItemRect(item)
    QTest.mouseClick(view.viewport(), Qt.LeftButton, pos=rect.center())
    pump()


first = db.create_chat("first")
second = db.create_chat("second")
pid = db.create_project("Proj")
in_p = db.create_chat("in project", project_id=pid)

w = MainWindow(mcp_config=tmp / "mcp.json", connect_mcp=False)
w.resize(1200, 800); w.show(); pump()
cl = w.chat_list

check("the selector has Chats and Time buttons, checkable", cl.chats_btn.text() == "Chats" and cl.time_btn.text() == "Time"
      and cl.chats_btn.isCheckable() and cl.time_btn.isCheckable())
check("the app starts with Chats: the dialog is shown", cl.mode() == MODE_CHATS and cl.chats_btn.isChecked()
      and not cl.time_btn.isChecked() and w.center.currentWidget() is w.chat_view)

current = w.chat_id
w.chat_view.input.setPlainText("draft text")
click(cl.time_btn)
check("Time shows the Time stub instead of the dialog", cl.mode() == MODE_TIME and cl.time_btn.isChecked()
      and not cl.chats_btn.isChecked() and w.center.currentWidget() is w.time_view and not w.chat_view.isVisible()
      and w.time_view.isVisible())
check("the stub says what it is", w.time_view.title.text() == "Time" and w.time_view.stub.text())
check("the left and right panels stay", cl.isVisible() and w.context.isVisible())
click(cl.time_btn)
check("a second click on Time keeps Time", cl.mode() == MODE_TIME and cl.time_btn.isChecked())

click(cl.chats_btn)
check("Chats brings the dialog back", cl.mode() == MODE_CHATS and w.center.currentWidget() is w.chat_view)
check("the current chat and the unsent text are kept", w.chat_id == current
      and w.chat_view.input.toPlainText() == "draft text")

# opening a chat from the list while Time is shown goes back to the dialog
click(cl.time_btn)
other = next(cl.list.item(i) for i in range(cl.list.count()) if cl.list.item(i).data(Qt.UserRole) != w.chat_id)
click_row(cl.list, other)
check("a click on another chat shows Chats", cl.mode() == MODE_CHATS and w.chat_id == other.data(Qt.UserRole)
      and w.center.currentWidget() is w.chat_view)

click(cl.time_btn)
click_row(cl.list, cl.list.currentItem())
check("a click on the current chat shows Chats too", cl.mode() == MODE_CHATS and w.center.currentWidget() is w.chat_view)

click(cl.time_btn)
before = len(db.list_chats())
click(cl.new_btn)
check("+ New chat shows Chats with the new chat", cl.mode() == MODE_CHATS and len(db.list_chats()) == before + 1
      and w.center.currentWidget() is w.chat_view)

click(cl.time_btn)
project = cl._projects()[0]
project.setExpanded(True); pump()
chat_row = cl.find_chat(in_p)
click_row(cl.tree, chat_row)
check("a click on a project chat shows Chats", cl.mode() == MODE_CHATS and w.chat_id == in_p)

click(cl.time_btn)
w.show_chat(w.chat_id); pump()
check("a Telegram message to the current chat shows Chats", cl.mode() == MODE_CHATS
      and w.center.currentWidget() is w.chat_view)

# the checked button is styled in every theme
for key in themes.THEMES:
    themes.apply(key); pump()
    check(f"theme {key} styles the checked selector button", "QPushButton#modeButton:checked" in app.styleSheet())
themes.apply("dark"); pump()

# the mode is not saved: a restart starts with Chats
click(cl.time_btn)
w.close(); pump()
w = MainWindow(mcp_config=tmp / "mcp.json", connect_mcp=False); pump()
check("after a restart the app starts with Chats", w.chat_list.mode() == MODE_CHATS
      and w.center.currentWidget() is w.chat_view)
w.close()

print("ALL OK" if ok_all else "SOME FAILED")
