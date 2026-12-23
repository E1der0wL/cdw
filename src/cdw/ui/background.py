"""Shared worker for blocking UI requests."""
from qtpy.QtCore import QObject, QRunnable, Signal, Slot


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
