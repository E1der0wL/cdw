"""Table-file lifetime and process execution terminate at this adapter."""

from __future__ import annotations

from dataclasses import replace
from itertools import batched
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import duckdb

from cdw.domain.contracts import CdwError, ErrorCode, QueryResult
from cdw.domain.tasks import TASK_ENCODING, TASK_VARIABLES, TaskDefinition, TaskInputContext, TaskInputFormat, TaskRunResult
from cdw.i18n import tr
from cdw.infrastructure.duckdb_session import quote_identifier
from cdw.infrastructure.result_exports import EXPORT_ENCODING, TEXT_DELIMITER, csv_text, html_text, json_text
from cdw.infrastructure.runner import SubprocessRunner
from cdw.infrastructure.task_protocol import TaskTableProtocol


def _write_rows(path, result, cancel):
    """Fallback for callers with only a QueryResult. Snapshots and plans export directly."""
    with duckdb.connect(str(path), config={"enable_external_access": "false"}) as db:
        columns = ", ".join(f"{quote_identifier(name)} {db.sqltype(dtype)}"
                            for name, dtype in zip(result.columns, result.types, strict=True))
        db.execute(f"CREATE TABLE result ({columns})")
        insert = "INSERT INTO result VALUES (" + ", ".join("?" for _ in result.columns) + ")"
        for rows in batched(result.rows, 2048):
            if cancel.is_set():
                raise CdwError(ErrorCode.CANCELLED)
            db.executemany(insert, rows)


def _write_text(path, task, result, context):
    fmt = task.input_format
    if fmt is TaskInputFormat.CDW_JSON:
        text = TaskTableProtocol.serialize(result, context)
    elif fmt is TaskInputFormat.JSON:
        text = json_text(result)
    elif fmt is TaskInputFormat.HTML:
        text = '<!doctype html><meta charset="utf-8">' + html_text(result)
    else:
        text = csv_text(result, TEXT_DELIMITER if fmt is TaskInputFormat.TXT else task.csv_delimiter)
    path.write_text(text, encoding=EXPORT_ENCODING, newline="")


def _command(task, context, path=None):
    command = task.command_for_input(str(path)) if path else task.command
    # Remove stale protocol fields before populating this invocation. Keep the
    # order of other variables and any non-protocol keys in legacy tasks.
    env = {k: v for k, v in command.environment.items() if k.upper() not in TASK_VARIABLES}
    env.update(CDW_TASK=task.name, CDW_ID=context.run_id)
    if path:
        fmt = task.input_format
        env.update(CDW_FILE=str(path), CDW_FORMAT=fmt.value, CDW_TABLE="result" if fmt is TaskInputFormat.DUCKDB
                   else context.table_name or "result")
        env[fmt.alias] = str(path)
        if fmt in (TaskInputFormat.CSV, TaskInputFormat.TXT):
            env["CDW_SEP"] = TEXT_DELIMITER if fmt is TaskInputFormat.TXT else task.csv_delimiter
    return replace(command, environment=env)


class TableTaskRunner:

    TASK_TEMP_PREFIX = "cdw-task-"
    TASK_INPUT_STEM = "input"
    TRUNCATED_RESULT = tr('infrastructure.task_runner.truncated_result')
    INPUT_REQUIRED = tr("tasks.runner.input_required")

    def __init__(self, *, runner=None):
        self._runner = runner if runner is not None else SubprocessRunner()

    def run(self, task: TaskDefinition, result: QueryResult | None = None,
            cancel: threading.Event | None = None, *, context: TaskInputContext | None = None,
            write_database=None) -> TaskRunResult:
        cancellation = cancel if cancel is not None else threading.Event()
        if cancellation.is_set():
            raise CdwError(ErrorCode.CANCELLED)
        if write_database is not None and task.input_format != TaskInputFormat.DUCKDB:
            raise CdwError(ErrorCode.INVALID_QUERY)
        if task.requires_input and result is None and write_database is None:
            raise CdwError(ErrorCode.INVALID_QUERY, self.INPUT_REQUIRED)
        if task.requires_input and result is not None and result.truncated:
            raise CdwError(ErrorCode.INVALID_QUERY, TableTaskRunner.TRUNCATED_RESULT)
        started = time.monotonic()
        context = context or TaskInputContext(str(uuid4()), "", datetime.now(timezone.utc).isoformat())
        try:
            if not task.requires_input:
                output = self._runner.run(_command(task, context), cancellation)
            else:
                with TemporaryDirectory(prefix=self.TASK_TEMP_PREFIX) as directory:
                    path = Path(directory).resolve() / f"{self.TASK_INPUT_STEM}.{task.input_format.extension}"
                    if write_database is not None:
                        write_database(path)
                    elif task.input_format is TaskInputFormat.DUCKDB:
                        _write_rows(path, result, cancellation)
                    else:
                        _write_text(path, task, result, context)
                    output = self._runner.run(_command(task, context, path), cancellation)
        except (OSError, UnicodeError, duckdb.Error) as exc:
            raise CdwError(ErrorCode.STORAGE_FAILED, str(exc)) from exc
        return TaskRunResult(
            task.id, task.name, output.stdout.decode(TASK_ENCODING, errors="replace"),
            output.stderr.decode(TASK_ENCODING, errors="replace"), time.monotonic() - started, output.return_code,
        )
