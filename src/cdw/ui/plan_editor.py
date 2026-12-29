"""Build a named graph of sources and steps. Preview never invokes the final action."""
import threading
from dataclasses import dataclass, replace
from pathlib import Path

from qtpy.QtCore import QSignalBlocker, QThreadPool, QTimer, Qt, Signal, Slot
from qtpy.QtWidgets import QApplication, QSizePolicy, QTableWidgetItem

from cdw.domain.contracts import CdwError, ErrorCode
from cdw.domain.plans import PlanSource, TaskPlan
from cdw.i18n import tr
from cdw.ui.database_dialogs import TaskSourceDialog
from cdw.ui.design.icons import IconName
from cdw.ui.design.spec import ButtonVariant, LayoutRole
from cdw.ui.plan_step import StepDialog
from cdw.ui.sql_editor import SqlEditorPanel, change_reference, unique_name
from cdw.ui.models import ResultTableModel
from cdw.ui.result_table import CdwResultTableView
from cdw.ui.background import ServerAction
from cdw.ui.widgets import (CdwActionLineEdit, CdwHBoxLayout, CdwIconButton, CdwLabel, CdwLineEdit,
                            CdwListTable, CdwMessageBox, CdwSectionSplitter,
                            CdwVBoxLayout, CdwWidget)


class SourcePicker(TaskSourceDialog):
    def __init__(self, application, old, parent):
        super().__init__(application, parent, theme=parent.theme)
        self.setWindowTitle(tr("plan.sources"))
        self.submit_button.setText(tr("plan.apply"))
        self.alias_edit = CdwLineEdit(old.alias if old else "", theme=self.theme)
        self.alias_edit.setPlaceholderText(tr("plan.alias_placeholder"))
        self.form.addRow(tr("plan.alias"), self.alias_edit)
        if old and old.preset_id:
            self.source_combo.setCurrentIndex(0)
            self.preset_combo.setCurrentIndex(self.preset_combo.findData(old.preset_id))
            self._parameters(values=dict(old.parameters))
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
            return PlanSource(alias or self.preset_combo.currentText(), preset_id=self.source["preset_id"],
                              parameters=tuple(self.source.get("parameters", {}).items()))
        schema, table = self.source["table"]
        return PlanSource(alias or table, path=self.source["path"], schema=schema, table=table)


@dataclass(frozen=True)
class _StepEdit:
    index: int
    original_sql: str


class PlanEditor(CdwWidget):
    busyChanged = Signal(bool)
    INITIAL_SPLIT = (172, 270)

    def __init__(self, service, plan, theme):
        super().__init__(theme=theme)
        self.service = service
        self.sources = list(plan.sources) if plan else []
        self.steps = list(plan.steps) if plan and not plan.manual else []
        if plan and plan.manual:
            name = self._new_name(tr("plan.current_sql"), [])
            self.steps = [dict(kind="sql", name=name, input=self.sources[0].alias, sql=plan.sql)]
        self.schemas = {}
        self.worker = None
        self._editing = None
        self._validated = None
        self._schema_plan = None
        self._pending = None
        self._refresh_steps = False
        self.cancel = threading.Event()
        self._used = False
        self._build()
        self._refresh()

    def _build(self):
        layout = CdwVBoxLayout(self, role=LayoutRole.SECTION, theme=self.theme)
        content = CdwHBoxLayout(role=LayoutRole.ROW, theme=self.theme)
        layout.addLayout(content, 1)
        self.sidebar = CdwWidget(theme=self.theme)
        left = CdwVBoxLayout(self.sidebar, role=LayoutRole.ROW, theme=self.theme)
        content.addWidget(self.sidebar, 2)
        sources = self._bar(left, tr("plan.sources"))
        self.source_table = self._table(left, tr("plan.alias"), tr("dbfile.source"))
        self.load_button = self._icon(sources, IconName.REFRESH, tr("plan.load"),
                                      lambda: self.run_preview(refresh=True))
        self._icon(sources, IconName.ADD, tr("common.add"), lambda: self.source())
        self._icon(sources, IconName.EDIT, tr("common.edit"), lambda: self.source(True))
        self._icon(sources, IconName.DELETE, tr("common.delete"), self.delete_source)
        self.source_table.cellDoubleClicked.connect(lambda *_: self.source(True))
        steps = self._bar(left, tr("plan.steps"))
        self.step_table = self._table(left, tr("plan.apply"), tr("plan.one_step"), tr("common.name"))
        for column in (0, 1):
            self.step_table.horizontalHeaderItem(column).setTextAlignment(Qt.AlignCenter)
        self.add_step_button = self._icon(steps, IconName.ADD, tr("plan.add_step"), self.add_step)
        self.step_buttons = [
            self._icon(steps, IconName.EDIT, tr("common.edit"), self.edit),
            self._icon(steps, IconName.DELETE, tr("common.delete"), self.delete_step),
            self._icon(steps, IconName.CHEVRON_DOWN, tr("plan.up"), lambda: self.move(-1), rotation=180),
            self._icon(steps, IconName.CHEVRON_DOWN, tr("plan.down"), lambda: self.move(1)),
        ]
        self.step_table.currentCellChanged.connect(self._step_controls)
        self.step_table.itemChanged.connect(self._toggle_step)
        self.step_table.cellDoubleClicked.connect(lambda row, column: self.edit_sql(row) if column else None)
        self.inspect_timer = QTimer(self, singleShot=True, interval=QApplication.doubleClickInterval())
        self.inspect_timer.timeout.connect(self._inspect)
        self.step_table.cellClicked.connect(self._queue_step)
        self.source_table.cellClicked.connect(self._queue_inspection)

        self.body = CdwWidget(theme=self.theme)
        workspace = CdwVBoxLayout(self.body, role=LayoutRole.FLUSH, theme=self.theme)
        content.addWidget(self.body, 5)
        self.sql_panel = SqlEditorPanel(theme=self.theme)
        self.sql_panel.requested.connect(self.configure)
        self.toolbar = self.sql_panel.toolbar
        self.actions = self.sql_panel.actions
        self.menu = self.sql_panel.menu
        style = dict(variant=ButtonVariant.TOOL, theme=self.theme)
        self.fold_button = CdwIconButton(tr("plan.fold"), icon=IconName.CHEVRON_DOWN, icon_rotation=180, **style)
        self.fold_button.clicked.connect(self._toggle_sql)
        self.toolbar.row.insertWidget(self.toolbar.row.indexOf(self.actions), self.fold_button)
        self.reload_step_button = CdwIconButton(tr("plan.reload_step"), icon=IconName.REFRESH, **style)
        self.reload_step_button.clicked.connect(self._reload_step)
        self.reload_step_button.hide()
        self.toolbar.row.addWidget(self.reload_step_button)
        self.step_name = CdwActionLineEdit(action_text=tr("plan.register"), action_icon=IconName.CHECK,
                                           theme=self.theme)
        self.step_name.setPlaceholderText(tr("plan.step_name"))
        self.step_name.setAccessibleName(tr("plan.step_name"))
        self.step_name.setObjectName("plan_step_name")
        self.step_name.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)
        self.step_name.textChanged.connect(self._sql_controls)
        self.step_name.returnPressed.connect(self.apply_draft)
        self.toolbar.row.addWidget(self.step_name)
        self.apply_button = self.step_name.action_button
        self.apply_button.clicked.connect(self.apply_draft)
        self.sql = self.sql_panel.editor
        self.sql.setPlaceholderText(tr("plan.manual_help"))
        self.sql.setPlainText(self._base_query())
        self.sql.textChanged.connect(self._sql_changed)
        self.preview = CdwResultTableView(theme=self.theme)
        self.preview.setModel(ResultTableModel(self.preview, theme=self.theme))
        self.split = CdwSectionSplitter(Qt.Vertical, theme=self.theme, inset=False)
        self.split.setObjectName("plan_query_split")
        self.split.addWidget(self.sql_panel)
        self.split.addWidget(self.preview)
        self.split.setStretchFactor(1, 1)
        self._expanded_sizes = self.INITIAL_SPLIT
        self.split.setSizes(self.INITIAL_SPLIT)
        self.split.splitterMoved.connect(self._sync_fold)
        workspace.addWidget(self.split, 1)
        self.status = CdwLabel(tr("plan.hint") if self.sources else "", theme=self.theme)
        self.status.setWordWrap(True)
        layout.addWidget(self.status)

    def _bar(self, layout, title):
        bar = CdwHBoxLayout(role=LayoutRole.ROW, theme=self.theme)
        bar.addWidget(CdwLabel(title, theme=self.theme))
        bar.addStretch()
        layout.addLayout(bar)
        return bar

    def _icon(self, layout, icon, label, callback, *, rotation=0):
        button = CdwIconButton(label, icon=icon, icon_rotation=rotation, theme=self.theme)
        button.clicked.connect(callback)
        layout.addWidget(button)
        return button

    def _table(self, layout, *labels):
        table = CdwListTable(labels, theme=self.theme)
        layout.addWidget(table, 1)
        return table

    def _base_name(self):
        return next((s["name"] for s in reversed(self.steps) if s.get("enabled", True)),
                    self.sources[0].alias if self.sources else None)

    def _base_query(self):
        return self.service.plan_sql(self.sources, (), base=self._base_name())

    @property
    def has_draft(self):
        if edit := self._editing:
            return (self.sql.toPlainText() != edit.original_sql or
                    self.step_name.text().strip() != self.steps[edit.index]["name"])
        text = self.sql.toPlainText()
        return bool(self.sources and text.strip() and text != self._base_query())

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
        index = self.step_table.currentRow()
        selected = 0 <= index < len(self.steps)
        self.add_step_button.setEnabled(bool(self.sources))
        self.step_table.setEnabled(bool(self.steps))
        movable = selected and self._editing is None
        for button, enabled in zip(self.step_buttons, (selected, movable, movable and index > 0,
                                                       movable and index+1 < len(self.steps))):
            button.setEnabled(enabled)

    def _toggle_step(self, item):
        if item.column() != 0:
            return
        index = item.row()
        step = self.steps[index]
        enabled = item.checkState() == Qt.Checked
        if enabled == step.get("enabled", True):
            return
        preserve = self._editing is not None or self.sql.toPlainText() != self._base_query()
        self.steps = self.steps.copy()
        self.steps[index] = dict(step, enabled=enabled)
        if not preserve:
            self._reset_draft()
        self.schemas = {s.alias: self.schemas[s.alias] for s in self.sources if s.alias in self.schemas}
        self._update_catalog()
        if self.worker:
            self._refresh_steps = True
        else:
            self.run_preview()

    def _sql_step(self, name):
        base = self.steps[self._editing.index]["input"] if self._editing else self._base_name()
        return dict(kind="sql", name=name, input=base, sql=self.sql.toPlainText())

    def _draft_steps(self):
        if not self._editing and not self.has_draft:
            return []
        return [self._sql_step(self._new_name(tr("plan.current_sql"), self.steps))]

    def _reset_draft(self):
        self.sql_panel.reset_chain()
        self.sql.setPlainText(self._base_query())

    def apply_draft(self):
        if self.worker or not self.apply_button.isEnabled():
            return
        self.inspect_timer.stop()
        name = self.step_name.text().strip()
        index = self._editing.index if self._editing else len(self.steps)
        taken = {s.alias.casefold() for s in self.sources}
        taken.update(s["name"].casefold() for i, s in enumerate(self.steps) if i != index)
        if name.casefold() in taken:
            self.status.setText(tr("plan.duplicate"))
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
            self.status.setText(str(exc))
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
            self.status.setText(str(exc))
            return

        def accept():
            preserve = not applying and self.sql.toPlainText() != self._base_query()
            self.steps = steps
            if applying:
                self._finish_edit()
            elif not preserve:
                self._reset_draft()
            self._refresh()
            if index >= 0:
                self.step_table.selectRow(index)
            self._show_status(tr("plan.all_steps"))

        self.run_preview(steps=plan.steps, then=accept)

    def _new_name(self, label, steps):
        return unique_name(label, [s.alias for s in self.sources] + [s["name"] for s in steps])

    def _update_catalog(self):
        stop = self._editing.index if self._editing else None
        names = [s.alias for s in self.sources]
        names.extend(s["name"] for s in self.steps[:stop] if s.get("enabled", True))
        self.sql.set_catalog({(name,): self.schemas.get(name, ()) for name in names})

    def _refresh(self):
        self._update_catalog()
        for table, rows in (
            (self.source_table, [(s.alias, Path(s.path).name if s.path else tr("common.preset")) for s in self.sources]),
            (self.step_table, [("", str(i), s["name"]) for i, s in enumerate(self.steps, 1)])):
            with QSignalBlocker(table):
                table.setRowCount(len(rows))
                for i, values in enumerate(rows):
                    for j, value in enumerate(values):
                        item = QTableWidgetItem(value)
                        if table is self.step_table and j == 0:
                            item.setCheckState(Qt.Checked if self.steps[i].get("enabled", True) else Qt.Unchecked)
                        elif table is self.step_table and j == 1:
                            item.setTextAlignment(Qt.AlignCenter)
                        table.setItem(i, j, item)
            table.fit_columns(fill_column=2 if table is self.step_table else None)
        self.actions.setEnabled(bool(self.schemas))
        self._step_controls()
        self._sql_controls()
        self.load_button.setEnabled(bool(self.sources))

    def _commit(self, sources, steps, *, source_index=None):
        self.inspect_timer.stop()
        try:
            if sources or steps:
                TaskPlan(tuple(sources), tuple(steps))
                self.service.plan_sql(sources, steps)
        except (CdwError, ValueError, KeyError) as exc:
            self.status.setText(str(exc))
            return
        sources_changed = sources != self.sources
        preserve = self._editing is not None or bool(sources and self.sql.toPlainText().strip()
                                                    and self.sql.toPlainText() != self._base_query())
        self.sources, self.steps = sources, steps
        if not preserve:
            self._reset_draft()
        if sources_changed:
            self.schemas = {}
        self._refresh()
        if not sources:
            self._validated = None
            self._schema_plan = None
            self.preview.model().set_result(None)
            self.status.clear()
            self.service.clear_preview()
            return
        if source_index is not None:
            self.source_table.selectRow(source_index)
        if sources_changed and source_index is None and not self._used:
            self.status.setText(tr("plan.hint"))
        elif sources_changed and not steps:
            self.run_preview(steps=(), source=source_index or 0)
        else:
            self.run_preview(steps=tuple(steps))

    def source(self, edit=False):
        self.inspect_timer.stop()
        index = self.source_table.currentRow() if edit else -1
        if edit and index < 0:
            return
        dialog = None
        try:
            dialog = SourcePicker(self.service, self.sources[index] if edit else None, self)
            if dialog.exec():
                sources, steps = self.sources.copy(), self.steps
                item = dialog.selected()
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
            self.status.setText(str(error))
        finally:
            if dialog is not None:
                dialog.deleteLater()

    def delete_source(self):
        index = self.source_table.currentRow()
        if index >= 0:
            if len(self.sources) == 1 and not self.steps:
                if not self._confirm_switch(tr("plan.discard_for_source")):
                    return
                self.step_name.clear()
            self._commit(self.sources[:index] + self.sources[index + 1:], self.steps)

    def edit(self):
        index = self.step_table.currentRow()
        if index >= 0:
            kind = self.steps[index]["kind"]
            if kind == "sql" or self._editing:
                self.edit_sql(index)
            else:
                # The pencil still offers the original form for legacy operations.
                self.configure(kind, index)

    def _confirm_switch(self, prompt):
        if not self.has_unapplied_changes or CdwMessageBox.question(self, tr("plan.steps"), prompt) == CdwMessageBox.Yes:
            return True
        if self._editing:
            self.step_table.selectRow(self._editing.index)
        self._focus_sql()
        return False

    def add_step(self):
        if self.worker or not self.sources:
            return
        self.inspect_timer.stop()
        if not self._confirm_switch(tr("plan.discard_for_new")):
            return
        self.step_table.setCurrentCell(-1, -1)
        self._finish_edit()
        self._focus_sql()

    def edit_sql(self, index):
        self.inspect_timer.stop()
        if self.worker or not 0 <= index < len(self.steps):
            return
        if self._editing and self._editing.index == index:
            self._focus_sql()
            return
        step = self.steps[index]
        try:
            text = self.service.editable_step_sql(step)
        except (CdwError, ValueError, KeyError) as error:
            self.status.setText(str(error))
            return
        if not self._confirm_switch(tr("plan.discard_for_edit").format(name=step["name"])):
            return
        self._editing = _StepEdit(index, text)
        self._edit_controls()
        self._reload_step()

    def _sync_fold(self):
        expanded = bool(self.sql.height())
        self.fold_button.set_icon_rotation(180 if expanded else 0)
        label = tr("plan.fold") if expanded else tr("plan.expand")
        self.fold_button.setToolTip(label)
        self.fold_button.setAccessibleName(label)

    def _toggle_sql(self):
        if self.sql.height():
            self._expanded_sizes = self.split.sizes()
            self.split.setSizes([0, self.split.height()])
        else:
            self.split.setSizes(self._expanded_sizes)
        self._sync_fold()

    def _focus_sql(self):
        if not self.sql.height():
            self._toggle_sql()
        self.sql.setFocus()

    def _reload_step(self):
        if not self._editing or self.worker:
            return
        self.inspect_timer.stop()
        self.sql_panel.reset_chain()
        self.step_table.selectRow(self._editing.index)
        self.step_name.setText(self.steps[self._editing.index]["name"])
        self.sql.setPlainText(self._editing.original_sql)
        self._restore_status()
        self._focus_sql()

    def keyPressEvent(self, event):
        # Do not let Escape dismiss the whole task dialog while editing SQL.
        if event.key() == Qt.Key_Escape and (self._editing or self.has_unapplied_changes) and not self.worker:
            event.accept()
            return
        super().keyPressEvent(event)

    def _edit_controls(self):
        self._update_catalog()
        edit = self._editing
        self.reload_step_button.setVisible(edit is not None)
        label = tr("plan.apply") if edit else tr("plan.register")
        self.apply_button.setAccessibleName(label)
        self.apply_button.setToolTip(label)
        self._step_controls()

    def _finish_edit(self):
        self._editing = None
        self.step_name.clear()
        self._reset_draft()
        self._edit_controls()
        self._restore_status()

    def _restore_status(self):
        if self.preview.model().result is not None:
            self._show_status(self._result_title)
        else:
            self.status.clear()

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
            selected = self.source_table.currentRow()
            right = self.sources[selected].alias if 0 <= selected < len(self.sources) else None
            register = None if draft or self.has_unapplied_changes else self._register_helper
            step = self.sql_panel.prepare(kind, schemas, active[-1] if active else refs[0], right=right,
                                          reserved=[s["name"] for s in self.steps], on_register=register)
            if step is not None:
                self._insert_sql([*draft, step])
                self._focus_sql()
            return
        dialog = StepDialog(kind, schemas, self.steps[index], self)
        try:
            if dialog.exec():
                steps = self._renamed(self.steps, self.steps[index]["name"], dialog.step["name"], index + 1)
                steps[index] = dialog.step if self.steps[index].get("enabled", True) else dict(dialog.step, enabled=False)
                self._validate_steps(steps, index)
        except ValueError as exc:
            self.status.setText(str(exc))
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
            self.status.setText(str(exc))

    def delete_step(self):
        i = self.step_table.currentRow()
        if i >= 0:
            removed = self.steps[i]
            steps = change_reference(self.steps[:i] + self.steps[i+1:], removed["name"], removed["input"])
            self._validate_steps(steps, min(i, len(steps)-1))

    def move(self, delta):
        index = self.step_table.currentRow()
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

    def plan(self, destination=None):
        if not self.sources:
            return None
        sql = self.service.plan_sql(self.sources, self.steps)
        return TaskPlan(tuple(self.sources), tuple(self.steps), sql, False, destination)

    def _queue_inspection(self):
        if self.schemas:
            self._inspect_step = None
            self.inspect_timer.start()

    def _queue_step(self, row, column):
        self.inspect_timer.stop()
        if column and not self.worker:
            self._inspect_step = row
            self.inspect_timer.start()

    def _inspect(self):
        if self._inspect_step is not None:
            row = self._inspect_step
            steps = tuple(self.steps[:row + 1])
            self.run_preview(steps=steps, label=tr("plan.until_step").format(name=steps[-1]["name"]))
        elif (row := self.source_table.currentRow()) >= 0:
            self.run_preview(steps=(), source=row)

    def run_preview(self, *, refresh=False, steps=None, source=0, then=None, schema_only=False, label=None):
        self.inspect_timer.stop()
        if self.worker or not self.sources:
            return
        try:
            preview = tuple(self.steps) if steps is None else steps
            plan = TaskPlan(tuple(self.sources), preview)
        except ValueError as exc:
            self.status.setText(str(exc))
            return
        self._validating = not schema_only and (preview == tuple(self.steps) or then is not None)
        if refresh or (self._validating and then is None):
            self._validated = None
        self._used = True
        self._pending = then
        self._running_plan = plan
        self.cancel = threading.Event()
        if label:
            self._label = label
        elif plan.steps == tuple(self.steps) and not source:
            self._label = tr("plan.all_steps")
        else:
            self._label = plan.steps[-1]["name"] if plan.steps else self.sources[source].alias
        if not schema_only and then is None:
            self.status.clear()
            self.preview.model().set_result(None)
        self.worker = ServerAction(lambda: self.service.preview_plan(plan, refresh, cancel=self.cancel,
                                                                    source_index=source, schema_only=schema_only))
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
            self.status.setText(str(CdwError(ErrorCode.CANCELLED)))
            self.busyChanged.emit(False)
            return
        self.busyChanged.emit(False)
        if error:
            self.status.setText(getattr(error, "details", "") or str(error))
            return
        result, schemas, _, warnings = value
        if self._validating:
            self._validated = self._running_plan.sources, self._running_plan.steps
        self._schema_plan = self._running_plan
        self.schemas.update(schemas)
        self._update_catalog()
        self.actions.setEnabled(True)
        if result is not None:
            self._warnings = warnings
            self.preview.model().set_result(result)
            self.preview.fit_columns()
            self._show_status(self._label)
        if pending:
            pending()

    def _show_status(self, title):
        self._result_title = title
        result = self.preview.model().result
        label = tr("plan.show_rows")
        status = title + "   ·   " + label.format(rows=len(result.rows), cols=len(result.columns))
        if self._warnings:
            status += "   ·   " + ", ".join(self._warnings) + "   " + tr("plan.check_join")
        self.status.setText(status)

    def dispose(self):
        self.inspect_timer.stop()
        self.cancel_preview()
        if self._used:
            try:
                self.service.clear_preview()
            except CdwError:
                pass
