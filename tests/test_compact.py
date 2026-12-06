"""Chat compaction: the plan, the summary request (in parts too), the request after a compaction, the DB row with
rewind and fork, and the Compact button in the window (the model is faked)."""
import pathlib
import sys
import tempfile
import threading
import time

from core import db

tmp = pathlib.Path(tempfile.mkdtemp())
db.DB_PATH = pathlib.Path(sys.argv[1]) if len(sys.argv) > 1 else tmp / "t.db"

from core import compact, llm  # noqa: E402
from core.context_builder import COMPACT_ROLE, SUMMARY_INTRO, build_messages, split_history  # noqa: E402

ok_all = True


def check(name, cond, extra=""):
    global ok_all
    ok_all &= bool(cond)
    print(("OK   " if cond else "FAIL ") + name + (f"  [{extra}]" if extra and not cond else ""))


def row(role, content="", **kw):
    r = {"role": role, "content": content, "reasoning": "", "tool_calls": "", "tool_call_id": "", "tool_name": "",
         "images": "", "agent_log": "", "compact_keep": 0}
    r.update(kw)
    return r


CALL = '[{"id":"c1","type":"function","function":{"name":"call_tool","arguments":"{\\"tool\\": \\"toolbox.calc\\"}"}}]'


def turn(n, tool=False):
    rows = [row("user", f"question {n}")]
    if tool:
        rows += [row("assistant", "", tool_calls=CALL), row("tool", "42" * 2000, tool_call_id="c1", tool_name="calc")]
    rows.append(row("assistant", f"answer {n}", reasoning="hmm"))
    return rows


PROFILE = {"system_prompt": "Be brief.", "memory": "", "name": "p"}

# ---- the plan ----
history = turn(1) + turn(2, tool=True) + [row("system", "Stopped")] + turn(3) + turn(4)
for i, r in enumerate(history):
    r["id"] = i + 1
p = compact.plan(history)
check("plan: the last two turns are kept", p.keep == 4 and [r["content"] for r in history[-4:]] ==
      ["question 3", "answer 3", "question 4", "answer 4"], p.keep)
check("plan: everything before them is summarized", len(p.rows) == len(history) - 4 and p.rows[0]["content"] == "question 1")
check("plan: remembers the last message", p.last_id == len(history))
check("plan: nothing without a user message", compact.plan([row("system", "x")]) is None)
one = turn(1)
check("plan: a single turn is summarized whole", compact.plan(one).keep == 0 and len(compact.plan(one).rows) == 2)
two = turn(1) + turn(2)
check("plan: with two turns one is kept", compact.plan(two).keep == 2)

entries = compact.transcript_entries(p.rows)
text = "\n".join(entries)
check("transcript: user and assistant text", "User: question 1" in text and "Assistant: answer 1" in text)
check("transcript: tool calls are described", "[calls tool: toolbox.calc(" in text, text[:400])
check("transcript: a long tool result is cut", "more chars cut" in text and len(text) < 3000, len(text))
check("transcript: reasoning and System notes are left out", "hmm" not in text and "Stopped" not in text)

# ---- the request after a compaction ----
compacted = history + [row(COMPACT_ROLE, "SUMMARY ONE", compact_keep=4)] + turn(5)
summary, rows = split_history(compacted)
check("split: the summary and the kept rows plus the new ones", summary == "SUMMARY ONE" and
      [r["content"] for r in rows if r["role"] == "user"] == ["question 3", "question 4", "question 5"],
      [r["content"] for r in rows])
msgs = build_messages(PROFILE, compacted)
check("request: the summary is in the system message", msgs[0]["role"] == "system" and SUMMARY_INTRO in msgs[0]["content"]
      and "SUMMARY ONE" in msgs[0]["content"] and msgs[0]["content"].startswith("Be brief."))
check("request: old messages are not sent", all("question 1" not in str(m["content"]) for m in msgs[1:]))
check("request: roles still alternate from a user message", [m["role"] for m in msgs[1:]] ==
      ["user", "assistant", "user", "assistant", "user", "assistant"], [m["role"] for m in msgs])
check("request: no compaction, no summary", SUMMARY_INTRO not in build_messages(PROFILE, history)[0]["content"])
zero = turn(1) + [row(COMPACT_ROLE, "ALL", compact_keep=0)]
check("request: everything compacted leaves only the system message", len(build_messages(PROFILE, zero)) == 1)

# a second compaction takes the first summary along
for i, r in enumerate(compacted):
    r["id"] = i + 1
p2 = compact.plan(compacted)
check("second plan: the previous summary goes in", p2.previous == "SUMMARY ONE")
check("second plan: summarizes the kept turn 3 only", [r["content"] for r in p2.rows if r["role"] == "user"] == ["question 3"],
      [r["content"] for r in p2.rows])
check("second plan: keeps turns 4 and 5", p2.keep == 4)
twice = compacted + [row(COMPACT_ROLE, "SUMMARY TWO", compact_keep=p2.keep)]
summary, rows = split_history(twice)
check("second compaction: the newest summary and its tail",
      summary == "SUMMARY TWO" and [r["content"] for r in rows if r["role"] == "user"] == ["question 4", "question 5"])


# ---- the summary request ----
class FakeModel:
    def __init__(self, replies):
        self.replies, self.requests = list(replies), []

    def __call__(self, url, key, model, messages, temperature, max_tokens, cancel=None, tools=None):
        self.requests.append({"messages": messages, "max_tokens": max_tokens, "temperature": temperature})
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        yield from reply


fake = FakeModel([[("reasoning", "thinking"), ("content", "<think>x</think>## Goals\n- a game")]])
out = compact.summarize(p, "u", "k", "m", 0.8, 512, stream=fake)
req = fake.requests[0]
check("summary: one request, the prompt as system", len(fake.requests) == 1 and req["messages"][0]["content"] == compact.COMPACT_PROMPT)
check("summary: the transcript in the user message", "question 1" in req["messages"][1]["content"]
      and "question 4" not in req["messages"][1]["content"])
check("summary: low temperature, at least MIN_SUMMARY_TOKENS", req["temperature"] == 0.3 and req["max_tokens"] == compact.MIN_SUMMARY_TOKENS)
check("summary: a think block is removed", out == "## Goals\n- a game", out)

fake = FakeModel([[("reasoning", "the whole summary")]])
check("summary: an answer given as reasoning counts", compact.summarize(p, "u", "k", "m", 0.2, 4000, stream=fake) == "the whole summary")


def raises(fn, word):
    try:
        fn()
    except llm.LLMError as e:
        return word in str(e)
    return False


fake = FakeModel([[("reasoning", "unfinished"), ("notice", llm.LENGTH_NOTICE)]])
check("summary: reasoning cut by the limit is an error about Max tokens",
      raises(lambda: compact.summarize(p, "u", "k", "m", 0.2, 4000, stream=fake), "Max tokens"))
fake = FakeModel([[]])
check("summary: an empty reply is an error", raises(lambda: compact.summarize(p, "u", "k", "m", 0.2, 4000, stream=fake), "empty"))
fake = FakeModel([llm.LLMError("Cannot reach u")])
check("summary: a server error passes through", raises(lambda: compact.summarize(p, "u", "k", "m", 0.2, 4000, stream=fake), "reach"))
check("summary: a tiny context is refused",
      raises(lambda: compact.summarize(p, "u", "k", "m", 0.2, 4000, context_limit=2000, stream=FakeModel([])), "too small"))
cancel = threading.Event()
cancel.set()
fake = FakeModel([[("content", "x")]])
check("summary: cancelled gives None", compact.summarize(p, "u", "k", "m", 0.2, 4000, cancel=cancel, stream=fake) is None)

# a long chat in a small context goes in parts, each carrying the summary so far
long_history = []
for n in range(40):
    long_history += [row("user", f"question {n} " + "word " * 300), row("assistant", f"answer {n} " + "text " * 300)]
for i, r in enumerate(long_history):
    r["id"] = i + 1
lp = compact.plan(long_history)
fake = FakeModel([[("content", f"S{n}")] for n in range(1, 50)])
out = compact.summarize(lp, "u", "k", "m", 0.2, 1024, context_limit=8192, stream=fake)
n = len(fake.requests)
check("parts: several requests", n > 2, n)
check("parts: each request fits the context", all(
    compact.estimate_tokens(m["messages"][0]["content"] + m["messages"][1]["content"]) * compact.CONTEXT_SAFETY
    + m["max_tokens"] <= 8192 for m in fake.requests))
check("parts: the summary so far is carried on", "Summary so far:\n\nS1" in fake.requests[1]["messages"][1]["content"]
      and f"part 2 of {n}" in fake.requests[1]["messages"][1]["content"])
check("parts: the last summary is the result", out == f"S{n}", out)
check("parts: every turn was sent once", sum(m["messages"][1]["content"].count("question") for m in fake.requests) == 38)

# ---- the DB row, rewind and fork ----
cid = db.create_chat("Game")
ids = db.add_messages(cid, [{k: v for k, v in r.items() if k != "id"} for r in history])
check("add_compaction: refused when the chat changed", db.add_compaction(cid, "S", 4, ids[-2]) is None)
check("add_compaction: refused for a deleted chat", db.add_compaction(999999, "S", 4, ids[-1]) is None)
cmp_id = db.add_compaction(cid, "SUMMARY", 4, ids[-1])
stored = db.list_messages(cid)
check("add_compaction: the row is at the end", cmp_id and stored[-1]["role"] == COMPACT_ROLE and stored[-1]["compact_keep"] == 4)
db.add_messages(cid, [{"role": "user", "content": "question 5"}, {"role": "assistant", "content": "answer 5"}])
q5 = db.list_messages(cid)[-2]["id"]
fork = db.fork_chat(cid, q5 + 1)
fs, frows = split_history(db.list_messages(fork))
check("fork: the compaction is copied and still covers the same rows",
      fs == "SUMMARY" and [r["content"] for r in frows if r["role"] == "user"] == ["question 3", "question 4", "question 5"])
db.rewind_chat(cid, ids[-4])
check("rewind before the compaction removes it", all(r["role"] != COMPACT_ROLE for r in db.list_messages(cid)))

# ---- the window: the Compact button ----
from PySide6.QtWidgets import QApplication  # noqa: E402

app = QApplication([])
from ui.main_window import MainWindow  # noqa: E402


def pump(seconds=0.0):
    end = time.monotonic() + seconds
    while True:
        app.processEvents()
        if time.monotonic() >= end:
            break
        time.sleep(0.01)


def wait_compaction(w, timeout=5.0):
    end = time.monotonic() + timeout
    while w.compaction is not None and time.monotonic() < end:
        pump(0.02)
    pump()


db.save_connection("local", "LM Studio", "http://127.0.0.1:9/v1", "")
db.save_profile("p", "local", "model-x", "Be brief.", 0.7, 1024, "")
cid = db.create_chat("Window")
db.set_chat_profile(cid, "p")
db.add_messages(cid, [{k: v for k, v in r.items() if k != "id"} for r in history])

calls = []
release = threading.Event()


def fake_summarize(plan, url, key, model, temperature, max_tokens, context_limit=None, scale=1.0, cancel=None,
                   progress=None, stream=None):
    calls.append((plan, url, model))
    progress("Compacting the chat… 10 chars")
    release.wait(5)
    if cancel.is_set():
        return None
    return "WINDOW SUMMARY"


compact.summarize = fake_summarize
w = MainWindow(mcp_config=tmp / "mcp.json", connect_mcp=False)
pump()
w.chat_list.reload(select_id=cid)
w.open_chat(cid)
pump()
check("the Compact button is in the header", w.chat_view.compact_btn.text() == "Compact" and w.chat_view.compact_btn.isEnabled())

w.chat_view.compact_btn.click()
pump(0.1)
check("compacting: busy, Send and Compact off, Stop on", w.busy and not w.chat_view.send_btn.isEnabled()
      and not w.chat_view.compact_btn.isEnabled() and w.chat_view.stop_btn.isEnabled())
check("compacting: the chat's connection and model are used", calls and calls[0][1] == "http://127.0.0.1:9/v1" and calls[0][2] == "model-x")
check("compacting: progress in the status", "Compacting" in w.chat_view.status.text(), w.chat_view.status.text())
check("compacting: sending is refused", "compacted" in w.submit("hello", []) and len(db.list_messages(cid)) == len(history))
release.set()
wait_compaction(w)
stored = db.list_messages(cid)
check("done: the summary row is saved", stored[-1]["role"] == COMPACT_ROLE and stored[-1]["content"] == "WINDOW SUMMARY"
      and stored[-1]["compact_keep"] == 4)
check("done: controls are back", not w.busy and w.chat_view.send_btn.isEnabled() and w.chat_view.compact_btn.isEnabled())
plain = w.chat_view.history.toPlainText()
check("done: old messages stay visible, the compaction line is shown",
      "question 1" in plain and "Chat compacted" in plain and "except the last 4 messages" in plain, plain[-300:])
check("done: the Summary link is there", "compactsummary:" in w.chat_view.history.toHtml())
check("done: the status says so", "compacted" in w.chat_view.status.text())

# Stop cancels and saves nothing
db.add_messages(cid, [{"role": "user", "content": "question 5"}, {"role": "assistant", "content": "answer 5"}])
w.open_chat(cid)
release.clear()
w.chat_view.compact_btn.click()
pump(0.1)
w.chat_view.stop_btn.click()
pump()
check("Stop: controls back at once", not w.busy and w.chat_view.send_btn.isEnabled())
release.set()
pump(0.3)
check("Stop: nothing saved", db.list_messages(cid)[-1]["content"] == "answer 5")
check("Stop: the status says so", "stopped" in w.chat_view.status.text(), w.chat_view.status.text())

# refused while a reply runs, and with nothing to compact
w.stream = {"chat_id": cid, "id": -1}
calls.clear()
w.compact_chat()
check("refused while a reply runs", not calls and "reply" in w.chat_view.status.text())
w.stream = None
empty = db.create_chat("Empty")
db.set_chat_profile(empty, "p")
w.open_chat(empty)
w.compact_chat()
check("nothing to compact in an empty chat", not calls and "Nothing" in w.chat_view.status.text())
w.close()
for t in list(w._compact_threads):
    t.wait(3000)

print("ALL OK" if ok_all else "SOME FAILED")
