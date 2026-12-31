"""Actual command, environment and parsing configuration; preview never stores data."""

from __future__ import annotations

from dataclasses import replace
from uuid import uuid4

from qtpy.QtCore import QTimer

from cdw.domain.contracts import CdwError, OutputFormat, Preset
from cdw.i18n import tr
from cdw.ui.workspace_editor import WorkspaceEditor
from cdw.ui.design.icons import IconName
from cdw.ui.design.spec import ButtonVariant
from cdw.ui.design.manager import ThemeManager
from cdw.ui.parameters import ParameterDialog
from cdw.ui.preset_inputs import InvalidCommandLine, PresetInputs
from cdw.ui.preset_tabs import CommandTab, ParsingTab
from cdw.ui.preview_controller import PreviewController
from cdw.ui.widgets import CdwButton


class PresetEditor(WorkspaceEditor):
    def __init__(self, service, preset: Preset | None = None, *, theme=None):
        super().__init__(theme=theme or ThemeManager.for_service(service), back=tr("editor.data"),
                         name=tr("ui.preset_dialog.labels.name"), editing=preset is not None)
        self.service = service
        self.original = preset
        self.preview_values = {}
        self.preview_extra = ()
        self.saved_preset = None
        self._preset_id = preset.id if preset else str(uuid4())
        self._preview_controller = PreviewController(service, self)
        self._preview_controller.finished.connect(self._finish_preview)
        self._preview_controller.close_ready.connect(self._close_after_preview)
        self._preview_result = None
        self.setWindowTitle(tr("ui.preset_dialog.labels.edit_title") if preset else tr("ui.pages.sql.text.new"))
        self.name_edit.setObjectName("preset_name")
        if preset:
            self.name_edit.setText(preset.name)
        self._build_tabs(preset)
        self.feedback.hide()
        self.preview_button = CdwButton(tr("collection.preset.preview"), icon=IconName.PLAY,
                                        variant=ButtonVariant.TOOL, theme=self.theme)
        self.preview_button.setObjectName("preview_command")
        self.preview_button.setAccessibleDescription(tr("collection.preset.preview_help"))
        self.preview_button.clicked.connect(self._preview)
        self.actions.addWidget(self.preview_button)
        self.save_button.setObjectName("save_preset")
        self._loaded()

    def _state(self):
        return (super()._state(), self.command_edit.command(),
                self.parsing.encoding_edit.text(), self.parsing.inputs(), self.parsing.rules)

    def _build_tabs(self, preset):
        self.command = CommandTab(preset, theme=self.theme, environments=getattr(self.service, "environments", None))
        self.parsing = ParsingTab(preset, theme=self.theme)
        self.parsing.calculations.environments = self.command.picker.repository
        self.parsing.calculations.inherit = self.command.picker.effective_environment
        self.environment_picker = self.command.picker
        self.command_page = self._add_tab(self.command, tr("collection.preset.command_tab"))
        self.parsing_page = self._add_tab(self.parsing, tr("collection.preset.parsing_tab"))
        self.parsing.conversion_changed.connect(self._refresh_conversion)
        self.preview_panel = self.parsing.preview
        self.preview_panel.preview_table.column_type_selected.connect(self._set_column_type)
        self.preview_panel.preview_table.calculation_selected.connect(self.parsing.calculations.open_column)

        self.command_edit = self.command.command_edit
        self.cwd_edit = self.command.cwd_edit
        self.environment_editor = self.command.environment_editor
        self.format_combo = self.parsing.format_combo
        self.infer_types_combo = self.parsing.infer_types_combo
        self.edit_rules_button = self.parsing.edit_rules_button
        self.preview_table = self.preview_panel.preview_table
        self.preview_status = self.preview_panel.preview_status
        self.preview_format = self.preview_panel.preview_format
        self.preview_views = self.preview_panel.preview_views
        self.raw_output = self.preview_panel.raw_output
        self.stderr_output = self.preview_panel.stderr_output

    def _candidate(self, *, preview=False):
        try:
            inputs = PresetInputs(
                name=self.name_edit.text(), command=self.command_edit.command(), **self.environment_picker.options(),
                encoding=self.parsing.encoding_edit.text(), parsing=self.parsing.inputs(),
            )
            candidate = inputs.build(self._preset_id, preview=preview)
            return replace(candidate, edit_token=self.original.edit_token) if self.original else candidate
        except InvalidCommandLine:
            self.tabs.setCurrentWidget(self.command_page)
            self.command_edit.setFocus()
            raise

    def _save(self):
        try:
            self.saved_preset = self.service.save_preset(self._candidate())
        except (CdwError, ValueError) as error:
            self._show_error(error)
            return
        self.accept()

    def _show_error(self, error):
        details = error.details if isinstance(error, CdwError) else ""
        self.feedback.setText(f"{error}\n{details}".strip())
        self.feedback.show()

    def _refresh_conversion(self):
        if self._preview_result and not self._preview_result.return_code and not self._preview_busy:
            self._preview(previous=self._preview_result)

    def _set_column_type(self, name, kind):
        self.parsing.rules.set_column_type(name, kind)
        self._refresh_conversion()

    @property
    def _preview_busy(self):
        return self._preview_controller.busy

    def _preview(self, *, previous=None):
        if self._preview_busy:
            return
        try:
            candidate = self._candidate(preview=True)
            if candidate.parameters and previous is None:
                dialog = ParameterDialog(candidate, self, values=self.preview_values,
                                         extra_arguments=self.preview_extra)
                try:
                    if not dialog.exec():
                        return
                    self.preview_values = dialog.parameters
                    self.preview_extra = dialog.extra_arguments
                    candidate = dialog.bound
                finally:
                    dialog.deleteLater()
        except (CdwError, ValueError) as error:
            self._show_error(error)
            return
        self.feedback.clear()
        self.feedback.hide()
        if previous is None:
            self._preview_result = None
        self._preview_controller.start(candidate, previous)
        self._set_preview_running(True)
        self.busy_overlay.present(tr("busy.preview") if previous is None else tr("busy.parse"), previous is None or
                                  any(s.mode == "command" for s in candidate.parsing.calculations))
        self.preview_panel.begin(reinterpret=previous is not None)
        self.tabs.setCurrentWidget(self.parsing_page)
        QTimer.singleShot(0, self, lambda: self.parsing_page.ensureWidgetVisible(self.preview_panel))

    def _set_preview_running(self, running):
        if not running:
            self.busy_overlay.finish()
        self.preview_button.setEnabled(not running)
        self.save_button.setEnabled(not running)
        self.parsing.type_row.setEnabled(not running)
        self.parsing.calculations.setEnabled(not running)

    def _cancel_preview(self):
        self._preview_controller.cancel()
        self.busy_overlay.present(tr("busy.cancel"))

    def _finish_preview(self, result, error):
        self._set_preview_running(False)
        if error is not None:
            self._show_error(error)
            self.preview_status.setText(tr("collection.preset.preview_failure"))
            return
        fields = self.parsing.calculations
        fields.sample = dict(zip(result.columns, result.rows[0])) if result.rows and not result.parse_error else {}
        self.preview_table.calculated = tuple(spec.name for spec in fields.specs)
        if not result.parse_error:
            fields.columns = tuple(name for name in result.columns if name not in self.preview_table.calculated)
            fields.has_preview = True
            fields.types = dict(zip(result.columns, result.types))
            fields.types.update(result.hidden_types)
        self.preview_panel.display(result, self.parsing.rules.column_types, reinterpret=self._preview_result is not None)
        self._preview_result = result
        if result.total_rows > len(result.rows):
            self.feedback.setText(tr("collection.preset.preview_capped").format(rows=result.total_rows, shown=len(result.rows)))
            self.feedback.show()

    def _close_after_preview(self):
        self._set_preview_running(False)
        super().reject()

    def reject(self):
        if self._preview_controller.defer_close():
            self.busy_overlay.present(tr("busy.cancel"))
            self.preview_status.setText(tr("collection.preset.preview_close_wait"))
            return
        super().reject()
