"""Route a single editor statement. Only the destination is rewritten for staged DML."""
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
import json
import re
from uuid import uuid4

import duckdb

from cdw.domain.contracts import CdwError, ErrorCode
from cdw.domain.workspace import EditorSheet, StagedChange
from cdw.i18n import tr
from cdw.infrastructure.duckdb_mutations import IDENTIFIER
from cdw.infrastructure.duckdb_session import quote_identifier
from cdw.infrastructure.sql_presets import _tables
from cdw.infrastructure.sheet_store import BATCH, materialize, stage_edit_table

_READ = {"SELECT", "FROM", "WITH", "VALUES", "("}
_WRITE = {"UPDATE": None, "DELETE": "FROM", "INSERT": "INTO"}
_NAME = re.compile(IDENTIFIER)


@dataclass(frozen=True)
class EditStatement:
    verb: str
    parts: tuple[str, ...]
    prefix: str
    suffix: str

    def redirect(self, table):
        sql = f"{self.prefix}{table} {self.suffix}"
        # Newline keeps a trailing line comment from hiding RETURNING.
        return sql if self.verb == "DELETE" else sql + "\nRETURNING *"


def _invalid():
    raise CdwError(ErrorCode.INVALID_QUERY, tr("data.editor_allowed"))


def _tokens(sql):
    # DuckDB offsets are UTF-8 bytes. Preserve strings, comments and quoted
    # identifiers verbatim when slicing the statement around its destination.
    raw = sql.encode()
    tokens = duckdb.tokenize(sql)
    for i, (start, kind) in enumerate(tokens):
        if kind.name in ("keyword", "identifier"):
            stop = tokens[i+1][0] if i+1 < len(tokens) else len(raw)
            match = _NAME.match(raw[start:stop].decode())
            # DuckDB also classifies ::, // and ->> as keyword tokens.
            yield start, match[0] if match else ""
        else:
            yield start, chr(raw[start]) if kind.name == "operator" else ""


def parse_editor_sql(sql):
    """DuckDB also reports TRUNCATE as DELETE and some PRAGMAs as SELECT."""
    try:
        tokens = list(_tokens(sql))
        if not tokens:
            _invalid()
        raw = sql.encode()
        if tokens[-1][1] == ";":
            raw = raw[:tokens.pop()[0]]
        words = [word.upper() for _, word in tokens]
        if not words or ";" in words or words[0] not in _READ | _WRITE.keys():
            _invalid()
        for i, word in enumerate(words[:-1]):
            if words[i + 1] == "(":
                name = word.strip('"')
                if name == "NEXTVAL":
                    _invalid()
                if name in {"QUERY", "QUERY_TABLE", "GLOB"} or name.startswith("READ_") or name.endswith("_SCAN"):
                    raise CdwError(ErrorCode.INVALID_QUERY, tr("data.open_target"))
        statements = duckdb.extract_statements(sql)
    except duckdb.Error as exc:
        raise CdwError(ErrorCode.QUERY_FAILED, str(exc)) from exc
    if len(statements) != 1:
        _invalid()
    verb = statements[0].type.name
    if verb == "SELECT" and words[0] in _READ:
        return None
    if verb not in _WRITE:
        _invalid()

    # WITH may contain nested SELECTs. Only the outer verb owns the destination.
    depth = 0
    for i, word in enumerate(words):
        if depth == 0 and word == verb:
            break
        depth += (word == "(") - (word == ")")
    else:
        _invalid()
    i += 1
    if _WRITE[verb]:
        if words[i:i+1] != [_WRITE[verb]]:
            _invalid()
        i += 1
    if (i >= len(words) or "RETURNING" in words
            or any(a == "ON" and b == "CONFLICT" for a, b in zip(words, words[1:]))):
        raise CdwError(ErrorCode.INVALID_QUERY, tr("data.editor_target"))
    start = tokens[i][0]
    names = []
    while i < len(tokens):
        offset, name = tokens[i]
        if not _NAME.fullmatch(name) or len(names) == 3:
            _invalid()
        names.append(name[1:-1].replace('""', '"') if name.startswith('"') else name)
        end = offset + len(name.encode())
        i += 1
        if words[i:i+1] != ["."]:
            break
        i += 1
    suffix = raw[end:].decode()
    if verb != "INSERT" and (i == len(words) or words[i] in {"SET", "WHERE", "USING"}):
        suffix = f"AS {quote_identifier(names[-1])} {suffix}"
    return EditStatement(verb, tuple(names), raw[:start].decode(), suffix)


def _deleted_grid(db, work, ordinal, grid, check_cancel):
    # DuckDB 1.4 can omit transaction-local rows from DELETE RETURNING.
    remaining = db.execute(f"SELECT count(*) FROM {work}").fetchone()[0]
    if remaining == len(grid):
        return grid
    if not remaining:
        return grid.delete(range(len(grid)))
    cursor = db.execute(f"SELECT r.i FROM range(?) r(i) ANTI JOIN {work} w ON r.i=w.{ordinal}", [len(grid)])
    removed = set()
    while rows := cursor.fetchmany(BATCH):
        check_cancel()
        removed.update(row[0] for row in rows)
    return grid.delete(removed)


@dataclass(frozen=True)
class BoundSheet:
    sheet: EditorSheet
    table: str
    ordinal: str
    temporary_copy: bool


@contextmanager
def sheet_views(db, sql, sheets, get_state, check_cancel):
    """Names exist for one statement. Unedited results reuse their stored snapshot."""
    if not sheets:
        yield {}
        return
    try:
        tree = json.loads(db.execute("SELECT json_serialize_sql(?)", [sql]).fetchone()[0])
        refs = {n["table_name"].casefold() for n in _tables(tree)
                if not n["catalog_name"] and not n["schema_name"]} if not tree["error"] else None
    except (duckdb.Error, RecursionError):
        refs = None
    if refs is None:
        refs = {name.strip('"').replace('""', '"').casefold() for _, name in _tokens(sql)}
    visible = {}
    with ExitStack() as stack:
        for sheet in sheets:
            name = sheet.name.casefold()
            if name not in refs:
                continue
            if name in visible:
                raise CdwError(ErrorCode.INVALID_QUERY, tr("sqlpreset.ambiguous").format(name=sheet.name))
            check_cancel()
            state = get_state(sheet.snapshot.id)
            grid = sheet.grid
            matching = state is not None and grid.base is state.snapshot.result
            if matching and not grid.dirty:
                source = state.table
                ordinal = quote_identifier(state.index_column)
            else:
                source = quote_identifier("_sheet_" + uuid4().hex)
                ordinal = quote_identifier("_position_" + uuid4().hex)
                stack.callback(db.execute, f"DROP TABLE IF EXISTS temp.main.{source}")
                if matching and not grid.structural:
                    # Sparse edits stay in DuckDB; only changed values cross the Python boundary.
                    ordinal = quote_identifier(state.index_column)
                    stage_edit_table(db, state, grid, source)
                else:
                    materialize(db, source, ordinal, grid, check_cancel=check_cancel)
            alias = quote_identifier(sheet.name)
            db.execute(f"CREATE TEMP VIEW {alias} AS SELECT * EXCLUDE ({ordinal}) FROM {source}")
            stack.callback(db.execute, f"DROP VIEW temp.main.{alias}")
            visible[name] = BoundSheet(sheet, source, ordinal, not matching or grid.dirty)
        yield visible


def execute_staged(db, bound, statement, check_cancel):
    """Return only changed rows to Python. No user SQL is committed to DuckDB."""
    work = quote_identifier("_edit_" + uuid4().hex)
    sheet, ordinal = bound.sheet, bound.ordinal
    grid = sheet.grid
    insert = statement.verb == "INSERT"
    count = 0
    cols = range(len(grid.fields))
    db.execute("BEGIN TRANSACTION")
    try:
        if insert:
            db.execute(f"CREATE TEMP TABLE {work} AS SELECT * EXCLUDE ({ordinal}) FROM {bound.table} LIMIT 0")
        elif bound.temporary_copy:
            work = bound.table
        else:
            db.execute(f"CREATE TEMP TABLE {work} AS FROM {bound.table}")
        check_cancel()
        cursor = db.execute(statement.redirect(work))
        if statement.verb == "DELETE":
            updated = _deleted_grid(db, work, ordinal, grid, check_cancel)
            check_cancel()
            return StagedChange(sheet.snapshot, updated, len(grid) - len(updated))
        while rows := cursor.fetchmany(BATCH):
            check_cancel()
            count += len(rows)
            if insert:
                positions = range(len(grid), len(grid) + len(rows))
                grid = grid.insert(len(grid), len(rows))
            else:
                positions = [row[0] for row in rows]
            offset = 0 if insert else 1
            values = ((row[c + offset] for row in rows) for c in cols)
            grid = grid.write(positions, cols, values, typed=True)
        check_cancel()
        return StagedChange(sheet.snapshot, grid, count)
    finally:
        db.execute("ROLLBACK")
