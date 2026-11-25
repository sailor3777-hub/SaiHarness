"""Browser use without the browser window: screenshots in the agent loop, Allow / Auto Allow, the browser policy.

Usage: python tests/test_browser_agent.py <temp db path>
"""
import os
import sys
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from core import db  # noqa: E402

db.DB_PATH = Path(sys.argv[1]).resolve()

from PySide6.QtCore import QTimer  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

app = QApplication([])

from core import agent_loop, images, llm  # noqa: E402
from core.browser import AUTO_ALLOW_KEY, is_browser_tool  # noqa: E402
from core.mcp_manager import ToolInfo  # noqa: E402
from ui.permission import PermissionBroker  # noqa: E402

failures = 0


def check(name, ok, detail=""):
    global failures
    print(("OK   " if ok else "FAIL ") + name + ("" if ok else f"  ->  {detail}"))
    if not ok:
        failures += 1


# --- the agent loop shows screenshots to a model that sees images ---
shot = db.DB_PATH.parent / "sai_browser_agent_shot.png"
shot.write_bytes(bytes.fromhex("89504e470d0a1a0a0000000d4948445200000001000000010806000000"
                               "1f15c4890000000d49444154789c6360000002000154a24f5d0000000049454e44ae426082"))
requests = []


class Router:
    stuck = None

    def handle(self, name, arguments):
        return f"Done: click.\n{images.SCREENSHOT_PREFIX}{shot}\nPage: T — https://x.test/"


def fake_stream(base_url, api_key, model, messages, temperature, max_tokens, cancel=None, tools=None):
    requests.append([dict(m) for m in messages])
    if len(requests) <= 3:
        yield "tool_calls", [{"id": f"c{len(requests)}", "name": "call_tool",
                              "arguments": '{"tool": "toolbox.browser_click", "arguments": {"ref": 1}}'}]
    else:
        yield "content", "finished"


llm.stream_chat = fake_stream
model_kind = {"value": "vlm"}
llm.model_type = lambda *a, **k: model_kind["value"]


def run_loop():
    requests.clear()
    loop = agent_loop.AgentLoop("http://x.test/v1", "", "m", 0.5, 100, tools=[{"type": "function"}], router=Router(),
                                max_steps=10)
    rounds = []
    loop.on_round = lambda assistant, results: rounds.append(results)
    loop.run([{"role": "system", "content": "s"}, {"role": "user", "content": "go"}])
    return loop, rounds


def picture_messages(messages):
    return [m for m in messages if m["role"] == "user" and isinstance(m["content"], list)
            and any(p.get("type") == "image_url" for p in m["content"])]


loop, rounds = run_loop()
last = requests[-1]
pics = picture_messages(last)
check("vision model: screenshots go into the request as pictures", len(pics) == agent_loop.KEEP_SCREENSHOTS,
      [m["role"] for m in last])
check("vision model: the picture is a data URL",
      pics and pics[-1]["content"][1]["image_url"]["url"].startswith("data:image/png;base64,"))
check("vision model: older screenshots replaced by a note",
      sum(1 for m in last if m.get("content") == agent_loop.SCREENSHOT_GONE) == 1)
check("vision model: the picture follows the tool result", last[-1] is pics[-1] or last.index(pics[-1]) > 0
      and last[last.index(pics[-1]) - 1]["role"] == "tool")
check("vision model: the final answer", loop.content == "finished", loop.content)

model_kind["value"] = "llm"
loop, rounds = run_loop()
check("text model: no pictures in the request", not picture_messages(requests[-1]))
check("text model: the result says to use browser_read",
      all("browser_read" in r["content"] for rnd in rounds for r in rnd), rounds[0][0]["content"])

# --- policy: Auto Allow turns "ask" into "auto" only for browser tools ---
check("is_browser_tool", is_browser_tool("browser_click") and not is_browser_tool("shell_run"))
from ui.tools_panel import ToolsPanel  # noqa: E402


class FakePanel:
    policies = {}

    class auto_approve:
        @staticmethod
        def isChecked():
            return False

    policy_for = ToolsPanel.policy_for
    effective_policy = ToolsPanel.effective_policy


panel = FakePanel()
click = ToolInfo(server="toolbox", name="browser_click", description="", input_schema={}, read_only=False)
shell = ToolInfo(server="toolbox", name="shell_run", description="", input_schema={}, read_only=False)
read = ToolInfo(server="toolbox", name="browser_read", description="", input_schema={}, read_only=True)
db.set_setting(AUTO_ALLOW_KEY, "")
check("browser action asks by default", panel.effective_policy(click) == "ask")
check("browser read runs on its own", panel.effective_policy(read) == "auto")
db.set_setting(AUTO_ALLOW_KEY, "1")
check("Auto Allow: browser action runs", panel.effective_policy(click) == "auto")
check("Auto Allow: other tools still ask", panel.effective_policy(shell) == "ask")
panel.policies = {"toolbox.browser_click": "deny"}
check("Auto Allow: deny stays deny", panel.effective_policy(click) == "deny")
db.set_setting(AUTO_ALLOW_KEY, "")

# --- the confirmation window: Allow, Deny, Auto Allow ---
broker = PermissionBroker(None, timeout=30)


def answer(button_text, auto):
    def press():
        box = broker.browser_box
        if box is None:
            QTimer.singleShot(50, press)
            return
        box.checkBox().setChecked(auto)
        next(b for b in box.buttons() if b.text() == button_text).click()
    QTimer.singleShot(50, press)


def ask(button_text, auto):
    result = {}
    answer(button_text, auto)
    worker = threading.Thread(target=lambda: result.update(a=broker.ask("toolbox.browser_click", {"ref": 3})))
    worker.start()
    while worker.is_alive():
        app.processEvents()
        worker.join(0.02)
    return result.get("a")


check("Allow: allowed once", ask("Allow", False) is True and db.get_setting(AUTO_ALLOW_KEY) == "")
check("Deny: refused, Auto Allow untouched", ask("Deny", True) is False and db.get_setting(AUTO_ALLOW_KEY) == "")
check("Allow + Auto Allow: switched on", ask("Allow", True) is True and db.get_setting(AUTO_ALLOW_KEY) == "1")
db.set_setting(AUTO_ALLOW_KEY, "")

shot.unlink(missing_ok=True)
print("ALL OK" if failures == 0 else f"{failures} FAILED")
