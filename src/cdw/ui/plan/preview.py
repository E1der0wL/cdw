"""Run, cancel and compare previews in a cache scoped to one plan editor."""
import threading

from qtpy.QtCore import QObject, QThreadPool, Qt, Slot

from cdw.domain.contracts import CdwError, ErrorCode
from cdw.domain.plans import TaskPlan
from cdw.i18n import tr
from cdw.ui.background import ServerAction


class PlanPreview(QObject):
    def __init__(self, editor):
        super().__init__(editor)
        self.editor = editor
        self.session = object()
        self._inspect_step = None
        self.worker = None
        self.invalidate()
        self.preferred_source = None
        self._unused = ()
        self._pending = None
        self._refresh_steps = False
        self.cancel = threading.Event()
        self.used = False

    def invalidate(self):
        self._validation = None
        self._schema_plan = None
        self._final_preview = None
        self._displayed_plan = None
        self.schemas = {}
        self.output_columns = ()
        self.output_rows = 0

    @property
    def validated(self):
        if not self.editor.sources:
            return True
        return (self._validation is not None and self._validation.sources == tuple(self.editor.sources)
                and self._validation.steps == tuple(self.editor.steps))

    def retain_sources(self):
        self.schemas = {s.alias: self.schemas[s.alias] for s in self.editor.sources if s.alias in self.schemas}

    def has_schemas(self, references, steps=None):
        if steps is not None and (not self._schema_plan or self._schema_plan.steps != tuple(steps)):
            return False
        return all(key in self.schemas for key in references)

    def refresh_after_edit(self):
        if self.worker:
            self._refresh_steps = True
        else:
            self.run_preview()

    def queue_inspection(self):
        self.editor._source_controls()
        if self.schemas:
            self._inspect_step = None
            self.editor.inspect_timer.start()

    def queue_step(self, row):
        self.editor.inspect_timer.stop()
        if not self.worker:
            self._inspect_step = row
            self.editor.inspect_timer.start()

    def inspect(self):
        if self._inspect_step is not None:
            self.preview_through(self._inspect_step)
        elif (row := self.editor.source_list.currentRow()) >= 0:
            self.inspect_source(row)

    def inspect_source(self, row):
        source = self.editor.sources[row]
        self.run_preview(steps=(), source=row, source_only=True, label=source.alias)

    def preview_through(self, row):
        steps = tuple(self.editor.steps[:row + 1])
        label = tr("plan.until_step").format(name=steps[-1]["name"])
        # Inspecting a step twice, or editing it after a click, can reuse the visible rows.
        shown = self._displayed_plan
        if (shown and self.editor.preview.model().result is not None and shown.sources == tuple(self.editor.sources)
                and shown.steps[:len(steps)] == steps
                and not any(s.get("enabled", True) for s in shown.steps[len(steps):])):
            self.show_status(label)
            return
        self.run_preview(steps=steps, label=label)

    def run_preview(self, *, refresh=False, steps=None, source=0, then=None, schema_only=False, label=None,
                    final_only=None, source_only=False):
        self.editor.inspect_timer.stop()
        if self.worker or not self.editor.sources:
            return
        try:
            preview = tuple(self.editor.steps) if steps is None else steps
            plan = TaskPlan(tuple(self.editor.sources), preview)
        except ValueError as exc:
            self.editor._set_status(str(exc))
            return
        # Editing a step validates its output. Explicit source refresh and the
        # schema browser can still request the complete set of available inputs.
        if final_only is None:
            final_only = bool(preview) and not schema_only
        self._validating = not schema_only and not source_only and (
            preview == tuple(self.editor.steps) or then is not None)
        if refresh:
            self.schemas = {}
        if refresh or (self._validating and then is None):
            self._validation = None
            self._final_preview = None
        self.used = True
        self._pending = then
        self._running_plan = plan
        self._running_source = plan.sources[source].alias if not plan.steps and steps is not None else None
        self.cancel = threading.Event()
        if label:
            self._label = label
        elif plan.steps == tuple(self.editor.steps) and not source:
            self._label = tr("plan.all_steps")
        else:
            self._label = plan.steps[-1]["name"] if plan.steps else self.editor.sources[source].alias
        if not schema_only and then is None:
            self.editor._set_status("")
            self.editor.preview.model().set_result(None)
        service = self.editor.service
        validating = self._validating
        cancel, session = self.cancel, self.session

        def preview_work():
            if source_only:
                value = service.preview_source(plan, source, cancel, session=session)
            else:
                value = service.preview_plan(plan, refresh, cancel=cancel, source_index=source,
                                             schema_only=schema_only, final_only=final_only, session=session)
            unused = service.unused_sources(plan) if validating and not cancel.is_set() else ()
            rows = None
            if validating and not cancel.is_set():
                rows = len(value[0].rows) if plan.steps else service.preview_source_rows(plan.sources[0], session=session)
            return value, unused, rows

        self.worker = ServerAction(preview_work)
        self.worker.signals.completed.connect(self._completed, Qt.QueuedConnection)
        self.editor.busyChanged.emit(True)
        QThreadPool.globalInstance().start(self.worker)

    def cancel_preview(self):
        self._pending = None
        self._refresh_steps = False
        self.cancel.set()

    @Slot(object, object)
    def _completed(self, value, error):
        self.worker = None
        pending, self._pending = self._pending, None
        if self._refresh_steps:
            self._refresh_steps = False
            self.run_preview()
            return
        if self.cancel.is_set():
            self.editor._set_status(str(CdwError(ErrorCode.CANCELLED)))
            self.editor.busyChanged.emit(False)
            return
        self.editor.busyChanged.emit(False)
        if error:
            self.editor._set_status(getattr(error, "details", "") or str(error))
            return
        (result, schemas, _, warnings), unused, rows = value
        if self._validating:
            self.output_rows = rows
            self._unused = unused
            self.output_columns = (tuple(zip(result.columns, result.types, strict=True)) if self._running_plan.steps
                                    else tuple(schemas[self._running_plan.sources[0].alias].items()))
            self._validation = self._running_plan
            if self._running_plan.steps or self._running_source in (None, self._running_plan.sources[0].alias):
                self._final_preview = result, warnings
        elif (not self.editor.steps and self.validated and result is not None
              and self._running_source == self.editor.output_name):
            self._final_preview = result, warnings
        self._schema_plan = self._running_plan
        self.schemas.update(schemas)
        self.editor._update_catalog()
        self.editor.actions.setEnabled(True)
        if result is not None:
            self._displayed_plan = self._running_plan
            self.preferred_source = self._running_source
            self._warnings = warnings
            self.editor.preview.model().set_result(result)
            self.editor.preview.fit_columns()
            self.show_status(self._label)
        if pending:
            pending()

    def _comparison_index(self):
        selected = self.editor.source_list.currentRow()
        if 0 <= selected < len(self.editor.sources) and self.editor.sources[selected].alias in self.schemas:
            return selected
        return next((i for i, s in enumerate(self.editor.sources) if s.alias in self.schemas), None)

    def compare(self):
        if self.worker or not self.validated or not self.editor.sources:
            return
        self.editor.inspect_timer.stop()
        if not self._final_preview:
            if not self.editor.steps:
                self.inspect_source(0)
            return
        result, warnings = self._final_preview
        if self.editor.preview.model().result is result:
            row = self._comparison_index()
            if row is not None:
                self.inspect_source(row)
        else:
            self._displayed_plan = self._validation
            self.preferred_source = None
            self._warnings = warnings
            self.editor.preview.model().set_result(result)
            self.editor.preview.fit_columns()
            self.show_status(tr("plan.all_steps"))

    def show_status(self, title):
        self.result_title = title
        result = self.editor.preview.model().result
        label = tr("plan.show_rows")
        status = title + "   ·   " + label.format(rows=len(result.rows), cols=len(result.columns))
        if self._warnings:
            status += "   ·   " + ", ".join(self._warnings) + "   " + tr("plan.check_join")
        if self.validated and self.editor.sources:
            final = tr("plan.final_name").format(name=self.editor.output_name)
            if self._final_preview and result is self._final_preview[0]:
                status = final + status[len(title):]
            else:
                status += "   →   " + final + "   ·   " + label.format(
                    rows=self.output_rows, cols=len(self.output_columns))
            if self._unused:
                status += "   ·   " + tr("plan.unused").format(names=", ".join(self._unused))
        self.editor._set_status(status)
        if self.validated and self.editor.sources and (self._final_preview or not self.editor.steps):
            at_final = self._final_preview and result is self._final_preview[0]
            row = self._comparison_index()
            if not at_final or (row is not None and self.editor.sources[row].alias != self.editor.output_name):
                self.editor.compare_button.setText(tr("plan.show_source") if at_final else tr("plan.all_steps"))
                self.editor.compare_button.show()

    def clear(self):
        self.editor.service.clear_preview(session=self.session)

    def dispose(self):
        self._final_preview = None
        self.editor.inspect_timer.stop()
        self.cancel_preview()
        if self.used:
            try:
                self.clear()
            except CdwError:
                pass
