"""Explicit execution policies for client jobs and scheduled workflows."""

from datetime import datetime, timezone
from functools import partial
from uuid import uuid4
import threading

from cdw.domain.contracts import CdwError, ErrorCode
from cdw.domain.remote import JOB_POLICIES, RemoteApi
from cdw.domain.schedules import WorkflowRunState
from cdw.domain.tasks import TaskInputContext, TaskInputFormat
from cdw.i18n import tr


class Reservations:
    def __init__(self):
        self._mutex = threading.Lock()
        self._resources = set()

    @staticmethod
    def table(preset):
        return ("table", preset.storage.key, preset.table_name)

    def acquire(self, *keys):
        with self._mutex:
            if self._resources.intersection(keys):
                return False
            self._resources.update(keys)
            return True

    def release(self, *keys):
        with self._mutex:
            self._resources.difference_update(keys)


class ClientOperations:
    def __init__(self, service, tasks, queue, reservations):
        self.service = service
        self.tasks = tasks
        self.queue = queue
        self.reservations = reservations
        self._handlers = {name: self._bind(name, policy) for name, policy in JOB_POLICIES.items()}

    def _bind(self, name, policy):
        if policy.handler == "collection":
            return self._collect
        if policy.handler == "source_task":
            return self._source_task
        if policy.handler == "result_task":
            return self._result_task
        target = self.tasks if policy.handler == "task" else self.service
        wrap = self._cancellable if policy.cancellable else self._plain
        return wrap(getattr(target, name))

    @staticmethod
    def _plain(method):
        return lambda cancel, progress, args, kwargs: method(*args, **kwargs)

    @staticmethod
    def _cancellable(method):
        return lambda cancel, progress, args, kwargs: method(*args, cancel=cancel, **kwargs)

    def submit(self, operation, arguments, keywords, session):
        if operation not in self._handlers:
            raise CdwError(ErrorCode.NOT_FOUND, operation)
        key = None
        if operation in RemoteApi.RESULT_OPERATIONS:
            key = arguments[0] if arguments else keywords["snapshot_id"]
            if not isinstance(key, str):
                raise CdwError(ErrorCode.NOT_FOUND)

        def work(cancel, progress):
            if cancel.is_set():
                raise CdwError(ErrorCode.CANCELLED)
            return self._handlers[operation](cancel, progress, arguments, keywords)

        return self.queue.submit(operation, work, session, input_id=key)

    def _collect(self, cancel, progress, args, kwargs):
        preset = self.service.get_preset(args[0])
        key = self.reservations.table(preset)
        if not self.reservations.acquire(key):
            raise CdwError(ErrorCode.INTERNAL, tr("server.table_busy"))
        try:
            return self.service.collect_definition(preset, cancel, progress)
        finally:
            self.reservations.release(key)

    def _source_task(self, cancel, progress, args, kwargs):
        task_id, preset_id, path, table = args
        task = self.tasks.get_task(task_id)
        if not task.requires_input or bool(preset_id) == bool(path):
            raise CdwError(ErrorCode.INVALID_PRESET, tr("dbfile.input"))
        if path:
            if not isinstance(table, (list, tuple)) or len(table) != 2:
                raise CdwError(ErrorCode.INVALID_PRESET, tr("dbfile.input"))
            data = self.service.read_database(path, *table, cancel)
            context = TaskInputContext(str(uuid4()), table[1], datetime.now(timezone.utc).isoformat())
            return self.tasks.run_definition(task, data, cancel, context=context)
        preset = self.service.get_preset(preset_id)
        key = self.reservations.table(preset)
        if not self.reservations.acquire(key):
            raise CdwError(ErrorCode.INTERNAL, tr("server.table_busy"))
        try:
            collection = self.service.collect_definition(preset, cancel, progress)
            snapshot = self.service.collection_snapshot(preset, cancel)
            try:
                data = snapshot.result
            finally:
                self.service.release_result(snapshot.id)
        finally:
            self.reservations.release(key)
        progress(None)
        context = TaskInputContext(collection.run_id, preset.table_name, collection.finished_at)
        return self.tasks.run_definition(task, data, cancel, context=context)

    def _result_task(self, cancel, progress, args, kwargs):
        snapshot_id, task_id, indices = args
        task = self.tasks.get_task(task_id)
        data = self.service.result_snapshot(snapshot_id, indices) if task.requires_input else None
        return self.tasks.run_definition(task, data, cancel)


class WorkflowRunner:
    def __init__(self, service, tasks, schedules, queue, reservations, results):
        self.service = service
        self.tasks = tasks
        self.schedules = schedules
        self.queue = queue
        self.reservations = reservations
        self.results = results

    def launch(self, request):
        workflow = self.schedules.get_workflow(request.workflow_id)
        preset = self.service.get_preset(workflow.preset_id)
        task = self.tasks.get_task(workflow.task_id) if workflow.task_id else None
        keys = (("workflow", workflow.id), self.reservations.table(preset))
        if not self.reservations.acquire(*keys):
            self.schedules.skipped_overlap(request)
            return
        try:
            work = partial(self._execute, request, workflow, preset, task, keys)
            self.queue.submit("workflow", work, "scheduler", identifier=request.id)
        except Exception:
            self.reservations.release(*keys)
            raise

    def _execute(self, request, workflow, preset, task, keys, cancel, progress):
        snapshot = None
        collection = None
        failure = WorkflowRunState.COLLECTION_FAILED
        try:
            self.schedules.start_run(request)
            collection = self.service.collect_definition(preset, cancel, progress)
            if workflow.file_path:
                failure = WorkflowRunState.FILE_FAILED
                if cancel.is_set():
                    raise CdwError(ErrorCode.CANCELLED)
                self.service.save_collection_file(preset, workflow.file_path, workflow.file_mode, workflow.file_keys)
            if task is not None:
                if cancel.is_set():
                    raise CdwError(ErrorCode.CANCELLED)
                failure = WorkflowRunState.TASK_FAILED
                if task.input_format is not TaskInputFormat.NONE:
                    snapshot = self.service.collection_snapshot(preset, cancel)
                context = TaskInputContext(run_id=request.id, table_name=preset.table_name, collected_at=collection.finished_at)
                progress(None)
                outcome = self.tasks.run_definition(task, snapshot.result if snapshot else None, cancel, context=context)
                self.schedules.finish_run(request.id, WorkflowRunState.SUCCEEDED, collection_run_id=collection.run_id,
                                          stdout=outcome.stdout, stderr=outcome.stderr)
            else:
                self.schedules.finish_run(request.id, WorkflowRunState.SUCCEEDED, collection_run_id=collection.run_id,
                                          stderr=collection.stderr)
            return request.id
        except Exception as error:
            state = (WorkflowRunState.CANCELLED if isinstance(error, CdwError) and error.code is ErrorCode.CANCELLED
                     else failure)
            details = f"{error}\n{error.details}".strip() if isinstance(error, CdwError) else str(error)
            self.schedules.finish_run(request.id, state, collection_run_id=collection.run_id if collection else None,
                                      details=details)
            raise
        finally:
            try:
                if snapshot is not None:
                    self.results.register("scheduler", snapshot.id)
                    self.results.discard(snapshot.id)
            finally:
                self.reservations.release(*keys)
