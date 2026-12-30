"""Undoable edits to environment rows, including incomplete and duplicate names."""
from functools import partial

from qtpy.QtCore import QItemSelectionModel, QSignalBlocker, Qt
from qtpy.QtGui import QUndoCommand, QUndoStack
from qtpy.QtWidgets import QAbstractItemView, QTableWidgetItem

from cdw.i18n import tr
from cdw.ui.batch_rows import BatchRows
from cdw.ui.editable import MatchDelegate
from cdw.ui.widgets import CdwListTable


class _Change(QUndoCommand):
    def __init__(self, apply, revert):
        super().__init__()
        self.apply = apply
        self.revert = revert

    def redo(self):
        self.apply()

    def undo(self):
        self.revert()


class EnvironmentTable(CdwListTable):
    NAME_COLUMN = 0
    VALUE_COLUMN = 1

    def __init__(self, *, theme):
        super().__init__((tr("collection.environment.name"), tr("collection.environment.value")),
                         multiple=True, theme=theme)
        self.batch = BatchRows(self)
        self.setObjectName("environment_variables")
        self.setProperty("cdwAttached", True)
        self.setEditTriggers(QAbstractItemView.DoubleClicked | QAbstractItemView.EditKeyPressed |
                             QAbstractItemView.AnyKeyPressed)
        self.setItemDelegate(MatchDelegate(self))
        self.history = QUndoStack(self)
        self.history.setUndoLimit(100)
        self.original_order = ()
        self.itemChanged.connect(self._changed)
        self.horizontalHeader().setSectionsClickable(True)
        self.horizontalHeader().sectionClicked.connect(self._select_column)

    def _select_column(self, column):
        if self.rowCount():
            index = self.model().index(0, column)
            self.selectionModel().setCurrentIndex(index, QItemSelectionModel.ClearAndSelect |
                                                  QItemSelectionModel.Columns)

    def show_matches(self, matches, active=None):
        delegate = self.itemDelegate()
        delegate.matches = matches
        delegate.active = active[2] if active else None
        if active:
            row, column, _ = active
            self.setCurrentCell(row, column, QItemSelectionModel.NoUpdate)
            self.scrollToItem(self.item(row, column))
        self.viewport().update()

    def replace_cells(self, values):
        changes = [(row, column, self.item(row, column).text(), value)
                   for (row, column), value in values.items() if self.item(row, column).text() != value]
        if changes:
            def apply(forward):
                with QSignalBlocker(self):
                    for row, column, before, after in changes:
                        item = self.item(row, column)
                        text = after if forward else before
                        item.setData(Qt.UserRole, text)
                        item.setText(text)
            self.history.push(_Change(partial(apply, True), partial(apply, False)))

    def snapshot(self):
        return self.original_order, tuple(self._row(i) for i in range(self.rowCount()))

    def _row(self, row):
        return self.item(row, self.NAME_COLUMN).text(), self.item(row, self.VALUE_COLUMN).text()

    def _fill(self, row, values):
        for column, text in enumerate(values):
            item = QTableWidgetItem(text)
            item.setData(Qt.UserRole, text)
            self.setItem(row, column, item)

    def selected_rows(self):
        return self.batch.selected()

    def _select_rows(self, rows):
        self.batch.select(rows)

    def _replace(self, order, rows, selected=()):
        with QSignalBlocker(self):
            self.original_order = order
            self.setRowCount(0)
            self.setRowCount(len(rows))
            for row, values in enumerate(rows):
                self._fill(row, values)
        self.fit_columns(fill_column=self.VALUE_COLUMN)
        self._select_rows(selected)

    def load(self, values, *, refresh=False):
        # Display names alphabetically but preserve the child's environment order.
        order, rows = tuple(values), tuple(sorted(values.items()))
        if not refresh:
            self.history.clear()
            self._replace(order, rows)
            return
        previous_order, previous = self.snapshot()
        if (order, rows) != (previous_order, previous):
            restore = partial(self._replace, self.original_order, previous, self.selected_rows())
            self.history.push(_Change(partial(self._replace, order, rows), restore))

    def _changed(self, item):
        previous, text = item.data(Qt.UserRole), item.text()
        if previous != text:
            change = partial(self._set_text, item.row(), item.column())
            self.history.push(_Change(partial(change, text), partial(change, previous)))

    def _set_text(self, row, column, text):
        item = self.item(row, column)
        with QSignalBlocker(self):
            item.setData(Qt.UserRole, text)
            if item.text() != text:
                item.setText(text)
                self.setCurrentCell(row, column)
                self.scrollToItem(item)

    def _insert(self, rows):
        with QSignalBlocker(self):
            for row, values in rows:
                self.insertRow(row)
                self._fill(row, values)
        self._select_rows([row for row, _ in rows])

    def _remove(self, rows):
        with QSignalBlocker(self):
            self.clearSelection()
            for row, _ in reversed(rows):
                self.removeRow(row)
        self.batch.refresh()

    def add_variable(self):
        row = self.rowCount()
        rows = ((row, ("", "")),)
        self.history.push(_Change(partial(self._insert, rows), partial(self._remove, rows)))
        self.editItem(self.item(row, self.NAME_COLUMN))

    def move_selected(self, delta):
        rows = self.selected_rows()
        if not rows or rows[0] + delta < 0 or rows[-1] + delta >= self.rowCount():
            return

        self.history.push(_Change(partial(self.batch.shift, rows, delta),
                                  partial(self.batch.shift, tuple(i + delta for i in rows), -delta)))

    def remove_selected(self):
        rows = [(row, self._row(row)) for row in self.selected_rows()]
        if rows:
            self.history.push(_Change(partial(self._remove, rows), partial(self._insert, rows)))
