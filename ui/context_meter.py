"""A vertical segmented meter of how full the model's context is (like an LED level meter).

It stands between the chat history and the panel divider and fills from the bottom up: the lower segments are green,
the upper ones turn yellow and then red, so the color of the top lit segment tells how close the request is to the limit.
"""
from PySide6.QtCore import QRectF, QSize, Qt
from PySide6.QtGui import QColor, QPainter
from PySide6.QtWidgets import QSizePolicy, QWidget

from ui import themes

METER_WIDTH = 10   # width of the meter in pixels
SEGMENT_HEIGHT = 5
SEGMENT_GAP = 2
MIN_SEGMENTS = 8
GREEN = "#3ccf4e"  # the start of the scale (the theme gives yellow = warn, red = over)
YELLOW_AT = 0.6    # share of the scale where the color reaches yellow
OFF_ALPHA = 38     # opacity of an unlit segment (0..255)


def _fmt(n: int) -> str:
    return f"{n:,}".replace(",", " ")


def _mix(a: QColor, b: QColor, t: float) -> QColor:
    return QColor(round(a.red() + (b.red() - a.red()) * t),
                  round(a.green() + (b.green() - a.green()) * t),
                  round(a.blue() + (b.blue() - a.blue()) * t))


def segment_color(position: float) -> QColor:
    """Color of a segment by its place on the scale (0 = bottom, 1 = top): green → yellow → red."""
    th = themes.current()
    green, yellow, red = QColor(GREEN), QColor(th.warn), QColor(th.over)
    if position <= YELLOW_AT:
        return _mix(green, yellow, position / YELLOW_AT)
    return _mix(yellow, red, (position - YELLOW_AT) / (1 - YELLOW_AT))


def lit_count(tokens: int, limit: int | None, segments: int) -> int:
    """How many segments are lit: any use lights at least one, a full or overflowing context lights all."""
    if not limit or limit <= 0 or tokens <= 0 or segments <= 0:
        return 0
    return max(1, min(segments, round(segments * tokens / limit)))


class ContextMeter(QWidget):
    def __init__(self):
        super().__init__()
        self.tokens = 0
        self.limit: int | None = None
        self.setFixedWidth(METER_WIDTH)
        self.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Expanding)
        self._update_tooltip()
        themes.bus.changed.connect(self.update)

    def sizeHint(self):
        return QSize(METER_WIDTH, 100)

    def set_usage(self, tokens: int, limit: int | None):
        """tokens = estimate of the whole request, limit = the loaded model's context (None if unknown)."""
        limit = limit or None
        if (tokens, limit) == (self.tokens, self.limit):
            return
        self.tokens, self.limit = tokens, limit
        self._update_tooltip()
        self.update()

    def share(self) -> float | None:
        return self.tokens / self.limit if self.limit else None

    def segments(self) -> int:
        return max(MIN_SEGMENTS, (self.height() + SEGMENT_GAP) // (SEGMENT_HEIGHT + SEGMENT_GAP))

    def _update_tooltip(self):
        if self.limit:
            self.setToolTip(f"Context: ≈{_fmt(self.tokens)} of {_fmt(self.limit)} tok. "
                            f"({round(100 * self.tokens / self.limit)}%)")
        else:
            self.setToolTip(f"Context: ≈{_fmt(self.tokens)} tok., the model's limit is unknown")

    def paintEvent(self, _e):
        n = self.segments()
        step = (self.height() + SEGMENT_GAP) / n  # the segments fill the whole height evenly
        lit = lit_count(self.tokens, self.limit, n)
        p = QPainter(self)
        p.setPen(Qt.NoPen)
        for i in range(n):  # i = 0 is the bottom segment
            color = segment_color(i / (n - 1) if n > 1 else 0.0)
            if i >= lit:
                color.setAlpha(OFF_ALPHA)
            p.setBrush(color)
            top = self.height() - (i + 1) * step + SEGMENT_GAP
            p.drawRect(QRectF(1, top, self.width() - 2, step - SEGMENT_GAP))
        p.end()
