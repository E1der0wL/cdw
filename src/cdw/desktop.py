"""Process-local composition for the desktop. Only scheduler controls use IPC."""

from dataclasses import replace
from pathlib import Path

from cdw.application.interactive import InteractiveTasks, Reservations
from cdw.application.scheduling import SchedulingService
from cdw.application.service import ApplicationService
from cdw.application.sql_presets import SqlPresets
from cdw.application.tasks import TaskService
from cdw.domain.sql_names import MEMORY_CATALOG, SOURCE_SCHEMA
from cdw.domain.parameters import parameter_values
from cdw.domain.sql_presets import SqlSource, check_table
from cdw.domain.schedules import ScheduleDashboard
from cdw.config import DEFAULT_HISTORY_LIMIT
from cdw.infrastructure import sql_presets as sql_resolver
from cdw.infrastructure.frame_adapter import input_table
from cdw.infrastructure.database_worker import DatabaseWorker
from cdw.infrastructure.metadata_database import MetadataDatabase
from cdw.infrastructure.plan_engine import build_plan_engine
from cdw.infrastructure.schedule_repository import ScheduleRepository
from cdw.server.client import ServerClient


class DesktopSchedules:
    """Local schedule definitions plus explicit controls for the server process."""

    def __init__(self, local: SchedulingService, scheduler: ServerClient):
        self.local = local
        self._scheduler = scheduler

    def dashboard(self, limit: int) -> ScheduleDashboard:
        return ScheduleDashboard(self.server_status(), self.local.dashboard(limit))

    def get_workflow(self, workflow_id):
        return self.local.get_workflow(workflow_id)

    def save_workflow(self, workflow):
        return self.local.save_workflow(workflow)

    def list_workflows(self):
        return self.local.list_workflows()

    def delete_workflow(self, workflow_id):
        return self.local.delete_workflow(workflow_id)

    def get_schedule(self, schedule_id):
        return self.local.get_schedule(schedule_id)

    def list_schedules(self):
        return self.local.list_schedules()

    def save_schedule(self, schedule, *, now=None):
        return self.local.save_schedule(schedule, now=now)

    def save_bundle(self, workflow, schedule, *, now=None):
        return self.local.save_bundle(workflow, schedule, now=now)

    def set_schedule_enabled(self, schedule_id, enabled, *, now=None):
        return self.local.set_schedule_enabled(schedule_id, enabled, now=now)

    def delete_schedule(self, schedule_id, *, delete_unused_workflow=False, expected=None):
        return self.local.delete_schedule(schedule_id, delete_unused_workflow=delete_unused_workflow, expected=expected)

    def list_runs(self, limit=DEFAULT_HISTORY_LIMIT, schedule_id=None):
        return self.local.list_runs(limit, schedule_id)

    def get_run(self, run_id):
        return self.local.get_run(run_id)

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

    def __init__(self, config, *, runner=None, parser=None):
        database = MetadataDatabase(config.metadata_database)
        super().__init__(config, database=database, store=DatabaseWorker(), runner=runner, parser=parser)
        engine = build_plan_engine(self.metadata, config, self._store, runner=self._runner, parser=self._parser)
        self.tasks = TaskService(config, database=database, metadata=self.metadata, file_store=self._store,
                                 plan_engine=engine)
        local = SchedulingService(repository=ScheduleRepository(database), get_task=self.tasks.get_task)
        self.schedules = DesktopSchedules(local, ServerClient(config))
        self._interactive = InteractiveTasks(self, self.tasks, Reservations())
        self.sql_presets = SqlPresets(self, self.metadata, self.catalog, self._store, sql_resolver)

    def save_preset(self, preset):
        return self.presets.save_preset(preset, reserve_table=False)

    def collect(self, preset_id, cancel=None, on_progress=None, *, parameters=None, table_name=None, extra_arguments=(), occupied=()):
        preset = self.get_preset(preset_id)
        bound = preset.bind(parameters, table_name, extra_arguments=extra_arguments)
        values = parameter_values(preset.parameters, parameters)
        with self.catalog.allocate([bound.table_name], occupied) as (name,):
            source = SqlSource(name, preset_id, parameters=tuple(values.items()), extra_arguments=tuple(extra_arguments))
            result = self._collection.collect(replace(bound, table_name=name), cancel, on_progress)
            self.catalog.register(name, preset_id)
            self.sql_presets.recent[source.parts] = source
            return result

    def capture_input(self, preset, cancel):
        result, frame, units = self._collection.capture(preset, cancel)
        return result, input_table(frame), units

    def sql_choices(self):
        return self.tasks.sql_choices()

    def workspace_tables(self):
        tables = super().workspace_tables()
        self.sql_presets.discard_absent(tables)
        return tables

    def save_schema(self, path, schema, previous=None):
        saved = super().save_schema(path, schema, previous)
        if previous and previous.name != saved.name:
            self.catalog.rename_origin(str(Path(path).resolve()), previous, saved.name)
        return saved

    def edit_working(self, names, rename_to=""):
        for name in names:
            check_table(name)
        if rename_to:
            check_table(rename_to)
        self.catalog.edit(names, rename_to)
        for name in names:
            original = self.sql_presets.recent.pop((MEMORY_CATALOG, SOURCE_SCHEMA, name), None)
            if original and rename_to:
                source = replace(original, table=rename_to)
                self.sql_presets.recent[source.parts] = source

    def delete_preset(self, identifier, *, expected=None):
        with self.metadata.removing_preset(identifier, expected=expected):
            pass
        self.catalog.forget(identifier)
        self.sql_presets.recent = {k: s for k, s in self.sql_presets.recent.items() if s.preset_id != identifier}
        return identifier

    def run_source_task(self, task_id, *, preset_id=None, path=None, table=None, cancel=None,
                        parameters=None, extra_arguments=(), expected_token=None):
        return self._interactive.run_source_task(task_id, preset_id, path, table, cancel=cancel,
                                                 parameters=parameters, extra_arguments=extra_arguments,
                                                 expected_token=expected_token)

    def run_result_task(self, task_id, snapshot_id, row_indices, cancel=None):
        return self._interactive.run_result_task(task_id, snapshot_id, row_indices, cancel)

    def close(self):
        self.tasks.clear_all_previews()
        super().close()
