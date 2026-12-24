"""Edit preset conversion settings without changing the packaged rules."""

from importlib.resources import files
import json
from pathlib import Path

from qtpy.QtCore import QIODevice, QSaveFile

from cdw.domain.unit_rules import UnitRules
from cdw.i18n import tr
from cdw.ui.design.icons import IconName
from cdw.ui.design.spec import LayoutRole, TextRole
from cdw.ui.row_editor import RowEditor
from cdw.ui.value_mappings import ValueMappingTable
from cdw.ui.widgets import (
    CdwActionLineEdit, CdwComboBox, CdwDialog, CdwDialogButtonBox, CdwIconButton,
    CdwDoubleSpinBox, CdwFileDialog, CdwFormLayout, CdwHBoxLayout, CdwLabel,
    CdwPlainTextEdit, CdwVBoxLayout, CdwWidget,
)

DEFAULT_RULES = files("cdw").joinpath("assets/units.json")


class RulesDialog(CdwDialog):
    def __init__(self, parent, path, ratio, null_on_mismatch, *, columns=(), mappings=()):
        super().__init__(parent, theme=parent.theme)
        self.setWindowTitle(tr("units.edit_rules"))
        layout = CdwVBoxLayout(self, role=LayoutRole.DIALOG, theme=self.theme)
        self.form = CdwFormLayout(theme=self.theme)
        layout.addLayout(self.form)
        source = CdwWidget(theme=self.theme)
        row = CdwHBoxLayout(source, role=LayoutRole.ROW, theme=self.theme)
        self.source_combo = CdwComboBox(theme=self.theme)
        self.source_combo.addItem(tr("units.default"), False)
        self.source_combo.addItem(tr("units.json"), True)
        self.source_combo.setCurrentIndex(int(bool(path)))
        row.addWidget(self.source_combo, 1)
        self.edit_button = CdwIconButton(tr("common.edit"), icon=IconName.EDIT, theme=self.theme)
        self.edit_button.clicked.connect(self._edit_json)
        row.addWidget(self.edit_button)
        self.form.addRow(tr("units.rules"), source)
        self.rules_path_edit = CdwActionLineEdit(path or "", action_text=tr("ui.preset_dialog.labels.browse"),
                                                 action_icon=IconName.FOLDER, theme=self.theme)
        self.rules_path_edit.setObjectName("unit_rules_path")
        self.rules_path_edit.action_button.clicked.connect(self._browse)
        self.form.addRow(tr("units.json"), self.rules_path_edit)
        self.threshold = CdwDoubleSpinBox(theme=self.theme)
        self.threshold.setObjectName("unit_min_match_ratio")
        self.threshold.setDecimals(0)
        self.threshold.setRange(0, 100)
        self.threshold.setSuffix(" %")
        self.threshold.setValue(90 if ratio is None else ratio * 100)
        self.form.addRow(tr("units.threshold"), self.threshold)
        self.mismatch_combo = CdwComboBox(theme=self.theme)
        self.mismatch_combo.addItem(tr("units.keep"), False)
        self.mismatch_combo.addItem(tr("units.null"), True)
        self.mismatch_combo.setCurrentIndex(int(null_on_mismatch))
        self.form.addRow(tr("units.mismatch"), self.mismatch_combo)
        layout.addWidget(CdwLabel(tr("units.value_mappings"), role=TextRole.SECTION_HEADING, theme=self.theme))
        mappings_editor = RowEditor(theme=self.theme)
        self.mapping_table = ValueMappingTable(columns, mappings, theme=self.theme)
        mappings_editor.entries.addWidget(self.mapping_table)
        self.add_mapping = mappings_editor.add_button
        self.add_mapping.clicked.connect(lambda: self.mapping_table.add_rule())
        layout.addWidget(mappings_editor, 1)
        self.feedback = CdwLabel(role=TextRole.ERROR, theme=self.theme)
        self.feedback.setWordWrap(True)
        layout.addWidget(self.feedback)
        buttons = CdwDialogButtonBox(theme=self.theme)
        self.apply_button = buttons.add_action(tr("units.apply"), CdwDialogButtonBox.AcceptRole, primary=True)
        buttons.add_action(tr("common.cancel"), CdwDialogButtonBox.RejectRole)
        buttons.accepted.connect(self._apply)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.source_combo.currentIndexChanged.connect(self._source_changed)
        self._source_changed()
        style = self.theme.current
        row_height = max(self.threshold.sizeHint().height(), style.metric("table_row")) + style.metric("border")
        height = self.sizeHint().height() + max(0, 4 - self.mapping_table.rowCount()) * row_height
        maximum = min(style.metric("dialog_height"), self.screen().availableGeometry().height())
        self.resize(style.metric("rules_dialog_width"), min(height, maximum))

    def _source_changed(self):
        custom = self.source_combo.currentData()
        hidden, shown = (self.threshold, self.rules_path_edit) if custom else (self.rules_path_edit, self.threshold)
        self.form.setRowVisible(hidden, False)
        self.form.setRowVisible(shown, True)
        self.feedback.hide()

    def _browse(self):
        path, _ = CdwFileDialog.getOpenFileName(self, tr("units.rules"), self.rules_path_edit.text(), tr("units.filter"))
        if path:
            self.rules_path_edit.setText(path)
            self.feedback.hide()

    @property
    def path(self):
        return self.rules_path_edit.text().strip() if self.source_combo.currentData() else None

    def _read(self):
        path = self.path
        if path is not None and not Path(path).is_absolute():
            raise ValueError(tr("units.path"))
        if path:
            return Path(path).read_text(encoding="utf-8-sig")
        text = DEFAULT_RULES.read_text(encoding="utf-8-sig")
        rules = json.loads(text)
        ratio = self.threshold.value() / 100
        if rules.get("min_match_ratio") != ratio:
            rules["min_match_ratio"] = ratio
            return json.dumps(rules, ensure_ascii=False, indent=2)
        return text

    def _apply(self):
        try:
            self.categories = UnitRules.from_json(self._read()).typical
            self.value_mappings = self.mapping_table.rules()
        except (OSError, ValueError, RecursionError) as error:
            self.feedback.setText(str(error))
            self.feedback.show()
            return
        self.accept()

    def _edit_json(self):
        try:
            text = self._read()
        except (OSError, ValueError) as error:
            self.feedback.setText(str(error))
            self.feedback.show()
            return
        editor = RulesJsonDialog(self, text)
        if editor.exec() == CdwDialog.Accepted:
            self.rules_path_edit.setText(editor.path)
            self.source_combo.setCurrentIndex(1)
            self.feedback.hide()
        editor.deleteLater()


class RulesJsonDialog(CdwDialog):
    def __init__(self, parent, text):
        super().__init__(parent, theme=parent.theme)
        self.setWindowTitle(tr("units.edit_json"))
        layout = CdwVBoxLayout(self, role=LayoutRole.DIALOG, theme=self.theme)
        self.editor = CdwPlainTextEdit(code=True, theme=self.theme)
        self.editor.setPlainText(text)
        layout.addWidget(self.editor, 1)
        self.feedback = CdwLabel(role=TextRole.ERROR, theme=self.theme)
        self.feedback.setWordWrap(True)
        self.feedback.hide()
        layout.addWidget(self.feedback)
        buttons = CdwDialogButtonBox(theme=self.theme)
        buttons.add_action(tr("units.save_as"), CdwDialogButtonBox.AcceptRole, primary=True)
        buttons.add_action(tr("common.cancel"), CdwDialogButtonBox.RejectRole)
        buttons.accepted.connect(self._save_as)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _save_as(self):
        text = self.editor.toPlainText()
        try:
            UnitRules.from_json(text)
            path, _ = CdwFileDialog.getSaveFileName(self, tr("units.save_as"), "units.json", tr("units.filter"))
            if not path:
                return
            if Path(path).resolve() == Path(str(DEFAULT_RULES)).resolve():
                raise ValueError(tr("units.readonly"))
            target = QSaveFile(path)
            data = text.encode("utf-8")
            if not target.open(QIODevice.WriteOnly) or target.write(data) != len(data) or not target.commit():
                raise OSError(target.errorString())
        except (OSError, ValueError, RecursionError) as error:
            self.feedback.setText(str(error))
            self.feedback.show()
            return
        self.path = path
        self.accept()
