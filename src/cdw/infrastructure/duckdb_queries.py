"""Validate read-only queries and keep workspace snapshots in the session's memory catalog."""

from contextlib import contextmanager
from dataclasses import dataclass, replace
import json
import threading
import time
from uuid import uuid4

import duckdb

from cdw.domain.contracts import (
    CdwError, ErrorCode, Preset, QueryPolicy, QueryResult, StorageMode, StorageTarget,
    TABLE_NAME_PATTERN, VALIDATION_MESSAGES,
)
from cdw.domain.workspace import QuerySnapshot, WorkspaceSource, WorkspaceTable
from cdw.i18n import tr
from cdw.infrastructure.duckdb_session import (
    DuckDBSession, EXISTS_SQL, MAIN_SCHEMA, MEMORY_CATALOG, MEMORY_TARGET, RESULT_SCHEMA,
    display_qualified, qualified, quote_identifier, utc_now,
)
from cdw.infrastructure.duckdb_types import column_kind


def _check_cancel(cancel: threading.Event | None) -> None:
    if cancel is not None and cancel.is_set():
        raise CdwError(ErrorCode.CANCELLED)


def _fetch(cursor, started, cancel, limit=None) -> QueryResult:
    description = cursor.description
    rows = cursor.fetchall() if limit is None else cursor.fetchmany(limit + 1)
    _check_cancel(cancel)
    truncated = limit is not None and len(rows) > limit
    if truncated:
        rows.pop()
    types = tuple(str(item[1]) for item in description)
    return QueryResult(
        columns=tuple(item[0] for item in description), types=types,
        kinds=tuple(column_kind(dtype) for dtype in types), rows=tuple(rows),
        truncated=truncated, elapsed_seconds=time.monotonic() - started,
    )


@dataclass(frozen=True)
class _SnapshotState:
    snapshot: QuerySnapshot
    table: str
    index_column: str


@dataclass(frozen=True)
class ResultSelection:
    original: QueryResult
    sql: str
    parameters: tuple[str, ...] = ()

    def read(self, connection) -> QueryResult:
        rows = connection.execute(self.sql, self.parameters).fetchall()
        return replace(self.original, rows=tuple(rows))


class SnapshotStore:
    SNAPSHOT_TABLE_PREFIX = "result_"
    SNAPSHOT_INDEX_PREFIX = "_cdw_row_"
    QUERY_VIEW_PREFIX = "_cdw_query_"
    INVALID_SELECTION = tr('infrastructure.duckdb_store.invalid_selection')
    MISSING_RESULT = tr('infrastructure.duckdb_store.missing_result')
    MEMORY_NAME_CONFLICT = tr('infrastructure.duckdb_store.memory_name_conflict')

    def __init__(self, session: DuckDBSession):
        self._session = session
        self._snapshots: dict[str, _SnapshotState] = {}

    def create(self, relation, title, started, cancel) -> QuerySnapshot:
        connection = self._session.engine
        snapshot_id = uuid4().hex
        table = qualified(MEMORY_CATALOG, RESULT_SCHEMA, self.SNAPSHOT_TABLE_PREFIX + snapshot_id)
        view = quote_identifier(self.QUERY_VIEW_PREFIX + snapshot_id)
        index_column = self.SNAPSHOT_INDEX_PREFIX + snapshot_id
        columns = {name.lower() for name in relation.columns}
        while index_column.lower() in columns:
            index_column += "_"
        index = quote_identifier(index_column)
        # A persistent view would modify the selected source database.
        connection.execute(f"CREATE TEMP VIEW {view} AS {relation.sql_query()}")
        created = False
        try:
            try:
                connection.execute(f"CREATE TABLE {table} AS SELECT row_number() OVER () - 1 AS {index}, * FROM {view}")
                created = True
            finally:
                connection.execute(f"DROP VIEW IF EXISTS {view}")
            cursor = connection.execute(f"SELECT * EXCLUDE ({index}) FROM {table} ORDER BY {index}")
            result = _fetch(cursor, started, cancel)
            snapshot = QuerySnapshot(snapshot_id, title, result, utc_now())
            self._snapshots[snapshot_id] = _SnapshotState(snapshot, table, index_column)
            return snapshot
        finally:
            if created and snapshot_id not in self._snapshots:
                connection.execute(f"DROP TABLE IF EXISTS {table}")

    def selection(self, snapshot_id: str, row_indices: tuple[int, ...] | None = None) -> ResultSelection:
        self._session.check_thread()
        state = self._snapshots.get(snapshot_id)
        if state is None:
            raise CdwError(ErrorCode.NOT_FOUND, self.MISSING_RESULT)
        columns = ", ".join("s." + quote_identifier(name) for name in state.snapshot.result.columns)
        index = quote_identifier(state.index_column)
        if row_indices is None:
            return ResultSelection(state.snapshot.result, f"SELECT {columns} FROM {state.table} s ORDER BY s.{index}")
        row_count = len(state.snapshot.result.rows)
        if not isinstance(row_indices, (tuple, list)) or any(
                type(row) is not int or not 0 <= row < row_count for row in row_indices):
            raise CdwError(ErrorCode.INVALID_QUERY, self.INVALID_SELECTION)
        sql = (f"SELECT {columns} FROM UNNEST(?::BIGINT[]) WITH ORDINALITY AS chosen(row_index, position) "
               f"JOIN {state.table} s ON s.{index}=chosen.row_index ORDER BY chosen.position")
        # Pass one scalar rather than a nested Python list. DuckDB's Python
        # sequence adapter probes optional array modules for its elements;
        # that can stall a fresh GUI worker before any Arrow-based collection.
        # Native BIGINT[] parsing keeps selection/order independent of imports.
        return ResultSelection(state.snapshot.result, sql, (json.dumps(row_indices),))

    def result_snapshot(self, snapshot_id: str, row_indices: tuple[int, ...] | None = None) -> QueryResult:
        return self.selection(snapshot_id, row_indices).read(self._session.engine)

    def save_result_table(self, snapshot_id: str, name: str, row_indices: tuple[int, ...] | None = None) -> WorkspaceTable:
        if not isinstance(name, str) or TABLE_NAME_PATTERN.fullmatch(name) is None:
            raise CdwError(ErrorCode.INVALID_PRESET, VALIDATION_MESSAGES["table"])
        selection = self.selection(snapshot_id, row_indices)
        connection = self._session.connection(MEMORY_TARGET, create=False)
        if connection.execute(EXISTS_SQL, [MAIN_SCHEMA, name]).fetchone()[0]:
            raise CdwError(ErrorCode.PRESET_CONFLICT, self.MEMORY_NAME_CONFLICT)
        try:
            table = qualified(MEMORY_CATALOG, MAIN_SCHEMA, name)
            connection.execute(f"CREATE TABLE {table} AS {selection.sql}", selection.parameters)
        except duckdb.Error as exc:
            raise CdwError(ErrorCode.STORAGE_FAILED, str(exc)) from exc
        updated = self._session.mark_updated(MEMORY_TARGET, MAIN_SCHEMA, name)
        fields = tuple(zip(selection.original.columns, selection.original.types))
        return WorkspaceTable(display_qualified(MEMORY_CATALOG, name), StorageMode.MEMORY, updated,
                              fields, MEMORY_TARGET.key, display_name=name)

    def release_result(self, snapshot_id: str) -> None:
        self._session.check_thread()
        state = self._snapshots.get(snapshot_id)
        if state is not None:
            self._session.engine.execute(f"DROP TABLE IF EXISTS {state.table}")
            del self._snapshots[snapshot_id]

    def clear(self) -> None:
        self._snapshots.clear()


class QueryExecutor:
    ALLOWED_QUERY_TYPES = frozenset({"SELECT"})
    NO_SOURCE_TITLE = tr('common.result')

    def __init__(self, session: DuckDBSession, snapshots: SnapshotStore):
        self._session = session
        self._snapshots = snapshots

    @contextmanager
    def _query(self, target, sql, cancel, sources=None):
        started = time.monotonic()
        try:
            connection = (self._session.connection(target, create=False) if sources is None
                          else self._session.workspace_connection(target, sources))
            statements = connection.extract_statements(sql)
            if len(statements) != 1 or statements[0].type.name not in self.ALLOWED_QUERY_TYPES:
                raise CdwError(ErrorCode.INVALID_QUERY)
            _check_cancel(cancel)
            yield connection, started
        except duckdb.InterruptException as exc:
            raise CdwError(ErrorCode.CANCELLED) from exc
        except duckdb.Error as exc:
            raise CdwError(ErrorCode.QUERY_FAILED, str(exc)) from exc

    @staticmethod
    def _query_title(connection, sql: str) -> str:
        def source_name(node):
            if not isinstance(node, dict):
                return None
            if node.get("type") == "BASE_TABLE":
                return node.get("table_name")
            if node.get("type") == "TABLE_FUNCTION":
                return node.get("function", {}).get("function_name")
            # Outer FROM wins over sources inside CTE definitions.
            for key in ("from_table", "left", "subquery", "node", "query"):
                found = source_name(node.get(key))
                if found:
                    return found
            return None
        try:
            parsed = json.loads(connection.execute("SELECT json_serialize_sql(?)", [sql]).fetchone()[0])
            return source_name(parsed["statements"][0]["node"]) or QueryExecutor.NO_SOURCE_TITLE
        except (duckdb.Error, ValueError, KeyError, IndexError, TypeError):
            return QueryExecutor.NO_SOURCE_TITLE

    def query(self, target: StorageTarget, sql: str, policy: QueryPolicy,
              cancel: threading.Event | None = None) -> QueryResult:
        with self._query(target, sql, cancel) as (connection, started):
            return _fetch(connection.execute(sql), started, cancel, policy.preview_rows)

    def query_workspace(self, target: StorageTarget | None, sql: str, presets: list[WorkspaceSource | Preset],
                        cancel: threading.Event | None = None) -> QuerySnapshot:
        with self._query(target, sql, cancel, presets) as (connection, started):
            title = self._query_title(connection, sql)
            return self._snapshots.create(connection.sql(sql), title, started, cancel)
