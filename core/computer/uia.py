"""UI Automation through raw ctypes COM (no comtypes, no Qt): the interactive elements of the foreground window and
the taskbar, so that the model can click "[12] Button 7" by number instead of aiming at pixels.

Only a few methods of four interfaces are needed. Their vtable slots were read from the type library of
UIAutomationCore.dll (pythoncom.LoadTypeLib(...).GetTypeInfo(i).GetFuncDesc(f).oVft // 8) and are fixed by the COM
ABI. All the properties are fetched in one cross-process call (FindAllBuildCache with a cache request); the call runs
in its own MTA thread with a timeout, because a hung program can block UI Automation for a long time.
"""
import ctypes
import threading
from ctypes import wintypes

from core.computer import win

HRESULT = ctypes.c_long

# IUIAutomation
UIA_GET_CONTROL_VIEW_CONDITION, UIA_ELEMENT_FROM_HANDLE, UIA_CREATE_CACHE_REQUEST = 18, 6, 20
# IUIAutomationElement
EL_FIND_ALL_BUILD_CACHE = 8
EL_GET_CACHED_PROPERTY_VALUE = 12
EL_CACHED_CONTROL_TYPE, EL_CACHED_NAME, EL_CACHED_IS_ENABLED = 53, 55, 60
EL_CACHED_AUTOMATION_ID, EL_CACHED_IS_OFFSCREEN, EL_CACHED_BOUNDING_RECT = 61, 70, 75
# IUIAutomationCacheRequest
CR_ADD_PROPERTY, CR_PUT_TREE_FILTER, CR_PUT_ELEMENT_MODE = 3, 9, 11
# IUIAutomationElementArray
ARR_GET_LENGTH, ARR_GET_ELEMENT = 3, 4

TREESCOPE_DESCENDANTS = 4
ELEMENT_MODE_NONE = 0
PROP_BOUNDING_RECT, PROP_CONTROL_TYPE, PROP_NAME = 30001, 30003, 30005
PROP_IS_ENABLED, PROP_AUTOMATION_ID, PROP_IS_OFFSCREEN = 30010, 30011, 30022
PROP_VALUE = 30045            # ValuePattern.Value: the text in a field (what the model typed there)
VALUE_TYPES = ("edit", "combobox", "spinner")
VT_BSTR = 8

CONTROL_TYPES = {
    50000: "button", 50002: "checkbox", 50003: "combobox", 50004: "edit", 50005: "link", 50007: "list item",
    50011: "menu item", 50013: "radio", 50015: "slider", 50016: "spinner", 50019: "tab", 50024: "tree item",
    50029: "data item", 50030: "document", 50031: "split button", 50035: "header item",
}
TEXT_TYPE = 50020
ROW_TYPES = ("list item", "data item", "tree item")
MAX_ELEMENTS = 150      # numbered elements of the foreground window
MAX_TASKBAR = 40
MAX_TEXTS = 40
TIMEOUT = 6.0


class GUID(ctypes.Structure):
    _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD), ("Data3", wintypes.WORD),
                ("Data4", ctypes.c_ubyte * 8)]

    def __init__(self, text: str):
        super().__init__()
        ctypes.oledll.ole32.CLSIDFromString(text, ctypes.byref(self))


CLSID_CUIAutomation = "{FF48DBA4-60EF-4201-AA87-54103EEF594E}"
IID_IUIAutomation = "{30CBE57D-D9D0-452A-AB13-7AC5AC4825EE}"


def _call(obj, index: int, *args, argtypes=()):
    """Calls method #index of a COM object (obj is the interface pointer as an int / c_void_p)."""
    vtable = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))[0]
    fn = ctypes.WINFUNCTYPE(HRESULT, ctypes.c_void_p, *argtypes)(vtable[index])
    hr = fn(obj, *args)
    if hr < 0:
        raise OSError(f"UI Automation call {index} failed: 0x{hr & 0xFFFFFFFF:08X}")


def _release(obj):
    if obj:
        vtable = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))[0]
        ctypes.WINFUNCTYPE(wintypes.ULONG, ctypes.c_void_p)(vtable[2])(obj)


def _out_ptr(obj, index: int, *args, argtypes=()) -> ctypes.c_void_p:
    out = ctypes.c_void_p()
    _call(obj, index, *args, ctypes.byref(out), argtypes=(*argtypes, ctypes.POINTER(ctypes.c_void_p)))
    return out


def _element(el) -> dict | None:
    ctype, enabled, offscreen = ctypes.c_int(), wintypes.BOOL(), wintypes.BOOL()
    rect = wintypes.RECT()
    _call(el, EL_CACHED_CONTROL_TYPE, ctypes.byref(ctype), argtypes=(ctypes.POINTER(ctypes.c_int),))
    if ctype.value not in CONTROL_TYPES and ctype.value != TEXT_TYPE:
        return None
    _call(el, EL_CACHED_IS_OFFSCREEN, ctypes.byref(offscreen), argtypes=(ctypes.POINTER(wintypes.BOOL),))
    _call(el, EL_CACHED_BOUNDING_RECT, ctypes.byref(rect), argtypes=(ctypes.POINTER(wintypes.RECT),))
    if offscreen.value or rect.right - rect.left < 3 or rect.bottom - rect.top < 3:
        return None
    _call(el, EL_CACHED_IS_ENABLED, ctypes.byref(enabled), argtypes=(ctypes.POINTER(wintypes.BOOL),))
    texts = []
    for index in (EL_CACHED_NAME, EL_CACHED_AUTOMATION_ID):
        bstr = ctypes.c_void_p()
        _call(el, index, ctypes.byref(bstr), argtypes=(ctypes.POINTER(ctypes.c_void_p),))
        texts.append(ctypes.wstring_at(bstr.value) if bstr.value else "")
        if bstr.value:
            ctypes.windll.oleaut32.SysFreeString(bstr)
    kind = CONTROL_TYPES.get(ctype.value, "text")
    item = {"type": kind, "name": texts[0], "id": texts[1], "enabled": bool(enabled.value),
            "rect": [rect.left, rect.top, rect.right, rect.bottom]}
    if kind in VALUE_TYPES:
        variant = (ctypes.c_ubyte * 24)()   # VARIANT on x64: vt + reserved (8 bytes), then the value
        try:
            _call(el, EL_GET_CACHED_PROPERTY_VALUE, PROP_VALUE, ctypes.byref(variant),
                  argtypes=(ctypes.c_int, ctypes.c_void_p))
            if int.from_bytes(bytes(variant[0:2]), "little") == VT_BSTR:
                ptr = ctypes.c_void_p.from_buffer(variant, 8).value
                item["value"] = ctypes.wstring_at(ptr) if ptr else ""
        except OSError:
            pass
        finally:
            ctypes.windll.oleaut32.VariantClear(ctypes.byref(variant))
    return item


def _collect(hwnds: list[int]) -> list[list[dict]]:
    """The elements under each window (control view, descendants), in tree order."""
    ole32 = ctypes.oledll.ole32
    ole32.CoInitializeEx(None, 0)  # COINIT_MULTITHREADED
    auto = cache = cond = None
    try:
        auto = ctypes.c_void_p()
        ole32.CoCreateInstance(ctypes.byref(GUID(CLSID_CUIAutomation)), None, 1,  # CLSCTX_INPROC_SERVER
                               ctypes.byref(GUID(IID_IUIAutomation)), ctypes.byref(auto))
        cache = _out_ptr(auto, UIA_CREATE_CACHE_REQUEST)
        for prop in (PROP_BOUNDING_RECT, PROP_CONTROL_TYPE, PROP_NAME, PROP_IS_ENABLED, PROP_AUTOMATION_ID,
                     PROP_IS_OFFSCREEN, PROP_VALUE):
            _call(cache, CR_ADD_PROPERTY, prop, argtypes=(ctypes.c_int,))
        cond = _out_ptr(auto, UIA_GET_CONTROL_VIEW_CONDITION)
        _call(cache, CR_PUT_TREE_FILTER, cond, argtypes=(ctypes.c_void_p,))
        _call(cache, CR_PUT_ELEMENT_MODE, ELEMENT_MODE_NONE, argtypes=(ctypes.c_int,))
        result = []
        for hwnd in hwnds:
            found = []
            root = arr = None
            try:
                root = _out_ptr(auto, UIA_ELEMENT_FROM_HANDLE, ctypes.c_void_p(hwnd), argtypes=(ctypes.c_void_p,))
                arr = _out_ptr(root, EL_FIND_ALL_BUILD_CACHE, TREESCOPE_DESCENDANTS, cond, cache,
                               argtypes=(ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p))
                if arr:
                    length = ctypes.c_int()
                    _call(arr, ARR_GET_LENGTH, ctypes.byref(length), argtypes=(ctypes.POINTER(ctypes.c_int),))
                    for i in range(min(length.value, 3000)):
                        el = _out_ptr(arr, ARR_GET_ELEMENT, i, argtypes=(ctypes.c_int,))
                        try:
                            item = _element(el)
                        except OSError:
                            item = None
                        finally:
                            _release(el)
                        if item:
                            found.append(item)
            except OSError:
                pass   # a window that closed meanwhile or does not support UI Automation
            finally:
                _release(arr)
                _release(root)
            result.append(found)
        return result
    finally:
        _release(cond)
        _release(cache)
        _release(auto)
        ole32.CoUninitialize()


def taskbar_hwnd() -> int:
    return win.user32.FindWindowW("Shell_TrayWnd", None) or 0


def elements(hwnd: int, monitor: tuple[int, int, int, int], timeout: float = TIMEOUT) -> dict:
    """{"elements": [...numbered...], "texts": [...], "error": ""} for the foreground window hwnd and the taskbar.
    Numbered elements are those inside the primary monitor; refs start at 1."""
    roots = [h for h in (hwnd, taskbar_hwnd()) if h]
    box: dict = {}

    def run():
        try:
            box["r"] = _collect(roots)
        except OSError as e:
            box["e"] = str(e)
    t = threading.Thread(target=run, daemon=True, name="uia")
    t.start()
    t.join(timeout)
    if "r" not in box:
        return {"elements": [], "texts": [], "error": box.get("e") or f"UI Automation did not answer in {timeout:g} s"}
    return number(box["r"], monitor, taskbar=len(roots) > 1 and roots[-1] != hwnd)


def number(groups: list[list[dict]], monitor: tuple[int, int, int, int], taskbar: bool = False) -> dict:
    """Pure: filters and numbers what _collect found (tested offline). The last group is the taskbar when taskbar."""
    left, top, width, height = monitor
    out, texts, seen = [], [], set()
    for gi, group in enumerate(groups):
        is_taskbar = taskbar and gi == len(groups) - 1
        limit = MAX_TASKBAR if is_taskbar else MAX_ELEMENTS
        count = 0
        rows = []   # list / data / tree items: the cells inside them (Name, Date, Size in File Explorer) are noise
        for e in group:
            l, t, r, b = e["rect"]
            cx, cy = (l + r) // 2, (t + b) // 2
            if not (left <= cx < left + width and top <= cy < top + height):
                continue
            if e["type"] in ROW_TYPES:
                rows.append(e["rect"])
            elif e["type"] in ("edit", "text") and any(rl <= cx < rr and rt <= cy < rb for rl, rt, rr, rb in rows[-50:]):
                continue
            if e["type"] == "text":
                name = " ".join((e.get("name") or "").split())
                if name and name not in texts and len(texts) < MAX_TEXTS and not is_taskbar:
                    texts.append(name)
                continue
            if not e.get("enabled", True) or (l, t, r, b, e["name"]) in seen or count >= limit:
                continue
            seen.add((l, t, r, b, e["name"]))
            count += 1
            out.append({**e, "ref": len(out) + 1, "taskbar": is_taskbar})
    return {"elements": out, "texts": texts, "error": ""}
