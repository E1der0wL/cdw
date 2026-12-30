"""DuckDB table definitions and transactional writes using the selected destination."""
from dataclasses import asdict, replace
import json
import re
from uuid import uuid4

import duckdb

from cdw.domain.contracts import (
    CdwError, ErrorCode, KeyMatch, KeyPolicy, TABLE_NAME_PATTERN, UniqueKey, WriteMode,
)
from cdw.domain.plans import TableStamp, UploadConflict
from cdw.domain.schema import Column, DefaultKind, TableSchema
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
        if set(fields) == set(schema.primary_key):
            continue
        yield f"cdw_key_{schema.index_id}_{i}", True, fields
    for i, field in enumerate(schema.indexes):
        yield f"cdw_idx_{schema.index_id}_{i}", False, (field,)


def _decode(comment):
    try:
        data = json.loads(comment.rsplit("\n", 1)[-1].removeprefix(MARKER))
        policy = data["keys"]
        sequence_id = data.pop("sequence_id", "")
        table_id = data.pop("table_id", data["index_id"])
        if set(data) != {"name", "columns", "keys", "indexes", "revision", "index_id"} or set(policy) != {
            "unique_columns", "key_match",
        }:
            raise _invalid()
        keys = UniqueKey(tuple(policy["unique_columns"]), KeyMatch(policy["key_match"]))
        columns = []
        for fields in data["columns"]:
            if "default_kind" in fields:
                fields["default_kind"] = DefaultKind(fields["default_kind"])
            columns.append(Column(**fields))
        return TableSchema(data["name"], tuple(columns), keys, tuple(data["indexes"]),
                           data["revision"], data["index_id"], sequence_id, table_id)
    except (KeyError, ValueError, TypeError, CdwError) as exc:
        raise _invalid() from exc


def _comment(db, catalog, name):
    return db.execute("""SELECT comment FROM duckdb_tables()
        WHERE database_name=? AND schema_name=? AND table_name=? AND NOT temporary""",
        [catalog, MAIN_SCHEMA, name]).fetchone()


def _managed(comment):
    return (comment or "").rsplit("\n", 1)[-1].startswith(MARKER)


def managed_id(db, catalog, name):
    row = _comment(db, catalog, name)
    return _decode(row[0]).table_id if row and _managed(row[0]) else ""


def registered_tables(db, catalog):
    rows = db.execute("""SELECT table_name, comment FROM duckdb_tables()
        WHERE database_name=? AND schema_name=? AND NOT temporary AND NOT internal
        ORDER BY table_name""", [catalog, MAIN_SCHEMA]).fetchall()
    return [(name, _managed(comment)) for name, comment in rows if TABLE_NAME_PATTERN.fullmatch(name)]


def _sequence(sequence_id, index):
    return f"cdw_seq_{sequence_id}_{index}"


def _default_sql(column, sequence_id, index):
    if column.default_kind == DefaultKind.FIXED:
        return quote_literal(column.default_value)
    if column.default_kind == DefaultKind.CURRENT_TIME:
        # DuckDB cannot cast TIMESTAMPTZ directly to a precision-specific timestamp.
        if column.dtype in ("TIMESTAMP_S", "TIMESTAMP_MS", "TIMESTAMP_NS"):
            return "localtimestamp"
        return {"DATE": "current_date", "TIME": "current_time"}.get(column.dtype, "current_timestamp")
    if column.default_kind == DefaultKind.AUTO:
        # Unqualified references bind inside the table's own catalog, even after
        # the file is reopened under another attachment alias.
        return f"nextval('{_sequence(sequence_id, index)}')"
    return None


def _native_column(row):
    name, dtype, null, key, default, _ = row
    options = {}
    if default and re.fullmatch(r"'(?:[^']|'')*'", default):
        options = dict(default_kind=DefaultKind.FIXED, default_value=default[1:-1].replace("''", "'"))
    elif default in ("current_date", "current_time", "current_timestamp", "localtimestamp"):
        options = dict(default_kind=DefaultKind.CURRENT_TIME)
    return Column(name, dtype, null == "NO", key == "PRI", **options)


def _check_definition(db, catalog, schema, rows):
    sequences = {}
    for i, (column, row) in enumerate(zip(schema.columns, rows, strict=True)):
        if (row[:3] != (column.name, column.dtype, "NO" if column.required else "YES")
                or (row[3] == "PRI") != column.primary_key):
            raise _invalid()
        if column.default_kind == DefaultKind.AUTO:
            if not schema.sequence_id:
                raise _invalid()
            sequences[_sequence(schema.sequence_id, i)] = column.increment
        if column.default_kind == DefaultKind.NONE:
            if row[4] is not None and _native_column(row).default_kind != DefaultKind.NONE:
                raise _invalid()
        elif row[4] != _default_sql(column, schema.sequence_id, i):
            raise _invalid()
    if sequences:
        actual = dict(db.execute("""SELECT sequence_name, increment_by FROM duckdb_sequences()
            WHERE database_name=? AND schema_name=?""", [catalog, MAIN_SCHEMA]).fetchall())
        if not sequences.items() <= actual.items():
            raise _invalid()


def read_schema(db, catalog, name, *, allow_unmanaged=False):
    row = _comment(db, catalog, name)
    if not row or (not allow_unmanaged and not _managed(row[0])):
        raise CdwError(ErrorCode.NOT_FOUND, tr("schema.missing").format(name=name))
    table = qualified(catalog, MAIN_SCHEMA, name)
    rows = db.execute(f"DESCRIBE {table}").fetchall()
    if not _managed(row[0]):
        return TableSchema(name, tuple(map(_native_column, rows)))
    schema = _decode(row[0])
    if not schema.revision or not schema.index_id or len(schema.columns) != len(rows) or schema.name != name:
        raise _invalid()
    _check_definition(db, catalog, schema, rows)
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
        columns = tuple(map(_native_column, rows))
        keys, indexes = _native_keys(db, [catalog, table.schema_name, name], columns)
    if tuple((c.name, c.dtype) for c in columns) != table.columns:
        raise _invalid()
    return columns, keys, indexes


def _native_keys(db, params, columns):
    """Only map native keys and indexes representable by the definition grid."""
    groups = {tuple(row[0]) for row in db.execute("""
        SELECT constraint_column_names FROM duckdb_constraints()
        WHERE database_name=? AND schema_name=? AND table_name=?
        AND constraint_type = 'UNIQUE'""", params).fetchall()}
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


def _create_table(db, catalog, table, columns, primary_key):
    sequence_id = ""
    definitions = []
    for i, column in enumerate(columns):
        if column.default_kind in (DefaultKind.FIXED, DefaultKind.AUTO):
            value = column.start if column.default_kind == DefaultKind.AUTO else column.default_value
            if db.execute(f"SELECT try_cast(? AS {column.dtype})", [value]).fetchone()[0] is None:
                raise CdwError(ErrorCode.INVALID_PRESET, tr("schema.bad_default").format(name=column.name))
        if column.default_kind == DefaultKind.AUTO:
            sequence_id = sequence_id or uuid4().hex
            sequence = qualified(catalog, MAIN_SCHEMA, _sequence(sequence_id, i))
            db.execute(f"CREATE SEQUENCE {sequence} START {column.start} INCREMENT {column.increment}")
        default = _default_sql(column, sequence_id, i)
        sql = f"{ident(column.name)} {column.dtype}"
        if default is not None:
            sql += f" DEFAULT {default}"
        if column.required:
            sql += " NOT NULL"
        definitions.append(sql)
    if primary_key:
        definitions.append(f"PRIMARY KEY ({', '.join(map(ident, primary_key))})")
    db.execute(f"CREATE TABLE {table} ({', '.join(definitions)})")
    return sequence_id


def _alter_columns(db, table, previous, schema):
    """Only append or remove columns. Preserve unrelated constraints and table identity."""
    old = {c.name: c for c in previous.columns}
    new = {c.name: c for c in schema.columns}
    retained = tuple(c for c in previous.columns if c.name in new)
    added = tuple(c for c in schema.columns if c.name not in old)
    if (schema.columns != retained + added or schema.primary_key != previous.primary_key
            or any(c.default_kind == DefaultKind.AUTO for c in added)):
        raise CdwError(ErrorCode.INVALID_PRESET, tr("schema.locked"))
    # Sequence names include the physical column position.
    for i, column in enumerate(previous.columns):
        if column.default_kind == DefaultKind.AUTO and (i >= len(retained) or retained[i] != column):
            raise CdwError(ErrorCode.INVALID_PRESET, tr("schema.drop_locked"))
    for column in added:
        definition = f"{ident(column.name)} {column.dtype}"
        default = _default_sql(column, "", 0)
        if default is not None:
            definition += f" DEFAULT {default}"
        db.execute(f"ALTER TABLE {table} ADD COLUMN {definition}")
        if column.required:
            db.execute(f"ALTER TABLE {table} ALTER COLUMN {ident(column.name)} SET NOT NULL")
    for column in reversed(previous.columns):
        if column.name not in new:
            try:
                db.execute(f"ALTER TABLE {table} DROP COLUMN {ident(column.name)}")
            except duckdb.Error as exc:
                if "index" in str(exc).lower() or any(_indexes(previous)):
                    raise CdwError(ErrorCode.SCHEMA_MISMATCH, tr("schema.drop_indexes")) from exc
                raise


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
        sequence_id = _create_table(db, catalog, table, columns, schema.primary_key)
    else:
        sequence_id = previous.sequence_id
        current = read_schema(db, catalog, previous.name, allow_unmanaged=True)
        if current != previous:
            raise _invalid()
        rename = schema.name != current.name
        if rename and db.execute("""SELECT 1 FROM information_schema.tables
                WHERE table_catalog=? AND table_schema=? AND lower(table_name)=?""",
                [catalog, MAIN_SCHEMA, schema.name]).fetchone():
            raise CdwError(ErrorCode.STORAGE_FAILED, tr("schema.exists"))
        comment = _comment(db, catalog, current.name)[0] or ""
        if current.revision:
            comment = comment.rpartition("\n")[0]
            # DuckDB requires dependent indexes to be dropped before a rename.
            reuse_indexes = (not rename and current.keys.unique_columns == schema.keys.unique_columns
                             and current.keys.key_match == schema.keys.key_match
                             and current.indexes == schema.indexes)
            if not reuse_indexes:
                for idx, _, _ in _indexes(current):
                    db.execute(f"DROP INDEX {qualified(catalog, MAIN_SCHEMA, idx)}")
        if rename:
            source = qualified(catalog, MAIN_SCHEMA, current.name)
            try:
                db.execute(f"ALTER TABLE {source} RENAME TO {ident(schema.name)}")
            except duckdb.DependencyException as exc:
                raise CdwError(ErrorCode.SCHEMA_MISMATCH, tr("schema.rename_dependency")) from exc
        if schema.columns != current.columns:
            _alter_columns(db, table, current, schema)
        for c in schema.columns:
            if c.name in schema.keys.unique_columns and not c.required:
                db.execute(f"ALTER TABLE {table} ALTER COLUMN {ident(c.name)} SET NOT NULL")
    stored = replace(schema, columns=columns, table_id=(previous and previous.table_id) or uuid4().hex, revision=uuid4().hex, sequence_id=sequence_id,
                     index_id=previous.index_id if reuse_indexes else uuid4().hex)
    if not reuse_indexes:
        for idx, unique, fields in _indexes(stored):
            names = ", ".join(map(ident, fields))
            db.execute(f"CREATE {'UNIQUE ' if unique else ''}INDEX {ident(idx)} ON {table} ({names})")
    if comment and not comment.endswith("\n"):
        comment += "\n"
    metadata = asdict(stored)
    if not sequence_id:
        del metadata["sequence_id"]
    comment += MARKER + json.dumps(metadata, ensure_ascii=False)
    db.execute(f"COMMENT ON TABLE {table} IS {quote_literal(comment)}")
    return read_schema(db, catalog, schema.name)


def row_count(db, catalog, name):
    return db.execute(f"SELECT count(*) FROM {qualified(catalog, MAIN_SCHEMA, name)}").fetchone()[0]


def table_stamp(db, table, *, ordinal=None):
    """Order-independent comparison including duplicates, without fetching rows into Python."""
    columns = "*" if not ordinal else f"* EXCLUDE ({ident(ordinal)})"
    values = db.execute(f"""SELECT count(*), coalesce(sum(h), 0), coalesce(bit_xor(h), 0)
                            FROM (SELECT hash(*COLUMNS({columns})) AS h FROM {table})""").fetchone()
    return TableStamp(*values)


def check_changes(db, state, grid, upload):
    """Verify the original physical table and immutable identity columns inside the transaction."""
    target = state.target
    if (state.snapshot.editable_file != upload.target.path or target.schema != MAIN_SCHEMA
            or target.name != upload.target.table or grid.result().types != state.snapshot.result.types):
        raise _invalid()
    schema = read_schema(db, target.catalog, target.name)
    if schema.revision != upload.revision:
        raise _invalid()
    if row_count(db, target.catalog, target.name) != upload.existing:
        raise CdwError(ErrorCode.STORAGE_FAILED, tr("upload.stale"))
    sequences = {}
    for i, column in enumerate(schema.columns):
        if column.default_kind != DefaultKind.AUTO:
            continue
        field = next((f for f in grid.fields if f.name == column.name), None)
        if field is not None:
            if field.pages:
                raise CdwError(ErrorCode.INVALID_QUERY, tr("upload.auto_locked"))
            sequences[field.name] = qualified(target.catalog, MAIN_SCHEMA, _sequence(schema.sequence_id, i))
    return sequences


def collect_rows(db, catalog, target, sql, parameters, revision=None, *, upload=None, validate_only=False):
    schema = read_schema(db, catalog, target.table)
    if target.table_id and target.table_id != schema.table_id:
        raise CdwError(ErrorCode.SCHEMA_MISMATCH, tr("schema.replaced").format(name=target.table))
    if revision is not None and revision != schema.revision:
        raise _invalid()
    policy = KeyPolicy(schema.keys.unique_columns, schema.keys.key_match, target.duplicate_policy)
    table = qualified(catalog, MAIN_SCHEMA, target.table)
    if upload:
        if target.mode == WriteMode.REPLACE:
            current = table_stamp(db, table)
            if current.rows != upload.existing:
                raise CdwError(ErrorCode.STORAGE_FAILED, tr("upload.stale"))
            if upload.expected != current:
                raise UploadConflict(current)
        elif row_count(db, catalog, target.table) != upload.existing:
            raise CdwError(ErrorCode.STORAGE_FAILED, tr("upload.stale"))
        if upload.excluded:
            if not set(upload.excluded) <= set(schema.automatic):
                raise _invalid()
            sql = f"SELECT * EXCLUDE ({', '.join(map(ident, upload.excluded))}) FROM ({sql})"
    incoming = db.execute(f"DESCRIBE {sql}", parameters).fetchall()
    schema.validate_input((row[0], row[1]) for row in incoming)
    # Task results have a known row count. Still verify the target and column types on a no-op.
    if validate_only:
        return
    types = {row[0] for row in incoming}
    names = []
    expressions = []
    omitted = []
    for i, c in enumerate(schema.columns):
        if c.name not in types:
            if c.name not in schema.keys.unique_columns:
                omitted.append(c.name)
                continue
            # Defaulted match keys must be present before resolving duplicates.
            default = _default_sql(c, schema.sequence_id, i)
            expressions.append(f"CAST({default} AS {c.dtype}) AS {ident(c.name)}")
        else:
            expressions.append(ident(c.name))
        names.append(c.name)
    fields = ", ".join(map(ident, names))
    projection = ", ".join(expressions)
    if not schema.keys.unique_columns and target.mode == WriteMode.APPEND:
        db.execute(f"INSERT INTO {table} ({fields}) SELECT {projection} FROM ({sql})", parameters)
        return
    source = ident("_cdw_batch_" + uuid4().hex)
    db.execute(f"CREATE TEMP TABLE {source} AS SELECT {projection} FROM ({sql})", parameters)
    if target.mode == WriteMode.REPLACE or schema.keys.key_match == KeyMatch.ANY:
        # DuckDB 1.4 loads persisted ART indexes lazily. Bind the insert before
        # deleting rows so reinserting a released key sees this transaction's deletes.
        db.execute(f"INSERT INTO {table} ({fields}) SELECT * FROM {source} LIMIT 0")
    if target.mode == WriteMode.REPLACE:
        db.execute(f"DELETE FROM {table}")
    if schema.keys.unique_columns:
        write_indexed_rows(db, policy, table, names, source, omitted=omitted)
    else:
        db.execute(f"INSERT INTO {table} ({fields}) SELECT * FROM {source}")
    db.execute(f"DROP TABLE {source}")
