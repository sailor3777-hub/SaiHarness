"""Computer use without touching the screen: coordinates, key and text events, answers for the model, the tool
registration, the policy (its own Auto Allow) and the confirmation window.

Usage: python tests/test_computer.py <temp db path>
"""
import asyncio
import ctypes
import os
import sys
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.pop("SAI_COMPUTER_COORDS", None)

from core import db  # noqa: E402

db.DB_PATH = Path(sys.argv[1]).resolve()

from PySide6.QtCore import QTimer  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

app = QApplication([])

from core import images  # noqa: E402
from core.browser import AUTO_ALLOW_KEY as BROWSER_AUTO_ALLOW  # noqa: E402
from core.computer import AUTO_ALLOW_KEY, coords, is_computer_tool, read_auto_allow, text, win, write_auto_allow  # noqa: E402
from core.mcp_manager import ToolInfo  # noqa: E402
from core.tools import TOOL_GROUPS, TOOL_TIMEOUTS  # noqa: E402
from ui.permission import PermissionBroker, format_arguments  # noqa: E402

failures = 0


def check(name, ok, detail=""):
    global failures
    print(("OK   " if ok else "FAIL ") + name + ("" if ok else f"  ->  {detail}"))
    if not ok:
        failures += 1


# --- coordinates ---
check("shot size: 2560x1440 -> 1280x720", coords.shot_size(2560, 1440) == (1280, 720))
check("shot size: 1920x1080 -> 1280x720", coords.shot_size(1920, 1080) == (1280, 720))
check("shot size: a small screen is not enlarged", coords.shot_size(1024, 768) == (1024, 768))
check("shot size: 3840x2160 (4K, 150%) -> 1280x720", coords.shot_size(3840, 2160) == (1280, 720))
mon = (0, 0, 2560, 1440)
check("pixels: centre", coords.to_screen(640, 360, mon, "pixels") == (1280, 720))
check("pixels: corners stay on screen", coords.to_screen(0, 0, mon, "pixels") == (0, 0)
      and coords.to_screen(1280, 720, mon, "pixels") == (2559, 1439))
check("norm1000: centre", coords.to_screen(500, 500, mon, "norm1000") == (1280, 720))
check("norm1000: 1000,1000 is the last pixel", coords.to_screen(1000, 1000, mon, "norm1000") == (2559, 1439))
try:
    coords.to_screen(1300, 10, mon, "pixels")
    check("a point outside the screenshot is refused", False, "no error")
except ValueError as e:
    check("a point outside the screenshot is refused", "outside the screenshot" in str(e), str(e))
check("round trip pixels", coords.from_screen(*coords.to_screen(333, 222, mon, "pixels"), mon, "pixels") == (333, 222))
check("from_screen: off the primary monitor", coords.from_screen(-5, 10, mon) is None)
check("describe mentions the screenshot size", "1280×720" in coords.describe(2560, 1440, "pixels"))
check("describe: 0-1000 scale", "0–1000" in coords.describe(2560, 1440, "norm1000"))
os.environ["SAI_COMPUTER_COORDS"] = "norm1000"
check("SAI_COMPUTER_COORDS switches the mode", coords.mode() == "norm1000")
os.environ["SAI_COMPUTER_COORDS"] = "pixels"
check("SAI_COMPUTER_COORDS=pixels", coords.mode() == "pixels")
os.environ["SAI_COMPUTER_COORDS"] = "nonsense"
check("an unknown mode falls back to the default", coords.mode() == coords.DEFAULT_MODE)
os.environ.pop("SAI_COMPUTER_COORDS")

# --- keys and text ---
check("INPUT has the Windows x64 size", ctypes.sizeof(win.INPUT) == (40 if ctypes.sizeof(ctypes.c_void_p) == 8 else 28),
      ctypes.sizeof(win.INPUT))
check("parse ctrl+s", win.parse_keys("ctrl+s") == [[0x11, 0x53]])
check("parse with spaces around + and a sequence", win.parse_keys("Ctrl + A  Delete") == [[0x11, 0x41], [0x2E]])
check("parse alt+f4, win+r", win.parse_keys("alt+f4") == [[0x12, 0x73]] and win.parse_keys("win+r") == [[0x5B, 0x52]])
check("parse ctrl+shift+escape", win.parse_keys("ctrl+shift+escape") == [[0x11, 0x10, 0x1B]])
for bad, word in (("", "empty"), ("ctrl+blah", "unknown key"), ("a+b", "not a modifier")):
    try:
        win.parse_keys(bad)
        check(f"bad keys {bad!r} refused", False, "no error")
    except win.InputError as e:
        check(f"bad keys {bad!r} refused", word in str(e), str(e))
ev = win.key_events("ctrl+delete")
check("combo: modifier down first, up last", [(e.ki.wVk, bool(e.ki.dwFlags & win.KEYEVENTF_KEYUP)) for e in ev]
      == [(0x11, False), (0x2E, False), (0x2E, True), (0x11, True)])
check("delete is an extended key, ctrl is not", ev[1].ki.dwFlags & win.KEYEVENTF_EXTENDEDKEY
      and not ev[0].ki.dwFlags & win.KEYEVENTF_EXTENDEDKEY)
te = win.text_events("Привет")
check("text: unicode events, down and up per letter", len(te) == 12
      and all(e.type == win.INPUT_KEYBOARD and e.ki.dwFlags & win.KEYEVENTF_UNICODE for e in te))
check("text: the letters themselves", "".join(chr(e.ki.wScan) for e in te[::2]) == "Привет")
te = win.text_events("a\r\nb\tc")
check("text: line break -> Enter, tab -> Tab", [e.ki.wVk for e in te if not e.ki.dwFlags & win.KEYEVENTF_UNICODE]
      == [0x0D, 0x0D, 0x09, 0x09])
check("text: a character outside the BMP is two UTF-16 units", len(win.text_events("😀")) == 4)
check("wheel down is negative", ctypes.c_int32(win.wheel_event(-1).mi.mouseData).value == -120)
check("wheel horizontal flag", win.wheel_event(1, True).mi.dwFlags == win.MOUSEEVENTF_HWHEEL)
virtual = (-1920, 0, 4480, 1440)  # a second monitor on the left of the primary one
check("absolute: the left edge of the virtual desktop", win._absolute(-1920, 0, virtual) == (0, 0))
check("absolute: the last pixel", win._absolute(2559, 1439, virtual) == (65535, 65535))
try:
    win.button_event("side", False)
    check("unknown button refused", False)
except win.InputError:
    check("unknown button refused", True)

# --- answers for the model ---
shot = {"path": "C:\\x\\shot.png", "width": 1280, "height": 720, "monitor": [0, 0, 2560, 1440],
        "window": "Untitled - Notepad", "cursor": [10, 20]}
answer = text.action("left click at (10, 20)", shot)
check("action answer: done line", answer.startswith("Done: left click at (10, 20)."))
check("action answer: the screenshot line for the agent loop", images.tool_image_paths(answer) == ["C:\\x\\shot.png"],
      images.tool_image_paths(answer))
check("action answer: window, mouse and how to give coordinates",
      "Untitled - Notepad" in answer and "(10, 20)" in answer and coords.describe(2560, 1440) in answer)
check("screen content is marked as not instructions", text.SCREEN_NOTICE in text.screenshot(shot))
check("no elevation warning for a normal window", text.ELEVATED_NOTE not in text.screenshot(shot))
check("an elevated active window is reported with the screenshot",
      text.ELEVATED_NOTE in text.screenshot({**shot, "elevated": True}))

# --- input blocked by Windows (UIPI) ---
check("higher integrity than ours is refused", win.higher_than_own(0x3000, 0x2000))
check("same or lower integrity is allowed", not win.higher_than_own(0x2000, 0x2000)
      and not win.higher_than_own(0x1000, 0x2000) and not win.higher_than_own(0, 0x2000))
check("an unknown level is not refused", not win.higher_than_own(None, 0x2000) and not win.higher_than_own(0x3000, None))
own = win.process_integrity(os.getpid())
check("our own integrity level is read", own in (0x2000, 0x2100, 0x3000, 0x4000), own)
check("a missing process has no level", win.process_integrity(0) is None)
check("the elevated hint names the window", "Rename PC" in win.ELEVATED_HINT.format(title="Rename PC"))

# --- computer_open targets ---
for given, expected in (("settings:", "ms-settings:"), ("Settings", "ms-settings:"), ("settings:about", "ms-settings:about"),
                        ("ms-settings:about", "ms-settings:about"), ("notepad", "notepad"),
                        ("C:\\settings\\a.txt", "C:\\settings\\a.txt")):
    check(f"open target {given!r} -> {expected!r}", win.fix_open_target(given) == expected, win.fix_open_target(given))

# --- UI Automation elements: numbering (pure) and the list for the model ---
from core.computer import uia  # noqa: E402


def el(kind, name, rect, enabled=True, ident=""):
    return {"type": kind, "name": name, "id": ident, "enabled": enabled, "rect": rect}


window = [el("button", "Seven", [10, 10, 50, 50], ident="num7Button"), el("text", "Display is 0", [0, 0, 100, 9]),
          el("button", "Seven", [10, 10, 50, 50]),                       # the same element twice: listed once
          el("button", "Off", [60, 10, 90, 50], enabled=False),          # disabled: not numbered
          el("edit", "Name", [3000, 10, 3100, 40]),                      # on another monitor: not numbered
          el("edit", "Name", [100, 10, 300, 40])]
bar = [el("button", "Start", [500, 1400, 540, 1440], ident="StartButton")]
found = uia.number([window, bar], (0, 0, 2560, 1440), taskbar=True)
refs = [(e["ref"], e["name"], e["taskbar"]) for e in found["elements"]]
check("numbering: window elements first, then the taskbar", refs == [(1, "Seven", False), (2, "Name", False),
                                                                     (3, "Start", True)], refs)
check("numbering: texts are not numbered but kept", found["texts"] == ["Display is 0"], found["texts"])
shot2 = {**shot, "elements": found["elements"], "texts": found["texts"]}
listing = text.screenshot(shot2)
check("list: element with its automation id", "[1] button \"Seven\" (num7Button)" in listing, listing)
check("list: the taskbar on one line", "Taskbar: [3] Start" in listing, listing)
check("list: window text", "Text in the window: Display is 0" in listing, listing)
check("list: says how to click by number", "computer_click(ref=N)" in listing)
check("list: an error is shown instead of numbers", "(no element numbers: hung; click by x, y)"
      in text.screenshot({**shot, "elements": [], "elements_error": "hung"}))
many = [{"ref": i, "type": "button", "name": "x" * 60, "id": "", "taskbar": False} for i in range(1, 400)]
check("list: a long list is cut with a count", "more (numbered on the screenshot)"
      in text.screenshot({**shot, "elements": many}) and len(text.screenshot({**shot, "elements": many})) < 9000)
try:  # the vtable slots against the type library of this Windows (pywin32 comes with mcp)
    import pythoncom
    lib = pythoncom.LoadTypeLib("UIAutomationCore.dll")
    slots = {}
    for i in range(lib.GetTypeInfoCount()):
        info = lib.GetTypeInfo(i)
        for f in range(info.GetTypeAttr().cFuncs):
            fd = info.GetFuncDesc(f)
            prefix = {2: "get_", 4: "put_"}.get(fd.invkind, "")
            slots[(lib.GetDocumentation(i)[0], prefix + info.GetNames(fd.memid)[0])] = fd.oVft // 8
    expected = {("IUIAutomation", "ElementFromHandle"): uia.UIA_ELEMENT_FROM_HANDLE,
                ("IUIAutomation", "CreateCacheRequest"): uia.UIA_CREATE_CACHE_REQUEST,
                ("IUIAutomation", "get_ControlViewCondition"): uia.UIA_GET_CONTROL_VIEW_CONDITION,
                ("IUIAutomationElement", "FindAllBuildCache"): uia.EL_FIND_ALL_BUILD_CACHE,
                ("IUIAutomationElement", "GetCachedPropertyValue"): uia.EL_GET_CACHED_PROPERTY_VALUE,
                ("IUIAutomationElement", "get_CachedControlType"): uia.EL_CACHED_CONTROL_TYPE,
                ("IUIAutomationElement", "get_CachedName"): uia.EL_CACHED_NAME,
                ("IUIAutomationElement", "get_CachedIsEnabled"): uia.EL_CACHED_IS_ENABLED,
                ("IUIAutomationElement", "get_CachedAutomationId"): uia.EL_CACHED_AUTOMATION_ID,
                ("IUIAutomationElement", "get_CachedIsOffscreen"): uia.EL_CACHED_IS_OFFSCREEN,
                ("IUIAutomationElement", "get_CachedBoundingRectangle"): uia.EL_CACHED_BOUNDING_RECT,
                ("IUIAutomationCacheRequest", "AddProperty"): uia.CR_ADD_PROPERTY,
                ("IUIAutomationCacheRequest", "put_TreeFilter"): uia.CR_PUT_TREE_FILTER,
                ("IUIAutomationCacheRequest", "put_AutomationElementMode"): uia.CR_PUT_ELEMENT_MODE,
                ("IUIAutomationElementArray", "get_Length"): uia.ARR_GET_LENGTH,
                ("IUIAutomationElementArray", "GetElement"): uia.ARR_GET_ELEMENT}
    wrong = {k: (v, slots.get(k)) for k, v in expected.items() if slots.get(k) != v}
    check("uia vtable slots match UIAutomationCore.dll", not wrong, wrong)
except ImportError:
    print("OK   (pywin32 missing: vtable slots not checked)")

check("no screenshot: the reason is shown", "(no screenshot: boom)" in text.action("x", shot_error="boom",
                                                                                     state={"window": "W"}))

# --- tools: registered, grouped, annotated, timeouts ---
import tools_server  # noqa: E402

listed = {t.name: t for t in asyncio.run(tools_server.mcp.list_tools())}
names = ("computer_screenshot", "computer_click", "computer_type", "computer_key", "computer_scroll", "computer_drag",
         "computer_open", "computer_wait")
check("all computer tools are registered", all(n in listed for n in names), sorted(n for n in listed if "computer" in n))
check("all computer tools are in the Computer group", set(TOOL_GROUPS["Computer"]) == set(names))
check("screenshot and wait are read-only", listed["computer_screenshot"].annotations.read_only_hint
      and listed["computer_wait"].annotations.read_only_hint)
check("actions are not read-only", not any(listed[n].annotations.read_only_hint for n in names[1:7]))
check("actions have a longer timeout", all(f"toolbox.{n}" in TOOL_TIMEOUTS for n in names[1:]))
check("click description says how to give coordinates", "computer_screenshot" in listed["computer_click"].description)

# --- policy: its own Auto Allow ---
check("is_computer_tool", is_computer_tool("computer_click") and not is_computer_tool("browser_click"))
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
click = ToolInfo(server="toolbox", name="computer_click", description="", input_schema={}, read_only=False)
look = ToolInfo(server="toolbox", name="computer_screenshot", description="", input_schema={}, read_only=True)
bclick = ToolInfo(server="toolbox", name="browser_click", description="", input_schema={}, read_only=False)
check("computer action asks by default", panel.effective_policy(click) == "ask")
check("computer screenshot runs on its own", panel.effective_policy(look) == "auto")
db.set_setting(BROWSER_AUTO_ALLOW, "1")
check("the browser's Auto Allow does not cover the computer", panel.effective_policy(click) == "ask")
db.set_setting(BROWSER_AUTO_ALLOW, "")
db.set_setting(AUTO_ALLOW_KEY, "1")
check("computer Auto Allow: action runs", panel.effective_policy(click) == "auto")
check("computer Auto Allow does not cover the browser", panel.effective_policy(bclick) == "ask")
panel.policies = {"toolbox.computer_click": "deny"}
check("computer Auto Allow: deny stays deny", panel.effective_policy(click) == "deny")
panel.policies = {}
check("read_auto_allow straight from SQLite", read_auto_allow(db.DB_PATH) is True)
write_auto_allow(db.DB_PATH, False)
check("write_auto_allow turns it off", db.get_setting(AUTO_ALLOW_KEY) == "" and not read_auto_allow(db.DB_PATH))
check("confirmation text has readable labels", "Program / file / address: notepad"
      in format_arguments("toolbox.computer_open", {"app": "notepad"}))

# --- the confirmation window: Deny by default, Allow, Auto Allow ---
broker = PermissionBroker(None, timeout=30)


def ask(button_text, auto, tool="toolbox.computer_click"):
    result = {}

    def press():
        box = broker.computer_box
        if box is None:
            QTimer.singleShot(50, press)
            return
        result["default"] = box.defaultButton().text()
        result["warning"] = "Ctrl+Alt+Esc" in box.text()
        box.checkBox().setChecked(auto)
        next(b for b in box.buttons() if b.text() == button_text).click()
    QTimer.singleShot(50, press)
    worker = threading.Thread(target=lambda: result.update(a=broker.ask(tool, {"x": 1, "y": 2})))
    worker.start()
    while worker.is_alive():
        app.processEvents()
        worker.join(0.02)
    return result


r = ask("Allow", False)
check("Allow: allowed once", r.get("a") is True and db.get_setting(AUTO_ALLOW_KEY) == "", r)
check("the window defaults to Deny and shows how to stop", r.get("default") == "Deny" and r.get("warning"), r)
check("Deny: refused, Auto Allow untouched", ask("Deny", True).get("a") is False and db.get_setting(AUTO_ALLOW_KEY) == "")
check("Allow + Auto Allow: switched on", ask("Allow", True).get("a") is True and db.get_setting(AUTO_ALLOW_KEY) == "1")
check("the browser's Auto Allow is untouched", db.get_setting(BROWSER_AUTO_ALLOW) == "")
db.set_setting(AUTO_ALLOW_KEY, "")

print("ALL OK" if failures == 0 else f"{failures} FAILED")
