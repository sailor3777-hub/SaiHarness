"""Talking to the browser window (browser_host.py): finds the running one or starts it, sends a command, waits for the answer.

The window writes data/browser/endpoint.json (port, token, pid) when it starts listening on 127.0.0.1. One command =
one connection: a JSON line {"token", "cmd", "args", "agent"} in, a JSON line {"ok", "result"} or {"ok": false,
"error"} out. The window is started detached, so it outlives tools_server.py and the main window.
"""
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

from core.browser import browser_dir

ROOT = Path(__file__).resolve().parents[2]
HOST_SCRIPT = ROOT / "browser_host.py"
ENDPOINT_NAME = "endpoint.json"
CONNECT_TIMEOUT = 1.0
START_TIMEOUT = 40.0     # Chromium's first start with a new profile takes a while
COMMAND_TIMEOUT = 60.0   # the slowest commands (open, waiting for a page) stay under this


class BrowserError(Exception):
    """The browser could not be reached or the command failed; the text is for the model and the user."""


def _endpoint(data_dir: Path) -> dict | None:
    try:
        data = json.loads((browser_dir(data_dir) / ENDPOINT_NAME).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) and data.get("port") and data.get("token") else None
    except (OSError, ValueError):
        return None


def _exchange(endpoint: dict, payload: dict, timeout: float) -> dict:
    with socket.create_connection(("127.0.0.1", int(endpoint["port"])), timeout=CONNECT_TIMEOUT) as s:
        s.settimeout(timeout)
        s.sendall((json.dumps({**payload, "token": endpoint["token"]}, ensure_ascii=False) + "\n").encode("utf-8"))
        buf = b""
        while not buf.endswith(b"\n"):
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
    if not buf.strip():
        raise BrowserError("the browser window closed the connection without an answer")
    return json.loads(buf.decode("utf-8"))


def is_running(data_dir: Path) -> bool:
    ep = _endpoint(data_dir)
    if ep is None:
        return False
    try:
        return bool(_exchange(ep, {"cmd": "ping", "args": {}}, CONNECT_TIMEOUT + 2).get("ok"))
    except (OSError, ValueError):
        return False


def _gui_python() -> str:
    """pythonw.exe next to the current interpreter (no console window), otherwise the interpreter itself."""
    exe = Path(sys.executable)
    candidate = exe.with_name("pythonw.exe")
    return str(candidate) if os.name == "nt" and candidate.exists() else str(exe)


def launch(data_dir: Path, db_path: Path | None = None, extra_env: dict | None = None) -> subprocess.Popen:
    """Starts the window as a detached process (it must outlive the MCP server, whose children die with it)."""
    cmd = [_gui_python(), str(HOST_SCRIPT), "--data", str(data_dir)]
    if db_path:
        cmd += ["--db", str(db_path)]
    env = {**os.environ, **(extra_env or {})}
    kwargs: dict = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL,
                    "cwd": str(ROOT), "env": env, "close_fds": True}
    if os.name == "nt":
        flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
        breakaway = 0x01000000  # CREATE_BREAKAWAY_FROM_JOB: the MCP client puts its server into a job object
        try:
            return subprocess.Popen(cmd, creationflags=flags | breakaway, **kwargs)
        except OSError:
            return subprocess.Popen(cmd, creationflags=flags, **kwargs)
    return subprocess.Popen(cmd, start_new_session=True, **kwargs)


def ensure_running(data_dir: Path, db_path: Path | None = None, timeout: float = START_TIMEOUT,
                   extra_env: dict | None = None) -> dict:
    """The endpoint of a running window; starts one if needed and waits until it answers."""
    if is_running(data_dir):
        return _endpoint(data_dir)
    # a second copy started at the same time exits at once (the other one holds the lock), so just wait for an answer
    launch(data_dir, db_path, extra_env)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if is_running(data_dir):
            return _endpoint(data_dir)
        time.sleep(0.25)
    raise BrowserError(f"the browser window did not start in {int(timeout)} s")


def call(data_dir: Path, cmd: str, args: dict | None = None, db_path: Path | None = None, agent: bool = True,
         timeout: float = COMMAND_TIMEOUT, extra_env: dict | None = None):
    """Runs a command in the window (starting it if needed); returns the result or raises BrowserError."""
    ep = ensure_running(data_dir, db_path, extra_env=extra_env)
    try:
        answer = _exchange(ep, {"cmd": cmd, "args": args or {}, "agent": agent}, timeout)
    except socket.timeout:
        raise BrowserError(f"the browser did not answer in {int(timeout)} s") from None
    except (OSError, ValueError) as e:
        raise BrowserError(f"no connection to the browser window ({e.__class__.__name__})") from None
    if not answer.get("ok"):
        raise BrowserError(str(answer.get("error") or "unknown error"))
    return answer.get("result")
