"""One small form used in presets, worksheet actions and task steps."""
from functools import partial
from types import MappingProxyType

from qtpy.QtCore import QSignalBlocker, QStringListModel, Qt
from qtpy.QtWidgets import QSizePolicy

from cdw.application.calculations import prepare_calculation
from cdw.domain.calculations import (
    ARITHMETIC, AUTO_TYPE, REGEX_OPERATORS, RUNTIME_MODES, Calculation,
)
from cdw.domain.contracts import CdwError
from cdw.domain.temporal import DATE_PARTS, TEMPORAL_FIELDS, TEMPORAL_INFO, TEMPORAL_TYPES, TIME_PARTS
from cdw.i18n import tr
from cdw.ui.calculation_operations import DateOffset, OperationFields, option_box
from cdw.ui.column_command import ColumnCommandEdit
from cdw.ui.execution_environments import EnvironmentPicker
from cdw.ui.column_values import CombinationFields, ConditionFields, RegexFields
from cdw.ui.formatting import TEMPORAL_LABELS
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
SUBMODES = {"value": ("fixed", "info", "env"), "advanced": ("sql", "formula", "python", "command")}
MODES = {"operation": tr("calc.operation"), "sql": "SQL", "concat": tr("calc.concat"), "condition": tr("calc.condition"),
         "date": tr("calc.date"), "formula": tr("calc.formula"), "fixed": tr("calc.fixed"),
         "command": tr("collection.preset.command_tab"), "python": "Python", "info": tr("calc.info"), "env": tr("calc.environment")}
INFO = {field.info_key: tr("calc.run_value").format(label=TEMPORAL_LABELS[field.kind])
        for field in TEMPORAL_FIELDS}
INFO.update(id=tr("calc.id"), table=tr("calc.table"), host=tr("calc.host"), user=tr("calc.user"))
TYPES = ("VARCHAR", "BIGINT", "INTEGER", "DOUBLE", "BOOLEAN", *TEMPORAL_TYPES,
         "DECIMAL(18,3)", "FLOAT", "SMALLINT", "TINYINT", "UINTEGER", "UBIGINT")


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
    def __init__(self, form, columns, theme, initial=None, *, runtime=True, sample=None, environments=None):
        self.environments = environments
        self.form = form
        self.sample = sample
        self.columns = tuple(columns)
        self.types = dict(columns) if hasattr(columns, "items") else dict.fromkeys(columns, "")
        spec = Calculation.read(initial) if initial else None

        self.runtime = runtime
        self._build_form(columns, theme, spec)
        if spec:
            self._restore(spec)
        self._bind()
        self._sync()
        if spec:
            if self.mode.currentData() in SUBMODES:
                self.submode.setCurrentIndex(self.submode.findData(spec.mode))
            self.dtype.setCurrentText(type_label(spec.dtype))

    def _build_form(self, columns, theme, spec):
        runtime = self.runtime
        form = self.form
        combo = partial(option_box, theme)
        self.name = CdwLineEdit(spec.name if spec else "", theme=theme)
        self.name.setObjectName("calculation_name")
        self.mode = combo(GROUPS)
        self.submode = combo({})
        self.hidden = CdwCheckBox(theme=theme)
        self.hidden.setAccessibleName(tr("calc.hide"))
        self.hidden.setChecked(bool(spec and spec.hidden))
        self.mode.setObjectName("calculation_mode")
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
        self.operation = OperationFields(self.types, theme, spec)
        self.source_row = self.operation.source_row
        self.source, self.assume = self.operation.source, self.operation.assume
        self.operator, self.operand = self.operation.operator, self.operation.operand
        self.date_row = DateOffset(theme, spec)
        self.sign, self.amount, self.unit = self.date_row.sign, self.date_row.amount, self.date_row.unit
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
        if runtime:
            self.command = ColumnCommandEdit(self.types, theme=theme)
            self.controls["command"] = self.command
        labels = {"command": tr("collection.preset.command_tab"), "date": tr("calc.period"), "regex": tr("calc.pattern"),
                  "info": tr("calc.value"), "fixed": tr("calc.value"), "env": tr("calc.environment")}
        for key, widget in self.controls.items():
            if widget is self.concat:
                self.concat.add_to(form)
            else:
                form.addRow(labels.get(key, tr("sheet.expression")), widget)
        if runtime:
            self.environment_picker = EnvironmentPicker(self.environments, theme=theme)
            form.addRow(tr("execution.title"), self.environment_picker)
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

    def _restore(self, spec):
        group = next((k for k, values in SUBMODES.items() if spec.mode in values), spec.mode)
        self.mode.setCurrentIndex(self.mode.findData("operation" if group in ("date", "regex") else group))
        if spec.mode == "info":
            self.info.setCurrentIndex(self.info.findData(spec.expression))
        elif spec.mode == "command":
            self.command.load_command(spec.expression)
            self.environment_picker.changes = spec.expression.changes
            identifier = spec.expression.environment_id
            if identifier or spec.expression.changes.variables or spec.expression.changes.removed or spec.expression.changes.directory:
                self.environment_picker.select(identifier)
        elif spec.mode in ("python", "sql"):
            self.controls[spec.mode].setPlainText(spec.expression)
        elif spec.mode in ("fixed", "env", "formula"):
            self.controls[spec.mode].setText(spec.expression)
        self.policy.setCurrentIndex(int(spec.null_on_error))

    def _bind(self):
        self.assume.currentIndexChanged.connect(self._sync)
        self.source.currentTextChanged.connect(self._sync)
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

    def _position_visibility(self):
        self.form.setRowVisible(self.position, not self.hidden.isChecked())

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
        if self.runtime:
            self.command.columns = self.types
        self.operation.set_columns(self.types)
        self._sync()
        self._condition_type()

    def _condition_type(self):
        self.condition.operand.literal.set_dtype(self.types.get(self.condition.column.currentText(), ""))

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
        if self.runtime:
            self.form.setRowVisible(self.environment_picker, mode == "command")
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

    def _preview_date(self, *_):
        # Use only a real, already-loaded value. Never run a preset or a user expression on edit.
        text = ""
        temporal = TEMPORAL_TYPES.get(self.selected_type().upper())
        if self.sample and self.active_mode() == "date" and temporal:
            text = self.date_row.preview(self.sample.get(self.source.currentText()), temporal,
                                         self.preview.theme.current.colors["accent_text"])
        self.preview.setText(text)
        self.form.setRowVisible(self.preview, bool(text))

    def _regex_value(self, options):
        options["regex"] = self.regex.value(self.operator.currentData())
        return self.source.currentText()

    def _date_value(self, options):
        options.update(self.date_row.options())
        return self.source.currentText().strip()

    VALUE_READERS = MappingProxyType({
        "command": lambda form, opts: form.command.value(form.environment_picker),
        "operation": lambda form, opts: form.operation.value(),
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
    def __init__(self, parent, columns, initial=None, *, sample=None, environments=None):
        super().__init__(tr("plan.calculate"), parent, theme=parent.theme, first_section=tr("calc.settings"))
        self.fields = CalculationFields(self.form, columns, parent.theme, initial, sample=sample, environments=environments)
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
