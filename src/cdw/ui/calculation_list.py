"""Ordered preset calculations. Hidden columns still participate in evaluation."""
from dataclasses import replace

from qtpy.QtCore import QEvent, QItemSelectionModel, QSignalBlocker, Qt, Signal
from qtpy.QtWidgets import QSizePolicy, QTableWidgetItem

from cdw.domain.calculations import CalculationSchema
from cdw.i18n import tr
from cdw.ui.batch_rows import BatchRows
from cdw.ui.context_menu import bind_rows
from cdw.ui.calculation_operations import OP_LABELS
from cdw.ui.calculations import CalculationDialog, MODES
from cdw.ui.row_editor import RowActions
from cdw.ui.workspace_toolbar import AttachedToolbar
from cdw.ui.design.spec import LayoutRole
from cdw.ui.widgets import CdwListTable, CdwVBoxLayout, CdwWidget


class _CalculationTable(CdwListTable):
    NAME, MODE, HIDDEN = range(3)
    VISIBLE_ROWS = 4

    def selectionCommand(self, index, event=None):
        # Toggling output visibility must not replace a batch selection.
        if (index.column() == self.HIDDEN and event is not None
                and event.type() in (QEvent.MouseButtonPress, QEvent.MouseButtonRelease)
                and event.button() == Qt.LeftButton):
            return QItemSelectionModel.NoUpdate
        return super().selectionCommand(index, event)

    def _content_width(self, column):
        width = super()._content_width(column)
        return width + 2 * self.theme.current.metric("padding_x") if column == self.MODE else width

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
        self.environments = None
        self.inherit = None
        self.specs = tuple(specs)
        self.columns = ()
        self.types = {}
        self.sample = {}
        self.has_preview = False
        layout = CdwVBoxLayout(self, role=LayoutRole.FLUSH, theme=theme)
        self.toolbar = AttachedToolbar(tr("plan.calculate"), theme=theme)
        layout.addWidget(self.toolbar)
        labels = (tr("sheet.name"), tr("calc.mode"), tr("calc.hidden"))
        self.table = _CalculationTable(labels, theme=theme)
        self.table.setProperty("cdwAttached", True)
        self.table.setAccessibleName(tr("plan.calculate"))
        self.table.batch = BatchRows(self.table, numbered=True)
        self.table.horizontalHeaderItem(self.table.HIDDEN).setTextAlignment(Qt.AlignCenter)
        layout.addWidget(self.table)

        tools = self.row_actions = RowActions(self.toolbar.row, theme=theme, add=lambda: self.open_column(-1),
                                              edit=self.edit_selected, batch=True,
                                              remove=self.remove, move=self.move_column)
        self.toolbar.row.addStretch()
        self.add_button, self.edit_button, self.delete_button = tools.add, tools.edit, tools.remove
        self.up, self.down = tools.up, tools.down
        self.table.itemSelectionChanged.connect(self._sync)
        bind_rows(self.table, lambda row: [
            self.edit_button, self.add_button, None, self.up, self.down, None, self.delete_button,
        ] if row >= 0 else [self.add_button])
        self.table.itemChanged.connect(self._toggle_hidden)
        self.table.cellDoubleClicked.connect(
            lambda row, col: self.open_column(row) if col != self.table.HIDDEN else None)
        self.theme.changed.connect(self.table.fit_height)
        self._refresh()

    def _sync(self):
        rows = self.table.batch.selected()
        self.row_actions.sync_batch(rows, len(self.specs))
        self.edit_button.setVisible(len(rows) == 1)
        self.edit_button.setEnabled(len(rows) == 1)

    def edit_selected(self):
        rows = self.table.batch.selected()
        if len(rows) == 1:
            self.open_column(rows[0])

    def _refresh(self, index=None):
        table = self.table
        with QSignalBlocker(table):
            table.setRowCount(len(self.specs))
            for row, spec in enumerate(self.specs):
                label = OP_LABELS[spec.regex.mode] if spec.regex else MODES[spec.mode]
                check = QTableWidgetItem()
                check.setCheckState(Qt.Checked if spec.hidden else Qt.Unchecked)
                table.setItem(row, table.NAME, QTableWidgetItem(spec.name))
                table.setItem(row, table.MODE, QTableWidgetItem(label))
                table.setItem(row, table.HIDDEN, check)
            self.toolbar.attached = bool(self.specs)
            self.toolbar.update()
            table.setVisible(bool(self.specs))
            table.fit_height()
            table.fit_columns(fill_column=table.NAME)
            table.batch.select((index,) if index is not None else ())
            if index is not None:
                table.scrollToItem(table.item(index, table.NAME))
        self._sync()

    def _toggle_hidden(self, item):
        if item.column() != self.table.HIDDEN:
            return
        row = item.row()
        hidden = item.checkState() == Qt.Checked
        if hidden != self.specs[row].hidden:
            specs = list(self.specs)
            specs[row] = replace(specs[row], hidden=hidden)
            self.specs = tuple(specs)
            self.changed.emit()

    def _update(self, items, index=None):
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
        dialog = CalculationDialog(self, columns, items[index] if index >= 0 else None, sample=self.sample,
                                   environments=self.environments)
        dialog.fields.environment_picker.inherit = self.inherit
        try:
            if dialog.exec():
                items[stop:stop + 1] = [dialog.spec]
                self._update(items, stop)
        finally:
            dialog.deleteLater()

    def move_column(self, delta):
        items = list(self.specs)
        batch = self.table.batch
        if batch.shift(batch.selected(), delta, values=items):
            self.specs = tuple(items)
            self._sync()
            self.changed.emit()

    def remove(self):
        rows = set(self.table.batch.selected())
        if rows:
            self._update(spec for i, spec in enumerate(self.specs) if i not in rows)
