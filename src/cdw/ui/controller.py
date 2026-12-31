"""GUI-thread execution state for the desktop's own worker."""
from __future__ import annotations

from cdw.i18n import tr

import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import Callable

from qtpy.QtCore import QObject, Qt, Signal, Slot
from cdw.ui.workspace.ports import TaskCommands, WorkspaceCommands
from cdw.domain.contracts import CdwError, ErrorCode, Progress, RunState
from cdw.domain.workspace import CopyFormat


class Operation(StrEnum):
    BOOT = "boot"
    RESTORE = "restore"
    COLLECT = "collect"
    BATCH = "batch"
    CONTEXT = "context"
    ATTACH_DATABASE = "attach_database"
    REFRESH_DATABASE = "refresh_database"
    DETACH_DATABASE = "detach_database"
    QUERY = "query"
    QUERY_COLUMNS = "query_columns"
    COPY = "copy"
    EXPORT = "export"
    SHEET = "sheet"
    SAVE_DATABASE = "save_database"
    SCHEMA_LOAD = "schema_load"
    SCHEMA_IMPORT = "schema_import"
    SCHEMA_SAVE = "schema_save"
    CHANGE = "change"
    EDIT_TABLES = "edit_tables"
    DELETE_PRESET = "delete_preset"
    TASK = "task"
    RELEASE_RESULT = "release_result"


@dataclass(frozen=True)
class ExecutionState:
    CANCELLABLE_OPERATIONS = frozenset((Operation.COLLECT, Operation.BATCH, Operation.QUERY, Operation.QUERY_COLUMNS, Operation.TASK))

    operation: Operation | None = None
    stage: RunState | None = None
    cancellation_requested: bool = False
    percent: int | None = None
    message: str = ""
    command_column: bool = False

    @property
    def busy(self):
        return self.operation is not None

    @property
    def can_cancel(self):
        return ((self.operation in self.CANCELLABLE_OPERATIONS or self.command_column)
                and self.stage is not RunState.SAVING and not self.cancellation_requested)


class Controller(QObject):
    WORKER_COUNT = 1
    WORKER_NAME = "cdw-engine"
    THREAD_ERROR = tr("execution.thread_error")
    completed = Signal(str, object)
    failed = Signal(str, object)
    progress = Signal(object)
    state_changed = Signal(object)
    busy_changed = Signal(bool)
    _finished = Signal(object, object, object)
    _progress_received = Signal(object)

    def __init__(self, service: WorkspaceCommands, task_service: TaskCommands, *,
                 run_result_task: Callable | None = None):
        super().__init__()
        # Reject foreign submissions before PySide creates a Qt thread wrapper there.
        self._owner = threading.current_thread()
        self.service = service
        self.task_service = task_service
        self._run_result_task = run_result_task if run_result_task is not None else self._run_local_result_task
        self._executor = ThreadPoolExecutor(max_workers=self.WORKER_COUNT, thread_name_prefix=self.WORKER_NAME)
        self._cancel = threading.Event()
        self._state = ExecutionState()
        self._accepting = True
        self._closed = False
        self._finished.connect(self._finish, Qt.QueuedConnection)
        self._progress_received.connect(self._update_progress, Qt.QueuedConnection)

    @property
    def state(self):
        return self._state

    @property
    def busy(self):
        return self.state.busy

    @property
    def accepting(self):
        return self._accepting

    def _set_state(self, state):
        was_busy = self.busy
        self._state = state
        if was_busy != state.busy:
            self.busy_changed.emit(state.busy)
        self.state_changed.emit(state)

    def _assert_owner(self):
        if threading.current_thread() is not self._owner:
            raise RuntimeError(self.THREAD_ERROR)

    def submit(self, operation: Operation, work: Callable, *, command_column=False) -> bool:
        self._assert_owner()
        if self.busy or not self.accepting:
            return False
        self._cancel = threading.Event()
        self._set_state(ExecutionState(operation=Operation(operation), command_column=command_column,
                                       percent=0 if command_column or operation == Operation.BATCH else None))
        try:
            future = self._executor.submit(work)
        except RuntimeError as exc:
            self._finish(operation, None, CdwError(ErrorCode.INTERNAL, str(exc)))
            return False

        def finished(result):
            try:
                value = result.result()
            except Exception as exc:
                error = exc if isinstance(exc, CdwError) else CdwError(ErrorCode.INTERNAL, str(exc))
                self._finished.emit(operation, None, error)
            else:
                self._finished.emit(operation, value, None)
        future.add_done_callback(finished)
        return True

    @Slot(object, object, object)
    def _finish(self, operation, value, error):
        if self._closed:
            return
        self._set_state(ExecutionState())
        if error is None:
            self.completed.emit(operation, value)
        else:
            self.failed.emit(operation, error)

    @Slot(object)
    def _update_progress(self, progress):
        if self._closed:
            return
        self._set_state(replace(self.state, stage=progress.state, percent=progress.percent, message=progress.message))
        # Intermediate counts belong in the overlay, not the persistent log.
        if progress.percent is None or progress.percent in (0, 100) or self.state.operation == Operation.BATCH:
            self.progress.emit(progress)

    def calculate_command(self, identifier, work):
        def report(name, done, total):
            message = tr("command.progress").format(name=name, done=done, total=total)
            self._progress_received.emit(Progress(identifier, RunState.RUNNING, message, done * 100 // total))

        return self.submit(Operation.SHEET, lambda: (identifier, work(cancel=self._cancel, command_progress=report)),
                           command_column=True)

    def collect(self, preset_id, **options):
        def work():
            result = self.service.collect(preset_id, self._cancel, self._progress_received.emit, **options)
            return result, self.service.workspace_tables()
        return self.submit(Operation.COLLECT, work)

    def context(self):
        return self.submit(Operation.CONTEXT, self.service.workspace_tables)

    def collect_many(self, plan, reuse):
        return self.submit(Operation.BATCH, lambda: self.service.sql_presets.run(
            plan, reuse, cancel=self._cancel, progress=self._progress_received.emit))

    def attach_database(self, path):
        return self.submit(Operation.ATTACH_DATABASE, lambda: self.service.attach_database(path))

    def detach_database(self, path):
        return self.submit(Operation.DETACH_DATABASE, lambda: self.service.detach_database(path))

    def refresh_database(self, path):
        return self.submit(Operation.REFRESH_DATABASE, lambda: (path, self.service.linked_tables(path)))

    def query(self, preset_id, sql):
        return self.submit(Operation.QUERY, lambda: self.service.query_workspace(preset_id, sql, self._cancel))

    def run_editor_sql(self, preset_id, sql, sheets):
        return self.submit(Operation.QUERY, lambda: self.service.run_editor_sql(
            preset_id, sql, self._cancel, sheets=sheets))

    def query_columns(self, preset_id, sql, kind, sheets=()):
        return self.submit(Operation.QUERY_COLUMNS, lambda: (
            kind, sql, self.service.workspace_columns(preset_id, sql, self._cancel, sheets=sheets)))

    def pivot(self, snapshot_id, indices, step):
        return self.submit(Operation.QUERY, lambda: self.service.pivot_result(snapshot_id, indices, step, self._cancel))

    def _submit_result(self, operation, snapshot_id, row_indices, grid, action):
        def work():
            if grid is None:
                return action(snapshot_id, row_indices)
            temporary = self.service.stage_grid(grid, row_indices)
            try:
                return action(temporary, None)
            finally:
                self.service.release_result(temporary)
        return self.submit(operation, work)

    def copy_result(self, snapshot_id, format, row_indices, *, grid=None):
        def copy(identifier, indices):
            if format == CopyFormat.HTML:
                return self.service.clipboard(identifier, indices)
            return self.service.copy_result(identifier, CopyFormat.TEXT, row_indices=indices), None
        return self._submit_result(Operation.COPY, snapshot_id, row_indices, grid, copy)

    def export_result(self, snapshot_id, path, format, delimiter, row_indices, *, grid=None):
        return self._submit_result(Operation.EXPORT, snapshot_id, row_indices, grid, lambda identifier, indices: self.service.export_result(
            identifier, path, format, delimiter=delimiter, row_indices=indices))

    def upload_result(self, snapshot_id, target, row_indices, revision):
        return self.submit(Operation.SAVE_DATABASE, lambda: self.service.upload_result(
            snapshot_id, target, row_indices, revision=revision))

    def run_source_task(self, task_id, **source):
        return self.submit(Operation.TASK, lambda: self.service.run_source_task(task_id, cancel=self._cancel, **source))

    def execute_change(self, preset_id, sql):
        return self.submit(Operation.CHANGE, lambda: self.service.execute_change(preset_id, sql))

    def delete_preset(self, preset_id, *, expected=None):
        return self.submit(Operation.DELETE_PRESET, lambda: self.service.delete_preset(
            preset_id, expected=expected))

    def run_task(self, task_id, result=None, *, expected_token=None):
        return self.submit(Operation.TASK, lambda: self.task_service.run_task(
            task_id, result, self._cancel, progress=self._progress_received.emit, expected_token=expected_token))

    def _run_local_result_task(self, task_id, snapshot_id, row_indices, cancel):
        result = self.service.result_snapshot(snapshot_id, row_indices)
        return self.task_service.run_task(task_id, result, cancel)

    def run_result_task(self, task_id, snapshot_id, row_indices, *, grid=None):
        return self._submit_result(Operation.TASK, snapshot_id, row_indices, grid, lambda identifier, indices: self._run_result_task(
            task_id, identifier, indices, self._cancel))

    def retire_result(self, snapshot_id):
        """Release a superseded snapshot before the next query on the same worker."""
        self._assert_owner()
        if self.accepting:
            self._executor.submit(self.service.release_result, snapshot_id)

    def release_result(self, snapshot_id):
        def release():
            self.service.release_result(snapshot_id)
            return snapshot_id
        return self.submit(Operation.RELEASE_RESULT, release)

    def cancel(self):
        self._assert_owner()
        if not self.state.can_cancel:
            return False
        self._cancel.set()
        self._set_state(replace(self.state, cancellation_requested=True))
        if self.state.operation in (Operation.QUERY, Operation.QUERY_COLUMNS, Operation.BATCH):
            self.service.interrupt_query(self._cancel)
        return True

    def stop_accepting(self):
        self._assert_owner()
        self._accepting = False
        self.cancel()

    def shutdown(self):
        self._assert_owner()
        if self._closed:
            return
        self._accepting = False
        self._closed = True
        try:
            self._executor.submit(self.service.close).result()
        finally:
            self._executor.shutdown(wait=True)
