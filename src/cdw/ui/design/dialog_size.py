"""Content-driven sizing shared by CDW dialogs and themed Qt pickers."""

from qtpy.QtCore import QEvent, QObject, QSize, Qt, QTimer
from qtpy.QtWidgets import QLayout


class DialogSizer(QObject):
    SCREEN_SHARE = 0.85

    def __init__(self, dialog, role):
        super().__init__(dialog)
        self.role = role
        self.manual = False
        self._fitting = False
        self._shown = False
        self._timer = QTimer(self, singleShot=True)
        self._timer.timeout.connect(self.fit)
        dialog.installEventFilter(self)
        dialog.theme.changed.connect(self.schedule)

    def schedule(self, *_):
        if self._shown and not self.manual and not self._timer.isActive():
            self._timer.start(0)

    def eventFilter(self, dialog, event):
        kind = event.type()
        if kind == QEvent.Show:
            self._shown = True
            self.fit(initial=True)
            self.schedule()
        elif kind == QEvent.Hide:
            self._shown = False
            self._timer.stop()
        elif kind == QEvent.LayoutRequest:
            self.schedule()
        elif kind == QEvent.Resize and self._shown and not self._fitting and event.oldSize().isValid():
            # A layout may have to grow to its minimum before the next layout pass.
            if event.size() != event.oldSize().expandedTo(dialog.minimumSize()):
                self.manual = True
        return False

    def preferred_size(self, available):
        dialog = self.parent()
        limit = QSize(round(available.width() * self.SCREEN_SHARE),
                      round(available.height() * self.SCREEN_SHARE))
        width = min(limit.width(), dialog.theme.current.metric(self.role.value))
        layout = dialog.layout()
        height = dialog.sizeHint().height()
        if layout and layout.hasHeightForWidth():
            height = layout.totalHeightForWidth(width)
        return QSize(width, min(limit.height(), max(height, dialog.minimumSizeHint().height())))

    def fit(self, *, initial=False):
        dialog = self.parent()
        if self.manual or self._fitting or not self._shown or dialog.isMaximized() or dialog.isFullScreen():
            return
        self._fitting = True
        try:
            available = dialog.screen().availableGeometry()
            layout = dialog.layout()
            if layout:
                # QColorDialog normally locks its native size.
                if layout.sizeConstraint() == QLayout.SetFixedSize:
                    layout.setSizeConstraint(QLayout.SetDefaultConstraint)
                    dialog.setMinimumSize(0, 0)
                    dialog.setMaximumSize(16777215, 16777215)
                layout.activate()
            size = self.preferred_size(available)
            if not size.isValid():
                return
            rect = dialog.geometry()
            rect.setSize(size.expandedTo(dialog.minimumSize()).boundedTo(dialog.maximumSize()))
            if initial and not dialog.testAttribute(Qt.WA_Moved):
                parent = dialog.parentWidget()
                anchor = parent.window().frameGeometry() if parent and parent.isVisible() else available
                rect.moveCenter(anchor.center())
            rect.moveLeft(max(available.left(), min(rect.left(), available.right() - rect.width() + 1)))
            rect.moveTop(max(available.top(), min(rect.top(), available.bottom() - rect.height() + 1)))
            if rect != dialog.geometry():
                dialog.setGeometry(rect)
        finally:
            self._fitting = False
