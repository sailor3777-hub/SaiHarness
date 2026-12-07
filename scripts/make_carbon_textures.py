"""Draws the textures of the Carbon theme: ui/carbon.png (a 2x2 twill carbon weave tile) and ui/brushed.png
(semi-transparent horizontal streaks laid over the aluminium button gradient).

Deterministic (fixed seed); run again only to change the look:
    .venv\\Scripts\\python scripts\\make_carbon_textures.py
"""
import math
import random
from pathlib import Path

from PySide6.QtGui import QColor, QGuiApplication, QImage

UI = Path(__file__).resolve().parents[1] / "ui"
CELL = 6        # one tow of the weave, px
CELLS = 4       # a 2x2 twill repeats every 4 cells in both directions


def carbon() -> QImage:
    size = CELL * CELLS
    img = QImage(size, size, QImage.Format_RGB32)
    for y in range(size):
        for x in range(size):
            cx, cy = x // CELL, y // CELL
            u, v = (x % CELL + 0.5) / CELL, (y % CELL + 0.5) / CELL
            horizontal = ((cx + cy) // 2) % 2 == 0
            # a tow is a rounded bundle: light along its middle, dark at its edges; the fiber direction adds a faint sheen
            across = v if horizontal else u
            along = u if horizontal else v
            shade = math.sin(math.pi * across) ** 0.8
            sheen = 0.08 * math.sin(math.pi * along)
            base = 11 if horizontal else 15
            level = base + 22 * shade + 30 * sheen * shade
            img.setPixelColor(x, y, QColor(int(level), int(level), int(level + 2)))
    return img


def brushed() -> QImage:
    rnd = random.Random(7)
    w, h = 256, 48
    img = QImage(w, h, QImage.Format_ARGB32)
    for y in range(h):
        row = rnd.uniform(-1, 1)
        drift = 0.0
        for x in range(w):
            drift = 0.92 * drift + 0.08 * rnd.uniform(-1, 1)   # long horizontal streaks, slowly changing
            value = 0.7 * row + 1.6 * drift
            alpha = min(40, int(abs(value) * 34))
            color = QColor(255, 255, 255, alpha) if value > 0 else QColor(0, 0, 0, alpha)
            img.setPixelColor(x, y, color)
    return img


if __name__ == "__main__":
    app = QGuiApplication([])
    carbon().save(str(UI / "carbon.png"))
    brushed().save(str(UI / "brushed.png"))
    print("written", UI / "carbon.png", UI / "brushed.png")
