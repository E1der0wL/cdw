"""Visual editors for values built from the current row."""
from qtpy.QtWidgets import QSizePolicy

from cdw.domain.calculations import CONDITION_OPERATORS, ColumnValue, Condition, RegexRule
from cdw.domain.filtering import OPERAND_FREE_OPERATORS
from cdw.i18n import tr
from cdw.ui.design.icons import IconName
from cdw.ui.design.spec import LayoutRole
from cdw.ui.result_table import ColumnFilterPopup
from cdw.ui.row_editor import RowDeleteButton, RowEditor
from cdw.ui.widgets import (
    CdwButton, CdwComboBox, CdwHBoxLayout, CdwIconButton, CdwLineEdit, CdwVBoxLayout, CdwWidget,
)


class RegexFields(CdwWidget):
    """Optional single-line transformation shared by a source and the combined text."""

    def __init__(self, toggle, initial, *, theme):
        super().__init__(theme=theme)
        self.toggle = toggle
        toggle.setCheckable(True)
        row = CdwHBoxLayout(self, role=LayoutRole.ROW, theme=theme)
        self.mode = CdwComboBox(theme=theme)
        self.mode.addItem(tr("calc.extract"), "extract")
        self.mode.addItem(tr("calc.replace"), "replace")
        self.pattern = CdwLineEdit(theme=theme)
        self.pattern.setPlaceholderText(tr("calc.pattern"))
        self.group = CdwComboBox(theme=theme)
        self.group.addItem(tr("calc.whole"), 0)
        for i in range(1, 10):
            self.group.addItem(tr("calc.group").format(number=i), i)
        self.replacement = CdwLineEdit(theme=theme)
        self.replacement.setPlaceholderText(tr("calc.replacement"))
        for box in (self.mode, self.group):
            box.setMinimumContentsLength(4)
            box.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        row.addWidget(self.mode)
        row.addWidget(self.pattern, 2)
        row.addWidget(self.group)
        row.addWidget(self.replacement, 1)
        if initial:
            self.pattern.setText(initial.pattern)
            self.mode.setCurrentIndex(self.mode.findData(initial.mode))
            self.group.setCurrentIndex(initial.group)
            self.replacement.setText(initial.replacement)
        self.mode.currentIndexChanged.connect(self._sync)
        self._sync()
        toggle.setChecked(initial is not None)
        if not toggle.isChecked():
            self.hide()
        toggle.toggled.connect(self.setVisible)

    def _sync(self):
        extract = self.mode.currentData() == "extract"
        self.group.setVisible(extract)
        self.replacement.setVisible(not extract)

    def value(self):
        if not self.toggle.isChecked():
            return None
        if self.mode.currentData() == "extract":
            return RegexRule(self.pattern.text(), group=self.group.currentData())
        return RegexRule(self.pattern.text(), "replace", replacement=self.replacement.text())


def column_picker(model, theme):
    picker = CdwComboBox(theme=theme)
    picker.setModel(model)
    picker.setEditable(True)
    picker.setInsertPolicy(CdwComboBox.NoInsert)
    picker.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
    picker.lineEdit().setPlaceholderText(tr("sheet.name"))
    return picker


class ValueField(CdwWidget):
    """Choose one literal, column, or explicit NULL without parsing placeholder text."""

    def __init__(self, columns, *, theme, part=False, nullable=False, initial=None):
        super().__init__(theme=theme)
        layout = CdwVBoxLayout(self, role=LayoutRole.ROW, theme=theme)
        self.row = CdwHBoxLayout(role=LayoutRole.ROW, theme=theme)
        layout.addLayout(self.row)
        self.kind = CdwComboBox(theme=theme)
        self.kind.setMinimumContentsLength(4)
        self.kind.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.kind.addItem(tr("args.text") if part else tr("calc.value"), "text")
        self.kind.addItem(tr("plan.axes"), "column")
        if nullable:
            self.kind.addItem("NULL", "null")
        self.column = column_picker(columns, theme)
        self.literal = CdwLineEdit(theme=theme)
        self.literal.setPlaceholderText(tr("args.text") if part else tr("calc.value"))
        self.row.addWidget(self.kind)
        self.row.addWidget(self.column, 1)
        self.row.addWidget(self.literal, 1)
        self.row.addStretch()
        self.regex = None
        if part:
            toggle = CdwIconButton(tr("calc.regex_part"), icon=IconName.MATCH_REGEX, theme=theme)
            self.row.addWidget(toggle)
            self.regex = RegexFields(toggle, initial.regex if initial else None, theme=theme)
            layout.addWidget(self.regex)
        if initial:
            self.kind.setCurrentIndex(self.kind.findData(initial.kind))
            if initial.kind == "column":
                self.column.setCurrentText(initial.value)
            elif initial.kind == "text":
                self.literal.setText(initial.value)
        self.kind.currentIndexChanged.connect(self._sync)
        self._sync()

    def _sync(self):
        kind = self.kind.currentData()
        self.column.setVisible(kind == "column")
        self.literal.setVisible(kind == "text")
        if self.regex:
            self.regex.toggle.setVisible(kind == "column")
            self.regex.setVisible(kind == "column" and self.regex.toggle.isChecked())

    def value(self):
        kind = self.kind.currentData()
        if kind == "column":
            name = self.column.currentText()
            if not name.strip():
                raise ValueError(tr("plan.blank"))
            return ColumnValue(kind, name, self.regex.value() if self.regex else None)
        return ColumnValue(kind, self.literal.text() if kind == "text" else "")


class CombinationFields(RowEditor):
    def __init__(self, columns, *, theme, initial=None, regex=None):
        super().__init__(theme=theme)
        self.columns = columns
        self.parts = []
        self.layout().removeWidget(self.add_button)
        footer = CdwHBoxLayout(role=LayoutRole.ROW, theme=theme)
        footer.addWidget(self.add_button)
        footer.addStretch()
        toggle = CdwButton(tr("calc.regex_result"), icon=IconName.MATCH_REGEX, theme=theme)
        toggle.setAutoDefault(False)
        footer.addWidget(toggle)
        self.layout().addLayout(footer)
        self.regex = RegexFields(toggle, regex, theme=theme)
        self.layout().addWidget(self.regex)
        self.add_button.clicked.connect(self._append)
        for item in initial or (None,):
            self._add(item)

    def _append(self):
        self._add(None)
        part = self.parts[-1]
        (part.literal if part.kind.currentData() == "text" else part.column).setFocus()
        self.reveal_add_button()

    def _add(self, initial):
        field = ValueField(self.columns, theme=self.theme, part=True, initial=initial)
        if initial is None and (not self.parts or self.parts[-1].kind.currentData() == "text"):
            field.kind.setCurrentIndex(field.kind.findData("column"))
            if self.parts:
                field.column.setCurrentIndex(-1)
        remove = RowDeleteButton(theme=self.theme)
        remove.clicked.connect(lambda: self._remove(field))
        field.row.addWidget(remove)
        self.entries.addWidget(field)
        self.parts.append(field)

    def _remove(self, field):
        self.parts.remove(field)
        self.entries.removeWidget(field)
        field.hide()
        field.deleteLater()

    def value(self):
        return tuple(field.value() for field in self.parts)


class ConditionFields:
    def __init__(self, form, columns, *, theme, initial=None):
        self.form = form
        self.test = CdwWidget(theme=theme)
        row = CdwHBoxLayout(self.test, role=LayoutRole.ROW, theme=theme)
        self.column = column_picker(columns, theme)
        self.operator = CdwComboBox(theme=theme)
        self.operator.setMinimumContentsLength(8)
        for op in CONDITION_OPERATORS:
            self.operator.addItem(ColumnFilterPopup.OPERATOR_LABELS[op], op.value)
        if initial:
            self.column.setCurrentText(initial.column)
            self.operator.setCurrentIndex(self.operator.findData(initial.operator))
        row.addWidget(self.column, 1)
        row.addWidget(self.operator)
        self.operand = ValueField(columns, theme=theme, initial=initial.operand if initial else None)
        self.yes = ValueField(columns, theme=theme, nullable=True, initial=initial.when_true if initial else None)
        self.no = ValueField(columns, theme=theme, nullable=True,
                             initial=initial.when_false if initial else ColumnValue("null"))
        form.addRow(tr("plan.condition"), self.test)
        form.addRow(tr("calc.operand"), self.operand)
        form.addRow(tr("calc.true"), self.yes)
        form.addRow(tr("calc.false"), self.no)
        self.operator.currentIndexChanged.connect(self._sync)

    def set_visible(self, visible):
        self.visible = visible
        for widget in (self.test, self.yes, self.no):
            self.form.setRowVisible(widget, visible)
        self._sync()

    def _sync(self):
        self.form.setRowVisible(self.operand, self.visible and self.operator.currentData() not in OPERAND_FREE_OPERATORS)

    def value(self):
        op = self.operator.currentData()
        operand = None if op in OPERAND_FREE_OPERATORS else self.operand.value()
        return Condition(self.column.currentText(), op, operand, self.yes.value(), self.no.value())
