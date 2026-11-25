"""The real computer-use host on the real screen: it moves the mouse and types into this test's own window
(a field, a text box, a slider), so run it with the -Gui suite and do not touch the mouse while it runs.

Checks: click + Cyrillic typing, shortcuts, wheel scrolling, dragging, the banner is not on screenshots, the
emergency stop by the mouse in the corner, refusal while paused.
Usage: python tests/test_computer_host.py <temp db path>
"""
import os
import shutil
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.pop("QT_QPA_PLATFORM", None)   # a real window: SendInput goes to the real screen
os.environ.pop("SAI_COMPUTER_COORDS", None)

from core import db  # noqa: E402

db.DB_PATH = Path(sys.argv[1]).resolve()

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtGui import QGuiApplication, QImage  # noqa: E402
from PySide6.QtWidgets import QApplication, QLineEdit, QPlainTextEdit, QPushButton, QSlider, QVBoxLayout, QWidget  # noqa: E402

app = QApplication([])

from core.computer import client, coords, win  # noqa: E402
from core.computer.client import ComputerError  # noqa: E402

failures = 0


def check(name, ok, detail=""):
    global failures
    print(("OK   " if ok else "FAIL ") + name + ("" if ok else f"  ->  {detail}"), flush=True)
    if not ok:
        failures += 1


data = Path(tempfile.mkdtemp(prefix="sai_computer_"))


def call(cmd, **args):
    """A host command from a thread while this window keeps processing its input."""
    box = {}

    def run():
        try:
            box["r"] = client.call(data, cmd, args, timeout=60)
        except ComputerError as e:
            box["e"] = e
    t = threading.Thread(target=run)
    t.start()
    while t.is_alive():
        app.processEvents()
        t.join(0.02)
    app.processEvents()
    if "e" in box:
        raise box["e"]
    return box["r"]


w = QWidget()
w.setWindowTitle("SaiHarness computer test")
w.setWindowFlag(Qt.WindowStaysOnTopHint)
lay = QVBoxLayout(w)
field = QLineEdit()
memo = QPlainTextEdit("\n".join(f"line {i}" for i in range(300)))
slider = QSlider(Qt.Horizontal)
slider.setRange(0, 100)
field.setAccessibleName("Your name")
pressed = []
button = QPushButton("Press me")
button.clicked.connect(lambda: pressed.append(1))
lay.addWidget(field)
lay.addWidget(button)
lay.addWidget(memo, 1)
lay.addWidget(slider)
screen = QGuiApplication.primaryScreen()
avail = screen.availableGeometry()
w.setGeometry(avail.x() + 200, avail.y() + 200, 600, 420)
w.show()
for _ in range(20):
    app.processEvents()
    time.sleep(0.02)


def model_point(widget, fx=0.5, fy=0.5):
    """The model's coordinates of a point inside a widget (logical Qt -> physical -> screenshot)."""
    dpr = screen.devicePixelRatio()
    p = widget.mapToGlobal(widget.rect().topLeft())
    x = (p.x() + widget.width() * fx) * dpr
    y = (p.y() + widget.height() * fy) * dpr
    return coords.from_screen(int(x), int(y), win.primary_monitor())


try:
    shot = call("screenshot")
    mon = win.primary_monitor()
    check("screenshot: scaled to the model size", (shot["width"], shot["height"]) == coords.shot_size(mon[2], mon[3]),
          shot)
    check("screenshot: file written", Path(shot["path"]).is_file())

    x, y = model_point(field)
    state = call("click", x=x, y=y)
    check("click: the field has the focus", field.hasFocus(), state)
    check("click: the active window is reported", state.get("window") == "SaiHarness computer test", state)
    typed = "Привет, мир! Ёж 123 «ok»"
    call("type", text=typed)
    check("type: Cyrillic and symbols arrive as typed", field.text() == typed, field.text())
    call("key", keys="ctrl+a backspace")
    check("key: ctrl+a then backspace clears the field", field.text() == "", field.text())

    shot = call("screenshot")
    own = [e for e in shot.get("elements", []) if not e["taskbar"]]
    by_name = {e["name"]: e["ref"] for e in own}
    check("UI Automation: the window's button and field are numbered", "Press me" in by_name and "Your name" in by_name,
          [(e["ref"], e["type"], e["name"]) for e in own][:20])
    check("UI Automation: the taskbar is numbered too", any(e["taskbar"] for e in shot.get("elements", [])))
    if "Press me" in by_name:
        call("click", ref=by_name["Press me"])
        check("click by ref presses the button", pressed == [1], pressed)
    if "Your name" in by_name:
        call("type", text="ref Ж", ref=by_name["Your name"])
        check("type by ref clicks the field first", field.text() == "ref Ж" and field.hasFocus(), field.text())
        shot = call("screenshot")
        value = next((e.get("value") for e in shot["elements"] if e["name"] == "Your name"), None)
        check("the list shows the field's value", value == "ref Ж", value)
        call("type", text="new", ref=by_name["Your name"], clear=True)
        check("clear=true replaces the field's text (the click does not leave the old one)", field.text() == "new",
              field.text())
        call("key", keys="ctrl+a backspace")
    try:
        call("click", ref=999)
        check("an unknown ref is refused", False, "no error")
    except ComputerError as e:
        check("an unknown ref is refused", "no element [999]" in str(e), str(e))

    x, y = model_point(memo)
    call("scroll", x=x, y=y, direction="down", amount=5)
    check("scroll: the text box scrolled down", memo.verticalScrollBar().value() > 0,
          memo.verticalScrollBar().value())

    sx, sy = model_point(slider, 0.01, 0.5)
    ex, ey = model_point(slider, 0.95, 0.5)
    call("drag", x1=sx, y1=sy, x2=ex, y2=ey)
    check("drag: the slider moved", slider.value() > 70, slider.value())

    status = call("status")
    check("the banner is shown while the agent works", status["banner"], status)
    shot = call("screenshot")
    img = QImage(shot["path"])
    bl, bt, bw, bh = status["banner_rect"]
    sw = shot["width"] / mon[2]
    red = total = 0
    for px in range(int(bl * sw) + 2, int((bl + bw) * sw) - 2, 3):
        for py in range(int(bt * sw) + 2, int((bt + bh) * sw) - 2, 3):
            c = img.pixelColor(px, py)
            total += 1
            red += abs(c.red() - 0x7a) < 12 and c.green() < 40 and abs(c.blue() - 0x20) < 15
    check("the banner is not on the screenshot", total and red / total < 0.2, f"{red}/{total} banner-red pixels")

    win.send([win.move_event(0, 0, win.virtual_screen())])   # the user pushes the mouse into the corner
    time.sleep(0.6)
    status = call("status")
    check("mouse in the corner stops the agent", status["paused"] and "corner" in status["reason"], status)
    try:
        call("click", x=x, y=y)
        check("a command while stopped is refused", False, "no error")
    except ComputerError as e:
        check("a command while stopped is refused", "stopped the agent" in str(e), str(e))
    call("pause", on=False)
    check("resumed", not call("status")["paused"])
    if not call("status").get("hotkey"):
        time.sleep(2.5)   # another host held the key; this one retries every 2 s
    win.send(win.key_events("ctrl+alt+escape"))   # the emergency hotkey (registered by the host)
    time.sleep(0.4)
    status = call("status")
    check("Ctrl+Alt+Esc stops the agent", status["paused"] and "Ctrl+Alt+Esc" in status["reason"], status)
    call("pause", on=False)
    try:
        call("click", x=99999, y=5)
        check("a point outside the screenshot is refused", False, "no error")
    except ComputerError as e:
        check("a point outside the screenshot is refused", "outside the screenshot" in str(e), str(e))
finally:
    try:
        client.call(data, "quit", agent=False, timeout=5)
    except ComputerError:
        pass
    w.close()
    time.sleep(0.5)
    shutil.rmtree(data, ignore_errors=True)

print("ALL OK" if failures == 0 else f"{failures} FAILED")
