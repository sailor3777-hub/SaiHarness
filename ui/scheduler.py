"""Runs the scheduled tasks of the Time view: a timer checks them every TICK_MS, a due task becomes a new chat in the
"Scheduled" project and is sent through MainWindow.submit (confirmations approved automatically, "deny" stays blocked).

One reply at a time, as in the window: a task due while another reply runs waits in the queue and starts when it ends.
Starts missed while the app was closed are not made up for (core.schedule.occurrence / is_missed).
"""
from datetime import datetime

from PySide6.QtCore import QObject, QTimer

from core import db, diag, schedule, telegram
from core.telegram import send_reply

TICK_MS = 1000


class Scheduler(QObject):
    def __init__(self, window, now=None):
        super().__init__(window)
        self.w = window
        self._now = now or datetime.now  # tests give their own clock
        self.queue: list[int] = []       # ids of due tasks waiting for the running reply to end
        self.last_check = self._now()
        self._mark_missed(self.last_check)
        self.timer = QTimer(self)
        self.timer.setInterval(TICK_MS)
        self.timer.timeout.connect(lambda: self.tick())
        self.timer.start()

    def _mark_missed(self, now: datetime):
        changed = False
        for task in schedule.list_tasks():
            if task.status in (schedule.RUNNING, schedule.QUEUED):  # the app was closed during the run or in the queue
                schedule.set_status(task.id, schedule.MISSED if not task.repeating else schedule.WAITING,
                                    "the app was closed" if not task.repeating else "")
                changed = True
            elif schedule.is_missed(task, now):
                schedule.set_status(task.id, schedule.MISSED, "the app was closed")
                changed = True
        if changed:
            self.w.time_view.reload(now)

    def tick(self, now: datetime | None = None):
        now = now or self._now()
        after, self.last_check = self.last_check, now
        changed = False
        for task in schedule.list_tasks():
            if task.id in self.queue or task.status == schedule.RUNNING:
                continue
            if schedule.occurrence(task, after, now) is not None:
                self.queue.append(task.id)
                schedule.set_status(task.id, schedule.QUEUED)
                changed = True
            elif schedule.is_missed(task, now):  # e.g. the computer slept through it
                schedule.set_status(task.id, schedule.MISSED, "not started in time")
                changed = True
        if self.queue and not self.w.stream:
            self.run(self.queue.pop(0), now)
            changed = True
        if changed or self.w.center.currentWidget() is self.w.time_view and now.second == 0:
            self.w.time_view.reload(now)  # once a minute is enough for the "next" times

    def run(self, task_id: int, now: datetime):
        task = schedule.get_task(task_id)
        if task is None:  # deleted while it waited
            return
        started = now.isoformat(timespec="seconds")
        profile = db.get_profile(task.profile)
        if profile is None:
            schedule.set_status(task.id, schedule.ERROR, f"no profile \"{task.profile}\"", last_run=started)
            return
        tools = set(task.tools)
        tp = self.w.tools_panel
        if tp.states:  # tools the connected servers lack are skipped, as for Telegram chats
            tools &= {t.id for t in tp.tools}
        chat_id = db.create_chat(schedule.chat_title(task.prompt), project_id=schedule.scheduled_project())
        db.set_chat_profile(chat_id, profile["name"])
        if tools:
            db.save_chat_tools(chat_id, tools)
        self.w.show_chat(chat_id, show=False)  # the Time view stays if it is shown
        schedule.set_status(task.id, schedule.RUNNING, last_run=started, last_chat=chat_id)
        reason = self.w.submit(task.prompt, [], scheduled=task.id)
        if reason:
            schedule.set_status(task.id, schedule.ERROR, reason)
            db.add_message(chat_id, "system", reason)
            self.w.open_chat(chat_id, show=False)
            diag.note(f"[schedule] task {task.id} not started: {reason}")

    def finished(self, task_id: int, content: str, note: str, stopped: bool):
        """The reply of a task ended (MainWindow._finish)."""
        task = schedule.get_task(task_id)
        if task is None:
            return
        status = schedule.STOPPED if stopped else schedule.ERROR if note and not content.strip() else schedule.DONE
        tg_note = self._send_telegram(task, content, note) if task.telegram else ""
        notes = [n for n in ("" if status == schedule.DONE else note, tg_note) if n]
        schedule.set_status(task.id, status, "; ".join(notes)[:200])
        self.w.time_view.reload(self._now())

    def _send_telegram(self, task: schedule.Task, content: str, note: str) -> str:
        """Sends the result to every allowed Telegram id, starting the bot first; returns a problem, if any."""
        panel = self.w.context.telegram_panel
        service = panel.service
        if not service.running:
            if not db.get_setting(telegram.TOKEN_KEY).strip():
                return "Telegram: no bot token"
            panel.start()
            if not service.running:
                return "Telegram: the bot did not start"
        ids = sorted(service.allowed)
        if not ids:
            return "Telegram: no allowed ids"
        text = f"{schedule.chat_title(task.prompt)}\n\n{(content or '').strip()}".strip()
        for tg in ids:
            service.post(lambda api, tg=tg: send_reply(api, tg, text))
            if note:
                service.post(lambda api, tg=tg: api.send_message(tg, f"⚠ {note}"))
        return ""
