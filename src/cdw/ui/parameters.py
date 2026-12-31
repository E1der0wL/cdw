"""Parameter definitions and shared runtime fields for presets and task sources."""
from dataclasses import replace

from qtpy.QtCore import QPoint, Qt, QTimer
from qtpy.QtGui import QColor, QPainter
from qtpy.QtWidgets import QLayout, QStyledItemDelegate

from cdw.domain.contracts import CdwError
from cdw.domain.parameters import Parameter, render_arguments, validate_option
from cdw.i18n import tr
from cdw.ui.design.icons import IconName, IconVariant
from cdw.ui.design.spec import LayoutRole
from cdw.ui.option_form import OptionForm, OptionHeading, OptionLabel, OptionValue
from cdw.ui.sql_tools.form import FieldRows
from cdw.ui.preset_inputs import InvalidCommandLine, format_command_line, split_arguments
from cdw.ui.result_actions import ResultActionDialog
from cdw.ui.temporal import PICKERS, TemporalEdit, TemporalPicker, configure_picker
from cdw.ui.widgets import (
    CdwCheckBox, CdwComboBox, CdwFormLayout, CdwLineEdit, CdwPathEdit, CdwPlainTextEdit,
    CdwDialogScrollArea, CdwVBoxLayout, CdwWidget,
)

LABELS = {
    "text": tr("args.text"), "integer": tr("args.integer"), "float": tr("args.float"),
    "mapping": tr("args.mapping"), "checkbox": tr("args.checkbox"), "date": tr("args.date"),
    "time": tr("args.time"), "datetime": tr("args.datetime"), "file": tr("args.file"),
    "directory": tr("args.directory"),
}
HINTS = {"date": "YYYY-MM-DD", "time": "HH:MM:SS", "datetime": "YYYY-MM-DD HH:MM:SS"}


class _OptionRows(FieldRows):
    """Keep the default selection attached to its row while either field is edited."""

    def __init__(self, theme, parameter, defaults):
        self.defaults = defaults
        defaults.addItem(tr("args.no_default"))
        super().__init__(theme, [tr("args.label"), tr("args.actual_option")], parameter.options,
                         title=tr("args.options"), headers=(tr("args.label"), tr("args.actual_option")), batch=True)
        self.table.clearSelection()
        for index, (_, value) in enumerate(parameter.options, 1):
            if value == parameter.default:
                defaults.setCurrentIndex(index)

    def add(self, values):
        super().add(values)
        row = self.rows[-1]
        label = row[0]
        self.defaults.addItem(label.text() or tr("args.label"), label)
        label.textChanged.connect(lambda text: self.defaults.setItemText(
            self.rows.index(row) + 1, text or tr("args.label")))

    def rows_changed(self):
        default = self.defaults.currentData()
        self.defaults.clear()
        self.defaults.addItem(tr("args.no_default"))
        for label, _ in self.rows:
            self.defaults.addItem(label.text() or tr("args.label"), label)
            if label is default:
                self.defaults.setCurrentIndex(self.defaults.count() - 1)

    def default_value(self):
        index = self.defaults.currentIndex()
        return self.rows[index - 1][1].text() if index > 0 else ""


class _DefaultEdit(CdwPathEdit):
    def set_kind(self, kind):
        self.set_path_kind(kind if kind in ("file", "directory") else None)
        self.temporal_kind = kind if kind in PICKERS else None
        if self.temporal_kind:
            configure_picker(self, kind)
        else:
            self.action_button.set_icon(IconName.FOLDER)
            self.action_button.setAccessibleName(tr("common.choose"))
            self.action_button.setToolTip(tr("common.choose"))

    def _browse(self):
        if self.temporal_kind:
            TemporalPicker(self, self.temporal_kind).open_at_field()
        else:
            super()._browse()


class ParameterEdit(ResultActionDialog):
    def __init__(self, parameter, parent, *, option="", existing=()):
        super().__init__(tr("args.edit") if parameter else tr("args.add"), parent, theme=parent.theme)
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
        self.required = CdwCheckBox(theme=self.theme)
        self.required.setChecked(parameter.required)
        self.default = _DefaultEdit(parameter.default, kind=None, caption=tr("args.default"), theme=self.theme)
        self.initial = CdwCheckBox(theme=self.theme)
        self.initial.setChecked(parameter.default == "true")
        self.mapping_default = CdwComboBox(theme=self.theme)
        self.options = _OptionRows(self.theme, parameter, self.mapping_default)
        self.checked = CdwLineEdit(parameter.checked, theme=self.theme)
        self.unchecked = CdwLineEdit(parameter.unchecked, theme=self.theme)
        for key, widget in ((tr("args.label"), self.label), (tr("args.kind"), self.kind),
                            (tr("args.checked"), self.checked), (tr("args.unchecked"), self.unchecked),
                            (tr("args.default"), self.default), (tr("args.default"), self.mapping_default)):
            self.form.addRow(key, widget)
            if widget is self.kind:
                self.options.add_to(self.form)
        for title, box in ((tr("args.default"), self.initial), (tr("args.required"), self.required)):
            box.setAccessibleName(title)
            self.form.addRow(title, box)
        self.kind.currentIndexChanged.connect(self._toggle)
        self._toggle()
        self.finish(tr("plan.apply"), self._submit)
        self.name.setFocus()

    def _toggle(self):
        kind = self.kind.currentData()
        check = kind == "checkbox"
        mapping = kind == "mapping"
        for field in (self.initial, self.checked, self.unchecked):
            self.form.setRowVisible(field, check)
        self.form.setRowVisible(self.default, not check and not mapping)
        self.form.setRowVisible(self.mapping_default, mapping)
        self.form.setRowVisible(self.required, not check)
        self.form.setRowVisible(self.options, mapping)
        self.default.set_kind(kind)
        self.default.setPlaceholderText(HINTS.get(kind, ""))

    def _submit(self):
        kind = self.kind.currentData()
        options = ()
        default = self.default.text()
        if kind == "mapping":
            options = self.options.values()
            default = self.options.default_value()
        elif kind == "checkbox":
            default = "true" if self.initial.isChecked() else "false"
        try:
            name = self.name.text().strip()
            if name in self.existing:
                raise ValueError(tr("args.duplicate"))
            validate_option(self.option.text())
            self.parameter = replace(self.parameter, name=name, label=self.label.text().strip(),
                                     kind=kind, default=default, required=kind != "checkbox" and self.required.isChecked(),
                                     options=options, checked=self.checked.text(), unchecked=self.unchecked.text())
        except ValueError as exc:
            self.feedback.setText(str(exc))
            return
        self.accept()


class _ParameterLabel(OptionLabel):
    """Reserve the same name column across separate forms, including the required marker."""
    MAX_CHARS = 10

    def __init__(self, title, required, *, theme, reserve):
        self.title = title
        self.required = required
        self.reserve = min(self.MAX_CHARS, reserve)
        super().__init__("", theme=theme)
        self.setAccessibleName(title)
        if required:
            self.setAccessibleDescription(tr("args.required"))

    def apply_style(self, style):
        super().apply_style(style)
        metrics = self.fontMetrics()
        width = metrics.horizontalAdvance("\N{IDEOGRAPHIC SPACE}" * self.reserve)
        self.marker_size = style.metric("required_icon")
        self.marker_gap = style.metric("gap_small") // 2
        self.setFixedWidth(max(style.metric("option_label_width"), width + self.marker_gap + self.marker_size))
        title = self.title
        if len(title) > self.MAX_CHARS:
            title = title[:self.MAX_CHARS - 1] + "…"
        self.setText(metrics.elidedText(title, Qt.ElideRight, width))

    def paintEvent(self, event):
        super().paintEvent(event)
        if self.required:
            size = self.marker_size
            x = self.fontMetrics().horizontalAdvance(self.text()) + self.marker_gap
            color = self.theme.current.colors["error" if self.isEnabled() else "disabled_text"]
            icon = self.theme.icons.icon(IconName.REQUIRED, color, IconVariant.SOLID)
            with QPainter(self) as painter:
                icon.paint(painter, x, (self.height() - size) // 2, size, size)



def add_parameter_row(form, title, widget, *, required=False, reserve=_ParameterLabel.MAX_CHARS):
    form.setRowWrapPolicy(CdwFormLayout.DontWrapRows)
    if required:
        widget.setAccessibleDescription(tr("args.required"))
    form.addRow(_ParameterLabel(title, required, theme=form.theme, reserve=reserve), widget)


class _CommandPreview(CdwPlainTextEdit):
    MAX_LINES = 4

    def __init__(self, *, theme):
        super().__init__(theme=theme, code=True, compact=True)
        self.setProperty("cdwInlinePreview", True)
        self.document().setDocumentMargin(0)
        self.setAccessibleName(tr("args.command"))
        self.setReadOnly(True)
        self.setTabChangesFocus(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self._fit = QTimer(self, singleShot=True)
        self._fit.timeout.connect(self._fit_lines)
        self.textChanged.connect(self._fit.start)
        self.verticalScrollBar().valueChanged.connect(lambda _: self._fit.start())

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit.start()

    def apply_style(self, style):
        super().apply_style(style)
        self.setFixedHeight(style.metric("control_height"))
        if hasattr(self, "_fit"):
            self._fit.start()

    def _fit_lines(self):
        style = self.theme.current
        # Measure the actual wrapped lines, including font fallback at fractional scales.
        block = self.document().firstBlock()
        heights = []
        while block.isValid() and len(heights) < self.MAX_LINES:
            self.document().documentLayout().blockBoundingRect(block)
            layout = block.layout()
            count = min(self.MAX_LINES - len(heights), layout.lineCount())
            heights.extend(layout.lineAt(i).height() for i in range(count))
            block = block.next()
        height = max(style.metric("control_height"), round(sum(heights)) + 2 * style.metric("padding_y"))
        if self.height() != height:
            self.setFixedHeight(height)
        # The last wrapped line can be taller than the code font when Qt uses a fallback font.
        margin = self.viewportMargins().bottom()
        height = self.viewport().height() + margin
        line = self.cursorRect(self.cursorForPosition(QPoint(0, height - 1)))
        clipped = self.document().lineCount() > self.MAX_LINES and 0 < line.top() < height <= line.bottom()
        trim = height - line.top() if clipped else 0
        if margin != trim:
            self.setViewportMargins(0, 0, 0, trim)


class _MappingDelegate(QStyledItemDelegate):
    """Separate the omit action without adding an extra keyboard stop."""

    def paint(self, painter, option, index):
        super().paint(painter, option, index)
        if index.data(Qt.UserRole) == "":
            painter.save()
            painter.setPen(QColor(self.parent().theme.current.colors["border"]))
            painter.drawLine(option.rect.bottomLeft(), option.rect.bottomRight())
            painter.restore()


class _MappingInput(CdwComboBox):
    def __init__(self, parameter, value, *, theme):
        super().__init__(theme=theme)
        if parameter.required:
            self.setPlaceholderText(tr("args.choose"))
        else:
            self.setItemDelegate(_MappingDelegate(self))
            self.addItem(tr("args.omit"), "")
            self._style_omit(theme.current)
        for title, arg in parameter.options:
            self.addItem(title, arg)
        self.setCurrentIndex(self.findData(value))
        self.setProperty("cdwChoiceHint", not self.currentData())
        self.currentIndexChanged.connect(self._update_hint)

    def _update_hint(self):
        hint = not self.currentData()
        if hint != self.property("cdwChoiceHint"):
            self.setProperty("cdwChoiceHint", hint)
            self.style().unpolish(self)
            self.style().polish(self)
            self.update()

    def _style_omit(self, style):
        color = style.colors["muted"]
        self.setItemIcon(0, self.theme.icons.icon(IconName.OMIT, color))
        self.setItemData(0, QColor(color), Qt.ForegroundRole)

    def apply_style(self, style):
        super().apply_style(style)
        if self.itemData(0) == "":
            self._style_omit(style)


class ParameterFields(CdwWidget):
    def __init__(self, preset, values, *, extra_arguments=(), theme, reserve=_ParameterLabel.MAX_CHARS):
        super().__init__(theme=theme)
        self.preset = preset
        self.reserve = reserve
        self.fields = {}
        layout = CdwVBoxLayout(self, role=LayoutRole.FORM, theme=theme)
        layout.setSizeConstraint(QLayout.SetMinimumSize)
        layout.addWidget(OptionHeading(tr("args.fields"), preceding_gap="gap_small", theme=theme))
        self.scroll = None
        if preset.parameters:
            self.scroll = CdwDialogScrollArea(theme=theme, wrap=False)
            self.scroll.setAccessibleName(tr("args.fields"))
            self.scroll.setWidget(self._parameter_rows(values))
            layout.addWidget(self.scroll, 1)
        extra = OptionForm(theme=theme)
        self.extra_edit = CdwLineEdit(format_command_line(extra_arguments), theme=theme)
        self.extra_edit.setAccessibleName(tr("args.extra"))
        add_parameter_row(extra, tr("args.extra"), self.extra_edit, reserve=reserve)
        self.preview = _CommandPreview(theme=theme)
        add_parameter_row(extra, tr("args.command"), self.preview, reserve=reserve)
        layout.addLayout(extra)
        self.extra_edit.textChanged.connect(self._show_command)
        for w in self.fields.values():
            signal = w.toggled if isinstance(w, CdwCheckBox) else (
                w.currentIndexChanged if isinstance(w, CdwComboBox) else w.textChanged)
            signal.connect(self._show_command)
        self._show_command()

    def _parameter_rows(self, values):
        theme = self.theme
        preset = self.preset
        body = CdwWidget(theme=theme)
        form = OptionForm(body, theme=theme)
        for p in preset.parameters:
            value = values.get(p.id, p.default)
            if p.kind == "mapping":
                widget = _MappingInput(p, value, theme=theme)
            elif p.kind == "checkbox":
                widget = CdwCheckBox(theme=theme)
                widget.setChecked(value == "true")
            elif p.kind in ("file", "directory"):
                widget = CdwPathEdit(value, kind=p.kind, caption=p.title, theme=theme)
            elif p.kind in PICKERS:
                widget = TemporalEdit(value, kind=p.kind, theme=theme)
                widget.setPlaceholderText(HINTS[p.kind])
            else:
                widget = CdwLineEdit(value, theme=theme)
                widget.setPlaceholderText(HINTS.get(p.kind, LABELS[p.kind] if p.kind != "text" else ""))
            widget.setAccessibleName(p.title)
            add_parameter_row(form, p.title, widget, required=p.required, reserve=self.reserve)
            self.fields[p.name] = widget
        return body

    def _inputs(self):
        data = {}
        for parameter in self.preset.parameters:
            key, widget = parameter.id, self.fields[parameter.name]
            if isinstance(widget, CdwCheckBox):
                data[key] = "true" if widget.isChecked() else "false"
            elif isinstance(widget, CdwComboBox):
                data[key] = widget.currentData() or ""
            else:
                data[key] = widget.text()
        return data

    def bind(self, table_name=None):
        data = self._inputs()
        extra = split_arguments(self.extra_edit.text())
        return data, extra, self.preset.bind(data, table_name, extra_arguments=extra)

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
        raw = self.extra_edit.text()
        try:
            command = format_command_line((self.preset.executable, *args, *split_arguments(raw)))
        except InvalidCommandLine:
            # Keep an unfinished quote visible while the user types.
            command = format_command_line((self.preset.executable, *args)) + " " + raw
        self.preview.setPlainText(command)


class ParameterDialog(ResultActionDialog):
    def __init__(self, preset, parent, *, table=None, values=None, extra_arguments=()):
        super().__init__(tr("args.options_title"), parent, theme=parent.theme, compact_form=True,
                         first_section=tr("args.configure"))
        self.table = None
        titles = [tr("args.command"), tr("ui.preset_dialog.labels.table"), *(p.title for p in preset.parameters)]
        reserve = max(map(len, titles))
        add_parameter_row(self.form, tr("common.preset"), OptionValue(preset.name, theme=self.theme), reserve=reserve)
        if table is not None:
            self.table = CdwLineEdit(table or preset.table_name, theme=self.theme)
            add_parameter_row(self.form, tr("ui.preset_dialog.labels.table"), self.table, reserve=reserve)
        self.inputs = ParameterFields(preset, values or {}, extra_arguments=extra_arguments,
                                      theme=self.theme, reserve=reserve)
        self.content.addWidget(self.inputs, 1)
        self.finish(tr("ui.pages.sql.text.collect") if self.table else tr("collection.preset.preview"),
                    self._submit, icon=IconName.PLAY)

    def _submit(self):
        try:
            table = self.table.text().strip() if self.table else None
            self.parameters, self.extra_arguments, self.bound = self.inputs.bind(table)
        except (CdwError, InvalidCommandLine) as exc:
            self.feedback.setText(getattr(exc, "details", "") or str(exc))
            self.feedback.show()
            return
        self.accept()
