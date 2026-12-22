"""Each preset tab owns its controls and loads its part of the preset."""

import csv
import io
from pathlib import Path

from qtpy.QtCore import Signal

from cdw.config import DEFAULT_CSV_DELIMITER, DEFAULT_ENCODING
from cdw.domain.contracts import CommandMode, DuplicatePolicy, KeyMatch, OutputFormat, WriteMode
from cdw.domain.parsing import ColumnCountMode, DelimiterMode, ParseSpec
from cdw.i18n import tr
from cdw.ui.command_editor import EnvironmentEditor
from cdw.ui.design.icons import IconName
from cdw.ui.design.spec import LayoutRole, TextRole
from cdw.ui.preset_inputs import ParsingInputs, RuleSettings, TAB_LITERAL, format_command_line
from cdw.ui.preview_panel import PreviewPanel
from cdw.ui.rules_dialog import RulesDialog
from cdw.ui.widgets import (
    CdwActionLineEdit, CdwButton, CdwComboBox, CdwDialog, CdwFormLayout,
    CdwHBoxLayout, CdwLabel, CdwLineEdit, CdwMenu, CdwPlainTextEdit, CdwVBoxLayout, CdwWidget,
)


class PresetTab(CdwWidget):
    def __init__(self, *, theme):
        super().__init__(theme=theme)
        self.content = CdwVBoxLayout(self, role=LayoutRole.SECTION, theme=theme)
        self.form = CdwFormLayout(role=LayoutRole.FORM, theme=theme)
        self.content.addLayout(self.form)


class CommandTab(PresetTab):
    def __init__(self, preset, *, theme):
        super().__init__(theme=theme)
        self.command_edit = CdwLineEdit(theme=self.theme)
        self.command_edit.setObjectName("command_line")
        self.command_edit.setPlaceholderText(tr("collection.preset.command_placeholder"))
        self.command_edit.setAccessibleDescription(tr("collection.preset.command_help"))
        self.cwd_edit = CdwLineEdit(str(Path.cwd()), theme=self.theme)
        self.cwd_edit.setObjectName("command_directory")
        self.cwd_edit.setPlaceholderText(tr("collection.editor.cwd_placeholder"))
        self.form.addRow(tr("collection.preset.command_tab"), self.command_edit)
        self.form.addRow(tr("collection.preset.workspace"), self.cwd_edit)
        if preset and preset.command_mode is CommandMode.SHELL:
            self.content.addWidget(CdwLabel(tr("collection.preset.legacy_shell"), role=TextRole.CAPTION, theme=self.theme))
        self.environment_editor = EnvironmentEditor(theme=self.theme)
        self.content.addWidget(self.environment_editor, 1)
        if preset:
            self._load(preset)

    def _load(self, preset):
        line = format_command_line(preset.command.argv)
        self.command_edit.setMaxLength(max(self.command_edit.maxLength(), len(line.encode("utf-16-le")) // 2))
        self.command_edit.setText(line)
        self.command_edit.setCursorPosition(0)
        self.cwd_edit.setText(preset.working_directory or "")
        self.environment_editor.load_environment(preset.environment)


class ParsingTab(PresetTab):
    DEFAULT_FIXED_COUNT = 3
    MAX_AUTOFILL_COLUMNS = 256
    conversion_changed = Signal()

    def __init__(self, preset, *, theme):
        super().__init__(theme=theme)
        self.rules = RuleSettings.from_spec(preset.parsing) if preset else RuleSettings()
        self.format_combo = CdwComboBox(theme=self.theme)
        self.format_combo.addItem(tr("collection.preset.delimited"), OutputFormat.CSV)
        for format in (OutputFormat.JSON, OutputFormat.NDJSON, OutputFormat.TEXT):
            self.format_combo.addItem(format.value.upper(), format)
        self.encoding_edit = CdwLineEdit(DEFAULT_ENCODING, theme=self.theme)
        self.header_combo = CdwComboBox(theme=self.theme)
        self.header_combo.addItem(tr("collection.preset.header_yes"), True)
        self.header_combo.addItem(tr("collection.preset.header_no"), False)
        self.column_mode_combo = CdwComboBox(theme=self.theme)
        self.column_mode_combo.addItem(tr("collection.preset.dynamic"), ColumnCountMode.DYNAMIC)
        self.column_mode_combo.addItem(tr("collection.preset.fixed"), ColumnCountMode.FIXED)
        self.column_count_edit = CdwLineEdit(str(self.DEFAULT_FIXED_COUNT), theme=self.theme)
        self.column_count_edit.setObjectName("fixed_column_count")
        self.column_names_edit = CdwPlainTextEdit(compact=True, theme=self.theme)
        self.column_names_edit.setObjectName("fixed_column_names")
        self.delimiter_mode_combo = CdwComboBox(theme=self.theme)
        self.delimiter_mode_combo.addItem(tr("collection.preset.character"), DelimiterMode.CHARACTER)
        self.delimiter_mode_combo.addItem(tr("collection.preset.whitespace"), DelimiterMode.WHITESPACE)
        self.delimiter_edit = CdwLineEdit(DEFAULT_CSV_DELIMITER, theme=self.theme)
        self.type_row = CdwWidget(theme=self.theme)
        row = CdwHBoxLayout(self.type_row, role=LayoutRole.ROW, theme=self.theme)
        self.infer_types_combo = CdwComboBox(theme=self.theme)
        self.infer_types_combo.addItem(tr("units.apply_rules"), "rules")
        self.infer_types_combo.addItem(tr("units.string"), "strings")
        row.addWidget(self.infer_types_combo, 1)
        self.edit_rules_button = CdwButton(tr("units.edit_rules"), icon=IconName.EDIT, theme=self.theme)
        self.edit_rules_button.setObjectName("edit_rules")
        self.edit_rules_button.clicked.connect(self._edit_rules)
        row.addWidget(self.edit_rules_button)
        fields = (
            (tr("ui.preset_dialog.labels.format"), self.format_combo),
            (tr("ui.preset_dialog.labels.encoding"), self.encoding_edit),
            (tr("collection.preset.header"), self.header_combo),
            (tr("collection.preset.column_mode"), self.column_mode_combo),
            (tr("collection.preset.column_count"), self.column_count_edit),
            (tr("collection.preset.column_names"), self.column_names_edit),
            (tr("collection.preset.delimiter_mode"), self.delimiter_mode_combo),
            (tr("collection.preset.delimiter_character"), self.delimiter_edit),
            (tr("collection.preset.type_inference"), self.type_row),
        )
        for label, widget in fields:
            self.form.addRow(label, widget)
        self.delimiter_edit.setAccessibleDescription(tr("collection.preset.delimiter_help"))
        self.column_names_edit.setAccessibleDescription(tr("collection.preset.fixed_help"))
        self.form.labelForField(self.column_mode_combo).setAccessibleDescription(tr("collection.preset.parsing_help"))
        self.preview = PreviewPanel(theme=self.theme)
        self.content.addWidget(self.preview, 1)
        self.content.addStretch()
        self.format_combo.currentIndexChanged.connect(self._parsing_changed)
        self.column_mode_combo.currentIndexChanged.connect(self._parsing_changed)
        self.delimiter_mode_combo.currentIndexChanged.connect(self._parsing_changed)
        self.infer_types_combo.currentIndexChanged.connect(self._parsing_changed)
        self.column_count_edit.editingFinished.connect(self._sync_column_names)
        self._sync_column_names()
        if preset:
            self._load(preset)
        self._parsing_changed()
        self.infer_types_combo.currentIndexChanged.connect(self._notify_conversion)

    def _notify_conversion(self):
        self.conversion_changed.emit()

    def _load(self, preset):
        self.format_combo.setCurrentIndex(self.format_combo.findData(preset.output_format))
        self.encoding_edit.setText(preset.encoding)
        self.delimiter_edit.setText(TAB_LITERAL if preset.csv_delimiter == "\t" else preset.csv_delimiter)
        self.header_combo.setCurrentIndex(self.header_combo.findData(preset.parsing.has_header))
        self.column_mode_combo.setCurrentIndex(self.column_mode_combo.findData(preset.parsing.column_mode))
        if preset.parsing.column_count is not None:
            self.column_count_edit.setText(str(preset.parsing.column_count))
        self.column_names_edit.setPlainText("\n".join(preset.parsing.column_names))
        self._sync_column_names()
        self.delimiter_mode_combo.setCurrentIndex(self.delimiter_mode_combo.findData(preset.parsing.delimiter_mode))
        use_rules = self.rules.path or preset.parsing.default_rules or preset.parsing.infer_types
        self.infer_types_combo.setCurrentIndex(0 if use_rules else 1)

    def inputs(self) -> ParsingInputs:
        return ParsingInputs(
            output_format=OutputFormat(self.format_combo.currentData()),
            has_header=bool(self.header_combo.currentData()),
            column_mode=ColumnCountMode(self.column_mode_combo.currentData()),
            count=self.column_count_edit.text(), names=self.column_names_edit.toPlainText(),
            delimiter_mode=DelimiterMode(self.delimiter_mode_combo.currentData()),
            delimiter=self.delimiter_edit.text(),
            rules=self.rules if self.infer_types_combo.currentData() == "rules" else None,
        )

    def _parsing_changed(self, *_):
        delimited = OutputFormat(self.format_combo.currentData()) is OutputFormat.CSV
        fixed = ColumnCountMode(self.column_mode_combo.currentData()) is ColumnCountMode.FIXED
        character = DelimiterMode(self.delimiter_mode_combo.currentData()) is DelimiterMode.CHARACTER
        for widget in (self.header_combo, self.column_mode_combo, self.delimiter_mode_combo, self.type_row):
            self.form.setRowVisible(widget, delimited)
        for widget in (self.column_count_edit, self.column_names_edit):
            self.form.setRowVisible(widget, delimited and fixed)
        self.form.setRowVisible(self.delimiter_edit, delimited and character)
        self.edit_rules_button.setEnabled(self.infer_types_combo.currentData() == "rules")

    def _edit_rules(self):
        dialog = RulesDialog(self, self.rules.path, self.rules.min_match_ratio, self.rules.null_on_mismatch)
        if dialog.exec() == CdwDialog.Accepted:
            self.rules.update(dialog.path, dialog.threshold.value() / 100,
                               dialog.mismatch_combo.currentData(), dialog.categories)
            self.conversion_changed.emit()
        dialog.deleteLater()

    def _sync_column_names(self):
        try:
            count = int(self.column_count_edit.text())
        except ValueError:
            return
        if not 1 <= count <= self.MAX_AUTOFILL_COLUMNS:
            return
        names = self.column_names_edit.toPlainText().splitlines()
        # The domain validates the requested count; this only fills visible names.
        names = names[:count] + list(ParseSpec.generated_names(count)[len(names):])
        self.column_names_edit.setPlainText("\n".join(names))


class StorageTab(PresetTab):
    DEFAULT_TABLE = "command_result"

    def __init__(self, preset, *, theme):
        super().__init__(theme=theme)
        self.table_edit = CdwLineEdit(self.DEFAULT_TABLE, theme=self.theme)
        self.table_edit.setObjectName("table_name")
        self.write_combo = CdwComboBox(theme=self.theme)
        self.write_combo.addItem(tr("ui.preset_dialog.write_labels"), WriteMode.REPLACE)
        self.write_combo.addItem(tr("ui.preset_dialog.write_labels_2"), WriteMode.APPEND)
        self.key_edit = CdwActionLineEdit(action_text=tr("common.choose"), action_icon=IconName.TABLE, theme=self.theme)
        self.key_edit.setPlaceholderText(tr("keys.hint"))
        self.key_edit.action_button.clicked.connect(self._choose_key)
        self.set_columns(())
        self.match_combo = CdwComboBox(theme=self.theme)
        self.match_combo.addItem(tr("keys.all"), KeyMatch.ALL)
        self.match_combo.addItem(tr("keys.any"), KeyMatch.ANY)
        self.conflict_combo = CdwComboBox(theme=self.theme)
        for policy, label in ((DuplicatePolicy.ERROR, tr("keys.error")),
                              (DuplicatePolicy.IGNORE, tr("keys.ignore")),
                              (DuplicatePolicy.UPDATE, tr("keys.update"))):
            self.conflict_combo.addItem(label, policy)
        for label, widget in ((tr("ui.preset_dialog.labels.table"), self.table_edit),
                              (tr("ui.preset_dialog.labels.write"), self.write_combo),
                              (tr("keys.columns"), self.key_edit),
                              (tr("keys.match"), self.match_combo),
                              (tr("keys.conflict"), self.conflict_combo)):
            self.form.addRow(label, widget)
        self.table_edit.setAccessibleDescription(tr("ui.preset_dialog.labels.storage_help"))
        self.content.addStretch()
        self.key_edit.textChanged.connect(self._key_changed)
        self.write_combo.currentIndexChanged.connect(self._key_changed)
        if preset:
            self._load(preset)
        self._key_changed()

    def set_columns(self, columns):
        self._columns = tuple(columns)
        self.key_edit.action_button.setEnabled(bool(self._columns))

    def _set_keys(self, keys):
        stream = io.StringIO()
        quoting = csv.QUOTE_ALL if any(c != c.strip() for c in keys) else csv.QUOTE_MINIMAL
        csv.writer(stream, lineterminator="", quoting=quoting).writerow(keys)
        self.key_edit.setText(stream.getvalue())

    def keys(self):
        try:
            return tuple(next(csv.reader([self.key_edit.text().strip()], skipinitialspace=True, strict=True)))
        except csv.Error as exc:
            raise ValueError(tr("keys.invalid")) from exc

    def _key_changed(self, *_):
        try:
            count = len(self.keys())
        except ValueError:
            count = 1
        self.form.setRowVisible(self.match_combo, count > 1)
        self.form.setRowVisible(self.conflict_combo, count > 0)
        replace = self.write_combo.currentData() == WriteMode.REPLACE
        self.form.labelForField(self.conflict_combo).setText(tr("keys.batch") if replace else tr("keys.conflict"))

    def _choose_key(self):
        try:
            keys = list(self.keys())
        except ValueError:
            keys = []
        menu = CdwMenu(self, theme=self.theme)
        for column in self._columns:
            action = menu.addAction(column.replace("&", "&&"))
            action.setData(column)
            action.setCheckable(True)
            action.setChecked(column in keys)
        chosen = menu.exec(self.key_edit.mapToGlobal(self.key_edit.rect().bottomLeft()))
        if chosen:
            column = chosen.data()
            if column in keys:
                keys.remove(column)
            else:
                keys.append(column)
            self._set_keys(keys)
        menu.deleteLater()

    def _load(self, preset):
        self.table_edit.setText(preset.table_name)
        self.write_combo.setCurrentIndex(self.write_combo.findData(preset.write_mode))
        self._set_keys(preset.unique_columns)
        self.match_combo.setCurrentIndex(self.match_combo.findData(preset.key_match))
        self.conflict_combo.setCurrentIndex(self.conflict_combo.findData(preset.duplicate_policy))
