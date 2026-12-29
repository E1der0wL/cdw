"""One small form used in presets, worksheet actions and task steps."""
from qtpy.QtCore import Signal
from qtpy.QtWidgets import QSizePolicy

from cdw.application.calculations import prepare_calculation
from cdw.domain.calculations import Calculation, RUNTIME_MODES
from cdw.domain.contracts import CdwError
from cdw.i18n import tr
from cdw.ui.design.icons import IconName
from cdw.ui.design.spec import LayoutRole
from cdw.ui.query_assist import AssistedQueryEditor
from cdw.ui.result_actions import ResultActionDialog
from cdw.ui.widgets import (
    CdwComboBox, CdwDoubleSpinBox, CdwHBoxLayout, CdwIconButton, CdwLineEdit, CdwPlainTextEdit, CdwWidget,
)


MODES = {"sql": "SQL", "date": tr("calc.date"), "formula": tr("calc.formula"), "fixed": tr("calc.fixed"),
         "python": "Python", "info": tr("calc.info"), "env": tr("calc.environment")}
UNITS = {"days": tr("calc.unit_days"), "weeks": tr("calc.unit_weeks"), "months": tr("calc.unit_months"),
         "years": tr("calc.unit_years"), "hours": tr("calc.unit_hours"), "minutes": tr("calc.unit_minutes"),
         "seconds": tr("calc.unit_seconds")}
INFO = {"time": tr("calc.time"), "date": tr("calc.today"), "id": tr("calc.id"), "table": tr("calc.table"),
        "host": tr("calc.host"), "user": tr("calc.user")}
TYPES = ("VARCHAR", "BIGINT", "INTEGER", "DOUBLE", "BOOLEAN", "DATE", "TIMESTAMP", "TIME",
         "DECIMAL(18,3)", "FLOAT", "SMALLINT", "TINYINT", "UINTEGER", "UBIGINT")


class ExpressionEditor(AssistedQueryEditor):
    def _analyze(self):
        # The normal editor diagnoses complete statements. This field holds only a scalar.
        pass


class CalculationFields:
    def __init__(self, form, columns, theme, initial=None, *, runtime=True):
        self.form = form
        self.columns = tuple(columns)
        spec = Calculation.read(initial) if initial else None

        def combo(options):
            box = CdwComboBox(theme=theme)
            for key, label in options.items():
                box.addItem(label, key)
            return box

        self.name = CdwLineEdit(spec.name if spec else "", theme=theme)
        self.name.setObjectName("calculation_name")
        self.mode = combo({key: label for key, label in MODES.items() if runtime or key not in RUNTIME_MODES})
        self.mode.setObjectName("calculation_mode")
        self.dtype = combo({key: key for key in TYPES})
        self.dtype.setEditable(True)
        self.dtype.setInsertPolicy(CdwComboBox.NoInsert)
        form.addRow(tr("sheet.name"), self.name)
        form.addRow(tr("calc.mode"), self.mode)
        form.addRow(tr("sheet.dtype"), self.dtype)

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
        self.date_row = CdwWidget(theme=theme)
        row = CdwHBoxLayout(self.date_row, role=LayoutRole.ROW, theme=theme)
        self.source = combo({key: key for key in self.columns})
        self.source.setEditable(True)
        self.source.setInsertPolicy(CdwComboBox.NoInsert)
        self.source.lineEdit().setPlaceholderText(tr("calc.date_hint"))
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
        self.amount.setFixedWidth(round(2.6 * height))
        self.unit.setFixedWidth(3 * height)
        self.source.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        row.addWidget(self.source, 1)
        for widget in (self.sign, self.amount, self.unit):
            row.addWidget(widget)
        self.policy = combo({False: tr("calc.stop"), True: tr("calc.null")})
        self.controls = {"sql": self.sql, "formula": self.formula, "python": self.python,
                         "fixed": self.fixed, "info": self.info, "date": self.date_row, "env": self.env}
        for key, widget in self.controls.items():
            label = tr("calc.value") if key in ("info", "fixed", "env") else tr("sheet.expression")
            form.addRow(label, widget)
        form.addRow(tr("calc.policy"), self.policy)
        if spec:
            self.mode.setCurrentIndex(self.mode.findData(spec.mode))
            widget = self.controls[spec.mode]
            if spec.mode == "date":
                self.source.setCurrentText(spec.expression)
                self.sign.setCurrentIndex(int(spec.offset < 0))
                self.amount.setValue(abs(spec.offset))
                self.unit.setCurrentIndex(self.unit.findData(spec.unit))
            elif spec.mode == "info":
                self.info.setCurrentIndex(self.info.findData(spec.expression))
            elif spec.mode in ("python", "sql"):
                widget.setPlainText(spec.expression)
            else:
                widget.setText(spec.expression)
            self.policy.setCurrentIndex(int(spec.null_on_error))
        self._default_type = None
        self.mode.currentIndexChanged.connect(self._sync)
        self.info.currentIndexChanged.connect(self._sync)
        self._sync()
        if spec:
            self.dtype.setCurrentText(spec.dtype)

    def set_columns(self, columns):
        self.columns = tuple(columns)
        self.sql.set_catalog({("input",): self.columns})
        selected = self.source.currentText()
        self.source.clear()
        self.source.addItems(self.columns)
        if selected in self.columns:
            self.source.setCurrentText(selected)

    def _sync(self):
        mode = self.mode.currentData()
        for key, widget in self.controls.items():
            self.form.setRowVisible(widget, key == mode)
        if mode == "info":
            dtype = {"time": "TIMESTAMP", "date": "DATE"}.get(self.info.currentData(), "VARCHAR")
        else:
            dtype = {"date": "TIMESTAMP", "formula": "DOUBLE"}.get(mode, "VARCHAR")
        if self._default_type is None or self.dtype.currentText() == self._default_type:
            self.dtype.setCurrentText(dtype)
        self._default_type = dtype

    def value(self):
        mode = self.mode.currentData()
        widget = self.controls[mode]
        options = {}
        if mode == "date":
            text = self.source.currentText().strip()
            options.update(offset=self.sign.currentData() * int(self.amount.value()), unit=self.unit.currentData())
        elif mode == "info":
            text = self.info.currentData()
        elif mode in ("python", "sql"):
            text = widget.toPlainText().strip()
        else:
            text = widget.text() if mode == "fixed" else widget.text().strip()
        return prepare_calculation(self.name.text(), self.dtype.currentText(), self.columns, mode=mode,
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
            self.combo.addItem(f"{spec.name}  ·  {spec.dtype}  ·  {MODES[spec.mode]}")
        self.combo.setCurrentIndex(min(index, len(self.specs) - 1))
        self._sync()

    def _update(self, items, index):
        self.specs = tuple(items)
        self._refresh(index)
        self.changed.emit()

    def open_column(self, index):
        items = list(self.specs)
        stop = len(items) if index < 0 else index
        names = (*self.columns, *(spec.name for spec in items[:stop]))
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
