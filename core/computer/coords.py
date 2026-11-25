"""Screenshot coordinates <-> screen pixels (no Qt, no Windows calls: pure arithmetic, tested offline).

The model sees the primary monitor scaled down to at most MAX_SHOT_WIDTH pixels wide and answers with a point on
that picture. MODE says how it writes the point: "pixels" of the screenshot, or "norm1000" (0..1000 on both axes,
as Qwen-VL models are trained to answer). SAI_COMPUTER_COORDS overrides it (tests, trying another model).
"""
import os

MAX_SHOT_WIDTH = 1280
MODES = ("pixels", "norm1000")
DEFAULT_MODE = "norm1000"   # Qwen3.x-VL answered 0..1000 in a probe (2026-11-25); pixels for other models


def mode() -> str:
    m = (os.environ.get("SAI_COMPUTER_COORDS") or DEFAULT_MODE).strip().lower()
    return m if m in MODES else DEFAULT_MODE


def shot_size(width: int, height: int, max_width: int = MAX_SHOT_WIDTH) -> tuple[int, int]:
    """The screenshot size for a monitor of width × height physical pixels (never enlarged)."""
    if width <= max_width:
        return width, height
    return max_width, max(1, round(height * max_width / width))


def to_screen(x: float, y: float, monitor: tuple[int, int, int, int], m: str | None = None) -> tuple[int, int]:
    """A point the model gave -> physical screen pixel. monitor = (left, top, width, height) in physical pixels.
    Raises ValueError with a text for the model when the point is outside the screenshot."""
    left, top, width, height = monitor
    m = m or mode()
    if m == "norm1000":
        sw, sh = 1000, 1000
    else:
        sw, sh = shot_size(width, height)
    x, y = float(x), float(y)
    if not (0 <= x <= sw and 0 <= y <= sh):
        raise ValueError(f"the point ({x:g}, {y:g}) is outside the screenshot (0..{sw} × 0..{sh})")
    px = left + min(width - 1, int(x * width / sw))
    py = top + min(height - 1, int(y * height / sh))
    return px, py


def from_screen(px: int, py: int, monitor: tuple[int, int, int, int], m: str | None = None) -> tuple[int, int] | None:
    """A physical screen pixel -> the model's coordinates (None when it is off the primary monitor)."""
    left, top, width, height = monitor
    if not (left <= px < left + width and top <= py < top + height):
        return None
    m = m or mode()
    sw, sh = (1000, 1000) if m == "norm1000" else shot_size(width, height)
    return round((px - left) * sw / width), round((py - top) * sh / height)


def describe(width: int, height: int, m: str | None = None) -> str:
    """How the model should give coordinates, for the screenshot answer."""
    m = m or mode()
    if m == "norm1000":
        return "x and y are on a 0–1000 scale of the screenshot (0,0 = top left, 1000,1000 = bottom right)"
    sw, sh = shot_size(width, height)
    return f"x and y are pixels of this {sw}×{sh} screenshot (0,0 = top left)"
