"""Projects: named groups of chats under the Chats list (DB, tree, moving a chat, renaming, cascade delete, Telegram list)."""
import json
import pathlib
import sys
import tempfile

from core import db, telegram

tmp = pathlib.Path(tempfile.mkdtemp())
db.DB_PATH = pathlib.Path(sys.argv[1]) if len(sys.argv) > 1 else tmp / "t.db"

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtWidgets import QApplication, QDialog, QMessageBox, QInputDialog  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402

app = QApplication([])

from ui import chat_list as cl_mod  # noqa: E402
from ui.main_window import MainWindow  # noqa: E402

ok_all = True


def check(name, cond, extra=""):
    global ok_all
    ok_all &= bool(cond)
    print(("OK   " if cond else "FAIL ") + name + (f"  [{extra}]" if extra and not cond else ""))


def pump():
    for _ in range(10):
        app.processEvents()


# ---- database ----
free = db.create_chat("free one")
pid = db.create_project("Infra")
in_p = db.create_chat("inside", project_id=pid)
check("a chat outside projects is in the general list", [r["id"] for r in db.list_free_chats()] == [free])
check("a chat in a project is listed in the project only", [r["id"] for r in db.list_project_chats(pid)] == [in_p])
rows = {r["id"]: r for r in db.list_chats()}
check("list_chats has every chat with its project's name", rows[in_p]["project"] == "Infra" and rows[free]["project"] is None)
db.create_project("beta"); db.create_project("Ägypten")
check("projects sorted by name, case-insensitively", [r["name"] for r in db.list_projects()] == ["beta", "Infra", "Ägypten"],
      [r["name"] for r in db.list_projects()])
db.rename_project(pid, "Infrastructure")
check("rename_project", db.get_project(pid)["name"] == "Infrastructure")
db.set_chat_project(free, pid)
check("set_chat_project moves the chat", db.list_free_chats() == [] and len(db.list_project_chats(pid)) == 2)
db.save_chat_tools(in_p, {"toolbox.calc"}); db.add_message(in_p, "user", "hi")
deleted = db.delete_project(pid)
check("delete_project removes the project and its chats", sorted(deleted) == sorted([free, in_p]) and db.get_project(pid) is None
      and db.get_chat(free) is None and db.get_chat(in_p) is None)
with db.connect() as conn:
    left = conn.execute("SELECT COUNT(*) FROM messages WHERE chat_id=?", (in_p,)).fetchone()[0] + \
        conn.execute("SELECT COUNT(*) FROM chat_tools WHERE chat_id=?", (in_p,)).fetchone()[0]
check("the deleted chats' messages and tools are gone too", left == 0, left)
for r in db.list_projects():
    db.delete_project(r["id"])

# ---- Telegram: project chats are listed with the project's name ----
p2 = db.create_project("Lab")
c_lab = db.create_chat("VM setup", project_id=p2)
c_free = db.create_chat("weather")
text, kb = telegram.chats_keyboard(db.list_chats(), 0, c_lab)
labels = [row[0]["text"] for row in kb["inline_keyboard"][:-1]]
check("Telegram: a project chat is shown as \"Project / title\"", "✓ Lab / VM setup" in labels and "weather" in labels, labels)
check("Telegram: the active chat line has the project", "Active chat: Lab / VM setup" in text, text)
check("Telegram: plain dict rows still work", telegram.chats_keyboard([{"id": 1, "title": "x"}], 0, 1)[0].startswith("Active chat: x"))

# ---- window ----
w = MainWindow(mcp_config=tmp / "mcp.json", connect_mcp=False)
w.resize(1200, 800); w.show(); pump()
cl = w.chat_list
check("the Projects section and its button exist", cl.new_project_btn.text() == "+ New project" and cl.tree.topLevelItemCount() == 1)
check("the general list has only the free chat", [cl.list.item(i).data(Qt.UserRole) for i in range(cl.list.count())] == [c_free])
check("Chats and Projects are in a vertical splitter", cl.split.orientation() == Qt.Vertical and cl.split.count() == 2)

# a new project through the button (the name dialog answered)
cl_mod.QInputDialog.getText = staticmethod(lambda *a, **k: ("  Docs  ", True))
cl.new_project_btn.click(); pump()
names = [cl.tree.topLevelItem(i).text(0) for i in range(cl.tree.topLevelItemCount())]
check("+ New project creates a project with the trimmed name", names == ["Docs", "Lab"], names)
docs = cl.tree.topLevelItem(0); lab = cl.tree.topLevelItem(1)
docs_id = docs.data(0, Qt.UserRole)

# opening a project and its chat
check("a project starts closed", not lab.isExpanded())
rect = cl.tree.visualItemRect(lab)
QTest.mouseClick(cl.tree.viewport(), Qt.LeftButton, pos=rect.center()); pump()
check("a click opens the project", lab.isExpanded())
check("an opened project is remembered", p2 in json.loads(db.get_setting(cl_mod.OPEN_KEY)))
check("inside: \"+ New chat\" first, then the chats", lab.child(0).text(0) == cl_mod.NEW_CHAT_TEXT and lab.child(1).text(0) == "VM setup")
selected_before = w.chat_id
cl.tree.setCurrentItem(lab.child(1)); pump()
check("selecting a project chat opens it", w.chat_id == c_lab and cl.current_id() == c_lab, (w.chat_id, selected_before))
check("the general list loses its selection", cl.list.currentItem() is None and not cl.list.selectedItems())
cl.list.setCurrentRow(0); pump()
check("selecting a chat in the general list opens it and clears the project selection",
      w.chat_id == c_free and not cl.tree.selectedItems())

# + New chat inside the project
rect = cl.tree.visualItemRect(lab.child(0))
QTest.mouseClick(cl.tree.viewport(), Qt.LeftButton, pos=rect.center()); pump()
new_id = w.chat_id
check("+ New chat in a project makes a chat there and opens it",
      new_id not in (c_free, c_lab) and db.get_chat(new_id)["project_id"] == p2 and cl.current_id() == new_id)
check("the new project chat is not in the general list",
      new_id not in [cl.list.item(i).data(Qt.UserRole) for i in range(cl.list.count())])
item = cl.find_chat(new_id)
check("the new chat is selected in the tree", item is not None and item.isSelected())

# Add to project: the general chat moves into Docs
class Picker:
    def __init__(self, *a, **k): pass
    def exec(self): return QDialog.Accepted
    def project_id(self): return docs_id
cl.list.setCurrentRow(0); pump()  # the general chat is the current one: it must stay current after the move
real_picker = cl_mod.ProjectPicker
cl_mod.ProjectPicker = Picker
check("add_to_project returns True", cl.add_to_project(c_free))
cl_mod.ProjectPicker = real_picker
pump()
check("the chat left the general list", cl.list.count() == 0)
docs = cl.find_chat(c_free).parent()
check("the chat is in the chosen project, which opened, and stays current",
      docs.text(0) == "Docs" and docs.isExpanded() and cl.current_id() == c_free and w.chat_id == c_free)

# the picker itself lists projects and can create one
picker = cl_mod.ProjectPicker(cl, "x")
check("the picker lists the projects", [picker.list.item(i).text() for i in range(picker.list.count())] == ["Docs", "Lab"])
cl_mod.QInputDialog.getText = staticmethod(lambda *a, **k: ("Zeta", True))
picker.new_btn.click()
check("New project… in the picker creates and selects it", picker.list.currentItem().text() == "Zeta" and db.list_projects()[-1]["name"] == "Zeta")
picker.deleteLater()
cl.reload(); pump()

# the context menus offer the right actions
seen = {}
class FakeMenu:
    def __init__(self, *a): self.actions = []
    def addAction(self, text): self.actions.append(text); return text
    def exec(self, *a): seen["last"] = list(self.actions); return None
real_menu = cl_mod.QMenu
cl_mod.QMenu = FakeMenu
lab = next(t for t in cl._projects() if t.text(0) == "Lab")
cl._tree_menu(cl.tree.visualItemRect(lab).center())
check("project menu: New chat, Rename, Delete", seen["last"] == ["New chat", "Rename project", "Delete project"], seen)
chat_item = cl.find_chat(c_lab)
cl._tree_menu(cl.tree.visualItemRect(chat_item).center())
check("project chat menu: Rename, Delete (no Add to project)", seen["last"] == ["Rename", "Delete"], seen)
c_other = db.create_chat("general again"); cl.reload(); pump()
cl._menu(cl.list.visualItemRect(cl.list.item(0)).center())
check("general chat menu has Add to project", seen["last"] == ["Rename", "Add to project…", "Delete"], seen)
cl_mod.QMenu = real_menu

# renaming a project chat and a project
cl_mod.QInputDialog.getText = staticmethod(lambda *a, **k: ("VM renamed", True))
cl.tree.setCurrentItem(cl.find_chat(c_lab)); pump()
cl._rename(cl.find_chat(c_lab)); pump()
check("a project chat can be renamed, the title follows", db.get_chat(c_lab)["title"] == "VM renamed"
      and cl.find_chat(c_lab).text(0) == "VM renamed" and "VM renamed" in w.chat_view.title.text(), w.chat_view.title.text())
cl_mod.QInputDialog.getText = staticmethod(lambda *a, **k: ("Laboratory", True))
lab = next(t for t in cl._projects() if t.text(0) == "Lab")
rect = cl.tree.visualItemRect(lab)
QTest.mouseClick(cl.tree.viewport(), Qt.LeftButton, pos=rect.center())  # a real double click: a click, then the double click
QTest.mouseDClick(cl.tree.viewport(), Qt.LeftButton, pos=rect.center()); pump()
lab = next((t for t in cl._projects() if t.data(0, Qt.UserRole) == p2), None)
check("a double click renames the project", lab is not None and lab.text(0) == "Laboratory")
check("and leaves it open as it was", lab.isExpanded())

# the open state survives a restart
w.close(); pump()
w = MainWindow(mcp_config=tmp / "mcp.json", connect_mcp=False); pump()
cl = w.chat_list
lab = next(t for t in cl._projects() if t.data(0, Qt.UserRole) == p2)
docs = next(t for t in cl._projects() if t.text(0) == "Docs")
zeta = next(t for t in cl._projects() if t.text(0) == "Zeta")
check("after a restart opened projects are open, others closed", lab.isExpanded() and docs.isExpanded() and not zeta.isExpanded())

# show_chat (Telegram) selects a chat inside a closed project and opens it
lab.setExpanded(False); pump()
w.show_chat(c_lab); pump()
lab = next(t for t in cl._projects() if t.data(0, Qt.UserRole) == p2)
check("show_chat opens the project and selects the chat", lab.isExpanded() and cl.find_chat(c_lab).isSelected() and w.chat_id == c_lab)

# deleting a project with the current chat in it: confirmation, chats gone, the window moves on
asked = {}
def question(parent, title, text, *a, **k):
    asked["text"] = text
    return QMessageBox.Yes
cl_mod.QMessageBox.question = staticmethod(question)
removed = []
cl.chat_deleted.connect(removed.append)
lab_chats = {r["id"] for r in db.list_project_chats(p2)}
cl._delete_project(lab); pump()
check("the question names the project and the number of chats", "Laboratory" in asked["text"] and "2 chats" in asked["text"], asked)
check("the project and its chats are deleted", db.get_project(p2) is None and all(db.get_chat(c) is None for c in lab_chats))
check("chat_deleted is emitted for each chat", set(removed) == lab_chats, removed)
check("the window switched to the first general chat", w.chat_id == c_other and cl.current_id() == c_other, (w.chat_id, c_other))
check("the deleted project's open state is forgotten", p2 not in json.loads(db.get_setting(cl_mod.OPEN_KEY)))

# deleting a project chat that is not current keeps the current one
cl._delete(cl.find_chat(c_free)); pump()
check("deleting another chat keeps the current", db.get_chat(c_free) is None and w.chat_id == c_other)

# the splitter between Chats and Projects is saved
cl.split.setSizes([300, 200]); cl.split.splitterMoved.emit(300, 1); cl._split_timer.timeout.emit()
saved = json.loads(db.get_setting(cl_mod.SPLIT_KEY))
w.close(); pump()
w = MainWindow(mcp_config=tmp / "mcp.json", connect_mcp=False); w.resize(1200, 800); w.show(); pump()
got = w.chat_list.split.sizes()  # Qt scales saved sizes to the new height: compare the proportion
check("the splitter position is saved and restored", len(saved) == 2 and abs(got[0] / sum(got) - saved[0] / sum(saved)) < 0.02,
      (saved, got))
w.close()

print("ALL OK" if ok_all else "SOME FAILED")
