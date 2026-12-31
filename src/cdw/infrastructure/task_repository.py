"""SQLite persistence for task definitions, separate from data collection."""

from __future__ import annotations

from cdw.i18n import tr
from cdw.infrastructure.environments import EnvironmentRepository

import json
import sqlite3

from cdw.domain.contracts import CdwError, ErrorCode
from cdw.domain.tasks import TaskDefinition, TaskInputFormat
from cdw.infrastructure.metadata_database import MetadataDatabase
from cdw.infrastructure.definition_edits import check_removal, require_current, snapshot


class TaskRepository:

    SAVE_SQL = """INSERT INTO workspace_tasks VALUES (?, ?, ?)
    ON CONFLICT(id) DO UPDATE SET name=excluded.name, definition=excluded.definition"""
    LIST_SQL = "SELECT definition FROM workspace_tasks ORDER BY name COLLATE NOCASE"
    GET_SQL = "SELECT definition FROM workspace_tasks WHERE id=?"
    DELETE_SQL = "DELETE FROM workspace_tasks WHERE id=?"
    DUPLICATE_TASK = tr('infrastructure.task_repository.duplicate_task')
    INVALID_SAVED_TASK = tr('infrastructure.task_repository.invalid_saved_task')
    TASK_NOT_FOUND = tr('infrastructure.task_repository.task_not_found')

    def __init__(self, database: MetadataDatabase):
        self.database = database

    @staticmethod
    def _decode(text: str) -> TaskDefinition:
        try:
            return snapshot(TaskDefinition.from_dict(json.loads(text)), text)
        except (ValueError, TypeError, KeyError, CdwError) as exc:
            raise CdwError(ErrorCode.STORAGE_FAILED, TaskRepository.INVALID_SAVED_TASK) from exc

    def list_tasks(self) -> list[TaskDefinition]:
        with self.database.connect() as connection:
            return [self._decode(row[0]) for row in connection.execute(TaskRepository.LIST_SQL)]

    def task_choices(self) -> list[tuple[str, str]]:
        with self.database.connect() as connection:
            return [tuple(row) for row in connection.execute(
                "SELECT id,name FROM workspace_tasks ORDER BY name COLLATE NOCASE")]

    def result_task_choices(self) -> list[tuple[str, str, bool]]:
        sql = """SELECT id, name, json_extract(definition, '$.input_format')
                 FROM workspace_tasks WHERE json_extract(definition, '$.plan') IS NULL
                 ORDER BY name COLLATE NOCASE"""
        with self.database.connect() as connection:
            try:
                return [(key, name, TaskInputFormat(fmt) is not TaskInputFormat.NONE)
                        for key, name, fmt in connection.execute(sql)]
            except (sqlite3.Error, ValueError) as exc:
                raise CdwError(ErrorCode.STORAGE_FAILED, self.INVALID_SAVED_TASK) from exc

    def get_task(self, task_id: str) -> TaskDefinition:
        with self.database.connect() as connection:
            row = connection.execute(TaskRepository.GET_SQL, (task_id,)).fetchone()
        if row is None:
            raise CdwError(ErrorCode.NOT_FOUND, TaskRepository.TASK_NOT_FOUND)
        return self._decode(row[0])

    def save_task(self, task: TaskDefinition) -> TaskDefinition:
        with self.database.connect() as connection:
            try:
                connection.execute("BEGIN IMMEDIATE")
                require_current(connection, "workspace_tasks", task)
                if task.plan:
                    self.database.require_sources(connection, task.plan.sources, allow_sql=True)
                if task.requires_input and not task.plan and self._references(connection, task.id).fetchone():
                    raise CdwError(ErrorCode.STORAGE_FAILED, tr("plan.in_use"))
                definition = task.to_dict()
                EnvironmentRepository.require(connection, definition)
                raw = json.dumps(definition, ensure_ascii=False)
                connection.execute(TaskRepository.SAVE_SQL, (task.id, task.name, raw))
            except sqlite3.IntegrityError as exc:
                raise CdwError(ErrorCode.STORAGE_FAILED, TaskRepository.DUPLICATE_TASK) from exc
        return snapshot(task, raw)

    @staticmethod
    def _references(connection, task_id):
        return connection.execute("""SELECT 1
            FROM workflows w JOIN schedules s ON s.workflow_id = w.id
            WHERE json_extract(w.definition, '$.task_id')=?""", (task_id,))

    def delete_task(self, task_id: str, *, expected=None):
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            check_removal(connection, "workspace_tasks", task_id, expected)
            if self._references(connection, task_id).fetchone():
                raise CdwError(ErrorCode.STORAGE_FAILED, tr("plan.in_use"))
            cursor = connection.execute(TaskRepository.DELETE_SQL, (task_id,))
            if not cursor.rowcount:
                raise CdwError(ErrorCode.NOT_FOUND, TaskRepository.TASK_NOT_FOUND)
