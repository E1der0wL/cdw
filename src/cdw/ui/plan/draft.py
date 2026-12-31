"""Manage the editable SQL draft independently of committed task steps."""
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol

from qtpy.QtCore import QObject, Signal
from qtpy.QtWidgets import QSizePolicy

from cdw.domain.contracts import CdwError
from cdw.domain.plans import PlanSource
from cdw.domain.sql_names import unique_name, valid_name
from cdw.domain.steps import PlanStep
from cdw.i18n import tr
from cdw.ui.design.icons import IconName
from cdw.ui.design.spec import ButtonVariant
from cdw.ui.widgets import CdwIconButton, CdwMessageBox
from cdw.ui.workspace_toolbar import ToolbarActionEdit


@dataclass(frozen=True)
class _StepEdit:
    index: int
    original_sql: str


class _StepNameEdit(ToolbarActionEdit):
    def sizeHint(self):
        size = super().sizeHint()
        size.setWidth(max(size.width(), self.fontMetrics().horizontalAdvance("M" * 18)))
        return size

    def minimumSizeHint(self):
        size = super().minimumSizeHint()
        style = self.theme.current
        text = self.fontMetrics().horizontalAdvance(tr("plan.new_step_name"))
        inset = 3 * style.metric("gap_small")
        size.setWidth(text + style.metric("field_button_width") + inset)
        return size


class DraftState(Protocol):
    """Live plan data only. The draft must not mutate the registered steps."""
    @property
    def sources(self) -> Sequence[PlanSource]: ...
    @property
    def steps(self) -> Sequence[PlanStep]: ...
    @property
    def output_name(self) -> str | None: ...
    @property
    def preview_busy(self) -> bool: ...


class StepDraft(QObject):
    submitted = Signal(object, int)
    status_requested = Signal(str)
    selection_requested = Signal(int)
    preview_requested = Signal(int)
    calculation_requested = Signal(int)
    inspection_cancelled = Signal()
    mode_changed = Signal()

    def __init__(self, panel, state: DraftState, *, editable_sql, rename_steps):
        super().__init__(panel)
        self.state = state
        self.editable_sql = editable_sql
        self.rename_steps = rename_steps
        self.editing: _StepEdit | None = None
        self.sql_panel = panel
        style = dict(variant=ButtonVariant.TOOL, theme=panel.theme)
        self.reload_step_button = CdwIconButton(tr("plan.reload_step"), icon=IconName.REFRESH, **style)
        self.reload_step_button.clicked.connect(self._reload_step)
        self.reload_step_button.hide()
        self.sql_panel.toolbar.row.addWidget(self.reload_step_button)
        self.step_name = _StepNameEdit(action_text=tr("plan.register"), action_icon=IconName.CHECK,
                                       theme=panel.theme)
        self.step_name.setPlaceholderText(tr("plan.new_step_name"))
        self.step_name.setAccessibleName(tr("plan.step_name"))
        self.step_name.setObjectName("plan_step_name")
        self.step_name.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)
        self.step_name.textChanged.connect(self.sync_controls)
        self.step_name.returnPressed.connect(self.apply_draft)
        self.sql_panel.toolbar.row.addWidget(self.step_name)
        self.apply_button = self.step_name.action_button
        self.apply_button.clicked.connect(self.apply_draft)
        self.sql = self.sql_panel.editor
        self.sql.textChanged.connect(self._sql_changed)

    @property
    def has_draft(self):
        if edit := self.editing:
            return (self.sql.toPlainText() != edit.original_sql or
                    self.step_name.text().strip() != self.state.steps[edit.index]["name"])
        return bool(self.sql.toPlainText().strip())

    @property
    def has_unapplied_changes(self):
        return self.has_draft or (self.editing is None and bool(self.step_name.text().strip()))

    def _sql_changed(self):
        self.inspection_cancelled.emit()
        self.sync_controls()

    def sync_controls(self):
        self.step_name.setEnabled(bool(self.state.sources))
        has_sql = bool(self.state.sources and self.sql.toPlainText().strip())
        self.apply_button.setEnabled(bool(has_sql and self.step_name.text().strip()))

    def _sql_step(self, name):
        base = self.state.steps[self.editing.index]["input"] if self.editing else self.state.output_name
        return dict(kind="sql", name=name, input=base, sql=self.sql.toPlainText())

    def draft_steps(self):
        if not self.sql.toPlainText().strip():
            return []
        taken = [s.alias for s in self.state.sources] + [s["name"] for s in self.state.steps]
        return [self._sql_step(unique_name("current_sql", taken))]

    def apply_draft(self):
        if self.state.preview_busy or not self.apply_button.isEnabled():
            return
        self.inspection_cancelled.emit()
        name = self.step_name.text().strip()
        index = self.editing.index if self.editing else len(self.state.steps)
        taken = {s.alias.casefold() for s in self.state.sources}
        taken.update(s["name"].casefold() for i, s in enumerate(self.state.steps) if i != index)
        if not valid_name(name) or name.casefold() in taken:
            self.status_requested.emit(tr("plan.duplicate") if name.casefold() in taken else tr("sql.invalid_name"))
            self.step_name.setFocus()
            self.step_name.selectAll()
            return
        if not self.editing:
            self.submitted.emit([*self.state.steps, self._sql_step(name)], index)
            return
        if not self.has_draft:
            self.finish()
            return
        old = self.state.steps[index]
        try:
            steps = self.rename_steps(self.state.steps, old["name"], name, index + 1)
        except ValueError as exc:
            self.status_requested.emit(str(exc))
            return
        if self.sql.toPlainText() == self.editing.original_sql:
            steps[index] = dict(old, name=name)
        else:
            steps[index] = self._sql_step(name)
            if not old.get("enabled", True):
                steps[index]["enabled"] = False
        self.submitted.emit(steps, index)

    def confirm_switch(self, prompt):
        if not self.has_unapplied_changes or CdwMessageBox.question(
                self.sql_panel, CdwMessageBox.Action.DISCARD, prompt) == CdwMessageBox.Yes:
            return True
        if self.editing:
            self.selection_requested.emit(self.editing.index)
        self.sql_panel.focus_editor()
        return False

    def add_step(self):
        if self.state.preview_busy or not self.state.sources:
            return
        self.inspection_cancelled.emit()
        if not self.confirm_switch(tr("plan.discard_for_new")):
            return
        self.finish()
        self.sql_panel.focus_editor()

    def edit_sql(self, index):
        self.inspection_cancelled.emit()
        if self.state.preview_busy or not 0 <= index < len(self.state.steps):
            return
        if self.editing and self.editing.index == index:
            self.sql_panel.focus_editor()
            self.preview_requested.emit(index)
            return
        step = self.state.steps[index]
        if step["kind"] == "calculate":
            if self.confirm_switch(tr("plan.discard_for_edit").format(name=step["name"])):
                self.finish()
                self.calculation_requested.emit(index)
            return
        try:
            text = self.editable_sql(step)
        except (CdwError, ValueError, KeyError) as error:
            self.status_requested.emit(str(error))
            return
        if not self.confirm_switch(tr("plan.discard_for_edit").format(name=step["name"])):
            return
        self.editing = _StepEdit(index, text)
        self._edit_controls()
        self._reload_step()
        self.preview_requested.emit(index)

    def _reload_step(self):
        if not self.editing or self.state.preview_busy:
            return
        self.inspection_cancelled.emit()
        self.sql_panel.reset_chain()
        self.selection_requested.emit(self.editing.index)
        self.step_name.setText(self.state.steps[self.editing.index]["name"])
        self.sql.setPlainText(self.editing.original_sql)
        self.mode_changed.emit()
        self.sql_panel.focus_editor()

    def _edit_controls(self):
        edit = self.editing
        self.step_name.setPlaceholderText(tr("plan.step_name") if edit else tr("plan.new_step_name"))
        self.reload_step_button.setVisible(edit is not None)
        label = tr("plan.apply") if edit else tr("plan.register")
        self.apply_button.setAccessibleName(label)
        self.apply_button.setToolTip(label)

    def finish(self):
        self.editing = None
        self.selection_requested.emit(-1)
        self.step_name.clear()
        self.sql_panel.reset_chain()
        self.sql.clear()
        self._edit_controls()
        self.mode_changed.emit()
