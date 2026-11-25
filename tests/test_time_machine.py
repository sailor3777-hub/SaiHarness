"""Time machine: the clock under user messages, Return to this point (rewind) and Fork from here."""
import pathlib
import sys
import tempfile

from core import db, images

tmp = pathlib.Path(tempfile.mkdtemp())
db.DB_PATH = pathlib.Path(sys.argv[1]) if len(sys.argv) > 1 else tmp / "t.db"

from PySide6.QtWidgets import QApplication  # noqa: E402

app = QApplication([])

from ui import chat_view as cv_mod  # noqa: E402
from ui.main_window import MainWindow  # noqa: E402

ok_all = True


def check(name, cond, extra=""):
    global ok_all
    ok_all &= bool(cond)
    print(("OK   " if cond else "FAIL ") + name + (f"  [{extra}]" if extra and not cond else ""))


def pump():
    for _ in range(10):
        app.processEvents()


def roles(chat_id):
    return [(m["role"], m["content"]) for m in db.list_messages(chat_id)]


pic = tmp / "pic.png"
from PySide6.QtGui import QImage  # noqa: E402
img = QImage(8, 8, QImage.Format_RGB32); img.fill(0); img.save(str(pic))


def make_chat(title="Plans", project_id=None):
    cid = db.create_chat(title, project_id=project_id)
    db.set_chat_profile(cid, "qwen")
    ids = db.add_messages(cid, [
        {"role": "user", "content": "first question"},
        {"role": "assistant", "content": "first answer", "reasoning": "thinking"},
        {"role": "user", "content": "second question", "images": images.encode_paths([str(pic)])},
        {"role": "assistant", "content": "", "tool_calls": '[{"id":"c1","function":{"name":"call_tool","arguments":"{}"}}]'},
        {"role": "tool", "content": "42", "tool_call_id": "c1", "tool_name": "calc", "agent_log": "{}"},
        {"role": "assistant", "content": "second answer"},
        {"role": "user", "content": "third question"},
    ])
    db.save_chat_tools(cid, {"toolbox.calc", "toolbox.time_now"})
    db.save_chat_context(cid, {"C:/x"}, {"C:/x/y"})
    db.save_chat_agents(cid, {"Coder"})
    return cid, ids


# ---- database ----
cid, ids = make_chat()
pid = db.create_project("Work")
db.set_chat_project(cid, pid)
fork = db.fork_chat(cid, ids[2])
f = db.get_chat(fork)
check("fork: title is 'Fork <title>'", f["title"] == "Fork Plans", f["title"])
check("fork: same project and profile", f["project_id"] == pid and f["profile"] == "qwen")
check("fork: messages before the chosen one only", roles(fork) == [("user", "first question"), ("assistant", "first answer")],
      roles(fork))
check("fork: reasoning copied", db.list_messages(fork)[1]["reasoning"] == "thinking")
check("fork: tools, files and agents copied", db.load_chat_tools(fork) == {"toolbox.calc", "toolbox.time_now"}
      and db.load_chat_context(fork) == ({"C:/x"}, {"C:/x/y"}) and db.load_chat_agents(fork) == {"Coder"})
check("fork: the original is not changed", len(db.list_messages(cid)) == 7)
fork2 = db.fork_chat(cid, ids[6])
check("fork keeps tool rows with all their columns",
      [(m["role"], m["tool_call_id"], m["tool_name"], m["agent_log"]) for m in db.list_messages(fork2)][4] == ("tool", "c1", "calc", "{}"))
check("fork: the images column is copied", db.list_messages(fork2)[2]["images"] == images.encode_paths([str(pic)]))
n = db.rewind_chat(cid, ids[2])
check("rewind deletes the message and everything after it", n == 5 and roles(cid) == [("user", "first question"), ("assistant", "first answer")],
      (n, roles(cid)))
check("rewind leaves the fork alone", len(db.list_messages(fork2)) == 6)
check("rewind keeps the picture file", pic.exists())
for c in db.list_chats():
    db.delete_chat(c["id"])
db.delete_project(pid)

# ---- the clock in the chat ----
w = MainWindow(mcp_config=tmp / "mcp.json", connect_mcp=False); pump()
cid, ids = make_chat("Trip")
w.chat_list.reload(select_id=cid); w.open_chat(cid); pump()
html = w.chat_view.history.toHtml()
links = [f"{cv_mod.TIME_MACHINE_HREF}{i}" for i in (ids[0], ids[2], ids[6])]
check("a clock under every user message", all(link in html for link in links), html[:200])
check("no clock under model or tool messages", all(f"{cv_mod.TIME_MACHINE_HREF}{i}\"" not in html for i in (ids[1], ids[3], ids[4], ids[5])))

# the window's choice is faked: the dialog itself is checked separately below
picked = []
cv_mod.TimeMachineDialog.choose = lambda self: picked.pop(0) if picked else ""
picked.append("")
w.chat_view._show_time_machine(str(ids[2])); pump()
check("Cancel changes nothing", len(db.list_messages(cid)) == 7 and w.chat_view.input.toPlainText() == "")

# ---- fork ----
picked.append(cv_mod.TimeMachineDialog.FORK)
w.chat_view._show_time_machine(str(ids[2])); pump()
fork = w.chat_id
check("Fork from here opens the new chat", fork != cid and db.get_chat(fork)["title"] == "Fork Trip")
check("the fork has the messages before the chosen one", roles(fork) == [("user", "first question"), ("assistant", "first answer")])
check("the fork's input has the chosen message and its picture",
      w.chat_view.input.toPlainText() == "second question" and w.chat_view.pending == [str(pic)], w.chat_view.pending)
check("the fork is in the chat list and selected", w.chat_list.find_chat(fork) is not None and w.chat_list.current_id() == fork)
check("the original chat is untouched", len(db.list_messages(cid)) == 7)
w.chat_view.input.clear(); w.chat_view.clear_pending()

# ---- return ----
w.chat_list.reload(select_id=cid); w.open_chat(cid); pump()
picked.append(cv_mod.TimeMachineDialog.REWIND)
w.chat_view._show_time_machine(str(ids[6])); pump()
check("Return to this point removes the message and what follows", len(db.list_messages(cid)) == 6 and w.chat_id == cid)
check("the message goes back into the input", w.chat_view.input.toPlainText() == "third question" and w.chat_view.pending == [])
check("the chat view no longer shows it", "third question" not in w.chat_view.history.toPlainText())
w.chat_view.input.clear()
picked.append(cv_mod.TimeMachineDialog.REWIND)
w.chat_view._show_time_machine(str(ids[0])); pump()
check("returning to the first message empties the chat", db.list_messages(cid) == [] and w.chat_view.input.toPlainText() == "first question")

# a message that is gone (or from another chat) is refused
picked.append(cv_mod.TimeMachineDialog.REWIND)
w.rewind_to(ids[2]); pump()
check("a deleted message is refused", "no longer" in w.chat_view.status.text())
w.rewind_to(db.list_messages(fork)[0]["id"]); pump()
check("a message of another chat is refused", len(db.list_messages(fork)) == 2)

# while a reply runs in this chat, Return is refused
w.stream = {"chat_id": cid, "id": -1}
db.add_message(cid, "user", "again")
mid = db.list_messages(cid)[-1]["id"]
w.rewind_to(mid)
check("Return is refused while the chat is replying", len(db.list_messages(cid)) == 1 and "Stop" in w.chat_view.status.text())
w.stream = None

# a message just sent gets its clock right away (the block has the DB id)
w.chat_view.append_message("user", "fresh", message_id=12345)
check("a new message's block carries its id", f"{cv_mod.TIME_MACHINE_HREF}12345" in w.chat_view.history.toHtml())
w.close()

# ---- the dialog ----
d = cv_mod.TimeMachineDialog(None, "x" * 1000, 2)
check("the dialog has both buttons", d.rewind_btn.text() == "Return to this point" and d.fork_btn.text() == "Fork from here")
d.fork_btn.click()
check("a button sets the choice", d.choice == cv_mod.TimeMachineDialog.FORK and d.result() == 1)

print("ALL OK" if ok_all else "SOME FAILED")
