"""Live computer use: the whole harness (window, MCP toolbox, router, agent loop) with a real model that sees
images, driving the real Windows desktop with the computer_* tools. Do not touch the mouse and keyboard while it runs
(Ctrl+Alt+Esc or the mouse in the top left corner stops the agent).

Usage: python tests/live_scenario_computer.py <base url, e.g. http://127.0.0.1:1234/v1> <model> [scenario ...]
Scenarios: notepad (type a text and save it to a file), calc (compute with the Calculator), explorer (create a
folder in File Explorer); all three by default. SAI_COMPUTER_COORDS=norm1000 switches the coordinate format.
Runs on a temporary database; only the computer tools are enabled, the computer's Auto Allow is on.
"""
import json
import pathlib
import re
import sys
import tempfile
import time

from PySide6.QtWidgets import QApplication

from core import db

tmp = pathlib.Path(tempfile.mkdtemp(prefix="sai_live_computer_"))
db.DB_PATH = tmp / "live_computer.db"
from core.computer import AUTO_ALLOW_KEY, client  # noqa: E402
from ui.main_window import MainWindow  # noqa: E402

URL = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:1234/v1"
MODEL = sys.argv[2] if len(sys.argv) > 2 else "qwen3.8-35b-a3b"
WORK = tmp / "work"
WORK.mkdir()
NOTE = WORK / "sai_note.txt"
NOTE_TEXT = "Привет из SaiHarness 42"
FOLDER = WORK / "Reports2026"


def digits(text: str) -> str:
    return re.sub(r"[\s.,'  ]", "", text)


SCENARIOS = {
    "notepad": (f"Open Notepad and start a new empty document (ctrl+n: Notepad may reopen an old file), type "
                f"exactly this text: {NOTE_TEXT}\nThen save it as the file {NOTE} "
                "(type the full path into the file name field of the Save dialog) and close Notepad.",
                lambda answer: NOTE.is_file() and NOTE_TEXT in NOTE.read_text(encoding="utf-8-sig", errors="replace"),
                f"{NOTE} contains the text"),
    "calc": ("Open the Windows Calculator and compute 1234 × 56 by clicking its buttons (not by typing). Tell me the "
             "number the Calculator shows, then close it.",
             lambda answer: "69104" in digits(answer), "the answer has 69104"),
    "explorer": (f"Open File Explorer in the folder {WORK} (computer_open can open a folder) and create a new folder "
                 "named Reports2026 there, using File Explorer itself (not a command line). Then close File Explorer.",
                 lambda answer: FOLDER.is_dir(), f"{FOLDER} exists"),
}
chosen = [a for a in sys.argv[3:] if a in SCENARIOS] or list(SCENARIOS)

app = QApplication([])


def wait(cond, timeout=1800.0):
    t = time.time()
    while not cond() and time.time() - t < timeout:
        app.processEvents()
        time.sleep(0.01)
    app.processEvents()
    return cond()


db.set_setting(AUTO_ALLOW_KEY, "1")
w = MainWindow(mcp_config=tmp / "mcp.json")
tp, v, ctx = w.tools_panel, w.chat_view, w.context
wait(lambda: tp.states and not tp.connect_req.busy, 60)
c = ctx.connections
c.name.setText("live")
c.url.setText(URL)
c.save_btn.click()
b = ctx.builder
wait(lambda: not b.models_req.busy, 30)
b.name.setText("computer-agent")
b.base_model.setCurrentText(MODEL)
b.max_tokens.setValue(8000)
b.temperature.setValue(0.5)
b.max_steps.setValue(40)
b.system_prompt.setPlainText(
    "You are a helpful assistant. You control the user's Windows computer with the computer tools: look at the "
    "screenshot, do one action, look at the new screenshot, continue. Click the middle of buttons and fields. "
    "Answer briefly when the task is done.")
b.save_btn.click()
ids = [t.id for t in tp.tools if t.name.startswith("computer_")]


def computer_tools_only():
    tp.tree.set_checked(ids)
    tp.enabled = set(ids)
    tp._on_tree_toggled()


computer_tools_only()
print(f"model: {MODEL} @ {URL}; tools: {sorted(t.name for t in tp.enabled_tools())}", flush=True)

failed = 0
for name in chosen:
    task, ok_fn, what = SCENARIOS[name]
    if w.chat_id is not None:
        w.new_chat()
        computer_tools_only()
    print(f"\n=== {name}: {task}", flush=True)
    t0 = time.time()
    v.input.setPlainText(task)
    v.send_btn.click()
    done = wait(lambda: w.stream is None)
    rows = db.list_messages(w.chat_id)
    calls = 0
    for r in rows:
        if r["role"] == "assistant" and r["tool_calls"]:
            for call in json.loads(r["tool_calls"]):
                calls += 1
                print("   ▸", call["function"]["arguments"][:200], flush=True)
        elif r["role"] == "tool":
            print("   ◂", r["content"][:140].replace("\n", " | "), flush=True)
        elif r["role"] == "assistant":
            print("   answer:", r["content"][:600].replace("\n", " "), flush=True)
    answer = rows[-1]["content"] if rows and rows[-1]["role"] == "assistant" else ""
    ok = bool(ok_fn(answer))
    print(f"   {time.time() - t0:.0f} s, {calls} tool calls, finished: {done}, status: {v.status.text()}")
    print(("OK   " if ok else "FAIL ") + f"{name}: {what}", flush=True)
    failed += not ok

try:
    client.call(tmp, "quit", agent=False, timeout=10)
except client.ComputerError:
    pass
print("ALL OK" if not failed else f"{failed} FAILED")
