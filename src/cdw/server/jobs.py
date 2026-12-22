"""Bounded worker queue. Only the queue changes the state of a submitted job."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import threading
import time
from uuid import uuid4

from cdw.domain.contracts import CdwError, ErrorCode, RunState
from cdw.domain.execution import JobState, JobView
from cdw.domain.remote import JOB_POLICIES
from cdw.domain.workspace import QuerySnapshot
from cdw.i18n import tr


def utc_now():
    return datetime.now(timezone.utc).isoformat()


@dataclass
class _Job:
    view: JobView
    cancel: threading.Event
    session: str
    input_id: str | None = None
    abandoned: bool = False
    finished_at: float | None = None
    offered: bool = False


class JobQueue:
    def __init__(self, results, interrupt, *, workers, limit, retained):
        self._results = results
        self._interrupt = interrupt
        self._limit = limit
        self._retained = retained
        self._mutex = threading.RLock()
        self._jobs = {}
        self._pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="cdw-execution")

    def view(self, identifier, session):
        with self._mutex:
            job = self._jobs.get(identifier)
            if job is None or job.session != session:
                raise CdwError(ErrorCode.NOT_FOUND)
            if isinstance(job.view.result, QuerySnapshot):
                # Once handed to the transport, only a failed delivery or the
                # owning session can release this tab.
                job.offered = True
            return job.view

    def active_sessions(self):
        with self._mutex:
            return [job.session for job in self._jobs.values() if not job.view.finished]

    def submit(self, operation, work, session, *, identifier=None, input_id=None):
        identifier = identifier or str(uuid4())
        job = _Job(JobView(identifier, operation, JobState.QUEUED, utc_now()), threading.Event(), session, input_id)
        with self._mutex:
            if len(self.active_sessions()) >= self._limit:
                raise CdwError(ErrorCode.INTERNAL, tr("server.queue_full"))
            if input_id is not None:
                self._results.acquire(session, input_id)
            self._jobs[identifier] = job
            self._prune_jobs()
        try:
            self._pool.submit(self._execute, job, work)
        except Exception:
            with self._mutex:
                del self._jobs[identifier]
            if input_id is not None:
                self._results.done(input_id)
            raise
        return identifier

    def _execute(self, job, work):
        with self._mutex:
            job.view = replace(job.view, state=JobState.RUNNING)
        try:
            result = work(job.cancel, lambda progress: self._progress(job, progress))
        except Exception as error:
            self._finish(job, error=error)
        else:
            self._finish(job, result)

    def _progress(self, job, progress):
        with self._mutex:
            # Linearize entry to the non-cancellable commit with cancel().
            # No database call runs inside this lock.
            if progress is not None and progress.state is RunState.SAVING and job.cancel.is_set():
                raise CdwError(ErrorCode.CANCELLED)
            job.view = replace(job.view, progress=progress)

    def _finish(self, job, result=None, error=None):
        discard = None
        with self._mutex:
            if isinstance(result, QuerySnapshot):
                self._results.register(job.session, result.id)
                if job.abandoned:
                    discard = result.id
            if job.abandoned:
                result = None
            code = error.code if isinstance(error, CdwError) else ErrorCode.INTERNAL
            job.finished_at = time.monotonic()
            job.view = replace(job.view, state=(JobState.SUCCEEDED if error is None else
                JobState.CANCELLED if code is ErrorCode.CANCELLED else JobState.FAILED), finished_at=utc_now(),
                result=result, error_code=code.value if error else None,
                error_details=error.details if isinstance(error, CdwError) else str(error) if error else "")
            if job.abandoned:
                self._jobs.pop(job.view.id, None)
        if job.input_id:
            self._results.done(job.input_id)
        if discard:
            self._results.discard(discard)

    def forget(self, identifier, session, received):
        with self._mutex:
            job = self._jobs.get(identifier)
            if job is None or job.session != session:
                return
            if not job.view.finished:
                if not received:
                    job.abandoned = True
                return
            del self._jobs[identifier]
            result = job.view.result
        if isinstance(result, QuerySnapshot) and (not received or not job.offered):
            self._results.discard(result.id)

    def cancel(self, identifier, session):
        with self._mutex:
            job = self._jobs.get(identifier)
            if job is None or job.session != session or job.view.finished:
                return False
            policy = JOB_POLICIES.get(job.view.operation)
            if policy is not None and not policy.cancellable and job.view.state is JobState.RUNNING:
                return False
            if job.view.progress is not None and job.view.progress.state is RunState.SAVING:
                return False
            job.cancel.set()
            if policy is not None and policy.interrupt_query:
                self._interrupt(job.cancel)
            return True

    def close_session(self, session):
        with self._mutex:
            for identifier, job in tuple(self._jobs.items()):
                if job.session == session:
                    if job.view.finished:
                        del self._jobs[identifier]
                    else:
                        job.abandoned = True
        self._results.close(session)

    def _prune_jobs(self):
        # Preserve pending client results preferentially over internal history.
        excess = len(self._jobs) - self._retained
        if excess <= 0:
            return
        completed = [job for job in self._jobs.values() if job.view.finished]
        completed.sort(key=lambda job: (job.view.operation != "workflow",
                                        isinstance(job.view.result, QuerySnapshot), job.finished_at))
        for job in completed[:excess]:
            del self._jobs[job.view.id]
            if isinstance(job.view.result, QuerySnapshot) and not job.offered:
                self._pool.submit(self._results.discard, job.view.result.id)

    def expire_unclaimed(self, cutoff):
        with self._mutex:
            expired = [job for job in self._jobs.values()
                       if isinstance(job.view.result, QuerySnapshot) and not job.offered
                       and job.finished_at is not None and job.finished_at <= cutoff]
            for job in expired:
                del self._jobs[job.view.id]
        for job in expired:
            self._results.discard(job.view.result.id)

    def stop(self):
        with self._mutex:
            for job in self._jobs.values():
                if not job.view.finished:
                    job.cancel.set()
        self._interrupt()

    def close(self):
        self._pool.shutdown(wait=True)
