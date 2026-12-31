"""Shared worker for blocking UI requests."""
from qtpy.QtCore import QObject, QRunnable, QThreadPool, Qt, Signal, Slot


class ServerActionSignals(QObject):
    completed = Signal(object, object)


class ServerAction(QRunnable):
    """Deliver either a result or an exception to the owning widget."""

    def __init__(self, operation):
        super().__init__()
        self.operation = operation
        self.signals = ServerActionSignals()

    @Slot()
    def run(self):
        try:
            result = self.operation()
        except Exception as exc:
            self.signals.completed.emit(None, exc)
        else:
            self.signals.completed.emit(result, None)


class LatestRequest(QObject):
    """Only deliver the latest response, on the owner thread and while it is alive."""

    completed = Signal(object, object)

    def __init__(self, parent):
        super().__init__(parent)
        self._worker = None

    @property
    def busy(self):
        return self._worker is not None

    def invalidate(self):
        self._worker = None

    def start(self, operation):
        worker = self._worker = ServerAction(operation)
        worker.signals.completed.connect(self._done, Qt.QueuedConnection)
        QThreadPool.globalInstance().start(worker)

    @Slot(object, object)
    def _done(self, result, error):
        if self._worker is not None and self.sender() == self._worker.signals:
            self._worker = None
            self.completed.emit(result, error)
