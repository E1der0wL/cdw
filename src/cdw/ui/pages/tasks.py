"""External tasks, including direct execution with a live preset or a DuckDB table."""

from __future__ import annotations

from cdw.i18n import tr
from cdw.ui.context_menu import bind_readonly, bind_rows
from cdw.ui.pages.base import PageId, PageSpec

from qtpy.QtCore import Qt, Signal
from qtpy.QtWidgets import QTableWidgetItem

from cdw.application.tasks import TaskService
from cdw.domain.contracts import CdwError, WriteMode
from cdw.ui.formatting import EMPTY_VALUE, format_time
from cdw.ui.design.icons import IconName
from cdw.ui.design.spec import ButtonVariant, DialogSize, LayoutRole, TextRole
from cdw.ui.task_editor import TaskEditor
from cdw.ui.workspace_editor import EditablePage
from cdw.ui.database_dialogs import TaskSourceDialog
from cdw.ui.widgets import (
    CdwButton, CdwDialog, CdwHBoxLayout, CdwLabel, CdwMessageBox, CdwSection, CdwListTable, CdwVBoxLayout,
)


def _state(row):
    return {"ok": tr("task.history_ok"), "failed": tr("task.history_failed"),
            "cancelled": tr("task.history_cancelled")}[row["state"]]


class HistoryDialog(CdwDialog):
    DIALOG_SIZE = DialogSize.LARGE

    def __init__(self, name, runs, parent):
        super().__init__(parent, theme=parent.theme)
        self.setWindowTitle(tr("task.history_title").format(name=name))
        layout = CdwVBoxLayout(self, role=LayoutRole.DIALOG, theme=self.theme)
        self.table = CdwListTable((tr("ui.pages.home.history_columns_2"), tr("task.history_source"),
                                   tr("common.result"), tr("task.history_count"),
                                   tr("ui.pages.home.history_columns_4")), theme=self.theme)
        layout.addWidget(self.table, 1)
        bind_readonly(self.table)
        self.table.setRowCount(len(runs))
        for index, run in enumerate(runs):
            state = _state(run)
            if run["state"] == "failed":
                state += " · " + run["error"]
            values = (format_time(run["started"]),
                      tr("task.history_schedule") if run["scheduled"] else tr("task.history_manual"),
                      state, EMPTY_VALUE if run["rows"] is None else f'{run["rows"]:,}',
                      tr("task.history_seconds").format(seconds=run["seconds"]))
            for col, value in enumerate(values):
                self.table.setItem(index, col, QTableWidgetItem(value))
        self.table.fit_columns()


class TasksPage(EditablePage):

    HEADERS = (tr('common.name'), tr('ui.pages.tasks.headers'), tr('tasks.page.mode_header'),
               tr('tasks.page.program_header'), tr("task.delivery"), tr("task.history_recent"))
    TASK_ID_ROLE = Qt.UserRole
    TEXT = {
        "title": tr('pages.tasks.title'), "subtitle": tr('tasks.page.subtitle'),
        "section": tr('ui.pages.tasks.text.section'), "new": tr('ui.pages.tasks.text.new'), "edit": tr('common.edit'), "delete": tr('common.delete'), "refresh": tr('ui.pages.tasks.text.refresh'),
        "empty": tr('tasks.page.empty'),
        "count": tr('ui.pages.tasks.text.count'), "seconds": tr('ui.pages.tasks.text.seconds'),
        "delete_question": tr('ui.pages.tasks.text.delete_question'), "error": tr('ui.pages.tasks.text.error'),
        "run": tr("tasks.page.run"), "run_hint": tr("tasks.page.run_hint"), "running": tr("tasks.page.running"),
    }

    SPEC = PageSpec(PageId.TASKS, TEXT["title"], TEXT["title"], TEXT["subtitle"], IconName.TASKS)
    tasksChanged = Signal()

    def __init__(self, service: TaskService, parent=None, *, controller=None, open_schema=None, theme=None):
        self.service = service
        self.controller = controller
        self.open_schema = open_schema
        self._tasks = []
        self._latest = {}
        self._busy = False
        super().__init__(parent, theme=theme)
        self.build_content()

    def on_enter(self):
        if self.editor is None:
            self.refresh()

    def on_leave(self):
        if isinstance(self.editor, TaskEditor):
            self.editor.data_editor.inspect_timer.stop()

    def build_content(self):
        section = CdwSection(TasksPage.TEXT["section"], theme=self.theme)
        self.new_button = CdwButton(TasksPage.TEXT["new"], icon=IconName.ADD, theme=self.theme)
        self.edit_button = CdwButton(TasksPage.TEXT["edit"], icon=IconName.EDIT, theme=self.theme)
        self.delete_button = CdwButton(TasksPage.TEXT["delete"], icon=IconName.DELETE, theme=self.theme)
        self.refresh_button = CdwButton(TasksPage.TEXT["refresh"], icon=IconName.REFRESH, theme=self.theme)
        self.run_button = CdwButton(self.TEXT["run"], variant=ButtonVariant.PRIMARY, icon=IconName.PLAY, theme=self.theme)
        self.run_button.setObjectName("run_task")
        self.run_button.setAccessibleDescription(self.TEXT["run_hint"])
        for button in (self.new_button, self.edit_button, self.delete_button, self.refresh_button, self.run_button):
            section.header.addWidget(button)
        self.table = CdwListTable(TasksPage.HEADERS, theme=self.theme)
        self.table.setObjectName("tasks_table")
        section.content.addWidget(self.table, 1)
        self.status_label = CdwLabel(role=TextRole.MUTED, theme=self.theme)
        self.status_label.setWordWrap(True)
        footer = CdwHBoxLayout(role=LayoutRole.ROW, theme=self.theme)
        footer.addWidget(self.status_label, 1)
        self.history_button = CdwButton(tr("task.history"), icon=IconName.DOCUMENT, theme=self.theme)
        self.history_button.clicked.connect(self.show_history)
        footer.addWidget(self.history_button)
        section.content.addLayout(footer)
        self.content.addWidget(section, 1)
        self.new_button.clicked.connect(self.create_task)
        self.edit_button.clicked.connect(self.edit_task)
        self.delete_button.clicked.connect(self.delete_task)
        self.refresh_button.clicked.connect(self.refresh)
        self.run_button.clicked.connect(self.run_selected)
        self.table.itemSelectionChanged.connect(self._selection_changed)
        self.table.cellDoubleClicked.connect(lambda *_: self.edit_task())
        bind_rows(self.table, lambda row: [
            self.run_button, self.edit_button, self.history_button, None,
            self.new_button, self.refresh_button, None, self.delete_button,
        ] if row >= 0 else [self.new_button, self.refresh_button])
        self.refresh()

    @property
    def selected_task(self):
        row = self.table.currentRow()
        if row < 0 or row >= len(self._tasks):
            return None
        item = self.table.item(row, 0)
        task_id = item.data(TasksPage.TASK_ID_ROLE) if item is not None else None
        return next((task for task in self._tasks if task.id == task_id), None)

    def set_busy(self, busy: bool):
        self._busy = busy
        self.new_button.setEnabled(not busy)
        self.refresh_button.setEnabled(not busy)
        self._selection_changed()

    def _selection_changed(self):
        task = self.selected_task
        enabled = not self._busy and task is not None
        self.edit_button.setEnabled(enabled)
        self.delete_button.setEnabled(enabled)
        self.run_button.setEnabled(enabled and self.controller is not None)
        last = self._latest.get(task.id) if task else None
        self.history_button.setEnabled(enabled and last is not None)
        failed = last and last["state"] == "failed"
        self.run_button.setText(tr("task.retry") if failed and (task.plan or not task.requires_input)
                                else self.TEXT["run"])
        if failed:
            self.status_label.setText(tr("task.last_failure").format(reason=last["error"]))
        else:
            self.status_label.setText(self.TEXT["count"].format(count=len(self._tasks))
                                      if self._tasks else self.TEXT["empty"])

    def show_history(self):
        task = self.selected_task
        if task is None or self._busy:
            return
        try:
            runs = self.service.history.recent(task.id)
        except CdwError as exc:
            self.status_label.setText(exc.details or str(exc))
            return
        dialog = HistoryDialog(task.name, runs, self)
        dialog.exec()
        dialog.deleteLater()

    def refresh(self):
        selected_id = self.selected_task.id if self.selected_task else None
        try:
            self._tasks = self.service.list_tasks()
            self._latest = self.service.history.latest()
        except CdwError as exc:
            self.status_label.setText(f"{exc}\n{exc.details}".strip())
            return
        self.table.setRowCount(len(self._tasks))
        for row, task in enumerate(self._tasks):
            dest = task.plan.destination if task.plan else None
            source = (tr("plan.source_input").format(count=len(task.plan.sources)) if task.plan else
                      tr("plan.current") if task.requires_input else tr("tasks.input.none_short"))
            last = self._latest.get(task.id)
            recent = f'{_state(last)} · {format_time(last["started"])}' if last else EMPTY_VALUE
            if dest:
                mode = (tr("ui.preset_dialog.write_labels_2") if dest.mode == WriteMode.APPEND
                        else tr("ui.preset_dialog.write_labels"))
                delivery = f"{dest.table} · {mode}"
            else:
                delivery = TaskEditor.INPUT_LABELS[task.input_format]
            values = (task.name, source, tr("plan.collection") if dest else tr("plan.program"),
                      dest.path if dest else task.executable,
                      delivery, recent)
            for column, value in enumerate(values):
                item = QTableWidgetItem(value)
                item.setData(TasksPage.TASK_ID_ROLE, task.id)
                self.table.setItem(row, column, item)
            if task.id == selected_id:
                self.table.selectRow(row)
        self.table.fit_columns()
        self._selection_changed()

    def run_selected(self):
        task = self.selected_task
        if self._busy or self.controller is None or task is None:
            return
        if task.requires_input and not task.plan:
            try:
                dialog = TaskSourceDialog(self.controller.service, self, theme=self.theme)
            except CdwError as exc:
                self.status_label.setText(exc.details or str(exc))
                return
            launched = dialog.exec() and self.controller.run_source_task(
                task.id, expected_token=task.edit_token, **dialog.source)
            dialog.deleteLater()
        else:
            launched = self.controller.run_task(task.id, expected_token=task.edit_token)
        if launched:
            self.log_requested.emit(self.TEXT["running"].format(name=task.name))

    def create_task(self):
        self._open_task()

    def edit_task(self):
        if self.selected_task is not None:
            self._open_task(self.selected_task)

    def create_from_sql(self, plan):
        if self.editor is not None or self._busy:
            CdwMessageBox.warning(self, tr("plan.from_sql"), tr("plan.from_busy"))
            return
        self.navigate_requested.emit(PageId.TASKS)
        self._open_task(initial_plan=plan)

    def _open_task(self, task=None, *, initial_plan=None):
        if not self._busy and self.editor is None:
            create = self._create_schema if self.open_schema else None
            self.open_editor(TaskEditor(self.service, task, theme=self.theme, create_schema=create,
                                        initial_plan=initial_plan))

    def _create_schema(self):
        task = self.editor
        if self.controller.busy or task.data_editor.preview_busy:
            return
        task.data_editor.inspect_timer.stop()
        columns = task.data_editor.output_columns()

        def finish(prop):
            self._schema_tab = None
            if self.editor is task:
                if prop:
                    task.destination.select_saved(prop.path_edit.text(), prop.original.name)
                    self.controller.context()
                self.navigate_requested.emit(PageId.TASKS)
                task.destination.table_combo.setFocus()

        if getattr(self, "_schema_tab", None):
            self._schema_tab.activate_requested.emit()
        else:
            self._schema_tab = self.open_schema(task.destination.loaded, plan_columns=columns, on_finish=finish)
        if self._schema_tab:
            self.navigate_requested.emit(PageId.SQL)

    def editor_closed(self, editor, saved):
        if getattr(self, "_schema_tab", None):
            self._schema_tab.on_finish = None
            self._schema_tab = None
        self.table.setFocus()
        if saved:
            self.refresh()
            for row in range(self.table.rowCount()):
                if self.table.item(row, 0).data(self.TASK_ID_ROLE) == editor.saved_task.id:
                    self.table.selectRow(row)
                    break
            self.tasksChanged.emit()

    def delete_task(self):
        task = self.selected_task
        if self._busy or task is None:
            return
        prompt = self.TEXT["delete_question"].format(name=task.name)
        if CdwMessageBox.question(self, CdwMessageBox.Action.DELETE_TASK, prompt) != CdwMessageBox.Yes:
            return
        try:
            self.service.delete_task(task.id, expected=task)
        except CdwError as exc:
            CdwMessageBox.warning(self, TasksPage.TEXT["error"], f"{exc}\n{exc.details}".strip())
            return
        self.refresh()
        self.tasksChanged.emit()
