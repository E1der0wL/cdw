"""Compose execution services and coordinate the local server lifecycle."""

import os
import threading
import time

from cdw.domain.schedules import ScheduleDashboard
from cdw.application.service import ApplicationService
from cdw.application.tasks import TaskService
from cdw.application.scheduling import SchedulingService
from cdw.domain.contracts import CdwError, ErrorCode
from cdw.domain.remote import RemoteApi
from cdw.domain.workspace import QuerySnapshot
from cdw.domain.schedules import WorkflowRunState
from cdw.infrastructure.database_worker import DatabaseWorker
from cdw.infrastructure.plan_engine import build_plan_engine
from cdw.infrastructure.schedule_repository import ScheduleRepository
from cdw.i18n import tr
from cdw.server.jobs import JobQueue, utc_now
from cdw.application.interactive import Reservations
from cdw.server.operations import ClientOperations, WorkflowRunner
from cdw.server.sessions import SessionResults


class Runtime:
    JOB_WORKERS = 4
    TICK_SECONDS = 0.25
    RETAINED_JOBS = 128
    MAX_PENDING_JOBS = 64
    SESSION_IDLE_SECONDS = 600
    SESSION_CLEANUP_SECONDS = 30
    CLOSED_SESSION_SECONDS = 60
    UNCLAIMED_RESULT_SECONDS = 600

    def __init__(self, config, *, scheduler=False):
        self.config = config
        self.started_at = utc_now()
        self._stopping = threading.Event()
        self.service = ApplicationService(config, store=DatabaseWorker())
        self._results = SessionResults(lambda key: self.service.release_result(key))
        engine = build_plan_engine(self.service.metadata, config)
        self.tasks = TaskService(config, database=self.service.database, metadata=self.service.metadata,
                                 plan_engine=engine)
        self.schedules = None
        self._queue = JobQueue(self._results, self.service.interrupt_query, workers=self.JOB_WORKERS,
                               limit=self.MAX_PENDING_JOBS, retained=self.RETAINED_JOBS)
        reservations = Reservations()
        self._operations = None
        self._scheduler = None
        self.service.recover()
        if scheduler:
            self.schedules = SchedulingService(repository=ScheduleRepository(self.service.database),
                                               get_task=self.tasks.get_task)
            self._workflows = WorkflowRunner(self.tasks, self.schedules, self._queue, reservations)
            self.schedules.recover_interrupted()
            self._scheduler = threading.Thread(target=self._tick, name="cdw-scheduler", daemon=True)
            self._scheduler.start()
        else:
            self._operations = ClientOperations(self.service, self.tasks, self._queue, reservations)
        self._maintenance = threading.Thread(target=self._maintain, name="cdw-maintenance", daemon=True)
        self._maintenance.start()

    def status(self):
        return {"running": not self._stopping.is_set(), "pid": os.getpid(), "started_at": self.started_at,
                "data_directory": str(self.config.data_directory),
                "active_runs": len(self._queue.active_sessions())}

    def dispatch(self, method, arguments, keywords, session):
        if method == "status":
            return self.status()
        if self._scheduler is not None:
            return self._dispatch_schedule(method, arguments, keywords)
        if method == "close_session":
            return self.close_session(session)
        self._results.touch(session)
        if method == "heartbeat":
            return None
        if method == "clear_preview":
            return self.tasks.clear_preview(session)
        if method == "job":
            return self._queue.view(arguments[0], session)
        if method == "forget_job":
            return self._queue.forget(arguments[0], session, keywords.get("received", True))
        if method == "cancel":
            return self._queue.cancel(arguments[0], session)
        if self._stopping.is_set():
            raise CdwError(ErrorCode.INTERNAL, tr("server.stopping"))
        if method == "submit":
            return self._operations.submit(arguments[0], arguments[1], arguments[2], session)
        return self._dispatch_service(method, arguments, keywords, session)

    def _dispatch_schedule(self, method, arguments, keywords):
        if self._stopping.is_set():
            raise CdwError(ErrorCode.INTERNAL, tr("server.stopping"))
        if method == "schedule_dashboard":
            return ScheduleDashboard(self.status(), self.schedules.dashboard(arguments[0]))
        if method == "run_workflow":
            request = self.schedules.create_manual_run(arguments[0])
            try:
                self._workflows.launch(request)
            except Exception as error:
                self.schedules.finish_run(request.id, WorkflowRunState.TASK_FAILED, details=str(error))
                raise
            return request.id
        prefix, _, name = method.partition(".")
        if prefix == "schedules" and name in RemoteApi.SCHEDULE_METHODS:
            return getattr(self.schedules, name)(*arguments, **keywords)
        raise CdwError(ErrorCode.NOT_FOUND, method)

    def _dispatch_service(self, method, arguments, keywords, session):
        prefix, _, name = method.partition(".")
        if method == "service.release_result":
            self._results.release(session, arguments[0] if arguments else keywords["snapshot_id"])
            return None
        for namespace, allowed, service in (
            ("service", RemoteApi.SERVICE_METHODS, self.service),
            ("tasks", RemoteApi.TASK_METHODS, self.tasks),
        ):
            if prefix == namespace and name in allowed:
                return getattr(service, name)(*arguments, **keywords)
        raise CdwError(ErrorCode.NOT_FOUND, method)

    def delivery_failed(self, view, session):
        # The queue record can be evicted while the socket is sending.
        self._queue.forget(view.id, session, received=True)
        if isinstance(view.result, QuerySnapshot):
            self._results.discard(view.result.id)

    def close_session(self, session):
        self.tasks.clear_preview(session)
        self._queue.close_session(session)

    def _expire_sessions(self):
        now = time.monotonic()
        self._queue.expire_unclaimed(now - self.UNCLAIMED_RESULT_SECONDS)
        active = set(self._queue.active_sessions())
        for session in self._results.expired(now, self.SESSION_IDLE_SECONDS, self.CLOSED_SESSION_SECONDS, active):
            self.close_session(session)

    def _maintain(self):
        # Cleanup may queue behind long SQL. Keep timer-based dispatch independent.
        while not self._stopping.wait(self.SESSION_CLEANUP_SECONDS):
            try:
                self._expire_sessions()
            except Exception as error:
                print(tr("server.scheduler_error").format(details=str(error)), flush=True)

    def _tick(self):
        while not self._stopping.wait(self.TICK_SECONDS):
            try:
                for request in self.schedules.due_runs():
                    try:
                        self._workflows.launch(request)
                    except Exception as error:
                        self.schedules.finish_run(request.id, WorkflowRunState.TASK_FAILED, details=str(error))
            except Exception as error:
                # Keep the timer alive; diagnostics are captured in the server log.
                print(tr("server.scheduler_error").format(details=str(error)), flush=True)

    def request_stop(self):
        self._stopping.set()
        self._queue.stop()

    def close(self):
        self.request_stop()
        if self._scheduler is not None:
            self._scheduler.join()
        self._maintenance.join()
        self._queue.close()
        self.service.close()
