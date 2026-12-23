"""Scheduling use cases; the server supplies the timer and execution worker."""

from dataclasses import replace
from datetime import datetime, timezone, tzinfo
from typing import Protocol

from cdw.domain.schedules import (
    RunRequest, ScheduleDefinition, ScheduleEntry, TriggerSpec, WorkflowDefinition, WorkflowRun, WorkflowRunState,
)
from cdw.application.schedule_defaults import default_clock, default_repository
from cdw.config import DEFAULT_HISTORY_LIMIT
from cdw.i18n import tr


class RecurrenceClock(Protocol):
    def zone(self, name: str) -> tzinfo: ...
    def local_datetime(self, value: str, zone_name: str) -> datetime: ...
    def next_after(self, trigger: TriggerSpec, after: datetime, *, inclusive: bool = False) -> datetime | None: ...
    def latest_due(self, trigger: TriggerSpec, first_due: datetime, now: datetime) -> datetime | None: ...


class ScheduleStore(Protocol):
    def list_workflows(self) -> list[WorkflowDefinition]: ...
    def get_workflow(self, workflow_id: str) -> WorkflowDefinition: ...
    def save_workflow(self, workflow: WorkflowDefinition) -> WorkflowDefinition: ...
    def delete_workflow(self, workflow_id: str) -> None: ...
    def dashboard(self, limit: int) -> tuple: ...
    def list_schedules(self) -> list[ScheduleEntry]: ...
    def get_schedule(self, schedule_id: str) -> ScheduleEntry: ...
    def save_schedule(self, schedule: ScheduleDefinition, next_run_at: str | None) -> ScheduleEntry: ...
    def save_bundle(self, workflow: WorkflowDefinition, schedule: ScheduleDefinition,
                    next_run_at: str | None) -> ScheduleEntry: ...
    def delete_schedule(self, schedule_id: str, *, delete_unused_workflow: bool = False) -> None: ...
    def claim_due(self, now: datetime) -> list[RunRequest]: ...
    def create_manual_run(self, workflow_id: str, now: datetime) -> RunRequest: ...
    def start_run(self, request: RunRequest, now: datetime) -> WorkflowRun: ...
    def finish_run(self, run_id, state, *, collection_run_id=None, details="", stdout="", stderr="", now) -> WorkflowRun: ...
    def recover_interrupted(self, now: datetime) -> int: ...
    def list_runs(self, limit: int, schedule_id: str | None) -> list[WorkflowRun]: ...
    def get_run(self, run_id: str) -> WorkflowRun: ...


class ScheduleTimes:
    """Translate between UI wall times and the UTC instants stored by schedules."""

    def __init__(self, clock: RecurrenceClock = default_clock):
        self._clock = clock

    def to_local(self, instant: datetime, zone_name: str) -> datetime:
        return instant.astimezone(self._clock.zone(zone_name))

    def to_utc(self, text: str, zone_name: str) -> datetime:
        return self._clock.local_datetime(text, zone_name)


class SchedulingService:

    def __init__(self, database=None, *, get_preset, get_task, clock: RecurrenceClock = default_clock,
                 repository: ScheduleStore | None = None):
        if repository is None and database is None:
            raise TypeError("SchedulingService requires a repository or a database")
        self._repository = repository if repository is not None else default_repository(database, clock)
        self._clock = clock
        self._get_preset = get_preset
        self._get_task = get_task

    @staticmethod
    def _now(now):
        value = now if now is not None else datetime.now(timezone.utc)
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError(tr("schedule.invalid_datetime"))
        return value.astimezone(timezone.utc)

    def _validate_workflow(self, workflow):
        if workflow.preset_id is not None:
            self._get_preset(workflow.preset_id)
        if workflow.task_id is not None:
            task = self._get_task(workflow.task_id)
            if not workflow.preset_id and task.requires_input and not task.plan:
                raise ValueError(tr("plan.invalid"))
            if workflow.preset_id and getattr(task, "plan", None):
                raise ValueError(tr("plan.invalid"))

    def _next_run(self, schedule, now):
        self._clock.zone(schedule.trigger.timezone)
        if not schedule.enabled:
            return None
        upcoming = self._clock.next_after(schedule.trigger, now, inclusive=True)
        if upcoming is None:
            raise ValueError(tr("schedule.once_in_past"))
        return upcoming.isoformat()

    def list_workflows(self):
        return self._repository.list_workflows()

    def get_workflow(self, workflow_id):
        return self._repository.get_workflow(workflow_id)

    def save_workflow(self, workflow):
        self._validate_workflow(workflow)
        return self._repository.save_workflow(workflow)

    def delete_workflow(self, workflow_id):
        self._repository.delete_workflow(workflow_id)

    def dashboard(self, limit):
        return self._repository.dashboard(limit)

    def list_schedules(self):
        return self._repository.list_schedules()

    def get_schedule(self, schedule_id):
        return self._repository.get_schedule(schedule_id)

    def save_schedule(self, schedule, *, now=None):
        self._validate_workflow(self.get_workflow(schedule.workflow_id))
        return self._repository.save_schedule(schedule, self._next_run(schedule, self._now(now)))

    def save_bundle(self, workflow, schedule, *, now=None):
        if workflow.id != schedule.workflow_id:
            raise ValueError(tr("schedule.workflow_mismatch"))
        self._validate_workflow(workflow)
        return self._repository.save_bundle(workflow, schedule, self._next_run(schedule, self._now(now)))

    def set_schedule_enabled(self, schedule_id, enabled, *, now=None):
        entry = self.get_schedule(schedule_id)
        return self.save_schedule(replace(entry.definition, enabled=enabled), now=now)

    def delete_schedule(self, schedule_id, *, delete_unused_workflow=False):
        self._repository.delete_schedule(schedule_id, delete_unused_workflow=delete_unused_workflow)

    def due_runs(self, now=None):
        return self._repository.claim_due(self._now(now))

    def create_manual_run(self, workflow_id, *, now=None):
        self._validate_workflow(self.get_workflow(workflow_id))
        return self._repository.create_manual_run(workflow_id, self._now(now))

    def start_run(self, request, *, now=None):
        return self._repository.start_run(request, self._now(now))

    def finish_run(self, run_id, state, *, collection_run_id=None, details="", stdout="", stderr="", now=None):
        return self._repository.finish_run(run_id, WorkflowRunState(state), collection_run_id=collection_run_id,
            details=details, stdout=stdout, stderr=stderr, now=self._now(now))

    def skipped_overlap(self, request, *, now=None):
        return self.finish_run(request.id, WorkflowRunState.SKIPPED_OVERLAP,
                               details=tr("schedule.overlap_details"), now=now)

    def recover_interrupted(self, *, now=None):
        return self._repository.recover_interrupted(self._now(now))

    def list_runs(self, limit=DEFAULT_HISTORY_LIMIT, schedule_id=None):
        return self._repository.list_runs(limit, schedule_id)

    def get_run(self, run_id):
        return self._repository.get_run(run_id)
