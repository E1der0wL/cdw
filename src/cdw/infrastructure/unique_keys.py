"""Per-archive conflict resolution and validation of legacy indexed tables."""

import json
from uuid import uuid4

import duckdb

from cdw.domain.contracts import CdwError, DuplicatePolicy, ErrorCode, KeyMatch
from cdw.i18n import tr
from cdw.infrastructure.duckdb_session import quote_identifier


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


def _source_keys(db, source, columns, names):
    for key in names:
        if key not in columns:
            raise CdwError(ErrorCode.SCHEMA_MISMATCH, tr("keys.missing").format(column=key))
    keys = tuple(map(quote_identifier, names))
    if keys:
        _reject_nulls(db, source, keys)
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


def write_indexed_rows(db, policy, table, columns, source):
    """Persistent unique indexes already enforce uniqueness across all stored rows."""
    keys = _source_keys(db, source, columns, policy.unique_columns)
    return _apply_rows(db, policy, table, columns, source, keys)


def write_archive_rows(db, policy, table, columns, source, *, append):
    """Check this write's keys without leaving constraints in the user's file."""
    keys = _source_keys(db, source, columns, policy.unique_columns)
    groups = [(key,) for key in keys] if policy.key_match == KeyMatch.ANY else [keys]

    def check_unique(message):
        for group in groups:
            fields = ", ".join(group)
            if db.execute(f"SELECT 1 FROM {table} GROUP BY {fields} HAVING count(*) > 1 LIMIT 1").fetchone():
                raise CdwError(ErrorCode.SCHEMA_MISMATCH, message)

    if append:
        _reject_nulls(db, table, keys)
        check_unique(tr("keys.existing"))
    _apply_rows(db, policy, table, columns, source, keys)
    if policy.duplicate_policy == DuplicatePolicy.ERROR:
        check_unique(tr("keys.duplicate"))


def _apply_rows(db, policy, table, columns, source, keys):
    if policy.duplicate_policy == DuplicatePolicy.ERROR:
        try:
            return db.execute(f"INSERT INTO {table} SELECT * FROM {source}").fetchone()[0]
        except duckdb.ConstraintException as exc:
            raise CdwError(ErrorCode.SCHEMA_MISMATCH, tr("keys.duplicate")) from exc
    update = policy.duplicate_policy == DuplicatePolicy.UPDATE
    if policy.key_match == KeyMatch.ANY and len(keys) > 1:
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
