"""Definition grid for new columns and table-owned keys and indexes."""
from qtpy.QtCore import QPersistentModelIndex, Qt, Signal
from qtpy.QtWidgets import QHeaderView, QTableWidgetItem

from cdw.domain.contracts import UniqueKey
from cdw.domain.schema import COLUMN_TYPES, Column
from cdw.i18n import tr
from cdw.ui.row_editor import RowDeleteButton
from cdw.ui.widgets import CdwComboBox, CdwLineEdit, CdwListTable


class SchemaColumns(CdwListTable):
    keys_changed = Signal()

    def __init__(self, *, theme):
        super().__init__((tr("keys.hint"), tr("schema.dtype"), tr("schema.required"),
                          tr("schema.key"), tr("schema.index"), ""), theme=theme)
        self.verticalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
        for column in (2, 3, 4):
            self.horizontalHeaderItem(column).setTextAlignment(Qt.AlignCenter)
        self.itemChanged.connect(self._changed)

    def fit_columns(self, *, fill_column=None):
        header = self.horizontalHeader()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(QHeaderView.Stretch)
        for i in range(2, 6):
            header.setSectionResizeMode(i, QHeaderView.ResizeToContents)

    def _changed(self, item):
        if item.column() == 3:
            required = self.item(item.row(), 2)
            if required is not None and required.flags() & Qt.ItemIsEnabled:
                if item.checkState() == Qt.Checked:
                    required.setData(Qt.UserRole, required.checkState() == Qt.Checked)
                    required.setCheckState(Qt.Checked)
                    required.setFlags(required.flags() & ~Qt.ItemIsUserCheckable)
                else:
                    required.setFlags(required.flags() | Qt.ItemIsUserCheckable)
                    required.setCheckState(Qt.Checked if required.data(Qt.UserRole) else Qt.Unchecked)
            self.keys_changed.emit()

    def _remove(self, index):
        self.removeRow(index.row())
        self.keys_changed.emit()

    def add_column(self, column=None, *, key=False, indexed=False, locked=False):
        row = self.rowCount()
        self.insertRow(row)
        name = CdwLineEdit(column.name if column else "", theme=self.theme)
        name.setReadOnly(locked)
        dtype = CdwComboBox(theme=self.theme)
        dtype.setEditable(True)
        dtype.setInsertPolicy(CdwComboBox.NoInsert)
        dtype.addItems(COLUMN_TYPES)
        dtype.setCurrentText(column.dtype if column else COLUMN_TYPES[0])
        dtype.setEnabled(not locked)
        self.setCellWidget(row, 0, name)
        self.setCellWidget(row, 1, dtype)
        for i, checked in enumerate((column and column.required, key, indexed), 2):
            item = QTableWidgetItem()
            item.setCheckState(Qt.Checked if checked else Qt.Unchecked)
            if locked and i == 2:
                item.setFlags(Qt.ItemIsSelectable)
            self.setItem(row, i, item)
        if not locked:
            remove = RowDeleteButton(theme=self.theme, fill_cell=True)
            index = QPersistentModelIndex(self.model().index(row, 5))
            remove.clicked.connect(lambda: self._remove(index))
            self.setCellWidget(row, 5, remove)
        if column is None:
            self.scrollToBottom()
            name.setFocus()

    def load(self, columns, *, keys=UniqueKey(), indexes=(), locked=False):
        self.setRowCount(0)
        self.setColumnHidden(5, locked)
        self.blockSignals(True)
        try:
            for column in columns:
                key = column.name in keys.unique_columns
                self.add_column(column, key=key, indexed=column.name in indexes, locked=locked)
                if key and not locked:
                    self._changed(self.item(self.rowCount() - 1, 3))
        finally:
            self.blockSignals(False)
        self.keys_changed.emit()

    def checked(self, column):
        return tuple(self.cellWidget(row, 0).text() for row in range(self.rowCount())
                     if self.item(row, column).checkState() == Qt.Checked)

    def columns(self):
        return tuple(Column(self.cellWidget(row, 0).text(), self.cellWidget(row, 1).currentText(),
                            self.item(row, 2).checkState() == Qt.Checked) for row in range(self.rowCount()))
