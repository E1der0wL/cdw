"""Keep SQL toolbar actions current without parsing long drafts on each keystroke."""
from functools import partial

from qtpy.QtCore import QObject, QTimer, Signal

from cdw.ui.background import LatestRequest


class SqlReadiness(QObject):
    changed = Signal()
    IMMEDIATE_LIMIT = 1024

    def __init__(self, parent, analyze):
        super().__init__(parent)
        self._analyze = analyze
        self._text = ""
        self._result = (False, None)
        self._request = LatestRequest(self)
        self._request.completed.connect(self._completed)
        self._timer = QTimer(self, singleShot=True, interval=160)
        self._timer.timeout.connect(self._start)

    def check(self, text):
        # Only syntax depends exclusively on the text. Resolve names against
        # the current catalog and current sheet again on each notification.
        if text != self._text:
            self._timer.stop()
            self._request.invalidate()
            self._text = text
            self._result = (False, None)
            if len(text) > self.IMMEDIATE_LIMIT:
                self._timer.start()
            elif text:
                self._result = self._analyze(text)
        return self._result

    def _start(self):
        self._request.start(partial(self._analyze, self._text))

    def _completed(self, result, error):
        if error is None:
            self._result = result
            self.changed.emit()
