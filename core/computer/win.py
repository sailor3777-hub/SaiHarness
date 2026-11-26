"""Windows calls for computer use through ctypes (no new dependencies, no Qt): DPI awareness, the primary monitor,
screen capture (GDI, with the mouse cursor drawn in), mouse and keyboard input through SendInput.

Typing goes through KEYEVENTF_UNICODE, so any text (Cyrillic, symbols) arrives as is, whatever the keyboard
layout. Keys and shortcuts go as virtual keys with scan codes. The event lists are built by pure functions
(key_events, text_events, ...) so that the offline tests can check them without sending anything.
"""
import ctypes
import os
import re
import time
from ctypes import wintypes

IS_WINDOWS = os.name == "nt"
if IS_WINDOWS:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)

ULONG_PTR = ctypes.c_size_t

INPUT_MOUSE, INPUT_KEYBOARD = 0, 1
KEYEVENTF_EXTENDEDKEY, KEYEVENTF_KEYUP, KEYEVENTF_UNICODE, KEYEVENTF_SCANCODE = 0x1, 0x2, 0x4, 0x8
MOUSEEVENTF_MOVE, MOUSEEVENTF_ABSOLUTE, MOUSEEVENTF_VIRTUALDESK = 0x1, 0x8000, 0x4000
MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP = 0x2, 0x4
MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP = 0x8, 0x10
MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP = 0x20, 0x40
MOUSEEVENTF_WHEEL, MOUSEEVENTF_HWHEEL = 0x800, 0x1000
WHEEL_DELTA = 120
BUTTONS = {"left": (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP), "right": (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP),
           "middle": (MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP)}


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG), ("mouseData", wintypes.DWORD),
                ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD), ("dwExtraInfo", ULONG_PTR)]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ULONG_PTR)]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [("uMsg", wintypes.DWORD), ("wParamL", wintypes.WORD), ("wParamH", wintypes.WORD)]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]


class INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", wintypes.DWORD), ("u", _INPUTUNION)]


class InputError(Exception):
    """Input or capture failed; the text is for the model."""


# --- keys ---

VK = {
    "enter": 0x0D, "return": 0x0D, "tab": 0x09, "escape": 0x1B, "esc": 0x1B, "backspace": 0x08, "space": 0x20,
    "delete": 0x2E, "del": 0x2E, "insert": 0x2D, "ins": 0x2D, "home": 0x24, "end": 0x23,
    "pageup": 0x21, "pgup": 0x21, "pagedown": 0x22, "pgdn": 0x22,
    "left": 0x25, "arrowleft": 0x25, "up": 0x26, "arrowup": 0x26, "right": 0x27, "arrowright": 0x27,
    "down": 0x28, "arrowdown": 0x28,
    "ctrl": 0x11, "control": 0x11, "shift": 0x10, "alt": 0x12, "win": 0x5B, "windows": 0x5B, "meta": 0x5B,
    "capslock": 0x14, "printscreen": 0x2C, "prtsc": 0x2C, "pause": 0x13, "menu": 0x5D, "apps": 0x5D,
    "numlock": 0x90, "scrolllock": 0x91,
    "plus": 0xBB, "minus": 0xBD, "comma": 0xBC, "period": 0xBE,
    **{f"f{i}": 0x6F + i for i in range(1, 25)},
}
MODIFIER_NAMES = {"ctrl", "control", "shift", "alt", "win", "windows", "meta"}
EXTENDED = {0x2E, 0x2D, 0x24, 0x23, 0x21, 0x22, 0x25, 0x26, 0x27, 0x28, 0x5B, 0x5D, 0x2C, 0x90}
KEYS_HELP = "examples: enter, tab, escape, ctrl+s, alt+f4, win+r, ctrl+shift+escape, ctrl+a delete"


def _vk_of(name: str) -> int:
    if name in VK:
        return VK[name]
    if len(name) == 1 and name.isascii() and name.isalnum():
        return ord(name.upper())
    if len(name) == 1 and IS_WINDOWS:
        code = user32.VkKeyScanW(ord(name))
        if code not in (-1, 0xFFFF) and code & 0xFF != 0xFF:
            return code & 0xFF
    raise InputError(f"unknown key \"{name}\"; {KEYS_HELP}")


def parse_keys(spec: str) -> list[list[int]]:
    """"ctrl+s", "alt+f4", "ctrl+a delete" -> [[vk, ...], ...]: combos pressed one after another, the keys of a
    combo held together (modifiers first)."""
    spec = re.sub(r"\s*\+\s*", "+", (spec or "").strip().lower())
    if not spec:
        raise InputError(f"keys is empty; {KEYS_HELP}")
    combos = []
    for combo in spec.split():
        parts = [p for p in combo.split("+") if p]
        if not parts:  # "+" alone
            parts = ["plus"]
        for p in parts[:-1]:
            if p not in MODIFIER_NAMES:
                raise InputError(f"\"{p}\" in \"{combo}\" is not a modifier (ctrl, shift, alt, win); {KEYS_HELP}")
        combos.append([_vk_of(p) for p in parts])
    return combos


def _scan(vk: int) -> int:
    return user32.MapVirtualKeyW(vk, 0) if IS_WINDOWS else 0


def _key(vk: int, up: bool) -> INPUT:
    flags = (KEYEVENTF_KEYUP if up else 0) | (KEYEVENTF_EXTENDEDKEY if vk in EXTENDED else 0)
    return INPUT(type=INPUT_KEYBOARD, ki=KEYBDINPUT(wVk=vk, wScan=_scan(vk), dwFlags=flags))


def key_events(spec: str) -> list[INPUT]:
    events = []
    for combo in parse_keys(spec):
        events += [_key(vk, False) for vk in combo]
        events += [_key(vk, True) for vk in reversed(combo)]
    return events


def text_events(text: str) -> list[INPUT]:
    """Unicode typing: every UTF-16 unit as a KEYEVENTF_UNICODE down/up; a line break is Enter, a tab is Tab."""
    events = []
    for ch in text.replace("\r\n", "\n").replace("\r", "\n"):
        if ch == "\n":
            events += [_key(0x0D, False), _key(0x0D, True)]
        elif ch == "\t":
            events += [_key(0x09, False), _key(0x09, True)]
        else:
            data = ch.encode("utf-16-le")
            for i in range(0, len(data), 2):
                unit = int.from_bytes(data[i:i + 2], "little")
                events += [INPUT(type=INPUT_KEYBOARD, ki=KEYBDINPUT(wVk=0, wScan=unit, dwFlags=KEYEVENTF_UNICODE)),
                           INPUT(type=INPUT_KEYBOARD, ki=KEYBDINPUT(wVk=0, wScan=unit,
                                                                    dwFlags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP))]
    return events


# --- mouse ---

def _absolute(px: int, py: int, virtual: tuple[int, int, int, int]) -> tuple[int, int]:
    """A physical pixel -> SendInput's 0..65535 over the whole virtual desktop."""
    vl, vt, vw, vh = virtual
    return (round((px - vl) * 65535 / max(1, vw - 1)), round((py - vt) * 65535 / max(1, vh - 1)))


def move_event(px: int, py: int, virtual: tuple[int, int, int, int]) -> INPUT:
    ax, ay = _absolute(px, py, virtual)
    return INPUT(type=INPUT_MOUSE, mi=MOUSEINPUT(dx=ax, dy=ay, dwFlags=MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE
                                                 | MOUSEEVENTF_VIRTUALDESK))


def button_event(button: str, up: bool) -> INPUT:
    if button not in BUTTONS:
        raise InputError(f"unknown button \"{button}\": left, right or middle")
    return INPUT(type=INPUT_MOUSE, mi=MOUSEINPUT(dwFlags=BUTTONS[button][1 if up else 0]))


def wheel_event(notches: int, horizontal: bool = False) -> INPUT:
    data = ctypes.c_uint32(int(notches) * WHEEL_DELTA & 0xFFFFFFFF).value
    return INPUT(type=INPUT_MOUSE, mi=MOUSEINPUT(mouseData=data,
                                                 dwFlags=MOUSEEVENTF_HWHEEL if horizontal else MOUSEEVENTF_WHEEL))


# --- sending ---

BLOCKED_HINT = ("Windows did not accept the input: the screen may be locked, or a UAC prompt or a window of a program "
                "running as administrator is in front (input to it is blocked). Tell the user.")


def send(events: list[INPUT], pause: float = 0.0):
    """Sends the events. pause > 0 (typing): a down/up pair at a time with a pause after it, because the new Notepad
    and other WinUI programs drop characters that arrive faster than every few milliseconds."""
    if not events:
        return
    if not IS_WINDOWS:
        raise InputError("computer use works only on Windows")
    chunks = [events[i:i + 2] for i in range(0, len(events), 2)] if pause > 0 else [events]
    for chunk in chunks:
        arr = (INPUT * len(chunk))(*chunk)
        if user32.SendInput(len(chunk), arr, ctypes.sizeof(INPUT)) != len(chunk):
            raise InputError(BLOCKED_HINT)
        if pause > 0:
            time.sleep(pause)


# --- screen ---

def set_dpi_aware():
    """Physical pixels everywhere (screen size, cursor, capture). Qt does this itself; for plain Python calls."""
    if not IS_WINDOWS:
        return
    try:
        user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        if user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):  # PER_MONITOR_AWARE_V2
            return
    except AttributeError:
        pass
    try:
        ctypes.WinDLL("shcore").SetProcessDpiAwareness(2)
    except (AttributeError, OSError):
        pass


def primary_monitor() -> tuple[int, int, int, int]:
    """(left, top, width, height) of the primary monitor in physical pixels (it always starts at 0, 0)."""
    return 0, 0, user32.GetSystemMetrics(0), user32.GetSystemMetrics(1)


def virtual_screen() -> tuple[int, int, int, int]:
    return (user32.GetSystemMetrics(76), user32.GetSystemMetrics(77),
            user32.GetSystemMetrics(78), user32.GetSystemMetrics(79))


def cursor_pos() -> tuple[int, int]:
    pt = wintypes.POINT()
    user32.GetCursorPos(ctypes.byref(pt))
    return pt.x, pt.y


def fix_open_target(app: str) -> str:
    """Names models give for the Settings app: "settings:" / "settings" / "settings:about" are no Windows scheme (it
    asks for an app from the Store); the scheme is ms-settings:."""
    low = app.strip().lower()
    if low in ("settings", "windows settings", "settings:", "ms-settings"):
        return "ms-settings:"
    if low.startswith("settings:"):
        return "ms-settings:" + app.strip()[len("settings:"):]
    return app


# --- integrity (UIPI) ---

# Windows drops injected input (mouse moves included) while the foreground window belongs to a process of a higher
# integrity level, and SendInput reports success all the same. So the host checks the level before sending.
ELEVATED_HINT = ("The active window \"{title}\" belongs to a program running as administrator: Windows blocks mouse "
                 "and keyboard input from this agent while it is in front, and nothing was done. Do not retry; tell "
                 "the user to finish this step themselves (or to close that window).")
MOVE_BLOCKED_HINT = ("The mouse did not move: Windows did not accept the input (a window of a program running as "
                     "administrator, a UAC prompt or a locked screen is in front). Nothing was clicked or typed. Do "
                     "not retry; tell the user.")


def _integrity_signatures():
    H = wintypes.HANDLE
    kernel32.OpenProcess.restype, kernel32.OpenProcess.argtypes = H, [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.CloseHandle.argtypes = [H]
    advapi32.OpenProcessToken.argtypes = [H, wintypes.DWORD, ctypes.POINTER(H)]
    advapi32.GetTokenInformation.argtypes = [H, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
                                             ctypes.POINTER(wintypes.DWORD)]
    advapi32.GetSidSubAuthorityCount.restype = ctypes.POINTER(ctypes.c_ubyte)
    advapi32.GetSidSubAuthorityCount.argtypes = [ctypes.c_void_p]
    advapi32.GetSidSubAuthority.restype = ctypes.POINTER(wintypes.DWORD)
    advapi32.GetSidSubAuthority.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]


if IS_WINDOWS:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    _integrity_signatures()


def process_integrity(pid: int) -> int | None:
    """The mandatory integrity RID of a process (0x2000 medium, 0x3000 high = elevated, 0x4000 system), None when it
    cannot be read."""
    if not IS_WINDOWS or not pid:
        return None
    proc = kernel32.OpenProcess(0x1000, False, int(pid))   # PROCESS_QUERY_LIMITED_INFORMATION
    if not proc:
        return None
    try:
        token = wintypes.HANDLE()
        if not advapi32.OpenProcessToken(proc, 0x0008, ctypes.byref(token)):   # TOKEN_QUERY
            return None
        try:
            size = wintypes.DWORD()
            advapi32.GetTokenInformation(token, 25, None, 0, ctypes.byref(size))   # TokenIntegrityLevel
            if not size.value:
                return None
            buf = ctypes.create_string_buffer(size.value)
            if not advapi32.GetTokenInformation(token, 25, buf, size, ctypes.byref(size)):
                return None
            sid = ctypes.cast(buf, ctypes.POINTER(ctypes.c_void_p))[0]   # TOKEN_MANDATORY_LABEL.Label.Sid
            count = advapi32.GetSidSubAuthorityCount(sid)[0]
            return int(advapi32.GetSidSubAuthority(sid, count - 1)[0]) if count else None
        finally:
            kernel32.CloseHandle(token)
    finally:
        kernel32.CloseHandle(proc)


def window_pid(hwnd) -> int:
    if not IS_WINDOWS or not hwnd:
        return 0
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return pid.value


def higher_than_own(level: int | None, own: int | None) -> bool:
    """True only when both levels are known and the window's is higher (an unknown level is not refused: the cursor
    check after a move still catches blocked input)."""
    return level is not None and own is not None and level > own


def foreground_elevated() -> bool:
    """Whether Windows will drop our input because the foreground window's process has a higher integrity level."""
    if not IS_WINDOWS:
        return False
    return higher_than_own(process_integrity(window_pid(user32.GetForegroundWindow())), process_integrity(os.getpid()))


def foreground_title() -> str:
    hwnd = user32.GetForegroundWindow()
    if not hwnd:
        return ""
    buf = ctypes.create_unicode_buffer(512)
    user32.GetWindowTextW(hwnd, buf, 512)
    return buf.value


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG), ("biHeight", wintypes.LONG),
                ("biPlanes", wintypes.WORD), ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
                ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", wintypes.LONG),
                ("biYPelsPerMeter", wintypes.LONG), ("biClrUsed", wintypes.DWORD), ("biClrImportant", wintypes.DWORD)]


class CURSORINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("flags", wintypes.DWORD), ("hCursor", wintypes.HANDLE),
                ("ptScreenPos", wintypes.POINT)]


class ICONINFO(ctypes.Structure):
    _fields_ = [("fIcon", wintypes.BOOL), ("xHotspot", wintypes.DWORD), ("yHotspot", wintypes.DWORD),
                ("hbmMask", wintypes.HBITMAP), ("hbmColor", wintypes.HBITMAP)]


_SIGNATURES_SET = False


def _signatures():
    """Handles are pointers: without argtypes/restype ctypes would cut them to 32 bits."""
    global _SIGNATURES_SET
    if _SIGNATURES_SET:
        return
    H = wintypes.HANDLE
    user32.GetDC.restype, user32.GetDC.argtypes = H, [wintypes.HWND]
    user32.ReleaseDC.argtypes = [wintypes.HWND, H]
    user32.GetCursorInfo.argtypes = [ctypes.POINTER(CURSORINFO)]
    user32.GetIconInfo.argtypes = [H, ctypes.POINTER(ICONINFO)]
    user32.DrawIconEx.argtypes = [H, ctypes.c_int, ctypes.c_int, H, ctypes.c_int, ctypes.c_int, wintypes.UINT, H,
                                  wintypes.UINT]
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    gdi32.CreateCompatibleDC.restype, gdi32.CreateCompatibleDC.argtypes = H, [H]
    gdi32.CreateCompatibleBitmap.restype = H
    gdi32.CreateCompatibleBitmap.argtypes = [H, ctypes.c_int, ctypes.c_int]
    gdi32.SelectObject.restype, gdi32.SelectObject.argtypes = H, [H, H]
    gdi32.BitBlt.argtypes = [H, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, H, ctypes.c_int, ctypes.c_int,
                             wintypes.DWORD]
    gdi32.GetDIBits.argtypes = [H, H, wintypes.UINT, wintypes.UINT, ctypes.c_void_p, ctypes.c_void_p, wintypes.UINT]
    gdi32.DeleteObject.argtypes = [H]
    gdi32.DeleteDC.argtypes = [H]
    _SIGNATURES_SET = True


if IS_WINDOWS:
    _signatures()


def _draw_cursor(mem, left: int, top: int):
    ci = CURSORINFO(cbSize=ctypes.sizeof(CURSORINFO))
    if not user32.GetCursorInfo(ctypes.byref(ci)) or not ci.flags & 1 or not ci.hCursor:  # CURSOR_SHOWING
        return
    info = ICONINFO()
    hx = hy = 0
    if user32.GetIconInfo(ci.hCursor, ctypes.byref(info)):
        hx, hy = info.xHotspot, info.yHotspot
        for bmp in (info.hbmMask, info.hbmColor):
            if bmp:
                gdi32.DeleteObject(bmp)
    user32.DrawIconEx(mem, ci.ptScreenPos.x - left - hx, ci.ptScreenPos.y - top - hy, ci.hCursor, 0, 0, 0, None,
                      0x0003)  # DI_NORMAL


def capture(rect: tuple[int, int, int, int], cursor: bool = True) -> bytes:
    """The screen area (left, top, width, height) as top-down BGRA bytes (width*height*4). Windows marked with
    WDA_EXCLUDEFROMCAPTURE (the agent banner) are not in it."""
    if not IS_WINDOWS:
        raise InputError("computer use works only on Windows")
    left, top, width, height = rect
    screen = user32.GetDC(None)
    if not screen:
        raise InputError("no access to the screen (GetDC failed)")
    mem = gdi32.CreateCompatibleDC(screen)
    bmp = gdi32.CreateCompatibleBitmap(screen, width, height)
    old = gdi32.SelectObject(mem, bmp)
    try:
        if not gdi32.BitBlt(mem, 0, 0, width, height, screen, left, top, 0x00CC0020 | 0x40000000):  # SRCCOPY|CAPTUREBLT
            raise InputError("could not capture the screen (the screen may be locked)")
        if cursor:
            _draw_cursor(mem, left, top)
        header = BITMAPINFOHEADER(biSize=ctypes.sizeof(BITMAPINFOHEADER), biWidth=width, biHeight=-height,
                                  biPlanes=1, biBitCount=32, biCompression=0)
        buf = ctypes.create_string_buffer(width * height * 4)
        gdi32.SelectObject(mem, old)
        if gdi32.GetDIBits(mem, bmp, 0, height, buf, ctypes.byref(header), 0) != height:
            raise InputError("could not read the captured screen")
        return buf.raw
    finally:
        gdi32.SelectObject(mem, old)
        gdi32.DeleteObject(bmp)
        gdi32.DeleteDC(mem)
        user32.ReleaseDC(None, screen)
