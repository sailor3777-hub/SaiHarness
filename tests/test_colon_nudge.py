"""The colon nudge: a reply that stops right after ":" gets an automatic "go on", and the text before and after the
nudge becomes one answer (no Qt, no server: llm.stream_chat is replaced by a script).

Usage: python tests/test_colon_nudge.py <temp db path>
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core import agent_loop, llm  # noqa: E402
from core.agent_loop import COLON_NUDGE, COLON_NUDGES, AgentLoop, stopped_at_colon  # noqa: E402

failures = 0


def check(name, ok, detail=""):
    global failures
    print(("OK   " if ok else "FAIL ") + name + ("" if ok else f"  ->  {detail}"))
    if not ok:
        failures += 1


# --- the rule ---
check("plain colon", stopped_at_colon("Let me check the file:", ""))
check("colon with trailing space and newline", stopped_at_colon("Let me check:  \n", ""))
check("bold heading with a colon", stopped_at_colon("**Plan:**", ""))
check("full-width colon", stopped_at_colon("Checking：", ""))
check("a finished sentence is not a stop", not stopped_at_colon("Done. The file is saved.", ""))
check("a code block ending with a colon line is an answer",
      not stopped_at_colon("Here:\n```python\nif x:\n```", ""))
check("empty content: the reasoning counts", stopped_at_colon("", "I will compute it:"))
check("content wins over the reasoning", not stopped_at_colon("Answer: 42.", "thinking:"))

# --- the loop ---
requests = []
script = []  # one list of (kind, payload) per request


def fake_stream(base_url, api_key, model, messages, temperature, max_tokens, cancel=None, tools=None):
    requests.append([dict(m) for m in messages])
    yield from script[len(requests) - 1] if len(requests) <= len(script) else [("content", "fallback")]


llm.stream_chat = fake_stream


class Router:
    stuck = None

    def handle(self, name, arguments):
        return "file text"


def run(steps, tools=True, max_steps=10):
    requests.clear()
    script[:] = steps
    deltas, rounds = [], []
    loop = AgentLoop("http://x.test/v1", "", "m", 0.5, 100, tools=[{"type": "function"}] if tools else None,
                     router=Router() if tools else None, max_steps=max_steps,
                     on_delta=lambda kind, text: deltas.append((kind, text)),
                     on_round=lambda assistant, results: rounds.append(assistant))
    done = loop.run([{"role": "user", "content": "read the file"}])
    return loop, done, deltas, rounds


CALL = ("tool_calls", [{"id": "c1", "name": "call_tool", "arguments": '{"tool": "toolbox.fs_read"}'}])

# stop after the colon, then the model calls the tool, then answers
loop, done, deltas, rounds = run([
    [("content", "Let me read the file:")],
    [CALL],
    [("content", "The file says hello.")],
])
check("nudged reply completes", done)
check("three requests (stop, nudge, after the tool)", len(requests) == 3, len(requests))
second = requests[1]
check("the nudge request has the stopped text and the nudge",
      second[-2] == {"role": "assistant", "content": "Let me read the file:"}
      and second[-1] == {"role": "user", "content": COLON_NUDGE}, second[-2:])
check("the saved round carries the text before the nudge",
      rounds and rounds[0]["content"] == "Let me read the file:", rounds and rounds[0]["content"])
third = requests[2]
check("inside the reply the tool round's own text is not repeated",
      [m for m in third if m["role"] == "assistant" and m.get("tool_calls")][0]["content"] == "", third)
check("the user sees a notice", ("notice", agent_loop.COLON_NOTICE) in deltas, deltas)
check("final answer", loop.content == "The file says hello.", loop.content)

# stop after the colon, then the model writes the promised text without tools
loop, done, deltas, rounds = run([
    [("content", "Here is the list:")],
    [("content", "1. one\n2. two")],
], tools=False)
check("without tools: one answer from both parts", loop.content == "Here is the list:\n\n1. one\n2. two", loop.content)
check("without tools: the screen gets a break before the continuation",
      [t for k, t in deltas if k == "content"] == ["Here is the list:", "\n\n", "1. one\n2. two"], deltas)

# a model that keeps stopping is nudged at most COLON_NUDGES times
loop, done, deltas, rounds = run([[("content", f"Step {i}:")] for i in range(10)], tools=False)
check("nudges are limited", len(requests) == COLON_NUDGES + 1, len(requests))
check("the reply then ends with everything said", loop.content.startswith("Step 0:")
      and loop.content.endswith(f"Step {COLON_NUDGES}:"), loop.content)

# a reply cut off by the token limit is not nudged
loop, done, deltas, rounds = run([[("content", "Let me list them:"), ("notice", llm.LENGTH_NOTICE)]])
check("cut off by max tokens: no nudge", len(requests) == 1, len(requests))

# a normal answer is not nudged
loop, done, deltas, rounds = run([[("content", "All done.")]])
check("normal answer: one request", len(requests) == 1 and loop.content == "All done.", len(requests))

# the answer streamed as reasoning (Qwen 3.5) that stops at a colon
loop, done, deltas, rounds = run([[("reasoning", "I will calculate:")], [("content", "2^365")]], tools=False)
check("reasoning stop: nudged", len(requests) == 2, len(requests))
check("reasoning stop: the model sees what it said",
      requests[1][-2] == {"role": "assistant", "content": "I will calculate:"}, requests[1][-2:])
check("reasoning stop: reasoning kept, answer is the continuation",
      loop.reasoning == "I will calculate:" and loop.content == "2^365", (loop.reasoning, loop.content))

# a nudge on the last allowed step: the forced summary keeps the text already shown
loop, done, deltas, rounds = run([[("content", "Let me check:")], [("content", "Summary.")]], max_steps=1)
check("last step: the summary keeps the text before the nudge",
      loop.content == "Let me check:\n\nSummary.", loop.content)

print("ALL OK" if failures == 0 else f"FAILED: {failures}")
