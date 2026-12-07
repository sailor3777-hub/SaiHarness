"""A short blue flash of a pressed button (the Carbon theme).

QSS :pressed lasts only while the mouse button is held, so a quick click is barely visible. An application-wide
event filter marks a pressed QPushButton/QToolButton with the dynamic property flash=true (the QSS colors its text
and frame blue) and adds a blue glow (QGraphicsDropShadowEffect without offset); after release the glow is held for
HOLD_MS and fades out over FADE_MS, then the property is cleared. Works only while enabled() is true (the active
theme has press_flash), so other themes are not touched.
"""
from PySide6.QtCore import QEvent, QObject, Qt, QTimer, QVariantAnimation
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QGraphicsDropShadowEffect, QPushButton, QToolButton

PROPERTY = "flash"
EFFECT_NAME = "pressFlash"
GLOW = QColor("#2ab0ff")
GLOW_RADIUS = 18
HOLD_MS = 140
FADE_MS = 280

_filter = None


def _repolish(button) -> None:
    style = button.style()
    style.unpolish(button)
    style.polish(button)
    button.update()


def _effect(button):
    fx = button.graphicsEffect()
    return fx if fx is not None and fx.objectName() == EFFECT_NAME else None


def light(button) -> None:
    """Lights the button up (on press); a running fade is stopped. The fade is scheduled right away and waits while
    the button is held: a release can go elsewhere (a popup menu opened on press takes it)."""
    if not button.property(PROPERTY):
        button.setProperty(PROPERTY, True)
        _repolish(button)
    fx = _effect(button)
    if fx is None:
        if button.graphicsEffect() is not None:   # someone else's effect: only the colors
            return
        fx = QGraphicsDropShadowEffect(button)
        fx.setObjectName(EFFECT_NAME)
        fx.setOffset(0, 0)
        fx.setBlurRadius(GLOW_RADIUS)
        button.setGraphicsEffect(fx)
    anim = fx.findChild(QVariantAnimation)
    if anim is not None:
        anim.stop()
        anim.setParent(None)   # out of findChild at once: fade() takes a child animation for a running fade
        anim.deleteLater()
    fx.setColor(GLOW)
    release(button)


def clear(button) -> None:
    """Back to the normal look at once."""
    if _effect(button) is not None:
        button.setGraphicsEffect(None)
    if button.property(PROPERTY):
        button.setProperty(PROPERTY, False)
        _repolish(button)


def fade(button) -> None:
    """Fades the glow out and then clears the flash; while the button is held it checks again later."""
    if button.isDown():
        release(button)
        return
    fx = _effect(button)
    if fx is None:
        clear(button)
        return
    if fx.findChild(QVariantAnimation) is not None:   # already fading
        return
    anim = QVariantAnimation(fx)
    anim.setStartValue(GLOW.alpha())
    anim.setEndValue(0)
    anim.setDuration(FADE_MS)

    def step(alpha):
        color = QColor(GLOW)
        color.setAlpha(int(alpha))
        fx.setColor(color)

    anim.valueChanged.connect(step)
    # not straight from finished: clear() deletes the effect, the animation's parent, while it emits the signal
    anim.finished.connect(lambda: QTimer.singleShot(0, button, lambda: clear(button)))
    anim.start()


def release(button) -> None:
    QTimer.singleShot(HOLD_MS, button, lambda: fade(button))


class PressFlash(QObject):
    def __init__(self, enabled, parent=None):
        super().__init__(parent)
        self.enabled = enabled

    def eventFilter(self, obj, event):
        t = event.type()
        if t in (QEvent.MouseButtonPress, QEvent.MouseButtonDblClick, QEvent.MouseButtonRelease,
                 QEvent.KeyPress, QEvent.KeyRelease) and isinstance(obj, (QPushButton, QToolButton)):
            if t in (QEvent.KeyPress, QEvent.KeyRelease) and (event.key() != Qt.Key_Space or event.isAutoRepeat()):
                return False
            if t in (QEvent.MouseButtonPress, QEvent.MouseButtonDblClick, QEvent.KeyPress):
                if obj.isEnabled() and self.enabled() and (t == QEvent.KeyPress or event.button() == Qt.LeftButton):
                    light(obj)
            elif obj.property(PROPERTY):
                release(obj)
        return False


def install(app, enabled) -> PressFlash:
    """Installs the filter once per application; enabled() says whether the active theme wants the flash."""
    global _filter
    if _filter is None or _filter.parent() is not app:
        _filter = PressFlash(enabled, app)
        app.installEventFilter(_filter)
    else:
        _filter.enabled = enabled
    return _filter
