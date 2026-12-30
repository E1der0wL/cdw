"""Process-local composition for the desktop. Only scheduler controls use IPC."""

from cdw.application.interactive import InteractiveTasks, Reservations
from cdw.application.scheduling import SchedulingService
from cdw.application.service import ApplicationService
from cdw.application.sql_presets import SqlPresets
from cdw.application.tasks import TaskService
from cdw.domain.contracts import CdwError, ErrorCode, StorageMode
from cdw.domain.parameters import parameter_values
from cdw.domain.sql_presets import SqlSource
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
        self.sql_presets = SqlPresets(self)

    def collect(self, preset_id, cancel=None, on_progress=None, *, parameters=None, table_name=None, extra_arguments=()):
        preset = self.get_preset(preset_id)
        bound = preset.bind(parameters, table_name, extra_arguments=extra_arguments)
        values = parameter_values(preset.parameters, parameters)
        source = SqlSource(bound.table_name, preset_id,
                           parameters=tuple(values.items()), extra_arguments=tuple(extra_arguments))
        result = self._interactive.collect_bound(bound, cancel, on_progress)
        self.sql_presets.recent[source.parts] = source
        return result

    def sql_choices(self):
        return self.tasks.sql_choices()

    def workspace_tables(self):
        tables = super().workspace_tables()
        self.sql_presets.discard_absent(tables)
        return tables

    def delete_preset(self, identifier, table=None):
        if table is not None:
            if not any(t.name == table and t.preset_id == identifier and t.storage_mode == StorageMode.MEMORY
                       for t in self.workspace_tables()):
                raise CdwError(ErrorCode.NOT_FOUND, table)
        with self.metadata.removing_preset(identifier):
            if table is not None:
                self._store.execute_change(None, f"DROP TABLE {table}", ())
        for key, owner in tuple(self._collected_tables.items()):
            if owner == identifier:
                del self._collected_tables[key]
        self.sql_presets.recent = {k: s for k, s in self.sql_presets.recent.items() if s.preset_id != identifier}
        return identifier

    def run_source_task(self, task_id, *, preset_id=None, path=None, table=None, cancel=None,
                        parameters=None, extra_arguments=()):
        return self._interactive.run_source_task(task_id, preset_id, path, table, cancel=cancel,
                                                 parameters=parameters, extra_arguments=extra_arguments)

    def run_result_task(self, task_id, snapshot_id, row_indices, cancel=None):
        return self._interactive.run_result_task(task_id, snapshot_id, row_indices, cancel)

    def close(self):
        self.tasks.clear_preview()
        super().close()
