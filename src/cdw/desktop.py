"""Process-local composition for the desktop. Only scheduler controls use IPC."""

from cdw.application.interactive import InteractiveTasks, Reservations
from cdw.application.scheduling import SchedulingService
from cdw.application.service import ApplicationService
from cdw.application.tasks import TaskService
from cdw.infrastructure.database_worker import DatabaseWorker
from cdw.infrastructure.metadata_database import MetadataDatabase
from cdw.infrastructure.schedule_repository import ScheduleRepository
from cdw.server.client import ServerClient


class DesktopSchedules(SchedulingService):
    """Edit definitions and read history even when the scheduler is stopped."""

    def __init__(self, service, tasks):
        super().__init__(repository=ScheduleRepository(service.database),
                         get_task=tasks.get_task)
        self._scheduler = ServerClient(service.config)

    def dashboard(self, limit):
        return self.server_status(), super().dashboard(limit)

    def server_status(self):
        return self._scheduler.status()

    def start_server(self):
        return self._scheduler.start()

    def stop_server(self):
        return self._scheduler.stop()

    def run_workflow(self, workflow_id):
        return self._scheduler.call("run_workflow", workflow_id)


class DesktopService(ApplicationService):
    """Each application instance has its own DuckDB connection and result tabs."""

    def __init__(self, config):
        database = MetadataDatabase(config.metadata_database)
        super().__init__(config, database=database, store=DatabaseWorker())
        self.tasks = TaskService(config, database=database, metadata=self.metadata, file_store=self._store)
        self.schedules = DesktopSchedules(self, self.tasks)
        self._interactive = InteractiveTasks(self, self.tasks, Reservations())

    def collect(self, preset_id, cancel=None, on_progress=None, *, parameters=None, table_name=None, extra_arguments=()):
        return self._interactive.collect(preset_id, cancel, on_progress, parameters=parameters,
                                         table_name=table_name, extra_arguments=extra_arguments)

    def run_source_task(self, task_id, *, preset_id=None, path=None, table=None, cancel=None,
                        parameters=None, extra_arguments=()):
        return self._interactive.run_source_task(task_id, preset_id, path, table, cancel=cancel,
                                                 parameters=parameters, extra_arguments=extra_arguments)

    def run_result_task(self, task_id, snapshot_id, row_indices, cancel=None):
        return self._interactive.run_result_task(task_id, snapshot_id, row_indices, cancel)

    def close(self):
        self.tasks.clear_preview()
        super().close()
