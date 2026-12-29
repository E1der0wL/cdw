"""Parameter definitions and shared runtime fields for presets and task sources."""
from dataclasses import replace

from qtpy.QtCore import Qt
from qtpy.QtWidgets import QCheckBox

from cdw.domain.contracts import CdwError
from cdw.domain.parameters import Parameter
from cdw.i18n import tr
from cdw.ui.design.icons import IconName
from cdw.ui.design.spec import LayoutRole
from cdw.ui.plan_step import FieldRows
from cdw.ui.preset_inputs import format_command_line
from cdw.ui.result_actions import ResultActionDialog
from cdw.ui.widgets import (
    CdwActionLineEdit, CdwButton, CdwComboBox, CdwFileDialog, CdwFormLayout,
    CdwIconButton, CdwLabel, CdwLineEdit, CdwWidget,
)

LABELS = {
    "text": tr("args.text"), "integer": tr("args.integer"), "float": tr("args.float"),
    "choice": tr("args.choice"), "checkbox": tr("args.checkbox"), "date": tr("args.date"),
    "time": tr("args.time"), "datetime": tr("args.datetime"), "file": tr("args.file"),
    "directory": tr("args.directory"),
}
HINTS = {"date": "YYYY-MM-DD", "time": "HH:MM:SS", "datetime": "YYYY-MM-DD HH:MM:SS"}


class ParameterEdit(ResultActionDialog):
    def __init__(self, parameter, parent, *, option="", existing=()):
        super().__init__(tr("args.edit") if parameter else tr("args.add"), parent, theme=parent.theme, scrollable=True)
        self.existing = existing
        self.name = CdwLineEdit(parameter.name if parameter else "", theme=self.theme)
        self.name.setPlaceholderText(tr("args.name_hint"))
        self.option = CdwLineEdit(option, theme=self.theme)
        self.option.setPlaceholderText(tr("args.option_hint"))
        self.form.addRow(tr("args.name"), self.name)
        self.form.addRow(tr("args.option"), self.option)
        self.parameter = parameter = parameter or Parameter("arg", required=True)
        self.label = CdwLineEdit(parameter.label, theme=self.theme)
        self.label.setPlaceholderText(tr("args.label_hint"))
        self.kind = CdwComboBox(theme=self.theme)
        for key, title in LABELS.items():
            self.kind.addItem(title, key)
        self.kind.setCurrentIndex(self.kind.findData(parameter.kind))
        self.required = QCheckBox(tr("args.required"))
        self.required.setChecked(parameter.required)
        self.default = CdwLineEdit(parameter.default, theme=self.theme)
        self.initial = QCheckBox(tr("args.default"))
        self.initial.setChecked(parameter.default == "true")
        self.options = FieldRows(self.theme, [tr("args.label"), tr("args.value")], parameter.options)
        self.checked = CdwLineEdit(parameter.checked, theme=self.theme)
        self.unchecked = CdwLineEdit(parameter.unchecked, theme=self.theme)
        for key, widget in ((tr("args.label"), self.label), (tr("args.kind"), self.kind),
                            (tr("args.options"), self.options), (tr("args.checked"), self.checked),
                            (tr("args.unchecked"), self.unchecked), (tr("args.default"), self.default)):
            self.form.addRow(key, widget)
        self.form.addRow(self.initial)
        self.form.addRow(self.required)
        self.kind.currentIndexChanged.connect(self._toggle)
        self._toggle()
        self.finish(tr("plan.apply"), self._submit)
        self.name.setFocus()

    def _toggle(self):
        kind = self.kind.currentData()
        check = kind == "checkbox"
        for field in (self.initial, self.checked, self.unchecked):
            self.form.setRowVisible(field, check)
        self.form.setRowVisible(self.default, not check)
        self.form.setRowVisible(self.required, not check)
        self.form.setRowVisible(self.options, kind == "choice")
        self.default.setPlaceholderText(tr("args.value") if kind == "choice" else HINTS.get(kind, ""))

    def _submit(self):
        kind = self.kind.currentData()
        options = self.options.values() if kind == "choice" else ()
        default = self.default.text()
        if kind == "checkbox":
            default = "true" if self.initial.isChecked() else "false"
        try:
            name = self.name.text().strip()
            if name in self.existing:
                raise ValueError(tr("args.duplicate"))
            if any(c.isspace() for c in self.option.text().strip()):
                raise ValueError(tr("args.option_error"))
            self.parameter = replace(self.parameter, name=name, label=self.label.text().strip(),
                                     kind=kind, default=default, required=kind != "checkbox" and self.required.isChecked(),
                                     options=options, checked=self.checked.text(), unchecked=self.unchecked.text())
        except ValueError as exc:
            self.feedback.setText(str(exc))
            return
        self.accept()


class ParameterFields(CdwWidget):
    def __init__(self, preset, values, *, theme):
        super().__init__(theme=theme)
        self.preset = preset
        self.fields = {}
        form = CdwFormLayout(self, role=LayoutRole.FORM, theme=theme)
        for p in preset.parameters:
            value = values.get(p.id, p.default)
            if p.kind == "choice":
                widget = CdwComboBox(theme=theme)
                widget.addItem("", "")
                for title, arg in p.options:
                    widget.addItem(title, arg)
                widget.setCurrentIndex(max(0, widget.findData(value)))
            elif p.kind == "checkbox":
                widget = QCheckBox()
                widget.setChecked(value == "true")
            elif p.kind in ("file", "directory"):
                widget = CdwActionLineEdit(value, action_text=tr("common.choose"), action_icon=IconName.FOLDER,
                                           theme=theme)
                widget.action_button.clicked.connect(lambda _, w=widget, spec=p: self._browse(w, spec))
            else:
                widget = CdwLineEdit(value, theme=theme)
                widget.setPlaceholderText(HINTS.get(p.kind, LABELS[p.kind] if p.kind != "text" else ""))
            widget.setAccessibleName(p.title)
            form.addRow(p.title + (" *" if p.required else ""), widget)
            self.fields[p.name] = widget
        self.toggle = CdwButton(tr("args.expand"), icon=IconName.CHEVRON_DOWN, theme=theme)
        self.toggle.setCheckable(True)
        self.toggle.setAutoDefault(False)
        self.preview = CdwLabel(theme=theme)
        self.preview.setTextFormat(Qt.PlainText)
        self.preview.setWordWrap(True)
        self.preview.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.preview.hide()
        form.addRow(self.toggle)
        form.addRow(self.preview)
        self.toggle.toggled.connect(self._show_command)
        for w in self.fields.values():
            signal = w.toggled if isinstance(w, QCheckBox) else (
                w.currentIndexChanged if isinstance(w, CdwComboBox) else w.textChanged)
            signal.connect(self._show_command)

    def _browse(self, widget, spec):
        if spec.kind == "directory":
            dialog = CdwFileDialog(self, spec.title, widget.text(), theme=self.theme)
            dialog.setFileMode(CdwFileDialog.Directory)
            path = dialog.selectedFiles()[0] if dialog.exec() else ""
            dialog.deleteLater()
        else:
            path, _ = CdwFileDialog.getOpenFileName(self, spec.title, widget.text())
        if path:
            widget.setText(path)

    def values(self):
        data = {}
        for parameter in self.preset.parameters:
            key, widget = parameter.id, self.fields[parameter.name]
            if isinstance(widget, QCheckBox):
                data[key] = "true" if widget.isChecked() else "false"
            elif isinstance(widget, CdwComboBox):
                data[key] = widget.currentData()
            else:
                data[key] = widget.text()
        self.preset.bind(data)
        return data

    def _show_command(self, *_):
        self.preview.setVisible(self.toggle.isChecked())
        if self.toggle.isChecked():
            try:
                command = self.preset.bind(self.values()).command
                self.preview.setText(format_command_line(command.argv))
            except CdwError as exc:
                self.preview.setText(exc.details)


class ParameterDialog(ResultActionDialog):
    def __init__(self, preset, parent, *, table=None, values=None):
        super().__init__(preset.name, parent, theme=parent.theme, scrollable=True)
        self.inputs = ParameterFields(preset, values or {}, theme=self.theme)
        self.form.addRow(self.inputs)
        if len(preset.parameters) <= 3:
            style = self.theme.current
            extra_rows = len(preset.parameters) - 1 + int(table is not None)
            height = style.metric("result_dialog_height") + extra_rows * (style.metric("control_height") + style.metric("gap_small") * 2)
            self.resize(self.width(), min(height, self.height()))
        self.table = None
        if table is not None:
            self.table = CdwLineEdit(table or preset.table_name, theme=self.theme)
            self.form.addRow(tr("ui.preset_dialog.labels.table"), self.table)
        self.finish(tr("ui.pages.sql.text.collect") if self.table else tr("collection.preset.preview"), self._submit)

    def _submit(self):
        try:
            self.parameters = self.inputs.values()
            self.bound = self.inputs.preset.bind(self.parameters, self.table.text().strip() if self.table else None)
        except CdwError as exc:
            self.feedback.setText(exc.details or str(exc))
            return
        self.accept()
