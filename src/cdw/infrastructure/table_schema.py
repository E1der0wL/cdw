"""DuckDB table definitions and transactional writes using the selected destination."""
from dataclasses import asdict, replace
import json
from uuid import uuid4

from cdw.domain.contracts import (
    CdwError, ErrorCode, KeyMatch, KeyPolicy, TABLE_NAME_PATTERN, UniqueKey, WriteMode,
)
from cdw.domain.schema import Column, TableSchema
from cdw.i18n import tr
from cdw.infrastructure.duckdb_session import MAIN_SCHEMA, qualified, quote_identifier as ident, quote_literal
from cdw.infrastructure.unique_keys import write_indexed_rows


MARKER = "cdw.schema.v1:"


def _invalid():
    return CdwError(ErrorCode.SCHEMA_MISMATCH, tr("schema.invalid"))


def _indexes(schema):
    groups = []
    keys = schema.keys.unique_columns
    if keys:
        groups = [(k,) for k in keys] if schema.keys.key_match == KeyMatch.ANY else [keys]
    for i, fields in enumerate(groups):
        yield f"cdw_key_{schema.index_id}_{i}", True, fields
    for i, field in enumerate(schema.indexes):
        yield f"cdw_idx_{schema.index_id}_{i}", False, (field,)


def _decode(comment):
    try:
        data = json.loads(comment.rsplit("\n", 1)[-1].removeprefix(MARKER))
        policy = data["keys"]
        if set(data) != {"name", "columns", "keys", "indexes", "revision", "index_id"} or set(policy) != {
            "unique_columns", "key_match",
        }:
            raise _invalid()
        keys = UniqueKey(tuple(policy["unique_columns"]), KeyMatch(policy["key_match"]))
        return TableSchema(data["name"], tuple(Column(**c) for c in data["columns"]),
                           keys, tuple(data["indexes"]), data["revision"],
                           data["index_id"])
    except (KeyError, ValueError, TypeError, CdwError) as exc:
        raise _invalid() from exc


def _comment(db, catalog, name):
    return db.execute("""SELECT comment FROM duckdb_tables()
        WHERE database_name=? AND schema_name=? AND table_name=? AND NOT temporary""",
        [catalog, MAIN_SCHEMA, name]).fetchone()


def _managed(comment):
    return (comment or "").rsplit("\n", 1)[-1].startswith(MARKER)


def registered_tables(db, catalog):
    rows = db.execute("""SELECT table_name, comment FROM duckdb_tables()
        WHERE database_name=? AND schema_name=? AND NOT temporary AND NOT internal
        ORDER BY table_name""", [catalog, MAIN_SCHEMA]).fetchall()
    return [(name, _managed(comment)) for name, comment in rows if TABLE_NAME_PATTERN.fullmatch(name)]


def read_schema(db, catalog, name, *, allow_unmanaged=False):
    row = _comment(db, catalog, name)
    if not row or (not allow_unmanaged and not _managed(row[0])):
        raise CdwError(ErrorCode.NOT_FOUND, tr("schema.missing").format(name=name))
    table = qualified(catalog, MAIN_SCHEMA, name)
    columns = tuple(Column(r[0], r[1], r[2] == "NO") for r in db.execute(f"DESCRIBE {table}").fetchall())
    if not _managed(row[0]):
        return TableSchema(name, columns)
    schema = _decode(row[0])
    if not schema.revision or not schema.index_id or schema.columns != columns or schema.name != name:
        raise _invalid()
    expected = {idx: unique for idx, unique, _ in _indexes(schema)}
    if expected:
        actual = dict(db.execute("""SELECT index_name, is_unique FROM duckdb_indexes()
            WHERE database_name=? AND schema_name=? AND table_name=?""", [catalog, MAIN_SCHEMA, name]).fetchall())
        if not expected.items() <= actual.items():
            raise _invalid()
    return schema


def workspace_definition(db, catalog, table):
    """Copy only the editable definition, never the source revision or index IDs."""
    name = table.display_name
    comment = _comment(db, catalog, name) if table.schema_name == MAIN_SCHEMA else None
    if comment and _managed(comment[0]):
        schema = read_schema(db, catalog, name)
        columns, keys, indexes = schema.columns, schema.keys, schema.indexes
    else:
        source = qualified(catalog, table.schema_name, name)
        rows = db.execute(f"DESCRIBE {source}").fetchall()
        columns = tuple(Column(r[0], r[1], r[2] == "NO") for r in rows)
        keys, indexes = _native_keys(db, [catalog, table.schema_name, name], columns)
    if tuple((c.name, c.dtype) for c in columns) != table.columns:
        raise _invalid()
    return columns, keys, indexes


def _native_keys(db, params, columns):
    """Only map native keys and indexes representable by the definition grid."""
    groups = {tuple(row[0]) for row in db.execute("""
        SELECT constraint_column_names FROM duckdb_constraints()
        WHERE database_name=? AND schema_name=? AND table_name=?
        AND constraint_type IN ('PRIMARY KEY', 'UNIQUE')""", params).fetchall()}
    names = {alias: c.name for c in columns for alias in (c.name, ident(c.name))}
    indexes = set()
    for unique, expressions in db.execute("""
            SELECT is_unique, try_cast(expressions AS VARCHAR[]) FROM duckdb_indexes()
            WHERE database_name=? AND schema_name=? AND table_name=?""", params).fetchall():
        if not expressions or not all(expr in names for expr in expressions):
            continue
        fields = tuple(names[expr] for expr in expressions)
        if unique:
            groups.add(fields)
        elif len(fields) == 1:
            indexes.add(fields[0])
    keys = UniqueKey()
    if len(groups) == 1:
        keys = UniqueKey(next(iter(groups)))
    elif groups and all(len(group) == 1 for group in groups):
        keys = UniqueKey(tuple(c.name for c in columns if (c.name,) in groups), KeyMatch.ANY)
    return keys, tuple(c.name for c in columns if c.name in indexes)


def define_table(db, catalog, schema, previous):
    """Never replace a table or drop indexes belonging to another application."""
    table = qualified(catalog, MAIN_SCHEMA, schema.name)
    comment = ""
    reuse_indexes = False
    columns = tuple(replace(c, required=True) if c.name in schema.keys.unique_columns else c
                    for c in schema.columns)
    if previous is None:
        if _comment(db, catalog, schema.name):
            raise CdwError(ErrorCode.STORAGE_FAILED, tr("schema.exists"))
        ddl = ", ".join(f"{ident(c.name)} {c.dtype}" + (" NOT NULL" if c.required else "") for c in columns)
        db.execute(f"CREATE TABLE {table} ({ddl})")
    else:
        current = read_schema(db, catalog, schema.name, allow_unmanaged=True)
        if current != previous or schema.columns != current.columns:
            raise _invalid()
        comment = _comment(db, catalog, schema.name)[0] or ""
        if current.revision:
            comment = comment.rpartition("\n")[0]
            reuse_indexes = (current.keys.unique_columns == schema.keys.unique_columns
                             and current.keys.key_match == schema.keys.key_match
                             and current.indexes == schema.indexes)
            if not reuse_indexes:
                for idx, _, _ in _indexes(current):
                    db.execute(f"DROP INDEX {qualified(catalog, MAIN_SCHEMA, idx)}")
        for c in schema.columns:
            if c.name in schema.keys.unique_columns and not c.required:
                db.execute(f"ALTER TABLE {table} ALTER COLUMN {ident(c.name)} SET NOT NULL")
    stored = replace(schema, columns=columns, revision=uuid4().hex,
                     index_id=previous.index_id if reuse_indexes else uuid4().hex)
    if not reuse_indexes:
        for idx, unique, fields in _indexes(stored):
            names = ", ".join(map(ident, fields))
            db.execute(f"CREATE {'UNIQUE ' if unique else ''}INDEX {ident(idx)} ON {table} ({names})")
    if comment and not comment.endswith("\n"):
        comment += "\n"
    comment += MARKER + json.dumps(asdict(stored), ensure_ascii=False)
    db.execute(f"COMMENT ON TABLE {table} IS {quote_literal(comment)}")
    return read_schema(db, catalog, schema.name)


def _compatible(source, target):
    if source == target:
        return True
    # DuckDB transports HUGEINT aggregates through Arrow as decimal128.
    if source == "DECIMAL(38,0)" and target == "HUGEINT":
        return True
    for types in (("TINYINT", "SMALLINT", "INTEGER", "BIGINT", "HUGEINT"),
                  ("UTINYINT", "USMALLINT", "UINTEGER", "UBIGINT", "UHUGEINT"), ("FLOAT", "DOUBLE")):
        if source in types and target in types and types.index(source) < types.index(target):
            return True
    return False


def collect_rows(db, catalog, target, sql, parameters, revision=None):
    schema = read_schema(db, catalog, target.table)
    if revision is not None and revision != schema.revision:
        raise _invalid()
    policy = KeyPolicy(schema.keys.unique_columns, schema.keys.key_match, target.duplicate_policy)
    table = qualified(catalog, MAIN_SCHEMA, target.table)
    incoming = db.execute(f"DESCRIBE {sql}", parameters).fetchall()
    types = {r[0]: r[1] for r in incoming}
    names = [c.name for c in schema.columns]
    if len(incoming) != len(names) or set(names) != types.keys():
        raise CdwError(ErrorCode.SCHEMA_MISMATCH, tr("schema.mismatch").format(
            expected=", ".join(names), actual=", ".join(types)))
    for c in schema.columns:
        if not _compatible(types[c.name], c.dtype):
            raise CdwError(ErrorCode.SCHEMA_MISMATCH, tr("schema.type_mismatch").format(
                column=c.name, expected=c.dtype, actual=types[c.name]))
    fields = ", ".join(map(ident, names))
    if not schema.keys.unique_columns and target.mode == WriteMode.APPEND:
        db.execute(f"INSERT INTO {table} SELECT {fields} FROM ({sql})", parameters)
        return
    source = ident("_cdw_batch_" + uuid4().hex)
    db.execute(f"CREATE TEMP TABLE {source} AS SELECT {fields} FROM ({sql})", parameters)
    if target.mode == WriteMode.REPLACE or schema.keys.key_match == KeyMatch.ANY:
        # DuckDB 1.4 loads persisted ART indexes lazily. Bind the insert before
        # deleting rows so reinserting a released key sees this transaction's deletes.
        db.execute(f"INSERT INTO {table} SELECT * FROM {source} LIMIT 0")
    if target.mode == WriteMode.REPLACE:
        db.execute(f"DELETE FROM {table}")
    if schema.keys.unique_columns:
        write_indexed_rows(db, policy, table, names, source)
    else:
        db.execute(f"INSERT INTO {table} SELECT * FROM {source}")
    db.execute(f"DROP TABLE {source}")
