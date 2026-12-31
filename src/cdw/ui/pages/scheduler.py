"""Independent host server, scheduled workflows and their persisted history."""

from qtpy.QtCore import QThreadPool, QTimer, Qt, Signal, Slot
from qtpy.QtWidgets import QDialog

from cdw.domain.contracts import CdwError
from cdw.i18n import tr
from cdw.ui.context_menu import Command, bind_rows, selection_commands
from cdw.ui.design.icons import IconName
from cdw.ui.design.spec import ButtonVariant, TextRole
from cdw.ui.pages.base import BasePage, PageId, PageSpec
from cdw.ui.schedule_dialog import ScheduleDialog
from cdw.ui.schedule_dashboard import DashboardReader, ScheduleTables, ServerAction
from cdw.ui.schedule_presentation import SchedulePresentation
from cdw.ui.widgets import CdwButton, CdwLabel, CdwMessageBox, CdwSection, CdwSectionGroup, CdwListTable


class SchedulerPage(BasePage):
    server_activity = Signal(str)
    REFRESH_INTERVAL_MS = 2500
    HISTORY_LIMIT = 100
    HEADERS = (tr("common.name"), tr("schedule.ui.task"),
               tr("schedule.ui.trigger"), tr("schedule.ui.next"), tr("schedule.ui.state"), tr("schedule.ui.last"))
    HISTORY_HEADERS = (tr("schedule.ui.history_time"), tr("schedule.ui.history_workflow"),
                       tr("schedule.ui.history_result"), tr("schedule.ui.history_detail"))
    SPEC = PageSpec(PageId.SCHEDULER, tr("pages.scheduler.title"), tr("pages.scheduler.title"),
                    tr("schedule.ui.subtitle"), IconName.SCHEDULE)

    def __init__(self, service, application_service, task_service, parent=None, *, theme=None):
        self.service = service
        self.application_service = application_service
        self.task_service = task_service
        self._online = False
        self._server_action = None
        super().__init__(parent, theme=theme)
        self.build_content()
        self._tables = ScheduleTables(self.table, self.history_table)
        self._reader = DashboardReader(service, self.HISTORY_LIMIT, self)
        self._reader.ready.connect(self._apply_snapshot)
        self._selection_changed()
        self._timer = QTimer(self)
        self._timer.setInterval(self.REFRESH_INTERVAL_MS)
        self._timer.timeout.connect(self._poll)

    def build_content(self):
        sections = CdwSectionGroup(theme=self.theme)
        server = CdwSection(tr("schedule.ui.server"), theme=self.theme)
        self.start_button = CdwButton(tr("schedule.ui.server_start"), icon=IconName.PLAY, theme=self.theme)
        self.stop_button = CdwButton(tr("schedule.ui.server_stop"), icon=IconName.STOP, theme=self.theme)
        self.refresh_button = CdwButton(tr("schedule.ui.refresh"), icon=IconName.REFRESH, theme=self.theme)
        for button in (self.start_button, self.stop_button, self.refresh_button):
            server.header.addWidget(button)
        self.server_state = CdwLabel(tr("schedule.ui.server_stopped"), role=TextRole.HEADING, theme=self.theme)
        self.server_details = CdwLabel(role=TextRole.MUTED, theme=self.theme)
        self.server_details.setWordWrap(True)
        server.content.addWidget(self.server_state)
        server.content.addWidget(self.server_details)
        sections.add_section(server)

        schedules = CdwSection(tr("schedule.ui.schedules"), theme=self.theme)
        self.new_button = CdwButton(tr("schedule.ui.add"), icon=IconName.ADD, variant=ButtonVariant.PRIMARY, theme=self.theme)
        self.edit_button = CdwButton(tr("common.edit"), icon=IconName.EDIT, theme=self.theme)
        self.pause_button = CdwButton(tr("schedule.ui.pause"), icon=IconName.PAUSE, theme=self.theme)
        self.run_button = CdwButton(tr("schedule.ui.run_now"), icon=IconName.PLAY, theme=self.theme)
        self.delete_button = CdwButton(tr("common.delete"), icon=IconName.DELETE, theme=self.theme)
        for button in (self.new_button, self.edit_button, self.pause_button, self.run_button, self.delete_button):
            schedules.header.addWidget(button)
        self.table = CdwListTable(self.HEADERS, theme=self.theme)
        self.table.setObjectName("schedules_table")
        schedules.content.addWidget(self.table, 1)
        self.summary = CdwLabel(tr("schedule.ui.empty"), role=TextRole.MUTED, theme=self.theme)
        self.summary.setWordWrap(True)
        schedules.content.addWidget(self.summary)
        sections.add_section(schedules, 1)

        history = CdwSection(tr("schedule.ui.history"), theme=self.theme)
        self.history_table = CdwListTable(self.HISTORY_HEADERS, theme=self.theme)
        self.history_table.setObjectName("workflow_history")
        history.content.addWidget(self.history_table, 1)
        self.history_hint = CdwLabel(tr("schedule.ui.history_empty"), role=TextRole.MUTED, theme=self.theme)
        history.content.addWidget(self.history_hint)
        sections.add_section(history, 1)
        self.content.addWidget(sections, 1)
        self.feedback = CdwLabel(role=TextRole.ERROR, theme=self.theme)
        self.feedback.setWordWrap(True)
        self.feedback.hide()
        self.content.addWidget(self.feedback)

        self.start_button.clicked.connect(self.start_server)
        self.stop_button.clicked.connect(self.stop_server)
        self.refresh_button.clicked.connect(self.refresh)
        self.new_button.clicked.connect(self.create_schedule)
        self.edit_button.clicked.connect(self.edit_schedule)
        self.pause_button.clicked.connect(self.toggle_schedule)
        self.run_button.clicked.connect(self.run_now)
        self.delete_button.clicked.connect(self.delete_schedule)
        self.table.itemSelectionChanged.connect(self._selection_changed)
        self.table.cellDoubleClicked.connect(lambda *_: self.edit_schedule())
        self.history_table.cellDoubleClicked.connect(self._show_run)
        bind_rows(self.table, lambda row: [
            self.run_button, self.edit_button, self.pause_button, None,
            self.new_button, self.refresh_button, None, self.delete_button,
        ] if row >= 0 else [self.new_button, self.refresh_button])
        bind_rows(self.history_table, lambda row: [
            Command(tr("schedule.ui.history_title"), IconName.DOCUMENT, lambda: self._show_run(row, 0)),
            *selection_commands(self.history_table), None, self.refresh_button,
        ] if row >= 0 else [self.refresh_button])

    def on_enter(self):
        self.refresh()
        self._timer.start()

    def on_leave(self):
        self._timer.stop()

    @property
    def selected_schedule(self):
        return self._tables.selected

    def _selection_changed(self):
        entry = self.selected_schedule
        available = self._server_action is None
        self.start_button.setEnabled(available and not self._online)
        self.stop_button.setEnabled(available and self._online)
        self.refresh_button.setEnabled(available)
        self.new_button.setEnabled(available)
        self.run_button.setEnabled(available and self._online and entry is not None)
        for button in (self.edit_button, self.pause_button, self.delete_button):
            button.setEnabled(available and entry is not None)
        paused = entry is not None and not entry.definition.enabled
        self.pause_button.setText(tr("schedule.ui.resume") if paused else tr("schedule.ui.pause"))
        self.pause_button.set_icon(IconName.RESUME if paused else IconName.PAUSE)

    def _failure(self, exc):
        detail = f"{exc}\n{exc.details}" if isinstance(exc, CdwError) else str(exc)
        self.feedback.setText(tr("schedule.ui.failed").format(details=detail.strip()))
        self.feedback.show()

    def _poll(self):
        if self._server_action is None:
            self._reader.refresh(manual=False)

    def refresh(self):
        if self._server_action is None:
            self._reader.refresh()

    @Slot(object, object)
    def _apply_snapshot(self, snapshot, error):
        if self._server_action is not None:
            return
        if error is not None:
            self._online = False
            self.server_state.setText(tr("schedule.ui.server_stopped"))
            self._failure(error)
            self._selection_changed()
            return
        try:
            status, data = snapshot.status, snapshot.data
            self._online = bool(status.get("running"))
            self.server_state.setText(tr("schedule.ui.server_running") if self._online else tr("schedule.ui.server_stopped"))
            self.server_details.setText(tr("schedule.ui.server_details").format(
                pid=status.get("pid") or SchedulePresentation.EMPTY, active=status.get("active_runs", 0),
                directory=status.get("data_directory", SchedulePresentation.EMPTY)))
            if data is None:
                return
            self._tables.render(data.entries, data.history, data.workflows, data.tasks)
            count = len(self._tables.entries)
            self.summary.setText(tr("schedule.ui.count").format(count=count) if count else tr("schedule.ui.empty"))
            self.history_hint.setVisible(not self._tables.history)
            self.feedback.clear()
            self.feedback.hide()
        except (CdwError, ValueError, OSError) as exc:
            self._online = False
            self._failure(exc)
        finally:
            self._selection_changed()

    def start_server(self):
        self._launch_server_action(self.service.start_server, tr("schedule.ui.server_starting"), tr("busy.start_server"))

    def stop_server(self):
        if CdwMessageBox.question(self, CdwMessageBox.Action.STOP, tr("schedule.ui.stop_question")) != CdwMessageBox.Yes:
            return
        self._launch_server_action(self.service.stop_server, tr("schedule.ui.server_stopping"), tr("busy.stop_server"))

    def _launch_server_action(self, operation, status, message):
        if self._server_action is not None:
            return
        action = ServerAction(operation)
        action.signals.completed.connect(self._server_action_finished, Qt.QueuedConnection)
        self._server_action = action
        self.server_activity.emit(message)
        self.server_state.setText(status)
        self.feedback.clear()
        self.feedback.hide()
        self._selection_changed()
        QThreadPool.globalInstance().start(action)

    @Slot(object, object)
    def _server_action_finished(self, _result, error):
        self._server_action = None
        self.server_activity.emit("")
        self.refresh()
        if error is not None:
            self._failure(error)

    def _edit(self, entry=None):
        self._timer.stop()
        try:
            dialog = ScheduleDialog(self.service, self.task_service, entry, self, theme=self.theme)
            if dialog.exec() == QDialog.Accepted:
                self.refresh()
            dialog.deleteLater()
        except (CdwError, ValueError, OSError) as exc:
            self._failure(exc)
        finally:
            if self.isVisible():
                self._timer.start()

    def create_schedule(self):
        self._edit()

    def edit_schedule(self):
        if self.selected_schedule:
            self._edit(self.selected_schedule)

    def toggle_schedule(self):
        entry = self.selected_schedule
        if entry is None:
            return
        try:
            self.service.set_schedule_enabled(entry.definition.id, not entry.definition.enabled)
            self.refresh()
        except (CdwError, ValueError, OSError) as exc:
            self._failure(exc)

    def run_now(self):
        entry = self.selected_schedule
        if entry is None:
            return
        try:
            run_id = self.service.run_workflow(entry.definition.workflow_id)
            self.log_requested.emit(tr("schedule.ui.run_requested").format(id=run_id))
            self.refresh()
        except (CdwError, ValueError, OSError) as exc:
            self._failure(exc)

    def delete_schedule(self):
        entry = self.selected_schedule
        if entry is None:
            return
        prompt = tr("schedule.ui.delete_question").format(name=entry.definition.name)
        if CdwMessageBox.question(self, CdwMessageBox.Action.DELETE_SCHEDULE, prompt) != CdwMessageBox.Yes:
            return
        try:
            self.service.delete_schedule(entry.definition.id, delete_unused_workflow=True, expected=entry.definition)
            self.refresh()
        except (CdwError, ValueError, OSError) as exc:
            self._failure(exc)

    def _show_run(self, row, _column):
        if row < 0 or row >= len(self._tables.history):
            return
        try:
            run = self.service.get_run(self._tables.history[row].id)
        except CdwError as error:
            self._failure(error)
            return
        dialog = CdwMessageBox(self, theme=self.theme)
        dialog.setWindowTitle(tr("schedule.ui.history_title"))
        dialog.setText(tr("schedule.ui.history_body").format(
            id=run.id, collection=run.collection_run_id or SchedulePresentation.EMPTY,
            scheduled=SchedulePresentation.timestamp(run.scheduled_at), started=SchedulePresentation.timestamp(run.started_at),
            finished=SchedulePresentation.timestamp(run.finished_at), details=run.details, stdout=run.stdout, stderr=run.stderr))
        dialog.exec()
        dialog.deleteLater()
