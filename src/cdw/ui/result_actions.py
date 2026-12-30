"""Dialogs for choosing how the active result table is used."""

from cdw.i18n import tr

import re
from pathlib import Path

from qtpy.QtWidgets import QSizePolicy

from cdw.domain.contracts import TABLE_NAME_PATTERN
from cdw.domain.workspace import DEFAULT_EXPORT_DELIMITER, ExportFormat, validate_delimiter
from cdw.ui.design.icons import IconName
from cdw.ui.design.spec import DialogSize, LayoutRole, TextRole
from cdw.ui.option_form import OptionButtons, OptionForm
from cdw.ui.widgets import (
    CdwComboBox, CdwDialog, CdwDialogButtonBox, CdwDivider, CdwPathEdit,
    CdwFormLayout, CdwLabel, CdwLineEdit, CdwMessageBox, CdwDialogScrollArea, CdwVBoxLayout, CdwWidget,
)

FILENAME_UNSAFE = re.compile(r"[^a-zA-Z0-9_]+")
DEFAULT_RESULT_NAME = "query_result"
TEXT = {
    "export_title": tr('ui.result_actions.text.export_title'), "file": tr('ui.result_actions.text.file'), "choose": tr('ui.result_actions.text.choose'),
    "delimiter": tr('ui.preset_dialog.labels.delimiter'), "export": tr('ui.result_actions.text.export'), "cancel": tr('common.cancel'),
    "delimiter_help": tr('ui.result_actions.text.delimiter_help'),
    "scope": tr('ui.result_actions.text.scope'),
    "path_required": tr('ui.result_actions.text.path_required'),
    "path_invalid": tr('ui.result_actions.text.path_invalid'),
    "replace_title": tr('ui.result_actions.text.replace_title'), "replace_body": tr('ui.result_actions.text.replace_body'),
    "task_title": tr('ui.result_actions.text.task_title'), "task": tr('pages.tasks.title'), "run": tr('ui.result_actions.text.run'),
    "task_help": tr('ui.result_actions.text.task_help'),
}


def suggested_name(title):
    name = FILENAME_UNSAFE.sub("_", title).strip("_").lower()
    if not TABLE_NAME_PATTERN.fullmatch(name):
        name = DEFAULT_RESULT_NAME
    return name


class ResultActionDialog(CdwDialog):
    def __init__(self, title, parent=None, *, theme=None, compact_form=False, dialog_size=None, first_section=None):
        super().__init__(parent, theme=theme, dialog_size=dialog_size)
        self.setWindowTitle(title)
        self.content = CdwVBoxLayout(self, role=LayoutRole.DIALOG, theme=self.theme)
        if first_section:
            self.form = OptionForm(theme=self.theme)
            self.form.add_section(first_section)
        else:
            self.form = CdwFormLayout(role=LayoutRole.FORM, theme=self.theme)
        body = CdwWidget(theme=self.theme)
        body.setLayout(self.form)
        self.form_scroll = CdwDialogScrollArea(theme=self.theme)
        self.form_scroll.setWidget(body)
        if compact_form:
            # Keep the source fields above the argument list. Only scroll these
            # fields if the fixed controls alone would exceed the screen limit.
            self.form_scroll.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Maximum)
        self.content.addWidget(self.form_scroll, 0 if compact_form else 1)
        self.feedback = CdwLabel(role=TextRole.ERROR, theme=self.theme)
        self.feedback.setWordWrap(True)

    def add_help(self, text):
        label = CdwLabel(text, role=TextRole.MUTED, theme=self.theme)
        label.setWordWrap(True)
        self.content.addWidget(label)

    def finish(self, action, callback, *, icon=IconName.CHECK):
        self.content.addWidget(self.feedback)
        self.content.addStretch()
        if isinstance(self.form, OptionForm):
            self.feedback.hide()
            self.content.addWidget(CdwDivider(theme=self.theme, inset=False))
            buttons = OptionButtons(self, TEXT["cancel"], theme=self.theme)
        else:
            buttons = CdwDialogButtonBox(theme=self.theme)
        self.submit_button = buttons.add_action(action, CdwDialogButtonBox.AcceptRole, icon=icon, primary=True)
        if not isinstance(buttons, OptionButtons):
            buttons.add_action(TEXT["cancel"], CdwDialogButtonBox.RejectRole, icon=IconName.CLOSE)
        buttons.accepted.connect(callback)
        buttons.rejected.connect(self.reject)
        self.content.addWidget(buttons)
        return buttons


class ExportResultDialog(ResultActionDialog):

    EXPORT_FILTERS = {
        ExportFormat.CSV: "CSV (*.csv)", ExportFormat.JSON: "JSON (*.json)",
        ExportFormat.DUCKDB: "DuckDB (*.duckdb)",
    }
    EXPORT_EXTENSIONS = {ExportFormat.CSV: ".csv", ExportFormat.JSON: ".json", ExportFormat.DUCKDB: ".duckdb"}

    def __init__(self, format, title, directory, parent=None, *, theme=None):
        super().__init__(TEXT["export_title"], parent, theme=theme)
        self.format = ExportFormat(format)
        filename = suggested_name(title) + self.EXPORT_EXTENSIONS[self.format]
        self.path_edit = CdwPathEdit(str(Path(directory) / filename), kind="save", caption=TEXT["export_title"],
                                     file_filter=self.EXPORT_FILTERS[self.format], action_text=TEXT["choose"],
                                     theme=self.theme)
        self.form.addRow(TEXT["file"], self.path_edit)
        self.delimiter_edit = CdwLineEdit(DEFAULT_EXPORT_DELIMITER, self, theme=self.theme)
        self.delimiter_edit.setAccessibleDescription(TEXT["delimiter_help"])
        if self.format is ExportFormat.CSV:
            self.form.addRow(TEXT["delimiter"], self.delimiter_edit)
        else:
            self.delimiter_edit.hide()
        self.add_help(TEXT["scope"])
        self.path = None
        self.delimiter = DEFAULT_EXPORT_DELIMITER
        self.finish(TEXT["export"], self._accept)

    def _accept(self):
        raw = self.path_edit.text().strip()
        if not raw:
            self.feedback.setText(TEXT["path_required"])
            return
        delimiter = self.delimiter_edit.text()
        delimiter = "\t" if delimiter == r"\t" else delimiter
        if self.format is ExportFormat.CSV:
            try:
                validate_delimiter(delimiter)
            except ValueError as exc:
                self.feedback.setText(str(exc))
                return
        try:
            path = Path(raw).expanduser().resolve()
            if not path.suffix:
                path = path.with_suffix(ExportResultDialog.EXPORT_EXTENSIONS[self.format])
        except (ValueError, OSError, RuntimeError) as exc:
            self.feedback.setText(TEXT["path_invalid"].format(details=exc))
            return
        if path.exists() and CdwMessageBox.question(self, TEXT["replace_title"], TEXT["replace_body"].format(path=path)) != CdwMessageBox.Yes:
            return
        self.path, self.delimiter = path, delimiter
        self.accept()


class ChooseTaskDialog(ResultActionDialog):
    DIALOG_SIZE = DialogSize.SMALL

    def __init__(self, tasks, parent=None, *, theme=None):
        super().__init__(TEXT["task_title"], parent, theme=theme)
        self.task_combo = CdwComboBox(theme=self.theme)
        for key, name, _ in tasks:
            self.task_combo.addItem(name, key)
        self.form.addRow(TEXT["task"], self.task_combo)
        self.add_help(TEXT["task_help"])
        self.finish(TEXT["run"], self.accept)

    @property
    def task_id(self):
        return self.task_combo.currentData()
