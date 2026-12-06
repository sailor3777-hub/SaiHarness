import sqlite3
from pathlib import Path

DB_PATH = Path(__file__).resolve().parent.parent / "data" / "saiharness.db"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS model_profiles (
    name TEXT PRIMARY KEY,
    connection TEXT NOT NULL DEFAULT '',
    base_model TEXT NOT NULL,
    system_prompt TEXT NOT NULL DEFAULT '',
    temperature REAL NOT NULL DEFAULT 0.7,
    max_tokens INTEGER NOT NULL DEFAULT 2048,
    max_steps INTEGER NOT NULL DEFAULT 16,
    memory TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS chats (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS projects (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS connections (
    name TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    url TEXT NOT NULL,
    api_key TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS context_roots (
    path TEXT PRIMARY KEY
);
CREATE TABLE IF NOT EXISTS chat_context (
    chat_id INTEGER NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
    path TEXT NOT NULL,
    mode TEXT NOT NULL CHECK (mode IN ('in', 'ex')),
    PRIMARY KEY (chat_id, path)
);
CREATE TABLE IF NOT EXISTS chat_tools (
    chat_id INTEGER NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
    tool_id TEXT NOT NULL,
    PRIMARY KEY (chat_id, tool_id)
);
CREATE TABLE IF NOT EXISTS chat_agents (
    chat_id INTEGER NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
    profile TEXT NOT NULL,
    PRIMARY KEY (chat_id, profile)
);
CREATE TABLE IF NOT EXISTS tool_policy (
    tool_id TEXT PRIMARY KEY,
    mode TEXT NOT NULL CHECK (mode IN ('auto', 'ask', 'deny'))
);
CREATE TABLE IF NOT EXISTS app_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS scheduled_tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_date TEXT NOT NULL DEFAULT '',       -- YYYY-MM-DD: a one-off task (used when weekdays is empty)
    run_time TEXT NOT NULL DEFAULT '00:00:00',
    weekdays TEXT NOT NULL DEFAULT '',       -- "0,2,4" (Monday = 0): a repeating task
    profile TEXT NOT NULL DEFAULT '',
    tools TEXT NOT NULL DEFAULT '[]',        -- JSON list of tool ids
    prompt TEXT NOT NULL DEFAULT '',
    telegram INTEGER NOT NULL DEFAULT 0,     -- send the result to Telegram
    enabled INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'waiting',  -- core.schedule.STATUSES
    note TEXT NOT NULL DEFAULT '',
    last_run TEXT NOT NULL DEFAULT '',       -- local time of the last start, ISO
    last_chat INTEGER,                       -- the chat with the last result
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_messages_chat ON messages(chat_id, id);
"""

DEFAULT_CHAT_TITLE = "New chat"
LEGACY_CHAT_TITLES: tuple[str, ...] = ("Новый чат",)  # earlier default titles (Russian version): such chats in old databases get an automatic title too
DEFAULT_MAX_STEPS = 16  # how many rounds of tool calls the model may make in one reply


def connect() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(_SCHEMA)
    # migrations: columns added after the first versions of the tables
    _ensure_column(conn, "model_profiles", "connection", "TEXT NOT NULL DEFAULT ''")
    _ensure_column(conn, "model_profiles", "max_steps", f"INTEGER NOT NULL DEFAULT {DEFAULT_MAX_STEPS}")
    _ensure_column(conn, "model_profiles", "memory_rules", "TEXT NOT NULL DEFAULT ''")  # rules for long-term memory (empty: core.memory.DEFAULT_RULES is used)
    _ensure_column(conn, "model_profiles", "agent_description", "TEXT NOT NULL DEFAULT ''")  # a line for the agents catalog (delegate)
    _ensure_column(conn, "chats", "profile", "TEXT NOT NULL DEFAULT ''")
    _ensure_column(conn, "chats", "project_id", "INTEGER REFERENCES projects(id)")  # NULL: the chat is in the general list
    _ensure_column(conn, "messages", "reasoning", "TEXT NOT NULL DEFAULT ''")
    _ensure_column(conn, "messages", "tool_calls", "TEXT NOT NULL DEFAULT ''")    # JSON of the calls in the model's reply
    _ensure_column(conn, "messages", "tool_call_id", "TEXT NOT NULL DEFAULT ''")  # for role='tool'
    _ensure_column(conn, "messages", "tool_name", "TEXT NOT NULL DEFAULT ''")     # for role='tool'
    _ensure_column(conn, "messages", "images", "TEXT NOT NULL DEFAULT ''")        # JSON list of paths of attached images
    _ensure_column(conn, "messages", "agent_log", "TEXT NOT NULL DEFAULT ''")     # role='tool' of delegate: JSON of the subagent's work (not sent to the model)
    _ensure_column(conn, "messages", "compact_keep", "INTEGER NOT NULL DEFAULT 0")  # role='compact': rows right before it still sent as they are
    return conn


def _ensure_column(conn, table: str, column: str, ddl: str):
    cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
    if column not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")
        conn.commit()


def get_profile(name: str):
    with connect() as conn:
        return conn.execute("SELECT * FROM model_profiles WHERE name=?", (name,)).fetchone()


def get_connection(name: str):
    with connect() as conn:
        return conn.execute("SELECT * FROM connections WHERE name=?", (name,)).fetchone()


def set_chat_profile(chat_id: int, profile: str):
    with connect() as conn:
        conn.execute("UPDATE chats SET profile=? WHERE id=?", (profile, chat_id))


def save_connection(name, kind, url, api_key, old_name=None):
    """Creates a connection or updates old_name (renaming it).
    Raises ValueError if the name is already taken by another connection."""
    with connect() as conn:
        taken = conn.execute("SELECT 1 FROM connections WHERE name=?", (name,)).fetchone()
        if taken and name != old_name:
            raise ValueError(f"The name \"{name}\" is already taken")
        if old_name:
            cur = conn.execute(
                "UPDATE connections SET name=?, kind=?, url=?, api_key=? WHERE name=?",
                (name, kind, url, api_key, old_name),
            )
            if cur.rowcount:
                if name != old_name:
                    conn.execute("UPDATE model_profiles SET connection=? WHERE connection=?", (name, old_name))
                return
        conn.execute(
            "INSERT INTO connections(name, kind, url, api_key) VALUES(?,?,?,?)",
            (name, kind, url, api_key),
        )


def list_connections() -> list[sqlite3.Row]:
    with connect() as conn:
        return conn.execute("SELECT * FROM connections ORDER BY name").fetchall()


def delete_connection(name):
    with connect() as conn:
        conn.execute("DELETE FROM connections WHERE name=?", (name,))


def list_roots() -> list[str]:
    with connect() as conn:
        return [r["path"] for r in conn.execute("SELECT path FROM context_roots ORDER BY path")]


def add_root(path: str):
    with connect() as conn:
        conn.execute("INSERT OR IGNORE INTO context_roots(path) VALUES(?)", (path,))


def remove_root(path: str):
    with connect() as conn:
        conn.execute("DELETE FROM context_roots WHERE path=?", (path,))


def load_chat_context(chat_id: int) -> tuple[set[str], set[str]]:
    """(include, exclude) of the paths selected for the chat."""
    with connect() as conn:
        rows = conn.execute("SELECT path, mode FROM chat_context WHERE chat_id=?", (chat_id,)).fetchall()
    return {r["path"] for r in rows if r["mode"] == "in"}, {r["path"] for r in rows if r["mode"] == "ex"}


def save_chat_context(chat_id: int, include, exclude):
    with connect() as conn:
        conn.execute("DELETE FROM chat_context WHERE chat_id=?", (chat_id,))
        conn.executemany(
            "INSERT INTO chat_context(chat_id, path, mode) VALUES(?,?,?)",
            [(chat_id, p, "in") for p in include] + [(chat_id, p, "ex") for p in exclude],
        )


def is_default_title(title: str) -> bool:
    """The chat has no name yet: it has the default title (current or from an older version)."""
    return title == DEFAULT_CHAT_TITLE or title in LEGACY_CHAT_TITLES


def create_chat(title: str = DEFAULT_CHAT_TITLE, project_id: int | None = None) -> int:
    with connect() as conn:
        return conn.execute("INSERT INTO chats(title, project_id) VALUES(?,?)", (title, project_id)).lastrowid


_CHATS_ORDER = " ORDER BY chats.updated_at DESC, chats.id DESC"


def list_chats() -> list[sqlite3.Row]:
    """All chats, newest first, with the name of their project in `project` (NULL for chats outside projects)."""
    with connect() as conn:
        return conn.execute(
            "SELECT chats.*, projects.name AS project FROM chats LEFT JOIN projects ON projects.id = chats.project_id"
            + _CHATS_ORDER
        ).fetchall()


def list_free_chats() -> list[sqlite3.Row]:
    """Chats outside projects (the "Chats" list), newest first."""
    with connect() as conn:
        return conn.execute("SELECT * FROM chats WHERE project_id IS NULL" + _CHATS_ORDER).fetchall()


def list_project_chats(project_id: int) -> list[sqlite3.Row]:
    with connect() as conn:
        return conn.execute("SELECT * FROM chats WHERE project_id=?" + _CHATS_ORDER, (project_id,)).fetchall()


def set_chat_project(chat_id: int, project_id: int | None):
    with connect() as conn:
        conn.execute("UPDATE chats SET project_id=? WHERE id=?", (project_id, chat_id))


# --- projects: named groups of chats ---

def create_project(name: str) -> int:
    with connect() as conn:
        return conn.execute("INSERT INTO projects(name) VALUES(?)", (name,)).lastrowid


def list_projects() -> list[sqlite3.Row]:
    """Projects sorted by name (casefold: SQLite NOCASE does not handle non-Latin letters)."""
    with connect() as conn:
        rows = conn.execute("SELECT * FROM projects").fetchall()
    return sorted(rows, key=lambda r: (r["name"].casefold(), r["id"]))


def get_project(project_id: int):
    with connect() as conn:
        return conn.execute("SELECT * FROM projects WHERE id=?", (project_id,)).fetchone()


def rename_project(project_id: int, name: str):
    with connect() as conn:
        conn.execute("UPDATE projects SET name=? WHERE id=?", (name, project_id))


def delete_project(project_id: int) -> list[int]:
    """Deletes the project together with its chats (their messages, files and tools go by cascade).
    Returns the ids of the deleted chats."""
    with connect() as conn:
        ids = [r["id"] for r in conn.execute("SELECT id FROM chats WHERE project_id=?", (project_id,))]
        conn.execute("DELETE FROM chats WHERE project_id=?", (project_id,))
        conn.execute("DELETE FROM projects WHERE id=?", (project_id,))
    return ids


def rename_chat(chat_id: int, title: str):
    with connect() as conn:
        conn.execute("UPDATE chats SET title=? WHERE id=?", (title, chat_id))


def delete_chat(chat_id: int):
    with connect() as conn:
        conn.execute("DELETE FROM chats WHERE id=?", (chat_id,))


def get_chat(chat_id: int):
    with connect() as conn:
        return conn.execute("SELECT * FROM chats WHERE id=?", (chat_id,)).fetchone()


def add_message(chat_id: int, role: str, content: str, reasoning: str = "", images: str = "") -> int:
    return add_messages(chat_id, [{"role": role, "content": content, "reasoning": reasoning, "images": images}])[-1]


def add_messages(chat_id: int, messages: list[dict]) -> list[int]:
    """Adds messages in one transaction (a tool call and its results are saved only together).

    Keys: role, content, and the optional reasoning, tool_calls (JSON string), tool_call_id, tool_name, images (JSON string),
    agent_log (JSON string).
    """
    ids = []
    with connect() as conn:
        for m in messages:
            ids.append(conn.execute(
                "INSERT INTO messages(chat_id, role, content, reasoning, tool_calls, tool_call_id, tool_name, images, agent_log)"
                " VALUES(?,?,?,?,?,?,?,?,?)",
                (chat_id, m["role"], m["content"], m.get("reasoning", ""), m.get("tool_calls", ""),
                 m.get("tool_call_id", ""), m.get("tool_name", ""), m.get("images", ""), m.get("agent_log", "")),
            ).lastrowid)
        conn.execute("UPDATE chats SET updated_at=datetime('now') WHERE id=?", (chat_id,))
    return ids


def add_compaction(chat_id: int, summary: str, keep: int, last_id: int | None) -> int | None:
    """Saves a compaction row (role 'compact', see core.context_builder.split_history) at the end of the chat, but only
    if the chat's last message is still last_id: keep counts rows from the end, so a message that arrived meanwhile
    would shift it. Returns the new row's id, or None when the chat changed or is gone."""
    with connect() as conn:
        if conn.execute("SELECT 1 FROM chats WHERE id=?", (chat_id,)).fetchone() is None:
            return None
        row = conn.execute("SELECT MAX(id) AS id FROM messages WHERE chat_id=?", (chat_id,)).fetchone()
        if row["id"] != last_id:
            return None
        new_id = conn.execute(
            "INSERT INTO messages(chat_id, role, content, compact_keep) VALUES(?,?,?,?)",
            (chat_id, "compact", summary, keep),
        ).lastrowid
        conn.execute("UPDATE chats SET updated_at=datetime('now') WHERE id=?", (chat_id,))
    return new_id


def load_chat_tools(chat_id: int) -> set[str]:
    """ids of the tools ("server.name") enabled in the chat."""
    with connect() as conn:
        return {r["tool_id"] for r in conn.execute("SELECT tool_id FROM chat_tools WHERE chat_id=?", (chat_id,))}


def save_chat_tools(chat_id: int, tool_ids):
    with connect() as conn:
        conn.execute("DELETE FROM chat_tools WHERE chat_id=?", (chat_id,))
        conn.executemany("INSERT INTO chat_tools(chat_id, tool_id) VALUES(?,?)", [(chat_id, t) for t in tool_ids])


def load_chat_agents(chat_id: int) -> set[str]:
    """Names of the profiles the chat's model may delegate to (a deleted profile may still be listed: callers skip it)."""
    with connect() as conn:
        return {r["profile"] for r in conn.execute("SELECT profile FROM chat_agents WHERE chat_id=?", (chat_id,))}


def save_chat_agents(chat_id: int, profiles):
    with connect() as conn:
        conn.execute("DELETE FROM chat_agents WHERE chat_id=?", (chat_id,))
        conn.executemany("INSERT INTO chat_agents(chat_id, profile) VALUES(?,?)", [(chat_id, p) for p in profiles])


def load_tool_policies() -> dict[str, str]:
    with connect() as conn:
        return {r["tool_id"]: r["mode"] for r in conn.execute("SELECT tool_id, mode FROM tool_policy")}


def get_setting(key: str, default: str = "") -> str:
    with connect() as conn:
        row = conn.execute("SELECT value FROM app_settings WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def set_setting(key: str, value: str):
    """An empty value deletes the setting."""
    with connect() as conn:
        if value:
            conn.execute("INSERT INTO app_settings(key, value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                         (key, value))
        else:
            conn.execute("DELETE FROM app_settings WHERE key=?", (key,))


def set_tool_policy(tool_id: str, mode: str | None):
    """mode=None resets to the default."""
    with connect() as conn:
        if mode is None:
            conn.execute("DELETE FROM tool_policy WHERE tool_id=?", (tool_id,))
        else:
            conn.execute(
                "INSERT INTO tool_policy(tool_id, mode) VALUES(?,?) ON CONFLICT(tool_id) DO UPDATE SET mode=excluded.mode",
                (tool_id, mode),
            )


def list_messages(chat_id: int) -> list[sqlite3.Row]:
    with connect() as conn:
        return conn.execute("SELECT * FROM messages WHERE chat_id=? ORDER BY id", (chat_id,)).fetchall()


def get_message(message_id: int):
    with connect() as conn:
        return conn.execute("SELECT * FROM messages WHERE id=?", (message_id,)).fetchone()


# --- time machine: going back to a user message ---

FORK_PREFIX = "Fork "
_MESSAGE_COLUMNS = "role, content, created_at, reasoning, tool_calls, tool_call_id, tool_name, images, agent_log, compact_keep"


def rewind_chat(chat_id: int, message_id: int) -> int:
    """Deletes the message and everything after it in the chat. Returns the number of deleted messages.
    Picture files stay on disk (a fork may share them)."""
    with connect() as conn:
        n = conn.execute("DELETE FROM messages WHERE chat_id=? AND id>=?", (chat_id, message_id)).rowcount
        conn.execute("UPDATE chats SET updated_at=datetime('now') WHERE id=?", (chat_id,))
    return n


def fork_chat(chat_id: int, message_id: int) -> int:
    """A new chat "Fork <title>" with the messages before message_id, in the same project, with the same profile,
    files, tools and agents. The original is not changed. Returns the new chat's id."""
    with connect() as conn:
        chat = conn.execute("SELECT * FROM chats WHERE id=?", (chat_id,)).fetchone()
        if chat is None:
            raise ValueError(f"no chat {chat_id}")
        new_id = conn.execute(
            "INSERT INTO chats(title, profile, project_id) VALUES(?,?,?)",
            (FORK_PREFIX + chat["title"], chat["profile"], chat["project_id"]),
        ).lastrowid
        conn.execute(
            f"INSERT INTO messages(chat_id, {_MESSAGE_COLUMNS}) SELECT ?, {_MESSAGE_COLUMNS} FROM messages"
            " WHERE chat_id=? AND id<? ORDER BY id", (new_id, chat_id, message_id),
        )
        conn.execute("INSERT INTO chat_context(chat_id, path, mode) SELECT ?, path, mode FROM chat_context WHERE chat_id=?",
                     (new_id, chat_id))
        conn.execute("INSERT INTO chat_tools(chat_id, tool_id) SELECT ?, tool_id FROM chat_tools WHERE chat_id=?",
                     (new_id, chat_id))
        conn.execute("INSERT INTO chat_agents(chat_id, profile) SELECT ?, profile FROM chat_agents WHERE chat_id=?",
                     (new_id, chat_id))
    return new_id


def save_profile(name, connection, base_model, system_prompt, temperature, max_tokens, memory,
                 max_steps=DEFAULT_MAX_STEPS, memory_rules="", agent_description: str | None = None):
    """agent_description=None keeps the stored description (a new profile gets an empty one)."""
    keep = agent_description is None
    with connect() as conn:
        conn.execute(
            "INSERT INTO model_profiles(name, connection, base_model, system_prompt, temperature, max_tokens, memory,"
            " max_steps, memory_rules, agent_description) VALUES(?,?,?,?,?,?,?,?,?,?)"
            " ON CONFLICT(name) DO UPDATE SET connection=excluded.connection,"
            " base_model=excluded.base_model,"
            " system_prompt=excluded.system_prompt, temperature=excluded.temperature,"
            " max_tokens=excluded.max_tokens, memory=excluded.memory, max_steps=excluded.max_steps,"
            " memory_rules=excluded.memory_rules,"
            " agent_description=CASE WHEN ? THEN agent_description ELSE excluded.agent_description END",
            (name, connection, base_model, system_prompt, temperature, max_tokens, memory, max_steps, memory_rules,
             agent_description or "", keep),
        )


def delete_profile(name):
    with connect() as conn:
        conn.execute("DELETE FROM model_profiles WHERE name=?", (name,))


def list_profiles() -> list[sqlite3.Row]:
    with connect() as conn:
        return conn.execute("SELECT * FROM model_profiles ORDER BY name").fetchall()
