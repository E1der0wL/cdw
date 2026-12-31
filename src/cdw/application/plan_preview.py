"""Retain captured source tables per editor, independently of task execution."""
import threading
from typing import Protocol

from cdw.domain.contracts import CdwError, ErrorCode
from cdw.domain.plans import TaskPlan


class PreviewEngine(Protocol):
    def capture(self, sources, cancel, *, frames): ...
    def evaluate(self, plan, inputs, cancel, *, preview, source_index, schema_only=False, required=None): ...


class PlanExecutor(PreviewEngine, Protocol):
    """One backend for editor previews and actual runs, including file delivery."""

    def capture(self, sources, cancel, *, frames=None, run_id=None, started=None): ...
    def evaluate(self, plan, inputs, cancel, *, preview=False, saving=None, source_index=0, database=None,
                 schema_only=False, run_id=None, clock=None, required=None, command_progress=None): ...


class PlanPreviews:
    def __init__(self, engine: PreviewEngine, required_relations):
        self._plans = engine
        self.required_relations = required_relations
        self._lock = threading.Lock()
        self._previews = {}

    def preview_plan(self, plan, refresh=False, source_index=0, schema_only=False, *, cancel=None, session=None, final_only=False):
        cancel = cancel or threading.Event()
        required = self.required_relations(plan) if final_only else None
        sources = tuple(s for s in plan.sources if required is None or s.alias.casefold() in required)
        inputs = self._capture(plan, sources, cancel, session, refresh)
        return self._plans.evaluate(plan, inputs, cancel, preview=True, source_index=source_index,
                                    schema_only=schema_only, required=required)

    def preview_source(self, plan, index, cancel, session=None):
        """Load a single input on demand, preserving the rest of this editor's cache."""
        source = plan.sources[index]
        inputs = self._capture(plan, (source,), cancel, session, False)
        return self._plans.evaluate(TaskPlan((source,)), inputs, cancel, preview=True, source_index=0)

    def _capture(self, plan, sources, cancel, session, refresh):
        keys = {source.key for source in plan.sources}
        with self._lock:
            if cancel.is_set():
                raise CdwError(ErrorCode.CANCELLED)
            retained = {} if refresh else {
                key: table for key, table in self._previews.get(session, {}).items() if key in keys
            }
            self._previews[session] = retained
        if all(s.key in retained for s in sources):
            return {s.alias: retained[s.key] for s in sources}
        # Only copy references to the loaded Arrow tables. A failed addition
        # must not force a second run of successful preset commands.
        frames = retained.copy()
        try:
            return self._plans.capture(sources, cancel, frames=frames)
        finally:
            with self._lock:
                # A closed editor or a newer request invalidates this capture.
                if self._previews.get(session) is retained:
                    self._previews[session] = frames

    def preview_source_rows(self, source, session=None):
        """Read the source count without materializing a second preview."""
        with self._lock:
            table = self._previews.get(session, {}).get(source.key)
            if table is None:
                raise CdwError(ErrorCode.NOT_FOUND)
            return table.num_rows

    def clear_preview(self, session=None):
        with self._lock:
            self._previews.pop(session, None)

    def clear_all(self):
        with self._lock:
            self._previews.clear()
