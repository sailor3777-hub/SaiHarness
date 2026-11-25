"""Talking to the computer-use host (computer_host.py): finds the running one or starts it, sends a command.

The same protocol as the browser window (core.browser.client): data/computer/endpoint.json holds the port, token
and pid; one JSON line per connection. The host is started detached, so it outlives tools_server.py.
"""
import json
import os
import socket
import subprocess
import time
from pathlib import Path

from core.browser.client import CONNECT_TIMEOUT, _exchange, _gui_python
from core.computer import computer_dir

ROOT = Path(__file__).resolve().parents[2]
HOST_SCRIPT = ROOT / "computer_host.py"
ENDPOINT_NAME = "endpoint.json"
START_TIMEOUT = 20.0
COMMAND_TIMEOUT = 60.0


class ComputerError(Exception):
    """The host could not be reached or the command failed; the text is for the model and the user."""


def _endpoint(data_dir: Path) -> dict | None:
    try:
        data = json.loads((computer_dir(data_dir) / ENDPOINT_NAME).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) and data.get("port") and data.get("token") else None
    except (OSError, ValueError):
        return None


def is_running(data_dir: Path) -> bool:
    ep = _endpoint(data_dir)
    if ep is None:
        return False
    try:
        return bool(_exchange(ep, {"cmd": "ping", "args": {}}, CONNECT_TIMEOUT + 2).get("ok"))
    except (OSError, ValueError, Exception):  # noqa: BLE001 - BrowserError for an empty answer
        return False


def launch(data_dir: Path, db_path: Path | None = None, extra_env: dict | None = None) -> subprocess.Popen:
    cmd = [_gui_python(), str(HOST_SCRIPT), "--data", str(data_dir)]
    if db_path:
        cmd += ["--db", str(db_path)]
    env = {**os.environ, **(extra_env or {})}
    env.pop("QT_QPA_PLATFORM", None)  # the host captures and drives the real screen; its banner is a real window
    kwargs: dict = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL,
                    "cwd": str(ROOT), "env": env, "close_fds": True}
    flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    try:
        return subprocess.Popen(cmd, creationflags=flags | 0x01000000, **kwargs)  # CREATE_BREAKAWAY_FROM_JOB
    except OSError:
        return subprocess.Popen(cmd, creationflags=flags, **kwargs)


def ensure_running(data_dir: Path, db_path: Path | None = None, timeout: float = START_TIMEOUT,
                   extra_env: dict | None = None) -> dict:
    if os.name != "nt":
        raise ComputerError("computer use works only on Windows")
    if is_running(data_dir):
        return _endpoint(data_dir)
    launch(data_dir, db_path, extra_env)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if is_running(data_dir):
            return _endpoint(data_dir)
        time.sleep(0.25)
    raise ComputerError(f"the computer-use host did not start in {int(timeout)} s "
                        f"(see {computer_dir(data_dir) / 'host.log'})")


def call(data_dir: Path, cmd: str, args: dict | None = None, db_path: Path | None = None, agent: bool = True,
         timeout: float = COMMAND_TIMEOUT, extra_env: dict | None = None):
    """Runs a command in the host (starting it if needed); returns the result or raises ComputerError."""
    ep = ensure_running(data_dir, db_path, extra_env=extra_env)
    try:
        answer = _exchange(ep, {"cmd": cmd, "args": args or {}, "agent": agent}, timeout)
    except socket.timeout:
        raise ComputerError(f"the computer-use host did not answer in {int(timeout)} s") from None
    except (OSError, ValueError) as e:
        raise ComputerError(f"no connection to the computer-use host ({e.__class__.__name__})") from None
    except Exception as e:  # noqa: BLE001 - BrowserError("closed the connection without an answer")
        raise ComputerError(str(e)) from None
    if not answer.get("ok"):
        raise ComputerError(str(answer.get("error") or "unknown error"))
    return answer.get("result")
