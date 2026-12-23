"""Public task configuration and table-driven execution use cases."""

from __future__ import annotations

import threading
import time
from datetime import datetime, timezone
from uuid import uuid4
from typing import Protocol

from cdw.config import AppConfig
from cdw.domain.contracts import CdwError, ErrorCode, Progress, QueryResult, RunState
from cdw.domain.tasks import TaskDefinition, TaskInputContext, TaskInputFormat, TaskRunResult
from cdw.infrastructure.task_repository import TaskRepository
from cdw.infrastructure.metadata_database import MetadataDatabase
from cdw.infrastructure.task_runner import TableTaskRunner
from cdw.infrastructure.metadata import MetadataRepository
from cdw.infrastructure.plan_engine import PlanEngine, private_files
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
    def __init__(self, config: AppConfig, *, database: MetadataDatabase | None = None,
                 runner: TaskRunner | None = None, repository: TaskStore | None = None, metadata=None):
        self.config = config
        if database is None and (repository is None or metadata is None):
            database = MetadataDatabase(config.metadata_database)
        self._repository = repository if repository is not None else TaskRepository(database)
        self.metadata = metadata if metadata is not None else MetadataRepository(database)
        self._runner = runner if runner is not None else TableTaskRunner()
        self._plans = PlanEngine(self.metadata.get_preset, config)
        self._previews = {}
        self._active = set()
        self._lock = threading.Lock()

    def preset_choices(self):
        return self.metadata.preset_choices()

    def database_tables(self, path):
        with private_files() as files:
            return files.tables(path)

    def preview_plan(self, plan, refresh=False, source_index=0, *, cancel=None, session=None):
        cancel = cancel or threading.Event()
        with self._lock:
            previous = self._previews.get(session)
            if previous is None or refresh or previous[0] != plan.sources:
                token = object()
                self._previews[session] = (plan.sources, None, token)
                inputs = None
            else:
                _, inputs, token = previous
        if inputs is None:
            inputs = self._plans.capture(plan.sources, cancel)
            with self._lock:
                if self._previews.get(session, (None, None, None))[2] is token:
                    self._previews[session] = (plan.sources, inputs, token)
        return self._plans.evaluate(plan, inputs, cancel, preview=True, source_index=source_index)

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
        return self._repository.save_task(task)

    def delete_task(self, task_id: str):
        self._repository.delete_task(task_id)

    def run_task(self, task_id: str, result: QueryResult | None = None,
                 cancel: threading.Event | None = None, *, context: TaskInputContext | None = None,
                 progress=None) -> TaskRunResult:
        task = self.get_task(task_id)
        if task.plan:
            if result is not None:
                raise CdwError(ErrorCode.INVALID_QUERY)
            return self.run_plan(task, cancel, progress)
        return self.run_definition(task, result, cancel, context=context)

    def run_plan(self, task, cancel=None, progress=None, run_id=None):
        cancel = cancel or threading.Event()
        started = time.monotonic()
        run_id = run_id or str(uuid4())
        with self._lock:
            if task.id in self._active:
                raise CdwError(ErrorCode.STORAGE_FAILED, tr("plan.already_running"))
            self._active.add(task.id)
        try:
            inputs = self._plans.capture(task.plan.sources, cancel)
            def saving():
                if progress:
                    progress(Progress(run_id, RunState.SAVING, task.name))
            context = TaskInputContext(run_id, task.name, datetime.now(timezone.utc).isoformat())
            if task.input_format is TaskInputFormat.DUCKDB:
                return self.run_database(task, lambda path: self._plans.evaluate(
                    task.plan, inputs, cancel, database=path), cancel, context=context)
            data = self._plans.evaluate(task.plan, inputs, cancel, saving=saving)
            if task.plan.destination:
                return TaskRunResult(task.id, task.name, data, "", time.monotonic() - started, 0)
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
