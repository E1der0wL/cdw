"""Build a named graph of sources and steps. Preview never invokes the final action."""

from qtpy.QtCore import QTimer, Qt, Signal
from qtpy.QtWidgets import QApplication

from cdw.domain.contracts import CdwError
from cdw.domain.plans import TaskPlan
from cdw.i18n import tr
from cdw.ui.context_menu import Command, bind_readonly, bind_rows
from cdw.ui.plan.draft import StepDraft
from cdw.ui.plan.preview import PlanPreview
from cdw.ui.plan.sources import SourcePicker
from cdw.ui.design.icons import IconName
from cdw.ui.design.spec import ButtonVariant, LayoutRole, TextRole
from cdw.ui.panels import PaneIconButton
from cdw.ui.plan.sidebar import PlanSidebar
from cdw.ui.plan.tools import PlanTools
from cdw.ui.sql_editor import SqlEditorPanel, change_reference
from cdw.ui.models import ResultTableModel
from cdw.ui.result_table import CdwResultTableView
from cdw.ui.workspace_toolbar import AttachedToolbar
from cdw.ui.widgets import (CdwButton, CdwLabel, CdwSectionSplitter,
                            CdwVBoxLayout, CdwWidget)


class PlanEditor(CdwWidget):
    busyChanged = Signal(bool)
    INITIAL_SPLIT = (172, 270)
    SIDEBAR_SPLIT = (360, 720)

    def __init__(self, service, plan, theme):
        super().__init__(theme=theme)
        self.service = service
        self.sources = list(plan.sources) if plan else []
        self.steps = list(plan.steps) if plan else []
        self.previews = PlanPreview(self)
        self.tools = PlanTools(self)
        self.inspect_timer = QTimer(self, singleShot=True, interval=QApplication.doubleClickInterval())
        self.inspect_timer.timeout.connect(self.previews.inspect)
        self._build()
        self._refresh()

    def _build(self):
        layout = CdwVBoxLayout(self, role=LayoutRole.SECTION, theme=self.theme)
        self.sql_panel = SqlEditorPanel(theme=self.theme)
        self.sql_panel.environments = getattr(self.service, "environments", None)
        self.draft = StepDraft(self.sql_panel, self, editable_sql=self.service.editable_step_sql,
                               rename_steps=self._renamed)
        self.sidebar = PlanSidebar(theme=self.theme)
        sources = self.sidebar.sources.header
        self.source_list = self.sidebar.sources.items
        self.load_button = self._icon(sources, IconName.REFRESH, tr("plan.load"),
                                      lambda: self.run_preview(refresh=True, final_only=False))
        self.add_source_button = self._icon(sources, IconName.ADD, tr("common.add"), lambda: self.source())
        self.edit_source_button = self._icon(sources, IconName.EDIT, tr("common.edit"), lambda: self.source(True))
        self.delete_source_button = self._icon(sources, IconName.DELETE, tr("common.delete"), self.delete_source)
        self.source_list.currentRowChanged.connect(self._source_controls)
        self.source_list.itemDoubleClicked.connect(lambda *_: self.source(True))
        steps = self.sidebar.steps.header
        self.step_list = self.sidebar.steps.items
        self.draft.submitted.connect(lambda steps, index: self._validate_steps(steps, index, applying=True))
        self.draft.status_requested.connect(self._set_status)
        self.draft.selection_requested.connect(self.step_list.setCurrentRow)
        self.draft.preview_requested.connect(self.previews.preview_through)
        self.draft.calculation_requested.connect(lambda index: self.tools.configure("calculate", index))
        self.draft.inspection_cancelled.connect(self.inspect_timer.stop)
        self.draft.mode_changed.connect(self._draft_changed)
        self.add_step_button = self._icon(steps, IconName.ADD, tr("plan.add_step"), self.draft.add_step)
        self.step_buttons = [
            self._icon(steps, IconName.EDIT, tr("common.edit"), self.edit),
            self._icon(steps, IconName.DELETE, tr("common.delete"), self.delete_step),
            self._icon(steps, IconName.CHEVRON_DOWN, tr("plan.up"), lambda: self.move(-1), rotation=180),
            self._icon(steps, IconName.CHEVRON_DOWN, tr("plan.down"), lambda: self.move(1)),
        ]
        self.step_list.currentRowChanged.connect(self._step_controls)
        self.step_list.itemChanged.connect(self._toggle_step)
        self.step_list.doubleClicked.connect(lambda index: self.edit_sql(index.row()))
        self.step_list.clicked.connect(lambda index: self.previews.queue_step(index.row()))
        self.source_list.clicked.connect(self.previews.queue_inspection)
        bind_rows(self.source_list, self._source_menu)
        bind_rows(self.step_list, self._step_menu)

        self.sql_panel.requested.connect(self.tools.configure)
        self.toolbar = self.sql_panel.toolbar
        self.actions = self.sql_panel.actions
        self.menu = self.sql_panel.menu
        self.fold_button = self.sql_panel.fold_button
        self.sql = self.sql_panel.editor
        self.step_name = self.draft.step_name
        self.apply_button = self.draft.apply_button
        self.reload_step_button = self.draft.reload_step_button
        results = CdwWidget(theme=self.theme)
        preview_layout = CdwVBoxLayout(results, role=LayoutRole.FLUSH, theme=self.theme)
        self.preview_toolbar = AttachedToolbar(tr("common.preview"), theme=self.theme)
        self.status = CdwLabel(role=TextRole.MUTED, theme=self.theme)
        self.status.setWordWrap(True)
        self.status.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        self.status.setTextFormat(Qt.PlainText)
        self.preview_toolbar.row.addWidget(self.status, 1)
        self.compare_button = CdwButton(variant=ButtonVariant.TOOL, icon=IconName.TABLE, theme=self.theme)
        self.compare_button.clicked.connect(self.previews.compare)
        self.preview_toolbar.row.addWidget(self.compare_button)
        preview_layout.addWidget(self.preview_toolbar)
        self._set_status(tr("plan.hint") if self.sources else "")
        self.preview = CdwResultTableView(theme=self.theme)
        self.preview.setProperty("cdwAttached", True)
        self.preview.setModel(ResultTableModel(self.preview, theme=self.theme))
        bind_readonly(self.preview)
        preview_layout.addWidget(self.preview, 1)
        self.split = self.sql_panel.split_with(results, self.INITIAL_SPLIT, "plan_query_split")
        self.workspace_split = CdwSectionSplitter(Qt.Horizontal, self.sidebar, self.split,
                                                  self.SIDEBAR_SPLIT, theme=self.theme)
        layout.addWidget(self.workspace_split, 1)

    def _draft_changed(self):
        self._update_catalog()
        self._step_controls()
        if self.preview.model().result is not None:
            self.previews.show_status(self.previews.result_title)
        else:
            self._set_status("")

    def _set_status(self, text):
        self.compare_button.hide()
        self.status.setText(text)
        self.preview_toolbar.title_divider.setVisible(bool(text))

    def _source_menu(self, row):
        self.inspect_timer.stop()
        if self.worker:
            return []
        if row < 0:
            return [self.add_source_button, self.load_button]
        preview = Command(tr("common.preview"), IconName.TABLE, lambda: self.previews.inspect_source(row))
        return [preview, self.edit_source_button, None, self.add_source_button, self.load_button,
                None, self.delete_source_button]

    def _step_menu(self, row):
        self.inspect_timer.stop()
        if self.worker:
            return []
        if row < 0:
            return [self.add_step_button]
        edit, delete, up, down = self.step_buttons
        preview = Command(tr("common.preview"), IconName.TABLE, lambda: self.previews.preview_through(row))
        return [preview, edit, self.add_step_button, None, up, down, None, delete]

    def _source_controls(self, *_, reset=False):
        row = self.source_list.currentRow()
        selected = 0 <= row < len(self.sources)
        self.previews.preferred_source = self.sources[row].alias if selected and not reset else None
        self.edit_source_button.setEnabled(selected)
        self.delete_source_button.setEnabled(selected)

    def _icon(self, layout, icon, label, callback, *, rotation=0):
        button = PaneIconButton(label, icon=icon, icon_rotation=rotation, theme=self.theme)
        button.clicked.connect(callback)
        layout.addWidget(button)
        return button

    @property
    def output_name(self):
        return next((s["name"] for s in reversed(self.steps) if s.get("enabled", True)),
                    self.sources[0].alias if self.sources else None)

    @property
    def has_draft(self):
        return self.draft.has_draft

    @property
    def has_unapplied_changes(self):
        return self.draft.has_unapplied_changes

    def _step_controls(self, *_):
        index = self.step_list.currentRow()
        selected = 0 <= index < len(self.steps)
        self.add_step_button.setEnabled(bool(self.sources))
        if not self.steps and self.step_list.hasFocus():
            self.source_list.setFocus()
        self.step_list.setEnabled(bool(self.sources))
        movable = selected and self.draft.editing is None
        for button, enabled in zip(self.step_buttons, (selected, movable, movable and index > 0,
                                                       movable and index+1 < len(self.steps))):
            if not enabled and button.hasFocus():
                (self.step_list if self.steps else self.source_list).setFocus()
            button.setEnabled(enabled)

    def _toggle_step(self, item):
        index = self.step_list.row(item)
        step = self.steps[index]
        enabled = item.checkState() == Qt.Checked
        if enabled == step.get("enabled", True):
            return
        self.steps = self.steps.copy()
        self.steps[index] = step.with_enabled(enabled)
        self.previews.retain_sources()
        self._update_catalog()
        self._mark_output()
        self.previews.refresh_after_edit()

    def _renamed(self, steps, old, new, start=0):
        updated = change_reference(steps, old, new)
        if old != new:
            for step in updated[start:]:
                if step["kind"] == "sql":
                    step["sql"] = self.service.rename_relation(step["sql"], old, new)
        return updated

    def _validate_steps(self, steps, index, *, applying=False):
        """Only commit a successful preview. An independent draft may be incomplete."""
        self.inspect_timer.stop()
        try:
            plan = TaskPlan(tuple(self.sources), tuple(steps))
            self.service.plan_sql(self.sources, steps)
        except (CdwError, ValueError, KeyError) as exc:
            self._set_status(str(exc))
            return

        def accept():
            self.steps = list(plan.steps)
            self.sidebar.steps.set_expanded(True)
            if applying:
                self.draft.finish()
            self._refresh()
            if not applying and index >= 0:
                self.step_list.setCurrentRow(index)
            self.previews.show_status(tr("plan.all_steps"))

        self.run_preview(steps=plan.steps, then=accept, final_only=True)

    def _update_catalog(self):
        stop = self.draft.editing.index if self.draft.editing else None
        names = [s.alias for s in self.sources]
        names.extend(s["name"] for s in self.steps[:stop] if s.get("enabled", True))
        self.sql.set_catalog({(name,): tuple(self.schemas.get(name, ())) for name in names})

    def _mark_output(self):
        for view in (self.source_list, self.step_list):
            view.output_name = self.output_name
            view.viewport().update()

    def _refresh(self):
        self._update_catalog()
        self.source_list.populate(self.sources)
        self.step_list.populate(self.steps)
        self._mark_output()
        self.actions.setEnabled(bool(self.schemas))
        self._step_controls()
        self.draft.sync_controls()
        self.load_button.setEnabled(bool(self.sources))
        self._source_controls(reset=True)

    def _commit(self, sources, steps, *, source_index=None):
        self.inspect_timer.stop()
        try:
            if sources or steps:
                steps = list(TaskPlan(tuple(sources), tuple(steps)).steps)
                self.service.plan_sql(sources, steps)
        except (CdwError, ValueError, KeyError) as exc:
            self._set_status(str(exc))
            return
        sources_changed = sources != self.sources
        appended = bool(self.sources and source_index == len(self.sources) and sources[:-1] == self.sources)
        self.sources, self.steps = sources, steps
        if sources_changed:
            self.previews.invalidate()
        self._refresh()
        if not sources:
            self.draft.finish()
            self.preview.model().set_result(None)
            self._set_status("")
            self.previews.clear()
            return
        if source_index is not None:
            self.source_list.setCurrentRow(source_index)
        if sources_changed and source_index is None and not self.previews.used:
            self._set_status(tr("plan.hint"))
        elif appended and steps:
            self.run_preview(steps=tuple(steps), then=lambda: self.previews.inspect_source(source_index))
        elif sources_changed and not steps:
            self.run_preview(steps=(), source=source_index or 0)
        else:
            self.run_preview(steps=tuple(steps))

    def source(self, edit=False):
        self.inspect_timer.stop()
        index = self.source_list.currentRow() if edit else -1
        if edit and index < 0:
            return
        dialog = None
        try:
            taken = {s.alias for i, s in enumerate(self.sources) if i != index}
            taken.update(s["name"] for s in self.steps)
            dialog = SourcePicker(self.service, self.sources[index] if edit else None, self, taken=taken)
            if dialog.exec():
                sources, steps = self.sources.copy(), self.steps
                item = dialog.selected()
                if edit:
                    old = sources[index].alias
                    steps = self._renamed(steps, old, item.alias)
                    if old != item.alias and (self.draft.editing or self.has_unapplied_changes):
                        if not self.draft.confirm_switch(tr("plan.discard_for_source")):
                            return
                        self.draft.finish()
                    sources[index] = item
                else:
                    sources.append(item)
                self._commit(sources, steps, source_index=index if edit else len(sources) - 1)
        except (CdwError, ValueError) as error:
            self._set_status(str(error))
        finally:
            if dialog is not None:
                dialog.deleteLater()

    def delete_source(self):
        index = self.source_list.currentRow()
        if index >= 0:
            if len(self.sources) == 1 and not self.steps:
                if not self.draft.confirm_switch(tr("plan.discard_for_source")):
                    return
                self.step_name.clear()
            self._commit(self.sources[:index] + self.sources[index + 1:], self.steps)

    def edit(self):
        index = self.step_list.currentRow()
        if index >= 0:
            kind = self.steps[index]["kind"]
            if kind == "sql" or self.draft.editing:
                self.edit_sql(index)
            else:
                self.tools.configure(kind, index)

    def edit_sql(self, index):
        self.draft.edit_sql(index)

    def keyPressEvent(self, event):
        # Do not let Escape dismiss the whole task dialog while editing SQL.
        if event.key() == Qt.Key_Escape and (self.draft.editing or self.has_unapplied_changes) and not self.worker:
            event.accept()
            return
        super().keyPressEvent(event)

    def delete_step(self):
        i = self.step_list.currentRow()
        if i >= 0:
            removed = self.steps[i]
            steps = change_reference(self.steps[:i] + self.steps[i+1:], removed["name"], removed["input"])
            self._validate_steps(steps, min(i, len(steps)-1))

    def move(self, delta):
        index = self.step_list.currentRow()
        if index < 0 or not 0 <= index + delta < len(self.steps):
            return
        steps = self.steps.copy()
        i = min(index, index + delta)
        a, b = steps[i:i+2]
        if b["input"] == a["name"]:
            steps[i+2:] = change_reference(steps[i+2:], b["name"], a["name"])
            a, b = dict(a, input=b["name"]), dict(b, input=a["input"])
        steps[i:i+2] = [b, a]
        self._validate_steps(steps, index + delta)

    @property
    def validated(self):
        return self.previews.validated

    @property
    def schemas(self):
        return self.previews.schemas

    @property
    def output_rows(self):
        return self.previews.output_rows

    def output_columns(self):
        """Use the final validated relation, even while inspecting an earlier step."""
        if not self.validated or not self.sources:
            return ()
        return self.previews.output_columns

    def plan(self, destination=None):
        if not self.sources:
            return None
        sql = self.service.plan_sql(self.sources, self.steps, schemas=self.schemas if self.validated else None)
        return TaskPlan(tuple(self.sources), tuple(self.steps), sql, destination)

    @property
    def worker(self):
        return self.previews.worker

    @property
    def cancel(self):
        return self.previews.cancel

    @property
    def preview_busy(self):
        return self.worker is not None

    def run_preview(self, **options):
        self.previews.run_preview(**options)

    def cancel_preview(self):
        self.previews.cancel_preview()

    def dispose(self):
        self.previews.dispose()
