"""Horizontal wheel routing for scrollable content and embedded controls."""

from qtpy.QtCore import Qt
from qtpy.QtWidgets import QAbstractItemView, QAbstractScrollArea, QApplication, QWidget


def horizontal_wheel(target, event):
    if not isinstance(target, QWidget) or event.modifiers() not in (Qt.NoModifier, Qt.ShiftModifier):
        return False
    pixels = event.pixelDelta()
    delta = event.angleDelta() if pixels.isNull() else pixels
    amount = delta.x()
    if not amount and event.modifiers() == Qt.ShiftModifier:
        amount = delta.y()
    if not amount or abs(amount) < abs(delta.y()):
        return False

    # A combo box or spin box in a cell can otherwise consume the wheel before the viewport.
    while target is not None:
        if isinstance(target, QAbstractScrollArea):
            bar = target.horizontalScrollBar()
            if bar.isVisible() and bar.isEnabled() and bar.maximum() > bar.minimum():
                if (isinstance(target, QAbstractItemView)
                        and target.horizontalScrollMode() == QAbstractItemView.ScrollPerItem):
                    distance = 1
                elif not pixels.isNull():
                    distance = abs(amount)
                else:
                    # A wheel notch is 120 angle units. Bound jumps for very wide columns.
                    lines = max(1, QApplication.wheelScrollLines())
                    distance = max(1, round(abs(amount) * lines * target.fontMetrics().lineSpacing() / 120))
                bar.setValue(bar.value() + (distance if amount < 0 else -distance))
                event.accept()
                return True
        if target.isWindow():
            break
        target = target.parentWidget()
    return False
