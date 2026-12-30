"""Public task configuration and table-driven execution use cases."""

from __future__ import annotations

from dataclasses import replace
import threading
import time
from datetime import datetime, timezone
from uuid import uuid4
from typing import Protocol

from cdw.config import AppConfig
from cdw.domain.contracts import CdwError, ErrorCode, Progress, QueryResult, RunState
from cdw.domain.tasks import TaskDefinition, TaskInputContext, TaskInputFormat, TaskRunResult
from cdw.infrastructure.task_history import TaskHistory
from cdw.infrastructure.task_repository import TaskRepository
from cdw.infrastructure.metadata_database import MetadataDatabase
from cdw.infrastructure.task_runner import TableTaskRunner
from cdw.infrastructure.metadata import MetadataRepository
from cdw.infrastructure.plan_engine import PlanEngine, private_files
from cdw.infrastructure.plan_references import rename_relation, required_relations, unused_sources
from cdw.infrastructure.plan_sql import plan_sql, standalone_step_sql
from cdw.i18n import tr


class TaskStore(Protocol):
    def list_tasks(self) -> list[TaskDefinition]: ...
    def task_choices(self) -> list[tuple[str, str]]: ...
    def result_task_choices(self) -> list[tuple[str, str, bool]]: ...
    def get_task(self, task_id: str) -> TaskDefinition: ...
    def save_task(self, task: TaskDefinition) -> TaskDefinition: ...
    def delete_task(self, task_id: str) -> None: ...


class TaskRunner(Protocol):
    def run(self, task: TaskDefinition, result: QueryResult | None = None,
            cancel: threading.Event | None = None, *, context: TaskInputContext | None = None,
            write_database=None) -> TaskRunResult: ...


class TaskService:
    plan_sql = staticmethod(plan_sql)
    rename_relation = staticmethod(rename_relation)
    unused_sources = staticmethod(unused_sources)

    @staticmethod
    def editable_step_sql(step):
        return step["sql"] if step["kind"] == "sql" else standalone_step_sql(step)

    def __init__(self, config: AppConfig, *, database: MetadataDatabase | None = None,
                 runner: TaskRunner | None = None, repository: TaskStore | None = None, metadata=None, file_store=None):
        self.config = config
        if database is None and (repository is None or metadata is None):
            database = MetadataDatabase(config.metadata_database)
        self.history = TaskHistory(database)
        self._repository = repository if repository is not None else TaskRepository(database)
        self.metadata = metadata if metadata is not None else MetadataRepository(database)
        self._runner = runner if runner is not None else TableTaskRunner()
        self._file_store = file_store
        self._plans = PlanEngine(self.metadata.get_preset, config, file_store, self.metadata.sql_presets)
        self._previews = {}
        self._active = set()
        self._lock = threading.Lock()

    def get_preset(self, preset_id):
        return self.metadata.get_preset(preset_id)

    def preset_choices(self):
        return self.metadata.preset_choices()

    def sql_choices(self):
        return [(p.id, p.name) for p in self.metadata.sql_presets()]

    def database_tables(self, path):
        if self._file_store is not None:
            return self._file_store.database_tables(path)
        with private_files() as files:
            return files.tables(path)

    def schema_tables(self, path):
        if self._file_store is not None:
            return self._file_store.schema_tables(path)
        with private_files() as files:
            return files.schema_tables(path)

    def table_schema(self, path, name):
        if self._file_store is not None:
            return self._file_store.table_schema(path, name)
        with private_files() as files:
            return files.table_schema(path, name)

    def preview_plan(self, plan, refresh=False, source_index=0, schema_only=False, *, cancel=None, session=None, final_only=False):
        cancel = cancel or threading.Event()
        required = required_relations(plan) if final_only else None
        sources = tuple(s for s in plan.sources if required is None or s.alias.casefold() in required)
        keys = {source.key for source in plan.sources}
        with self._lock:
            if cancel.is_set():
                raise CdwError(ErrorCode.CANCELLED)
            retained = {} if refresh else {
                key: table for key, table in self._previews.get(session, {}).items() if key in keys
            }
            self._previews[session] = retained
        # Only copy references to the loaded Arrow tables. A failed addition
        # must not force a second run of successful preset commands.
        frames = retained.copy()
        try:
            inputs = self._plans.capture(sources, cancel, frames=frames)
        finally:
            with self._lock:
                # A closed editor or a newer request invalidates this capture.
                if self._previews.get(session) is retained:
                    self._previews[session] = frames
        return self._plans.evaluate(plan, inputs, cancel, preview=True, source_index=source_index,
                                    schema_only=schema_only, required=required)

    def preview_cached_source(self, plan, index, cancel, session=None):
        """Compare against the captured input without collecting any other sources."""
        source = plan.sources[index]
        with self._lock:
            table = self._previews.get(session, {}).get(source.key)
        if table is None:
            raise CdwError(ErrorCode.NOT_FOUND)
        return self._plans.evaluate(plan, {source.alias: table}, cancel, preview=True, source_index=index)

    def preview_source_rows(self, source, session=None):
        """Read the source count without materializing a second preview."""
        with self._lock:
            return self._previews[session][source.key].num_rows

    def clear_preview(self, session=None):
        with self._lock:
            self._previews.pop(session, None)

    def list_tasks(self) -> list[TaskDefinition]:
        return self._repository.list_tasks()

    def task_choices(self) -> list[tuple[str, str]]:
        return self._repository.task_choices()

    def result_task_choices(self) -> list[tuple[str, str, bool]]:
        return self._repository.result_task_choices()

    def get_task(self, task_id: str) -> TaskDefinition:
        return self._repository.get_task(task_id)

    def save_task(self, task: TaskDefinition) -> TaskDefinition:
        if task.plan:
            plan = task.plan
            target = plan.destination
            if target:
                schema = self.table_schema(target.path, target.table)
                if target.table_id and schema.table_id != target.table_id:
                    raise CdwError(ErrorCode.SCHEMA_MISMATCH, tr("schema.replaced").format(name=target.table))
                target = replace(target, table_id=schema.table_id)
            sources = tuple(self.bind_source(s) for s in plan.sources)
            task = replace(task, plan=replace(plan, sources=sources, destination=target))
        return self._repository.save_task(task)

    def bind_source(self, source):
        if not source.path or source.schema != "main" or source.table_id:
            return source
        if self._file_store is not None:
            token = self._file_store.table_identity(source.path, source.table)
        else:
            with private_files() as files:
                token = files.table_identity(source.path, source.table)
        return replace(source, table_id=token)

    def delete_task(self, task_id: str):
        self._repository.delete_task(task_id)

    def run_task(self, task_id: str, result: QueryResult | None = None,
                 cancel: threading.Event | None = None, *, context: TaskInputContext | None = None,
                 progress=None) -> TaskRunResult:
        with self.history.record(task_id) as run:
            task = self.get_task(task_id)
            if task.plan:
                if result is not None:
                    raise CdwError(ErrorCode.INVALID_QUERY)
                return self.run_plan(task, cancel, progress, run=run)
            if result is not None and task.requires_input:
                run.rows = len(result.rows)
            run.stage = "program"
            return self.run_definition(task, result, cancel, context=context)

    def run_plan(self, task, cancel=None, progress=None, run_id=None, *, run):
        cancel = cancel or threading.Event()
        started = time.monotonic()
        run_id = run_id or str(uuid4())
        with self._lock:
            if task.id in self._active:
                raise CdwError(ErrorCode.STORAGE_FAILED, tr("plan.already_running"))
            self._active.add(task.id)
        try:
            clock = datetime.now()
            target = task.plan.destination
            run.stage = "destination" if target else "prepare"
            if target and (not target.table_id or self.table_schema(target.path, target.table).table_id != target.table_id):
                raise CdwError(ErrorCode.SCHEMA_MISMATCH, tr("schema.replaced").format(name=target.table))
            run.stage = "transform"
            required = required_relations(task.plan)
            sources = tuple(s for s in task.plan.sources if required is None or s.alias.casefold() in required)
            run.stage = "source"
            inputs = self._plans.capture(sources, cancel, run_id=run_id, started=clock.isoformat())

            run.stage = "transform"

            def saving(rows):
                run.stage = "save"
                run.rows = rows
                if progress:
                    progress(Progress(run_id, RunState.SAVING, task.name))

            def write_database(path):
                run.rows = self._plans.evaluate(task.plan, inputs, cancel, database=path, run_id=run_id,
                                               clock=clock, required=required)
                run.stage = "program"

            context = TaskInputContext(run_id, task.name, datetime.now(timezone.utc).isoformat())
            if task.input_format is TaskInputFormat.DUCKDB:
                return self.run_database(task, write_database, cancel, context=context)
            data = self._plans.evaluate(task.plan, inputs, cancel, saving=saving, run_id=run_id,
                                        clock=clock, required=required)
            if task.plan.destination:
                return TaskRunResult(task.id, task.name, data, "", time.monotonic() - started, 0)
            run.stage = "program"
            run.rows = len(data.rows)
            return self.run_definition(task, data, cancel, context=context)
        finally:
            with self._lock:
                self._active.discard(task.id)

    def run_database(self, task, writer, cancel, *, context=None):
        return self._runner.run(task, cancel=cancel, context=context, write_database=writer)

    def run_definition(self, task: TaskDefinition, result: QueryResult | None = None,
                       cancel: threading.Event | None = None, *, context: TaskInputContext | None = None) -> TaskRunResult:
        """Run outside the DB worker; input lasts until success, failure or cancellation."""
        return self._runner.run(task, result, cancel, context=context)
