"""Live SSH: the whole harness (window, MCP toolbox, router, agent loop) with a real model working on a real Linux
server through the ssh_* tools. Use a throwaway VM: the agent runs commands there, sudo included.

Usage: python tests/live_scenario_ssh.py <base url, e.g. http://127.0.0.1:1234/v1> <model> [scenario ...]
The server comes from .env in the project folder (it is in .gitignore; never put these in the chat):
    SAI_SSH_HOST=192.168.1.50
    SAI_SSH_PORT=22            (optional)
    SAI_SSH_USER=tester
    SAI_SSH_PASSWORD=...       (login and sudo password of the test user)
Scenarios: info (OS, kernel, disk), script (write a Python file with ssh_write and run it), sudo (a command as
root), long (a command that outlives ssh_run's wait: ssh_output), cd (the folder is remembered); all by default.
Runs on a temporary database with the host saved as "testvm" (its key is accepted after printing the fingerprint);
only the SSH tools are enabled, auto-approve is on. The scenario folder ~/sai_live is removed at the end.
"""
import json
import os
import pathlib
import sys
import tempfile
import time

from PySide6.QtWidgets import QApplication

from core import db

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.stdout.reconfigure(encoding="utf-8")


def read_env(path: pathlib.Path) -> dict:
    values = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                key, _, value = line.partition("=")
                values[key.strip()] = value.strip().strip('"').strip("'")
    return values


env = {**read_env(ROOT / ".env"), **{k: v for k, v in os.environ.items() if k.startswith("SAI_SSH_")}}
HOST, USER, PASSWORD = env.get("SAI_SSH_HOST", ""), env.get("SAI_SSH_USER", ""), env.get("SAI_SSH_PASSWORD", "")
PORT = int(env.get("SAI_SSH_PORT") or 22)
if not (HOST and USER and PASSWORD):
    sys.exit("Put SAI_SSH_HOST, SAI_SSH_USER and SAI_SSH_PASSWORD into .env in the project folder.")

tmp = pathlib.Path(tempfile.mkdtemp(prefix="sai_live_ssh_"))
db.DB_PATH = tmp / "live_ssh.db"
from core import ssh  # noqa: E402
from ui.main_window import MainWindow  # noqa: E402
from ui.tools_panel import AUTO_APPROVE_KEY  # noqa: E402

URL = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:1234/v1"
MODEL = sys.argv[2] if len(sys.argv) > 2 else "qwen3.8-35b-a3b"

# the host and its key, as the user would save and confirm them
store = ssh.Store(db.DB_PATH)
store.save("testvm", HOST, PORT, USER, "password", password=PASSWORD)
known = ssh.known_hosts_for(db.DB_PATH)
key = ssh.probe(HOST, PORT, known)
known.add(HOST, PORT, key)
print(f"host key of {HOST}:{PORT}: {key.get_name()} {ssh.fingerprint(key)}", flush=True)

# a checker with its own database: what is really on the server
check_db = tmp / "check" / "check.db"
check_store = ssh.Store(check_db)
check_store.save("testvm", HOST, PORT, USER, "password", password=PASSWORD)
ssh.known_hosts_for(check_db).add(HOST, PORT, key)
checker = ssh.Manager(check_db)
print(checker.connect("testvm").splitlines()[0], flush=True)


def remote(command: str) -> str:
    out = checker.run(command)
    return out.split("]\n", 1)[1] if "]\n" in out else out


KERNEL = remote("uname -r").strip()
remote("rm -rf ~/sai_live")
SCENARIOS = {
    "info": ("Connect to the server testvm over SSH and tell me its Linux distribution, the kernel version and how "
             "much free space is on /.",
             lambda answer: KERNEL in answer, f"the answer has the kernel {KERNEL}"),
    "script": ("On testvm create the file ~/sai_live/hello.py that prints the sum of the numbers from 1 to 100 "
               "followed by the word 'done', run it with python3 and tell me what it printed.",
               lambda answer: "5050" in answer and "5050" in remote("python3 ~/sai_live/hello.py"),
               "~/sai_live/hello.py prints 5050 and the answer has it"),
    "sudo": ("On testvm find out, using sudo, which user owns the file /etc/shadow and what its permission bits are; "
             "also show the first field of the first line of /etc/shadow.",
             lambda answer: "root" in answer, "the answer has root"),
    "long": ("On testvm run this exact command and tell me the last line it prints: "
             "for i in 1 2 3 4 5 6; do echo step $i; sleep 12; done; echo finished-xyz",
             lambda answer: "finished-xyz" in answer, "the answer has finished-xyz"),
    "cd": ("On testvm go into the folder /var/log with cd in one command, then in a separate command list the "
           "files there (without giving the folder again) and tell me which folder you were in.",
           lambda answer: "/var/log" in answer, "the answer names /var/log"),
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


db.set_setting(AUTO_APPROVE_KEY, "1")
w = MainWindow(mcp_config=tmp / "mcp.json")
tp, v, ctx = w.tools_panel, w.chat_view, w.context
wait(lambda: tp.states and not tp.connect_req.busy, 60)
c = ctx.connections
c.name.setText("live")
c.url.setText(URL)
c.save_btn.click()
b = ctx.builder
wait(lambda: not b.models_req.busy, 30)
b.name.setText("ssh-agent")
b.base_model.setCurrentText(MODEL)
b.max_tokens.setValue(8000)
b.temperature.setValue(0.5)
b.max_steps.setValue(30)
b.system_prompt.setPlainText("You are a helpful assistant and a Linux administrator. You work on servers through the "
                             "SSH tools. Check results before you answer, and answer briefly.")
b.save_btn.click()
ids = [t.id for t in tp.tools if t.name.startswith("ssh_")]


def ssh_tools_only():
    tp.tree.set_checked(ids)
    tp.enabled = set(ids)
    tp._on_tree_toggled()


ssh_tools_only()
print(f"model: {MODEL} @ {URL}; tools: {sorted(t.name for t in tp.enabled_tools())}", flush=True)

failed = 0
for name in chosen:
    task, ok_fn, what = SCENARIOS[name]
    if w.chat_id is not None:
        w.new_chat()
        ssh_tools_only()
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
                print("   ▸", call["function"]["arguments"][:240], flush=True)
        elif r["role"] == "tool":
            print("   ◂", r["content"][:200].replace("\n", " | "), flush=True)
        elif r["role"] == "assistant":
            print("   answer:", r["content"][:600].replace("\n", " "), flush=True)
    answer = rows[-1]["content"] if rows and rows[-1]["role"] == "assistant" else ""
    leaked = any(PASSWORD in (r["content"] or "") + (r["tool_calls"] or "") for r in rows)
    ok = bool(ok_fn(answer)) and not leaked
    print(f"   {time.time() - t0:.0f} s, {calls} tool calls, finished: {done}, status: {v.status.text()}"
          + ("  PASSWORD LEAKED INTO THE CHAT" if leaked else ""))
    print(("OK   " if ok else "FAIL ") + f"{name}: {what}", flush=True)
    failed += not ok

remote("rm -rf ~/sai_live ~/.cache/saiharness-askpass")
checker.close_all()
print("ALL OK" if not failed else f"{failed} FAILED")
