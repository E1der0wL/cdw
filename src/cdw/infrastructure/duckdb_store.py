"""Public DuckDB adapter. All collaborators share a single session."""

from contextlib import contextmanager
from dataclasses import replace
import os
from pathlib import Path
import tempfile
import threading
from uuid import uuid4

import duckdb

from cdw.domain.contracts import CdwError, ErrorCode, Preset, QueryPolicy, QueryResult, StorageTarget, TableInfo, WriteMode
from cdw.domain.parsing import ColumnUnit
from cdw.domain.workspace import CopyFormat, DEFAULT_EXPORT_DELIMITER, ExportFormat, QuerySnapshot, WorkspaceSource, WorkspaceTable
from cdw.i18n import tr
from cdw.infrastructure.database_files import DatabaseFiles
from cdw.infrastructure.duckdb_mutations import _target, execute_change
from cdw.infrastructure.duckdb_queries import QueryExecutor, ResultSelection, SnapshotStore
from cdw.infrastructure.duckdb_session import DuckDBSession, MAIN_SCHEMA, qualified, quote_literal, quote_identifier
from cdw.infrastructure.duckdb_writer import CollectionWriter
from cdw.infrastructure.table_schema import workspace_definition
from cdw.infrastructure.result_exports import EXPORT_ENCODING, TEXT_DELIMITER, csv_text, html_text, json_text, validate_delimiter


class ResultExporter:
    EXPORT_CATALOG_PREFIX = "_cdw_export_"
    EXPORT_TABLE_NAME = "result"
    EXPORT_TEMP_PREFIX = ".cdw-export-"
    PROTECTED_EXPORT_PATH = tr('infrastructure.duckdb_store.protected_export_path')
    INVALID_EXPORT_FORMAT = tr('infrastructure.duckdb_store.invalid_export_format')

    def __init__(self, session: DuckDBSession, snapshots: SnapshotStore):
        self._session = session
        self._snapshots = snapshots

    @contextmanager
    def _atomic_output(self, destination, protected_paths):
        for protected in (*protected_paths, *self._session.file_paths()):
            candidate = Path(protected).resolve()
            if destination == candidate or (destination.exists() and candidate.exists() and destination.samefile(candidate)):
                raise CdwError(ErrorCode.STORAGE_FAILED, self.PROTECTED_EXPORT_PATH)
        destination.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=self.EXPORT_TEMP_PREFIX, suffix=destination.suffix, dir=destination.parent)
        os.close(descriptor)
        temporary = Path(temporary_name)
        try:
            yield temporary
            os.replace(temporary, destination)
        finally:
            temporary.unlink(missing_ok=True)
            Path(str(temporary) + ".wal").unlink(missing_ok=True)

    def _write_database(self, temporary: Path, selection: ResultSelection) -> None:
        temporary.unlink()
        catalog = self.EXPORT_CATALOG_PREFIX + uuid4().hex
        connection = self._session.engine
        connection.execute(f"ATTACH {quote_literal(str(temporary))} AS {quote_identifier(catalog)}")
        try:
            table = qualified(catalog, MAIN_SCHEMA, self.EXPORT_TABLE_NAME)
            connection.execute(f"CREATE TABLE {table} AS {selection.sql}", selection.parameters)
        finally:
            connection.execute(f"DETACH {quote_identifier(catalog)}")

    def clipboard(self, snapshot_id, row_indices=None):
        result = self._snapshots.result_snapshot(snapshot_id, row_indices)
        return csv_text(result, TEXT_DELIMITER), html_text(result)

    def copy_result(self, snapshot_id: str, format: str, row_indices: tuple[int, ...] | None = None) -> str:
        try:
            kind = CopyFormat(format)
        except ValueError as exc:
            raise CdwError(ErrorCode.INVALID_PRESET, self.INVALID_EXPORT_FORMAT) from exc
        result = self._snapshots.result_snapshot(snapshot_id, row_indices)
        return csv_text(result, TEXT_DELIMITER) if kind is CopyFormat.TEXT else html_text(result)

    def export_result(self, snapshot_id: str, path: str | Path, format: str, delimiter: str = DEFAULT_EXPORT_DELIMITER,
                      row_indices: tuple[int, ...] | None = None, protected_paths=()) -> str:
        selection = self._snapshots.selection(snapshot_id, row_indices)
        try:
            kind = ExportFormat(format)
            if kind is ExportFormat.CSV:
                validate_delimiter(delimiter)
            destination = Path(path).expanduser().resolve()
            with self._atomic_output(destination, protected_paths) as temporary:
                if kind is ExportFormat.DUCKDB:
                    self._write_database(temporary, selection)
                else:
                    result = selection.read(self._session.engine)
                    payload = csv_text(result, delimiter) if kind is ExportFormat.CSV else json_text(result)
                    temporary.write_text(payload, encoding=EXPORT_ENCODING, newline="")
            return str(destination)
        except (OSError, ValueError, duckdb.Error) as exc:
            raise CdwError(ErrorCode.STORAGE_FAILED, str(exc)) from exc


class DuckDBStore:
    def __init__(self) -> None:
        self._session = DuckDBSession()
        self._writer = CollectionWriter(self._session)
        self._files = DatabaseFiles(self._session)
        self._snapshots = SnapshotStore(self._session)
        self._queries = QueryExecutor(self._session, self._snapshots)
        self._exporter = ResultExporter(self._session, self._snapshots)

    def write(self, preset: Preset, frame, run_id: str,
              units: tuple[ColumnUnit, ...] = ()) -> tuple[int, int]:
        return self._writer.write(preset, frame, run_id, units)

    def release_receipt(self, run_id):
        self._writer.release_receipt(run_id)

    def committed(self, target: StorageTarget, run_id: str) -> tuple[int, int] | None:
        return self._writer.committed(target, run_id)

    def query(self, target: StorageTarget, sql: str, policy: QueryPolicy,
              cancel: threading.Event | None = None) -> QueryResult:
        return self._queries.query(target, sql, policy, cancel)

    def query_workspace(self, target: StorageTarget | None, sql: str, presets: list[WorkspaceSource | Preset],
                        cancel: threading.Event | None = None) -> QuerySnapshot:
        return self._queries.query_workspace(target, sql, presets, cancel)

    def editor_query(self, target, sql, sources, cancel=None, **options):
        return self._queries.editor_query(target, sql, sources, cancel, **options)

    def edit_working(self, names, rename_to):
        self._writer.edit_working(names, rename_to)

    def publish_tables(self, outputs, *, cancel):
        self._writer.publish(outputs, cancel)

    def working_arrow(self, table, sheet, *, cancel):
        from cdw.infrastructure.sheet_store import materialize
        from cdw.infrastructure.duckdb_session import MEMORY_TARGET

        db = self._session.connection(MEMORY_TARGET)
        if sheet is None:
            return db.execute(f"SELECT * FROM {table.quoted_name}").fetch_arrow_table()

        if not sheet.grid.dirty and self._snapshots.state(sheet.snapshot.id):
            selection = self._snapshots.selection(sheet.snapshot.id, None)
            return db.execute(selection.sql, selection.parameters).fetch_arrow_table()

        def check():
            if cancel.is_set():
                raise CdwError(ErrorCode.CANCELLED)

        name = quote_identifier("_cdw_copy_" + uuid4().hex)
        ordinal = quote_identifier("_row_" + uuid4().hex)
        try:
            materialize(db, name, ordinal, sheet.grid, check_cancel=check)
            return db.execute(f"SELECT * EXCLUDE ({ordinal}) FROM {name} ORDER BY {ordinal}").fetch_arrow_table()
        finally:
            db.execute(f"DROP TABLE IF EXISTS temp.main.{name}")

    def source_tables(self, path, *, include_views=False):
        return self._files.source_tables(path, include_views=include_views)

    def database_tables(self, path):
        return self._files.tables(path)

    def create_database(self, path, protected):
        return self._files.create_database(path, protected)

    def schema_destination(self, path):
        return self._files.schema_destination(path)

    def schema_tables(self, path):
        return self._files.schema_tables(path)

    def table_schema(self, path, name, *, allow_unmanaged=False):
        return self._files.table_schema(path, name, allow_unmanaged=allow_unmanaged)

    def save_schema(self, path, schema, previous, protected):
        catalog = self._session.linked_catalog(Path(path).resolve())
        old = None
        if catalog and previous and previous.name != schema.name:
            old = _target(self._session.engine, (catalog, MAIN_SCHEMA, previous.name))
        saved = self._files.save_schema(path, schema, previous, protected)
        if catalog:
            if old:
                self._session.record_change(catalog, MAIN_SCHEMA, old.name, dropped=True)
                self._snapshots.rename_table(old, saved)
            self._session.record_change(catalog, MAIN_SCHEMA, saved.name)
        return saved

    def table_identity(self, path, name):
        return self._files.table_identity(path, name)

    def read_arrow(self, path, schema, name, table_id=""):
        return self._files.read_arrow(path, schema, name, table_id)

    def collect_arrow(self, target, data, protected):
        return self._files.collect_arrow(target, data, protected)

    def table_count(self, path, name):
        return self._files.table_count(path, name)

    def table_stamp(self, path, name):
        return self._files.table_stamp(path, name)

    def upload_sheet(self, snapshot, grid, indices, upload, protected):
        same = (snapshot.upload_file and snapshot.upload_table == upload.target.table
                and Path(snapshot.upload_file) == Path(upload.target.path).resolve())
        origin = snapshot.origin if same else None
        if origin and origin.table_id:
            if upload.target.table_id and upload.target.table_id != origin.table_id:
                raise CdwError(ErrorCode.SCHEMA_MISMATCH, tr("schema.replaced").format(name=origin.table))
            upload = replace(upload, target=replace(upload.target, table_id=origin.table_id))
        if upload.changes_only:
            if not same or grid is None or snapshot.sheet:
                raise CdwError(ErrorCode.INVALID_QUERY, tr("data.read_only"))
            if origin:
                with self._files.edit_source(origin, protected) as (db, catalog):
                    target = _target(db, (catalog, origin.schema, origin.table))
                    if not target:
                        raise CdwError(ErrorCode.NOT_FOUND, origin.table)
                    return self._snapshots.save_grid(snapshot, grid, upload=upload, destination=target)
            return self._snapshots.save_grid(snapshot, grid, upload=upload)
        state = self._snapshots.state(snapshot.id)
        if same:
            if not state or not state.target or state.snapshot.result is not snapshot.result:
                raise CdwError(ErrorCode.STORAGE_FAILED, tr("upload.stale"))
            if upload.target.mode == WriteMode.REPLACE and upload.expected is None:
                upload = replace(upload, expected=self._snapshots.replacement_baseline(state))
        temporary = None
        try:
            if grid is not None:
                temporary = self.stage_grid(grid, indices)
            selection = self._snapshots.selection(temporary or snapshot.id, None if temporary else indices)
            def refresh(db, catalog):
                current = state
                if origin:
                    target = _target(db, (catalog, origin.schema, origin.table))
                    current = replace(state, snapshot=snapshot, target=target)
                return self._snapshots.refresh_uploaded(db, current)

            result = self._files.collect(upload.target, selection.sql, selection.parameters, protected,
                                         upload.revision, upload=upload, refresh=refresh if same else None)
            if same:
                self._snapshots.accept_upload(result)
            return result
        finally:
            if temporary:
                self.release_result(temporary)

    def upload_result(self, snapshot_id, target, row_indices, protected, revision):
        selection = self._snapshots.selection(snapshot_id, row_indices)
        return self._files.collect(target, selection.sql, selection.parameters, protected, revision)

    def upload_grid(self, grid, target, indices, protected, revision):
        identifier = self.stage_grid(grid, indices)
        try:
            return self.upload_result(identifier, target, None, protected, revision)
        finally:
            self.release_result(identifier)

    def attach_database(self, path, protected):
        return self._session.attach_database(path, protected)

    def linked_tables(self, path):
        return self._session.linked_tables(path)

    def linked_paths(self):
        return tuple(p for p in self._session.file_paths() if self._session.linked_catalog(p))

    def detach_database(self, path):
        path = self._session.detach_database(path)
        self._snapshots.detach_database(path)
        return path

    def pivot_result(self, snapshot_id, indices, step, cancel):
        return self._snapshots.pivot(snapshot_id, indices, step, cancel)

    def read_database(self, path, schema, name, cancel):
        return self._files.read(path, schema, name, cancel)

    def save_database(self, snapshot_id, path, name, mode, row_indices, protected, keys=None):
        selection = self._snapshots.selection(snapshot_id, row_indices)
        return self._files.write(path, name, mode, selection.sql, selection.parameters, protected, keys)

    def execute_change(self, target, sql, sources):
        return execute_change(self._session, target, sql, sources)

    def stage_grid(self, grid, indices=None):
        return self._snapshots.stage_grid(grid, indices)

    def save_grid(self, snapshot, grid):
        return self._snapshots.save_grid(snapshot, grid)

    def transform_sheet(self, grid, **options):
        return self._snapshots.transform_sheet(grid, **options)

    def save_edits(self, snapshot_id, edits):
        return self._snapshots.save_edits(snapshot_id, edits)

    def tables(self, target: StorageTarget) -> list[TableInfo]:
        return self._session.tables(target)

    def workspace_tables(self, sources: list[WorkspaceSource]) -> list[WorkspaceTable]:
        return self._session.workspace_tables(sources)

    def workspace_definition(self, table: WorkspaceTable):
        catalog = self._session.workspace_catalog(table)
        try:
            return workspace_definition(self._session.engine, catalog, table)
        except duckdb.Error as exc:
            raise CdwError(ErrorCode.STORAGE_FAILED, str(exc)) from exc

    def interrupt(self, cancel: threading.Event | None = None) -> None:
        self._session.interrupt(cancel)

    def result_count(self, snapshot_id):
        return len(self._snapshots.selection(snapshot_id).original.rows)

    def result_snapshot(self, snapshot_id: str, row_indices: tuple[int, ...] | None = None) -> QueryResult:
        return self._snapshots.result_snapshot(snapshot_id, row_indices)

    def release_result(self, snapshot_id: str) -> None:
        self._snapshots.release_result(snapshot_id)

    def clipboard(self, snapshot_id, row_indices=None):
        return self._exporter.clipboard(snapshot_id, row_indices)

    def copy_result(self, snapshot_id: str, format: str, row_indices: tuple[int, ...] | None = None) -> str:
        return self._exporter.copy_result(snapshot_id, format, row_indices)

    def export_result(self, snapshot_id: str, path: str | Path, format: str, delimiter: str = DEFAULT_EXPORT_DELIMITER,
                      row_indices: tuple[int, ...] | None = None, protected_paths=()) -> str:
        return self._exporter.export_result(snapshot_id, path, format, delimiter, row_indices, protected_paths)

    def close(self) -> None:
        self._session.close()
        self._snapshots.clear()
