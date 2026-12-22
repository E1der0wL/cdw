"""Editable cells use source row numbers regardless of proxy order."""

from dataclasses import replace

from qtpy.QtCore import Qt, Signal
from qtpy.QtGui import QColor
from qtpy.QtWidgets import QStyledItemDelegate

from cdw.ui.models import ResultTableModel
from cdw.ui.widgets import CdwLineEdit


class CellEditor(QStyledItemDelegate):
    modified = Signal()

    def createEditor(self, parent, option, index):
        editor = CdwLineEdit(parent)
        editor.setMaxLength(2_147_483_647)
        editor.setMinimumHeight(0)
        editor.textEdited.connect(lambda _: self.modified.emit())
        self.editor = editor
        return editor

    def commit_active(self):
        self.commitData.emit(self.editor)
        self.closeEditor.emit(self.editor, QStyledItemDelegate.EndEditHint.NoHint)

    def setEditorData(self, editor, index):
        editor.setText(index.data(Qt.EditRole) or "")
        editor.selectAll()

    def setModelData(self, editor, model, index):
        if editor.isModified():
            model.setData(index, editor.text(), Qt.EditRole)


class EditableResultModel(ResultTableModel):
    pendingChanged = Signal()

    def __init__(self, parent, *, theme):
        super().__init__(parent, theme=theme)
        self.editable = bool(parent.snapshot.editable_table)
        self.pending = {}

    def flags(self, index):
        flags = super().flags(index)
        if self.editable and index.isValid():
            value = self.result.rows[index.row()][index.column()]
            if not isinstance(value, (list, tuple, bytes, dict)):
                flags |= Qt.ItemIsEditable
        return flags

    def data(self, index, role=Qt.DisplayRole):
        if index.isValid() and self.editable:
            key = index.row(), index.column()
            if role == Qt.EditRole:
                value = self.pending.get(key, self.result.rows[key[0]][key[1]])
                return "" if value is None else str(value)
            if key in self.pending:
                value = self.pending[key]
                if role == Qt.DisplayRole:
                    return self.NULL_TEXT if value is None else value
                if role == Qt.ForegroundRole:
                    return QColor(self.theme.current.colors["selection_text"])
                if role == Qt.BackgroundRole:
                    return QColor(self.theme.current.colors["selection"])
        return super().data(index, role)

    def setData(self, index, value, role=Qt.EditRole):
        if role != Qt.EditRole or not index.isValid() or not self.flags(index) & Qt.ItemIsEditable:
            return False
        key = index.row(), index.column()
        old = self.result.rows[key[0]][key[1]]
        if (None if old is None else str(old)) == value:
            self.pending.pop(key, None)
        else:
            self.pending[key] = value
        self.dataChanged.emit(index, index)
        self.pendingChanged.emit()
        return True

    def finish(self, updates=None):
        if updates:
            rows = list(self.result.rows)
            for row, values in updates.items():
                rows[row] = values
            self.result = replace(self.result, rows=tuple(rows))
        self.pending.clear()
        if self.rowCount() and self.columnCount():
            self.dataChanged.emit(self.index(0, 0), self.index(self.rowCount() - 1, self.columnCount() - 1))
        self.pendingChanged.emit()
