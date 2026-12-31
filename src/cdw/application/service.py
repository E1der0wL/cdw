from __future__ import annotations

import threading
from pathlib import Path
from typing import Callable

from cdw.application.collection import CollectionService
from cdw.application.ports import CommandRunner, OutputReader
from cdw.application.workspace.catalog import WorkspaceCatalog
from cdw.application.workspace.presets import PresetService
from cdw.application.workspace.queries import QueryService
from cdw.application.workspace.databases import DatabaseService
from cdw.application.workspace.schemas import SchemaService
from cdw.application.workspace.results import ResultService
from cdw.config import AppConfig, DEFAULT_HISTORY_LIMIT
from cdw.domain.contracts import (
    CollectionPreview, CollectionResult, Preset, Progress,
    QueryResult, RunRecord, TableInfo,
)
from cdw.infrastructure.calculations import CalculationContext
from cdw.infrastructure.duckdb_store import DuckDBStore
from cdw.infrastructure.editor_sql import parse_editor_sql
from cdw.infrastructure.history import HistoryRetention
from cdw.infrastructure.metadata import MetadataRepository
from cdw.infrastructure.metadata_database import MetadataDatabase
from cdw.infrastructure.parsers import OutputParser
from cdw.infrastructure.plan_sql import can_transform_sql, workspace_sql
from cdw.infrastructure.runner import SubprocessRunner
from cdw.infrastructure.schema_sql import parse_schema_sql
from cdw.domain.appearance import AppearanceSettings
from cdw.domain.workspace import DEFAULT_EXPORT_DELIMITER, QuerySnapshot, WorkspaceTable


class ApplicationService:
    """Public synchronous API. Long operations run on one caller-owned worker.

    UI and CLI share these operations and their contracts. Metadata reads are
    short-lived connections; DuckDB calls must stay on one thread.
    """

    can_transform_sql = staticmethod(can_transform_sql)
    workspace_sql = staticmethod(workspace_sql)

    def __init__(self, config: AppConfig, *, store=None, runner: CommandRunner | None = None,
                 parser: OutputReader | None = None, database: MetadataDatabase | None = None) -> None:
        self.config = config
        self.database = database if database is not None else MetadataDatabase(config.metadata_database)
        self.metadata = MetadataRepository(self.database)
        self.environments = self.metadata.environments
        self.history_retention = HistoryRetention(self.database)
        self._runner = runner if runner is not None else SubprocessRunner()
        self._parser = parser if parser is not None else OutputParser(environments=self.environments, runner=self._runner)
        self._store = store if store is not None else DuckDBStore()
        self.catalog = WorkspaceCatalog(self.metadata, self._store)
        self._collection = CollectionService(self.metadata, self._store, self._runner, self._parser,
                                             self.environments.bind)
        self.presets = PresetService(self.metadata, self.catalog, self._runner, self._parser,
                                     self._collection, config.query_policy.preview_rows)
        self.queries = QueryService(self._store, self.metadata, self.catalog, config.query_policy, parse_editor_sql)
        self.files = DatabaseService(self._store, config.metadata_database)
        self.schemas = SchemaService(self._store, self.metadata, config.metadata_database)
        self.results = ResultService(self._store, self.metadata, config.metadata_database)

    def preview(self, preset: Preset, cancel: threading.Event | None = None) -> CollectionPreview:
        return self.presets.preview(preset, cancel)

    def reinterpret(self, preset: Preset, previous: CollectionPreview, cancel=None) -> CollectionPreview:
        return self.presets.reinterpret(preset, previous, cancel)

    def save_preset(self, preset: Preset) -> Preset:
        return self.presets.save_preset(preset)

    def load_appearance(self) -> AppearanceSettings:
        return self.metadata.load_appearance()

    def save_appearance(self, settings: AppearanceSettings) -> None:
        self.metadata.save_appearance(settings)

    def table_references(self, path, table):
        return self.schemas.table_references(path, table)

    def preset_references(self, identifier):
        return self.presets.preset_references(identifier)

    def default_tables(self):
        return self.presets.default_tables()

    def list_presets(self) -> list[Preset]:
        return self.presets.list_presets()

    def preset_choices(self):
        return self.presets.preset_choices()

    def home_summary(self):
        return self.metadata.home_summary(DEFAULT_HISTORY_LIMIT)

    def run_details(self, run_id: str) -> RunRecord:
        return self.metadata.run_details(run_id)

    def get_preset(self, preset_id: str) -> Preset:
        return self.presets.get_preset(preset_id)

    def list_runs(self, limit: int = DEFAULT_HISTORY_LIMIT) -> list[RunRecord]:
        return self.metadata.list_runs(limit)

    def last_success(self, preset_id: str) -> RunRecord | None:
        return self.metadata.last_success(preset_id)

    def recover(self) -> None:
        self.metadata.renames.recover(self._store.table_identity)
        self._collection.recover()

    def collect(self, preset_id: str, cancel: threading.Event | None = None,
                on_progress: Callable[[Progress], None] | None = None, *, parameters=None,
                table_name=None, extra_arguments=()) -> CollectionResult:
        return self.presets.collect(preset_id, cancel, on_progress, parameters=parameters, table_name=table_name, extra_arguments=extra_arguments)

    def collect_definition(self, preset: Preset, cancel: threading.Event | None = None,
                           on_progress: Callable[[Progress], None] | None = None) -> CollectionResult:
        return self.presets.collect_definition(preset, cancel, on_progress)

    def query(self, preset_id: str, sql: str, cancel: threading.Event | None = None) -> QueryResult:
        return self.queries.query(preset_id, sql, cancel)

    def list_tables(self, preset_id: str) -> list[TableInfo]:
        return self.queries.list_tables(preset_id)

    def query_workspace(self, preset_id: str | None, sql: str, cancel: threading.Event | None = None) -> QuerySnapshot:
        return self.queries.query_workspace(preset_id, sql, cancel)

    def run_editor_sql(self, preset_id, sql, cancel=None, *, sheets=()):
        return self.queries.run_editor_sql(preset_id, sql, cancel, sheets=sheets)

    def workspace_columns(self, preset_id, sql, cancel=None, *, sheets=()):
        return self.queries.workspace_columns(preset_id, sql, cancel, sheets=sheets)

    def database_tables(self, path):
        return self.files.database_tables(path)

    def create_database(self, path):
        return self.files.create_database(path)

    def schema_destination(self, path):
        return self.schemas.schema_destination(path)

    def schema_tables(self, path):
        return self.schemas.schema_tables(path)

    def table_schema(self, path, name, *, allow_unmanaged=False):
        return self.schemas.table_schema(path, name, allow_unmanaged=allow_unmanaged)

    stage_schema_sql = staticmethod(parse_schema_sql)

    def save_schema(self, path, schema, previous=None):
        return self.schemas.save_schema(path, schema, previous)

    def table_count(self, path, name):
        return self.schemas.table_count(path, name)

    def table_stamp(self, path, name):
        return self.schemas.table_stamp(path, name)

    def upload_sheet(self, snapshot, grid, indices, upload):
        return self.files.upload_sheet(snapshot, grid, indices, upload)

    def upload_result(self, snapshot_id, target, row_indices=None, *, revision=None):
        return self.files.upload_result(snapshot_id, target, row_indices, revision=revision)

    def attach_database(self, path):
        return self.files.attach_database(path)

    def detach_database(self, path):
        return self.files.detach_database(path)

    def linked_tables(self, path) -> list[WorkspaceTable]:
        return self.files.linked_tables(path)

    def pivot_result(self, snapshot_id, indices, step, cancel=None):
        return self.queries.pivot_result(snapshot_id, indices, step, cancel)

    def read_database(self, path, schema, name, cancel):
        return self.files.read_database(path, schema, name, cancel)

    def save_database(self, snapshot_id, path, name, mode, row_indices=None, keys=None):
        return self.files.save_database(snapshot_id, path, name, mode, row_indices, keys)

    def execute_change(self, preset_id, sql):
        return self.queries.execute_change(preset_id, sql)

    def stage_grid(self, grid, indices=None):
        return self.results.stage_grid(grid, indices)

    def save_grid(self, snapshot, grid):
        return self.results.save_grid(snapshot, grid)

    def upload_grid(self, grid, target, indices, revision):
        return self.files.upload_grid(grid, target, indices, revision)

    def transform_sheet(self, grid, *, cancel=None, command_progress=None, **options):
        spec = options.get("calculation")
        if spec and spec.mode == "command":
            options["context"] = CalculationContext(options.get("title", ""), self.environments.launch,
                                                    environments=self.environments, runner=self._runner,
                                                    cancel=cancel, command_progress=command_progress)
        return self.results.transform_sheet(grid, **options)

    def save_edits(self, snapshot_id, edits):
        return self.results.save_edits(snapshot_id, edits)

    def collection_snapshot(self, preset: Preset, cancel: threading.Event | None = None) -> QuerySnapshot:
        return self.queries.collection_snapshot(preset, cancel)

    def workspace_tables(self) -> list[WorkspaceTable]:
        return self.queries.workspace_tables()

    def workspace_definition(self, table: WorkspaceTable):
        return self.queries.workspace_definition(table)

    def result_count(self, snapshot_id):
        return self.results.result_count(snapshot_id)

    def result_snapshot(self, snapshot_id: str, row_indices: tuple[int, ...] | None = None) -> QueryResult:
        return self.results.result_snapshot(snapshot_id, row_indices)

    def export_result(self, snapshot_id: str, path: str | Path, format: str,
                      delimiter: str = DEFAULT_EXPORT_DELIMITER, row_indices: tuple[int, ...] | None = None) -> str:
        return self.results.export_result(snapshot_id, path, format, delimiter, row_indices)

    def clipboard(self, snapshot_id: str, row_indices: tuple[int, ...] | None = None) -> tuple[str, str]:
        return self.results.clipboard(snapshot_id, row_indices)

    def copy_result(self, snapshot_id: str, format: str, row_indices: tuple[int, ...] | None = None) -> str:
        return self.results.copy_result(snapshot_id, format, row_indices)

    def release_result(self, snapshot_id: str) -> None:
        return self.results.release_result(snapshot_id)

    def interrupt_query(self, cancel: threading.Event | None = None) -> None:
        return self.queries.interrupt_query(cancel)

    def close(self) -> None:
        self._store.close()
