"""Ordered preset calculations. Hidden columns still participate in evaluation."""
from dataclasses import replace

from qtpy.QtCore import QSignalBlocker, Qt, Signal
from qtpy.QtWidgets import QSizePolicy, QTableWidgetItem

from cdw.domain.calculations import CalculationSchema
from cdw.i18n import tr
from cdw.ui.context_menu import bind_rows
from cdw.ui.calculations import CalculationDialog, MODES, OP_LABELS
from cdw.ui.row_editor import RowActions
from cdw.ui.workspace_toolbar import AttachedToolbar
from cdw.ui.design.spec import LayoutRole
from cdw.ui.widgets import CdwListTable, CdwVBoxLayout, CdwWidget


class _CalculationTable(CdwListTable):
    VISIBLE_ROWS = 4

    def _content_width(self, column):
        width = super()._content_width(column)
        return width + 2 * self.theme.current.metric("padding_x") if column == 3 else width

    def fit_height(self):
        rows = min(self.rowCount(), self.VISIBLE_ROWS)
        height = self.horizontalHeader().sizeHint().height() + rows * self.verticalHeader().defaultSectionSize()
        margins = self.contentsMargins()
        self.setFixedHeight(height + margins.top() + margins.bottom())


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
        layout = CdwVBoxLayout(self, role=LayoutRole.FLUSH, theme=theme)
        self.toolbar = AttachedToolbar(tr("plan.calculate"), theme=theme)
        layout.addWidget(self.toolbar)
        labels = (tr("calc.hidden"), tr("calc.order"), tr("sheet.name"), tr("calc.mode"))
        self.table = _CalculationTable(labels, theme=theme)
        self.table.setProperty("cdwAttached", True)
        self.table.setAccessibleName(tr("plan.calculate"))
        for column in (0, 1):
            self.table.horizontalHeaderItem(column).setTextAlignment(Qt.AlignCenter)
        layout.addWidget(self.table)

        tools = self.row_actions = RowActions(self.toolbar.row, theme=theme, add=lambda: self.open_column(-1),
                                              edit=lambda: self.open_column(self.table.currentRow()),
                                              remove=self.remove, move=self.move_column)
        self.toolbar.row.addStretch()
        self.add_button, self.edit_button, self.delete_button = tools.add, tools.edit, tools.remove
        self.up, self.down = tools.up, tools.down
        self.table.currentCellChanged.connect(self._sync)
        bind_rows(self.table, lambda row: [
            self.edit_button, self.add_button, None, self.up, self.down, None, self.delete_button,
        ] if row >= 0 else [self.add_button])
        self.table.itemChanged.connect(self._toggle_hidden)
        self.table.cellDoubleClicked.connect(lambda row, col: self.open_column(row) if col else None)
        self.theme.changed.connect(self.table.fit_height)
        self._refresh(0)

    def _sync(self):
        self.row_actions.sync(self.table.currentRow(), len(self.specs))
        for button in (self.edit_button, self.delete_button, self.up, self.down):
            button.setVisible(bool(self.specs))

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
            self.toolbar.attached = bool(self.specs)
            self.toolbar.update()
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
        columns = CalculationSchema(names, hidden=(spec.name for spec in items[:stop] if spec.hidden))
        dialog = CalculationDialog(self, columns, items[index] if index >= 0 else None, sample=self.sample)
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
