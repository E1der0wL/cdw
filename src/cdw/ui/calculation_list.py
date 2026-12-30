"""Ordered preset calculations. Hidden columns still participate in evaluation."""
from dataclasses import replace

from qtpy.QtCore import QSignalBlocker, Qt, Signal
from qtpy.QtWidgets import QSizePolicy, QTableWidgetItem

from cdw.i18n import tr
from cdw.ui.calculations import CalculationDialog, MODES, OP_LABELS
from cdw.ui.design.icons import IconName
from cdw.ui.design.spec import LayoutRole
from cdw.ui.widgets import CdwIconButton, CdwListTable, CdwSectionHeader, CdwVBoxLayout, CdwWidget


class _CalculationTable(CdwListTable):
    VISIBLE_ROWS = 4

    def _content_width(self, column):
        width = super()._content_width(column)
        return width + 2 * self.theme.current.metric("padding_x") if column == 3 else width

    def fit_height(self):
        rows = min(self.rowCount(), self.VISIBLE_ROWS)
        height = self.horizontalHeader().sizeHint().height() + rows * self.verticalHeader().defaultSectionSize()
        self.setFixedHeight(height + 2 * self.frameWidth())


class CalculationList(CdwWidget):
    changed = Signal()

    def __init__(self, specs, *, theme):
        super().__init__(theme=theme)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.specs = tuple(specs)
        self.columns = ()
        self.types = {}
        self.sample = {}
        self.has_preview = False
        layout = CdwVBoxLayout(self, role=LayoutRole.ROW, theme=theme)
        header = CdwSectionHeader(tr("plan.calculate"), theme=theme)
        layout.addLayout(header)
        labels = (tr("calc.hidden"), tr("calc.order"), tr("sheet.name"), tr("calc.mode"))
        self.table = _CalculationTable(labels, theme=theme)
        self.table.setAccessibleName(tr("plan.calculate"))
        for column in (0, 1):
            self.table.horizontalHeaderItem(column).setTextAlignment(Qt.AlignCenter)
        layout.addWidget(self.table)

        def button(label, icon, action, rotation=0):
            widget = CdwIconButton(label, icon=icon, icon_rotation=rotation, theme=theme)
            widget.set_header_action()
            widget.clicked.connect(lambda: action())
            header.addWidget(widget)
            return widget

        self.add_button = button(tr("common.add"), IconName.ADD, lambda: self.open_column(-1))
        self.edit_button = button(tr("common.edit"), IconName.EDIT, lambda: self.open_column(self.table.currentRow()))
        self.delete_button = button(tr("common.delete"), IconName.DELETE, self.remove)
        self.up = button(tr("plan.up"), IconName.CHEVRON_DOWN, lambda: self.move_column(-1), 180)
        self.down = button(tr("plan.down"), IconName.CHEVRON_DOWN, lambda: self.move_column(1))
        self.table.currentCellChanged.connect(self._sync)
        self.table.itemChanged.connect(self._toggle_hidden)
        self.table.cellDoubleClicked.connect(lambda row, col: self.open_column(row) if col else None)
        self.theme.changed.connect(self.table.fit_height)
        self._refresh(0)

    def _sync(self):
        index = self.table.currentRow()
        for button in (self.edit_button, self.delete_button, self.up, self.down):
            button.setVisible(bool(self.specs))
        self.edit_button.setEnabled(index >= 0)
        self.delete_button.setEnabled(index >= 0)
        self.up.setEnabled(index > 0)
        self.down.setEnabled(0 <= index < len(self.specs) - 1)

    def _refresh(self, index):
        table = self.table
        with QSignalBlocker(table):
            table.setRowCount(len(self.specs))
            for row, spec in enumerate(self.specs):
                label = OP_LABELS[spec.regex.mode] if spec.regex else MODES[spec.mode]
                check = QTableWidgetItem()
                check.setCheckState(Qt.Checked if spec.hidden else Qt.Unchecked)
                number = QTableWidgetItem(str(row + 1))
                number.setTextAlignment(Qt.AlignCenter)
                table.setItem(row, 0, check)
                table.setItem(row, 1, number)
                table.setItem(row, 2, QTableWidgetItem(spec.name))
                table.setItem(row, 3, QTableWidgetItem(label))
            table.setVisible(bool(self.specs))
            table.fit_height()
            table.fit_columns(fill_column=2)
            if self.specs:
                table.setCurrentCell(min(index, len(self.specs) - 1), 2)
        self._sync()

    def _toggle_hidden(self, item):
        if item.column() != 0:
            return
        row = item.row()
        hidden = item.checkState() == Qt.Checked
        if hidden != self.specs[row].hidden:
            specs = list(self.specs)
            specs[row] = replace(specs[row], hidden=hidden)
            self.specs = tuple(specs)
            self.changed.emit()

    def _update(self, items, index):
        self.specs = tuple(items)
        self._refresh(index)
        self.changed.emit()

    def open_column(self, index):
        items = list(self.specs)
        stop = len(items) if index < 0 else index
        names = {name: self.types.get(name, "") for name in self.columns}
        names.update((spec.name, self.types.get(spec.name, spec.dtype)) for spec in items[:stop])
        if not self.has_preview:
            names = dict.fromkeys(names, "")
        dialog = CalculationDialog(self, names, items[index] if index >= 0 else None, sample=self.sample)
        try:
            if dialog.exec():
                items[stop:stop + 1] = [dialog.spec]
                self._update(items, stop)
        finally:
            dialog.deleteLater()

    def move_column(self, delta):
        index = self.table.currentRow()
        target = index + delta
        if index < 0 or not 0 <= target < len(self.specs):
            return
        items = list(self.specs)
        items[index], items[target] = items[target], items[index]
        self._update(items, target)

    def remove(self):
        index = self.table.currentRow()
        if index >= 0:
            items = list(self.specs)
            del items[index]
            self._update(items, index)
