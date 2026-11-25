"""Computer use: the model looks at the Windows desktop (screenshots) and drives the mouse and keyboard.

The work is done by a separate long-lived process, computer_host.py (screenshots, SendInput, an always-on-top
banner with Pause and the emergency stop); tools_server.py talks to it through core.computer.client, the same way
as to the browser window. This package has no Qt.
"""
from pathlib import Path

from core.browser import read_auto_allow as _read, write_auto_allow as _write

AUTO_ALLOW_KEY = "computer_auto_allow"   # app_settings: "1" = computer_* tools that ask run without the window
COMPUTER_DIR_NAME = "computer"           # data/computer: screenshots, endpoint.json, host.log
TOOL_PREFIX = "computer_"


def computer_dir(data_dir: Path) -> Path:
    return Path(data_dir) / COMPUTER_DIR_NAME


def is_computer_tool(name: str) -> bool:
    return name.startswith(TOOL_PREFIX)


def read_auto_allow(db_path) -> bool:
    return _read(db_path, AUTO_ALLOW_KEY)


def write_auto_allow(db_path, on: bool):
    _write(db_path, on, AUTO_ALLOW_KEY)
