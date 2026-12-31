"""Serialize previews and defer dialog closure until the worker has returned."""

from concurrent.futures import ThreadPoolExecutor
import threading

from qtpy.QtCore import QObject, Qt, Signal, Slot

from cdw.domain.contracts import CdwError, ErrorCode, Preset


class PreviewController(QObject):
    finished = Signal(object, object)
    close_ready = Signal()
    _completed = Signal(object, object)

    def __init__(self, service, parent=None):
        super().__init__(parent)
        self._service = service
        self._cancel: threading.Event | None = None
        self._closing = False
        self._completed.connect(self._finish, Qt.QueuedConnection)

    @property
    def busy(self) -> bool:
        return self._cancel is not None

    def start(self, candidate: Preset, previous=None) -> None:
        if self.busy:
            return
        self._cancel = threading.Event()
        try:
            executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="cdw-preview")
        except Exception as error:
            self._completed.emit(None, error)
            return
        try:
            if previous is None:
                future = executor.submit(self._service.preview, candidate, self._cancel)
            else:
                options = {"cancel": self._cancel} if any(c.mode == "command" for c in candidate.parsing.calculations) else {}
                future = executor.submit(self._service.reinterpret, candidate, previous, **options)
            future.add_done_callback(self._deliver)
        except Exception as error:
            self._completed.emit(None, error)
        finally:
            # No more submissions. The worker exits after its single job.
            executor.shutdown(wait=False)

    def _deliver(self, future):
        try:
            value = future.result()
        except Exception as error:
            self._completed.emit(None, error)
        else:
            self._completed.emit(value, None)

    def cancel(self) -> None:
        if self._cancel is not None:
            self._cancel.set()

    def defer_close(self) -> bool:
        if not self.busy:
            return False
        self._closing = True
        self.cancel()
        return True

    @Slot(object, object)
    def _finish(self, result, error):
        cancelled = self._cancel.is_set()
        self._cancel = None
        if self._closing:
            self._closing = False
            self.close_ready.emit()
        elif cancelled:
            self.finished.emit(None, CdwError(ErrorCode.CANCELLED))
        else:
            self.finished.emit(result, error)
