"""One small form used in presets, worksheet actions and task steps."""
from datetime import date, datetime
from types import MappingProxyType

from dateutil.relativedelta import relativedelta
from qtpy.QtCore import QSignalBlocker, QStringListModel, Qt
from qtpy.QtWidgets import QSizePolicy

from cdw.application.calculations import prepare_calculation
from cdw.domain.calculations import (
    ARITHMETIC, AUTO_TYPE, OPERATIONS, REGEX_OPERATORS, RUNTIME_MODES, Calculation, Operation, operation_kind,
)
from cdw.domain.contracts import CdwError
from cdw.domain.temporal import DATE_PARTS, TEMPORAL_FIELDS, TEMPORAL_INFO, TEMPORAL_TYPES, TIME_PARTS
from cdw.i18n import tr
from cdw.ui.formatting import TEMPORAL_LABELS
from cdw.ui.column_values import CombinationFields, ConditionFields, RegexFields, ValueField
from cdw.ui.design.icons import IconName
from cdw.ui.design.spec import LayoutRole
from cdw.ui.option_form import OptionValue
from cdw.ui.query_assist import AssistedQueryEditor
from cdw.ui.result_actions import ResultActionDialog
from cdw.ui.temporal import TemporalEdit
from cdw.ui.widgets import (
    CdwCheckBox, CdwComboBox, CdwDoubleSpinBox, CdwHBoxLayout, CdwLineEdit, CdwPlainTextEdit, CdwWidget,
)


GROUPS = {"operation": tr("calc.operation"), "concat": tr("calc.concat"), "condition": tr("calc.condition"),
          "value": tr("calc.value"), "advanced": tr("calc.advanced")}
SUBMODES = {"value": ("fixed", "info", "env"), "advanced": ("sql", "formula", "python")}
MODES = {"operation": tr("calc.operation"), "sql": "SQL", "concat": tr("calc.concat"), "condition": tr("calc.condition"),
         "date": tr("calc.date"), "formula": tr("calc.formula"), "fixed": tr("calc.fixed"),
         "python": "Python", "info": tr("calc.info"), "env": tr("calc.environment")}
UNITS = {"days": tr("calc.unit_days"), "weeks": tr("calc.unit_weeks"), "months": tr("calc.unit_months"),
         "years": tr("calc.unit_years"), "hours": tr("calc.unit_hours"), "minutes": tr("calc.unit_minutes"),
         "seconds": tr("calc.unit_seconds")}
INFO = {field.info_key: tr("calc.run_value").format(label=TEMPORAL_LABELS[field.kind])
        for field in TEMPORAL_FIELDS}
INFO.update(id=tr("calc.id"), table=tr("calc.table"), host=tr("calc.host"), user=tr("calc.user"))
TYPES = ("VARCHAR", "BIGINT", "INTEGER", "DOUBLE", "BOOLEAN", *TEMPORAL_TYPES,
         "DECIMAL(18,3)", "FLOAT", "SMALLINT", "TINYINT", "UINTEGER", "UBIGINT")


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


def type_label(dtype):
    return tr("units.apply_rules") if dtype == AUTO_TYPE else dtype


class ExpressionEditor(AssistedQueryEditor):
    def _analyze(self):
        # The normal editor diagnoses complete statements. This field holds only a scalar.
        pass


class PositionField(CdwWidget):
    """Only the selected placement mode needs a second input."""

    def __init__(self, columns, theme, spec):
        super().__init__(theme=theme)
        row = CdwHBoxLayout(self, role=LayoutRole.ROW, theme=theme)
        self.mode = CdwComboBox(theme=theme)
        self.mode.setAccessibleName(tr("calc.position"))
        for key, label in (("last", tr("calc.last")), ("first", tr("calc.first")),
                           ("after", tr("calc.after")), ("ordinal", tr("calc.ordinal"))):
            self.mode.addItem(label, key)
        self.after = CdwComboBox(theme=theme)
        self.after.setAccessibleName(tr("calc.anchor"))
        self.after.setInsertPolicy(CdwComboBox.NoInsert)
        self.after.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.ordinal = CdwDoubleSpinBox(theme=theme)
        self.ordinal.setAccessibleName(tr("calc.number"))
        self.ordinal.setDecimals(0)
        self.ordinal.setRange(1, 2**31 - 1)
        row.addWidget(self.mode, 1)
        row.addWidget(self.after, 1)
        row.addWidget(self.ordinal, 1)
        self.set_columns(columns, spec.after if spec else "")
        if spec:
            self.mode.setCurrentIndex(self.mode.findData(spec.position))
            self.ordinal.setValue(spec.ordinal)
        self.mode.currentIndexChanged.connect(self._sync)
        self._sync()

    def set_columns(self, columns, selected=None):
        if selected is None:
            selected = self.after.currentText()
        hidden = getattr(columns, "hidden", ())
        self.after.clear()
        self.after.addItems([key for key in columns if key not in hidden])
        known = bool(columns) and (not hasattr(columns, "values") or all(columns.values()))
        self.after.setEditable(not known)
        self.after.setPlaceholderText(tr("calc.anchor"))
        if not known:
            self.after.lineEdit().setPlaceholderText(tr("calc.anchor"))
        if selected:
            self.after.setCurrentIndex(self.after.findText(selected))
            if not known:
                self.after.setEditText(selected)

    def _sync(self):
        mode = self.mode.currentData()
        self.after.setVisible(mode == "after")
        self.ordinal.setVisible(mode == "ordinal")

    def options(self):
        mode = self.mode.currentData()
        if mode == "after":
            return dict(position=mode, after=self.after.currentText())
        if mode == "ordinal":
            return dict(position=mode, ordinal=int(self.ordinal.value()))
        return dict(position=mode)


class CalculationFields:
    def __init__(self, form, columns, theme, initial=None, *, runtime=True, sample=None):
        self.form = form
        self.sample = sample
        self.columns = tuple(columns)
        self.types = dict(columns) if hasattr(columns, "items") else dict.fromkeys(columns, "")
        spec = Calculation.read(initial) if initial else None

        def combo(options):
            box = CdwComboBox(theme=theme)
            for key, label in options.items():
                box.addItem(label, key)
            return box

        self.name = CdwLineEdit(spec.name if spec else "", theme=theme)
        self.name.setObjectName("calculation_name")
        self.mode = combo(GROUPS)
        self.submode = combo({})
        self.hidden = CdwCheckBox(theme=theme)
        self.hidden.setAccessibleName(tr("calc.hide"))
        self.hidden.setChecked(bool(spec and spec.hidden))
        self.mode.setObjectName("calculation_mode")
        self.runtime = runtime
        types = (AUTO_TYPE, *TYPES) if runtime else TYPES
        self.dtype = combo({key: type_label(key) for key in types})
        self.dtype.setEditable(True)
        self.dtype.setInsertPolicy(CdwComboBox.NoInsert)
        form.addRow(tr("sheet.name"), self.name)
        form.addRow(tr("calc.mode"), self.mode)
        form.add_section(tr("calc.process"))
        form.addRow(tr("args.kind"), self.submode)

        self.sql = ExpressionEditor(theme=theme)
        self.sql.set_catalog({("input",): self.columns})
        self.sql.setAccessibleDescription(tr("calc.sql_hint"))
        self.sql.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.sql.setFixedHeight(theme.current.metric("control_height") * 3)
        self.python = CdwPlainTextEdit(code=True, compact=True, theme=theme)
        self.python.setPlainText("def calculate(row):\n    return ")
        self.formula = CdwLineEdit(theme=theme)
        self.formula.setPlaceholderText(tr("sheet.example"))
        self.fixed = TemporalEdit(theme=theme)
        self.env = CdwLineEdit(theme=theme)
        self.env.setPlaceholderText(tr("calc.variable"))
        self.info = combo(INFO)
        self.source_row = CdwWidget(theme=theme)
        source_row = CdwHBoxLayout(self.source_row, role=LayoutRole.ROW, theme=theme)
        self.date_row = CdwWidget(theme=theme)
        row = CdwHBoxLayout(self.date_row, role=LayoutRole.ROW, theme=theme)
        self.source = combo({key: key for key in self.columns})
        self.source.setInsertPolicy(CdwComboBox.NoInsert)
        self._source_editable()
        self.assume = combo(SOURCE_KINDS)
        self.operator = combo({})
        self._numeric_schema = None
        self.numeric_model = QStringListModel(self.name)
        operation = spec.expression if spec and spec.mode == "operation" else None
        self.operand = ValueField(self.numeric_model, theme=theme, initial=operation.operand if operation else None)
        self.sign = combo({1: "+", -1: "−"})
        self.sign.setMinimumContentsLength(1)
        self.amount = CdwDoubleSpinBox(theme=theme)
        self.amount.setDecimals(0)
        self.amount.setRange(0, 100000000)
        self.amount.setValue(1)
        self.unit = combo(UNITS)
        self.unit.setMinimumContentsLength(3)
        height = theme.current.metric("control_height")
        self.sign.setFixedWidth(round(2.6 * height))
        self.amount.setMinimumWidth(round(2.6 * height))
        self.unit.setFixedWidth(3 * height)
        self.source.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        source_row.addWidget(self.source, 1)
        source_row.addWidget(self.assume)
        self.assume.setMinimumContentsLength(0)
        self.assume.setSizeAdjustPolicy(CdwComboBox.AdjustToContents)
        self.assume.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        theme.changed.connect(self._fit_source_type)
        self._fit_source_type(theme.current)
        row.addWidget(self.sign)
        row.addWidget(self.amount, 1)
        row.addWidget(self.unit)
        self.policy = combo({False: tr("calc.stop"), True: tr("calc.null")})
        self.column_model = QStringListModel(list(self.columns), self.name)
        self.regex = RegexFields(spec.regex if spec else None, theme=theme)
        self.concat = CombinationFields(self.column_model, theme=theme,
                                        initial=spec.expression if spec and spec.mode == "concat" else None)
        self.condition = ConditionFields(form, self.column_model, theme=theme,
                                         initial=spec.expression if spec and spec.mode == "condition" else None)
        form.addRow(tr("calc.field"), self.source_row)
        form.addRow(tr("calc.operator"), self.operator)
        self.controls = {"regex": self.regex, "sql": self.sql, "formula": self.formula, "python": self.python,
                         "fixed": self.fixed, "info": self.info, "date": self.date_row, "env": self.env,
                         "concat": self.concat}
        labels = {"date": tr("calc.period"), "regex": tr("calc.pattern"),
                  "info": tr("calc.value"), "fixed": tr("calc.value"), "env": tr("calc.environment")}
        for key, widget in self.controls.items():
            if widget is self.concat:
                self.concat.add_to(form)
            else:
                form.addRow(labels.get(key, tr("sheet.expression")), widget)
        form.addRow(tr("calc.value"), self.operand)
        self.preview = OptionValue("", theme=theme)
        self.preview.setTextFormat(Qt.RichText)
        form.addRow(tr("collection.preset.preview_title"), self.preview)
        form.add_section(tr("calc.output"))
        form.addRow(tr("sheet.dtype"), self.dtype)
        form.addRow(tr("calc.policy"), self.policy)
        self.position = PositionField(columns, theme, spec)
        form.addRow(tr("calc.position"), self.position)
        if runtime:
            form.addRow(tr("calc.hide"), self.hidden)
            self.hidden.toggled.connect(self._position_visibility)
            self._position_visibility()
        else:
            self.hidden.hide()
        self._default_type = None
        self._subgroup = None
        if spec:
            group = next((k for k, values in SUBMODES.items() if spec.mode in values), spec.mode)
            self.mode.setCurrentIndex(self.mode.findData("operation" if group in ("date", "regex") else group))
            if operation:
                self.source.setCurrentText(operation.column)
            elif spec.mode in ("date", "regex"):
                self.source.setCurrentText(spec.expression)
            if spec.mode == "date":
                self.sign.setCurrentIndex(int(spec.offset < 0))
                self.amount.setValue(abs(spec.offset))
                self.unit.setCurrentIndex(self.unit.findData(spec.unit))
            elif spec.mode == "info":
                self.info.setCurrentIndex(self.info.findData(spec.expression))
            elif spec.mode in ("python", "sql"):
                self.controls[spec.mode].setPlainText(spec.expression)
            elif spec.mode in ("fixed", "env", "formula"):
                self.controls[spec.mode].setText(spec.expression)
            self.policy.setCurrentIndex(int(spec.null_on_error))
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
        self.assume.currentIndexChanged.connect(self._source_changed)
        self.source.currentTextChanged.connect(self._source_changed)
        self.operator.currentIndexChanged.connect(self._sync)
        self.mode.currentIndexChanged.connect(self._sync)
        self.submode.currentIndexChanged.connect(self._sync)
        self.info.currentIndexChanged.connect(self._sync)
        self.sign.currentIndexChanged.connect(self._preview_date)
        self.amount.valueChanged.connect(self._preview_date)
        self.unit.currentIndexChanged.connect(self._preview_date)
        self.dtype.currentTextChanged.connect(self._preview_date)
        for field in (self.fixed, self.condition.yes.literal, self.condition.no.literal):
            self.dtype.currentTextChanged.connect(field.set_dtype)
            field.set_dtype(self.selected_type())
        self.condition.column.currentTextChanged.connect(self._condition_type)
        self._condition_type()
        self.preview.theme.changed.connect(self._preview_date)
        self._sync()
        if spec:
            if self.mode.currentData() in SUBMODES:
                self.submode.setCurrentIndex(self.submode.findData(spec.mode))
            self.dtype.setCurrentText(type_label(spec.dtype))

    def _position_visibility(self):
        self.form.setRowVisible(self.position, not self.hidden.isChecked())

    def _fit_source_type(self, style):
        box = self.assume
        text = max(box.fontMetrics().horizontalAdvance(label) for label in SOURCE_KINDS.values())
        box.setMinimumWidth(text + style.metric("padding_x") + 2 * style.metric("field_button_width")
                            + style.metric("gap_small"))

    def selected_type(self):
        text = self.dtype.currentText().strip()
        if self.runtime and text in (type_label(AUTO_TYPE), AUTO_TYPE):
            return AUTO_TYPE
        return text

    def set_columns(self, columns):
        self.position.set_columns(columns)
        self.columns = tuple(columns)
        self.types = dict(columns) if hasattr(columns, "items") else dict.fromkeys(columns, "")
        pickers = [self.condition.column, self.condition.operand.column, self.condition.yes.column,
                   self.condition.no.column, *(part.column for part in self.concat.parts)]
        selected_names = [picker.currentText() for picker in pickers]
        self.column_model.setStringList(list(self.columns))
        for picker, name in zip(pickers, selected_names):
            picker.setCurrentText(name if name in self.columns else "")
        self.sql.set_catalog({("input",): self.columns})
        selected = self.source.currentText()
        with QSignalBlocker(self.source):
            self.source.clear()
            self.source.addItems(self.columns)
            self._source_editable()
            if selected in self.columns:
                self.source.setCurrentText(selected)
        self._source_changed()
        self._condition_type()

    def _condition_type(self):
        self.condition.operand.literal.set_dtype(self.types.get(self.condition.column.currentText(), ""))

    def _source_editable(self):
        # Before the first preview, the available names may only contain earlier calculations.
        editable = not self.types or not all(self.types.values())
        self.source.setEditable(editable)
        if editable:
            self.source.lineEdit().setPlaceholderText(tr("calc.field"))

    def _source_changed(self):
        self._operators()
        self._sync()

    def _operators(self):
        kind = operation_kind(self.types.get(self.source.currentText(), ""))
        self.assume.setVisible(not kind)
        options = OPERATIONS.get(kind or self.assume.currentData(), ())
        previous = self.operator.currentData()
        with QSignalBlocker(self.operator):
            self.operator.clear()
            for key in (*options, "is_null"):
                self.operator.addItem(OP_LABELS[key], key)
            if previous in options:
                self.operator.setCurrentIndex(self.operator.findData(previous))
        if self._numeric_schema is not self.types:
            self._numeric_schema = self.types
            selected = self.operand.column.currentText()
            numbers = [name for name, dtype in self.types.items() if operation_kind(dtype) in ("", "number")]
            self.numeric_model.setStringList(numbers)
            if selected in numbers:
                self.operand.column.setCurrentText(selected)

    def active_mode(self):
        group = self.mode.currentData()
        if group in SUBMODES:
            return self.submode.currentData()
        if group == "operation":
            op = self.operator.currentData()
            if op in REGEX_OPERATORS:
                return "regex"
            if op == "date":
                return "date"
        return group

    def _sync(self):
        group = self.mode.currentData()
        if self._subgroup != group:
            self._subgroup = group
            with QSignalBlocker(self.submode):
                self.submode.clear()
                for key in SUBMODES.get(group, ()):
                    if self.runtime or key not in RUNTIME_MODES:
                        self.submode.addItem(MODES[key], key)
            self.form.setRowVisible(self.submode, self.submode.count() > 1)
        mode = self.active_mode()
        op = self.operator.currentData()
        self.regex.set_operation(op)
        self.form.setRowVisible(self.operand, mode == "operation" and op in ARITHMETIC)
        self.form.setRowVisible(self.source_row, group == "operation")
        self.form.setRowVisible(self.operator, group == "operation")
        self.condition.set_visible(mode == "condition")
        for key, widget in self.controls.items():
            self.form.setRowVisible(widget, key == mode)
        if mode == "operation":
            if op in ("not", "is_null"):
                dtype = "BOOLEAN"
            elif op in ("length", *DATE_PARTS, *TIME_PARTS):
                dtype = "BIGINT"
            elif op in (*ARITHMETIC, "round", "abs"):
                dtype = "DOUBLE"
            else:
                dtype = "VARCHAR"
        elif mode == "info":
            field = TEMPORAL_INFO.get(self.info.currentData())
            dtype = field.sql if field else "VARCHAR"
        elif mode == "concat" and self.runtime:
            dtype = type_label(AUTO_TYPE)
        else:
            dtype = {"date": "TIMESTAMP", "formula": "DOUBLE"}.get(mode, "VARCHAR")
        if self._default_type is None or self.dtype.currentText() == self._default_type:
            self.dtype.setCurrentText(dtype)
        self._default_type = dtype
        self._preview_date()

    def _offset(self):
        return self.sign.currentData() * int(self.amount.value())

    def _preview_date(self, *_):
        # Use only a real, already-loaded value. Never run a preset or a user expression on edit.
        text = ""
        temporal = TEMPORAL_TYPES.get(self.selected_type().upper())
        if self.sample and self.active_mode() == "date" and temporal:
            source = self.sample.get(self.source.currentText())
            if isinstance(source, date) and not getattr(source, "tzinfo", None):
                if not isinstance(source, datetime):
                    source = datetime.combine(source, datetime.min.time())
                try:
                    result = source + relativedelta(**{self.unit.currentData(): self._offset()})
                    result = temporal.project(result)
                    color = self.preview.theme.current.colors["accent_text"]
                    text = f'{source} &nbsp;→&nbsp; <span style="color:{color}">{result}</span>'
                except (OverflowError, ValueError):
                    pass
        self.preview.setText(text)
        self.form.setRowVisible(self.preview, bool(text))

    def _operation_value(self, options):
        op = self.operator.currentData()
        if not op:
            raise ValueError(tr("calc.unsupported").format(name=self.source.currentText()))
        return Operation(self.source.currentText(), op, self.operand.value() if op in ARITHMETIC else None)

    def _regex_value(self, options):
        options["regex"] = self.regex.value(self.operator.currentData())
        return self.source.currentText()

    def _date_value(self, options):
        options.update(offset=self._offset(), unit=self.unit.currentData())
        return self.source.currentText().strip()

    VALUE_READERS = MappingProxyType({
        "operation": _operation_value,
        "regex": _regex_value,
        "date": _date_value,
        "condition": lambda form, opts: form.condition.value(),
        "concat": lambda form, opts: form.concat.value(),
        "info": lambda form, opts: form.info.currentData(),
        "python": lambda form, opts: form.python.toPlainText().strip(),
        "sql": lambda form, opts: form.sql.toPlainText().strip(),
        "fixed": lambda form, opts: form.fixed.text(),
        "formula": lambda form, opts: form.formula.text().strip(),
        "env": lambda form, opts: form.env.text().strip(),
    })

    def value(self):
        mode = self.active_mode()
        options = self.position.options()
        hidden = self.runtime and self.hidden.isChecked()
        if hidden and options["position"] == "after" and not options["after"].strip():
            options = {}
        options["hidden"] = hidden
        text = self.VALUE_READERS[mode](self, options)
        if mode in ("date", "operation", "regex") and not self.assume.isHidden():
            options["source_kind"] = self.assume.currentData()
        return prepare_calculation(self.name.text(), self.selected_type(), self.types, mode=mode,
                                   expression=text, null_on_error=self.policy.currentData(), **options)


class CalculationDialog(ResultActionDialog):
    def __init__(self, parent, columns, initial=None, *, sample=None):
        super().__init__(tr("plan.calculate"), parent, theme=parent.theme, first_section=tr("calc.settings"))
        self.fields = CalculationFields(self.form, columns, parent.theme, initial, sample=sample)
        self.spec = None
        self.finish(tr("plan.apply") if initial else tr("common.add"), self._submit,
                    icon=IconName.CHECK if initial else IconName.ADD)

    def _submit(self):
        try:
            self.spec = self.fields.value()
        except (CdwError, ValueError) as exc:
            self.feedback.setText(getattr(exc, "details", "") or str(exc))
            self.feedback.show()
            return
        self.accept()
