"""Ad hoc collection and task inputs shared by interactive workspaces."""

from datetime import datetime, timezone
from dataclasses import replace
from uuid import uuid4
import threading

from cdw.domain.contracts import CdwError, ErrorCode
from cdw.domain.plans import PlanSource, TaskPlan
from cdw.domain.tasks import TaskInputContext, TaskInputFormat
from cdw.domain.workspace import ExportFormat
from cdw.i18n import tr


class Reservations:
    def __init__(self):
        self._mutex = threading.Lock()
        self._resources = set()

    @staticmethod
    def table(preset):
        return ("table", preset.storage.key, preset.table_name.casefold())

    def acquire(self, *keys):
        with self._mutex:
            if self._resources.intersection(keys):
                return False
            self._resources.update(keys)
            return True

    def release(self, *keys):
        with self._mutex:
            self._resources.difference_update(keys)


class InteractiveTasks:
    def __init__(self, service, tasks, reservations):
        self.service = service
        self.tasks = tasks
        self.reservations = reservations

    def collect(self, preset_id, cancel=None, progress=None, *, parameters=None, table_name=None, extra_arguments=()):
        preset = self.service.get_preset(preset_id).bind(parameters, table_name, extra_arguments=extra_arguments)
        return self.collect_bound(preset, cancel, progress)

    def collect_bound(self, preset, cancel=None, progress=None):
        key = self.reservations.table(preset)
        if not self.reservations.acquire(key):
            raise CdwError(ErrorCode.INTERNAL, tr("server.table_busy"))
        try:
            return self.service.collect_definition(preset, cancel, progress)
        finally:
            self.reservations.release(key)

    def run_source_task(self, task_id, preset_id=None, path=None, table=None, *, cancel=None, progress=None,
                        parameters=None, extra_arguments=(), expected_token=None):
        with self.tasks.history.record(task_id) as run:
            run.stage = "source"
            task = self.tasks.get_task(task_id, expected_token=expected_token)
            return self._run_source(run, task, preset_id, path, table, cancel or threading.Event(),
                                    progress, parameters, extra_arguments)

    def _run_source(self, run, task, preset_id, path, table, cancel, progress, parameters, extra_arguments):
        if task.plan or not task.requires_input or bool(preset_id) == bool(path):
            raise CdwError(ErrorCode.INVALID_PRESET, tr("dbfile.input"))
        if path:
            if not isinstance(table, (list, tuple)) or len(table) != 2:
                raise CdwError(ErrorCode.INVALID_PRESET, tr("dbfile.input"))
            if task.input_format is TaskInputFormat.DUCKDB:
                source = PlanSource("source_data", path=str(path), schema=table[0], table=table[1])
                return self.tasks.run_plan(replace(task, plan=TaskPlan((source,))), cancel, progress, run=run)
            data = self.service.read_database(path, *table, cancel)
            run.rows = len(data.rows)
            context = TaskInputContext(str(uuid4()), table[1], datetime.now(timezone.utc).isoformat())
            run.stage = "program"
            return self.tasks.run_definition(task, data, cancel, context=context)
        if preset_id in dict(self.tasks.sql_choices()):
            source = PlanSource("source_data", preset_id=preset_id)
            return self.tasks.run_plan(replace(task, plan=TaskPlan((source,))), cancel, progress, run=run)
        preset = self.service.get_preset(preset_id).bind(parameters, extra_arguments=extra_arguments)
        key = self.reservations.table(preset)
        if not self.reservations.acquire(key):
            raise CdwError(ErrorCode.INTERNAL, tr("server.table_busy"))
        try:
            collection = self.service.collect_definition(preset, cancel, progress)
            snapshot = self.service.collection_snapshot(preset, cancel)
        finally:
            self.reservations.release(key)
        try:
            if progress:
                progress(None)
            run.stage = "program"
            run.rows = len(snapshot.result.rows)
            context = TaskInputContext(collection.run_id, preset.table_name, collection.finished_at)
            if task.input_format is TaskInputFormat.DUCKDB:
                return self.tasks.run_database(task, lambda path: self.service.export_result(
                    snapshot.id, path, ExportFormat.DUCKDB), cancel, context=context)
            return self.tasks.run_definition(task, snapshot.result, cancel, context=context)
        finally:
            self.service.release_result(snapshot.id)

    def run_result_task(self, task_id, snapshot_id, indices, cancel=None):
        with self.tasks.history.record(task_id) as run:
            run.stage = "program"
            return self._run_result(run, task_id, snapshot_id, indices, cancel or threading.Event())

    def _run_result(self, run, task_id, snapshot_id, indices, cancel):
        task = self.tasks.get_task(task_id)
        if getattr(task, "plan", None):
            raise CdwError(ErrorCode.INVALID_PRESET, task.name)
        if getattr(task, "input_format", None) is TaskInputFormat.DUCKDB:
            run.rows = len(indices) if indices is not None else self.service.result_count(snapshot_id)
            return self.tasks.run_database(task, lambda path: self.service.export_result(
                snapshot_id, path, ExportFormat.DUCKDB, row_indices=indices), cancel)
        data = self.service.result_snapshot(snapshot_id, indices) if task.requires_input else None
        run.rows = len(data.rows) if data is not None else None
        return self.tasks.run_definition(task, data, cancel)
