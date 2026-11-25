"""Browser use: a full browser in its own window (browser_host.py), driven by the user and by the model.

The window is a separate long-lived process with Qt WebEngine; tools_server.py and the main window talk to it
through core.browser.client (JSON lines over a localhost socket with a token). This package has no Qt.
"""
import sqlite3
from pathlib import Path

AUTO_ALLOW_KEY = "browser_auto_allow"   # app_settings: "1" = browser_* tools that ask run without the window
BROWSER_DIR_NAME = "browser"            # data/browser: profile, cache, screenshots, endpoint.json
TOOL_PREFIX = "browser_"


def browser_dir(data_dir: Path) -> Path:
    return Path(data_dir) / BROWSER_DIR_NAME


def is_browser_tool(name: str) -> bool:
    return name.startswith(TOOL_PREFIX)


def read_auto_allow(db_path, key: str = AUTO_ALLOW_KEY) -> bool:
    """An Auto Allow switch from the app database (read straight from SQLite: the browser process has no core.db).
    key: the browser's by default; computer use (core.computer) has its own."""
    try:
        con = sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
        try:
            row = con.execute("SELECT value FROM app_settings WHERE key=?", (key,)).fetchone()
        finally:
            con.close()
    except sqlite3.Error:
        return False
    return bool(row) and row[0] == "1"


def write_auto_allow(db_path, on: bool, key: str = AUTO_ALLOW_KEY):
    con = sqlite3.connect(str(db_path), timeout=10)
    try:
        with con:
            if on:
                con.execute("INSERT INTO app_settings(key, value) VALUES(?, '1') "
                            "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key,))
            else:
                con.execute("DELETE FROM app_settings WHERE key=?", (key,))
    finally:
        con.close()
