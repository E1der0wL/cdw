"""Each preset tab owns its controls and loads its part of the preset."""

from qtpy.QtCore import Signal

from cdw.config import DEFAULT_CSV_DELIMITER, DEFAULT_ENCODING
from cdw.domain.contracts import OutputFormat
from cdw.domain.parsing import ColumnCountMode, DelimiterMode, ParseSpec
from cdw.i18n import tr
from cdw.ui.calculation_list import CalculationList
from cdw.ui.command_editor import CommandFields, EnvironmentEditor
from cdw.ui.design.icons import IconName
from cdw.ui.design.spec import LayoutRole
from cdw.ui.token_editor import CommandTokenEdit
from cdw.ui.preset_inputs import ParsingInputs, RuleSettings, TAB_LITERAL
from cdw.ui.preview_panel import PreviewPanel
from cdw.ui.rules_dialog import RulesDialog
from cdw.ui.widgets import (
    CdwComboBox, CdwDialog, CdwFormLayout, CdwFieldButton,
    CdwHBoxLayout, CdwLineEdit, CdwPlainTextEdit, CdwVBoxLayout, CdwWidget,
)


class PresetTab(CdwWidget):
    def __init__(self, *, theme):
        super().__init__(theme=theme)
        self.content = CdwVBoxLayout(self, role=LayoutRole.SECTION_GROUPS, theme=theme)
        self.form = CdwFormLayout(role=LayoutRole.FORM, theme=theme)
        self.content.addLayout(self.form)


class CommandTab(PresetTab):
    DEFAULT_TABLE = "command_result"

    def __init__(self, preset, *, theme):
        super().__init__(theme=theme)
        self.command_edit = CommandTokenEdit(theme=theme)
        self.fields = CommandFields(self.form, theme, editor=self.command_edit)
        self.cwd_edit = self.fields.cwd_edit
        self.table_edit = CdwLineEdit(preset.table_name if preset else self.DEFAULT_TABLE, theme=self.theme)
        self.table_edit.setObjectName("table_name")
        self.table_edit.setAccessibleDescription(tr("ui.preset_dialog.labels.storage_help"))
        self.form.addRow(tr("ui.preset_dialog.labels.table"), self.table_edit)
        self.environment_editor = EnvironmentEditor(theme=self.theme)
        self.content.addWidget(self.environment_editor, 1)
        if preset:
            self._load(preset)

    def _load(self, preset):
        self.command_edit.load(preset)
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
        self.edit_rules_button = CdwFieldButton(tr("units.edit_rules"), icon=IconName.EDIT, theme=self.theme)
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
        self.calculations = CalculationList(preset.parsing.calculations if preset else (), theme=self.theme)
        self.content.addWidget(self.calculations)
        self.calculations.changed.connect(self._notify_conversion)
        self.preview = PreviewPanel(theme=self.theme)
        self.content.addWidget(self.preview, 1)
        self.content.addStretch()
        self.format_combo.currentIndexChanged.connect(self._parsing_changed)
        self.column_mode_combo.currentIndexChanged.connect(self._parsing_changed)
        self.delimiter_mode_combo.currentIndexChanged.connect(self._parsing_changed)
        self.infer_types_combo.currentIndexChanged.connect(self._parsing_changed)
        self.column_count_edit.editingFinished.connect(self._sync_column_names)
        self.column_names_edit.textChanged.connect(self._calculation_columns)
        self.column_mode_combo.currentIndexChanged.connect(self._calculation_columns)
        self.format_combo.currentIndexChanged.connect(self._calculation_columns)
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
        use_rules = self.rules.path or preset.parsing.default_rules
        self.infer_types_combo.setCurrentIndex(0 if use_rules else 1)

    def inputs(self) -> ParsingInputs:
        return ParsingInputs(
            output_format=OutputFormat(self.format_combo.currentData()),
            has_header=bool(self.header_combo.currentData()),
            column_mode=ColumnCountMode(self.column_mode_combo.currentData()),
            count=self.column_count_edit.text(), names=self.column_names_edit.toPlainText(),
            delimiter_mode=DelimiterMode(self.delimiter_mode_combo.currentData()),
            delimiter=self.delimiter_edit.text(), calculations=self.calculations.specs,
            rules=self.rules if self.infer_types_combo.currentData() == "rules" else None,
        )

    def _parsing_changed(self, *_):
        output = OutputFormat(self.format_combo.currentData())
        delimited = output is OutputFormat.CSV
        self.form.setRowVisible(self.type_row, output.supports_rules)
        self.infer_types_combo.setItemText(1, tr("units.string") if delimited else tr("units.original"))
        fixed = ColumnCountMode(self.column_mode_combo.currentData()) is ColumnCountMode.FIXED
        character = DelimiterMode(self.delimiter_mode_combo.currentData()) is DelimiterMode.CHARACTER
        for widget in (self.header_combo, self.column_mode_combo, self.delimiter_mode_combo):
            self.form.setRowVisible(widget, delimited)
        for widget in (self.column_count_edit, self.column_names_edit):
            self.form.setRowVisible(widget, delimited and fixed)
        self.form.setRowVisible(self.delimiter_edit, delimited and character)
        self.edit_rules_button.setEnabled(self.infer_types_combo.currentData() == "rules")

    def _edit_rules(self):
        columns = self.calculations.columns or self.preview.preview_table.columns
        if (self.format_combo.currentData() == OutputFormat.CSV
                and self.column_mode_combo.currentData() == ColumnCountMode.FIXED):
            columns = self.column_names_edit.toPlainText().splitlines() or columns
        dialog = RulesDialog(self, self.rules.path, self.rules.min_match_ratio, self.rules.null_on_mismatch,
                             columns=columns, mappings=self.rules.value_mappings)
        if dialog.exec() == CdwDialog.Accepted:
            self.rules.update(dialog.path, dialog.threshold.value() / 100,
                               dialog.mismatch_combo.currentData(), dialog.categories)
            self.rules.value_mappings = dialog.value_mappings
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

    def _calculation_columns(self):
        if (self.format_combo.currentData() == OutputFormat.CSV
                and self.column_mode_combo.currentData() == ColumnCountMode.FIXED):
            self.calculations.columns = tuple(self.column_names_edit.toPlainText().splitlines())
        else:
            self.calculations.columns = ()
