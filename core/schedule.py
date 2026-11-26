"""Scheduled tasks (the Time view): a prompt sent to a model profile with a tool set at a date and time, or on week days.

No Qt. The tasks live in the `scheduled_tasks` table of the main database. A task is one-off (run_date + run_time) or
repeating (weekdays + run_time). A start that falls while the app is closed or the computer sleeps is not made up for:
an occurrence counts only within GRACE of its time; a one-off task whose time has passed this way becomes "missed".
"""
import json
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta

from core import db

WAITING, QUEUED, RUNNING, DONE, ERROR, STOPPED, MISSED = "waiting", "queued", "running", "done", "error", "stopped", "missed"
STATUSES = (WAITING, QUEUED, RUNNING, DONE, ERROR, STOPPED, MISSED)
STATUS_TEXT = {WAITING: "waiting", QUEUED: "queued", RUNNING: "running…", DONE: "done", ERROR: "error",
               STOPPED: "stopped", MISSED: "missed"}
DAY_NAMES = ("Mo", "Tu", "We", "Th", "Fr", "Sa", "Su")
GRACE = timedelta(seconds=90)   # how late an occurrence may still start (a tick, a busy event loop)
PROJECT_NAME = "Scheduled"      # the project that gets a chat per run
TIME_FORMAT = "%H:%M:%S"


@dataclass
class Task:
    id: int | None = None
    run_date: str = ""          # YYYY-MM-DD
    run_time: str = "00:00:00"  # HH:MM:SS
    weekdays: list[int] = field(default_factory=list)  # Monday = 0
    profile: str = ""
    tools: list[str] = field(default_factory=list)
    prompt: str = ""
    telegram: bool = False
    enabled: bool = True
    status: str = WAITING
    note: str = ""
    last_run: str = ""
    last_chat: int | None = None

    @property
    def repeating(self) -> bool:
        return bool(self.weekdays)

    def clock(self) -> time:
        return datetime.strptime(self.run_time, TIME_FORMAT).time()

    def when_text(self) -> str:
        """How the Overview names the time: "2026-11-27 08:00:00" or "Mo We Fr 08:00:00"."""
        if self.repeating:
            return f"{' '.join(DAY_NAMES[d] for d in sorted(self.weekdays))} {self.run_time}"
        return f"{self.run_date} {self.run_time}"


class ScheduleError(ValueError):
    """A task that cannot be saved; the text says why."""


def _parse_days(text: str) -> list[int]:
    return sorted({int(p) for p in text.split(",") if p.strip().isdigit() and 0 <= int(p) <= 6})


def _parse_tools(text: str) -> list[str]:
    try:
        value = json.loads(text or "[]")
    except ValueError:
        return []
    return [t for t in value if isinstance(t, str)] if isinstance(value, list) else []


def _from_row(r) -> Task:
    return Task(id=r["id"], run_date=r["run_date"], run_time=r["run_time"], weekdays=_parse_days(r["weekdays"]),
                profile=r["profile"], tools=_parse_tools(r["tools"]), prompt=r["prompt"], telegram=bool(r["telegram"]),
                enabled=bool(r["enabled"]), status=r["status"], note=r["note"], last_run=r["last_run"],
                last_chat=r["last_chat"])


# --- the database ---

def list_tasks() -> list[Task]:
    with db.connect() as conn:
        return [_from_row(r) for r in conn.execute("SELECT * FROM scheduled_tasks ORDER BY id")]


def get_task(task_id: int) -> Task | None:
    with db.connect() as conn:
        r = conn.execute("SELECT * FROM scheduled_tasks WHERE id=?", (task_id,)).fetchone()
    return _from_row(r) if r else None


def validate(task: Task, now: datetime) -> None:
    """Raises ScheduleError with a readable reason when the task cannot be saved."""
    if not task.prompt.strip():
        raise ScheduleError("Write the prompt")
    if not task.profile:
        raise ScheduleError("Choose a model")
    try:
        task.clock()
    except ValueError:
        raise ScheduleError("The time must be HH:MM:SS") from None
    if task.repeating:
        return
    try:
        day = date.fromisoformat(task.run_date)
    except ValueError:
        raise ScheduleError("Choose a date, or week days for a repeating task") from None
    if task.enabled and datetime.combine(day, task.clock()) <= now:
        raise ScheduleError("This date and time have already passed")


def save_task(task: Task, now: datetime | None = None) -> int:
    """Insert or update the task (its status starts again as waiting); returns its id."""
    validate(task, now or datetime.now())
    values = (task.run_date if not task.repeating else "", task.run_time, ",".join(str(d) for d in sorted(task.weekdays)),
              task.profile, json.dumps(sorted(set(task.tools))), task.prompt, int(task.telegram), int(task.enabled))
    with db.connect() as conn:
        if task.id is None:
            cur = conn.execute(
                "INSERT INTO scheduled_tasks (run_date, run_time, weekdays, profile, tools, prompt, telegram, enabled) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)", values)
            task.id = cur.lastrowid
        else:
            conn.execute(
                "UPDATE scheduled_tasks SET run_date=?, run_time=?, weekdays=?, profile=?, tools=?, prompt=?, telegram=?, "
                "enabled=?, status=CASE WHEN status=? THEN status ELSE ? END, note='' WHERE id=?",
                values + (RUNNING, WAITING, task.id))
    return task.id


def delete_task(task_id: int):
    with db.connect() as conn:
        conn.execute("DELETE FROM scheduled_tasks WHERE id=?", (task_id,))


def set_status(task_id: int, status: str, note: str = "", last_run: str | None = None, last_chat: int | None = None):
    with db.connect() as conn:
        conn.execute("UPDATE scheduled_tasks SET status=?, note=? WHERE id=?", (status, note, task_id))
        if last_run is not None:
            conn.execute("UPDATE scheduled_tasks SET last_run=? WHERE id=?", (last_run, task_id))
        if last_chat is not None:
            conn.execute("UPDATE scheduled_tasks SET last_chat=? WHERE id=?", (last_chat, task_id))


def scheduled_project() -> int:
    """The id of the "Scheduled" project, created when missing."""
    for p in db.list_projects():
        if p["name"].casefold() == PROJECT_NAME.casefold():
            return p["id"]
    return db.create_project(PROJECT_NAME)


# --- time ---

def occurrence(task: Task, after: datetime, upto: datetime) -> datetime | None:
    """The start of the task in (after, upto] that is not older than GRACE at upto, if any."""
    if not task.enabled:
        return None
    try:
        clock = task.clock()
    except ValueError:
        return None
    if task.repeating:
        days = [after.date() + timedelta(days=i) for i in range((upto.date() - after.date()).days + 1)]
        times = [datetime.combine(d, clock) for d in days if d.weekday() in task.weekdays]
    else:
        try:
            times = [datetime.combine(date.fromisoformat(task.run_date), clock)]
        except ValueError:
            return None
    for t in times:
        if after < t <= upto and upto - t <= GRACE:
            return t
    return None


def next_run(task: Task, now: datetime) -> datetime | None:
    """The next start after now (None for a disabled task or a one-off task that has passed)."""
    if not task.enabled:
        return None
    try:
        clock = task.clock()
    except ValueError:
        return None
    if not task.repeating:
        try:
            t = datetime.combine(date.fromisoformat(task.run_date), clock)
        except ValueError:
            return None
        return t if t > now else None
    for i in range(8):
        day = now.date() + timedelta(days=i)
        t = datetime.combine(day, clock)
        if day.weekday() in task.weekdays and t > now:
            return t
    return None


def is_missed(task: Task, now: datetime) -> bool:
    """A one-off waiting task whose time passed without a start (the app was closed): it is never run."""
    if task.repeating or not task.enabled or task.status != WAITING:
        return False
    try:
        t = datetime.combine(date.fromisoformat(task.run_date), task.clock())
    except ValueError:
        return False
    return now - t > GRACE


def chat_title(prompt: str, limit: int = 40) -> str:
    text = " ".join(prompt.split())
    text = text if len(text) <= limit - 2 else text[:limit - 3] + "…"
    return f"⏰ {text}"
