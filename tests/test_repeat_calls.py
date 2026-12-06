"""Model loops without errors and the live step log.

The same call (tool + arguments) with the same result: the second time the result says so, the fourth time the call
is not run and the agent loop asks for a summary (REPEAT_NUDGE). Every round goes to data/steps.log at once.
No Qt, no server: llm.stream_chat is replaced by a script.

Usage: python tests/test_repeat_calls.py <temp db path>
"""
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core import backup, diag, llm  # noqa: E402
from core.agent_loop import REPEAT_NUDGE, STUCK_NUDGE, AgentLoop  # noqa: E402
from core.mcp_manager import ToolInfo  # noqa: E402
from core.tools import REPEAT_CALL_BLOCK, Catalog, ToolRouter  # noqa: E402

failures = 0


def check(name, ok, detail=""):
    global failures
    print(("OK   " if ok else "FAIL ") + name + ("" if ok else f"  ->  {detail}"))
    if not ok:
        failures += 1


def T(name, ro=True):
    return ToolInfo("tb", name, f"{name} tool.", {"type": "object", "properties": {"path": {"type": "string"},
                                                                                   "content": {"type": "string"}}},
                    read_only=ro)


cat = Catalog([T("fs_write", ro=False), T("shell_run"), T("fs_read")])


class Manager:
    """Answers by tool name; a list of answers is used one by one (the last one repeats)."""

    def __init__(self, replies):
        self.replies, self.calls = replies, []

    def call(self, server, name, args, timeout):
        self.calls.append((name, args))
        reply = self.replies[name]
        if isinstance(reply, list):
            reply = reply.pop(0) if len(reply) > 1 else reply[0]
        return reply


def router_for(replies):
    return ToolRouter(Manager(replies), cat, policy_for=lambda t: "auto")


def call(r, tool, **args):
    return r.handle("call_tool", json.dumps({"name": f"tb.{tool}", "arguments": args}))


# --- the router ---
r = router_for({"shell_run": ("ran: 3 tests failed", False)})
first = call(r, "shell_run", path="t2.py")
second = call(r, "shell_run", path="t2.py")
third = call(r, "shell_run", path="t2.py")
fourth = call(r, "shell_run", path="t2.py")
check("first identical result: no note", first == "ran: 3 tests failed", first)
check("second identical result: the note says 2 times", "ran: 3 tests failed" in second and "2 times" in second, second)
check("third: still run, note says 3 times", "3 times" in third and len(r.manager.calls) == 3, third)
check("fourth identical call is not run", len(r.manager.calls) == 3 and fourth.startswith("ERROR") and "was not called" in fourth, fourth)
check("router.stuck is set as a repeat", r.stuck == "tb.shell_run" and r.stuck_why == "repeat", (r.stuck, r.stuck_why))

r = router_for({"shell_run": [("still running, 3 s", False), ("still running, 8 s", False), ("still running, 13 s", False),
                              ("still running, 18 s", False), ("done", False)]})
outs = [call(r, "shell_run", path="poll") for _ in range(5)]
check("a changing result (polling) is never a repeat", all("[Note" not in o for o in outs) and len(r.manager.calls) == 5
      and r.stuck is None, outs)

r = router_for({"fs_read": ("text", False)})
call(r, "fs_read", path="a.py"), call(r, "fs_read", path="b.py"), call(r, "fs_read", path="c.py")
check("the same tool with different arguments is not a repeat", r.stuck is None and len(r.manager.calls) == 3)

r = router_for({"fs_write": ("written 1844 bytes", False), "shell_run": ("A full_rows: []", False)})
for _ in range(REPEAT_CALL_BLOCK):
    call(r, "fs_write", path="t2.py", content="same test")
    call(r, "shell_run", path="t2.py")
check("an alternating loop (write the file, run it) is caught too", r.stuck in ("tb.fs_write", "tb.shell_run")
      and r.stuck_why == "repeat" and len(r.manager.calls) == 2 * (REPEAT_CALL_BLOCK - 1), (r.stuck, len(r.manager.calls)))

r = router_for({"fs_read": ("v1", False)})
call(r, "fs_read", path="x"), call(r, "fs_read", path="x")
r.manager.replies["fs_read"] = ("v2", False)
changed = call(r, "fs_read", path="x")
check("a new result starts the count again", changed == "v2", changed)

r = router_for({"shell_run": ("boom", True)})
call(r, "shell_run", path="x"), call(r, "shell_run", path="x"), call(r, "shell_run", path="x")
check("identical errors keep their own rule (stuck_why = error)", r.stuck == "tb.shell_run" and r.stuck_why == "error",
      (r.stuck, r.stuck_why))

# --- the agent loop + the live step log ---
data = Path(tempfile.mkdtemp())
diag.install(data / "crash.log")
script = []
requests = []


def fake_stream(base_url, api_key, model, messages, temperature, max_tokens, cancel=None, tools=None):
    requests.append({"messages": [dict(m) for m in messages], "tools": tools})
    yield from script[len(requests) - 1] if len(requests) <= len(script) else [("content", "fallback")]


llm.stream_chat = fake_stream
loop_call = {"id": "c", "name": "call_tool", "arguments": json.dumps({"name": "tb.fs_write",
                                                                      "arguments": {"path": "t2.py", "content": "same"}})}
script[:] = [[("content", "Writing the test again."), ("tool_calls", [dict(loop_call, id=f"c{i}")])] for i in range(10)]
script[REPEAT_CALL_BLOCK] = [("content", "I kept rewriting one test: the game logic passed, my test was wrong.")]
r = router_for({"fs_write": ("written 4 bytes", False)})
deltas = []
loop = AgentLoop("http://x.test/v1", "", "m", 0.5, 100, tools=[{"type": "function"}], router=r, max_steps=99,
                 on_delta=lambda k, t: deltas.append((k, t)), log_tag="agent CoderAgent")
done = loop.run([{"role": "user", "content": "check Tetris.py"}])
check("the loop stops after 4 identical calls instead of 99 steps", done and len(requests) == REPEAT_CALL_BLOCK + 1,
      len(requests))
last = requests[-1]
check("the summary request has no tools and asks about the repeat",
      last["tools"] is None and last["messages"][-1] == {"role": "user", "content": REPEAT_NUDGE.format(tool="tb.fs_write")},
      last["messages"][-1])
check("the notice names the repeating call", any(k == "notice" and "repeating the same tb.fs_write" in t for k, t in deltas),
      deltas)
check("REPEAT_NUDGE is not the error text", REPEAT_NUDGE != STUCK_NUDGE)

log = (data / diag.STEPS_NAME).read_text(encoding="utf-8")
check("steps.log exists next to crash.log", (data / "steps.log").exists())
check("steps.log: the model's text per step", "agent CoderAgent: #1 says: Writing the test again." in log, log[:400])
check("steps.log: the call with its arguments and result", "#1 call_tool" in log and "t2.py" in log
      and "-> written 4 bytes" in log, log[:600])
check("steps.log: the repeat note is visible", "#2 call_tool" in log and "2 times" in log, log)
check("steps.log: the stop is logged", "STOPPED: the same tb.fs_write call" in log, log[-300:])

script[:] = [[("content", "Hello\nthere")]]
requests.clear()
AgentLoop("http://x.test/v1", "", "m", 0.5, 100, log_tag="stream 3").run([{"role": "user", "content": "hi"}])
log = (data / diag.STEPS_NAME).read_text(encoding="utf-8")
check("steps.log: a plain answer is logged on one line", "stream 3: #1 answer: Hello ⏎ there" in log, log[-200:])

check("one_line cuts long text and says how much", diag.one_line("x" * 50, 10) == "x" * 10 + "… (+40)")
check("one_line joins lines", diag.one_line("a\n\n b \nc", 50) == "a ⏎ b ⏎ c")
check("a backup leaves steps.log out", "steps.log" in backup.SKIP_NAMES)

print("ALL OK" if failures == 0 else f"{failures} FAILED")
