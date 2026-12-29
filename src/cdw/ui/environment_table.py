"""Undoable edits to environment rows, including incomplete and duplicate names."""
from functools import partial

from qtpy.QtCore import QItemSelection, QItemSelectionModel, QSignalBlocker, Qt
from qtpy.QtGui import QUndoCommand, QUndoStack
from qtpy.QtWidgets import QAbstractItemView, QTableWidgetItem

from cdw.i18n import tr
from cdw.ui.editable import TextCellEditor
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
        self.setObjectName("environment_variables")
        self.setProperty("cdwAttached", True)
        self.setEditTriggers(QAbstractItemView.DoubleClicked | QAbstractItemView.EditKeyPressed |
                             QAbstractItemView.AnyKeyPressed)
        self.setItemDelegate(TextCellEditor(self))
        self.history = QUndoStack(self)
        self.history.setUndoLimit(100)
        self.original_order = ()
        self.itemChanged.connect(self._changed)

    def _row(self, row):
        return self.item(row, self.NAME_COLUMN).text(), self.item(row, self.VALUE_COLUMN).text()

    def _fill(self, row, values):
        for column, text in enumerate(values):
            item = QTableWidgetItem(text)
            item.setData(Qt.UserRole, text)
            self.setItem(row, column, item)

    def _selected_rows(self):
        return tuple(sorted(index.row() for index in self.selectionModel().selectedRows()))

    def _select_rows(self, rows):
        if not rows:
            return
        selection = QItemSelection()
        for row in rows:
            selection.select(self.model().index(row, self.NAME_COLUMN), self.model().index(row, self.VALUE_COLUMN))
        self.setCurrentCell(rows[0], self.NAME_COLUMN, QItemSelectionModel.NoUpdate)
        self.selectionModel().select(selection, QItemSelectionModel.ClearAndSelect)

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
        previous = tuple(self._row(i) for i in range(self.rowCount()))
        if (order, rows) != (self.original_order, previous):
            restore = partial(self._replace, self.original_order, previous, self._selected_rows())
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
        for row, _ in reversed(rows):
            self.removeRow(row)

    def add_variable(self):
        row = self.rowCount()
        rows = ((row, ("", "")),)
        self.history.push(_Change(partial(self._insert, rows), partial(self._remove, rows)))
        self.editItem(self.item(row, self.NAME_COLUMN))

    def remove_selected(self):
        rows = [(row, self._row(row)) for row in self._selected_rows()]
        if rows:
            self.history.push(_Change(partial(self._remove, rows), partial(self._insert, rows)))
