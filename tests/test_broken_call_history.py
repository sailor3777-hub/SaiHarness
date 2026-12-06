"""A tool call cut off by the token limit must not poison the chat.

llama-server parses the calls in the history; a call whose arguments are not a JSON object made every later request
of the chat fail with 500. Such arguments go back as "{}" (both in the running loop and from the saved history);
the tool result still carries the error. No Qt, no server: llm.stream_chat is replaced by a script.

Usage: python tests/test_broken_call_history.py <temp db path>
"""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core import llm  # noqa: E402
from core.agent_loop import AgentLoop  # noqa: E402
from core.context_builder import history_messages  # noqa: E402
from core.mcp_manager import ToolInfo  # noqa: E402
from core.tools import Catalog, ToolRouter, history_arguments, safe_history_calls  # noqa: E402

failures = 0


def check(name, ok, detail=""):
    global failures
    print(("OK   " if ok else "FAIL ") + name + ("" if ok else f"  ->  {detail}"))
    if not ok:
        failures += 1


CUT = '{"arguments":{"path": "E:\\\\Temp\\\\BattleCity.py", "content": "# game\\nif not b.alive:\\n    continue\\n'
GOOD = '{"tool":"tb.fs_write","arguments":{"path":"a.py","content":"x"}}'

check("valid object arguments stay as they are", history_arguments(GOOD) == GOOD)
check("cut-off arguments become {}", history_arguments(CUT) == "{}")
check("empty arguments become {}", history_arguments("") == "{}" and history_arguments(None) == "{}")
check("a JSON value that is not an object becomes {}", history_arguments('"text"') == "{}"
      and history_arguments("[1]") == "{}")
check("a dict is written as JSON", json.loads(history_arguments({"a": 1})) == {"a": 1})

calls = [{"id": "1", "type": "function", "function": {"name": "call_tool", "arguments": CUT}},
         {"id": "2", "type": "function", "function": {"name": "call_tool", "arguments": GOOD}}]
safe = safe_history_calls(calls)
check("safe_history_calls fixes only the broken one", safe[0]["function"]["arguments"] == "{}"
      and safe[1]["function"]["arguments"] == GOOD and safe[0]["id"] == "1")
check("safe_history_calls does not change its input", calls[0]["function"]["arguments"] == CUT)

# a chat saved before the fix: the broken call is in the database
history = [
    {"role": "user", "content": "write Battle City"},
    {"role": "assistant", "content": "", "tool_calls": json.dumps(calls[:1])},
    {"role": "tool", "content": "ERROR: the arguments are not valid JSON", "tool_call_id": "1"},
    {"role": "user", "content": "try again"},
]
out = history_messages(history)
sent = out[1]["tool_calls"][0]["function"]["arguments"]
check("history from the database: the broken call is sent as {}", sent == "{}", sent)
check("every call in the request parses as a JSON object", all(
    isinstance(json.loads(c["function"]["arguments"]), dict) for m in out for c in m.get("tool_calls") or []))

# the running loop: the reply is cut inside the call, the next request must carry valid JSON
cat = Catalog([ToolInfo("tb", "fs_write", "Write.", {"type": "object", "properties": {"path": {"type": "string"}}},
                        read_only=False)])


class Manager:
    def __init__(self):
        self.calls = []

    def call(self, server, name, args, timeout):
        self.calls.append(name)
        return ("written", False)


requests = []
script = [[("notice", "cut"), ("tool_calls", [{"id": "c1", "name": "call_tool", "arguments": CUT}])],
          [("content", "The file was cut off; I will write it in parts.")]]


def fake_stream(base_url, api_key, model, messages, temperature, max_tokens, cancel=None, tools=None):
    requests.append([dict(m) for m in messages])
    yield from script[len(requests) - 1]


llm.stream_chat = fake_stream
rounds = []
router = ToolRouter(Manager(), cat, policy_for=lambda t: "auto")
loop = AgentLoop("http://x.test/v1", "", "m", 0.5, 100, tools=[{"type": "function"}], router=router, max_steps=5,
                 on_round=lambda a, r: rounds.append((a, r)))
done = loop.run([{"role": "user", "content": "write Battle City"}])
check("the loop goes on after a cut-off call", done and len(requests) == 2, len(requests))
assistant = [m for m in requests[1] if m.get("tool_calls")][0]
check("the next request sends the cut-off call as {}", assistant["tool_calls"][0]["function"]["arguments"] == "{}",
      assistant["tool_calls"])
tool_msg = [m for m in requests[1] if m["role"] == "tool"][0]
check("the tool result still says the JSON was broken", "not valid JSON" in tool_msg["content"], tool_msg["content"])
check("the saved round has the safe arguments too", rounds and rounds[0][0]["tool_calls"][0]["function"]["arguments"] == "{}")
check("the broken call was not run", router.manager.calls == [])

print("ALL OK" if failures == 0 else f"{failures} FAILED")
