"""Scheduled tasks (the Time view): core.schedule logic, the form and Overview, the Scheduler running tasks through the
window (a chat in the Scheduled project, the queue behind a running reply, missed starts, Telegram delivery)."""
import json
import pathlib
import sys
import tempfile
import time
from datetime import datetime, timedelta

import httpx

from core import db, llm, schedule, telegram

tmp = pathlib.Path(tempfile.mkdtemp())
db.DB_PATH = pathlib.Path(sys.argv[1]) if len(sys.argv) > 1 else tmp / "t.db"

from PySide6.QtCore import QDate, QTime  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

app = QApplication([])

from ui.chat_list import MODE_TIME  # noqa: E402
from ui.main_window import MainWindow  # noqa: E402

ok_all = True


def check(name, cond, extra=""):
    global ok_all
    ok_all &= bool(cond)
    print(("OK   " if cond else "FAIL ") + name + (f"  [{extra}]" if extra and not cond else ""))


def pump():
    for _ in range(10):
        app.processEvents()


def wait(cond, timeout=15):
    end = time.time() + timeout
    while time.time() < end:
        app.processEvents()
        if cond():
            return True
        time.sleep(0.02)
    return cond()


# ---------- core.schedule ----------
now = datetime(2026, 11, 26, 10, 0, 0)  # a Thursday
T = schedule.Task


def raises(task):
    try:
        schedule.validate(task, now)
    except schedule.ScheduleError as e:
        return str(e)
    return ""


check("validate: a prompt is required", raises(T(run_date="2026-11-27", run_time="08:00:00", profile="p")) == "Write the prompt")
check("validate: a model is required", raises(T(run_date="2026-11-27", run_time="08:00:00", prompt="x")) == "Choose a model")
check("validate: a past one-off time is refused",
      "already passed" in raises(T(run_date="2026-11-26", run_time="09:59:59", profile="p", prompt="x")))
check("validate: a disabled past one-off task may be saved",
      raises(T(run_date="2026-11-26", run_time="09:00:00", profile="p", prompt="x", enabled=False)) == "")
check("validate: a repeating task ignores the date", raises(T(weekdays=[0], run_time="08:00:00", profile="p", prompt="x")) == "")
check("validate: a bad time", "HH:MM:SS" in raises(T(run_date="2026-11-27", run_time="8 am", profile="p", prompt="x")))

one = T(run_date="2026-11-26", run_time="10:00:30", profile="p", prompt="x")
check("occurrence: a one-off start inside the window", schedule.occurrence(one, now, now + timedelta(seconds=31)) == datetime(2026, 11, 26, 10, 0, 30))
check("occurrence: not before its time", schedule.occurrence(one, now, now + timedelta(seconds=29)) is None)
check("occurrence: not twice", schedule.occurrence(one, now + timedelta(seconds=31), now + timedelta(seconds=32)) is None)
check("occurrence: too late after a long gap (sleep) is not run",
      schedule.occurrence(one, now, now + timedelta(minutes=30)) is None)
check("occurrence: a disabled task never starts",
      schedule.occurrence(T(run_date="2026-11-26", run_time="10:00:30", enabled=False), now, now + timedelta(minutes=1)) is None)
rep = T(weekdays=[3, 4], run_time="10:00:05", profile="p", prompt="x")  # Thursday, Friday
check("occurrence: a repeating task on its week day", schedule.occurrence(rep, now, now + timedelta(seconds=10)) is not None)
fri = datetime(2026, 11, 27, 10, 0, 0)
check("occurrence: the next day too", schedule.occurrence(rep, fri, fri + timedelta(seconds=10)) == datetime(2026, 11, 27, 10, 0, 5))
sat = datetime(2026, 11, 28, 10, 0, 0)
check("occurrence: not on other days", schedule.occurrence(rep, sat, sat + timedelta(seconds=10)) is None)
check("next_run: the next week day", schedule.next_run(rep, datetime(2026, 11, 27, 11, 0)) == datetime(2026, 12, 3, 10, 0, 5))
check("next_run: a passed one-off task has none", schedule.next_run(one, now + timedelta(minutes=1)) is None)
check("is_missed: a one-off task whose time passed", schedule.is_missed(one, now + timedelta(minutes=5))
      and not schedule.is_missed(one, now) and not schedule.is_missed(rep, now + timedelta(days=3)))
check("when_text", one.when_text() == "2026-11-26 10:00:30" and rep.when_text() == "Th Fr 10:00:05")
title = schedule.chat_title("Check   the weather in Riga and write a short summary for the morning")
check("chat_title: marked and shortened", title.startswith("⏰ Check the weather") and len(title) <= 40 and title.endswith("…"), title)

tid = schedule.save_task(T(run_date="2026-11-27", run_time="08:00:00", profile="p", prompt="first", tools=["b", "a", "a"],
                           telegram=True), now)
got = schedule.get_task(tid)
check("save_task and get_task", got.prompt == "first" and got.tools == ["a", "b"] and got.telegram and got.enabled
      and got.status == schedule.WAITING, got)
schedule.set_status(tid, schedule.DONE, "n", last_run="x", last_chat=5)
got.prompt, got.weekdays = "changed", [1]
schedule.save_task(got, now)
got = schedule.get_task(tid)
check("an update keeps the id, resets the status, a repeating task drops the date",
      got.prompt == "changed" and got.status == schedule.WAITING and got.note == "" and got.run_date == ""
      and got.last_chat == 5 and len(schedule.list_tasks()) == 1, got)
schedule.delete_task(tid)
check("delete_task", schedule.list_tasks() == [])
pid = schedule.scheduled_project()
check("the Scheduled project is created once", schedule.scheduled_project() == pid and db.get_project(pid)["name"] == "Scheduled")

# ---------- the window ----------
db.save_connection("lm", "LM Studio", "http://127.0.0.1:1/v1", "")
db.save_profile("p", "lm", "fake", "", 0.7, 200, "")
db.save_profile("q", "lm", "fake2", "", 0.7, 200, "")


def sse(*c):
    return ("".join(f"data: {json.dumps(x, ensure_ascii=False)}\n\n" for x in c) + "data: [DONE]\n\n").encode()


class LM:
    steps: list = []
    requests: list = []

    def handler(self, r):
        self.requests.append(json.loads(r.content))
        return httpx.Response(200, content=sse(*self.steps.pop(0)))


lm = LM()
llm.httpx.stream = lambda m, u, **k: httpx.Client(transport=httpx.MockTransport(lm.handler)).stream(
    m, u, json=k.get("json"), headers=k.get("headers"))

w = MainWindow(mcp_config=tmp / "mcp.json", connect_mcp=False)
w.resize(1300, 850); w.show(); pump()
w.scheduler.timer.stop()  # the test drives the clock itself
tv, sch, cl = w.time_view, w.scheduler, w.chat_list
cl.set_mode(MODE_TIME); pump()

check("form: the Model list has the profiles", [tv.model.itemText(i) for i in range(tv.model.count())] == ["p", "q"])
check("form: starts enabled, without week days, the date editable", tv.enabled.isChecked() and tv.date.isEnabled()
      and not any(b.isChecked() for b in tv.days))
tv.days[0].setChecked(True)
check("form: a week day makes the date unused", not tv.date.isEnabled())
tv.days[0].setChecked(False)
check("form: no week days, the date is used again", tv.date.isEnabled())

tv.prompt.setPlainText("too late")
tv.date.setDate(QDate(2020, 1, 1))
check("form: Save refuses a past time with the reason", not tv.save() and "already passed" in tv.status.text())
tv.date.setDate(QDate(2099, 1, 1)); tv.time.setTime(QTime(7, 30, 15))
tv.model.setCurrentText("q"); tv.telegram.setChecked(True)
tv.tools.set_checked({"toolbox.calc"})
check("form: Save adds the task", tv.save() and len(schedule.list_tasks()) == 1)
saved = schedule.list_tasks()[0]
check("the saved task has the form's values", saved.run_date == "2099-01-01" and saved.run_time == "07:30:15"
      and saved.profile == "q" and saved.telegram and saved.tools == ["toolbox.calc"] and saved.prompt == "too late", saved)
check("form: cleared after Save", tv.prompt.toPlainText() == "" and tv.editing is None)
check("Overview lists it", tv.overview.count() == 1 and "2099-01-01 07:30:15 · q · Telegram" in tv.overview.item(0).text()
      and "too late" in tv.overview.item(0).text(), tv.overview.item(0).text())
tv.overview.setCurrentRow(0); tv.edit_selected()
check("Edit loads the task into the form", tv.editing == saved.id and tv.prompt.toPlainText() == "too late"
      and tv.model.currentText() == "q" and tv.telegram.isChecked() and tv.tools.checked == {"toolbox.calc"})
tv.prompt.setPlainText("edited"); tv.days[2].setChecked(True); tv.enabled.setChecked(False)
tv.save()
got = schedule.list_tasks()
check("Save after Edit updates the same task", len(got) == 1 and got[0].id == saved.id and got[0].prompt == "edited"
      and got[0].weekdays == [2] and not got[0].enabled, got)
check("Overview: a disabled task says off", "off" in tv.overview.item(0).text().splitlines()[-1], tv.overview.item(0).text())
tv.overview.setCurrentRow(0); tv.edit_selected(); tv.clear_form()
check("New clears the form and leaves edit mode", tv.editing is None and tv.prompt.toPlainText() == "")
tv.overview.setCurrentRow(0); tv.delete_selected(confirm=False)
check("Delete removes the task", schedule.list_tasks() == [] and tv.overview.count() == 0)

# --- running a due one-off task ---
base = datetime(2099, 3, 2, 8, 59, 59)  # a Monday
sch.last_check = base
tid = schedule.save_task(T(run_date="2099-03-02", run_time="09:00:00", profile="p", prompt="Say hello", tools=[]), base)
other_chat = db.create_chat("my chat")
w.show_chat(other_chat); cl.set_mode(MODE_TIME); pump()
lm.steps = [[{"choices": [{"delta": {"content": "Hello!"}}]}]]
sch.tick(base + timedelta(seconds=0.5))
check("not before its time", w.stream is None and schedule.get_task(tid).status == schedule.WAITING)
sch.tick(base + timedelta(seconds=1.2))
task = schedule.get_task(tid)
check("at its time the task runs", w.stream is not None and task.status == schedule.RUNNING and task.last_chat is not None, task)
check("the Time view stays shown", cl.mode() == MODE_TIME and w.center.currentWidget() is tv)
wait(lambda: w.stream is None)
task = schedule.get_task(tid)
chat = db.get_chat(task.last_chat)
check("done: the status and the chat with the result", task.status == schedule.DONE and task.last_run == "2099-03-02T09:00:00", task)
check("the chat is in the Scheduled project, titled, with the profile", chat["project_id"] == schedule.scheduled_project()
      and chat["title"] == "⏰ Say hello" and chat["profile"] == "p", dict(chat))
rows = db.list_messages(task.last_chat)
check("the prompt and the answer are in the chat", [(r["role"], r["content"]) for r in rows] == [("user", "Say hello"), ("assistant", "Hello!")])
check("the model got the prompt", lm.requests[-1]["model"] == "fake" and lm.requests[-1]["messages"][-1]["content"] == "Say hello")
sch.tick(base + timedelta(seconds=3))
check("a one-off task does not run again", w.stream is None and schedule.get_task(tid).status == schedule.DONE)
tv.reload()
item = tv.overview.item(0)
check("Overview shows done", item.text().splitlines()[-1].startswith("done"), item.text())
tv._open_result(item); pump()
check("double click opens the result chat in Chats", w.chat_id == task.last_chat and cl.mode() != MODE_TIME)
schedule.delete_task(tid)

# --- the queue behind a running reply ---
cl.set_mode(MODE_TIME)
base = datetime(2099, 3, 2, 12, 0, 0)
sch.last_check = base
tid = schedule.save_task(T(run_date="2099-03-02", run_time="12:00:01", profile="p", prompt="Queued one", tools=[]), base)
w.stream = {"chat_id": other_chat}  # another reply is running
sch.tick(base + timedelta(seconds=2))
check("busy: the task waits in the queue", schedule.get_task(tid).status == schedule.QUEUED and sch.queue == [tid])
w.stream = None
lm.steps = [[{"choices": [{"delta": {"content": "Late but done"}}]}]]
sch.tick(base + timedelta(minutes=5))  # a queued task still runs, even after GRACE
check("the reply ended: the queued task starts", w.stream is not None and sch.queue == [])
wait(lambda: w.stream is None)
check("the queued task is done", schedule.get_task(tid).status == schedule.DONE)
schedule.delete_task(tid)

# --- a repeating task, Telegram delivery ---


class FakeService:
    def __init__(self):
        self.running, self.allowed, self.sent, self.started = False, set(), [], []

    def start(self, token):
        self.started.append(token)
        self.running = True

    def stop(self):
        self.running = False

    def post(self, fn):
        fn(self)

    def send_message(self, chat_id, text, **k):
        self.sent.append((chat_id, text))


panel = w.context.telegram_panel
fake = FakeService()
panel.service = fake
db.set_setting(telegram.TOKEN_KEY, "123:abc")
panel.token.setText("123:abc"); panel.users.setText("7, 8")
base = datetime(2099, 3, 4, 6, 59, 59)  # a Wednesday
sch.last_check = base
tid = schedule.save_task(T(weekdays=[2], run_time="07:00:00", profile="p", prompt="Morning report", telegram=True,
                           tools=[]), base)
lm.steps = [[{"choices": [{"delta": {"content": "**All** good"}}]}]]
sch.tick(base + timedelta(seconds=1))
wait(lambda: w.stream is None)
task = schedule.get_task(tid)
check("a repeating task runs on its day", task.status == schedule.DONE and task.last_chat is not None, task)
check("Telegram: the bot was started", fake.started == ["123:abc"])
check("Telegram: the result went to every allowed id", sorted(c for c, _ in fake.sent) == [7, 8]
      and all(t.startswith("⏰ Morning report") and "<b>All</b> good" in t for _, t in fake.sent), fake.sent)
tv.reload(base + timedelta(seconds=5))
check("Overview: the next start of a repeating task", "next We 2099-03-11 07:00:00" in tv.overview.item(0).text(),
      tv.overview.item(0).text())
fake.sent.clear()
db.set_setting(telegram.TOKEN_KEY, ""); fake.running = False
lm.steps = [[{"choices": [{"delta": {"content": "again"}}]}]]
nxt = datetime(2099, 3, 11, 6, 59, 59)
sch.last_check = nxt
sch.tick(nxt + timedelta(seconds=1))
wait(lambda: w.stream is None)
task = schedule.get_task(tid)
check("without a token: done, the note says why, nothing sent", task.status == schedule.DONE
      and task.note == "Telegram: no bot token" and fake.sent == [], task)
schedule.delete_task(tid)

# --- errors and stop ---
base = datetime(2099, 3, 5, 9, 0, 0)
sch.last_check = base
tid = schedule.save_task(T(run_date="2099-03-05", run_time="09:00:01", profile="p", prompt="No profile", tools=[]), base)
db.delete_profile("p")
sch.tick(base + timedelta(seconds=2))
task = schedule.get_task(tid)
check("a deleted profile: error with the reason, nothing runs", task.status == schedule.ERROR and "no profile" in task.note
      and w.stream is None, task)
schedule.delete_task(tid)

db.save_profile("p", "lm", "fake", "", 0.7, 200, "")
sch.last_check = base
tid = schedule.save_task(T(run_date="2099-03-05", run_time="09:00:01", profile="p", prompt="Long one", tools=[]), base)
lm.steps = [[{"choices": [{"delta": {"content": "part"}}]}]]
sch.tick(base + timedelta(seconds=2))
w.stop_stream()
check("Stop: the task is stopped", schedule.get_task(tid).status == schedule.STOPPED)
wait(lambda: not any(t.isRunning() for t in w._threads))
schedule.delete_task(tid)

# --- missed starts ---
w.close(); pump()
yesterday = datetime.now() - timedelta(days=1)  # the new window checks against the real clock
past = schedule.save_task(T(run_date=f"{yesterday:%Y-%m-%d}", run_time="09:00:00", profile="p", prompt="Missed"),
                          yesterday - timedelta(days=1))
running = schedule.save_task(T(weekdays=[0], run_time="09:00:00", profile="p", prompt="Was running"), datetime(2099, 3, 1))
schedule.set_status(running, schedule.RUNNING)
w = MainWindow(mcp_config=tmp / "mcp.json", connect_mcp=False); pump()
w.scheduler.timer.stop()
check("a one-off task whose time passed while closed is missed, not run",
      schedule.get_task(past).status == schedule.MISSED and w.stream is None)
check("a repeating task left running by a closed app waits again", schedule.get_task(running).status == schedule.WAITING)
check("Overview shows missed", any("missed" in w.time_view.overview.item(i).text() for i in range(w.time_view.overview.count())))
w.close()

print("ALL OK" if ok_all else "SOME FAILED")
