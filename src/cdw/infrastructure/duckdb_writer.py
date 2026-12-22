"""Atomic replacement and append of collected tables with unit metadata."""

from contextlib import contextmanager
import json

import duckdb

from cdw.domain.contracts import CdwError, ErrorCode, Preset, SOURCE_SCHEMA, StorageTarget, WriteMode
from cdw.domain.parsing import ColumnUnit
from cdw.i18n import tr
from cdw.infrastructure.duckdb_session import COMMIT_TABLE, EXISTS_SQL, DuckDBSession, qualified, quote_literal, quote_identifier
from cdw.infrastructure.frame_adapter import input_table
from cdw.infrastructure.unique_keys import write_rows


class CollectionWriter:
    INPUT_RELATION = "_cdw_input_frame"
    BEGIN_SQL = "BEGIN TRANSACTION"
    COMMIT_SQL = "COMMIT"
    ROLLBACK_SQL = "ROLLBACK"
    DESCRIBE_SQL = "DESCRIBE SELECT * FROM {table}"
    REPLACE_SQL = "CREATE OR REPLACE TABLE {table} AS SELECT * FROM {input}"
    UNIT_PREFIX = "cdw.unit:"
    UNIT_COMMENTS_SQL = """SELECT column_name, comment FROM duckdb_columns()
        WHERE database_name=current_database() AND schema_name=? AND table_name=? AND starts_with(comment, ?)"""
    COUNT_SQL = "SELECT count(*) FROM {table}"
    MARK_COMMIT_SQL = f"INSERT INTO {COMMIT_TABLE} VALUES (?, ?, ?)"
    FIND_COMMIT_SQL = f"SELECT inserted_rows,total_rows FROM {COMMIT_TABLE} WHERE run_id=?"

    def __init__(self, session: DuckDBSession):
        self._session = session

    @contextmanager
    def _transaction(self, connection, frame):
        connection.register(self.INPUT_RELATION, input_table(frame))
        try:
            connection.execute(self.BEGIN_SQL)
            try:
                yield
                connection.execute(self.COMMIT_SQL)
            except BaseException:
                connection.execute(self.ROLLBACK_SQL)
                raise
        finally:
            connection.unregister(self.INPUT_RELATION)

    def _validate_append(self, connection, table, name, comments):
        def schema(relation):
            return [(row[0], row[1]) for row in connection.execute(
                self.DESCRIBE_SQL.format(table=relation)).fetchall()]

        if schema(table) != schema(self.INPUT_RELATION):
            raise CdwError(ErrorCode.SCHEMA_MISMATCH)
        previous = dict(connection.execute(self.UNIT_COMMENTS_SQL, [SOURCE_SCHEMA, name, self.UNIT_PREFIX]).fetchall())
        if previous != comments:
            raise CdwError(ErrorCode.SCHEMA_MISMATCH, tr("units.append_mismatch"))

    def write(self, preset: Preset, frame, run_id: str,
              units: tuple[ColumnUnit, ...] = ()) -> tuple[int, int]:
        table = qualified(SOURCE_SCHEMA, preset.table_name)
        comments = {u.column: self.UNIT_PREFIX + json.dumps([u.category, u.unit], ensure_ascii=False)
                    for u in units if u.converted and u.unit}
        try:
            connection = self._session.connection(preset.storage)
            with self._transaction(connection, frame):
                append = preset.write_mode is WriteMode.APPEND and connection.execute(
                    EXISTS_SQL, [SOURCE_SCHEMA, preset.table_name]).fetchone()[0]
                if append:
                    self._validate_append(connection, table, preset.table_name, comments)
                else:
                    sql = self.REPLACE_SQL.format(table=table, input=self.INPUT_RELATION)
                    connection.execute(sql + (" LIMIT 0" if preset.unique_columns else ""))
                    for column, comment in comments.items():
                        connection.execute(f"COMMENT ON COLUMN {table}.{quote_identifier(column)} IS {quote_literal(comment)}")
                if append or preset.unique_columns:
                    inserted = write_rows(connection, preset, table, frame.columns, self.INPUT_RELATION)
                    total = connection.execute(self.COUNT_SQL.format(table=table)).fetchone()[0]
                else:
                    inserted = total = frame.height
                connection.execute(self.MARK_COMMIT_SQL, [run_id, inserted, total])
            self._session.mark_updated(preset.storage, SOURCE_SCHEMA, preset.table_name)
            return inserted, total
        except duckdb.Error as exc:
            raise CdwError(ErrorCode.STORAGE_FAILED, str(exc)) from exc

    def committed(self, target: StorageTarget, run_id: str) -> tuple[int, int] | None:
        try:
            return self._session.connection(target, create=False).execute(self.FIND_COMMIT_SQL, [run_id]).fetchone()
        except (OSError, duckdb.Error) as exc:
            raise CdwError(ErrorCode.STORAGE_FAILED, str(exc)) from exc
