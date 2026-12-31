"""Orchestrate one captured command and its journal, independently of UI and DB adapters."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
from contextlib import AbstractContextManager
import logging
import threading
import time
from typing import Callable, Protocol
from uuid import uuid4

from cdw.domain.contracts import (
    CdwError, CollectionResult, ErrorCode, Preset, Progress,
    RunRecord, RunState, StorageMode, StorageTarget,
)
from cdw.domain.sql_names import MEMORY_STORAGE_KEY
from cdw.application.ports import CommandRunner, OutputFrame, OutputReader
from cdw.i18n import tr


class RunJournal(Protocol):
    def own_run(self, run_id: str) -> AbstractContextManager: ...
    def start_run(self, run_id: str, preset: Preset, timestamp: str) -> None: ...
    def set_stage(self, run_id: str, state: RunState) -> None: ...
    def finish_run(self, run_id: str, state: RunState, timestamp: str, *, rows: int | None,
                   elapsed: float | None, error_code: str | None = None,
                   details: str = "", stderr: str = "") -> None: ...
    def pending_runs(self) -> list[RunRecord]: ...


class CollectionStore(Protocol):
    def write(self, preset: Preset, frame: OutputFrame, run_id: str, units) -> tuple[int, int]: ...
    def release_receipt(self, run_id: str) -> None: ...
    def committed(self, target: StorageTarget, run_id: str) -> tuple[int, int] | None: ...


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class _PendingWrite(Exception):
    """Keep the SAVING journal entry until its receipt can be read."""


class CollectionRecovery:
    """The data commit and the history entry live in different databases."""

    def __init__(self, journal: RunJournal, store: CollectionStore):
        self.journal = journal
        self.store = store

    def write(self, preset, frame, run_id, units):
        try:
            return self.store.write(preset, frame, run_id, units)
        except Exception:
            # A cleanup or notification can fail after the transaction commits.
            # The receipt is written in the same transaction as the actual rows.
            try:
                receipt = self.store.committed(preset.storage, run_id)
            except CdwError as exc:
                if exc.code != ErrorCode.STORAGE_FAILED:
                    raise
                raise _PendingWrite from exc
            if receipt is None:
                raise
            return receipt

    def _release(self, run_id):
        try:
            self.store.release_receipt(run_id)
        except (CdwError, OSError, RuntimeError):
            # History is final. Cleanup must never cause the caller to repeat the command.
            logging.getLogger(__name__).warning("Could not clear receipt %s", run_id)

    def complete(self, result: CollectionResult, *, receipt=True) -> CollectionResult:
        for _ in range(2):
            try:
                self.journal.finish_run(result.run_id, RunState.SUCCEEDED, result.finished_at,
                                        rows=result.inserted_rows, elapsed=result.elapsed_seconds)
                if receipt:
                    self._release(result.run_id)
                return result
            except CdwError as exc:
                if exc.code != ErrorCode.STORAGE_FAILED:
                    raise
        # Never repeat a command or tell the caller to retry an already committed write.
        warning = tr("run.history_pending")
        return replace(result, stderr="\n".join(filter(None, (result.stderr, warning))))

    def recover(self):
        for run in self.journal.pending_runs():
            state, rows = RunState.INTERRUPTED, None
            details = tr("application.service.interrupted_message")
            if run.state == RunState.SAVING:
                # The absence of a receipt is inconclusive after a process restart.
                try:
                    receipt = (self.store.committed(StorageTarget(StorageMode.MEMORY, None), run.id)
                               if run.storage_key == MEMORY_STORAGE_KEY else None)
                except CdwError as exc:
                    if exc.code != ErrorCode.STORAGE_FAILED:
                        raise
                    # Keep the entry pending while the receipt store is unavailable.
                    continue
                if receipt is None:
                    state, details = RunState.UNCONFIRMED, tr("run.unconfirmed_detail")
                else:
                    state, rows, details = RunState.SUCCEEDED, receipt[0], ""
            self.journal.finish_run(run.id, state, utc_now(), rows=rows, elapsed=run.elapsed_seconds,
                                    details=details, stderr=run.stderr)
            if state == RunState.SUCCEEDED:
                self._release(run.id)


class CollectionService:
    STAGE_MESSAGES = {
        RunState.RUNNING: tr('application.service.stage_messages'),
        RunState.PARSING: tr('application.service.stage_messages_2'),
        RunState.SAVING: tr('application.service.stage_messages_3'),
    }

    def __init__(self, journal: RunJournal, store: CollectionStore, runner: CommandRunner, parser: OutputReader,
                 bind_environment: Callable[[Preset], Preset]):
        self._bind_environment = bind_environment
        self._journal = journal
        self._runner = runner
        self._parser = parser
        self._recovery = CollectionRecovery(journal, store)

    def recover(self) -> None:
        self._recovery.recover()

    def collect(self, preset: Preset, cancel: threading.Event | None = None,
                on_progress: Callable[[Progress], None] | None = None) -> CollectionResult:
        """Run one captured definition even if the saved preset is edited later."""
        run_id = str(uuid4())
        with self._journal.own_run(run_id):
            result, _, _ = self._collect(run_id, preset, cancel, on_progress, publish=True)
            return result

    def capture(self, preset, cancel):
        """Journal a private input without publishing a workspace table."""
        run_id = str(uuid4())
        with self._journal.own_run(run_id):
            return self._collect(run_id, preset, cancel, None, publish=False)

    def _collect(self, run_id, preset, cancel, on_progress, *, publish):
        cancellation = cancel if cancel is not None else threading.Event()
        started = time.monotonic()
        started_at = utc_now()
        self._journal.start_run(run_id, preset, started_at)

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
            preset = self._bind_environment(preset)
            rules = self._parser.load_rules(preset)
            output = self._runner.run(preset.command, cancellation)
            stderr = output.stderr.decode(preset.encoding, errors="replace")
            stage(RunState.PARSING)
            options = dict(run_id=run_id, started=started_at) if preset.parsing.calculations else {}
            commands = [s.name for s in preset.parsing.calculations if s.mode == "command"]
            if commands:
                def report(name, done, total):
                    if on_progress:
                        message = tr("command.progress").format(name=name, done=done, total=total)
                        percent = 50 + 25 * (commands.index(name) * total + done) // (len(commands) * total)
                        on_progress(Progress(run_id, RunState.PARSING, message, percent))
                options.update(cancel=cancellation, command_progress=report)
            frame, units = self._parser.parse_with_units(output.stdout, preset, rules, **options)
            if publish:
                stage(RunState.SAVING)
                inserted, total = self._recovery.write(preset, frame, run_id, units)
            else:
                if cancellation.is_set():
                    raise CdwError(ErrorCode.CANCELLED)
                inserted = total = frame.height
            elapsed = time.monotonic() - started
        except _PendingWrite as exc:
            raise CdwError(ErrorCode.STORAGE_FAILED, tr("run.receipt_pending")) from exc
        except CdwError as exc:
            state = RunState.CANCELLED if exc.code is ErrorCode.CANCELLED else RunState.FAILED
            self._journal.finish_run(run_id, state, utc_now(), rows=None,
                                     elapsed=time.monotonic() - started,
                                     error_code=exc.code.value, details=str(exc))
            raise
        except Exception as exc:
            self._journal.finish_run(run_id, RunState.FAILED, utc_now(), rows=None,
                                     elapsed=time.monotonic() - started,
                                     error_code=ErrorCode.INTERNAL.value, details=str(CdwError(ErrorCode.INTERNAL)))
            raise CdwError(ErrorCode.INTERNAL, str(exc)) from exc
        result = CollectionResult(run_id, inserted, total, elapsed, stderr, utc_now(), preset.table_name)
        return self._recovery.complete(result, receipt=publish), frame, units
