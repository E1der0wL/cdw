"""Source-aware controls for the calculated column form."""
from datetime import date, datetime

from dateutil.relativedelta import relativedelta
from qtpy.QtCore import QSignalBlocker, QStringListModel
from qtpy.QtWidgets import QSizePolicy

from cdw.domain.calculations import ARITHMETIC, OPERATIONS, Operation, operation_kind
from cdw.i18n import tr
from cdw.ui.column_values import ValueField
from cdw.ui.design.spec import LayoutRole
from cdw.ui.formatting import TEMPORAL_LABELS
from cdw.ui.widgets import CdwComboBox, CdwDoubleSpinBox, CdwHBoxLayout, CdwWidget


UNITS = {"days": tr("calc.unit_days"), "weeks": tr("calc.unit_weeks"), "months": tr("calc.unit_months"),
         "years": tr("calc.unit_years"), "hours": tr("calc.unit_hours"), "minutes": tr("calc.unit_minutes"),
         "seconds": tr("calc.unit_seconds")}
SOURCE_KINDS = {"number": tr("ui.result_table.kind_labels"), "text": tr("args.text"),
                **TEMPORAL_LABELS,
                "boolean": tr("ui.result_table.kind_labels_6"), "list": tr("list.title")}
OP_LABELS = {"+": "+", "-": "−", "*": "×", "/": "÷", "%": "%",
             "extract": tr("calc.extract"), "replace": tr("calc.replace"),
             "trim": tr("calc.trim"), "lower": tr("calc.lower"), "upper": tr("calc.upper"),
             "abs": tr("calc.abs"), "round": tr("calc.round"), "length": tr("calc.length"),
             "not": tr("calc.not"), "is_null": tr("calc.is_null"), "date": tr("calc.date"),
             "year": tr("calc.year"), "month": tr("calc.month"), "day": tr("calc.day"),
             "hour": tr("calc.hour"), "minute": tr("calc.minute"), "second": tr("calc.second")}


def option_box(theme, options):
    box = CdwComboBox(theme=theme)
    for key, label in options.items():
        box.addItem(label, key)
    return box


class OperationFields:
    """Keep the available operators and numeric operands in sync with the source schema."""

    def __init__(self, types, theme, spec):
        self.types = types
        self.source_row = CdwWidget(theme=theme)
        source_row = CdwHBoxLayout(self.source_row, role=LayoutRole.ROW, theme=theme)
        self.source = CdwComboBox(theme=theme)
        self.source.addItems(list(types))
        self.source.setInsertPolicy(CdwComboBox.NoInsert)
        self._source_editable()
        self.assume = option_box(theme, SOURCE_KINDS)
        self.operator = CdwComboBox(theme=theme)
        self.numeric_model = QStringListModel(self._numbers(), self.source_row)
        operation = spec.expression if spec and spec.mode == "operation" else None
        self.operand = ValueField(self.numeric_model, theme=theme, initial=operation.operand if operation else None)
        self.source.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        source_row.addWidget(self.source, 1)
        source_row.addWidget(self.assume)
        self.assume.setMinimumContentsLength(0)
        self.assume.setSizeAdjustPolicy(CdwComboBox.AdjustToContents)
        self.assume.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        theme.changed.connect(self._fit_source_type)
        self._fit_source_type(theme.current)
        if spec:
            if operation:
                self.source.setCurrentText(operation.column)
            elif spec.mode in ("date", "regex"):
                self.source.setCurrentText(spec.expression)
        op = None
        if spec and spec.mode in ("date", "operation", "regex"):
            op = operation.operator if operation else (spec.regex.mode if spec.regex else "date")
            key = spec.source_kind or next((key for key in SOURCE_KINDS if op in OPERATIONS[key]), "number")
            self.assume.setCurrentIndex(self.assume.findData(key))
        self._operators()
        if op:
            self.operator.setCurrentIndex(self.operator.findData(op))
            if operation and operation.operand and operation.operand.kind == "column":
                self.operand.column.setCurrentText(operation.operand.value)
        self.assume.currentIndexChanged.connect(self._operators)
        self.source.currentTextChanged.connect(self._operators)

    def _numbers(self):
        return [name for name, dtype in self.types.items() if operation_kind(dtype) in ("", "number")]

    def set_columns(self, types):
        self.types = types
        selected = self.source.currentText()
        with QSignalBlocker(self.source):
            self.source.clear()
            self.source.addItems(list(types))
            self._source_editable()
            if selected in types:
                self.source.setCurrentText(selected)
        selected = self.operand.column.currentText()
        numbers = self._numbers()
        self.numeric_model.setStringList(numbers)
        if selected in numbers:
            self.operand.column.setCurrentText(selected)
        self._operators()

    def _fit_source_type(self, style):
        box = self.assume
        text = max(box.fontMetrics().horizontalAdvance(label) for label in SOURCE_KINDS.values())
        box.setMinimumWidth(text + style.metric("padding_x") + 2 * style.metric("field_button_width")
                            + style.metric("gap_small"))

    def _source_editable(self):
        # Before the first preview, the available names may only contain earlier calculations.
        editable = not self.types or not all(self.types.values())
        self.source.setEditable(editable)
        if editable:
            self.source.lineEdit().setPlaceholderText(tr("calc.field"))

    def _operators(self):
        kind = operation_kind(self.types.get(self.source.currentText(), ""))
        self.assume.setVisible(not kind)
        options = (*OPERATIONS.get(kind or self.assume.currentData(), ()), "is_null")
        previous = self.operator.currentData()
        with QSignalBlocker(self.operator):
            self.operator.clear()
            for key in options:
                self.operator.addItem(OP_LABELS[key], key)
            if previous in options:
                self.operator.setCurrentIndex(self.operator.findData(previous))

    def value(self):
        op = self.operator.currentData()
        if not op:
            raise ValueError(tr("calc.unsupported").format(name=self.source.currentText()))
        return Operation(self.source.currentText(), op, self.operand.value() if op in ARITHMETIC else None)


class DateOffset(CdwWidget):
    def __init__(self, theme, spec):
        super().__init__(theme=theme)
        row = CdwHBoxLayout(self, role=LayoutRole.ROW, theme=theme)
        self.sign = option_box(theme, {1: "+", -1: "−"})
        self.sign.setMinimumContentsLength(1)
        self.amount = CdwDoubleSpinBox(theme=theme)
        self.amount.setDecimals(0)
        self.amount.setRange(0, 100000000)
        self.amount.setValue(1)
        self.unit = option_box(theme, UNITS)
        self.unit.setMinimumContentsLength(3)
        height = theme.current.metric("control_height")
        self.sign.setFixedWidth(round(2.6 * height))
        self.amount.setMinimumWidth(round(2.6 * height))
        self.unit.setFixedWidth(3 * height)
        row.addWidget(self.sign)
        row.addWidget(self.amount, 1)
        row.addWidget(self.unit)
        if spec and spec.mode == "date":
            self.sign.setCurrentIndex(int(spec.offset < 0))
            self.amount.setValue(abs(spec.offset))
            self.unit.setCurrentIndex(self.unit.findData(spec.unit))

    def options(self):
        return dict(offset=self.sign.currentData() * int(self.amount.value()), unit=self.unit.currentData())

    def preview(self, source, temporal, color):
        if not isinstance(source, date) or getattr(source, "tzinfo", None):
            return ""
        if not isinstance(source, datetime):
            source = datetime.combine(source, datetime.min.time())
        options = self.options()
        try:
            result = source + relativedelta(**{options["unit"]: options["offset"]})
            result = temporal.project(result)
        except (OverflowError, ValueError):
            return ""
        return f'{source} &nbsp;→&nbsp; <span style="color:{color}">{result}</span>'
