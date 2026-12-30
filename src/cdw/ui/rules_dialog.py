"""Edit preset conversion settings without changing the packaged rules."""

from importlib.resources import files
import json
from pathlib import Path

from qtpy.QtCore import QIODevice, QSaveFile

from cdw.domain.unit_rules import UnitRules
from cdw.i18n import tr
from cdw.ui.design.icons import IconName
from cdw.ui.design.spec import DialogSize, LayoutRole, TextRole
from cdw.ui.context_menu import bind_rows
from cdw.ui.row_editor import RowActions
from cdw.ui.workspace_toolbar import AttachedToolbar
from cdw.ui.value_mappings import ValueMappingTable
from cdw.ui.widgets import (
    CdwComboBox, CdwDialog, CdwDialogButtonBox, CdwFieldButton, CdwPathEdit,
    CdwDoubleSpinBox, CdwFileDialog, CdwFormLayout, CdwHBoxLayout, CdwLabel,
    CdwPlainTextEdit, CdwVBoxLayout, CdwWidget,
)

DEFAULT_RULES = files("cdw").joinpath("assets/units.json")


class RulesDialog(CdwDialog):
    DIALOG_SIZE = DialogSize.LARGE

    def __init__(self, parent, path, ratio, null_on_mismatch, *, columns=(), mappings=()):
        super().__init__(parent, theme=parent.theme)
        self.setWindowTitle(tr("units.edit_rules"))
        layout = CdwVBoxLayout(self, role=LayoutRole.DIALOG, theme=self.theme)
        self.form = CdwFormLayout(theme=self.theme)
        sections = CdwVBoxLayout(role=LayoutRole.SECTIONS, theme=self.theme)
        layout.addLayout(sections, 1)
        sections.addLayout(self.form)
        source = CdwWidget(theme=self.theme)
        row = CdwHBoxLayout(source, role=LayoutRole.ROW, theme=self.theme)
        self.source_combo = CdwComboBox(theme=self.theme)
        self.source_combo.addItem(tr("units.default"), False)
        self.source_combo.addItem(tr("units.json"), True)
        self.source_combo.setCurrentIndex(int(bool(path)))
        row.addWidget(self.source_combo, 1)
        self.edit_button = CdwFieldButton(tr("common.edit"), icon=IconName.EDIT, theme=self.theme)
        self.edit_button.clicked.connect(self._edit_json)
        row.addWidget(self.edit_button)
        self.form.addRow(tr("units.rules"), source)
        self.rules_path_edit = CdwPathEdit(path or "", caption=tr("units.rules"), file_filter=tr("units.filter"),
                                           action_text=tr("ui.preset_dialog.labels.browse"), theme=self.theme)
        self.rules_path_edit.setObjectName("unit_rules_path")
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
        mappings_editor = CdwVBoxLayout(role=LayoutRole.FLUSH, theme=self.theme)
        sections.addLayout(mappings_editor, 1)
        self.toolbar = AttachedToolbar(tr("units.value_mappings"), theme=self.theme)
        mappings_editor.addWidget(self.toolbar)
        table = self.mapping_table = ValueMappingTable(columns, mappings, theme=self.theme)
        mappings_editor.addWidget(table)
        tools = self.row_actions = RowActions(self.toolbar.row, theme=self.theme, add=table.add_rule,
                                             remove=table.remove_current, move=table.move_current)
        self.toolbar.row.addStretch()
        self.add_mapping = tools.add
        table.currentCellChanged.connect(self._sync_mapping)
        table.model().rowsRemoved.connect(self._sync_mapping)
        table.model().rowsMoved.connect(self._sync_mapping)
        bind_rows(table, lambda row: [tools.add, tools.up, tools.down, None, tools.remove]
                  if row >= 0 else [tools.add])
        self._sync_mapping()
        self.feedback = CdwLabel(role=TextRole.ERROR, theme=self.theme)
        self.rules_path_edit.path_selected.connect(self.feedback.hide)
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

    def _sync_mapping(self):
        self.row_actions.sync(self.mapping_table.currentRow(), self.mapping_table.rowCount())

    def _source_changed(self):
        custom = self.source_combo.currentData()
        hidden, shown = (self.threshold, self.rules_path_edit) if custom else (self.rules_path_edit, self.threshold)
        self.form.setRowVisible(hidden, False)
        self.form.setRowVisible(shown, True)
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
    DIALOG_SIZE = DialogSize.LARGE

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
