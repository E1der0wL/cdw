"""Build a named graph of sources and steps. Preview never invokes the final action."""
import threading
from pathlib import Path

from qtpy.QtCore import QThreadPool, QTimer, Qt, Signal, Slot
from qtpy.QtWidgets import QApplication, QTableWidgetItem

from cdw.domain.contracts import CdwError
from cdw.domain.plans import PlanSource, TaskPlan
from cdw.i18n import tr
from cdw.ui.database_dialogs import TaskSourceDialog
from cdw.ui.design.icons import IconName
from cdw.ui.design.spec import LayoutRole
from cdw.ui.plan_step import KINDS, StepDialog, combo
from cdw.ui.models import ResultTableModel
from cdw.ui.result_table import CdwResultTableView
from cdw.ui.background import ServerAction
from cdw.ui.widgets import (CdwButton, CdwHBoxLayout, CdwIconButton, CdwLabel, CdwLineEdit,
                            CdwListTable, CdwMenu, CdwSqlEditor, CdwVBoxLayout, CdwWidget)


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
        self.steps = list(plan.steps) if plan else []
        self.schemas = {}
        self.preview = None
        self.worker = None
        self.generated = ""
        self.cancel = threading.Event()
        self._used = False
        self._build(plan)
        self._refresh()
        self._mode()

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
        self._icon(steps, IconName.EDIT, tr("common.edit"), self.edit)
        self._icon(steps, IconName.DELETE, tr("common.delete"), self.delete_step)
        for label, delta in (("↑", -1), ("↓", 1)):
            b = CdwButton(label, theme=self.theme)
            b.setAccessibleName(tr("plan.up") if delta < 0 else tr("plan.down"))
            b.clicked.connect(lambda checked=False, d=delta: self.move(d))
            steps.addWidget(b)
        self.step_table.cellDoubleClicked.connect(lambda *_: self.edit())
        self.inspect_timer = QTimer(self, singleShot=True, interval=QApplication.doubleClickInterval())
        self.inspect_timer.timeout.connect(self._inspect)
        self.step_table.cellClicked.connect(lambda *_: self._queue_inspection(False))
        self.source_table.cellClicked.connect(lambda *_: self._queue_inspection(True))

        self.body = CdwWidget(theme=self.theme)
        right = CdwVBoxLayout(self.body, role=LayoutRole.ROW, theme=self.theme)
        content.addWidget(self.body, 5)
        mode = CdwHBoxLayout(role=LayoutRole.ROW, theme=self.theme)
        right.addLayout(mode)
        self.mode = combo(self.theme, {False: tr("plan.gui"), True: tr("plan.sql")}, bool(plan and plan.manual))
        mode.addWidget(self.mode)
        self.show_sql = CdwButton(tr("plan.show_sql"), theme=self.theme)
        self.show_sql.setCheckable(True)
        self.show_sql.clicked.connect(self._mode)
        mode.addWidget(self.show_sql)
        mode.addStretch()
        self.load_button = CdwButton(tr("plan.load"), icon=IconName.REFRESH, theme=self.theme)
        self.load_button.clicked.connect(lambda: self.run_preview(refresh=True, steps=()))
        mode.addWidget(self.load_button)
        self.run_button = CdwButton(tr("plan.preview"), icon=IconName.PLAY, theme=self.theme)
        self.run_button.clicked.connect(lambda: self.run_preview())
        mode.addWidget(self.run_button)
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
        self.sql = CdwSqlEditor(theme=self.theme)
        self.sql.setPlaceholderText(tr("plan.manual_help"))
        self.sql.setPlainText(plan.sql if plan else "")
        self.readonly = CdwSqlEditor(theme=self.theme)
        self.readonly.setReadOnly(True)
        right.addWidget(self.sql, 1)
        right.addWidget(self.readonly, 1)
        self.results = CdwVBoxLayout(role=LayoutRole.FLUSH, theme=self.theme)
        right.addLayout(self.results, 3)
        self.mode.currentIndexChanged.connect(self._mode)
        foot = CdwHBoxLayout(role=LayoutRole.ROW, theme=self.theme)
        layout.addLayout(foot)
        self.status = CdwLabel(tr("plan.hint"), theme=self.theme)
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

    def _table(self, layout, *labels):
        table = CdwListTable(labels, theme=self.theme)
        layout.addWidget(table, 1)
        return table

    def _mode(self):
        self.inspect_timer.stop()
        manual = bool(self.mode.currentData())
        self.sql.setVisible(manual)
        self.actions.setVisible(not manual)
        self.step_table.setEnabled(not manual)
        self.show_sql.setVisible(not manual)
        self.readonly.setVisible(not manual and self.show_sql.isChecked())
        if manual and not self.sql.toPlainText() and self.generated:
            self.sql.setPlainText(self.generated)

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
        self.load_button.setEnabled(bool(self.sources))
        self.run_button.setEnabled(bool(self.sources))

    def _commit(self, sources, steps, *, reload=False):
        self.inspect_timer.stop()
        try:
            if sources or steps:
                TaskPlan(tuple(sources), tuple(steps))
        except ValueError as exc:
            self.status.setText(str(exc))
            return
        self.sources, self.steps = sources, steps
        self.generated = ""
        self.readonly.clear()
        self._clear_result()
        self.columnsChanged.emit(())
        if reload:
            self.schemas = {}
            self.status.setText(tr("plan.hint"))
        self._refresh()
        if not reload and self.sources:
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
                self._commit(sources, steps, reload=True)
            dialog.deleteLater()
        except (CdwError, ValueError) as error:
            self.status.setText(str(error))

    def delete_source(self):
        index = self.source_table.currentRow()
        if index >= 0:
            self._commit(self.sources[:index] + self.sources[index + 1:], self.steps, reload=True)

    def edit(self):
        index = self.step_table.currentRow()
        if index >= 0 and not self.mode.currentData():
            self.configure(self.steps[index]["kind"], index)

    def configure(self, kind, index=None):
        self.inspect_timer.stop()
        count = len(self.steps) if index is None else index
        refs = [s.alias for s in self.sources] + [s["name"] for s in self.steps[:count]]
        if not refs or any(key not in self.schemas for key in refs):
            self.status.setText(tr("plan.hint"))
            return
        number = 1
        name = KINDS[kind]
        used = {s.alias.casefold() for s in self.sources} | {s["name"].casefold() for s in self.steps}
        while name.casefold() in used:
            number += 1
            name = f"{KINDS[kind]} {number}"
        initial = self.steps[index] if index is not None else {"name": name, "input": refs[-1] if count else refs[0]}
        dialog = StepDialog(kind, {key: self.schemas[key] for key in refs}, initial, self)
        if dialog.exec():
            steps = self.steps.copy()
            if index is None:
                steps.append(dialog.step)
            else:
                steps = change_reference(steps, initial["name"], dialog.step["name"])
                steps[index] = dialog.step
            self._commit(self.sources, steps)
        dialog.deleteLater()

    def delete_step(self):
        i = self.step_table.currentRow()
        if i >= 0 and not self.mode.currentData():
            removed = self.steps[i]
            steps = change_reference(self.steps[:i] + self.steps[i + 1:], removed["name"], removed["input"])
            self._commit(self.sources, steps)

    def move(self, delta):
        index = self.step_table.currentRow()
        if index < 0 or not 0 <= index + delta < len(self.steps) or self.mode.currentData():
            return
        steps = self.steps.copy()
        i = min(index, index + delta)
        a, b = steps[i:i + 2]
        if b["input"] == a["name"]:
            steps[i + 2:] = change_reference(steps[i + 2:], b["name"], a["name"])
            a, b = dict(a, input=b["name"]), dict(b, input=a["input"])
        steps[i:i + 2] = [b, a]
        self._commit(self.sources, steps)
        self.step_table.selectRow(index + delta)

    def plan(self, destination=None):
        if not self.sources:
            return None
        manual = bool(self.mode.currentData())
        return TaskPlan(tuple(self.sources), tuple(self.steps), self.sql.toPlainText(), manual, destination)

    def _queue_inspection(self, source):
        if self.schemas and not self.mode.currentData():
            self._source_selected = source
            self.inspect_timer.start()

    def _inspect(self):
        if self._source_selected:
            self.run_preview(steps=(), source=self.source_table.currentRow())
        else:
            self.run_preview(steps=tuple(self.steps[:self.step_table.currentRow() + 1]))

    def run_preview(self, *, refresh=False, steps=None, source=0):
        self.inspect_timer.stop()
        if self.worker or not self.sources:
            return
        try:
            plan = self.plan() if steps is None else TaskPlan(tuple(self.sources), steps)
        except ValueError as exc:
            self.status.setText(str(exc))
            return
        self._used = True
        self.cancel = threading.Event()
        self._final = steps is None or (steps == tuple(self.steps) and not source and not self.mode.currentData())
        self._label = tr("plan.all_steps") if self._final else (
            steps[-1]["name"] if steps else self.sources[source].alias)
        self._busy(True)
        self.status.setText(tr("plan.loading"))
        self._clear_result()
        self.worker = ServerAction(lambda: self.service.preview_plan(plan, refresh, cancel=self.cancel,
                                                                    source_index=source))
        self.worker.signals.completed.connect(self._completed, Qt.QueuedConnection)
        QThreadPool.globalInstance().start(self.worker)

    def _busy(self, value):
        self.sidebar.setEnabled(not value)
        self.body.setEnabled(not value)
        self.stop.setVisible(value)
        self.busyChanged.emit(value)

    def _clear_result(self):
        if self.preview is not None:
            self.results.removeWidget(self.preview)
            self.preview.hide()
            self.preview.deleteLater()
            self.preview = None

    @Slot(object, object)
    def _completed(self, value, error):
        self.worker = None
        self._busy(False)
        if error:
            self.status.setText(getattr(error, "details", "") or str(error))
            return
        result, schemas, generated, warnings = value
        self.schemas.update(schemas)
        self.actions.setEnabled(True)
        if self._final:
            self.columnsChanged.emit(result.columns)
            self.generated = generated
        self.readonly.setPlainText(generated or tr("plan.more_sql"))
        self.preview = CdwResultTableView(theme=self.theme)
        model = ResultTableModel(self.preview, theme=self.theme)
        model.set_result(result)
        self.preview.setModel(model)
        self.preview.fit_columns()
        self.results.addWidget(self.preview)
        label = tr("plan.preview_cap") if result.truncated else tr("plan.show_rows")
        status = self._label + "   ·   " + label.format(rows=len(result.rows), cols=len(result.columns))
        if warnings:
            status += "   ·   " + ", ".join(warnings) + "   " + tr("plan.check_join")
        self.status.setText(status)

    def dispose(self):
        self.inspect_timer.stop()
        self.cancel.set()
        if self._used:
            try:
                self.service.clear_preview()
            except CdwError:
                pass
