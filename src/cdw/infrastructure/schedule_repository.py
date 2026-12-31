"""Schedule definitions, occurrence cursors and workflow history in SQLite."""

from __future__ import annotations

from datetime import timezone
import json
from uuid import uuid4

from cdw.infrastructure.history import HistoryRetention
from cdw.infrastructure.definition_edits import check_removal, require_current, snapshot
from cdw.domain.contracts import CdwError, ErrorCode
from cdw.domain.schedules import (
    ScheduleData, RunRequest, ScheduleDefinition, ScheduleEntry, WorkflowDefinition, WorkflowRun,
    WorkflowRunState, aware_datetime,
)
from cdw.config import DEFAULT_HISTORY_LIMIT
from cdw.infrastructure.schedule_clock import ScheduleClock
from cdw.infrastructure.metadata_database import MetadataDatabase
from cdw.i18n import tr


class ScheduleRepository:
    BEGIN_WRITE_SQL = "BEGIN IMMEDIATE"
    SAVE_WORKFLOW_SQL = """INSERT INTO workflows VALUES (?,?,?) ON CONFLICT(id)
        DO UPDATE SET name=excluded.name, definition=excluded.definition"""
    SAVE_SCHEDULE_SQL = """INSERT INTO schedules VALUES (?,?,?,?,?) ON CONFLICT(id)
        DO UPDATE SET name=excluded.name, workflow_id=excluded.workflow_id,
        definition=excluded.definition, next_run_at=excluded.next_run_at"""
    GET_WORKFLOW_SQL = "SELECT definition FROM workflows WHERE id=?"
    LIST_WORKFLOWS_SQL = "SELECT definition FROM workflows ORDER BY name COLLATE NOCASE"
    DELETE_WORKFLOW_SQL = "DELETE FROM workflows WHERE id=?"
    WORKFLOW_REFERENCED_SQL = "SELECT EXISTS(SELECT 1 FROM schedules WHERE workflow_id=?)"
    SCHEDULE_ENTRY_SQL = """
        SELECT s.definition, s.next_run_at, r.*
        FROM schedules AS s LEFT JOIN workflow_runs AS r ON r.rowid = (
            SELECT rowid FROM workflow_runs WHERE schedule_id=s.id
            ORDER BY scheduled_at DESC, rowid DESC LIMIT 1
        )"""
    GET_SCHEDULE_SQL = SCHEDULE_ENTRY_SQL + " WHERE s.id=?"
    LIST_SCHEDULES_SQL = SCHEDULE_ENTRY_SQL + " ORDER BY s.name COLLATE NOCASE"
    DELETE_SCHEDULE_SQL = "DELETE FROM schedules WHERE id=?"
    SCHEDULE_WORKFLOW_SQL = "SELECT workflow_id FROM schedules WHERE id=?"
    DUE_SQL = "SELECT * FROM schedules WHERE next_run_at IS NOT NULL AND next_run_at<=? ORDER BY next_run_at,id"
    ADVANCE_SQL = "UPDATE schedules SET next_run_at=? WHERE id=?"
    INSERT_RUN_SQL = """INSERT INTO workflow_runs
        (id,workflow_id,workflow_name,schedule_id,scheduled_at,state,finished_at,details)
        VALUES (?,?,?,?,?,?,?,?)"""
    START_RUN_SQL = "UPDATE workflow_runs SET state=?,started_at=? WHERE id=? AND state=?"
    FINISH_RUN_SQL = """UPDATE workflow_runs SET state=?,finished_at=?,collection_run_id=?,details=?,stdout=?,stderr=?
        WHERE id=? AND state IN (?,?)"""
    GET_RUN_SQL = "SELECT * FROM workflow_runs WHERE id=?"
    LIST_RUNS_SQL = "SELECT * FROM workflow_runs ORDER BY scheduled_at DESC,rowid DESC LIMIT ?"
    LIST_SCHEDULE_RUNS_SQL = "SELECT * FROM workflow_runs WHERE schedule_id=? ORDER BY scheduled_at DESC,rowid DESC LIMIT ?"
    RECOVER_SQL = "UPDATE workflow_runs SET state=?,finished_at=?,details=? WHERE state IN (?,?)"
    MAX_HISTORY_LIMIT = 1000

    def __init__(self, database: MetadataDatabase, *, clock=ScheduleClock):
        self._clock = clock
        self.database = database

    @staticmethod
    def _json(value):
        return json.dumps(value.to_dict(), ensure_ascii=False)

    @staticmethod
    def _decode(model, value):
        try:
            return snapshot(model.from_dict(json.loads(value)), value)
        except (ValueError, TypeError, KeyError) as exc:
            raise CdwError(ErrorCode.STORAGE_FAILED, tr("schedule.invalid_saved_definition")) from exc

    @staticmethod
    def _run(row):
        return WorkflowRun.from_dict(dict(row))

    def _entry(self, row):
        fields = dict(row)
        definition = self._decode(ScheduleDefinition, fields.pop("definition"))
        next_run_at = fields.pop("next_run_at")
        return ScheduleEntry(definition, next_run_at, WorkflowRun.from_dict(fields) if fields["id"] else None)

    def _write_workflow(self, connection, workflow, validate):
        require_current(connection, "workflows", workflow)
        # Validate the task after reserving the writer so it cannot be deleted before commit.
        validate(workflow)
        raw = self._json(workflow)
        connection.execute(self.SAVE_WORKFLOW_SQL, (workflow.id, workflow.name, raw))
        return snapshot(workflow, raw)

    def _write_schedule(self, connection, schedule, next_run_at):
        require_current(connection, "schedules", schedule)
        connection.execute(self.SAVE_SCHEDULE_SQL, (schedule.id, schedule.name, schedule.workflow_id,
                                                    self._json(schedule), next_run_at))
        return self._entry(connection.execute(self.GET_SCHEDULE_SQL, (schedule.id,)).fetchone())

    def save_workflow(self, workflow, validate):
        with self.database.connect() as connection:
            connection.execute(self.BEGIN_WRITE_SQL)
            return self._write_workflow(connection, workflow, validate)

    def save_schedule(self, schedule, next_run_at, validate):
        with self.database.connect() as connection:
            connection.execute(self.BEGIN_WRITE_SQL)
            row = connection.execute(self.GET_WORKFLOW_SQL, (schedule.workflow_id,)).fetchone()
            if row is None:
                raise CdwError(ErrorCode.NOT_FOUND, tr("schedule.workflow_missing"))
            validate(self._decode(WorkflowDefinition, row[0]))
            return self._write_schedule(connection, schedule, next_run_at)

    def save_bundle(self, workflow, schedule, next_run_at, validate):
        with self.database.connect() as connection:
            connection.execute(self.BEGIN_WRITE_SQL)
            self._write_workflow(connection, workflow, validate)
            return self._write_schedule(connection, schedule, next_run_at)

    def list_workflows(self):
        with self.database.connect() as connection:
            return [self._decode(WorkflowDefinition, row[0]) for row in connection.execute(self.LIST_WORKFLOWS_SQL)]

    def get_workflow(self, workflow_id):
        with self.database.connect() as connection:
            row = connection.execute(self.GET_WORKFLOW_SQL, (workflow_id,)).fetchone()
        if row is None:
            raise CdwError(ErrorCode.NOT_FOUND, tr("schedule.workflow_missing"))
        return self._decode(WorkflowDefinition, row[0])

    def delete_workflow(self, workflow_id):
        with self.database.connect() as connection:
            connection.execute(self.BEGIN_WRITE_SQL)
            if connection.execute(self.WORKFLOW_REFERENCED_SQL, (workflow_id,)).fetchone()[0]:
                raise CdwError(ErrorCode.STORAGE_FAILED, tr("schedule.workflow_in_use"))
            connection.execute(self.DELETE_WORKFLOW_SQL, (workflow_id,))

    def dashboard(self, limit):
        """Read both grids in one SQLite snapshot, excluding command data and full logs."""
        if type(limit) is not int or not 1 <= limit <= self.MAX_HISTORY_LIMIT:
            raise ValueError(tr("schedule.invalid_history_limit"))
        with self.database.connect() as connection:
            connection.execute("BEGIN")
            rows = connection.execute("""
                SELECT s.definition, s.next_run_at, r.id, r.workflow_id, r.workflow_name, r.schedule_id,
                       r.scheduled_at, r.started_at, r.finished_at, r.state
                FROM schedules s LEFT JOIN workflow_runs r ON r.rowid = (
                    SELECT rowid FROM workflow_runs WHERE schedule_id=s.id
                    ORDER BY scheduled_at DESC, rowid DESC LIMIT 1
                ) ORDER BY s.name COLLATE NOCASE""")
            entries = [self._entry(row) for row in rows]
            rows = connection.execute("""
                SELECT id,workflow_id,workflow_name,schedule_id,scheduled_at,started_at,finished_at,
                       state,substr(details,1,512) AS details
                FROM workflow_runs ORDER BY scheduled_at DESC,rowid DESC LIMIT ?""", (limit,))
            history = [self._run(row) for row in rows]
            workflows = {item.id: item for item in
                         (self._decode(WorkflowDefinition, row[0]) for row in connection.execute(self.LIST_WORKFLOWS_SQL))}
            tasks = dict(connection.execute("SELECT id,name FROM workspace_tasks"))
        return ScheduleData(entries, history, workflows, tasks)

    def list_schedules(self):
        with self.database.connect() as connection:
            return [self._entry(row) for row in connection.execute(self.LIST_SCHEDULES_SQL)]

    def get_schedule(self, schedule_id):
        with self.database.connect() as connection:
            row = connection.execute(self.GET_SCHEDULE_SQL, (schedule_id,)).fetchone()
            if row is None:
                raise CdwError(ErrorCode.NOT_FOUND, tr("schedule.schedule_missing"))
            return self._entry(row)

    def delete_schedule(self, schedule_id, *, delete_unused_workflow=False, expected=None):
        with self.database.connect() as connection:
            connection.execute(self.BEGIN_WRITE_SQL)
            check_removal(connection, "schedules", schedule_id, expected)
            row = connection.execute(self.SCHEDULE_WORKFLOW_SQL, (schedule_id,)).fetchone()
            connection.execute(self.DELETE_SCHEDULE_SQL, (schedule_id,))
            if row is not None and delete_unused_workflow:
                workflow_id = row["workflow_id"]
                if not connection.execute(self.WORKFLOW_REFERENCED_SQL, (workflow_id,)).fetchone()[0]:
                    connection.execute(self.DELETE_WORKFLOW_SQL, (workflow_id,))

    def _insert_request(self, connection, request, *, state=WorkflowRunState.QUEUED, finished_at=None, details=""):
        row = connection.execute(self.GET_WORKFLOW_SQL, (request.workflow_id,)).fetchone()
        if row is None:
            raise CdwError(ErrorCode.NOT_FOUND, tr("schedule.workflow_missing"))
        workflow = self._decode(WorkflowDefinition, row[0])
        connection.execute(self.INSERT_RUN_SQL, (request.id, workflow.id, workflow.name,
                                               request.schedule_id, request.scheduled_at,
                                               state.value, finished_at, details))

    def claim_due(self, now):
        timestamp = now.astimezone(timezone.utc).isoformat()
        requests = []
        with self.database.connect() as connection:
            # Avoid reserving SQLite's writer lock on every idle timer tick.
            if connection.execute("SELECT 1 FROM schedules WHERE next_run_at<=? LIMIT 1",
                                  (timestamp,)).fetchone() is None:
                return requests
            connection.execute(self.BEGIN_WRITE_SQL)
            for row in connection.execute(self.DUE_SQL, (timestamp,)).fetchall():
                schedule = self._decode(ScheduleDefinition, row["definition"])
                if not schedule.enabled:
                    connection.execute(self.ADVANCE_SQL, (None, schedule.id))
                    continue
                due = self._clock.latest_due(schedule.trigger, aware_datetime(row["next_run_at"]), now)
                if due is None:
                    continue
                following = self._clock.next_after(schedule.trigger, now)
                connection.execute(self.ADVANCE_SQL, (following.isoformat() if following else None, schedule.id))
                request = RunRequest(str(uuid4()), schedule.workflow_id, schedule.id, due.isoformat())
                if (now - due).total_seconds() <= schedule.misfire_grace_seconds:
                    self._insert_request(connection, request)
                    requests.append(request)
                else:
                    self._insert_request(connection, request, state=WorkflowRunState.SKIPPED_MISFIRE,
                                         finished_at=timestamp, details=tr("schedule.misfire_details"))
            HistoryRetention.trim(connection, "workflow_runs")
        return requests

    def create_manual_run(self, workflow_id, now):
        request = RunRequest(str(uuid4()), workflow_id, None, now.astimezone(timezone.utc).isoformat())
        with self.database.connect() as connection:
            self._insert_request(connection, request)
        return request

    def start_run(self, request, now):
        with self.database.connect() as connection:
            changed = connection.execute(self.START_RUN_SQL, (WorkflowRunState.RUNNING.value,
                now.astimezone(timezone.utc).isoformat(), request.id, WorkflowRunState.QUEUED.value)).rowcount
            if not changed:
                raise CdwError(ErrorCode.STORAGE_FAILED, tr("schedule.run_already_started"))
        return self.get_run(request.id)

    def finish_run(self, run_id, state, *, collection_run_id=None, details="", stdout="", stderr="", now):
        if not isinstance(state, WorkflowRunState) or state in (WorkflowRunState.QUEUED, WorkflowRunState.RUNNING):
            raise ValueError(tr("schedule.invalid_run_state"))
        with self.database.connect() as connection:
            connection.execute(self.FINISH_RUN_SQL, (state.value, now.astimezone(timezone.utc).isoformat(),
                collection_run_id, details, stdout, stderr, run_id,
                WorkflowRunState.QUEUED.value, WorkflowRunState.RUNNING.value))
            row = connection.execute(self.GET_RUN_SQL, (run_id,)).fetchone()
            if row is None:
                raise CdwError(ErrorCode.NOT_FOUND, tr("schedule.run_missing"))
            HistoryRetention.trim(connection, "workflow_runs")
        return self._run(row)

    def get_run(self, run_id):
        with self.database.connect() as connection:
            row = connection.execute(self.GET_RUN_SQL, (run_id,)).fetchone()
        if row is None:
            raise CdwError(ErrorCode.NOT_FOUND, tr("schedule.run_missing"))
        return self._run(row)

    def list_runs(self, limit=DEFAULT_HISTORY_LIMIT, schedule_id=None):
        if type(limit) is not int or not 1 <= limit <= self.MAX_HISTORY_LIMIT:
            raise ValueError(tr("schedule.invalid_history_limit"))
        with self.database.connect() as connection:
            rows = (connection.execute(self.LIST_RUNS_SQL, (limit,)) if schedule_id is None
                    else connection.execute(self.LIST_SCHEDULE_RUNS_SQL, (schedule_id, limit)))
            return [self._run(row) for row in rows]

    def recover_interrupted(self, now):
        with self.database.connect() as connection:
            count = connection.execute(self.RECOVER_SQL, (WorkflowRunState.INTERRUPTED.value,
                now.astimezone(timezone.utc).isoformat(), tr("schedule.interrupted_details"),
                WorkflowRunState.QUEUED.value, WorkflowRunState.RUNNING.value)).rowcount
            HistoryRetention.trim(connection, "workflow_runs")
            return count
