"""Atomic replacement of collected tables with unit metadata."""

from contextlib import contextmanager
import json

import duckdb

from cdw.domain.contracts import CdwError, ErrorCode, Preset, SOURCE_SCHEMA, StorageTarget
from cdw.domain.parsing import ColumnUnit
from cdw.domain.sql_names import catalog_name
from cdw.infrastructure.duckdb_session import (
    COMMIT_TABLE, MEMORY_TARGET, DuckDBSession, qualified, quote_literal, quote_identifier, transaction,
)
from cdw.infrastructure.frame_adapter import input_table


class CollectionWriter:
    INPUT_RELATION = "_cdw_input_frame"
    REPLACE_SQL = "CREATE OR REPLACE TABLE {table} AS SELECT * FROM {input}"
    UNIT_PREFIX = "cdw.unit:"
    MARK_COMMIT_SQL = f"INSERT INTO {COMMIT_TABLE} VALUES (?, ?, ?)"
    FIND_COMMIT_SQL = f"SELECT inserted_rows,total_rows FROM {COMMIT_TABLE} WHERE run_id=?"

    def __init__(self, session: DuckDBSession):
        self._session = session

    @contextmanager
    def _transaction(self, connection, frame):
        connection.register(self.INPUT_RELATION, input_table(frame))
        try:
            with transaction(connection):
                yield
        finally:
            connection.unregister(self.INPUT_RELATION)

    def write(self, preset: Preset, frame, run_id: str,
              units: tuple[ColumnUnit, ...] = ()) -> tuple[int, int]:
        table = qualified(catalog_name(preset.storage.key), SOURCE_SCHEMA, preset.table_name)
        comments = {u.column: self.UNIT_PREFIX + json.dumps([u.category, u.unit], ensure_ascii=False)
                    for u in units if u.converted and u.unit}
        try:
            connection = self._session.connection(preset.storage)
            with self._transaction(connection, frame):
                connection.execute(self.REPLACE_SQL.format(table=table, input=self.INPUT_RELATION))
                for column, comment in comments.items():
                    connection.execute(f"COMMENT ON COLUMN {table}.{quote_identifier(column)} IS {quote_literal(comment)}")
                inserted = total = frame.height
                connection.execute(self.MARK_COMMIT_SQL, [run_id, inserted, total])
            self._session.mark_updated(preset.storage, SOURCE_SCHEMA, preset.table_name)
            return inserted, total
        except duckdb.Error as exc:
            raise CdwError(ErrorCode.STORAGE_FAILED, str(exc)) from exc

    def edit_working(self, names, rename_to):
        db = self._session.connection(MEMORY_TARGET)
        try:
            with transaction(db):
                for name in names:
                    table = qualified("memory", SOURCE_SCHEMA, name)
                    if rename_to:
                        db.execute(f"ALTER TABLE {table} RENAME TO {quote_identifier(rename_to)}")
                    else:
                        db.execute(f"DROP TABLE {table}")
            if rename_to:
                self._session.mark_updated(MEMORY_TARGET, SOURCE_SCHEMA, rename_to)
        except duckdb.Error as exc:
            raise CdwError(ErrorCode.STORAGE_FAILED, str(exc)) from exc

    def publish(self, outputs, cancel):
        """Publish only requested outputs, atomically and without replacing another snapshot."""
        db = self._session.connection(MEMORY_TARGET)
        try:
            with transaction(db):
                for name, _, data, units in outputs:
                    if cancel.is_set():
                        raise CdwError(ErrorCode.CANCELLED)
                    table = qualified("memory", SOURCE_SCHEMA, name)
                    db.register(self.INPUT_RELATION, data)
                    try:
                        db.execute(f"CREATE TABLE {table} AS SELECT * FROM {self.INPUT_RELATION}")
                    finally:
                        db.unregister(self.INPUT_RELATION)
                    for unit in units:
                        if unit.converted and unit.unit:
                            comment = self.UNIT_PREFIX + json.dumps([unit.category, unit.unit], ensure_ascii=False)
                            db.execute(f"COMMENT ON COLUMN {table}.{quote_identifier(unit.column)} IS {quote_literal(comment)}")
                if cancel.is_set():
                    raise CdwError(ErrorCode.CANCELLED)
            for name, *_ in outputs:
                self._session.mark_updated(MEMORY_TARGET, SOURCE_SCHEMA, name)
        except duckdb.Error as exc:
            if cancel.is_set():
                raise CdwError(ErrorCode.CANCELLED) from exc
            raise CdwError(ErrorCode.STORAGE_FAILED, str(exc)) from exc

    def release_receipt(self, run_id):
        try:
            db = self._session.connection(MEMORY_TARGET, create=False)
            db.execute(f"DELETE FROM {COMMIT_TABLE} WHERE run_id=?", [run_id])
        except (OSError, duckdb.Error) as exc:
            raise CdwError(ErrorCode.STORAGE_FAILED, str(exc)) from exc

    def committed(self, target: StorageTarget, run_id: str) -> tuple[int, int] | None:
        try:
            return self._session.connection(target, create=False).execute(self.FIND_COMMIT_SQL, [run_id]).fetchone()
        except (OSError, duckdb.Error) as exc:
            raise CdwError(ErrorCode.STORAGE_FAILED, str(exc)) from exc
