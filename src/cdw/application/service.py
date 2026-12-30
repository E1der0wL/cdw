from __future__ import annotations

from cdw.i18n import tr

from dataclasses import replace
import threading
import time
from pathlib import Path
from typing import Callable

from cdw.application.collection import CollectionService
from cdw.application.ports import CommandRunner, OutputReader
from cdw.application.preview import PreviewReader
from cdw.config import AppConfig, DEFAULT_HISTORY_LIMIT
from cdw.domain.contracts import (
    CdwError, CollectionPreview, CollectionResult, ErrorCode, Preset, Progress,
    QueryResult, RunRecord, StorageMode, TableInfo,
)
from cdw.infrastructure.duckdb_store import DuckDBStore
from cdw.infrastructure.editor_sql import parse_editor_sql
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

    COLLECTION_SQL = "SELECT * FROM {table}"
    can_transform_sql = staticmethod(can_transform_sql)
    workspace_sql = staticmethod(workspace_sql)

    def __init__(self, config: AppConfig, *, store=None, runner: CommandRunner | None = None,
                 parser: OutputReader | None = None, database: MetadataDatabase | None = None) -> None:
        self.config = config
        self.database = database if database is not None else MetadataDatabase(config.metadata_database)
        self.metadata = MetadataRepository(self.database)
        self._runner = runner if runner is not None else SubprocessRunner()
        self._parser = parser if parser is not None else OutputParser()
        self._store = store if store is not None else DuckDBStore()
        self._collected_tables = {}
        self._collection = CollectionService(self.metadata, self._store, self._runner, self._parser)
        self._preview = PreviewReader(self._parser, config.query_policy.preview_rows)

    def preview(self, preset: Preset, cancel: threading.Event | None = None) -> CollectionPreview:
        """Execute the supplied definition and parse it without changing storage."""
        cancellation = cancel if cancel is not None else threading.Event()
        started = time.monotonic()
        preset = preset.bind()
        rules = self._parser.load_rules(preset)
        output = self._runner.run(preset.command, cancellation, allow_nonzero=True)
        stdout = output.stdout.decode(preset.encoding, errors="replace")
        stderr = output.stderr.decode(preset.encoding, errors="replace")
        if output.return_code:
            return CollectionPreview(stdout, stderr, (), (), (), 0, time.monotonic() - started,
                                     tr("collection.preview_exit").format(code=output.return_code),
                                     return_code=output.return_code)
        return self._preview.render(preset, output.stdout, stdout, stderr, rules, started)

    def reinterpret(self, preset: Preset, previous: CollectionPreview) -> CollectionPreview:
        return self._preview.reinterpret(preset, previous)

    def save_preset(self, preset: Preset) -> Preset:
        if preset.storage.mode != StorageMode.MEMORY:
            raise CdwError(ErrorCode.INVALID_PRESET)
        self._parser.load_rules(preset)
        self._check_owner(preset)
        self.metadata.save_preset(preset)
        return preset

    def load_appearance(self) -> AppearanceSettings:
        return self.metadata.load_appearance()

    def save_appearance(self, settings: AppearanceSettings) -> None:
        self.metadata.save_appearance(settings)

    def list_presets(self) -> list[Preset]:
        return self.metadata.list_presets()

    def preset_choices(self):
        return self.metadata.preset_choices()

    def home_summary(self):
        return self.metadata.home_summary(DEFAULT_HISTORY_LIMIT)

    def run_details(self, run_id: str) -> RunRecord:
        return self.metadata.run_details(run_id)

    def get_preset(self, preset_id: str) -> Preset:
        return self.metadata.get_preset(preset_id)

    def list_runs(self, limit: int = DEFAULT_HISTORY_LIMIT) -> list[RunRecord]:
        return self.metadata.list_runs(limit)

    def last_success(self, preset_id: str) -> RunRecord | None:
        return self.metadata.last_success(preset_id)

    def recover(self) -> None:
        self._collection.recover()

    def collect(self, preset_id: str, cancel: threading.Event | None = None,
                on_progress: Callable[[Progress], None] | None = None, *, parameters=None,
                table_name=None, extra_arguments=()) -> CollectionResult:
        preset = self.get_preset(preset_id).bind(parameters, table_name, extra_arguments=extra_arguments)
        return self.collect_definition(preset, cancel, on_progress)

    def _check_owner(self, preset):
        owner = self._collected_tables.get(preset.table_name.casefold())
        if owner and owner != preset.id:
            raise CdwError(ErrorCode.PRESET_CONFLICT, tr("args.conflict"))

    def collect_definition(self, preset: Preset, cancel: threading.Event | None = None,
                           on_progress: Callable[[Progress], None] | None = None) -> CollectionResult:
        """Run one captured definition even if the saved preset is edited later."""
        preset = preset.bind()
        if preset.storage.mode != StorageMode.MEMORY:
            raise CdwError(ErrorCode.INVALID_PRESET)
        self._check_owner(preset)
        name = preset.table_name.casefold()
        if any(s.id != preset.id and s.storage.mode == StorageMode.MEMORY and s.table_name.casefold() == name
               for s in self.metadata.workspace_sources()):
            raise CdwError(ErrorCode.PRESET_CONFLICT, tr("args.conflict"))
        result = self._collection.collect(preset, cancel, on_progress)
        self._collected_tables[name] = preset.id
        return result

    def query(self, preset_id: str, sql: str, cancel: threading.Event | None = None) -> QueryResult:
        return self._store.query(self.get_preset(preset_id).storage, sql, self.config.query_policy, cancel)

    def list_tables(self, preset_id: str) -> list[TableInfo]:
        return self._store.tables(self.get_preset(preset_id).storage)

    def query_workspace(self, preset_id: str | None, sql: str, cancel: threading.Event | None = None) -> QuerySnapshot:
        target, sources = self._workspace(preset_id)
        return self._store.query_workspace(target, sql, sources, cancel)

    def run_editor_sql(self, preset_id, sql, cancel=None, *, sheets=()):
        statement = parse_editor_sql(sql)
        target, sources = self._workspace(preset_id)
        return self._store.editor_query(target, sql, sources, cancel, sheets=sheets, statement=statement)

    def workspace_columns(self, preset_id, sql, cancel=None, *, sheets=()):
        target, sources = self._workspace(preset_id)
        return self._store.editor_query(target, sql, sources, cancel, sheets=sheets, columns=True)

    def _workspace(self, preset_id):
        sources = self.metadata.workspace_sources()
        target = next((s.storage for s in sources if s.id == preset_id), None)
        if preset_id and target is None:
            raise CdwError(ErrorCode.NOT_FOUND, preset_id)
        return target, sources

    def database_tables(self, path):
        return self._store.database_tables(path)

    def create_database(self, path):
        return self._store.create_database(path, (self.config.metadata_database,))

    def schema_destination(self, path):
        return self._store.schema_destination(path)

    def schema_tables(self, path):
        return self._store.schema_tables(path)

    def table_schema(self, path, name, *, allow_unmanaged=False):
        return self._store.table_schema(path, name, allow_unmanaged=allow_unmanaged)

    stage_schema_sql = staticmethod(parse_schema_sql)

    def save_schema(self, path, schema, previous=None):
        protected = (self.config.metadata_database,)
        if previous and previous.name != schema.name:
            with self.metadata.renaming_table(path, previous, schema.name):
                return self._store.save_schema(path, schema, previous, protected)
        return self._store.save_schema(path, schema, previous, protected)

    def table_count(self, path, name):
        return self._store.table_count(path, name)

    def table_stamp(self, path, name):
        return self._store.table_stamp(path, name)

    def upload_sheet(self, snapshot, grid, indices, upload):
        return self._store.upload_sheet(snapshot, grid, indices, upload, (self.config.metadata_database,))

    def upload_result(self, snapshot_id, target, row_indices=None, *, revision=None):
        return self._store.upload_result(snapshot_id, target, row_indices, (self.config.metadata_database,), revision)

    def attach_database(self, path):
        return self._store.attach_database(path, self.config.metadata_database)

    def detach_database(self, path):
        return self._store.detach_database(path)

    def linked_tables(self, path) -> list[WorkspaceTable]:
        return self._store.linked_tables(path)

    def pivot_result(self, snapshot_id, indices, step, cancel=None):
        return self._store.pivot_result(snapshot_id, indices, step, cancel)

    def read_database(self, path, schema, name, cancel):
        return self._store.read_database(path, schema, name, cancel)

    def save_database(self, snapshot_id, path, name, mode, row_indices=None, keys=None):
        return self._store.save_database(snapshot_id, path, name, mode, row_indices, (self.config.metadata_database,), keys)

    def execute_change(self, preset_id, sql):
        target, sources = self._workspace(preset_id)
        count = self._store.execute_change(target, sql, sources)
        if count is None and self._collected_tables:
            self.workspace_tables()
        return count

    def stage_grid(self, grid, indices=None):
        return self._store.stage_grid(grid, indices)

    def save_grid(self, snapshot, grid):
        return self._store.save_grid(snapshot, grid)

    def upload_grid(self, grid, target, indices, revision):
        return self._store.upload_grid(grid, target, indices, (self.config.metadata_database,), revision)

    def transform_sheet(self, grid, **options):
        return self._store.transform_sheet(grid, **options)

    def save_edits(self, snapshot_id, edits):
        return self._store.save_edits(snapshot_id, edits)

    def collection_snapshot(self, preset: Preset, cancel: threading.Event | None = None) -> QuerySnapshot:
        """Read the exact target used by a completed collection."""
        return self._store.query_workspace(preset.storage, self.COLLECTION_SQL.format(table=preset.qualified_table), [preset], cancel)

    def workspace_tables(self) -> list[WorkspaceTable]:
        tables = self._store.workspace_tables(self.metadata.workspace_sources(include_updates=True))
        if not self._collected_tables:
            return tables
        present = set()
        for i, table in enumerate(tables):
            if table.storage_mode == StorageMode.MEMORY and table.schema_name == "source":
                key = table.display_name.casefold()
                present.add(key)
                if owner := self._collected_tables.get(key):
                    tables[i] = replace(table, preset_id=owner)
        for key in self._collected_tables.keys() - present:
            self._collected_tables.pop(key, None)
        return tables

    def workspace_definition(self, table: WorkspaceTable):
        return self._store.workspace_definition(table)

    def result_count(self, snapshot_id):
        return self._store.result_count(snapshot_id)

    def result_snapshot(self, snapshot_id: str, row_indices: tuple[int, ...] | None = None) -> QueryResult:
        return self._store.result_snapshot(snapshot_id, row_indices)

    def export_result(self, snapshot_id: str, path: str | Path, format: str,
                      delimiter: str = DEFAULT_EXPORT_DELIMITER, row_indices: tuple[int, ...] | None = None) -> str:
        protected = (self.config.metadata_database, *(preset.storage.key for preset in self.metadata.workspace_sources() if preset.storage.mode is StorageMode.FILE))
        return self._store.export_result(snapshot_id, path, format, delimiter, row_indices, protected)

    def clipboard(self, snapshot_id: str, row_indices: tuple[int, ...] | None = None) -> tuple[str, str]:
        return self._store.clipboard(snapshot_id, row_indices)

    def copy_result(self, snapshot_id: str, format: str, row_indices: tuple[int, ...] | None = None) -> str:
        return self._store.copy_result(snapshot_id, format, row_indices)

    def release_result(self, snapshot_id: str) -> None:
        self._store.release_result(snapshot_id)

    def interrupt_query(self, cancel: threading.Event | None = None) -> None:
        self._store.interrupt(cancel)

    def close(self) -> None:
        self._store.close()
