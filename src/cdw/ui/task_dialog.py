"""Independent task data and action editors."""

from __future__ import annotations

from uuid import uuid4

from cdw.application.tasks import TaskService
from cdw.domain.contracts import CdwError, CommandMode, WriteMode
from cdw.ui.busy_overlay import BusyOverlay
from cdw.ui.database_dialogs import CollectionDestination
from cdw.ui.plan_editor import PlanEditor
from cdw.domain.tasks import TaskDefinition, TaskInputFormat
from cdw.domain.workspace import DEFAULT_EXPORT_DELIMITER
from cdw.i18n import tr
from cdw.ui.command_editor import CommandFields, EnvironmentEditor
from cdw.ui.preset_inputs import TAB_LITERAL
from cdw.ui.design.icons import IconName
from cdw.ui.design.spec import LayoutRole, TextRole
from cdw.ui.widgets import (
    CdwComboBox, CdwDialog, CdwDialogButtonBox, CdwFormLayout, CdwLabel,
    CdwLineEdit, CdwMessageBox, CdwScrollArea, CdwTabWidget, CdwVBoxLayout, CdwWidget,
)


class TaskDialog(CdwDialog):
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
        "save": tr("ui.preset_dialog.labels.save"), "update": tr("ui.preset_dialog.labels.update"),
        "cancel": tr("common.cancel"), "error": tr("ui.task_dialog.text.error"),
    }

    def __init__(self, service: TaskService, task: TaskDefinition | None = None, parent=None, *, theme=None):
        super().__init__(parent, theme=theme or getattr(parent, "theme", None))
        self.service = service
        self.original = task
        self.saved_task: TaskDefinition | None = None
        self.setWindowTitle(self.TEXT["edit_title"] if task else self.TEXT["title"])
        layout = CdwVBoxLayout(self, role=LayoutRole.DIALOG, theme=self.theme)
        name = CdwFormLayout(role=LayoutRole.FORM, theme=self.theme)
        self.name_edit = CdwLineEdit(theme=self.theme)
        self.name_edit.setObjectName("task_name")
        name.addRow(self.TEXT["name"], self.name_edit)
        layout.addLayout(name)
        self.tabs = CdwTabWidget(theme=self.theme)
        layout.addWidget(self.tabs, 1)
        self.resize(self.theme.current.metric("window_width"), self.theme.current.metric("window_height"))
        plan = task.plan if task else None
        self._preview_on_open = plan is not None
        self.data_editor = PlanEditor(service, plan, self.theme)
        self.tabs.addTab(self.data_editor, tr("plan.data"))
        self.finished.connect(lambda *_: self.data_editor.dispose())
        action = CdwWidget(theme=self.theme)
        action_layout = CdwVBoxLayout(action, role=LayoutRole.SECTION, theme=self.theme)
        self.action_combo = CdwComboBox(theme=self.theme)
        self.action_combo.addItem(tr("plan.program"), "program")
        self.action_combo.addItem(tr("plan.collection"), "file")
        action_layout.addWidget(self.action_combo)
        self.file_page = CdwWidget(theme=self.theme)
        file_form = CdwFormLayout(self.file_page, theme=self.theme)
        target = plan.destination if plan else None
        self.feedback = CdwLabel(role=TextRole.ERROR, theme=self.theme)
        self.destination = CollectionDestination(file_form, self, service, target)
        if target:
            self.action_combo.setCurrentIndex(1)
        action_layout.addWidget(self.file_page)
        self.program_page = CdwWidget(theme=self.theme)
        action_layout.addWidget(self.program_page)
        program = CdwVBoxLayout(self.program_page, role=LayoutRole.FLUSH, theme=self.theme)
        self._add_tab(action, tr("plan.action"))

        self.environment_editor = EnvironmentEditor(theme=self.theme, reserve_cdw=True)
        inputs = self.input_form = CdwFormLayout(theme=self.theme)
        program.addLayout(inputs)
        self.command_editor = CommandFields(inputs, self.theme)
        self.command_edit = self.command_editor.command_edit
        self.cwd_edit = self.command_editor.cwd_edit
        self.format_combo = CdwComboBox(theme=self.theme)
        self.format_combo.setObjectName("task_input_mode")
        for value, label in self.INPUT_LABELS.items():
            self.format_combo.addItem(label, value)
        self.delimiter_edit = CdwLineEdit(DEFAULT_EXPORT_DELIMITER, theme=self.theme)
        self.delimiter_edit.setObjectName("task_csv_delimiter")
        inputs.addRow(self.TEXT["input_mode"], self.format_combo)
        inputs.addRow(self.TEXT["delimiter"], self.delimiter_edit)
        program.addWidget(self.environment_editor, 1)
        self.action_combo.currentIndexChanged.connect(self._action_changed)
        self.tabs.currentChanged.connect(self._tab_changed)
        self._action_changed()
        self.format_combo.currentIndexChanged.connect(self._format_changed)

        self.feedback.setWordWrap(True)
        layout.addWidget(self.feedback)
        buttons = CdwDialogButtonBox(theme=self.theme)
        self.save_button = buttons.add_action(self.TEXT["update"] if task else self.TEXT["save"],
                                             CdwDialogButtonBox.AcceptRole, icon=IconName.CHECK, primary=True)
        self.save_button.setObjectName("save_task")
        self._close_after_preview = False
        self.busy_overlay = BusyOverlay(self)
        self.busy_overlay.cancel_requested.connect(self._cancel_preview)
        self.data_editor.busyChanged.connect(self._preview_busy_changed)
        buttons.add_action(self.TEXT["cancel"], CdwDialogButtonBox.RejectRole, icon=IconName.CLOSE)
        buttons.accepted.connect(self._save)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        if task is not None:
            self._load(task)
        self._format_changed()

    def showEvent(self, event):
        super().showEvent(event)
        if self._preview_on_open:
            self._preview_on_open = False
            self.data_editor.run_preview(refresh=True)

    def _preview_busy_changed(self, running):
        self.save_button.setDisabled(running)
        if running:
            if self.feedback.text() == tr("plan.validate_first"):
                self.feedback.clear()
            self.busy_overlay.present(tr("plan.loading"), cancellable=True)
        else:
            self.busy_overlay.finish()
            if self._close_after_preview:
                super().reject()

    def _cancel_preview(self):
        self.data_editor.cancel_preview()
        self.busy_overlay.present(tr("busy.cancel"))

    def reject(self):
        if self.data_editor.preview_busy:
            self._close_after_preview = True
            self._cancel_preview()
            return
        super().reject()

    def closeEvent(self, event):
        if self.data_editor.preview_busy:
            self.reject()
            event.ignore()
        else:
            super().closeEvent(event)

    def _action_changed(self):
        file = self.action_combo.currentData() == "file"
        self.file_page.setVisible(file)
        self.program_page.setVisible(not file)

    def _tab_changed(self, index):
        if index == 1 and self.data_editor.sources and self.format_combo.currentData() == TaskInputFormat.NONE:
            self.format_combo.setCurrentIndex(self.format_combo.findData(TaskInputFormat.DUCKDB))

    def _add_tab(self, page, title):
        scroll = CdwScrollArea(theme=self.theme)
        scroll.setWidget(page)
        self.tabs.addTab(scroll, title)

    def _load(self, task):
        self.name_edit.setText(task.name)
        if task.plan and task.plan.destination:
            return
        self.command_editor.load(task.command)
        self.environment_editor.load_environment(task.environment)
        self.format_combo.setCurrentIndex(self.format_combo.findData(task.input_format))
        self.delimiter_edit.setText(TAB_LITERAL if task.csv_delimiter == "\t" else task.csv_delimiter)

    def _format_changed(self):
        csv = self.format_combo.currentData() == TaskInputFormat.CSV
        self.input_form.setRowVisible(self.delimiter_edit, csv)
        self.delimiter_edit.setEnabled(csv)

    def _external_task(self, identifier):
        argv = self.command_editor.argv()
        mode, arguments, script = CommandMode.DIRECT, argv[1:], ""
        if (self.original and self.original.command_mode == CommandMode.SHELL
                and len(argv) == 5 and argv[1:4] == ("-o", "pipefail", "-c")):
            # Preserve shell-safe quoting for an existing {input} script.
            mode, arguments, script = CommandMode.SHELL, (), argv[-1]
        fmt = TaskInputFormat(self.format_combo.currentData())
        delimiter = self.delimiter_edit.text() if fmt == TaskInputFormat.CSV else DEFAULT_EXPORT_DELIMITER
        return TaskDefinition(
            id=identifier, name=self.name_edit.text(), executable=argv[0], arguments=arguments,
            working_directory=self.cwd_edit.text().strip() or None, environment=self.environment_editor.environment(),
            input_format=fmt, csv_delimiter="\t" if delimiter == TAB_LITERAL else delimiter,
            command_mode=mode, script=script, plan=self.data_editor.plan(),
        )

    def _save(self):
        if self.data_editor.preview_busy or not self.data_editor.validated:
            self.tabs.setCurrentIndex(0)
            self.feedback.setText(tr("plan.validate_first"))
            return
        if self.data_editor.has_unapplied_changes and CdwMessageBox.question(
                self, tr("plan.sql_title"), tr("plan.unapplied")) != CdwMessageBox.Yes:
            self.tabs.setCurrentIndex(0)
            self.data_editor.sql.setFocus()
            return
        try:
            identifier = self.original.id if self.original else str(uuid4())
            if self.action_combo.currentData() == "file":
                target, _ = self.destination.values()
                plan = self.data_editor.plan(target)
                if not plan:
                    raise ValueError(tr("plan.source_missing"))
                task = TaskDefinition(identifier, self.name_edit.text(), "", (), None, {}, TaskInputFormat.NONE,
                                      DEFAULT_EXPORT_DELIMITER, plan=plan)
                previous = self.original.plan.destination if self.original and self.original.plan else None
                if target.mode == WriteMode.REPLACE and target != previous:
                    prompt = tr("plan.confirm_replace").format(path=target.path, name=target.table)
                    if CdwMessageBox.question(self, tr("plan.collection"), prompt) != CdwMessageBox.Yes:
                        return
            else:
                task = self._external_task(identifier)
            self.saved_task = self.service.save_task(task)
        except (CdwError, ValueError) as exc:
            details = f"{exc}\n{exc.details}" if isinstance(exc, CdwError) else str(exc)
            self.feedback.setText(self.TEXT["error"].format(details=details.strip()))
            return
        self.accept()
