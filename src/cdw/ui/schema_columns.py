"""Definition grid for new columns and table-owned keys and indexes."""
from types import SimpleNamespace

from qtpy.QtCore import QPersistentModelIndex, QSignalBlocker, Qt, Signal
from qtpy.QtWidgets import QHeaderView, QTableWidgetItem

from cdw.domain.contracts import UniqueKey
from cdw.domain.schema import COLUMN_TYPES, Column, DefaultKind
from cdw.i18n import tr
from cdw.ui.batch_rows import BatchRows
from cdw.ui.row_editor import EditableRows
from cdw.ui.schema_defaults import DefaultCell
from cdw.ui.widgets import CdwComboBox, CdwLineEdit


class SchemaColumns(EditableRows):
    keys_changed = Signal()
    draft_changed = Signal()
    originals = ()
    NAME, TYPE, REQUIRED, UNIQUE, INDEX, PRIMARY, DEFAULT = range(7)
    locked = False

    def __init__(self, *, theme):
        super().__init__((tr("keys.hint"), tr("schema.dtype"), tr("schema.required"),
                          tr("schema.key"), tr("schema.index"), tr("schema.primary"),
                          tr("schema.default")), theme=theme)
        self.batch = BatchRows(self, numbered=True)
        header = self.horizontalHeader()
        header.moveSection(header.visualIndex(self.DEFAULT), 2)
        header.moveSection(header.visualIndex(self.PRIMARY), 4)
        self.setProperty("cdwSchema", True)
        self.set_embedded(True)
        self.verticalHeader().show()
        self.horizontalHeader().setHighlightSections(False)
        self.verticalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
        for column in (self.REQUIRED, self.UNIQUE, self.INDEX, self.PRIMARY):
            self.horizontalHeaderItem(column).setTextAlignment(Qt.AlignCenter)
        self.itemChanged.connect(self._changed)
        self.theme.changed.connect(self._resize_sections)

    def _resize_sections(self, _style):
        self.fit_columns()

    def fit_columns(self, *, fill_column=None):
        header = self.horizontalHeader()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(QHeaderView.Fixed)
        self._spread_columns()

    def _spread_columns(self):
        if self.columnCount() <= self.DEFAULT:
            return
        style = self.theme.current
        unit = style.metric("control_height")
        header = self.horizontalHeader()
        for i in (self.REQUIRED, self.UNIQUE, self.INDEX, self.PRIMARY):
            self.setColumnWidth(i, max(unit, header.sectionSizeHint(i) - style.metric("gap_small")))
        fixed = sum(self.columnWidth(i) for i in (self.REQUIRED, self.PRIMARY, self.UNIQUE, self.INDEX))
        remaining = self.viewport().width() - fixed
        self.setColumnWidth(self.DEFAULT, max(unit * 3, min(unit * 7, remaining // 3)))
        available = remaining - self.columnWidth(self.DEFAULT)
        width = max(unit * 3, available // 2 - style.metric("gap_small"))
        self.setColumnWidth(self.NAME, width)
        self.setColumnWidth(self.TYPE, max(width, available - width))

    def snapshot(self):
        return tuple((self.cellWidget(row, self.NAME).text(), self.cellWidget(row, self.TYPE).currentText(),
                      self.cellWidget(row, self.DEFAULT).values(),
                      *(self.item(row, i).checkState() == Qt.Checked for i in
                        (self.REQUIRED, self.UNIQUE, self.INDEX, self.PRIMARY)))
                     for row in range(self.rowCount()))

    def _changed(self, item):
        if item.column() in (self.UNIQUE, self.PRIMARY) and self.cellWidget(item.row(), self.DEFAULT):
            self._sync_row(item.row())
            self.keys_changed.emit()
        if self.cellWidget(item.row(), self.DEFAULT):
            self.draft_changed.emit()

    def _sync_row(self, row):
        default = self.cellWidget(row, self.DEFAULT)
        unique = self.item(row, self.UNIQUE)
        required = self.item(row, self.REQUIRED)
        auto = default.kind.currentData() == DefaultKind.AUTO
        default.set_unique(unique.checkState() == Qt.Checked)
        force = auto or unique.checkState() == Qt.Checked or self.item(row, self.PRIMARY).checkState() == Qt.Checked
        with QSignalBlocker(self):
            unique.setFlags(Qt.ItemIsSelectable if auto else
                            Qt.ItemIsSelectable | Qt.ItemIsEnabled | Qt.ItemIsUserCheckable)
            if not default.locked:
                if force and required.flags() & Qt.ItemIsUserCheckable:
                    required.setData(Qt.UserRole, required.checkState() == Qt.Checked)
                    required.setCheckState(Qt.Checked)
                    required.setFlags(required.flags() & ~Qt.ItemIsUserCheckable)
                elif not force and not required.flags() & Qt.ItemIsUserCheckable:
                    required.setFlags(required.flags() | Qt.ItemIsUserCheckable)
                    required.setCheckState(Qt.Checked if required.data(Qt.UserRole) else Qt.Unchecked)

    def can_remove(self, rows):
        if self.locked or not rows:
            return False
        for row in rows:
            name = self.cellWidget(row, self.NAME)
            if not name or (name.isReadOnly() and name.text() in self.protected):
                return False
        return True

    def first_movable(self):
        if self.locked:
            return self.rowCount()
        if not self.originals:
            return 0
        row = self.rowCount()
        while row and not self.cellWidget(row - 1, self.NAME).isReadOnly():
            row -= 1
        return row

    def remove_selected(self):
        rows = self.batch.selected()
        if not self.can_remove(rows):
            return
        with QSignalBlocker(self):
            for row in reversed(rows):
                self.removeRow(row)
            self.clearSelection()
        self.keys_changed.emit()
        self.draft_changed.emit()

    def move_selected(self, delta):
        if self.batch.shift(self.batch.selected(), delta, first=self.first_movable()):
            self.keys_changed.emit()
            self.draft_changed.emit()

    def add_column(self, column=None, *, key=False, indexed=False, locked=False):
        row = self.rowCount()
        self.insertRow(row)
        # Qt may polish editable controls before setCellWidget reparents them.
        # Give them the grid's stylesheet context from their first paint.
        parent = self.viewport()
        name = CdwLineEdit(column.name if column else "", parent, theme=self.theme)
        name.setReadOnly(locked)
        dtype = CdwComboBox(parent, theme=self.theme)
        dtype.setEditable(True)
        dtype.setInsertPolicy(CdwComboBox.NoInsert)
        dtype.addItems(COLUMN_TYPES)
        dtype.setCurrentText(column.dtype if column else COLUMN_TYPES[0])
        dtype.lineEdit().setCursorPosition(0)
        dtype.setEnabled(not locked)
        self.setCellWidget(row, 0, name)
        self.setCellWidget(row, 1, dtype)
        for i, checked in enumerate((column and column.required, key, indexed, column and column.primary_key), 2):
            item = QTableWidgetItem()
            item.setCheckState(Qt.Checked if checked else Qt.Unchecked)
            if (locked and i == self.REQUIRED) or ((locked or self.originals) and i == self.PRIMARY):
                item.setFlags(Qt.ItemIsSelectable)
            self.setItem(row, i, item)
        default = DefaultCell(parent, dtype, column, locked=locked, theme=self.theme)
        self.setCellWidget(row, self.DEFAULT, default)
        index = QPersistentModelIndex(self.model().index(row, self.DEFAULT))
        default.changed.connect(lambda: self._sync_row(index.row()))
        default.allow_auto = not self.originals
        self._sync_row(row)
        for signal in (name.textChanged, dtype.currentTextChanged, default.changed, default.value.textChanged):
            signal.connect(lambda *_: self.draft_changed.emit())
        if column is None:
            self.batch.select((row,))
            self.scrollToBottom()
            name.setFocus()
        self.draft_changed.emit()

    def restore(self, rows, originals):
        columns = [SimpleNamespace(name=name, dtype=dtype, required=required, primary_key=primary, **default)
                   for name, dtype, default, required, _, _, primary in rows]
        self.load(columns, originals=originals, flags=[(r[4], r[5]) for r in rows])

    def load(self, columns, *, keys=UniqueKey(), indexes=(), locked=False, originals=(), flags=None):
        self.originals = originals
        names = {c.name for c in originals}
        self.protected = {c.name for c in originals if c.primary_key}
        for i, column in enumerate(originals):
            if column.default_kind == DefaultKind.AUTO:
                self.protected.update(c.name for c in originals[:i + 1])
        with QSignalBlocker(self):
            self.setRowCount(0)
        self.locked = locked
        self._spread_columns()
        self.blockSignals(True)
        try:
            for i, column in enumerate(columns):
                key, indexed = flags[i] if flags is not None else (column.name in keys.unique_columns, column.name in indexes)
                self.add_column(column, key=key, indexed=indexed, locked=locked or column.name in names)
        finally:
            self.blockSignals(False)
        self.keys_changed.emit()
        self.draft_changed.emit()

    def checked(self, column):
        return tuple(self.cellWidget(row, 0).text() for row in range(self.rowCount())
                     if self.item(row, column).checkState() == Qt.Checked)

    def columns(self):
        return tuple(Column(self.cellWidget(row, self.NAME).text(), self.cellWidget(row, self.TYPE).currentText(),
                            self.item(row, self.REQUIRED).checkState() == Qt.Checked,
                            self.item(row, self.PRIMARY).checkState() == Qt.Checked,
                            **self.cellWidget(row, self.DEFAULT).values()) for row in range(self.rowCount()))
