"""Validate keys and resolve conflicts in collection and archive writes."""

import json
from uuid import uuid4

import duckdb

from cdw.domain.contracts import CdwError, DuplicatePolicy, ErrorCode, KeyMatch
from cdw.i18n import tr
from cdw.infrastructure.duckdb_session import quote_identifier


def _reject_nulls(db, table, columns):
    condition = " OR ".join(f"{key} IS NULL" for key in columns)
    if db.execute(f"SELECT 1 FROM {table} WHERE {condition} LIMIT 1").fetchone():
        raise CdwError(ErrorCode.SCHEMA_MISMATCH, tr("keys.null"))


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
        origin = ordinal if ordinal < 0 else None
        values = tuple(enumerate(codes))
        matches = {owners[key] for key in values if key in owners}
        if matches:
            if not update:
                continue
            if len(matches) > 1:
                raise CdwError(ErrorCode.SCHEMA_MISMATCH, tr("keys.ambiguous"))
            previous = matches.pop()
            old_keys, origin = live.pop(previous)
            for key in old_keys:
                del owners[key]
        live[ordinal] = values, origin
        for key in values:
            owners[key] = ordinal
    return [(ordinal, origin) for ordinal, (_, origin) in live.items() if ordinal > 0]


def _merge_any(db, table, source, keys, update, columns, omitted):
    # Rank in DuckDB so comparisons use database semantics, even for NaN.
    # Only existing rows with a key in this batch can affect the plan.
    ordinal = quote_identifier("_cdw_position_" + uuid4().hex)
    fields = ", ".join(keys)
    overlaps = " OR ".join(f"{key} IN (SELECT {key} FROM {source})" for key in keys)
    ranks = ", ".join(f"dense_rank() OVER (ORDER BY {key})" for key in keys)
    existing = f"SELECT -row_number() OVER () AS {ordinal}, {fields} FROM {table} WHERE {overlaps}"
    preserve = update and omitted
    if preserve:
        # Any-key updates release old keys before reinsertion. Keep the original
        # defaults (notably the generated ID) across chains of consecutive matches.
        saved = quote_identifier("_cdw_previous_" + uuid4().hex)
        carried = ", ".join(map(quote_identifier, omitted))
        db.execute(f"""CREATE TEMP TABLE {saved} AS
            SELECT -row_number() OVER () AS {ordinal}, {fields}, {carried} FROM {table} WHERE {overlaps}""")
        existing = f"SELECT {ordinal}, {fields} FROM {saved}"
    sql = f"""WITH candidates AS (
        {existing} UNION ALL
        SELECT row_number() OVER (), {fields} FROM {source}
    ) SELECT {ordinal}, {ranks} FROM candidates ORDER BY {ordinal}"""
    chosen = _plan_any(db.execute(sql).fetchall(), update)
    if update:
        db.execute(f"DELETE FROM {table} WHERE {overlaps}")
    incoming = f"(SELECT row_number() OVER () AS {ordinal}, * FROM {source})"
    names = ", ".join(map(quote_identifier, columns))
    if preserve:
        matches = [(new, old) for new, old in chosen if old is not None]
        if matches:
            indices, origins = zip(*matches)
            db.execute(f"""INSERT INTO {table} ({names}, {carried})
                SELECT s.* EXCLUDE ({ordinal}), {", ".join("p." + quote_identifier(c) for c in omitted)}
                FROM {incoming} s JOIN (SELECT unnest(?::BIGINT[]) AS n, unnest(?::BIGINT[]) AS o) m
                ON s.{ordinal}=m.n JOIN {saved} p ON p.{ordinal}=m.o""",
                       [json.dumps(indices), json.dumps(origins)])
        db.execute(f"DROP TABLE {saved}")
    insert = [new for new, old in chosen if not preserve or old is None]
    if insert:
        db.execute(f"""INSERT INTO {table} ({names})
            SELECT * EXCLUDE ({ordinal}) FROM {incoming}
            WHERE {ordinal} IN (SELECT unnest(?::BIGINT[])) ORDER BY {ordinal}""", [json.dumps(insert)])
    return len(chosen)


def write_indexed_rows(db, policy, table, columns, source, *, omitted=()):
    """Persistent unique indexes already enforce uniqueness across all stored rows."""
    keys = _source_keys(db, source, columns, policy.unique_columns)
    return _apply_rows(db, policy, table, columns, source, keys, omitted)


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


def _apply_rows(db, policy, table, columns, source, keys, omitted=()):
    if policy.duplicate_policy == DuplicatePolicy.ERROR:
        try:
            fields = ", ".join(map(quote_identifier, columns))
            return db.execute(f"INSERT INTO {table} ({fields}) SELECT * FROM {source}").fetchone()[0]
        except duckdb.ConstraintException as exc:
            raise CdwError(ErrorCode.SCHEMA_MISMATCH, tr("keys.duplicate")) from exc
    update = policy.duplicate_policy == DuplicatePolicy.UPDATE
    if policy.key_match == KeyMatch.ANY and len(keys) > 1:
        return _merge_any(db, table, source, keys, update, columns, omitted)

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
