"""DuckDB unique keys and deterministic conflict resolution within a collection."""

import json
from uuid import uuid4

import duckdb

from cdw.domain.contracts import CdwError, DuplicatePolicy, ErrorCode, KeyMatch, SOURCE_SCHEMA
from cdw.i18n import tr
from cdw.infrastructure.duckdb_session import qualified, quote_identifier, quote_literal


INDEX_PREFIX = "cdw.unique:"
INDEX_QUERY = """SELECT index_name, comment FROM duckdb_indexes()
    WHERE database_name=coalesce(?, current_database()) AND schema_name=? AND table_name=?
    AND starts_with(comment, ?)"""


def _reject_nulls(db, table, columns):
    condition = " OR ".join(f"{key} IS NULL" for key in columns)
    if db.execute(f"SELECT 1 FROM {table} WHERE {condition} LIMIT 1").fetchone():
        raise CdwError(ErrorCode.SCHEMA_MISMATCH, tr("keys.null"))


def validate_stored_keys(db, schema, name, table, catalog):
    indexes = db.execute(INDEX_QUERY, [catalog, schema, name, INDEX_PREFIX]).fetchall()
    keys = [quote_identifier(c) for _, comment in indexes for c in json.loads(comment[len(INDEX_PREFIX):])]
    if keys:
        _reject_nulls(db, table, keys)


def _rebuild_without_keys(db, table, name, owned):
    # DuckDB keeps enforcing a dropped index until COMMIT. Rebuild the plain
    # collection table only on a key change, preserving comments (including units).
    # Never silently remove indexes, defaults or constraints added outside CDW.
    meta = db.execute("""SELECT comment, index_count, check_constraint_count, has_primary_key
        FROM duckdb_tables() WHERE database_name=current_database() AND schema_name=? AND table_name=?""",
        [SOURCE_SCHEMA, name]).fetchone()
    fields = db.execute("""SELECT column_name, comment, column_default, is_nullable FROM duckdb_columns()
        WHERE database_name=current_database() AND schema_name=? AND table_name=?""",
        [SOURCE_SCHEMA, name]).fetchall()
    if (meta[1:] != (owned, 0, False) or any(default is not None or not nullable for _, _, default, nullable in fields)
            or db.execute("""SELECT 1 FROM duckdb_constraints() WHERE database_name=current_database()
                              AND schema_name=? AND table_name=? LIMIT 1""", [SOURCE_SCHEMA, name]).fetchone()):
        raise CdwError(ErrorCode.SCHEMA_MISMATCH, tr("keys.external"))
    db.execute(f"CREATE OR REPLACE TABLE {table} AS SELECT * FROM {table}")
    if meta[0] is not None:
        db.execute(f"COMMENT ON TABLE {table} IS {quote_literal(meta[0])}")
    for column, comment, *_ in fields:
        if comment is not None:
            db.execute(f"COMMENT ON COLUMN {table}.{quote_identifier(column)} IS {quote_literal(comment)}")


def configure_keys(db, preset, table, columns, source):
    names = preset.unique_columns
    for key in names:
        if key not in columns:
            raise CdwError(ErrorCode.SCHEMA_MISMATCH, tr("keys.missing").format(column=key))
    keys = tuple(map(quote_identifier, names))
    if keys:
        _reject_nulls(db, source, keys)
    groups = [(key,) for key in names] if preset.key_match == KeyMatch.ANY else ([names] if names else [])
    wanted = {INDEX_PREFIX + json.dumps(group): group for group in groups}
    indexes = db.execute(INDEX_QUERY, [None, SOURCE_SCHEMA, preset.table_name, INDEX_PREFIX]).fetchall()
    if any(marker not in wanted for _, marker in indexes):
        _rebuild_without_keys(db, table, preset.table_name, len(indexes))
    else:
        for _, marker in indexes:
            wanted.pop(marker, None)
    if wanted:
        _reject_nulls(db, table, keys)
    for marker, group in wanted.items():
        index = "cdw_key_" + uuid4().hex
        fields = ", ".join(map(quote_identifier, group))
        try:
            db.execute(f"CREATE UNIQUE INDEX {index} ON {table} ({fields})")
        except duckdb.ConstraintException as exc:
            raise CdwError(ErrorCode.SCHEMA_MISMATCH, tr("keys.existing")) from exc
        db.execute(f"COMMENT ON INDEX {qualified(SOURCE_SCHEMA, index)} IS {quote_literal(marker)}")
    return keys


def _plan_any(rows, update):
    """Each key value points to one live row. An update can release an old key."""
    owners, live = {}, {}
    for ordinal, *codes in rows:
        values = tuple(enumerate(codes))
        matches = {owners[key] for key in values if key in owners}
        if matches:
            if not update:
                continue
            if len(matches) > 1:
                raise CdwError(ErrorCode.SCHEMA_MISMATCH, tr("keys.ambiguous"))
            previous = matches.pop()
            for key in live.pop(previous):
                del owners[key]
        live[ordinal] = values
        for key in values:
            owners[key] = ordinal
    return [ordinal for ordinal in live if ordinal > 0]


def _merge_any(db, table, source, keys, update):
    # Rank in DuckDB so comparisons use database semantics, even for NaN.
    # Only existing rows with a key in this batch can affect the plan.
    ordinal = quote_identifier("_cdw_position_" + uuid4().hex)
    fields = ", ".join(keys)
    overlaps = " OR ".join(f"{key} IN (SELECT {key} FROM {source})" for key in keys)
    ranks = ", ".join(f"dense_rank() OVER (ORDER BY {key})" for key in keys)
    sql = f"""WITH candidates AS (
        SELECT -row_number() OVER () AS {ordinal}, {fields} FROM {table} WHERE {overlaps}
        UNION ALL
        SELECT row_number() OVER (), {fields} FROM {source}
    ) SELECT {ordinal}, {ranks} FROM candidates ORDER BY {ordinal}"""
    chosen = _plan_any(db.execute(sql).fetchall(), update)
    if update:
        db.execute(f"DELETE FROM {table} WHERE {overlaps}")
    if not chosen:
        return 0
    return db.execute(f"""INSERT INTO {table}
        SELECT * EXCLUDE ({ordinal}) FROM (SELECT row_number() OVER () AS {ordinal}, * FROM {source})
        WHERE {ordinal} IN (SELECT unnest(?::BIGINT[])) ORDER BY {ordinal}""", [json.dumps(chosen)]).fetchone()[0]


def write_rows(db, preset, table, columns, source):
    keys = configure_keys(db, preset, table, columns, source)
    if not keys or preset.duplicate_policy == DuplicatePolicy.ERROR:
        try:
            return db.execute(f"INSERT INTO {table} SELECT * FROM {source}").fetchone()[0]
        except duckdb.ConstraintException as exc:
            if keys:
                raise CdwError(ErrorCode.SCHEMA_MISMATCH, tr("keys.duplicate")) from exc
            raise
    update = preset.duplicate_policy == DuplicatePolicy.UPDATE
    if preset.key_match == KeyMatch.ANY and len(keys) > 1:
        return _merge_any(db, table, source, keys, update)

    ordinal = quote_identifier("_cdw_position_" + uuid4().hex)
    order = "DESC" if update else "ASC"
    matches = " AND ".join(f"t.{key} = s.{key}" for key in keys)
    setters = ", ".join(f"{col}=s.{col}" for col in map(quote_identifier, columns) if col not in keys)
    action = f"WHEN MATCHED THEN UPDATE SET {setters}" if update and setters else ""
    sql = f"""MERGE INTO {table} t USING (
        SELECT * EXCLUDE ({ordinal}) FROM (SELECT row_number() OVER () AS {ordinal}, * FROM {source})
        QUALIFY row_number() OVER (PARTITION BY {", ".join(keys)} ORDER BY {ordinal} {order}) = 1
        ORDER BY {ordinal}
    ) s ON {matches} {action} WHEN NOT MATCHED THEN INSERT BY NAME"""
    return db.execute(sql).fetchone()[0]
