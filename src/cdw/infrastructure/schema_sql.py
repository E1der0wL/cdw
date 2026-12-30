"""Translate a restricted DDL statement into a draft. Never execute the input SQL."""
from dataclasses import replace
import re

import duckdb

from cdw.domain.contracts import CdwError, ErrorCode
from cdw.domain.schema import Column, DefaultKind, TableSchema
from cdw.i18n import tr
from cdw.infrastructure.duckdb_mutations import IDENTIFIER

_TABLE = rf'(?:(?:"main"|main)\s*\.\s*)?(?P<table>{IDENTIFIER})'
_CREATE = re.compile(rf'CREATE\s+TABLE\s+{_TABLE}\s*\((?P<cols>.+)\)', re.I | re.S)
_ALTER = re.compile(rf'ALTER\s+TABLE\s+{_TABLE}\s+(?P<verb>ADD|DROP)\s+(?:COLUMN\s+)?(?P<column>.+)', re.I | re.S)
_RENAME = re.compile(rf'ALTER\s+TABLE\s+{_TABLE}\s+RENAME\s+TO\s+(?P<name>{IDENTIFIER})', re.I)
_INDEX = re.compile(rf'CREATE\s+INDEX\s+{IDENTIFIER}\s+ON\s+{_TABLE}\s*\(\s*(?P<column>{IDENTIFIER})\s*\)', re.I)
_COLUMN = re.compile(
    rf"(?P<name>{IDENTIFIER})\s+(?P<dtype>DECIMAL\(\d+,\s*\d+\)|TIMESTAMP WITH TIME ZONE|\w+)(?P<list>\[\])?"
    r"(?:\s+DEFAULT\s+(?P<default>'(?:[^']|'')*'|[-+]?\d+(?:\.\d+)?|TRUE|FALSE|CURRENT_TIMESTAMP|CURRENT_TIME|CURRENT_DATE))?"
    r"(?P<required>\s+NOT\s+NULL)?(?P<primary>\s+PRIMARY\s+KEY)?", re.I)


def _invalid():
    raise CdwError(ErrorCode.INVALID_QUERY, tr("schema.ddl_only"))


def _name(raw):
    return raw[1:-1].replace('""', '"') if raw.startswith('"') else raw


def _column(raw):
    match = _COLUMN.fullmatch(raw.strip())
    if not match:
        _invalid()
    value = match["default"]
    options = {}
    if value:
        if value.upper().startswith("CURRENT_"):
            dtype = match["dtype"].upper()
            if value.upper() != {"DATE": "CURRENT_DATE", "TIME": "CURRENT_TIME"}.get(dtype, "CURRENT_TIMESTAMP"):
                _invalid()
            options = dict(default_kind=DefaultKind.CURRENT_TIME)
        else:
            if value.startswith("'"):
                value = value[1:-1].replace("''", "'")
            options = dict(default_kind=DefaultKind.FIXED, default_value=value)
    dtype = match["dtype"].upper()
    dtype = {"INT": "INTEGER", "TEXT": "VARCHAR", "BOOL": "BOOLEAN", "TIMESTAMPTZ": "TIMESTAMP WITH TIME ZONE"}.get(dtype, dtype)
    return Column(_name(match["name"]), dtype + (match["list"] or ""),
                  bool(match["required"]), bool(match["primary"]), **options)


def _columns(text):
    start = depth = 0
    raw = text.encode()
    for pos, kind in duckdb.tokenize(text):
        if kind.name != "operator":
            continue
        ch = chr(raw[pos])
        depth += (ch == "(") - (ch == ")")
        if ch == "," and depth == 0:
            yield _column(raw[start:pos].decode())
            start = pos + 1
    yield _column(raw[start:].decode())


def parse_schema_sql(sql, name, current, *, existing):
    text = sql.strip().removesuffix(";").strip()
    create, alter, index, rename = (pattern.fullmatch(text) for pattern in (_CREATE, _ALTER, _INDEX, _RENAME))
    # DuckDB applies NOT NULL separately after adding the column. Validate both
    # clauses below and never execute the supplied SQL.
    check = text
    if alter and alter["verb"].upper() == "ADD":
        check = re.sub(r"\s+NOT\s+NULL$", "", text, flags=re.I)
    try:
        statements = duckdb.extract_statements(check)
    except duckdb.Error as exc:
        raise CdwError(ErrorCode.INVALID_QUERY, str(exc)) from exc
    if len(statements) != 1 or statements[0].type.name not in ("ALTER", "CREATE"):
        _invalid()
    match = create or alter or index or rename
    if not match:
        _invalid()
    target = _name(match["table"])
    if (name and name.casefold() != target.casefold()) or (existing and create):
        raise CdwError(ErrorCode.INVALID_QUERY, tr("schema.ddl_target"))
    if create:
        return TableSchema(name or target, tuple(_columns(match["cols"]))), False
    schema = current()
    if rename:
        return replace(schema, name=_name(rename["name"])), False
    if alter and alter["verb"].upper() == "ADD":
        column = _column(alter["column"])
        if existing and column.primary_key:
            raise CdwError(ErrorCode.INVALID_QUERY, tr("schema.locked"))
        return replace(schema, columns=(*schema.columns, column)), False
    field = _name(match["column"].strip()).casefold()
    column = next((c for c in schema.columns if c.name.casefold() == field), None)
    if column is None:
        _invalid()
    if index:
        return replace(schema, indexes=(*schema.indexes, column.name)), True
    if existing and (column.primary_key or any(c.default_kind == DefaultKind.AUTO
                                               for c in schema.columns[schema.columns.index(column):])):
        raise CdwError(ErrorCode.INVALID_QUERY, tr("schema.drop_locked"))
    keys = tuple(k for k in schema.keys.unique_columns if k != column.name)
    return replace(schema, columns=tuple(c for c in schema.columns if c != column),
                   keys=replace(schema.keys, unique_columns=keys),
                   indexes=tuple(k for k in schema.indexes if k != column.name)), False
