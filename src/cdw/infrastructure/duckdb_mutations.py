"""Confirmed workspace writes and optimistic edits to single-table results."""

from contextlib import contextmanager
from dataclasses import dataclass
import re

import duckdb

from cdw.domain.contracts import CdwError, ErrorCode
from cdw.i18n import tr
from cdw.infrastructure.duckdb_session import (
    DuckDBSession, INTERNAL_SCHEMA, RESULT_SCHEMA, MAIN_SCHEMA, MEMORY_CATALOG, qualified, quote_identifier,
)
from cdw.infrastructure.unique_keys import validate_stored_keys


IDENTIFIER = r'(?:"(?:[^"]|"")+"|[^\W\d][\w$]*)'
TARGET = re.compile(
    rf'^\s*(?P<verb>UPDATE|INSERT\s+INTO|DELETE\s+FROM|DROP\s+TABLE)\s+'
    rf'(?P<name>{IDENTIFIER}(?:\s*\.\s*{IDENTIFIER}){{0,2}})(?=\s|\(|;|$)', re.I)
TABLE_SQL = """SELECT database_name, schema_name, table_name, table_oid
    FROM duckdb_tables() WHERE NOT internal AND NOT temporary
    AND lower(database_name)=lower(?) AND lower(schema_name)=lower(?) AND lower(table_name)=lower(?)"""


@dataclass(frozen=True)
class Target:
    catalog: str
    schema: str
    name: str
    oid: int

    @property
    def parts(self):
        return self.catalog, self.schema, self.name

    @property
    def sql(self):
        return qualified(*self.parts)


def _explicit_catalog(parts):
    return len(parts) == 3 or (len(parts) == 2 and (
        parts[0].lower() == MEMORY_CATALOG or parts[0].lower().startswith(DuckDBSession.CATALOG_PREFIX)))


def _target(db, parts):
    if len(parts) == 1:
        parts = (MAIN_SCHEMA, *parts)
    if len(parts) == 2:
        if _explicit_catalog(parts):
            parts = (parts[0], MAIN_SCHEMA, parts[1])
        else:
            parts = (db.execute("SELECT current_database()").fetchone()[0], *parts)
    if parts[1].lower() in (INTERNAL_SCHEMA, RESULT_SCHEMA, "information_schema", "pg_catalog"):
        return None
    row = db.execute(TABLE_SQL, parts).fetchone()
    return Target(*row) if row else None


def editable_source(db, node, *, require_catalog=False):
    """Only an unmodified projection of a single physical table has writable cells."""
    base = node.get("from_table") or {}
    if (node.get("type") != "SELECT_NODE" or base.get("type") != "BASE_TABLE"
            or node.get("cte_map", {}).get("map") or base.get("column_name_alias") or base.get("at_clause")
            or node.get("group_expressions") or node.get("having") or node.get("qualify")
            or any(item.get("type") == "DISTINCT_MODIFIER" for item in node.get("modifiers", []))):
        return None
    fields = node.get("select_list", [])
    if len(fields) == 1 and fields[0].get("class") == "STAR":
        if any(fields[0].get(k) for k in ("exclude_list", "replace_list", "rename_list",
                                           "qualified_exclude_list", "columns", "expr")):
            return None
    else:
        if not fields or any(f.get("class") != "COLUMN_REF" or f.get("alias") for f in fields):
            return None
        names = {f["column_names"][-1].casefold() for f in fields}
        if len(names) != len(fields) or "rowid" in names:
            return None
    parts = tuple(base[k] for k in ("catalog_name", "schema_name", "table_name") if base.get(k))
    if require_catalog and not _explicit_catalog(parts):
        return None
    target = _target(db, parts)
    if target and fields[0].get("class") != "STAR":
        actual = {col[0].casefold() for col in db.execute(f"DESCRIBE {target.sql}").fetchall()}
        if not names <= actual:
            return None
    return target


@contextmanager
def _transaction(db):
    db.execute("BEGIN TRANSACTION")
    try:
        yield
        db.execute("COMMIT")
    except BaseException:
        db.execute("ROLLBACK")
        raise


def execute_change(session, storage, sql, sources):
    try:
        db = session.workspace_connection(storage, sources)
        statements = db.extract_statements(sql)
        match = TARGET.match(sql)
        if not match or len(statements) != 1 or statements[0].type.name != match["verb"].split()[0].upper():
            raise CdwError(ErrorCode.INVALID_QUERY, tr("data.invalid"))
        parts = tuple(x[1:-1].replace('""', '"') if x.startswith('"') else x
                      for x in re.findall(IDENTIFIER, match["name"]))
        if not _explicit_catalog(parts) and not session.has_catalog(storage):
            raise CdwError(ErrorCode.NOT_FOUND, session.READ_DATABASE_MISSING_MESSAGE)
        target = _target(db, parts)
        if not target:
            raise CdwError(ErrorCode.INVALID_QUERY, tr("data.read_only"))
        drop = statements[0].type.name == "DROP"
        tail = sql[match.end():]
        encoded = tail.encode("utf-8")
        returning = any(kind.name == "keyword" and encoded[pos:pos+9].lower() == b"returning"
                        for pos, kind in duckdb.tokenize(tail))
        if returning or (drop and tail.strip().rstrip(";").strip()):
            raise CdwError(ErrorCode.INVALID_QUERY, tr("data.invalid"))
        # Bind the validated catalog/schema explicitly. Never pass a second
        # statement or a DROP option such as CASCADE to the database.
        statement = match["verb"] + " " + target.sql + ("" if drop else tail)
        with _transaction(db):
            cursor = db.execute(statement)
            count = None
            if not drop:
                if [field[0] for field in cursor.description] != ["Count"]:
                    raise CdwError(ErrorCode.INVALID_QUERY, tr("data.invalid"))
                count = cursor.fetchone()[0]
                validate_stored_keys(db, target.schema, target.name, target.sql, target.catalog)
        session.record_change(*target.parts, dropped=drop)
        return count
    except duckdb.Error as exc:
        raise CdwError(ErrorCode.QUERY_FAILED, str(exc)) from exc


def save_cells(session, state, edits):
    original = state.snapshot.result
    target = state.target
    if not target or not edits:
        raise CdwError(ErrorCode.INVALID_QUERY, tr("data.read_only"))
    grouped = {}
    for row, column, value in edits:
        if (type(row) is not int or not 0 <= row < len(original.rows)
                or type(column) is not int or not 0 <= column < len(original.columns)
                or (value is not None and not isinstance(value, str))):
            raise CdwError(ErrorCode.INVALID_QUERY, tr("data.invalid"))
        grouped.setdefault(row, {})[column] = value
    columns = tuple(map(quote_identifier, original.columns))
    returning = ", ".join(f"t.{col}" for col in columns)
    match = " AND ".join(f"t.{col} IS NOT DISTINCT FROM s.{col}" for col in columns)
    ordinal = quote_identifier(state.index_column)
    db = session.engine
    updated = {}
    try:
        with _transaction(db):
            if _target(db, target.parts) != target:
                raise CdwError(ErrorCode.STORAGE_FAILED, tr("data.stale"))
            for row, changes in grouped.items():
                assignments = ", ".join(f"{columns[col]} = ?" for col in changes)
                parameters = [*changes.values(), row]
                sql = (f"UPDATE {target.sql} AS t SET {assignments} FROM {state.table} AS s "
                       f"WHERE s.{ordinal} = ? AND {match} RETURNING {returning}")
                rows = db.execute(sql, parameters).fetchmany(2)
                if len(rows) != 1:
                    raise CdwError(ErrorCode.STORAGE_FAILED, tr("data.stale"))
                updated[row] = rows[0]
                # An editable snapshot is a temporary table. DuckDB can commit
                # it together with the file-backed target in one transaction.
                db.execute(f"UPDATE {state.table} SET {assignments} WHERE {ordinal} = ?", parameters)
            validate_stored_keys(db, target.schema, target.name, target.sql, target.catalog)
        session.record_change(*target.parts)
        return updated
    except duckdb.Error as exc:
        raise CdwError(ErrorCode.STORAGE_FAILED, str(exc)) from exc
