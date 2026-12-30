"""Build a named graph of sources and steps. Preview never invokes the final action."""
import threading
from dataclasses import dataclass, replace

from qtpy.QtCore import QEvent, QThreadPool, QTimer, Qt, Signal, Slot
from qtpy.QtWidgets import QApplication, QSizePolicy

from cdw.domain.contracts import CdwError, ErrorCode
from cdw.domain.plans import PlanSource, TaskPlan
from cdw.i18n import tr
from cdw.ui.context_menu import Command, bind_readonly, bind_rows
from cdw.ui.database_dialogs import TaskSourceDialog
from cdw.ui.parameters import add_parameter_row
from cdw.ui.design.icons import IconName
from cdw.ui.design.spec import ButtonVariant, LayoutRole
from cdw.ui.panels import PaneIconButton
from cdw.ui.plan_sidebar import PlanSidebar
from cdw.ui.plan_step import StepDialog
from cdw.ui.sql_editor import SqlEditorPanel, change_reference, unique_name
from cdw.ui.models import ResultTableModel
from cdw.ui.result_table import CdwResultTableView
from cdw.ui.background import ServerAction
from cdw.ui.workspace_toolbar import ToolbarActionEdit
from cdw.ui.widgets import (CdwButton, CdwHBoxLayout, CdwIconButton, CdwLabel, CdwLineEdit,
                            CdwMessageBox, CdwSectionSplitter,
                            CdwVBoxLayout, CdwWidget)


class SourcePicker(TaskSourceDialog):
    def __init__(self, application, old, parent):
        super().__init__(application, parent, theme=parent.theme)
        self.setWindowTitle(tr("plan.sources"))
        self.submit_button.setText(tr("plan.apply"))
        self.alias_edit = CdwLineEdit(old.alias if old else "", theme=self.theme)
        self.alias_edit.setPlaceholderText(tr("plan.alias_placeholder"))
        add_parameter_row(self.form, tr("plan.alias"), self.alias_edit)
        if old and old.preset_id:
            self.source_combo.setCurrentIndex(0)
            self.preset_combo.setCurrentIndex(self.preset_combo.findData(old.preset_id))
            self._parameters(values=dict(old.parameters), extra_arguments=old.extra_arguments)
        elif old:
            self.source_combo.setCurrentIndex(1)
            self.path_edit.setText(old.path)
            self._tables()
            self.table_combo.setCurrentIndex(-1)
            for i in range(self.table_combo.count()):
                if tuple(self.table_combo.itemData(i)) == (old.schema, old.table):
                    self.table_combo.setCurrentIndex(i)
                    break

    def selected(self):
        alias = self.alias_edit.text().strip()
        if "preset_id" in self.source:
            return PlanSource(alias or self.preset_combo.currentText().removesuffix(" · SQL"),
                              preset_id=self.source["preset_id"],
                              parameters=tuple(self.source.get("parameters", {}).items()),
                              extra_arguments=self.source.get("extra_arguments", ()))
        schema, table = self.source["table"]
        return PlanSource(alias or table, path=self.source["path"], schema=schema, table=table)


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


class PlanEditor(CdwWidget):
    busyChanged = Signal(bool)
    INITIAL_SPLIT = (172, 270)
    SIDEBAR_SPLIT = (360, 720)

    def __init__(self, service, plan, theme):
        super().__init__(theme=theme)
        self.service = service
        self.sources = list(plan.sources) if plan else []
        self.steps = list(plan.steps) if plan else []
        self.schemas = {}
        self._output_columns = ()
        self.output_rows = 0
        self.worker = None
        self._editing = None
        self._validated = None
        self._schema_plan = None
        self._final_preview = None
        self._displayed_plan = None
        self._preferred_source = None
        self._unused = ()
        self._pending = None
        self._refresh_steps = False
        self.cancel = threading.Event()
        self._used = False
        self._build()
        self._refresh()

    def _build(self):
        layout = CdwVBoxLayout(self, role=LayoutRole.SECTION, theme=self.theme)
        self.sidebar = PlanSidebar(theme=self.theme)
        sources = self.sidebar.sources.header
        self.source_list = self.sidebar.sources.items
        self.load_button = self._icon(sources, IconName.REFRESH, tr("plan.load"),
                                      lambda: self.run_preview(refresh=True))
        self.add_source_button = self._icon(sources, IconName.ADD, tr("common.add"), lambda: self.source())
        self.edit_source_button = self._icon(sources, IconName.EDIT, tr("common.edit"), lambda: self.source(True))
        self.delete_source_button = self._icon(sources, IconName.DELETE, tr("common.delete"), self.delete_source)
        self.source_list.currentRowChanged.connect(self._source_controls)
        self.source_list.itemDoubleClicked.connect(lambda *_: self.source(True))
        steps = self.sidebar.steps.header
        self.step_list = self.sidebar.steps.items
        self.add_step_button = self._icon(steps, IconName.ADD, tr("plan.add_step"), self.add_step)
        self.step_buttons = [
            self._icon(steps, IconName.EDIT, tr("common.edit"), self.edit),
            self._icon(steps, IconName.DELETE, tr("common.delete"), self.delete_step),
            self._icon(steps, IconName.CHEVRON_DOWN, tr("plan.up"), lambda: self.move(-1), rotation=180),
            self._icon(steps, IconName.CHEVRON_DOWN, tr("plan.down"), lambda: self.move(1)),
        ]
        self.step_list.currentRowChanged.connect(self._step_controls)
        self.step_list.itemChanged.connect(self._toggle_step)
        self.step_list.doubleClicked.connect(lambda index: self.edit_sql(index.row()))
        self.inspect_timer = QTimer(self, singleShot=True, interval=QApplication.doubleClickInterval())
        self.inspect_timer.timeout.connect(self._inspect)
        self.step_list.clicked.connect(lambda index: self._queue_step(index.row()))
        self.source_list.clicked.connect(self._queue_inspection)
        bind_rows(self.source_list, self._source_menu)
        bind_rows(self.step_list, self._step_menu)

        self.sql_panel = SqlEditorPanel(theme=self.theme)
        self.sql_panel.requested.connect(self.configure)
        self.toolbar = self.sql_panel.toolbar
        self.actions = self.sql_panel.actions
        self.menu = self.sql_panel.menu
        style = dict(variant=ButtonVariant.TOOL, theme=self.theme)
        self.fold_button = self.sql_panel.fold_button
        self.reload_step_button = CdwIconButton(tr("plan.reload_step"), icon=IconName.REFRESH, **style)
        self.reload_step_button.clicked.connect(self._reload_step)
        self.reload_step_button.hide()
        self.toolbar.row.addWidget(self.reload_step_button)
        self.step_name = _StepNameEdit(action_text=tr("plan.register"), action_icon=IconName.CHECK,
                                       theme=self.theme)
        self.step_name.setPlaceholderText(tr("plan.new_step_name"))
        self.step_name.setAccessibleName(tr("plan.step_name"))
        self.step_name.setObjectName("plan_step_name")
        self.step_name.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)
        self.step_name.textChanged.connect(self._sql_controls)
        self.step_name.returnPressed.connect(self.apply_draft)
        self.toolbar.row.addWidget(self.step_name)
        self.apply_button = self.step_name.action_button
        self.apply_button.clicked.connect(self.apply_draft)
        self.sql = self.sql_panel.editor
        self.sql.textChanged.connect(self._sql_changed)
        self.preview = CdwResultTableView(theme=self.theme)
        self.preview.setModel(ResultTableModel(self.preview, theme=self.theme))
        self.preview.model().modelReset.connect(self._sync_preview_frame)
        self._sync_preview_frame()
        bind_readonly(self.preview)
        results = CdwWidget(theme=self.theme)
        preview_layout = CdwVBoxLayout(results, role=LayoutRole.ROW, theme=self.theme)
        self.status = CdwLabel(theme=self.theme)
        self.status.setWordWrap(True)
        self.status.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        self.status.setTextFormat(Qt.PlainText)
        summary = CdwHBoxLayout(role=LayoutRole.FLUSH, theme=self.theme)
        summary.addWidget(self.status, 1)
        self.compare_button = CdwButton(variant=ButtonVariant.TOOL, theme=self.theme)
        self.compare_button.clicked.connect(self._compare)
        summary.addWidget(self.compare_button)
        preview_layout.addLayout(summary)
        self._set_status(tr("plan.hint") if self.sources else "")
        preview_layout.addWidget(self.preview, 1)
        self.split = self.sql_panel.split_with(results, self.INITIAL_SPLIT, "plan_query_split")
        self.workspace_split = CdwSectionSplitter(Qt.Horizontal, self.sidebar, self.split,
                                                  self.SIDEBAR_SPLIT, theme=self.theme)
        layout.addWidget(self.workspace_split, 1)

    def _sync_preview_frame(self):
        view = self.preview
        empty = not view.model().rowCount()
        if view.property("cdwEmptyPreview") == empty:
            return
        view.setProperty("cdwEmptyPreview", empty)
        view.style().unpolish(view)
        view.style().polish(view)
        # QFrame caches its viewport inset until Qt delivers a style change.
        QApplication.sendEvent(view, QEvent(QEvent.StyleChange))

    def _set_status(self, text):
        self.compare_button.hide()
        self.status.setText(text)
        self.status.setVisible(bool(text))

    def _source_menu(self, row):
        self.inspect_timer.stop()
        if self.worker:
            return []
        if row < 0:
            return [self.add_source_button, self.load_button]
        preview = Command(tr("common.preview"), IconName.TABLE, lambda: self._inspect_source(row))
        return [preview, self.edit_source_button, None, self.add_source_button, self.load_button,
                None, self.delete_source_button]

    def _step_menu(self, row):
        self.inspect_timer.stop()
        if self.worker:
            return []
        if row < 0:
            return [self.add_step_button]
        edit, delete, up, down = self.step_buttons
        preview = Command(tr("common.preview"), IconName.TABLE, lambda: self._preview_through(row))
        return [preview, edit, self.add_step_button, None, up, down, None, delete]

    def _source_controls(self, *_, reset=False):
        row = self.source_list.currentRow()
        selected = 0 <= row < len(self.sources)
        self._preferred_source = self.sources[row].alias if selected and not reset else None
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
        if edit := self._editing:
            return (self.sql.toPlainText() != edit.original_sql or
                    self.step_name.text().strip() != self.steps[edit.index]["name"])
        return bool(self.sql.toPlainText().strip())

    @property
    def has_unapplied_changes(self):
        return self.has_draft or (self._editing is None and bool(self.step_name.text().strip()))

    def _sql_changed(self):
        self.inspect_timer.stop()
        self._sql_controls()

    def _sql_controls(self):
        self.step_name.setEnabled(bool(self.sources))
        has_sql = bool(self.sources and self.sql.toPlainText().strip())
        self.apply_button.setEnabled(bool(has_sql and self.step_name.text().strip()))

    def _step_controls(self, *_):
        index = self.step_list.currentRow()
        selected = 0 <= index < len(self.steps)
        self.add_step_button.setEnabled(bool(self.sources))
        if not self.steps and self.step_list.hasFocus():
            self.source_list.setFocus()
        self.step_list.setEnabled(bool(self.sources))
        movable = selected and self._editing is None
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
        self.steps[index] = dict(step, enabled=enabled)
        self.schemas = {s.alias: self.schemas[s.alias] for s in self.sources if s.alias in self.schemas}
        self._update_catalog()
        self._mark_output()
        if self.worker:
            self._refresh_steps = True
        else:
            self.run_preview()

    def _sql_step(self, name):
        base = self.steps[self._editing.index]["input"] if self._editing else self.output_name
        return dict(kind="sql", name=name, input=base, sql=self.sql.toPlainText())

    def _draft_steps(self):
        if not self.sql.toPlainText().strip():
            return []
        return [self._sql_step(self._new_name(tr("plan.current_sql"), self.steps))]

    def apply_draft(self):
        if self.worker or not self.apply_button.isEnabled():
            return
        self.inspect_timer.stop()
        name = self.step_name.text().strip()
        index = self._editing.index if self._editing else len(self.steps)
        taken = {s.alias.casefold() for s in self.sources}
        taken.update(s["name"].casefold() for i, s in enumerate(self.steps) if i != index)
        if name.casefold() in taken:
            self._set_status(tr("plan.duplicate"))
            self.step_name.setFocus()
            self.step_name.selectAll()
            return
        if not self._editing:
            self._validate_steps([*self.steps, self._sql_step(name)], index, applying=True)
            return
        if not self.has_draft:
            self._finish_edit()
            return
        old = self.steps[index]
        try:
            steps = self._renamed(self.steps, old["name"], name, index + 1)
        except ValueError as exc:
            self._set_status(str(exc))
            return
        if self.sql.toPlainText() == self._editing.original_sql:
            steps[index] = dict(old, name=name)
        else:
            steps[index] = self._sql_step(name)
            if not old.get("enabled", True):
                steps[index]["enabled"] = False
        self._validate_steps(steps, index, applying=True)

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
            self.steps = steps
            self.sidebar.steps.set_expanded(True)
            if applying:
                self._finish_edit()
            self._refresh()
            if not applying and index >= 0:
                self.step_list.setCurrentRow(index)
            self._show_status(tr("plan.all_steps"))

        self.run_preview(steps=plan.steps, then=accept)

    def _new_name(self, label, steps):
        return unique_name(label, [s.alias for s in self.sources] + [s["name"] for s in steps])

    def _update_catalog(self):
        stop = self._editing.index if self._editing else None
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
        self._sql_controls()
        self.load_button.setEnabled(bool(self.sources))
        self._source_controls(reset=True)

    def _commit(self, sources, steps, *, source_index=None):
        self.inspect_timer.stop()
        try:
            if sources or steps:
                TaskPlan(tuple(sources), tuple(steps))
                self.service.plan_sql(sources, steps)
        except (CdwError, ValueError, KeyError) as exc:
            self._set_status(str(exc))
            return
        sources_changed = sources != self.sources
        appended = bool(self.sources and source_index == len(self.sources) and sources[:-1] == self.sources)
        self.sources, self.steps = sources, steps
        if sources_changed:
            self._final_preview = None
            self.schemas = {}
            self._output_columns = ()
        self._refresh()
        if not sources:
            self._validated = None
            self._schema_plan = None
            self._displayed_plan = None
            self._finish_edit()
            self.preview.model().set_result(None)
            self._set_status("")
            self.service.clear_preview()
            return
        if source_index is not None:
            self.source_list.setCurrentRow(source_index)
        if sources_changed and source_index is None and not self._used:
            self._set_status(tr("plan.hint"))
        elif appended and steps:
            # Validate the final query and refresh its catalog before showing the new cached input.
            self.run_preview(steps=tuple(steps), then=lambda: self.run_preview(steps=(), source=source_index))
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
            dialog = SourcePicker(self.service, self.sources[index] if edit else None, self)
            if dialog.exec():
                sources, steps = self.sources.copy(), self.steps
                item = self.service.bind_source(dialog.selected())
                if not edit and not dialog.alias_edit.text().strip():
                    item = replace(item, alias=self._new_name(item.alias, steps))
                if edit:
                    old = sources[index].alias
                    steps = self._renamed(steps, old, item.alias)
                    if old != item.alias and (self._editing or self.has_unapplied_changes):
                        if not self._confirm_switch(tr("plan.discard_for_source")):
                            return
                        self._finish_edit()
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
                if not self._confirm_switch(tr("plan.discard_for_source")):
                    return
                self.step_name.clear()
            self._commit(self.sources[:index] + self.sources[index + 1:], self.steps)

    def edit(self):
        index = self.step_list.currentRow()
        if index >= 0:
            kind = self.steps[index]["kind"]
            if kind == "sql" or self._editing:
                self.edit_sql(index)
            else:
                self.configure(kind, index)

    def _confirm_switch(self, prompt):
        if not self.has_unapplied_changes or CdwMessageBox.question(self, CdwMessageBox.Action.DISCARD, prompt) == CdwMessageBox.Yes:
            return True
        if self._editing:
            self.step_list.setCurrentRow(self._editing.index)
        self.sql_panel.focus_editor()
        return False

    def add_step(self):
        if self.worker or not self.sources:
            return
        self.inspect_timer.stop()
        if not self._confirm_switch(tr("plan.discard_for_new")):
            return
        self._finish_edit()
        self.sql_panel.focus_editor()

    def edit_sql(self, index):
        self.inspect_timer.stop()
        if self.worker or not 0 <= index < len(self.steps):
            return
        if self._editing and self._editing.index == index:
            self.sql_panel.focus_editor()
            self._preview_through(index)
            return
        step = self.steps[index]
        if step["kind"] == "calculate":
            if self._confirm_switch(tr("plan.discard_for_edit").format(name=step["name"])):
                self._finish_edit()
                self.configure("calculate", index)
            return
        try:
            text = self.service.editable_step_sql(step)
        except (CdwError, ValueError, KeyError) as error:
            self._set_status(str(error))
            return
        if not self._confirm_switch(tr("plan.discard_for_edit").format(name=step["name"])):
            return
        self._editing = _StepEdit(index, text)
        self._edit_controls()
        self._reload_step()
        self._preview_through(index)

    def _reload_step(self):
        if not self._editing or self.worker:
            return
        self.inspect_timer.stop()
        self.sql_panel.reset_chain()
        self.step_list.setCurrentRow(self._editing.index)
        self.step_name.setText(self.steps[self._editing.index]["name"])
        self.sql.setPlainText(self._editing.original_sql)
        self._restore_status()
        self.sql_panel.focus_editor()

    def keyPressEvent(self, event):
        # Do not let Escape dismiss the whole task dialog while editing SQL.
        if event.key() == Qt.Key_Escape and (self._editing or self.has_unapplied_changes) and not self.worker:
            event.accept()
            return
        super().keyPressEvent(event)

    def _edit_controls(self):
        self._update_catalog()
        edit = self._editing
        self.step_name.setPlaceholderText(tr("plan.step_name") if edit else tr("plan.new_step_name"))
        self.reload_step_button.setVisible(edit is not None)
        label = tr("plan.apply") if edit else tr("plan.register")
        self.apply_button.setAccessibleName(label)
        self.apply_button.setToolTip(label)
        self._step_controls()

    def _finish_edit(self):
        self._editing = None
        self.step_list.setCurrentRow(-1)
        self.step_name.clear()
        self.sql_panel.reset_chain()
        self.sql.clear()
        self._edit_controls()
        self._restore_status()

    def _restore_status(self):
        if self.preview.model().result is not None:
            self._show_status(self._result_title)
        else:
            self._set_status("")

    def configure(self, kind, index=None):
        self.inspect_timer.stop()
        if not self.sources or self.worker:
            return
        draft = self._draft_steps() if index is None else []
        stop = self._editing.index if self._editing else index
        inputs = [*self.steps[:stop], *draft]
        active = [step["name"] for step in inputs if step.get("enabled", True)]
        refs = [s.alias for s in self.sources] + active
        if (any(key not in self.schemas for key in refs) or
                (draft and (not self._schema_plan or self._schema_plan.steps != tuple(inputs)))):
            self.run_preview(steps=tuple(inputs), schema_only=True, then=lambda: self.configure(kind, index))
            return
        schemas = {key: self.schemas[key] for key in refs}
        if index is None:
            base = active[-1] if active else refs[0]
            right = None
            if not draft and self._preferred_source in schemas:
                base, right = self._preferred_source, base
            register = None if draft or self.has_unapplied_changes else self._register_helper
            step = self.sql_panel.prepare(kind, schemas, base, right=right,
                                          reserved=[s["name"] for s in self.steps], on_register=register)
            if step is not None:
                self._insert_sql([*draft, step])
                self.sql_panel.focus_editor()
            return
        dialog = StepDialog(kind, schemas, self.steps[index], self)
        try:
            if dialog.exec():
                steps = self._renamed(self.steps, self.steps[index]["name"], dialog.step["name"], index + 1)
                steps[index] = dialog.step if self.steps[index].get("enabled", True) else dict(dialog.step, enabled=False)
                self._validate_steps(steps, index)
        except ValueError as exc:
            self._set_status(str(exc))
        finally:
            dialog.deleteLater()

    def _register_helper(self, step):
        self._validate_steps([*self.steps, step], len(self.steps), applying=True)

    def _insert_sql(self, draft):
        def render(steps):
            prefix = self.steps[:self._editing.index] if self._editing else self.steps
            TaskPlan(tuple(self.sources), (*prefix, *steps))
            return self.service.plan_sql(self.sources, steps)

        try:
            reserved = [s.alias for s in self.sources] + [s["name"] for s in self.steps]
            self.sql_panel.insert(draft, reserved, render)
        except (CdwError, ValueError, KeyError) as exc:
            self._set_status(str(exc))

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
        return not self.sources or self._validated == (tuple(self.sources), tuple(self.steps))

    def output_columns(self):
        """Use the final validated relation, even while inspecting an earlier step."""
        if not self.validated or not self.sources:
            return ()
        return self._output_columns

    def plan(self, destination=None):
        if not self.sources:
            return None
        sql = self.service.plan_sql(self.sources, self.steps, schemas=self.schemas if self.validated else None)
        return TaskPlan(tuple(self.sources), tuple(self.steps), sql, destination)

    def _queue_inspection(self):
        self._source_controls()
        if self.schemas:
            self._inspect_step = None
            self.inspect_timer.start()

    def _queue_step(self, row):
        self.inspect_timer.stop()
        if not self.worker:
            self._inspect_step = row
            self.inspect_timer.start()

    def _inspect(self):
        if self._inspect_step is not None:
            self._preview_through(self._inspect_step)
        elif (row := self.source_list.currentRow()) >= 0:
            self._inspect_source(row)

    def _inspect_source(self, row):
        source = self.sources[row]
        cached = self.validated and source.alias in self.schemas
        self.run_preview(steps=(), source=row, cached_source=cached, label=source.alias)

    def _preview_through(self, row):
        steps = tuple(self.steps[:row + 1])
        label = tr("plan.until_step").format(name=steps[-1]["name"])
        # Inspecting a step twice, or editing it after a click, can reuse the visible rows.
        shown = self._displayed_plan
        if (shown and self.preview.model().result is not None and shown.sources == tuple(self.sources)
                and shown.steps[:len(steps)] == steps
                and not any(s.get("enabled", True) for s in shown.steps[len(steps):])):
            self._show_status(label)
            return
        self.run_preview(steps=steps, label=label)

    def run_preview(self, *, refresh=False, steps=None, source=0, then=None, schema_only=False, label=None,
                    final_only=False, cached_source=False):
        self.inspect_timer.stop()
        if self.worker or not self.sources:
            return
        try:
            preview = tuple(self.steps) if steps is None else steps
            plan = TaskPlan(tuple(self.sources), preview)
        except ValueError as exc:
            self._set_status(str(exc))
            return
        self._validating = not schema_only and not cached_source and (
            preview == tuple(self.steps) or then is not None)
        if refresh:
            self.schemas = {}
        if refresh or (self._validating and then is None):
            self._validated = None
            self._final_preview = None
        self._used = True
        self._pending = then
        self._running_plan = plan
        self._running_source = plan.sources[source].alias if not plan.steps and steps is not None else None
        self.cancel = threading.Event()
        if label:
            self._label = label
        elif plan.steps == tuple(self.steps) and not source:
            self._label = tr("plan.all_steps")
        else:
            self._label = plan.steps[-1]["name"] if plan.steps else self.sources[source].alias
        if not schema_only and then is None:
            self._set_status("")
            self.preview.model().set_result(None)
        service = self.service
        validating = self._validating
        cancel = self.cancel

        def preview_work():
            if cached_source:
                value = service.preview_cached_source(plan, source, cancel)
            else:
                value = service.preview_plan(plan, refresh, cancel=cancel, source_index=source,
                                             schema_only=schema_only, final_only=final_only)
            unused = service.unused_sources(plan) if validating and not cancel.is_set() else ()
            rows = None
            if validating:
                rows = len(value[0].rows) if plan.steps else service.preview_source_rows(plan.sources[0])
            return value, unused, rows

        self.worker = ServerAction(preview_work)
        self.worker.signals.completed.connect(self._completed, Qt.QueuedConnection)
        self.busyChanged.emit(True)
        QThreadPool.globalInstance().start(self.worker)

    @property
    def preview_busy(self):
        return self.worker is not None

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
            self._set_status(str(CdwError(ErrorCode.CANCELLED)))
            self.busyChanged.emit(False)
            return
        self.busyChanged.emit(False)
        if error:
            self._set_status(getattr(error, "details", "") or str(error))
            return
        (result, schemas, _, warnings), unused, rows = value
        if self._validating:
            self.output_rows = rows
            self._unused = unused
            self._output_columns = (tuple(zip(result.columns, result.types, strict=True)) if self._running_plan.steps
                                    else tuple(schemas[self._running_plan.sources[0].alias].items()))
            self._validated = self._running_plan.sources, self._running_plan.steps
            if self._running_plan.steps or self._running_source in (None, self._running_plan.sources[0].alias):
                self._final_preview = result, warnings
        elif (not self.steps and self.validated and result is not None
              and self._running_source == self.output_name):
            self._final_preview = result, warnings
        self._schema_plan = self._running_plan
        self.schemas.update(schemas)
        self._update_catalog()
        self.actions.setEnabled(True)
        if result is not None:
            self._displayed_plan = self._running_plan
            self._preferred_source = self._running_source
            self._warnings = warnings
            self.preview.model().set_result(result)
            self.preview.fit_columns()
            self._show_status(self._label)
        if pending:
            pending()

    def _comparison_index(self):
        selected = self.source_list.currentRow()
        if 0 <= selected < len(self.sources) and self.sources[selected].alias in self.schemas:
            return selected
        return next((i for i, s in enumerate(self.sources) if s.alias in self.schemas), None)

    def _compare(self):
        if self.worker or not self.validated or not self.sources:
            return
        self.inspect_timer.stop()
        if not self._final_preview:
            if not self.steps:
                self._inspect_source(0)
            return
        result, warnings = self._final_preview
        if self.preview.model().result is result:
            row = self._comparison_index()
            if row is not None:
                self._inspect_source(row)
        else:
            self._displayed_plan = TaskPlan(*self._validated)
            self._preferred_source = None
            self._warnings = warnings
            self.preview.model().set_result(result)
            self.preview.fit_columns()
            self._show_status(tr("plan.all_steps"))

    def _show_status(self, title):
        self._result_title = title
        result = self.preview.model().result
        label = tr("plan.show_rows")
        status = title + "   ·   " + label.format(rows=len(result.rows), cols=len(result.columns))
        if self._warnings:
            status += "   ·   " + ", ".join(self._warnings) + "   " + tr("plan.check_join")
        if self.validated and self.sources:
            final = tr("plan.final_name").format(name=self.output_name)
            if self._final_preview and result is self._final_preview[0]:
                status = final + status[len(title):]
            else:
                status += "   →   " + final + "   ·   " + label.format(
                    rows=self.output_rows, cols=len(self._output_columns))
            if self._unused:
                status += "   ·   " + tr("plan.unused").format(names=", ".join(self._unused))
        self._set_status(status)
        if self.validated and self.sources and (self._final_preview or not self.steps):
            at_final = self._final_preview and result is self._final_preview[0]
            row = self._comparison_index()
            if not at_final or (row is not None and self.sources[row].alias != self.output_name):
                self.compare_button.setText(tr("plan.show_source" if at_final else "plan.all_steps"))
                self.compare_button.show()

    def dispose(self):
        self._final_preview = None
        self.inspect_timer.stop()
        self.cancel_preview()
        if self._used:
            try:
                self.service.clear_preview()
            except CdwError:
                pass
