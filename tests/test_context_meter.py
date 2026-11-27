"""The context meter next to the chat history: segments fill from the bottom, green at the bottom, red at the top,
and it follows the "Whole request" estimate of the Files panel."""
import pathlib
import sys
import tempfile

from core import db

tmp = pathlib.Path(tempfile.mkdtemp())
db.DB_PATH = pathlib.Path(sys.argv[1]) if len(sys.argv) > 1 else tmp / "t.db"

from PySide6.QtCore import QPoint  # noqa: E402
from PySide6.QtGui import QColor, QImage, QRegion  # noqa: E402
from PySide6.QtWidgets import QApplication, QWidget  # noqa: E402

app = QApplication([])

from ui import themes  # noqa: E402
from ui.context_meter import ContextMeter, lit_count, segment_color  # noqa: E402
from ui.main_window import MainWindow  # noqa: E402

ok_all = True


def check(name, cond, extra=""):
    global ok_all
    ok_all &= bool(cond)
    print(("OK   " if cond else "FAIL ") + name + (f"  [{extra}]" if extra and not cond else ""))


# --- pure parts ---
check("no limit lights nothing", lit_count(500, None, 20) == 0)
check("empty request lights nothing", lit_count(0, 1000, 20) == 0)
check("a little use lights one segment", lit_count(1, 100000, 20) == 1)
check("half lights half", lit_count(500, 1000, 20) == 10)
check("overflow lights all", lit_count(5000, 1000, 20) == 20)
bottom, top = segment_color(0.0), segment_color(1.0)
check("bottom is green", bottom.green() > 150 and bottom.red() < 100, bottom.name())
check("top is the theme's red", top == QColor(themes.current().over), top.name())

# --- painting ---
meter = ContextMeter()
meter.resize(10, 200)
meter.set_usage(250, 1000)
img = QImage(meter.size(), QImage.Format_ARGB32)
img.fill(0)
meter.render(img, QPoint(), QRegion(), QWidget.RenderFlag(0))  # no background: unlit segments stay translucent
low = img.pixelColor(5, 197)   # inside the bottom segment
high = img.pixelColor(5, 3)    # inside the top segment
check("bottom segment lit", low.alpha() == 255, str(low.getRgb()))
check("top segment unlit", high.alpha() < 100, str(high.getRgb()))
check("tooltip shows the share", "25%" in meter.toolTip(), meter.toolTip())
meter.set_usage(250, None)
check("unknown limit in the tooltip", "unknown" in meter.toolTip(), meter.toolTip())

# --- wiring in the window ---
w = MainWindow()
cv = w.chat_view
check("meter sits right of the history", cv.meter.parent() is cv and cv.meter.isVisibleTo(cv))
w.files_panel.set_limit((8000, True, 32000))
w.files_panel.set_extra_tokens(2000)
check("meter follows the Files panel estimate", (cv.meter.tokens, cv.meter.limit) == (2000, 8000),
      f"{cv.meter.tokens}, {cv.meter.limit}")
w.files_panel.set_limit(None)
check("meter drops the limit when unknown", cv.meter.limit is None)
w.close()

print("ALL OK" if ok_all else "SOME FAILED")
