"""Preset-local replacement rules for delimited input."""

from qtpy.QtWidgets import QHeaderView, QSizePolicy

from cdw.domain.value_mappings import ValueMapping, normalize_mappings
from cdw.i18n import tr
from cdw.ui.preset_inputs import COLUMN_TYPE_LABELS
from cdw.ui.row_editor import EditableRows
from cdw.ui.temporal import TemporalEdit
from cdw.ui.widgets import CdwComboBox, CdwLineEdit


class ValueMappingTable(EditableRows):
    def __init__(self, columns, mappings, *, theme):
        headers = (tr("units.scope"), tr("units.column"), tr("units.source_value"),
                   tr("units.action"), tr("units.target_value"))
        super().__init__(headers, theme=theme)
        self.setObjectName("value_mappings")
        self.setProperty("cdwAttached", True)
        self.setProperty("cdwMapping", True)
        self.columns = tuple(dict.fromkeys(c.strip() for c in columns if c.strip()))
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Maximum)
        self.verticalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
        self.verticalHeader().sectionCountChanged.connect(self.updateGeometry)
        self.verticalHeader().sectionResized.connect(self.updateGeometry)
        for rule in mappings:
            self.add_rule(rule)

    def fit_columns(self, *, fill_column=None):
        # Keep the action column compact when the table or theme changes.
        header = self.horizontalHeader()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(QHeaderView.Stretch)
        for index in (0, 3):
            header.setSectionResizeMode(index, QHeaderView.ResizeToContents)

    def apply_style(self, style):
        super().apply_style(style)
        self.setMinimumHeight(0)

    def minimumSizeHint(self):
        hint = super().minimumSizeHint()
        height = self.horizontalHeader().sizeHint().height() + 2 * self.frameWidth()
        if self.rowCount():
            height += self.rowHeight(0)
        hint.setHeight(height)
        return hint

    def sizeHint(self):
        hint = super().sizeHint()
        height = self.horizontalHeader().sizeHint().height() + 2 * self.frameWidth()
        hint.setHeight(height + self.verticalHeader().length())
        return hint

    def add_rule(self, rule=None):
        row = self.rowCount()
        self.insertRow(row)
        scope = CdwComboBox(theme=self.theme)
        scope.setMinimumContentsLength(0)
        scope.setSizeAdjustPolicy(CdwComboBox.SizeAdjustPolicy.AdjustToContents)
        scope.addItems((tr("units.all_columns"), tr("units.one_column")))
        column = CdwComboBox(theme=self.theme)
        column.setEditable(True)
        column.setInsertPolicy(CdwComboBox.NoInsert)
        column.setMinimumContentsLength(4)
        column.addItems(self.columns)
        column.setCurrentIndex(-1)
        column.setEnabled(False)
        scope.currentIndexChanged.connect(lambda i: column.setEnabled(i == 1))
        source = CdwLineEdit(theme=self.theme)
        action = CdwComboBox(theme=self.theme)
        action.setMinimumContentsLength(0)
        action.setSizeAdjustPolicy(CdwComboBox.SizeAdjustPolicy.AdjustToContents)
        action.addItem("NULL", "null")
        action.addItem("0", "zero")
        action.addItem(tr("units.custom_value"), "auto")
        for kind, label in COLUMN_TYPE_LABELS.items():
            action.addItem(label, kind)
        target = TemporalEdit(theme=self.theme)
        action.currentIndexChanged.connect(lambda: target.set_kind(action.currentData()))
        target.setEnabled(False)
        action.currentIndexChanged.connect(lambda: target.setEnabled(action.currentData() not in ("null", "zero")))
        for position, field in enumerate((scope, column, source, action, target)):
            self.setCellWidget(row, position, field)
        if rule is None:
            # An empty, visible table measured only the headers before the first widgets existed.
            if row == 0:
                self.horizontalHeader().resizeSections()
            self.setCurrentCell(row, 2)
            self.scrollToBottom()
            source.setFocus()
            return
        if rule.column is not None:
            scope.setCurrentIndex(1)
            column.setEditText(rule.column)
        source.setText(rule.source)
        if rule.target == "0" and rule.target_type == "auto":
            action.setCurrentIndex(action.findData("zero"))
        elif rule.target is not None:
            action.setCurrentIndex(action.findData(rule.target_type))
            target.setText(rule.target)

    def remove_current(self):
        row = self.currentRow()
        if row >= 0:
            self.removeRow(row)
            if self.rowCount():
                self.setCurrentCell(min(row, self.rowCount() - 1), 2)

    def rules(self):
        values = []
        for row in range(self.rowCount()):
            scope, column, source, action, target = (self.cellWidget(row, i) for i in range(5))
            name = column.currentText() if scope.currentIndex() == 1 else None
            kind = action.currentData()
            if kind in ("null", "zero"):
                values.append(ValueMapping(source.text(), None if kind == "null" else "0", name))
            else:
                values.append(ValueMapping(source.text(), target.text(), name, kind))
        return normalize_mappings(values)
