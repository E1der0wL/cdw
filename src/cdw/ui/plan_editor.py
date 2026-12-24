"""Build a named graph of sources and steps. Preview never invokes the final action."""
import threading
from pathlib import Path

from qtpy.QtCore import QThreadPool, QTimer, Qt, Signal, Slot
from qtpy.QtGui import QTextCursor
from qtpy.QtWidgets import QApplication, QTableWidgetItem

from cdw.domain.contracts import CdwError
from cdw.domain.plans import PlanSource, TaskPlan
from cdw.i18n import tr
from cdw.ui.database_dialogs import TaskSourceDialog
from cdw.ui.design.icons import IconName
from cdw.ui.design.spec import LayoutRole
from cdw.ui.plan_step import KINDS, StepDialog
from cdw.ui.models import ResultTableModel
from cdw.ui.result_table import CdwResultTableView
from cdw.ui.background import ServerAction
from cdw.ui.widgets import (CdwButton, CdwHBoxLayout, CdwIconButton, CdwLabel, CdwLineEdit,
                            CdwListTable, CdwMenu, CdwQueryEditor, CdwSectionSplitter, CdwVBoxLayout, CdwWidget)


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
            return PlanSource(alias or self.preset_combo.currentText(), preset_id=self.source["preset_id"])
        schema, table = self.source["table"]
        return PlanSource(alias or table, path=self.source["path"], schema=schema, table=table)


def change_reference(steps, old, new):
    return [{key: new if key in ("input", "right") and value == old else value
             for key, value in step.items()} for step in steps]


class PlanEditor(CdwWidget):
    columnsChanged = Signal(object)
    busyChanged = Signal(bool)

    def __init__(self, service, plan, theme):
        super().__init__(theme=theme)
        self.service = service
        self.sources = list(plan.sources) if plan else []
        self.steps = list(plan.steps) if plan and not plan.manual else []
        self.schemas = {}
        self.worker = None
        self.generated = service.plan_sql(self.sources, self.steps)
        self._preview_sql = None
        self._pending = None
        self.cancel = threading.Event()
        self._used = False
        self._build(plan)
        self._refresh()

    def _build(self, plan):
        layout = CdwVBoxLayout(self, role=LayoutRole.SECTION, theme=self.theme)
        content = CdwHBoxLayout(role=LayoutRole.ROW, theme=self.theme)
        layout.addLayout(content, 1)
        self.sidebar = CdwWidget(theme=self.theme)
        left = CdwVBoxLayout(self.sidebar, role=LayoutRole.ROW, theme=self.theme)
        content.addWidget(self.sidebar, 2)
        sources = self._bar(left, tr("plan.sources"))
        self.source_table = self._table(left, tr("plan.alias"), tr("dbfile.source"))
        self._icon(sources, IconName.ADD, tr("common.add"), lambda: self.source())
        self._icon(sources, IconName.EDIT, tr("common.edit"), lambda: self.source(True))
        self._icon(sources, IconName.DELETE, tr("common.delete"), self.delete_source)
        self.source_table.cellDoubleClicked.connect(lambda *_: self.source(True))
        steps = self._bar(left, tr("plan.steps"))
        self.step_table = self._table(left, tr("plan.one_step"), tr("plan.base"))
        self.step_buttons = [
            self._icon(steps, IconName.EDIT, tr("common.edit"), self.edit),
            self._icon(steps, IconName.DELETE, tr("common.delete"), self.delete_step),
        ]
        for label, delta in (("↑", -1), ("↓", 1)):
            b = CdwButton(label, theme=self.theme)
            b.setAccessibleName(tr("plan.up") if delta < 0 else tr("plan.down"))
            b.clicked.connect(lambda checked=False, d=delta: self.move(d))
            steps.addWidget(b)
            self.step_buttons.append(b)
        self.step_table.cellDoubleClicked.connect(lambda *_: self.edit())
        self.inspect_timer = QTimer(self, singleShot=True, interval=QApplication.doubleClickInterval())
        self.inspect_timer.timeout.connect(self._inspect)
        self.step_table.cellClicked.connect(lambda *_: self._queue_inspection(False))
        self.source_table.cellClicked.connect(lambda *_: self._queue_inspection(True))

        self.body = CdwWidget(theme=self.theme)
        right = CdwVBoxLayout(self.body, role=LayoutRole.ROW, theme=self.theme)
        content.addWidget(self.body, 5)
        bar = CdwHBoxLayout(role=LayoutRole.ROW, theme=self.theme)
        right.addLayout(bar)
        bar.addWidget(CdwLabel(tr("plan.sql_title"), theme=self.theme))
        bar.addStretch()
        self.load_button = CdwButton(tr("plan.load"), icon=IconName.REFRESH, theme=self.theme)
        self.load_button.clicked.connect(lambda: self.run_preview(refresh=True, steps=()))
        bar.addWidget(self.load_button)
        self.run_button = CdwButton(tr("plan.preview"), icon=IconName.PLAY, theme=self.theme)
        self.run_button.clicked.connect(lambda: self.run_preview())
        bar.addWidget(self.run_button)
        self.actions = CdwWidget(theme=self.theme)
        tools = CdwHBoxLayout(self.actions, role=LayoutRole.ROW, theme=self.theme)
        right.addWidget(self.actions)
        for kind in ("merge", "join", "group", "filter", "sort", "pivot"):
            b = CdwButton(KINDS[kind], theme=self.theme)
            b.clicked.connect(lambda checked=False, k=kind: self.configure(k))
            tools.addWidget(b)
        more = CdwButton(tr("plan.more"), theme=self.theme)
        self.menu = CdwMenu(more, theme=self.theme)
        for kind in list(KINDS)[6:]:
            self.menu.addAction(KINDS[kind]).triggered.connect(lambda checked=False, k=kind: self.configure(k))
        more.clicked.connect(lambda: self.menu.popup(more.mapToGlobal(more.rect().bottomLeft())))
        tools.addWidget(more)
        tools.addStretch()
        self.sql = CdwQueryEditor(theme=self.theme)
        self.sql.setPlaceholderText(tr("plan.manual_help"))
        self.sql.setPlainText(plan.sql if plan and plan.manual else self.generated)
        self.sql.textChanged.connect(self._sql_changed)
        self.preview = CdwResultTableView(theme=self.theme)
        self.preview.setModel(ResultTableModel(self.preview, theme=self.theme))
        self.split = CdwSectionSplitter(Qt.Vertical, theme=self.theme, inset=False)
        self.split.setObjectName("plan_query_split")
        self.split.addWidget(self.sql)
        self.split.addWidget(self.preview)
        self.split.setStretchFactor(1, 1)
        self.split.setSizes((130, 270))
        right.addWidget(self.split, 1)
        foot = CdwHBoxLayout(role=LayoutRole.ROW, theme=self.theme)
        layout.addLayout(foot)
        self.status = CdwLabel(tr("plan.hint") if self.sources else "", theme=self.theme)
        self.status.setWordWrap(True)
        foot.addWidget(self.status, 1)
        self.stop = CdwButton(tr("common.cancel"), icon=IconName.STOP, theme=self.theme)
        self.stop.clicked.connect(lambda: self.cancel.set())
        self.stop.hide()
        foot.addWidget(self.stop)

    def _bar(self, layout, title):
        bar = CdwHBoxLayout(role=LayoutRole.ROW, theme=self.theme)
        bar.addWidget(CdwLabel(title, theme=self.theme))
        bar.addStretch()
        layout.addLayout(bar)
        return bar

    def _icon(self, layout, icon, label, callback):
        button = CdwIconButton(icon=icon, theme=self.theme)
        button.setAccessibleName(label)
        button.setToolTip(label)
        button.clicked.connect(callback)
        layout.addWidget(button)
        return button

    def _table(self, layout, *labels):
        table = CdwListTable(labels, theme=self.theme)
        layout.addWidget(table, 1)
        return table

    def _custom(self):
        return self.sql.toPlainText() != self.generated

    def _sql_changed(self):
        self.inspect_timer.stop()
        self._preview_sql = None
        self.columnsChanged.emit(())
        self._step_controls()

    def _step_controls(self):
        editable = bool(self.steps) and not self._custom()
        self.step_table.setEnabled(editable)
        for button in self.step_buttons:
            button.setEnabled(editable)

    def _write_query(self, text):
        if text == self.sql.toPlainText():
            self._sql_changed()
            return
        # Each button insertion can be undone in a single Ctrl+Z.
        cursor = self.sql.textCursor()
        cursor.select(QTextCursor.Document)
        cursor.insertText(text)
        self.sql.setTextCursor(cursor)

    def _sql_steps(self):
        # Treat manually written SQL as the input to subsequent button actions.
        steps = self.service.sql_inputs(self.steps)
        base = steps[-1]["name"] if steps else self.sources[0].alias
        name = self._new_name(tr("plan.current_sql"), steps)
        return [*steps, dict(kind="sql", name=name, input=base, sql=self.sql.toPlainText())]

    def _new_name(self, label, steps):
        used = {s.alias.casefold() for s in self.sources} | {s["name"].casefold() for s in steps}
        name = label
        number = 1
        while name.casefold() in used:
            number += 1
            name = f"{label} {number}"
        return name

    def _refresh(self):
        for table, rows in (
            (self.source_table, [(s.alias, Path(s.path).name if s.path else tr("common.preset")) for s in self.sources]),
            (self.step_table, [(s["name"], " + ".join([s["input"], s["right"]]) if "right" in s else s["input"])
                               for s in self.steps])):
            table.setRowCount(len(rows))
            for i, values in enumerate(rows):
                for j, value in enumerate(values):
                    table.setItem(i, j, QTableWidgetItem(value))
            table.fit_columns()
        self.actions.setEnabled(bool(self.schemas))
        self._step_controls()
        self.load_button.setEnabled(bool(self.sources))
        self.run_button.setEnabled(bool(self.sources))

    def _commit(self, sources, steps, *, source_index=None):
        self.inspect_timer.stop()
        try:
            if sources or steps:
                TaskPlan(tuple(sources), tuple(steps))
        except ValueError as exc:
            self.status.setText(str(exc))
            return
        sources_changed = sources != self.sources
        preserve = sources_changed and self._custom() and bool(self.sql.toPlainText().strip())
        if preserve:
            steps = self.service.sql_inputs(steps)
        try:
            generated = self.service.plan_sql(sources, steps)
        except (CdwError, ValueError, KeyError) as exc:
            self.status.setText(str(exc))
            return
        self.sources, self.steps = sources, steps
        self.generated = generated
        self._preview_sql = None
        if not preserve:
            self._write_query(generated)
        self.columnsChanged.emit(())
        if sources_changed:
            self.schemas = {}
        self._refresh()
        if not sources:
            self.preview.model().set_result(None)
            self.status.clear()
            self.service.clear_preview()
            return
        if source_index is not None:
            self.source_table.selectRow(source_index)
        if sources_changed and source_index is None and not self._used:
            # Deleting an input in an unopened plan must not launch commands.
            self.status.setText(tr("plan.hint"))
        elif sources_changed and (not steps or preserve):
            # Inspect the selected source without executing unfinished manual SQL.
            self.run_preview(steps=(), source=source_index or 0)
        else:
            self.run_preview()

    def source(self, edit=False):
        self.inspect_timer.stop()
        index = self.source_table.currentRow() if edit else -1
        if edit and index < 0:
            return
        try:
            dialog = SourcePicker(self.service, self.sources[index] if edit else None, self)
            if dialog.exec():
                sources, steps = self.sources.copy(), self.steps
                item = dialog.selected()
                if edit:
                    steps = change_reference(steps, sources[index].alias, item.alias)
                    sources[index] = item
                else:
                    sources.append(item)
                self._commit(sources, steps, source_index=index if edit else len(sources) - 1)
            dialog.deleteLater()
        except (CdwError, ValueError) as error:
            self.status.setText(str(error))

    def delete_source(self):
        index = self.source_table.currentRow()
        if index >= 0:
            self._commit(self.sources[:index] + self.sources[index + 1:], self.steps)

    def edit(self):
        index = self.step_table.currentRow()
        if index >= 0 and not self._custom():
            if self.steps[index]["kind"] == "sql":
                self.sql.setFocus()
                self.sql.find(self.steps[index]["sql"].strip().rstrip(";"))
            else:
                self.configure(self.steps[index]["kind"], index)

    def configure(self, kind, index=None):
        self.inspect_timer.stop()
        if not self.sources or self.worker:
            return
        steps = self.steps.copy()
        schemas = self.schemas.copy()
        if self._custom():
            if index is not None:
                return
            if self._preview_sql != self.sql.toPlainText():
                self.run_preview(pending=kind)
                return
            steps = self._sql_steps()
            schemas[steps[-1]["name"]] = self.preview.model().result.columns
        count = len(steps) if index is None else index
        refs = [s.alias for s in self.sources] + [s["name"] for s in steps[:count]]
        if any(key not in schemas for key in refs):
            self.status.setText(tr("plan.hint"))
            return
        name = self._new_name(KINDS[kind], steps)
        initial = steps[index] if index is not None else {"name": name, "input": refs[-1] if count else refs[0]}
        selected = self.source_table.currentRow()
        if index is None and kind in ("join", "merge") and 0 <= selected < len(self.sources):
            target = self.sources[selected].alias
            if target != initial["input"]:
                initial["right"] = target
        dialog = StepDialog(kind, {key: schemas[key] for key in refs}, initial, self)
        if dialog.exec():
            if index is None:
                steps.append(dialog.step)
            else:
                steps = change_reference(steps, initial["name"], dialog.step["name"])
                steps[index] = dialog.step
            self._commit(self.sources, steps)
        dialog.deleteLater()

    def delete_step(self):
        i = self.step_table.currentRow()
        if i >= 0 and not self._custom():
            removed = self.steps[i]
            steps = change_reference(self.steps[:i] + self.steps[i + 1:], removed["name"], removed["input"])
            self._commit(self.sources, steps)

    def move(self, delta):
        index = self.step_table.currentRow()
        if index < 0 or not 0 <= index + delta < len(self.steps) or self._custom():
            return
        steps = self.steps.copy()
        i = min(index, index + delta)
        a, b = steps[i:i + 2]
        if "sql" in (a["kind"], b["kind"]):
            return
        if b["input"] == a["name"]:
            steps[i + 2:] = change_reference(steps[i + 2:], b["name"], a["name"])
            a, b = dict(a, input=b["name"]), dict(b, input=a["input"])
        steps[i:i + 2] = [b, a]
        self._commit(self.sources, steps)
        self.step_table.selectRow(index + delta)

    def plan(self, destination=None):
        if not self.sources:
            return None
        text = self.sql.toPlainText()
        if self._custom() or not self.steps:
            if self.service.sql_inputs(self.steps):
                return TaskPlan(tuple(self.sources), tuple(self._sql_steps()), text, False, destination)
            return TaskPlan(tuple(self.sources), (), text, True, destination)
        return TaskPlan(tuple(self.sources), tuple(self.steps), text, False, destination)

    def _queue_inspection(self, source):
        if self.schemas and (source or not self._custom()):
            self._source_selected = source
            self.inspect_timer.start()

    def _inspect(self):
        if self._source_selected:
            self.run_preview(steps=(), source=self.source_table.currentRow())
        else:
            self.run_preview(steps=tuple(self.steps[:self.step_table.currentRow() + 1]))

    def run_preview(self, *, refresh=False, steps=None, source=0, pending=None):
        self.inspect_timer.stop()
        if self.worker or not self.sources:
            return
        try:
            plan = self.plan() if steps is None else TaskPlan(tuple(self.sources), steps)
        except ValueError as exc:
            self.status.setText(str(exc))
            return
        self._used = True
        self._pending = pending
        self._preview_sql = None
        self.cancel = threading.Event()
        self._final = steps is None or (steps == tuple(self.steps) and not source and not self._custom())
        self._label = tr("plan.all_steps") if self._final else (
            steps[-1]["name"] if steps else self.sources[source].alias)
        self._busy(True)
        self.status.setText(tr("plan.loading"))
        self.preview.model().set_result(None)
        self.worker = ServerAction(lambda: self.service.preview_plan(plan, refresh, cancel=self.cancel,
                                                                    source_index=source))
        self.worker.signals.completed.connect(self._completed, Qt.QueuedConnection)
        QThreadPool.globalInstance().start(self.worker)

    def _busy(self, value):
        self.sidebar.setEnabled(not value)
        self.body.setEnabled(not value)
        self.stop.setVisible(value)
        self.busyChanged.emit(value)

    @Slot(object, object)
    def _completed(self, value, error):
        self.worker = None
        pending, self._pending = self._pending, None
        self._busy(False)
        if error:
            self.status.setText(getattr(error, "details", "") or str(error))
            return
        result, schemas, _, warnings = value
        self.schemas.update(schemas)
        self.actions.setEnabled(True)
        if self._final:
            self.columnsChanged.emit(result.columns)
            self._preview_sql = self.sql.toPlainText()
        self.preview.model().set_result(result)
        self.preview.fit_columns()
        label = tr("plan.show_rows")
        status = self._label + "   ·   " + label.format(rows=len(result.rows), cols=len(result.columns))
        if warnings:
            status += "   ·   " + ", ".join(warnings) + "   " + tr("plan.check_join")
        self.status.setText(status)
        if pending:
            self.configure(pending)

    def dispose(self):
        self.inspect_timer.stop()
        self._pending = None
        self.cancel.set()
        if self._used:
            try:
                self.service.clear_preview()
            except CdwError:
                pass
