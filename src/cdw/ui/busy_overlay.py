"""A window-local input shield and delayed activity indicator for foreground work."""

import weakref

from qtpy.compat import isalive
from qtpy.QtCore import QElapsedTimer, QEvent, QPointF, QRectF, Qt, QTimer, Signal
from qtpy.QtGui import QColor, QPainter, QPen
from qtpy.QtWidgets import QApplication, QWidget

from cdw.domain.contracts import RunState
from cdw.i18n import tr
from cdw.ui.controller import Operation
from cdw.ui.design.icons import IconName
from cdw.ui.design.spec import LayoutRole, TextRole
from cdw.ui.widgets import CdwButton, CdwCard, CdwLabel, CdwVBoxLayout, CdwWidget


_LABELS = {
    Operation.BOOT: tr("busy.boot"),
    Operation.RESTORE: tr("busy.restore"),
    Operation.COLLECT: tr("busy.collect"),
    Operation.BATCH: tr("busy.collect"),
    Operation.CONTEXT: tr("busy.context"),
    Operation.ATTACH_DATABASE: tr("dbfile.attaching"),
    Operation.REFRESH_DATABASE: tr("busy.context"),
    Operation.DETACH_DATABASE: tr("dbfile.detaching"),
    Operation.QUERY: tr("busy.query"),
    Operation.QUERY_COLUMNS: tr("schema.loading"),
    Operation.COPY: tr("busy.copy"),
    Operation.EXPORT: tr("busy.export"),
    Operation.SHEET: tr("sheet.working"),
    Operation.SAVE_DATABASE: tr("busy.archive"),
    Operation.SCHEMA_LOAD: tr("schema.loading"),
    Operation.SCHEMA_IMPORT: tr("schema.loading"),
    Operation.SCHEMA_SAVE: tr("schema.saving"),
    Operation.CHANGE: tr("busy.change"),
    Operation.EDIT_TABLES: tr("busy.change"),
    Operation.DELETE_PRESET: tr("busy.change"),
    Operation.TASK: tr("busy.task"),
    Operation.RELEASE_RESULT: tr("busy.release"),
}


class _Spinner(CdwWidget):
    TEXT_ROLE = TextRole.HEADING
    angle = 0
    percent: int | None = None

    def apply_style(self, style):
        super().apply_style(style)
        width = self.fontMetrics().horizontalAdvance("100%")
        size = max(style.metric("spinner_size"), width + 6 * style.metric("spinner_stroke"))
        self.setFixedSize(size, size)

    def paintEvent(self, event):
        style = self.theme.current
        stroke = style.metric("spinner_stroke")
        bounds = QRectF(self.rect()).adjusted(stroke, stroke, -stroke, -stroke)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setPen(QPen(QColor(style.colors["border"]), stroke))
        painter.drawEllipse(bounds)
        painter.setPen(QPen(QColor(style.colors["accent_text"]), stroke, Qt.SolidLine, Qt.RoundCap))
        span = 110 if self.percent is None else round(360 * self.percent / 100)
        painter.drawArc(bounds, -self.angle * 16, span * 16)
        if self.percent is not None:
            painter.setPen(QColor(style.colors["text"]))
            painter.drawText(self.rect(), Qt.AlignCenter, f"{self.percent}%")
        else:
            painter.setPen(Qt.NoPen)
            for i in range(3):
                color = "accent_text" if i == self.angle // 120 else "border"
                painter.setBrush(QColor(style.colors[color]))
                center = bounds.center() + QPointF((i - 1) * 2 * stroke, 0)
                painter.drawEllipse(center, stroke / 2, stroke / 2)
        painter.end()


class BusyOverlay(CdwWidget):
    cancel_requested = Signal()
    DELAY_MS = 180
    _POINTER = frozenset((QEvent.MouseButtonPress, QEvent.MouseButtonRelease, QEvent.MouseButtonDblClick,
                          QEvent.Wheel, QEvent.ContextMenu, QEvent.DragEnter, QEvent.Drop, QEvent.TouchBegin))
    _KEYS = frozenset((QEvent.ShortcutOverride, QEvent.KeyPress, QEvent.KeyRelease, QEvent.InputMethod))

    def __init__(self, host):
        super().__init__(host, theme=host.theme)
        self.hide()
        self.setFocusPolicy(Qt.StrongFocus)
        self._previous_focus = None
        self._clock = QElapsedTimer()
        self._delay = QTimer(self, singleShot=True, interval=self.DELAY_MS)
        self._delay.timeout.connect(self._reveal)
        self._frames = QTimer(self, interval=33)
        self._frames.timeout.connect(self._tick)

        layout = CdwVBoxLayout(self, role=LayoutRole.FLUSH, theme=self.theme)
        layout.setAlignment(Qt.AlignCenter)
        card = CdwCard(theme=self.theme)
        layout.addWidget(card, 0, Qt.AlignCenter)
        column = CdwVBoxLayout(card, role=LayoutRole.SECTION, theme=self.theme)
        self.spinner = _Spinner(theme=self.theme)
        column.addWidget(self.spinner, 0, Qt.AlignHCenter)
        self.status = CdwLabel(role=TextRole.SECTION_HEADING, theme=self.theme)
        self.hint = CdwLabel(tr("busy.wait"), role=TextRole.MUTED, theme=self.theme)
        labels = CdwVBoxLayout(role=LayoutRole.ROW, theme=self.theme)
        for label in (self.status, self.hint):
            label.setAlignment(Qt.AlignCenter)
            labels.addWidget(label)
        column.addLayout(labels)
        self.cancel_button = CdwButton(tr("common.cancel"), icon=IconName.STOP, theme=self.theme)
        self.cancel_button.setAutoDefault(False)
        self.cancel_button.clicked.connect(self.cancel_requested)
        column.addWidget(self.cancel_button, 0, Qt.AlignHCenter)

    def present(self, message, cancellable=False, *, percent=None):
        self.spinner.percent = percent
        self.spinner.setAccessibleName(f"{percent}%" if percent is not None else "")
        self.spinner.update()
        self.status.setText(message)
        self.setAccessibleName(message)
        self.cancel_button.setVisible(cancellable)
        self.cancel_button.setEnabled(cancellable)
        if not self._clock.isValid():
            focus = self.parentWidget().focusWidget()
            self._previous_focus = weakref.ref(focus) if focus else None
            self._clock.start()
            QApplication.instance().installEventFilter(self)
            self._delay.start()

    def _reveal(self):
        host = self.parentWidget()
        self.setGeometry(host.contentsRect())
        self._tick()
        self.show()
        self.raise_()
        self.setFocus()
        self._frames.start()

    def _tick(self):
        ms = self._clock.elapsed()
        self.spinner.angle = (ms % 900) * 360 // 900
        self.spinner.update()

    def finish(self):
        if not self._clock.isValid():
            return
        QApplication.instance().removeEventFilter(self)
        self._delay.stop()
        self._frames.stop()
        self._clock.invalidate()
        focus = self._previous_focus() if self._previous_focus else None
        self._previous_focus = None
        if focus is not None and isalive(focus) and focus.isVisible() and focus.isEnabled():
            focus.setFocus()
        self.hide()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor(self.theme.current.colors["scrim"]))
        painter.end()

    def eventFilter(self, watched, event):
        kind = event.type()
        if kind in (QEvent.Resize, QEvent.ContentsRectChange) and watched is self.parentWidget():
            self.setGeometry(watched.contentsRect())
        if kind not in self._KEYS and kind not in self._POINTER:
            return False
        host = self.parentWidget()
        if not isinstance(watched, QWidget) or watched.window() is not host:
            return False
        if kind in self._POINTER:
            # Keep window controls and resize handles usable even for long commands.
            chrome = getattr(host, "window_chrome", None)
            if chrome and (watched is chrome.titlebar or chrome.titlebar.isAncestorOf(watched)):
                return False
            return watched not in (host, self) and not self.isAncestorOf(watched)
        if kind == QEvent.ShortcutOverride:
            event.accept()
        elif kind == QEvent.KeyPress and not event.isAutoRepeat() and self.cancel_button.isEnabled():
            if event.key() == Qt.Key_Escape:
                self.cancel_button.click()
            elif self.isVisible() and event.key() in (Qt.Key_Tab, Qt.Key_Backtab):
                self.cancel_button.setFocus()
            elif self.cancel_button.hasFocus() and event.key() in (Qt.Key_Space, Qt.Key_Enter, Qt.Key_Return):
                self.cancel_button.click()
        return True


class ExecutionOverlay(BusyOverlay):
    """Show controller operations and manual server changes, never scheduled jobs."""

    # Each stage begins after one more step: registration, command, parsing, write.
    _COLLECTION_PERCENT = {RunState.RUNNING: 25, RunState.PARSING: 50, RunState.SAVING: 75}
    _server_message = ""

    def __init__(self, host, controller):
        super().__init__(host)
        self.controller = controller
        self.cancel_requested.connect(controller.cancel)
        controller.state_changed.connect(self._refresh)

    def server_changed(self, message):
        self._server_message = message
        self._refresh()

    def _refresh(self):
        state = self.controller.state
        if not state.busy:
            if self._server_message:
                self.present(self._server_message)
            else:
                self.finish()
            return
        message = _LABELS[state.operation]
        if state.stage == RunState.SAVING:
            message = tr("run.saving")
        elif state.cancellation_requested:
            message = tr("busy.cancel")
        elif state.stage == RunState.PARSING:
            message = tr("busy.parse")
        percent = None if state.cancellation_requested else state.percent
        if percent is not None and state.message:
            message = state.message
        elif state.operation == Operation.COLLECT and not state.cancellation_requested:
            percent = self._COLLECTION_PERCENT.get(state.stage)
        self.present(message, state.can_cancel, percent=percent)
