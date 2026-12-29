"""Parameter definitions and shared runtime fields for presets and task sources."""
from dataclasses import replace

from qtpy.QtCore import Qt
from qtpy.QtWidgets import QCheckBox

from cdw.domain.contracts import CdwError
from cdw.domain.parameters import Parameter, render_arguments
from cdw.i18n import tr
from cdw.ui.design.spec import LayoutRole, TextRole
from cdw.ui.plan_step import FieldRows
from cdw.ui.preset_inputs import format_command_line
from cdw.ui.result_actions import ResultActionDialog
from cdw.ui.widgets import (
    CdwComboBox, CdwFormLayout, CdwLabel, CdwLineEdit, CdwPathEdit, CdwPlainTextEdit,
    CdwScrollArea, CdwVBoxLayout, CdwWidget,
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
        self.default = CdwPathEdit(parameter.default, kind=None, caption=tr("args.default"), theme=self.theme)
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
        self.default.set_path_kind(kind if kind in ("file", "directory") else None)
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
        layout = CdwVBoxLayout(self, theme=theme)
        layout.addWidget(CdwLabel(tr("args.fields"), role=TextRole.SECTION_HEADING, theme=theme))
        self.scroll = CdwScrollArea(theme=theme)
        self.scroll.setAccessibleName(tr("args.fields"))
        body = CdwWidget(theme=theme)
        form = CdwFormLayout(body, role=LayoutRole.FORM, theme=theme)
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
                widget = CdwPathEdit(value, kind=p.kind, caption=p.title, theme=theme)
            else:
                widget = CdwLineEdit(value, theme=theme)
                widget.setPlaceholderText(HINTS.get(p.kind, LABELS[p.kind] if p.kind != "text" else ""))
            widget.setAccessibleName(p.title)
            form.addRow(p.title + (" *" if p.required else ""), widget)
            self.fields[p.name] = widget
        self.scroll.setWidget(body)
        layout.addWidget(self.scroll, 1)
        layout.addWidget(CdwLabel(tr("args.command"), role=TextRole.SECTION_HEADING, theme=theme))
        self.preview = CdwPlainTextEdit(theme=theme, code=True, compact=True)
        self.preview.setAccessibleName(tr("args.command"))
        self.preview.setReadOnly(True)
        self.preview.setTabChangesFocus(True)
        self.preview.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        layout.addWidget(self.preview)
        for w in self.fields.values():
            signal = w.toggled if isinstance(w, QCheckBox) else (
                w.currentIndexChanged if isinstance(w, CdwComboBox) else w.textChanged)
            signal.connect(self._show_command)
        self._show_command()

    def _inputs(self):
        data = {}
        for parameter in self.preset.parameters:
            key, widget = parameter.id, self.fields[parameter.name]
            if isinstance(widget, QCheckBox):
                data[key] = "true" if widget.isChecked() else "false"
            elif isinstance(widget, CdwComboBox):
                data[key] = widget.currentData()
            else:
                data[key] = widget.text()
        return data

    def values(self):
        data = self._inputs()
        self.preset.bind(data)
        return data

    def _show_command(self, *_):
        data = self._inputs()
        resolved = {}
        for p in self.preset.parameters:
            try:
                resolved[p.id] = p.resolve(data[p.id])
            except ValueError:
                # Only the display uses placeholders. Submission always validates the actual values.
                resolved[p.id] = f"<{p.title}>"
        args = render_arguments(self.preset.arguments, self.preset.tokens, resolved)
        self.preview.setPlainText(format_command_line((self.preset.executable, *args)))


class ParameterDialog(ResultActionDialog):
    def __init__(self, preset, parent, *, table=None, values=None):
        super().__init__(preset.name, parent, theme=parent.theme)
        self.table = None
        if table is not None:
            self.table = CdwLineEdit(table or preset.table_name, theme=self.theme)
            self.form.addRow(tr("ui.preset_dialog.labels.table"), self.table)
        self.inputs = ParameterFields(preset, values or {}, theme=self.theme)
        self.content.addWidget(self.inputs, 1)
        self.feedback.hide()
        self.finish(tr("ui.pages.sql.text.collect") if self.table else tr("collection.preset.preview"), self._submit)
        style = self.theme.current
        rows = self.inputs.scroll.widget().sizeHint().height()
        height = self.minimumSizeHint().height() - self.inputs.scroll.minimumSizeHint().height() + rows
        self.resize(self.width(), min(height, style.metric("dialog_height")))

    def _submit(self):
        try:
            self.parameters = self.inputs.values()
            self.bound = self.inputs.preset.bind(self.parameters, self.table.text().strip() if self.table else None)
        except CdwError as exc:
            self.feedback.setText(exc.details or str(exc))
            self.feedback.show()
            return
        self.accept()
