"""Asynchronous dashboard reads and incremental rendering of the two scheduler grids."""

from qtpy.QtCore import QObject, QRunnable, QThreadPool, Qt, Signal, Slot
from qtpy.QtWidgets import QTableWidgetItem

from cdw.domain.contracts import WriteMode
from cdw.i18n import tr
from cdw.ui.schedule_presentation import SchedulePresentation


class ServerActionSignals(QObject):
    completed = Signal(object, object)


class ServerAction(QRunnable):
    """Server lifecycle may wait for another process; never block the GUI thread."""

    def __init__(self, operation):
        super().__init__()
        self.operation = operation
        self.signals = ServerActionSignals()

    @Slot()
    def run(self):
        try:
            result = self.operation()
        except Exception as exc:
            self.signals.completed.emit(None, exc)
        else:
            self.signals.completed.emit(result, None)


class DashboardReader(QObject):
    ready = Signal(object, object)

    def __init__(self, service, limit, parent):
        super().__init__(parent)
        self.service = service
        self.limit = limit
        self._active = None
        self._again = False

    def refresh(self, *, manual=True):
        if self._active is not None:
            self._again |= manual
            return
        action = ServerAction(lambda: self.service.dashboard(self.limit))
        action.signals.completed.connect(self._finish, Qt.QueuedConnection)
        self._active = action
        QThreadPool.globalInstance().start(action)

    @Slot(object, object)
    def _finish(self, snapshot, error):
        self._active = None
        if self._again:
            self._again = False
            self.refresh()
        else:
            self.ready.emit(snapshot, error)


class ScheduleTables:
    def __init__(self, table, history_table):
        self.table = table
        self.history_table = history_table
        self.entries = {}
        self.history = []
        self._schedule_rows = []
        self._history_rows = []

    @property
    def selected(self):
        item = self.table.item(self.table.currentRow(), 0)
        return self.entries.get(item.data(Qt.UserRole)) if item is not None else None

    @staticmethod
    def _row(entry, workflows, presets, tasks):
        definition = entry.definition
        workflow = workflows.get(definition.workflow_id)
        state = tr("schedule.ui.paused")
        if definition.enabled:
            state = tr("schedule.ui.enabled") if entry.next_run_at else tr("schedule.ui.completed")
        empty = SchedulePresentation.EMPTY
        action = tasks.get(workflow.task_id, empty) if workflow and workflow.task_id else tr("schedule.ui.collect_only")
        if workflow and workflow.file_path:
            action = tr("dbfile.append") if workflow.file_mode == WriteMode.APPEND else tr("dbfile.replace")
        return definition.id, (
            definition.name,
            presets.get(workflow.preset_id, empty) if workflow else empty,
            action,
            SchedulePresentation.trigger(definition.trigger),
            SchedulePresentation.timestamp(entry.next_run_at, definition.trigger.timezone), state,
            SchedulePresentation.state(entry.last_run.state) if entry.last_run else empty,
        )

    @staticmethod
    def _update(table, previous, rows, **sizing):
        if rows == previous:
            return
        blocked = table.blockSignals(True)
        try:
            table.setRowCount(len(rows))
            for row, (key, values) in enumerate(rows):
                if row < len(previous) and previous[row] == rows[row]:
                    continue
                for column, text in enumerate(values):
                    item = table.item(row, column)
                    if item is None:
                        item = QTableWidgetItem(text)
                        table.setItem(row, column, item)
                    elif item.text() != text:
                        item.setText(text)
                    if column == 0:
                        item.setData(Qt.UserRole, key)
            table.fit_columns(**sizing)
        finally:
            table.blockSignals(blocked)

    def render(self, entries, history, workflows, presets, tasks):
        selected = self.selected
        schedules = [self._row(item, workflows, presets, tasks) for item in entries]
        runs = [(run.id, (SchedulePresentation.timestamp(run.scheduled_at), run.workflow_name,
                          SchedulePresentation.state(run.state), run.details)) for run in history]
        self._update(self.table, self._schedule_rows, schedules)
        self._update(self.history_table, self._history_rows, runs, fill_column=self.history_table.columnCount() - 1)
        self._schedule_rows, self._history_rows = schedules, runs
        self.entries = {entry.definition.id: entry for entry in entries}
        self.history = history
        if selected and selected.definition.id in self.entries and self.selected != self.entries[selected.definition.id]:
            self.table.selectRow(list(self.entries).index(selected.definition.id))
