"""The repetition guard: a model that streams the same short piece over and over ("ReadReadRead…") is stopped,
the connection is closed and the saved text keeps only the start of the loop (no Qt, no server: llm.stream_chat is
replaced by a script). Normal text, tables and code are not stopped.

Usage: python tests/test_loop_guard.py <temp db path>
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.stdout.reconfigure(encoding="utf-8")

from core import llm  # noqa: E402
from core.agent_loop import LOOP_NOTICE, AgentLoop, repetition_tail, trim_repetition  # noqa: E402

failures = 0


def check(name, ok, detail=""):
    global failures
    print(("OK   " if ok else "FAIL ") + name + ("" if ok else f"  ->  {detail}"))
    if not ok:
        failures += 1


# --- the rule ---
head = "Session linux is open, cwd /home/sai. Commands run, files are read with ssh_"
looped = head + "Read/Write" + "Read" * 600
unit, span = repetition_tail(looped)
check("a short unit repeated many times is found", unit == 4 and span >= 2400, (unit, span))
trimmed = trim_repetition(looped)
check("trimmed to the start of the loop and …", trimmed == head + "Read/Write" + "Read" * 3 + " …", trimmed[-80:])
check("a repeated sentence is found too", repetition_tail("Intro. " + "I will check the file again. " * 60)[0] == 29)
check("short text is never a loop", repetition_tail("Read" * 100) == (0, 0))
prose = " ".join(f"Sentence number {i} says something a little different each time." for i in range(200))
check("long normal prose is not a loop", repetition_tail(prose) == (0, 0))
table = "| a | b |\n|---|---|\n" + "".join(f"| {i} | {i * i} |\n" for i in range(300))
check("a long table is not a loop", repetition_tail(table) == (0, 0))
code = "data = [\n" + "    0,\n" * 100 + "]\n"
check("a short run of identical code lines is not a loop", repetition_tail(code) == (0, 0))
check("trim leaves normal text alone", trim_repetition(prose) == prose)

# --- the agent loop ---
sent = {"chunks": 0, "closed": False}


def fake_stream(base_url, api_key, model, messages, temperature, max_tokens, cancel=None, tools=None):
    try:
        yield "content", head
        for _ in range(5000):
            sent["chunks"] += 1
            yield "content", "Read"
    finally:
        sent["closed"] = True


llm.stream_chat = fake_stream
deltas = []
loop = AgentLoop("http://x.test/v1", "", "m", 0.5, 8000, tools=None, router=None,
                 on_delta=lambda kind, text: deltas.append((kind, text)))
done = loop.run([{"role": "user", "content": "hi"}])
check("the reply ends normally", done is True)
check("the stream is stopped early", sent["chunks"] < 500, sent["chunks"])
check("the connection is closed", sent["closed"])
check("the loop's answer is trimmed", loop.content == head + "Read" * 3 + " …", loop.content[-60:])
check("the window is told why", ("notice", LOOP_NOTICE) in deltas)


def fake_reasoning_loop(base_url, api_key, model, messages, temperature, max_tokens, cancel=None, tools=None):
    yield "reasoning", "Let me think. "
    for _ in range(3000):
        yield "reasoning", "hmm, "


llm.stream_chat = fake_reasoning_loop
loop = AgentLoop("http://x.test/v1", "", "m", 0.5, 8000, on_delta=lambda kind, text: None)
loop.run([{"role": "user", "content": "hi"}])
check("a loop in the reasoning is stopped and trimmed too", loop.reasoning == "Let me think. hmm, hmm, hmm, …", loop.reasoning)


def fake_normal(base_url, api_key, model, messages, temperature, max_tokens, cancel=None, tools=None):
    for part in table.split("\n"):
        yield "content", part + "\n"


llm.stream_chat = fake_normal
deltas.clear()
loop = AgentLoop("http://x.test/v1", "", "m", 0.5, 8000, on_delta=lambda kind, text: deltas.append((kind, text)))
loop.run([{"role": "user", "content": "hi"}])
check("a normal long reply is not stopped", loop.content == table + "\n" and ("notice", LOOP_NOTICE) not in deltas)

print("ALL OK" if not failures else f"{failures} FAILED")
