"""Validate read-only queries and keep workspace snapshots in the session's memory catalog."""

from contextlib import contextmanager
from dataclasses import dataclass, replace
import json
import threading
import time
from uuid import uuid4

import duckdb

from cdw.domain.contracts import (
    CdwError, ErrorCode, Preset, QueryPolicy, QueryResult, StorageTarget,
)
from cdw.domain.plans import TableStamp
from cdw.domain.sql_names import display_qualified
from cdw.domain.workspace import EditorTables, QuerySnapshot, WorkspaceSource
from cdw.i18n import tr
from cdw.infrastructure.duckdb_session import (
    DuckDBSession, MEMORY_CATALOG, RESULT_SCHEMA,
    qualified, quote_identifier, utc_now,
)
from cdw.infrastructure.duckdb_types import column_kind
from cdw.infrastructure.result_pages import PagedRows, supports_pages
from cdw.infrastructure.plan_sql import grouped
from cdw.infrastructure.duckdb_mutations import Target, editable_source, save_cells, _target
from cdw.infrastructure.editor_sql import execute_staged, sheet_views
from cdw.infrastructure.table_sql import bind_read, stage_table
from cdw.infrastructure.duckdb_session import MEMORY_TARGET, transaction
from cdw.infrastructure.table_schema import check_changes, table_stamp
from cdw.infrastructure.sheet_store import apply_rows, materialize, transform


def _check_cancel(cancel: threading.Event | None) -> None:
    if cancel is not None and cancel.is_set():
        raise CdwError(ErrorCode.CANCELLED)


def fetch_result(cursor, started, cancel, limit=None, *, paged=False) -> QueryResult:
    description = cursor.description
    types = tuple(str(item[1]) for item in description)
    _check_cancel(cancel)
    truncated = False
    if limit is not None:
        batch = cursor.fetchmany(limit + 1)
        truncated = len(batch) > limit
        rows = tuple(batch[:limit])
    elif paged and supports_pages(types):
        rows = PagedRows.from_cursor(cursor, lambda: _check_cancel(cancel))
    else:
        def batches():
            while batch := cursor.fetchmany(4096):
                _check_cancel(cancel)
                yield from batch
        rows = tuple(batches())
    _check_cancel(cancel)
    return _result(tuple(item[0] for item in description), types, rows, started, truncated)


def relation_schema(relation):
    """Bind helper columns and their types without fetching result rows."""
    return dict(zip(relation.columns, map(str, relation.types), strict=True))


def preview_source(db, query, table, started, cancel):
    # A raw source is already an immutable Arrow table in the preview cache.
    # Bind just its metadata instead of scanning and copying the data again.
    relation = db.sql(query)
    types = tuple(map(str, relation.types))
    if supports_pages(types) and relation.columns == table.column_names:
        _check_cancel(cancel)
        return _result(tuple(relation.columns), types, PagedRows.from_table(table), started)
    return fetch_result(db.execute(query), started, cancel, paged=True)


def _result(columns, types, rows, started, truncated=False):
    return QueryResult(
        columns=columns, types=types,
        kinds=tuple(column_kind(dtype) for dtype in types), rows=rows,
        truncated=truncated, elapsed_seconds=time.monotonic() - started,
    )


@dataclass(frozen=True)
class _SnapshotState:
    snapshot: QuerySnapshot
    table: str
    index_column: str
    target: Target | None = None
    complete: bool = False
    baseline: TableStamp | None = None


@dataclass(frozen=True)
class ResultSelection:
    original: QueryResult
    sql: str
    parameters: tuple[str, ...] = ()

    def read(self, connection) -> QueryResult:
        cursor = connection.execute(self.sql, self.parameters)
        result = fetch_result(cursor, time.monotonic(), None, paged=True)
        return replace(self.original, rows=result.rows)


class SnapshotStore:
    SNAPSHOT_TABLE_PREFIX = "result_"
    SNAPSHOT_INDEX_PREFIX = "_cdw_row_"
    QUERY_VIEW_PREFIX = "_cdw_query_"
    INVALID_SELECTION = tr('infrastructure.duckdb_store.invalid_selection')
    MISSING_RESULT = tr('infrastructure.duckdb_store.missing_result')


    def __init__(self, session: DuckDBSession):
        self._session = session
        self._snapshots: dict[str, _SnapshotState] = {}

    def state(self, identifier):
        return self._snapshots.get(identifier)

    def create(self, relation, title, started, cancel, target=None, *, complete=False, sql="", views=None, source_name="") -> QuerySnapshot:
        connection = self._session.engine
        path = self._session.linked_file(target.catalog) if target else ""
        if target and complete and not source_name:
            source_name = display_qualified(*target.parts)
        if path and self._session.is_read_only(path):
            target, path = None, ""
        snapshot_id = uuid4().hex
        table = qualified(MEMORY_CATALOG, RESULT_SCHEMA, self.SNAPSHOT_TABLE_PREFIX + snapshot_id)
        if target:
            table = qualified("temp", "main", self.SNAPSHOT_TABLE_PREFIX + snapshot_id)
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
                create = "CREATE TEMP TABLE" if target else "CREATE TABLE"
                connection.execute(f"{create} {table} AS SELECT row_number() OVER () - 1 AS {index}, * FROM {view}")
                created = True
            finally:
                connection.execute(f"DROP VIEW IF EXISTS {view}")
            cursor = connection.execute(f"SELECT * EXCLUDE ({index}) FROM {table} ORDER BY {index}")
            result = fetch_result(cursor, started, cancel, paged=True)
            snapshot = QuerySnapshot(snapshot_id, title, result, utc_now(), target.sql if target else "", path,
                                     main_table=target.name if path and target.schema == "main" else "",
                                     whole_table=complete, source_name=source_name, executed_sql=sql, from_editor=views is not None,
                                     sheet_inputs=tuple((name, view.sheet.key or view.sheet.snapshot.id)
                                                        for name, view in (views or {}).items()))
            # Full results already keep the original rows. Only partial views need a separate baseline.
            baseline = table_stamp(connection, target.sql) if snapshot.main_table and not complete else None
            self._snapshots[snapshot_id] = _SnapshotState(snapshot, table, index_column, target, complete, baseline)
            return snapshot
        finally:
            if created and snapshot_id not in self._snapshots:
                connection.execute(f"DROP TABLE IF EXISTS {table}")

    def pivot(self, snapshot_id, indices, step, cancel):
        selected = self.selection(snapshot_id, indices)
        db = self._session.engine
        source = quote_identifier("_cdw_source_" + uuid4().hex)
        output = quote_identifier("_cdw_pivot_" + uuid4().hex)
        started = time.monotonic()
        try:
            _check_cancel(cancel)
            db.execute(f"CREATE TEMP TABLE {source} AS {selected.sql}", selected.parameters)
            sql = grouped(source, dict(step, kind="pivot"))
            db.execute(f"CREATE TEMP TABLE {output} AS {sql}")
            return self.create(db.sql(f"SELECT * FROM {output}"), tr("plan.pivot"), started, cancel)
        except duckdb.InterruptException as exc:
            raise CdwError(ErrorCode.CANCELLED) from exc
        except duckdb.Error as exc:
            raise CdwError(ErrorCode.QUERY_FAILED, str(exc)) from exc
        finally:
            for name in (output, source):
                db.execute(f"DROP TABLE IF EXISTS {name}")

    def rename_table(self, old, schema):
        # DuckDB assigns a new table OID on ALTER. Rebind only snapshots of
        # the original object, never another table that reused its name.
        target = _target(self._session.engine, (old.catalog, old.schema, schema.name))
        columns = tuple(c.name for c in schema.columns)
        for key, state in self._snapshots.items():
            if state.target == old:
                snapshot = state.snapshot.renamed(schema.name)
                self._snapshots[key] = replace(state, snapshot=snapshot, target=target,
                                               complete=state.complete and tuple(snapshot.result.columns) == columns)

    def detach_database(self, path):
        # Old tabs must not write into a newly attached file with the same path and table IDs.
        for key, state in self._snapshots.items():
            if state.snapshot.editable_file == path:
                snapshot = replace(state.snapshot, editable_table="", editable_file="", executed_sql="")
                self._snapshots[key] = replace(state, snapshot=snapshot, target=None)

    def transform_sheet(self, grid, **options):
        return transform(self._session.connection(MEMORY_TARGET, create=False), grid, **options)

    def stage_grid(self, grid, indices=None):
        """Expose local edits to output actions without rewriting the original snapshot."""
        db = self._session.connection(MEMORY_TARGET, create=False)
        if indices is not None:
            grid = replace(grid, order=tuple(grid.order[i] for i in indices))
        index = self.SNAPSHOT_INDEX_PREFIX + uuid4().hex
        table = qualified("temp", "main", self.SNAPSHOT_TABLE_PREFIX + uuid4().hex)
        snapshot = QuerySnapshot(uuid4().hex, "", grid.result(), utc_now(), sheet=True)
        try:
            with transaction(db):
                materialize(db, table, quote_identifier(index), grid)
        except duckdb.Error as exc:
            raise CdwError(ErrorCode.STORAGE_FAILED, str(exc)) from exc
        self._snapshots[snapshot.id] = _SnapshotState(snapshot, table, index)
        return snapshot.id

    def replacement_baseline(self, state):
        if state.baseline is not None:
            return state.baseline
        if state.complete:
            return table_stamp(self._session.engine, state.table, ordinal=state.index_column)
        return None

    def refresh_uploaded(self, db, state):
        """Rebuild the original tab inside the write transaction, including DB defaults."""
        started = time.monotonic()
        target = _target(db, state.target.parts)
        if target != state.target:
            raise CdwError(ErrorCode.SCHEMA_MISMATCH, tr("schema.replaced").format(name=state.target.name))
        ordinal = quote_identifier(state.index_column)
        db.execute(f"CREATE OR REPLACE TEMP TABLE {state.table} AS "
                   f"SELECT row_number() OVER () - 1 AS {ordinal}, * FROM {target.sql}")
        cursor = db.execute(f"SELECT * EXCLUDE ({ordinal}) FROM {state.table} ORDER BY {ordinal}")
        result = fetch_result(cursor, started, None, paged=True)
        if state.snapshot.origin:
            return replace(state.snapshot, result=result, created_at=utc_now())
        return replace(state.snapshot, result=result, created_at=utc_now(), whole_table=True,
                       executed_sql=f"SELECT * FROM {target.sql};", from_editor=False, sheet_inputs=())

    def accept_upload(self, snapshot):
        state = self._snapshots[snapshot.id]
        self._snapshots[snapshot.id] = replace(state, snapshot=snapshot, complete=True, baseline=None)

    def save_grid(self, snapshot, grid, *, upload=None, destination=None):
        started = time.monotonic()
        db = self._session.connection(MEMORY_TARGET, create=False)
        state = self._snapshots.get(snapshot.id)
        original = state
        if destination is not None:
            if not state or not state.complete or state.snapshot.result is not snapshot.result:
                raise CdwError(ErrorCode.STORAGE_FAILED, tr("upload.stale"))
            state = replace(state, snapshot=snapshot, target=destination)
        if snapshot.sheet:
            if state and not state.snapshot.sheet:
                raise CdwError(ErrorCode.INVALID_QUERY, tr("data.invalid"))
            index = self.SNAPSHOT_INDEX_PREFIX + uuid4().hex
            table = qualified("temp", "main", self.SNAPSHOT_TABLE_PREFIX + uuid4().hex)
        else:
            if not state or not state.target:
                raise CdwError(ErrorCode.INVALID_QUERY, tr("data.read_only"))
            if upload is None and not grid.structural and grid.base is state.snapshot.result:
                count = sum(len(page) for f in grid.fields for page in f.pages.values())
                if count == 1:
                    edits = [(r, c, None if v is None else str(v)) for c, f in enumerate(grid.fields) for r, v in f.edits()]
                    self.save_edits(snapshot.id, edits)
                    return self._snapshots[snapshot.id].snapshot
            table, index = state.table, state.index_column
        ordinal = quote_identifier(index)
        refresh = bool(upload and state and state.complete)
        baseline = None
        try:
            with transaction(db):
                if snapshot.sheet:
                    materialize(db, table, ordinal, grid)
                    if state:
                        db.execute(f"DROP TABLE {state.table}")
                else:
                    sequences = check_changes(db, state, grid, upload) if upload else {}
                    apply_rows(db, state, grid, sequences, update_snapshot=not refresh)
                if refresh:
                    result = self.refresh_uploaded(db, state).result
                else:
                    cursor = db.execute(f"SELECT * EXCLUDE ({ordinal}) FROM {table} ORDER BY {ordinal}")
                    result = fetch_result(cursor, started, None, paged=True)
                    if upload:
                        baseline = table_stamp(db, state.target.sql)
        except duckdb.Error as exc:
            raise CdwError(ErrorCode.STORAGE_FAILED, str(exc)) from exc
        if not snapshot.sheet:
            self._session.record_change(*state.target.parts)
        saved = replace(snapshot, result=result, created_at=utc_now())
        self._snapshots[snapshot.id] = _SnapshotState(saved, table, index, original.target if original else None,
                                                      bool(state and state.complete), baseline)
        return saved

    def save_edits(self, snapshot_id, edits):
        state = self._snapshots.get(snapshot_id)
        if state is None:
            raise CdwError(ErrorCode.NOT_FOUND, self.MISSING_RESULT)
        updated = save_cells(self._session, state, edits)
        rows = state.snapshot.result.rows
        if isinstance(rows, PagedRows):
            rows = rows.updated(updated)
        else:
            rows = tuple(updated.get(i, row) for i, row in enumerate(rows))
        result = replace(state.snapshot.result, rows=rows)
        self._snapshots[snapshot_id] = replace(state, snapshot=replace(state.snapshot, result=result))
        return updated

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
    def _query_info(connection, sql: str, *, require_catalog=False):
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
            node = parsed["statements"][0]["node"]
            editable = editable_source(connection, node, require_catalog=require_catalog)
            complete = bool(editable and node["select_list"][0].get("class") == "STAR"
                            and not node.get("where_clause") and not node.get("sample")
                            and not node["from_table"].get("sample")
                            and all(m["type"] == "ORDER_MODIFIER" for m in node.get("modifiers", ())))
            return source_name(node) or QueryExecutor.NO_SOURCE_TITLE, editable, complete
        except (duckdb.Error, ValueError, KeyError, IndexError, TypeError):
            return QueryExecutor.NO_SOURCE_TITLE, None, False

    def query(self, target: StorageTarget, sql: str, policy: QueryPolicy,
              cancel: threading.Event | None = None) -> QueryResult:
        with self._query(target, sql, cancel) as (connection, started):
            return fetch_result(connection.execute(sql), started, cancel, policy.preview_rows)

    def editor_query(self, target, sql, sources, cancel, *, sheets, statement=None, columns=False):
        try:
            db = self._session.workspace_connection(target, sources)
            _check_cancel(cancel)
            if isinstance(sheets, EditorTables):
                return self._table_query(db, target, sources, cancel, sql, sheets, statement, columns)
            if statement and len(statement.parts) != 1:
                raise CdwError(ErrorCode.INVALID_QUERY, tr("data.open_target"))
            with sheet_views(db, sql, sheets, self._snapshots.state, lambda: _check_cancel(cancel)) as views:
                if statement:
                    sheet = views.get(statement.parts[0].casefold())
                    if sheet is None:
                        raise CdwError(ErrorCode.INVALID_QUERY, tr("data.open_target"))
                    return execute_staged(db, sheet, statement, lambda: _check_cancel(cancel))
                if columns:
                    with self._query(target, sql, cancel, sources) as (connection, _):
                        return relation_schema(connection.sql(sql))
                return self.query_workspace(target, sql, sources, cancel, views=views)
        except duckdb.InterruptException as exc:
            raise CdwError(ErrorCode.CANCELLED) from exc
        except duckdb.Error as exc:
            raise CdwError(ErrorCode.QUERY_FAILED, str(exc)) from exc

    def _table_query(self, db, target, sources, cancel, sql, catalog, statement, columns):
        def check():
            _check_cancel(cancel)

        def open_table(source):
            query = f"SELECT * FROM {source.quoted_name}"
            with self._query(target, query, cancel, sources) as (connection, started):
                _, editable, complete = self._query_info(connection, query)
                return self._snapshots.create(connection.sql(query), source.display_name, started, cancel, editable,
                                              complete=complete, sql=query if statement else sql,
                                              views=None if statement else {}, source_name=source.name)

        if statement:
            return stage_table(db, catalog, statement, self._snapshots, open_table, check)
        bound, sheets, direct = bind_read(db, sql, catalog)
        if direct and not columns:
            sheet = catalog.sheet_for(direct)
            return sheet.snapshot if sheet else open_table(direct)
        with sheet_views(db, bound, sheets, self._snapshots.state, check) as views:
            with self._query(target, bound, cancel, sources) as (connection, started):
                relation = connection.sql(bound)
                if columns:
                    return relation_schema(relation)
                title, _, _ = self._query_info(connection, sql)
                temporary = {key: value for key, value in views.items() if not value.sheet.source}
                return self._snapshots.create(relation, title, started, cancel, sql=sql, views=temporary)

    def query_workspace(self, target: StorageTarget | None, sql: str, presets: list[WorkspaceSource | Preset],
                        cancel: threading.Event | None = None, *, views=None) -> QuerySnapshot:
        with self._query(target, sql, cancel, presets) as (connection, started):
            title, editable, complete = self._query_info(connection, sql, require_catalog=not self._session.has_catalog(target))
            if views and title.casefold() in views:
                editable, complete = None, False
            return self._snapshots.create(connection.sql(sql), title, started, cancel, editable,
                                          complete=complete, sql=sql, views=views)
