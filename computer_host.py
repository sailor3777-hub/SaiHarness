"""SaiHarness computer use: a small long-lived process that takes screenshots of the Windows desktop and sends mouse
and keyboard input for the model, and shows an always-on-top banner while the agent is working.

Usage: pythonw computer_host.py --data <data folder> [--db <app database>]
One copy per data folder (a lock file). Commands arrive from core.computer.client over 127.0.0.1 (port and token
in data/computer/endpoint.json), one JSON line per connection, and are run one at a time.

The banner ("🤖 The agent is controlling the computer", last action, Pause, turning off Auto Allow) is excluded from
screenshots (WDA_EXCLUDEFROMCAPTURE), never takes the focus and moves to the other screen edge when the agent
clicks under it. Emergency stop: Ctrl+Alt+Esc anywhere, or the mouse pushed into the top left corner of the primary
screen; both pause the agent (its commands are refused) until the user resumes it on the banner.
The host exits by itself after IDLE_EXIT seconds without commands (not while paused).
"""
import argparse
import ctypes
import faulthandler
import json
import os
import secrets
import sys
import time
from ctypes import wintypes
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from PySide6.QtCore import QEventLoop, QLockFile, QTimer, Qt  # noqa: E402
from PySide6.QtGui import QColor, QFont, QGuiApplication, QIcon, QImage, QPainter, QPen  # noqa: E402
from PySide6.QtNetwork import QHostAddress, QTcpServer  # noqa: E402
from PySide6.QtWidgets import QApplication, QFrame, QHBoxLayout, QLabel, QPushButton, QWidget  # noqa: E402

from core.computer import computer_dir, coords, read_auto_allow, uia, win, write_auto_allow  # noqa: E402
from core.computer.client import ENDPOINT_NAME  # noqa: E402

APP_TITLE = "SaiHarness Computer Use"
AGENT_ACTIVE_SECS = 20     # the banner stays this long after the agent's last command
KEEP_SHOTS = 60
IDLE_EXIT = 1800           # seconds without commands before the host exits (it is started again when needed)
SETTLE_MS = 600            # after an action: time for the screen to react before the screenshot
OPEN_SETTLE_MS = 2000      # after starting a program
TYPE_CHUNK = 16            # characters typed between checks for Pause / the emergency stop
TYPE_PAUSE = 0.015         # s after every character: the new Notepad loses characters typed faster
MOVE_CHECKS = 15           # × 10 ms: how long a mouse move may take to show in GetCursorPos
CORNER = 3                 # px: the mouse this close to the top left corner stops the agent
HOTKEY_ID = 0x5A1
HOTKEY_TEXT = "Ctrl+Alt+Esc"
MOD_ALT, MOD_CONTROL, MOD_NOREPEAT = 0x1, 0x2, 0x4000
WM_HOTKEY = 0x0312
WDA_EXCLUDEFROMCAPTURE = 0x11


class CommandError(Exception):
    """A command failed in a way the model can fix (the text goes back to it)."""


MARK_COLOR = QColor("#e0218a")


def draw_marks(img: QImage, elements: list[dict], scale: float, monitor) -> None:
    """Thin frames and numbers on the elements, like the browser's pink marks (the model clicks by number)."""
    p = QPainter(img)
    font = QFont("Segoe UI", 8)
    font.setBold(True)
    font.setPixelSize(11)
    p.setFont(font)
    metrics = p.fontMetrics()
    for e in elements:
        l, t, r, b = e["rect"]
        x, y = (l - monitor[0]) * scale, (t - monitor[1]) * scale
        w, h = max(2.0, (r - l) * scale), max(2.0, (b - t) * scale)
        p.setPen(QPen(MARK_COLOR, 1))
        p.setBrush(Qt.NoBrush)
        p.drawRect(int(x), int(y), int(w), int(h))
        label = str(e["ref"])
        lw, lh = metrics.horizontalAdvance(label) + 4, metrics.height()
        p.fillRect(int(x), int(y), lw, lh, MARK_COLOR)
        p.setPen(Qt.white)
        p.drawText(int(x) + 2, int(y) + metrics.ascent(), label)
    p.end()


class Banner(QFrame):
    """The always-on-top strip at the top (or bottom) edge of the primary screen. It also owns the native window
    that receives the emergency-stop hotkey (WM_HOTKEY), so it must stay referenced from Python."""

    def __init__(self, host):
        super().__init__(None, Qt.Tool | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint
                         | Qt.WindowDoesNotAcceptFocus)
        self.host = host
        self.at_bottom = False
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self.setWindowTitle(APP_TITLE)
        self.setStyleSheet("QFrame{background:#7a1020;border:1px solid #ffb3b3;} QLabel{color:white;font-weight:bold;"
                           "border:none;} QPushButton{padding:3px 12px;}")
        row = QHBoxLayout(self)
        row.setContentsMargins(10, 4, 6, 4)
        self.label = QLabel()
        self.hint = QLabel(f"Stop: {HOTKEY_TEXT} or mouse to the top left corner")
        self.hint.setStyleSheet("color:#ffd6d6;font-weight:normal;")
        self.allow_off = QPushButton("Turn off Auto Allow")
        self.allow_off.clicked.connect(host.auto_allow_off)
        self.pause_btn = QPushButton("Pause")
        self.pause_btn.clicked.connect(host.toggle_pause)
        row.addWidget(self.label, 1)
        row.addWidget(self.hint)
        row.addWidget(self.allow_off)
        row.addWidget(self.pause_btn)
        self.hwnd = int(self.winId())   # creates the native window now (flags are set above, before it exists)
        if win.IS_WINDOWS:
            win.user32.SetWindowDisplayAffinity.argtypes = [wintypes.HWND, wintypes.DWORD]
            if not win.user32.SetWindowDisplayAffinity(self.hwnd, WDA_EXCLUDEFROMCAPTURE):
                print("SetWindowDisplayAffinity failed: the banner will be visible on screenshots", file=sys.stderr)
            win.user32.RegisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT]
        self.hotkey = False
        if not self.register_hotkey():
            print(f"RegisterHotKey({HOTKEY_TEXT}) failed (another program or host holds it): retried every 2 s",
                  file=sys.stderr)

    def register_hotkey(self) -> bool:
        """The key is global: a second host (another data folder, a test) gets it only when the first one exits,
        so the host retries until it has it."""
        if not self.hotkey and win.IS_WINDOWS:
            self.hotkey = bool(win.user32.RegisterHotKey(self.hwnd, HOTKEY_ID, MOD_CONTROL | MOD_ALT | MOD_NOREPEAT,
                                                         0x1B))
            self.hint.setText(f"Stop: {HOTKEY_TEXT} or mouse to the top left corner" if self.hotkey
                              else "Stop: mouse to the top left corner")
        return self.hotkey

    def nativeEvent(self, event_type, message):
        try:
            msg = wintypes.MSG.from_address(int(message))
            if msg.message == WM_HOTKEY and msg.wParam == HOTKEY_ID:
                self.host.emergency_stop(f"{HOTKEY_TEXT} pressed")
                return True, 0
        except (ValueError, TypeError, OSError):
            pass
        return False, 0

    def place(self):
        screen = QGuiApplication.primaryScreen().geometry()
        self.adjustSize()
        w = min(max(self.sizeHint().width(), 760), screen.width() - 40)
        h = self.sizeHint().height()
        y = screen.bottom() - h - 48 if self.at_bottom else screen.top() + 2
        self.setGeometry(screen.left() + (screen.width() - w) // 2, y, w, h)

    def physical_rect(self) -> tuple[int, int, int, int]:
        """The banner in physical pixels of the primary screen (Qt geometry is in logical pixels)."""
        dpr = QGuiApplication.primaryScreen().devicePixelRatio()
        g = self.frameGeometry()
        return int(g.x() * dpr), int(g.y() * dpr), int(g.width() * dpr), int(g.height() * dpr)


class ComputerHost:
    def __init__(self, data_dir: Path, db_path: Path | None):
        self.data_dir, self.db_path = data_dir, db_path
        self.dir = computer_dir(data_dir)
        self.shots = self.dir / "shots"
        self.shots.mkdir(parents=True, exist_ok=True)
        self.token = secrets.token_hex(16)
        self.queue: list = []
        self.busy = False
        self.paused = False
        self.pause_reason = ""
        self.last_agent = 0.0
        self.last_command = time.monotonic()
        self.last_action = ""
        self.agent_cursor: tuple[int, int] | None = None   # where the agent left the mouse (not a user's stop)
        self.corner_armed = False  # armed once the mouse is out of the corner (no stop loop after start, stop, resume)
        self.auto_allow = False
        self.shot_no = 0
        self.refs: dict[int, list[int]] = {}   # element number -> physical rect, from the last screenshot

        self.banner = Banner(self)
        self.server = QTcpServer()
        self.server.newConnection.connect(self._accept)
        if not self.server.listen(QHostAddress(QHostAddress.SpecialAddress.LocalHost), 0):
            raise SystemExit("cannot listen on 127.0.0.1")
        endpoint = {"port": self.server.serverPort(), "token": self.token, "pid": os.getpid()}
        (self.dir / ENDPOINT_NAME).write_text(json.dumps(endpoint), encoding="utf-8")

        self.timers = []
        for ms, slot in ((500, self.refresh_banner), (100, self._check_corner), (2000, self._sync_auto_allow),
                         (30000, self._check_idle)):
            t = QTimer(interval=ms, timeout=slot)
            t.start()
            self.timers.append(t)
        self._sync_auto_allow()

    # --- agent state and the banner ---

    def agent_active(self) -> bool:
        return time.monotonic() - self.last_agent < AGENT_ACTIVE_SECS

    def toggle_pause(self):
        self.paused = not self.paused
        self.corner_armed = False
        self.pause_reason = "paused on the banner" if self.paused else ""
        self.refresh_banner()

    def emergency_stop(self, reason: str):
        if not self.paused:
            self.paused = True
            self.pause_reason = reason
        self.last_agent = time.monotonic()
        self.refresh_banner()

    def auto_allow_off(self):
        if self.db_path is not None:
            try:
                write_auto_allow(self.db_path, False)
            except Exception as e:  # noqa: BLE001 - a locked database must not stop the host
                print(f"could not turn off Auto Allow: {e}", file=sys.stderr)
        self._sync_auto_allow()

    def _sync_auto_allow(self):
        self.banner.register_hotkey()
        on = self.db_path is not None and read_auto_allow(self.db_path)
        if on != self.auto_allow:
            self.auto_allow = on
            self.refresh_banner()

    def refresh_banner(self):
        if not (self.agent_active() or self.paused):
            if self.banner.isVisible():
                self.banner.hide()
            return
        if self.paused:
            text = f"⏸ Agent stopped ({self.pause_reason}): its commands are refused until you resume"
        else:
            text = "🤖 The agent is controlling the computer" + (" · AUTO ALLOW" if self.auto_allow else "")
            if self.last_action:
                text += f" · {self.last_action}"
        self.banner.label.setText(text)
        self.banner.pause_btn.setText("Resume" if self.paused else "Pause")
        self.banner.allow_off.setVisible(self.auto_allow)
        if not self.banner.isVisible():
            self.banner.place()
            self.banner.show()
        self.banner.raise_()

    def _check_corner(self):
        if self.paused or not self.agent_active() or self.busy:
            return
        x, y = win.cursor_pos()
        in_corner = x <= CORNER and y <= CORNER
        if not in_corner:
            self.corner_armed = True
        elif self.corner_armed and self.agent_cursor != (x, y):
            self.corner_armed = False
            self.emergency_stop("mouse in the top left corner")

    def _check_idle(self):
        if not self.paused and not self.busy and time.monotonic() - self.last_command > IDLE_EXIT:
            QApplication.quit()

    # --- server ---

    def _accept(self):
        while self.server.hasPendingConnections():
            sock = self.server.nextPendingConnection()
            sock.setProperty("buf", b"")
            sock.readyRead.connect(lambda s=sock: self._read(s))
            sock.disconnected.connect(sock.deleteLater)

    def _read(self, sock):
        buf = bytes(sock.property("buf") or b"") + bytes(sock.readAll().data())
        sock.setProperty("buf", buf)
        if b"\n" not in buf:
            if len(buf) > 2_000_000:
                sock.abort()
            return
        sock.setProperty("buf", b"")
        self.queue.append((sock, buf.split(b"\n", 1)[0]))
        if not self.busy:
            QTimer.singleShot(0, self._next)

    def _next(self):
        if self.busy or not self.queue:
            return
        sock, line = self.queue.pop(0)
        self.busy = True
        try:
            answer = self._dispatch(line)
        finally:
            self.busy = False
        try:
            if sock.state() == sock.SocketState.ConnectedState:
                sock.write((json.dumps(answer, ensure_ascii=False) + "\n").encode("utf-8"))
                sock.flush()
                sock.disconnectFromHost()
        except RuntimeError:
            pass
        if self.queue:
            QTimer.singleShot(0, self._next)

    def _dispatch(self, line: bytes) -> dict:
        try:
            req = json.loads(line.decode("utf-8"))
        except ValueError:
            return {"ok": False, "error": "bad request"}
        if not isinstance(req, dict) or req.get("token") != self.token:
            return {"ok": False, "error": "wrong token"}
        cmd, args = req.get("cmd"), req.get("args") or {}
        handler = getattr(self, f"cmd_{cmd}", None) if isinstance(cmd, str) else None
        if handler is None:
            return {"ok": False, "error": f"unknown command {cmd}"}
        agent = bool(req.get("agent")) and cmd not in ("ping", "status", "pause", "quit")
        self.last_command = time.monotonic()
        if agent:
            if self.paused:
                return {"ok": False, "error": f"the user stopped the agent ({self.pause_reason}). Stop using the "
                                             "computer and tell the user; continue only when they ask."}
            self.last_agent = time.monotonic()
            self.refresh_banner()
        try:
            result = handler(**args)
        except (CommandError, win.InputError, ValueError) as e:
            return {"ok": False, "error": str(e)}
        except TypeError as e:
            return {"ok": False, "error": f"bad arguments for {cmd}: {e}"}
        except Exception as e:  # noqa: BLE001 - one broken command must not stop the host
            return {"ok": False, "error": f"{e.__class__.__name__}: {e}"}
        if agent:
            self.last_agent = time.monotonic()
            self.refresh_banner()
        return {"ok": True, "result": result}

    # --- helpers ---

    def _sleep(self, ms: int):
        loop = QEventLoop()
        QTimer.singleShot(int(ms), loop.quit)
        loop.exec()

    def _act(self, text: str):
        self.last_action = text
        self.refresh_banner()

    def _check_stop(self):
        if self.paused:
            raise CommandError(f"stopped by the user ({self.pause_reason}) in the middle of the action. Stop using "
                               "the computer and tell the user.")

    def _point(self, x, y, ref: int = 0) -> tuple[int, int]:
        """An element number from the last screenshot, or the model's point -> a physical pixel; the banner gets out
        of the way if it covers it."""
        if ref:
            rect = self.refs.get(int(ref))
            if rect is None:
                raise CommandError(f"no element [{ref}] on the last screenshot; take computer_screenshot and use a "
                                   "number from it")
            px, py = (rect[0] + rect[2]) // 2, (rect[1] + rect[3]) // 2
        elif x is None or y is None or float(x) < 0 or float(y) < 0:
            raise CommandError("give ref (an element number from the screenshot) or x and y")
        else:
            px, py = coords.to_screen(float(x), float(y), win.primary_monitor())
        if self.banner.isVisible():
            bl, bt, bw, bh = self.banner.physical_rect()
            if bl <= px < bl + bw and bt - 8 <= py < bt + bh + 8:
                self.banner.at_bottom = not self.banner.at_bottom
                self.banner.place()
                self._sleep(50)
        return px, py

    def _guard(self):
        """Before any input: Windows silently drops it while an elevated window is in front (UIPI)."""
        if win.foreground_elevated():
            raise CommandError(win.ELEVATED_HINT.format(title=win.foreground_title() or "(no title)"))

    def _move(self, px: int, py: int):
        """Moves the mouse and checks it got there: SendInput reports success even when Windows dropped the input."""
        win.send([win.move_event(px, py, win.virtual_screen())])
        self.agent_cursor = (px, py)
        for _ in range(MOVE_CHECKS):
            cx, cy = win.cursor_pos()
            if abs(cx - px) <= 1 and abs(cy - py) <= 1:
                return
            self._sleep(10)
        raise CommandError(win.MOVE_BLOCKED_HINT)

    def _state(self) -> dict:
        mon = win.primary_monitor()
        cx, cy = win.cursor_pos()
        return {"window": win.foreground_title(), "cursor": coords.from_screen(cx, cy, mon), "monitor": list(mon),
                "elevated": win.foreground_elevated()}

    # --- commands ---

    def cmd_ping(self):
        return {"pid": os.getpid()}

    def cmd_status(self):
        return {"paused": self.paused, "reason": self.pause_reason, "active": self.agent_active(),
                "auto_allow": self.auto_allow, "banner": self.banner.isVisible(), "hotkey": self.banner.hotkey,
                "banner_rect": list(self.banner.physical_rect()), "monitor": list(win.primary_monitor())}

    def cmd_pause(self, on: bool = True, reason: str = "paused"):
        self.paused = bool(on)
        self.corner_armed = False
        self.pause_reason = reason if on else ""
        self.refresh_banner()
        return {"paused": self.paused}

    def cmd_quit(self):
        QTimer.singleShot(100, QApplication.quit)
        return {}

    def cmd_screenshot(self, settle_ms: int = 0, marks: bool = True):
        if settle_ms:
            self._sleep(int(settle_ms))
        mon = win.primary_monitor()
        raw = win.capture(mon)
        found = (uia.elements(win.user32.GetForegroundWindow() or 0, mon) if marks
                 else {"elements": [], "texts": [], "error": ""})
        img = QImage(raw, mon[2], mon[3], mon[2] * 4, QImage.Format_RGB32).copy()
        w, h = coords.shot_size(mon[2], mon[3])
        if (w, h) != (mon[2], mon[3]):
            img = img.scaled(w, h, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
        self.refs = {e["ref"]: e["rect"] for e in found["elements"]}
        if found["elements"]:
            draw_marks(img, found["elements"], w / mon[2], mon)
        self.shot_no += 1
        path = self.shots / f"screen-{time.strftime('%Y%m%d-%H%M%S')}-{self.shot_no}.png"
        if not img.save(str(path), "PNG"):
            raise CommandError("could not save the screenshot")
        old = sorted(self.shots.glob("screen-*.png"), key=lambda p: p.stat().st_mtime)
        for p in old[:-KEEP_SHOTS]:
            try:
                p.unlink()
            except OSError:
                pass
        elements = [{k: e[k] for k in ("ref", "type", "name", "id", "taskbar", "value") if k in e}
                    for e in found["elements"]]
        return {"path": str(path), "width": w, "height": h, "elements": elements, "texts": found["texts"],
                "elements_error": found["error"], **self._state()}

    def cmd_click(self, x=None, y=None, button: str = "left", double: bool = False, ref: int = 0):
        button = (button or "left").strip().lower()
        if button not in win.BUTTONS:
            raise CommandError(f"unknown button \"{button}\": left, right or middle")
        self._guard()
        px, py = self._point(x, y, ref)
        self._move(px, py)
        self._sleep(40)
        for _ in range(2 if double else 1):
            win.send([win.button_event(button, False), win.button_event(button, True)])
            self._sleep(60)
        self._act(f"{'double ' if double else ''}{button} click " + (f"[{ref}]" if ref else f"at ({x}, {y})"))
        self._sleep(SETTLE_MS)
        return self._state()

    def cmd_move(self, x=None, y=None):
        self._guard()
        px, py = self._point(x, y)
        self._move(px, py)
        self._act(f"mouse to ({x}, {y})")
        self._sleep(SETTLE_MS)
        return self._state()

    def cmd_type(self, text: str = "", ref: int = 0, clear: bool = False):
        if not isinstance(text, str) or (text == "" and not clear):
            raise CommandError("text is empty")
        self._guard()
        if ref:   # the field is clicked first, so the text goes there
            self._move(*self._point(None, None, ref))
            self._sleep(40)
            win.send([win.button_event("left", False), win.button_event("left", True)])
            self._sleep(250)
        if clear:  # after the click: a click would undo an earlier ctrl+a, so the old text is removed here
            win.send(win.key_events("ctrl+a delete"))
            self._sleep(100)
        if text == "":
            self._act("cleared the field")
            self._sleep(SETTLE_MS // 2)
            return self._state()
        self._act(f"typing {len(text)} characters")
        for i in range(0, len(text), TYPE_CHUNK):
            self._check_stop()
            win.send(win.text_events(text[i:i + TYPE_CHUNK]), pause=TYPE_PAUSE)
            QApplication.processEvents()
        self._sleep(SETTLE_MS // 2)
        return self._state()

    def cmd_key(self, keys: str = ""):
        events = win.key_events(keys)
        self._guard()
        win.send(events)
        self._act(f"pressed {keys}")
        self._sleep(SETTLE_MS)
        return self._state()

    def cmd_scroll(self, x=None, y=None, direction: str = "down", amount: int = 5, ref: int = 0):
        direction = (direction or "down").strip().lower()
        if direction not in ("up", "down", "left", "right"):
            raise CommandError("direction is up, down, left or right")
        notches = max(1, min(30, int(amount)))
        self._guard()
        if ref or (x is not None and y is not None and float(x) >= 0 and float(y) >= 0):
            self._move(*self._point(x, y, ref))
            self._sleep(40)
        sign = 1 if direction in ("up", "right") else -1
        horizontal = direction in ("left", "right")
        for _ in range(notches):
            win.send([win.wheel_event(sign, horizontal)])
            self._sleep(15)
        self._act(f"scrolled {direction} {notches}")
        self._sleep(SETTLE_MS)
        return self._state()

    def cmd_drag(self, x1=None, y1=None, x2=None, y2=None, button: str = "left"):
        button = (button or "left").strip().lower()
        self._guard()
        a, b = self._point(x1, y1), self._point(x2, y2)
        virtual = win.virtual_screen()
        self._move(*a)
        self._sleep(60)
        win.send([win.button_event(button, False)])
        steps = 12
        for i in range(1, steps + 1):
            self._sleep(20)
            win.send([win.move_event(a[0] + (b[0] - a[0]) * i // steps, a[1] + (b[1] - a[1]) * i // steps, virtual)])
        self._sleep(60)
        win.send([win.button_event(button, True)])
        self.agent_cursor = b
        self._act(f"dragged ({x1}, {y1}) → ({x2}, {y2})")
        self._sleep(SETTLE_MS)
        return self._state()

    def cmd_open(self, app: str = ""):
        app = (app or "").strip().strip('"')
        if not app:
            raise CommandError("app is empty: a program (notepad, calc, explorer), a file, folder or address")
        app = win.fix_open_target(app)
        # injected input makes this process the last one the user "used", so Windows lets the new window come forward
        win.send([win.INPUT(type=win.INPUT_KEYBOARD, ki=win.KEYBDINPUT(wVk=0x87, dwFlags=0)),
                  win.INPUT(type=win.INPUT_KEYBOARD, ki=win.KEYBDINPUT(wVk=0x87, dwFlags=win.KEYEVENTF_KEYUP))])
        win.user32.AllowSetForegroundWindow(-1)   # ASFW_ANY
        try:
            os.startfile(app)  # noqa: S606 - the user confirms every computer_open
        except OSError as e:
            raise CommandError(f"could not open \"{app}\": {e.strerror or e}") from None
        self._act(f"opened {app}")
        self._sleep(OPEN_SETTLE_MS)
        return self._state()

    def cmd_wait(self, seconds: float = 2.0):
        self._sleep(int(max(0.0, min(30.0, float(seconds))) * 1000))
        return self._state()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--data", required=True)
    parser.add_argument("--db", default="")
    opts = parser.parse_args()
    data_dir = Path(opts.data).resolve()
    db_path = Path(opts.db).resolve() if opts.db else data_dir / "saiharness.db"
    folder = computer_dir(data_dir)
    folder.mkdir(parents=True, exist_ok=True)
    log = open(folder / "host.log", "a", encoding="utf-8", buffering=1)  # noqa: SIM115 - open for the whole run
    log.write(f"=== start pid={os.getpid()} {time.strftime('%Y-%m-%d %H:%M:%S')}\n")
    if sys.stderr is None or not sys.stderr.isatty():
        sys.stderr = log
    faulthandler.enable(log)

    app = QApplication(sys.argv[:1])
    app.setApplicationName(APP_TITLE)
    app.setQuitOnLastWindowClosed(False)
    icon = ROOT / "ui" / "icon.ico"
    if icon.exists():
        app.setWindowIcon(QIcon(str(icon)))
    lock = QLockFile(str(folder / "host.lock"))
    lock.setStaleLockTime(0)
    if not lock.tryLock(200):
        return 0   # another copy serves this data folder
    host = ComputerHost(data_dir, db_path if db_path.exists() else None)
    code = app.exec()
    try:
        ep = folder / ENDPOINT_NAME
        if ep.exists() and json.loads(ep.read_text(encoding="utf-8")).get("token") == host.token:
            ep.unlink()
    except (OSError, ValueError):
        pass
    log.write(f"=== exit pid={os.getpid()} {time.strftime('%Y-%m-%d %H:%M:%S')}\n")
    lock.unlock()
    return code


if __name__ == "__main__":
    sys.exit(main())
