"""Public task configuration and table-driven execution use cases."""

from __future__ import annotations

from dataclasses import replace
import threading
import time
from datetime import datetime, timezone
from uuid import uuid4
from typing import Protocol

from cdw.config import AppConfig
from cdw.domain.contracts import CdwError, ErrorCode, Progress, QueryResult, RunState, checked_name
from cdw.domain.tasks import TaskDefinition, TaskInputContext, TaskInputFormat, TaskRunResult
from cdw.infrastructure.task_history import TaskHistory
from cdw.infrastructure.task_repository import TaskRepository
from cdw.infrastructure.metadata_database import MetadataDatabase
from cdw.infrastructure.task_runner import TableTaskRunner
from cdw.infrastructure.metadata import MetadataRepository
from cdw.application.file_sources import bind_file_sources
from cdw.application.plan_preview import PlanExecutor, PlanPreviews
from cdw.infrastructure.plan_engine import build_plan_engine, private_files
from cdw.infrastructure.plan_references import rename_relation, required_relations, unused_sources
from cdw.infrastructure.plan_sql import plan_sql, standalone_step_sql
from cdw.i18n import tr


class TaskStore(Protocol):
    def list_tasks(self) -> list[TaskDefinition]: ...
    def task_choices(self) -> list[tuple[str, str]]: ...
    def result_task_choices(self) -> list[tuple[str, str, bool]]: ...
    def get_task(self, task_id: str) -> TaskDefinition: ...
    def save_task(self, task: TaskDefinition) -> TaskDefinition: ...
    def delete_task(self, task_id: str, *, expected=None) -> None: ...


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
                 runner: TaskRunner | None = None, repository: TaskStore | None = None, metadata=None, file_store=None,
                 plan_engine: PlanExecutor | None = None):
        self.config = config
        if database is None and (repository is None or metadata is None):
            database = MetadataDatabase(config.metadata_database)
        self.history = TaskHistory(database)
        self._repository = repository if repository is not None else TaskRepository(database)
        self.metadata = metadata if metadata is not None else MetadataRepository(database)
        self.environments = getattr(self.metadata, "environments", None)
        self._runner = runner if runner is not None else TableTaskRunner()
        self._file_store = file_store
        self._plans = plan_engine if plan_engine is not None else build_plan_engine(self.metadata, config, file_store)
        self.previews = PlanPreviews(self._plans, required_relations)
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

    def source_tables(self, path):
        if self._file_store is not None:
            return self._file_store.source_tables(path)
        with private_files() as files:
            return files.source_tables(path)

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

    def preview_plan(self, plan, refresh=False, source_index=0, schema_only=False, *, cancel=None,
                     session=None, final_only=False):
        return self.previews.preview_plan(plan, refresh, source_index, schema_only, cancel=cancel,
                                          session=session, final_only=final_only)

    def preview_source(self, plan, index, cancel, session=None):
        return self.previews.preview_source(plan, index, cancel, session)

    def preview_source_rows(self, source, session=None):
        return self.previews.preview_source_rows(source, session)

    def clear_preview(self, session=None):
        self.previews.clear_preview(session)

    def clear_all_previews(self):
        self.previews.clear_all()

    def list_tasks(self) -> list[TaskDefinition]:
        return self._repository.list_tasks()

    def task_choices(self) -> list[tuple[str, str]]:
        return self._repository.task_choices()

    def result_task_choices(self) -> list[tuple[str, str, bool]]:
        return self._repository.result_task_choices()

    def get_task(self, task_id: str, *, expected_token=None) -> TaskDefinition:
        task = self._repository.get_task(task_id)
        if expected_token is not None and task.edit_token != expected_token:
            raise CdwError(ErrorCode.EDIT_CONFLICT)
        return task

    def save_task(self, task: TaskDefinition, *, revision=None) -> TaskDefinition:
        plan = task.plan
        if plan:
            for source in plan.sources:
                checked_name(source.alias)
            for step in plan.steps:
                checked_name(step["name"])
        if not plan or not (plan.destination or any(s.path for s in plan.sources)):
            return self._repository.save_task(task)
        with self.metadata.renames.guard():
            target = plan.destination
            if target:
                schema = self.table_schema(target.path, target.table)
                if revision is not None and revision != schema.revision:
                    raise CdwError(ErrorCode.SCHEMA_MISMATCH, tr("schema.invalid"))
                if target.table_id and schema.table_id != target.table_id:
                    raise CdwError(ErrorCode.SCHEMA_MISMATCH, tr("schema.replaced").format(name=target.table))
                target = replace(target, table_id=schema.table_id)
            sources = bind_file_sources(plan.sources, self.source_tables, required=required_relations(plan))
            task = replace(task, plan=replace(plan, sources=sources, destination=target))
            return self._repository.save_task(task)

    def delete_task(self, task_id: str, *, expected=None):
        self._repository.delete_task(task_id, expected=expected)

    def run_task(self, task_id: str, result: QueryResult | None = None,
                 cancel: threading.Event | None = None, *, context: TaskInputContext | None = None,
                 progress=None, expected_token=None) -> TaskRunResult:
        with self.history.record(task_id) as run:
            task = self.get_task(task_id, expected_token=expected_token)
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

            def report(name, done, total):
                if progress:
                    if done < total:
                        message = tr("command.progress").format(name=name, done=done, total=total)
                        progress(Progress(run_id, RunState.RUNNING, message, done * 100 // total))
                    else:
                        progress(Progress(run_id, RunState.RUNNING, task.name))

            def saving(rows):
                run.stage = "save"
                run.rows = rows
                if progress:
                    progress(Progress(run_id, RunState.SAVING, task.name))

            def write_database(path):
                run.rows = self._plans.evaluate(task.plan, inputs, cancel, database=path, run_id=run_id,
                                               clock=clock, required=required, command_progress=report)
                run.stage = "program"

            context = TaskInputContext(run_id, task.name, datetime.now(timezone.utc).isoformat())
            if task.input_format is TaskInputFormat.DUCKDB:
                return self.run_database(task, write_database, cancel, context=context)
            data = self._plans.evaluate(task.plan, inputs, cancel, saving=saving, run_id=run_id,
                                        clock=clock, required=required, command_progress=report)
            if task.plan.destination:
                return TaskRunResult(task.id, task.name, data, "", time.monotonic() - started, 0)
            run.stage = "program"
            run.rows = len(data.rows)
            return self.run_definition(task, data, cancel, context=context)
        finally:
            with self._lock:
                self._active.discard(task.id)

    def run_database(self, task, writer, cancel, *, context=None):
        if task.environment_id:
            task = self.environments.bind(task)
        return self._runner.run(task, cancel=cancel, context=context, write_database=writer)

    def run_definition(self, task: TaskDefinition, result: QueryResult | None = None,
                       cancel: threading.Event | None = None, *, context: TaskInputContext | None = None) -> TaskRunResult:
        """Run outside the DB worker; input lasts until success, failure or cancellation."""
        if task.environment_id:
            task = self.environments.bind(task)
        return self._runner.run(task, result, cancel, context=context)
