"""Editable cells use source row numbers regardless of proxy order."""

from collections import deque

from cdw.domain.contracts import CdwError
from cdw.domain.sheets import Grid

from qtpy.QtCore import QEvent, Qt, Signal
from qtpy.QtGui import QColor
from qtpy.QtWidgets import QStyledItemDelegate

from cdw.ui.models import ResultTableModel
from cdw.ui.widgets import CdwLineEdit


class TextCellEditor(QStyledItemDelegate):
    """Single-line table editor with explicit commit and modification signals."""

    modified = Signal()

    def createEditor(self, parent, option, index):
        editor = CdwLineEdit(parent)
        editor.setMaxLength(2_147_483_647)
        editor.setMinimumHeight(0)
        alignment = index.data(Qt.TextAlignmentRole)
        if alignment:
            editor.setAlignment(Qt.Alignment(alignment))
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


class CellEditor(TextCellEditor):
    fillRequested = Signal(str)

    def eventFilter(self, editor, event):
        if (event.type() == QEvent.KeyPress and event.key() in (Qt.Key_Return, Qt.Key_Enter)
                and event.modifiers() & Qt.ControlModifier):
            value = editor.text()
            self.closeEditor.emit(editor, QStyledItemDelegate.EndEditHint.RevertModelCache)
            self.fillRequested.emit(value)
            return True
        return super().eventFilter(editor, event)


class EditableResultModel(ResultTableModel):
    pendingChanged = Signal()
    invalid = Signal(str)

    def __init__(self, parent, *, theme):
        super().__init__(parent, theme=theme)
        self.editable = True
        self._undo = deque(maxlen=100)
        self._redo = []

    def set_result(self, result):
        self.original = result
        self.grid = self.baseline = Grid.start(result)
        super().set_result(result)

    @property
    def dirty(self):
        return self.grid is not self.baseline and (self.grid.dirty or self.baseline.dirty)

    @property
    def pending(self):
        return {(r, c): v for c, f in enumerate(self.grid.fields) for r, v in f.edits()}

    @property
    def can_undo(self):
        return self.editable and bool(self._undo)

    @property
    def can_redo(self):
        return self.editable and bool(self._redo)

    def cell(self, row, column):
        return self.grid.cell(row, column)

    def flags(self, index):
        flags = super().flags(index)
        if self.editable and index.isValid():
            value = self.cell(index.row(), index.column())
            if not isinstance(value, (list, tuple, bytes, dict)):
                flags |= Qt.ItemIsEditable
        return flags

    def data(self, index, role=Qt.DisplayRole):
        if index.isValid() and self.editable:
            row, col = index.row(), index.column()
            if role == Qt.EditRole:
                value = self.cell(row, col)
                return "" if value is None else str(value)
            if role in (Qt.ForegroundRole, Qt.BackgroundRole) and self.grid.changed(row, col):
                color = "selection_text" if role == Qt.ForegroundRole else "selection"
                return QColor(self.theme.current.colors[color])
        return super().data(index, role)

    def setData(self, index, value, role=Qt.EditRole):
        if role != Qt.EditRole or not index.isValid() or not self.flags(index) & Qt.ItemIsEditable:
            return False
        row, col = index.row(), index.column()
        try:
            self.apply(self.grid.fill([row], [col], value))
        except CdwError as exc:
            self.invalid.emit(exc.details)
            return False
        return True

    def apply(self, grid):
        if self.editable and grid is not self.grid:
            self._undo.append(self.grid)
            self._redo.clear()
            self._show(grid)

    def undo(self):
        if self.can_undo:
            self._redo.append(self.grid)
            self._show(self._undo.pop())

    def redo(self):
        if self.can_redo:
            self._undo.append(self.grid)
            self._show(self._redo.pop())

    def _show(self, grid):
        result = self.original if grid is self.baseline else grid.result()
        reset = (grid.order is not self.grid.order or self.result.columns != result.columns
                 or self.result.types != result.types)
        if reset:
            self.beginResetModel()
        self.grid = grid
        self.result = result
        if reset:
            self.endResetModel()
        elif self.rowCount() and self.columnCount():
            self.dataChanged.emit(self.index(0, 0), self.index(self.rowCount() - 1, self.columnCount() - 1))
        self.pendingChanged.emit()

    def finish(self):
        self._undo.clear()
        self._redo.clear()
        self._show(self.baseline)
