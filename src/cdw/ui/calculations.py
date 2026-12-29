"""One small form used in presets, worksheet actions and task steps."""
from qtpy.QtCore import QSignalBlocker, QStringListModel, Signal
from qtpy.QtWidgets import QSizePolicy

from cdw.application.calculations import prepare_calculation
from cdw.domain.calculations import (
    ARITHMETIC, AUTO_TYPE, OPERATIONS, RUNTIME_MODES, Calculation, Operation, operation_kind,
)
from cdw.domain.contracts import CdwError
from cdw.i18n import tr
from cdw.ui.column_values import CombinationFields, ConditionFields, ValueField
from cdw.ui.design.icons import IconName
from cdw.ui.design.spec import LayoutRole
from cdw.ui.query_assist import AssistedQueryEditor
from cdw.ui.result_actions import ResultActionDialog
from cdw.ui.widgets import (
    CdwCheckBox, CdwComboBox, CdwDoubleSpinBox, CdwHBoxLayout, CdwIconButton, CdwLineEdit, CdwPlainTextEdit, CdwWidget,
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
INFO = {"time": tr("calc.time"), "date": tr("calc.today"), "id": tr("calc.id"), "table": tr("calc.table"),
        "host": tr("calc.host"), "user": tr("calc.user")}
TYPES = ("VARCHAR", "BIGINT", "INTEGER", "DOUBLE", "BOOLEAN", "DATE", "TIMESTAMP", "TIME",
         "DECIMAL(18,3)", "FLOAT", "SMALLINT", "TINYINT", "UINTEGER", "UBIGINT")


SOURCE_KINDS = {"number": tr("ui.result_table.kind_labels"), "text": tr("args.text"),
                "datetime": tr("units.datetime"), "time": tr("units.time"),
                "boolean": tr("ui.result_table.kind_labels_6"), "list": tr("list.title")}
OP_LABELS = {"+": "+", "-": "−", "*": "×", "/": "÷", "%": "%",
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


class CalculationFields:
    def __init__(self, form, columns, theme, initial=None, *, runtime=True):
        self.form = form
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
        form.addRow("", self.submode)

        self.sql = ExpressionEditor(theme=theme)
        self.sql.set_catalog({("input",): self.columns})
        self.sql.setPlaceholderText(tr("calc.sql_hint"))
        self.sql.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.sql.setFixedHeight(theme.current.metric("control_height") * 3)
        self.python = CdwPlainTextEdit(code=True, compact=True, theme=theme)
        self.python.setPlainText("def calculate(row):\n    return ")
        self.formula = CdwLineEdit(theme=theme)
        self.formula.setPlaceholderText(tr("sheet.example"))
        self.fixed = CdwLineEdit(theme=theme)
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
        self.assume.setFixedWidth(3 * height)
        self.operator.setFixedWidth(5 * height)
        source_row.addWidget(self.operator)
        row.addWidget(self.sign)
        row.addWidget(self.amount, 1)
        row.addWidget(self.unit)
        self.policy = combo({False: tr("calc.stop"), True: tr("calc.null")})
        self.column_model = QStringListModel(list(self.columns), self.name)
        self.concat = CombinationFields(self.column_model, theme=theme, regex=spec.regex if spec else None,
                                        initial=spec.expression if spec and spec.mode == "concat" else None)
        self.condition = ConditionFields(form, self.column_model, theme=theme,
                                         initial=spec.expression if spec and spec.mode == "condition" else None)
        form.addRow(tr("calc.field"), self.source_row)
        self.controls = {"sql": self.sql, "formula": self.formula, "python": self.python,
                         "fixed": self.fixed, "info": self.info, "date": self.date_row, "env": self.env,
                         "concat": self.concat}
        for key, widget in self.controls.items():
            label = tr("calc.value") if key in ("info", "fixed", "env") else tr("sheet.expression")
            form.addRow(tr("calc.parts") if key == "concat" else label, widget)
        form.addRow(tr("sheet.expression"), self.operand)
        form.addRow(tr("sheet.dtype"), self.dtype)
        form.addRow(tr("calc.policy"), self.policy)
        if runtime:
            form.addRow(tr("calc.hide"), self.hidden)
        else:
            self.hidden.hide()
        self._default_type = None
        self._subgroup = None
        if spec:
            group = next((k for k, values in SUBMODES.items() if spec.mode in values), spec.mode)
            self.mode.setCurrentIndex(self.mode.findData("operation" if group == "date" else group))
            if operation:
                self.source.setCurrentText(operation.column)
            if spec.mode == "date":
                self.source.setCurrentText(spec.expression)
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
        if spec and spec.mode in ("date", "operation"):
            op = operation.operator if operation else "date"
            key = next((key for key in SOURCE_KINDS if op in OPERATIONS[key]), "number")
            self.assume.setCurrentIndex(self.assume.findData(key))
        self._operators()
        if operation:
            self.operator.setCurrentIndex(self.operator.findData(operation.operator))
            if operation.operand and operation.operand.kind == "column":
                self.operand.column.setCurrentText(operation.operand.value)
        elif spec and spec.mode == "date":
            self.operator.setCurrentIndex(self.operator.findData("date"))
        self.assume.currentIndexChanged.connect(self._source_changed)
        self.source.currentTextChanged.connect(self._source_changed)
        self.operator.currentIndexChanged.connect(self._sync)
        self.mode.currentIndexChanged.connect(self._sync)
        self.submode.currentIndexChanged.connect(self._sync)
        self.info.currentIndexChanged.connect(self._sync)
        self._sync()
        if spec:
            if self.mode.currentData() in SUBMODES:
                self.submode.setCurrentIndex(self.submode.findData(spec.mode))
            self.dtype.setCurrentText(type_label(spec.dtype))

    def selected_type(self):
        text = self.dtype.currentText().strip()
        if self.runtime and text in (type_label(AUTO_TYPE), AUTO_TYPE):
            return AUTO_TYPE
        return text

    def set_columns(self, columns):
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
        if group == "operation" and self.operator.currentData() == "date":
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
        self.form.setRowVisible(self.operand, mode == "operation" and op in ARITHMETIC)
        self.form.setRowVisible(self.source_row, group == "operation")
        self.condition.set_visible(mode == "condition")
        for key, widget in self.controls.items():
            self.form.setRowVisible(widget, key == mode)
        if mode == "operation":
            if op in ("not", "is_null"):
                dtype = "BOOLEAN"
            elif op in ("length", "year", "month", "day", "hour", "minute", "second"):
                dtype = "BIGINT"
            elif op in (*ARITHMETIC, "round", "abs"):
                dtype = "DOUBLE"
            else:
                dtype = "VARCHAR"
        elif mode == "info":
            dtype = {"time": "TIMESTAMP", "date": "DATE"}.get(self.info.currentData(), "VARCHAR")
        elif mode == "concat" and self.runtime:
            dtype = type_label(AUTO_TYPE)
        else:
            dtype = {"date": "TIMESTAMP", "formula": "DOUBLE"}.get(mode, "VARCHAR")
        if self._default_type is None or self.dtype.currentText() == self._default_type:
            self.dtype.setCurrentText(dtype)
        self._default_type = dtype

    def value(self):
        mode = self.active_mode()
        widget = self.controls.get(mode)
        options = {"hidden": self.runtime and self.hidden.isChecked()}
        if mode == "operation" and not self.operator.currentData():
            raise ValueError(tr("calc.unsupported").format(name=self.source.currentText()))
        if mode == "operation":
            op = self.operator.currentData()
            text = Operation(self.source.currentText(), op, self.operand.value() if op in ARITHMETIC else None)
        elif mode == "condition":
            text = self.condition.value()
        elif mode == "concat":
            text = self.concat.value()
            options["regex"] = self.concat.regex.value()
        elif mode == "date":
            text = self.source.currentText().strip()
            options.update(offset=self.sign.currentData() * int(self.amount.value()), unit=self.unit.currentData())
        elif mode == "info":
            text = self.info.currentData()
        elif mode in ("python", "sql"):
            text = widget.toPlainText().strip()
        else:
            text = widget.text() if mode == "fixed" else widget.text().strip()
        return prepare_calculation(self.name.text(), self.selected_type(), self.types, mode=mode,
                                   expression=text, null_on_error=self.policy.currentData(), **options)


class CalculationDialog(ResultActionDialog):
    def __init__(self, parent, columns, initial=None):
        super().__init__(tr("plan.calculate"), parent, theme=parent.theme)
        self.fields = CalculationFields(self.form, columns, parent.theme, initial)
        self.spec = None
        self.finish(tr("plan.apply") if initial else tr("common.add"), self._submit)

    def _submit(self):
        try:
            self.spec = self.fields.value()
        except (CdwError, ValueError) as exc:
            self.feedback.setText(getattr(exc, "details", "") or str(exc))
            return
        self.accept()


class CalculationList(CdwWidget):
    changed = Signal()

    def __init__(self, specs, *, theme):
        super().__init__(theme=theme)
        self.specs = tuple(specs)
        self.columns = ()
        self.types = {}
        self.has_preview = False
        row = CdwHBoxLayout(self, role=LayoutRole.ROW, theme=theme)
        self.combo = CdwComboBox(theme=theme)
        row.addWidget(self.combo, 1)

        def button(label, icon, action, rotation=0):
            widget = CdwIconButton(label, icon=icon, icon_rotation=rotation, theme=theme)
            widget.clicked.connect(lambda: action())
            row.addWidget(widget)
            return widget

        self.add_button = button(tr("common.add"), IconName.ADD, lambda: self.open_column(-1))
        self.edit_button = button(tr("common.edit"), IconName.EDIT, lambda: self.open_column(self.combo.currentIndex()))
        self.delete_button = button(tr("common.delete"), IconName.DELETE, self.remove)
        self.up = button(tr("plan.up"), IconName.CHEVRON_DOWN, lambda: self.move_column(-1), 180)
        self.down = button(tr("plan.down"), IconName.CHEVRON_DOWN, lambda: self.move_column(1))
        self.combo.currentIndexChanged.connect(self._sync)
        self._refresh(0)

    def _sync(self):
        index = self.combo.currentIndex()
        self.combo.setEnabled(bool(self.specs))
        self.edit_button.setVisible(index >= 0)
        self.delete_button.setVisible(index >= 0)
        self.up.setVisible(len(self.specs) > 1)
        self.down.setVisible(len(self.specs) > 1)
        self.up.setEnabled(index > 0)
        self.down.setEnabled(0 <= index < len(self.specs) - 1)

    def _refresh(self, index):
        self.combo.clear()
        for spec in self.specs:
            suffix = "  ·  " + tr("calc.hidden") if spec.hidden else ""
            self.combo.addItem(f"{spec.name}  ·  {type_label(spec.dtype)}  ·  {MODES[spec.mode]}{suffix}")
        self.combo.setCurrentIndex(min(index, len(self.specs) - 1))
        self._sync()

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
        dialog = CalculationDialog(self, names, items[index] if index >= 0 else None)
        try:
            if dialog.exec():
                items[stop:stop + 1] = [dialog.spec]
                self._update(items, stop)
        finally:
            dialog.deleteLater()

    def move_column(self, delta):
        index = self.combo.currentIndex()
        items = list(self.specs)
        items[index], items[index+delta] = items[index+delta], items[index]
        self._update(items, index + delta)

    def remove(self):
        index = self.combo.currentIndex()
        items = list(self.specs)
        del items[index]
        self._update(items, index)
