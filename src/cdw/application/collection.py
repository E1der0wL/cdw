"""Orchestrate one captured command and its journal, independently of UI and DB adapters."""

from __future__ import annotations

from datetime import datetime, timezone
from contextlib import AbstractContextManager
import threading
import time
from typing import Callable, Protocol
from uuid import uuid4

from cdw.domain.contracts import (
    CdwError, CollectionResult, ErrorCode, MEMORY_STORAGE_KEY, Preset, Progress,
    RunRecord, RunState, StorageMode, StorageTarget,
)
from cdw.application.ports import CommandRunner, OutputFrame, OutputReader
from cdw.i18n import tr


class RunJournal(Protocol):
    def own_run(self, run_id: str) -> AbstractContextManager: ...
    def start_run(self, run_id: str, preset: Preset, timestamp: str) -> None: ...
    def set_stage(self, run_id: str, state: RunState) -> None: ...
    def finish_run(self, run_id: str, state: RunState, timestamp: str, *, rows: int | None,
                   elapsed: float | None, error_code: str | None = None,
                   details: str = "", stderr: str = "") -> None: ...
    def defer_recovery(self, run_id: str, details: str) -> None: ...
    def pending_runs(self) -> list[RunRecord]: ...


class CollectionStore(Protocol):
    def write(self, preset: Preset, frame: OutputFrame, run_id: str, units) -> tuple[int, int]: ...
    def committed(self, target: StorageTarget, run_id: str) -> tuple[int, int] | None: ...


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class CollectionService:
    STAGE_MESSAGES = {
        RunState.RUNNING: tr('application.service.stage_messages'),
        RunState.PARSING: tr('application.service.stage_messages_2'),
        RunState.SAVING: tr('application.service.stage_messages_3'),
    }
    RECOVERED_MESSAGE = tr('application.service.recovered_message')
    INTERRUPTED_MESSAGE = tr('application.service.interrupted_message')

    def __init__(self, journal: RunJournal, store: CollectionStore, runner: CommandRunner, parser: OutputReader):
        self._journal = journal
        self._store = store
        self._runner = runner
        self._parser = parser
        self._deferred: dict[str, RunRecord] = {}

    def recover(self) -> None:
        self._reconcile(self._journal.pending_runs())

    def retry_recovery(self) -> None:
        # Only revisit interrupted startup records. New runs may currently be writing.
        self._reconcile(tuple(self._deferred.values()))

    def _reconcile(self, runs) -> None:
        for run in runs:
            commit = None
            if run.state is RunState.SAVING and run.storage_key != MEMORY_STORAGE_KEY:
                try:
                    target = StorageTarget(StorageMode.FILE, run.storage_key)
                    commit = self._store.committed(target, run.id)
                except (CdwError, OSError) as error:
                    # Only a successful lookup can establish that no commit exists.
                    details = getattr(error, "details", "") or str(error)
                    if run.id not in self._deferred:
                        self._journal.defer_recovery(run.id, details)
                    self._deferred[run.id] = run
                    continue
            self._journal.finish_run(
                run.id, RunState.SUCCEEDED if commit else RunState.INTERRUPTED, utc_now(),
                rows=commit[0] if commit else None, elapsed=None,
                details=self.RECOVERED_MESSAGE if commit else self.INTERRUPTED_MESSAGE,
            )
            self._deferred.pop(run.id, None)

    def collect(self, preset: Preset, cancel: threading.Event | None = None,
                on_progress: Callable[[Progress], None] | None = None) -> CollectionResult:
        """Run one captured definition even if the saved preset is edited later."""
        run_id = str(uuid4())
        with self._journal.own_run(run_id):
            return self._collect(run_id, preset, cancel, on_progress)

    def _collect(self, run_id, preset, cancel, on_progress):
        cancellation = cancel if cancel is not None else threading.Event()
        started = time.monotonic()
        stderr = ""
        self._journal.start_run(run_id, preset, utc_now())

        def stage(state: RunState) -> None:
            if cancellation.is_set():
                raise CdwError(ErrorCode.CANCELLED)
            if state is not RunState.RUNNING:  # start_run has already recorded this state.
                self._journal.set_stage(run_id, state)
                if cancellation.is_set():
                    raise CdwError(ErrorCode.CANCELLED)
            if on_progress:
                on_progress(Progress(run_id, state, self.STAGE_MESSAGES[state]))

        try:
            stage(RunState.RUNNING)
            rules = self._parser.load_rules(preset)
            output = self._runner.run(preset.command, cancellation)
            stderr = output.stderr.decode(preset.encoding, errors="replace")
            stage(RunState.PARSING)
            frame, units = self._parser.parse_with_units(output.stdout, preset, rules)
            stage(RunState.SAVING)
            inserted, total = self._store.write(preset, frame, run_id, units)
            elapsed = time.monotonic() - started
            # Keep SAVING if metadata completion fails: recover() reconciles the
            # authoritative DuckDB commit instead of rerunning an append.
        except CdwError as exc:
            state = RunState.CANCELLED if exc.code is ErrorCode.CANCELLED else RunState.FAILED
            self._journal.finish_run(run_id, state, utc_now(), rows=None,
                                     elapsed=time.monotonic() - started,
                                     error_code=exc.code.value, details=str(exc) + "\n" + exc.details,
                                     stderr=stderr)
            raise
        except Exception as exc:
            self._journal.finish_run(run_id, RunState.FAILED, utc_now(), rows=None,
                                     elapsed=time.monotonic() - started,
                                     error_code=ErrorCode.INTERNAL.value, details=str(exc), stderr=stderr)
            raise CdwError(ErrorCode.INTERNAL, str(exc)) from exc
        finished_at = utc_now()
        self._journal.finish_run(run_id, RunState.SUCCEEDED, finished_at, rows=inserted,
                                 elapsed=elapsed, stderr=stderr)
        return CollectionResult(run_id, inserted, total, elapsed, stderr, finished_at)
