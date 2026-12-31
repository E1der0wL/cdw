"""Independent task data and action editors."""

from __future__ import annotations

from dataclasses import replace
from uuid import uuid4

from qtpy.QtCore import Qt

from cdw.application.tasks import TaskService
from cdw.domain.contracts import CdwError, WriteMode
from cdw.ui.workspace_editor import WorkspaceEditor
from cdw.ui.background import LatestRequest
from cdw.ui.database_dialogs import CollectionDestination
from cdw.ui.plan.editor import PlanEditor
from cdw.domain.tasks import TaskDefinition, TaskInputFormat
from cdw.domain.workspace import DEFAULT_EXPORT_DELIMITER
from cdw.i18n import tr
from cdw.ui.execution_environments import EnvironmentPicker
from cdw.ui.command_editor import CommandFields, EnvironmentEditor
from cdw.ui.preset_inputs import TAB_LITERAL
from cdw.ui.design.spec import LayoutRole
from cdw.ui.widgets import CdwComboBox, CdwFormLayout, CdwLabel, CdwLineEdit, CdwMessageBox, CdwVBoxLayout, CdwWidget


class TaskEditor(WorkspaceEditor):
    INPUT_LABELS = {
        TaskInputFormat.DUCKDB: "DuckDB", TaskInputFormat.CSV: "CSV",
        TaskInputFormat.JSON: "JSON", TaskInputFormat.CDW_JSON: "CDW JSON",
        TaskInputFormat.HTML: "HTML", TaskInputFormat.TXT: "TXT",
        TaskInputFormat.NONE: tr("tasks.input.none_short"),
    }
    TEXT = {
        "title": tr("ui.pages.tasks.text.new"), "edit_title": tr("ui.task_dialog.text.edit_title"),
        "name": tr("ui.task_dialog.text.name"),
        "input_mode": tr("tasks.dialog.input_mode"), "delimiter": tr("ui.preset_dialog.labels.delimiter"),
        "error": tr("ui.task_dialog.text.error"),
    }

    def __init__(self, service: TaskService, task: TaskDefinition | None = None, *, theme=None, create_schema=None, initial_plan=None):
        super().__init__(theme=theme, back=tr("editor.tasks"), name=self.TEXT["name"], editing=task is not None)
        self.service = service
        self.saving = LatestRequest(self)
        self.saving.completed.connect(self._saved)
        self.original = task
        self.saved_task: TaskDefinition | None = None
        self.setWindowTitle(self.TEXT["edit_title"] if task else self.TEXT["title"])
        self.name_edit.setObjectName("task_name")
        plan = task.plan if task else initial_plan
        self._preview_on_open = plan is not None
        self.data_editor = PlanEditor(service, plan, self.theme)
        self._add_tab(self.data_editor, tr("plan.data"))
        self.finished.connect(lambda *_: self.data_editor.dispose())
        action = CdwWidget(theme=self.theme)
        action_layout = CdwVBoxLayout(action, role=LayoutRole.SECTION, theme=self.theme)
        self.output_label = CdwLabel(theme=self.theme)
        self.output_label.setWordWrap(True)
        self.output_label.setTextFormat(Qt.PlainText)
        self.output_label.hide()
        action_layout.addWidget(self.output_label)
        self.action_combo = CdwComboBox(theme=self.theme)
        self.action_combo.addItem(tr("plan.program"), "program")
        self.action_combo.addItem(tr("plan.collection"), "file")
        action_layout.addWidget(self.action_combo)
        self.file_page = CdwWidget(theme=self.theme)
        file_form = CdwFormLayout(self.file_page, theme=self.theme)
        target = plan.destination if plan else None
        self.destination = CollectionDestination(file_form, self, service, target, create_schema=create_schema, task=True)
        if target or initial_plan:
            self.action_combo.setCurrentIndex(1)
        action_layout.addWidget(self.file_page)
        self.program_page = CdwWidget(theme=self.theme)
        action_layout.addWidget(self.program_page)
        program = CdwVBoxLayout(self.program_page, role=LayoutRole.SECTIONS, theme=self.theme)
        self._add_tab(action, tr("plan.action"))

        self.environment_editor = EnvironmentEditor(theme=self.theme, reserve_cdw=True)
        inputs = self.input_form = CdwFormLayout(theme=self.theme)
        program.addLayout(inputs)
        self.command_editor = CommandFields(inputs, self.theme)
        self.command_edit = self.command_editor.command_edit
        self.cwd_edit = self.command_editor.cwd_edit
        self.environment_picker = EnvironmentPicker.attach(getattr(service, "environments", None), inputs, program,
                                                           self.cwd_edit, self.environment_editor)
        self.format_combo = CdwComboBox(theme=self.theme)
        self.format_combo.setObjectName("task_input_mode")
        for value, label in self.INPUT_LABELS.items():
            self.format_combo.addItem(label, value)
        self.delimiter_edit = CdwLineEdit(DEFAULT_EXPORT_DELIMITER, theme=self.theme)
        self.delimiter_edit.setObjectName("task_csv_delimiter")
        inputs.addRow(self.TEXT["input_mode"], self.format_combo)
        inputs.addRow(self.TEXT["delimiter"], self.delimiter_edit)
        self.action_combo.currentIndexChanged.connect(self._action_changed)
        self.tabs.currentChanged.connect(self._tab_changed)
        self._action_changed()
        self.format_combo.currentIndexChanged.connect(self._format_changed)

        self.save_button.setObjectName("save_task")
        self._close_after_preview = False
        self.data_editor.busyChanged.connect(self._preview_busy_changed)
        if task is not None:
            self._load(task)
        self._format_changed()
        self.feedback.hide()
        self._loaded()

    def _state(self):
        data = self.data_editor
        return (super()._state(), self.command_edit.text(), self.format_combo.currentData(),
                self.delimiter_edit.text(), self.action_combo.currentData(), self.destination.state(),
                data.sources, data.steps, data.has_unapplied_changes)

    def showEvent(self, event):
        super().showEvent(event)
        if self._preview_on_open:
            self._preview_on_open = False
            self.data_editor.run_preview(refresh=True, final_only=True)

    def _preview_busy_changed(self, running):
        self.save_button.setDisabled(running)
        if running:
            if self.feedback.text() == tr("plan.validate_first"):
                self.feedback.clear()
                self.feedback.hide()
            self.busy_overlay.present(tr("plan.loading"), cancellable=True)
        else:
            self.busy_overlay.finish()
            if self._close_after_preview:
                super().reject()

    def _cancel_preview(self):
        self.data_editor.cancel_preview()
        self.busy_overlay.present(tr("busy.cancel"))

    def confirm_discard(self):
        return not self.saving.busy and super().confirm_discard()

    def reject(self):
        if self.saving.busy:
            return
        if self.data_editor.preview_busy:
            self._close_after_preview = True
            self._cancel_preview()
            return
        super().reject()

    def _action_changed(self):
        file = self.action_combo.currentData() == "file"
        self.file_page.setVisible(file)
        self.program_page.setVisible(not file)

    def _tab_changed(self, index):
        if index != 1:
            return
        columns = self.data_editor.output_columns()
        self.output_label.setVisible(bool(self.data_editor.sources))
        self.output_label.setText(tr("plan.output_summary").format(name=self.data_editor.output_name,
                                                                  rows=self.data_editor.output_rows, count=len(columns))
                                  if columns else tr("plan.validate_first"))
        if self.data_editor.sources and self.format_combo.currentData() == TaskInputFormat.NONE:
            self.format_combo.setCurrentIndex(self.format_combo.findData(TaskInputFormat.DUCKDB))

    def _load(self, task):
        self.name_edit.setText(task.name)
        if task.plan and task.plan.destination:
            return
        self.command_editor.load(task.command)
        self.environment_picker.load(task)
        self.format_combo.setCurrentIndex(self.format_combo.findData(task.input_format))
        self.delimiter_edit.setText(TAB_LITERAL if task.csv_delimiter == "\t" else task.csv_delimiter)

    def _format_changed(self):
        csv = self.format_combo.currentData() == TaskInputFormat.CSV
        self.input_form.setRowVisible(self.delimiter_edit, csv)
        self.delimiter_edit.setEnabled(csv)

    def _external_task(self, identifier):
        argv = self.command_editor.argv()
        fmt = TaskInputFormat(self.format_combo.currentData())
        delimiter = self.delimiter_edit.text() if fmt == TaskInputFormat.CSV else DEFAULT_EXPORT_DELIMITER
        return TaskDefinition(
            id=identifier, name=self.name_edit.text(), executable=argv[0], arguments=argv[1:],
            **self.environment_picker.options(),
            input_format=fmt, csv_delimiter="\t" if delimiter == TAB_LITERAL else delimiter,
            plan=self.data_editor.plan(),
        )

    def _save(self):
        if self.saving.busy:
            return
        if self.data_editor.preview_busy or not self.data_editor.validated:
            self.tabs.setCurrentIndex(0)
            self.feedback.show()
            self.feedback.setText(tr("plan.validate_first"))
            return
        if self.data_editor.has_unapplied_changes and CdwMessageBox.question(
                self, CdwMessageBox.Action.SAVE_STEPS, tr("plan.unapplied")) != CdwMessageBox.Yes:
            self.tabs.setCurrentIndex(0)
            self.data_editor.sql.setFocus()
            return
        try:
            revision = None
            identifier = self.original.id if self.original else str(uuid4())
            if self.action_combo.currentData() == "file":
                target, schema = self.destination.values()
                revision = schema.revision
                plan = self.data_editor.plan(target)
                if not plan:
                    raise ValueError(tr("plan.source_missing"))
                schema.validate_input(self.data_editor.output_columns())
                task = TaskDefinition(identifier, self.name_edit.text(), "", (), None, {}, TaskInputFormat.NONE,
                                      DEFAULT_EXPORT_DELIMITER, plan=plan)
                previous = self.original.plan.destination if self.original and self.original.plan else None
                if target.mode == WriteMode.REPLACE and target != previous:
                    prompt = (tr("plan.confirm_replace") if target.replace_empty else tr("plan.confirm_protected")).format(
                        path=target.path, name=target.table)
                    if CdwMessageBox.question(self, CdwMessageBox.Action.SAVE_TASK, prompt) != CdwMessageBox.Yes:
                        return
            else:
                task = self._external_task(identifier)
            if self.original:
                task = replace(task, edit_token=self.original.edit_token)
            if task.plan:
                service = self.service
                self.data_editor.inspect_timer.stop()
                self.save_button.setEnabled(False)
                self.busy_overlay.present(tr("schema.saving"))
                self.saving.start(lambda: service.save_task(task, revision=revision))
                return
            self.saved_task = self.service.save_task(task)
        except (CdwError, ValueError) as exc:
            details = f"{exc}\n{exc.details}" if isinstance(exc, CdwError) else str(exc)
            self.feedback.show()
            self.feedback.setText(self.TEXT["error"].format(details=details.strip()))
            return
        self.accept()

    def _saved(self, result, error):
        self.busy_overlay.finish()
        self.save_button.setEnabled(True)
        if error:
            self.feedback.setText(self.TEXT["error"].format(details=getattr(error, "details", "") or str(error)))
            self.feedback.show()
            return
        self.saved_task = result
        self.accept()
