"""Stage batches on the database thread. Sheet expressions never run as raw SQL."""
import ast
from contextlib import contextmanager
from itertools import islice
import re
from uuid import uuid4

import duckdb
import pyarrow as pa

from cdw.domain.contracts import CdwError, ErrorCode
from cdw.domain.schema import column_type
from cdw.domain.sheets import Field, invalid, text
from cdw.i18n import tr
from cdw.infrastructure.duckdb_mutations import _target
from cdw.infrastructure.duckdb_session import quote_identifier as qi
from cdw.infrastructure.duckdb_types import column_kind
from cdw.infrastructure.unique_keys import validate_stored_keys

BATCH = 65536


@contextmanager
def batch(db, arrays):
    alias = "input_" + uuid4().hex
    db.register(alias, pa.table(arrays))
    try:
        yield alias
    finally:
        db.unregister(alias)


def chunks(grid, columns):
    for start in range(0, len(grid), BATCH):
        rows = range(start, min(len(grid), start + BATCH))
        data = {"pos": pa.array(rows, type=pa.int64())}
        for c in columns:
            f = grid.fields[c]
            values = (grid.cell(r, c) for r in rows)
            if f.dtype == "BLOB":
                data[f"c{c}"] = pa.array(values, type=pa.binary())
            else:
                data[f"c{c}"] = pa.array(map(text, values), type=pa.string())
        yield data


def materialize(db, table, ordinal, grid):
    fields = [f"{qi(f.name)} {column_type(f.dtype)}" for f in grid.fields]
    db.execute(f"CREATE TEMP TABLE {table} ({ordinal} BIGINT, {', '.join(fields)})")
    for data in chunks(grid, range(len(fields))):
        with batch(db, data) as alias:
            db.execute(f"INSERT INTO {table} SELECT * FROM {alias}")


def formula(expr, fields):
    """Translate references, constants and a closed set of numeric operations."""
    names = {f.name: i for i, f in enumerate(fields)}
    refs = {}
    operators = {ast.Add: "+", ast.Sub: "-", ast.Mult: "*", ast.Div: "/", ast.Mod: "%"}
    def bracket(match):
        name = match[1]
        if name not in names:
            invalid(tr("sheet.expression_error"))
        return f"_ref_{names[name]}"

    def visit(node):
        if isinstance(node, ast.Name):
            c = names.get(node.id)
            if re.fullmatch(r"_ref_\d+", node.id):
                c = int(node.id[5:])
            if c is None or c >= len(fields):
                invalid(tr("sheet.expression_error"))
            refs[c] = True
            return f"CAST(c{c} AS DOUBLE)"
        if isinstance(node, ast.Constant) and type(node.value) in (float, int):
            return str(node.value)
        if isinstance(node, ast.BinOp) and type(node.op) in operators:
            return f"({visit(node.left)} {operators[type(node.op)]} {visit(node.right)})"
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
            return f"(-{visit(node.operand)})"
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and not node.keywords
                and node.func.id in ("abs", "round", "coalesce")):
            return node.func.id + "(" + ", ".join(map(visit, node.args)) + ")"
        invalid(tr("sheet.expression_error"))
    if len(expr) > 1024:
        invalid(tr("sheet.expression_error"))
    try:
        sql = visit(ast.parse(re.sub(r"\[([^\]]+)\]", bracket, expr), mode="eval").body)
    except (SyntaxError, RecursionError, ValueError):
        invalid(tr("sheet.expression_error"))
    return sql, tuple(refs)


def transform(db, grid, name, dtype, col=None, expression=None):
    dtype = column_type(dtype)
    kind = column_kind(dtype)
    if expression is not None:
        sql, refs = formula(expression, grid.fields)
        col = len(grid.fields)
        output = grid.add(col, name, dtype, kind)
    elif col is not None:
        fields = list(grid.fields)
        fields[col] = Field(name, dtype, kind)
        output = grid.columns(fields)
        return output.write(range(len(grid)), [col], [(grid.cell(row, col) for row in range(len(grid)))])
    else:
        return grid.add(len(grid.fields), name, dtype, kind)

    def values():
        for data in chunks(grid, refs):
            with batch(db, data) as alias:
                rows = db.execute(f"SELECT CAST({sql} AS {dtype}) FROM {alias} ORDER BY pos").fetchall()
                yield from (r[0] for r in rows)
    try:
        return output.write(range(len(grid)), [col], [values()])
    except duckdb.Error as exc:
        raise CdwError(ErrorCode.INVALID_QUERY, str(exc)) from exc


def apply_rows(db, state, grid):
    """Validate before writing. Only original rows with exactly one match may change."""
    target = state.target
    if not target or _target(db, target.parts) != target or grid.base is not state.snapshot.result:
        raise CdwError(ErrorCode.STORAGE_FAILED, tr("data.stale"))
    if any(f.source != i or f.name != grid.base.columns[i] for i, f in enumerate(grid.fields)) or (
            len(grid.fields) != len(grid.base.columns)):
        invalid(tr("data.read_only"))
    size = len(grid.base.rows)
    ordinal = qi(state.index_column)
    cols = [qi(f.name) for f in grid.fields]
    projection = ", ".join(cols)
    work = "work_" + uuid4().hex
    positions = "positions_" + uuid4().hex
    affected = "affected_" + uuid4().hex
    changed = sorted({key for f in grid.fields for key, _ in f.edits() if key < size})
    db.execute(f"CREATE TEMP TABLE {positions}(id BIGINT, pos BIGINT)")
    for start in range(0, len(grid), BATCH):
        ids = grid.order[start:start+BATCH]
        with batch(db, {"id": pa.array(ids), "pos": pa.array(range(start, start + len(ids)))}) as alias:
            db.execute(f"INSERT INTO {positions} SELECT * FROM {alias}")
    with batch(db, {"id": pa.array(changed, type=pa.int64())}) as alias:
        db.execute(f"CREATE TEMP TABLE {affected} AS SELECT s.{ordinal} AS id, p.pos IS NULL AS removed "
                   f"FROM {state.table} s LEFT JOIN {positions} p ON p.id=s.{ordinal} "
                   f"WHERE p.pos IS NULL OR s.{ordinal} IN (SELECT id FROM {alias})")
    match = " AND ".join(f"t.{c} IS NOT DISTINCT FROM s.{c}" for c in cols)
    old = f"{state.table} s JOIN {affected} a ON s.{ordinal}=a.id"
    count, removed = db.execute(f"SELECT count(*), count(*) FILTER (WHERE removed) FROM {affected}").fetchone()
    if count:
        unique = db.execute(f"SELECT count(*) FROM (SELECT s.{ordinal} FROM {old} JOIN {target.sql} t "
                            f"ON {match} GROUP BY s.{ordinal} HAVING count(*)=1)").fetchone()[0]
        if unique != count:
            raise CdwError(ErrorCode.STORAGE_FAILED, tr("data.stale"))
    db.execute(f"CREATE TEMP TABLE {work} AS SELECT p.id AS {ordinal}, "
               + ", ".join(f"s.{c}" for c in cols)
               + f" FROM {positions} p LEFT JOIN {state.table} s ON s.{ordinal}=p.id")
    assignments = []
    for f, c in zip(grid.fields, cols):
        if not f.pages:
            continue
        assignments.append(f"{c}=w.{c}")
        edits = f.edits()
        while part := list(islice(edits, BATCH)):
            keys, values = zip(*part)
            with batch(db, {"k": pa.array(keys), "v": pa.array(map(text, values), type=pa.string())}) as alias:
                db.execute(f"UPDATE {work} w SET {c}=v.v FROM {alias} v WHERE w.{ordinal}=v.k")
    if removed:
        n = db.execute(f"DELETE FROM {target.sql} AS t USING {old} WHERE a.removed AND {match}").fetchone()[0]
        if n != removed:
            raise CdwError(ErrorCode.STORAGE_FAILED, tr("data.stale"))
    if count > removed:
        n = db.execute(f"UPDATE {target.sql} AS t SET {', '.join(assignments)} FROM {old} "
                       f"JOIN {work} w ON w.{ordinal}=a.id WHERE NOT a.removed AND {match}").fetchone()[0]
        if n != count - removed:
            raise CdwError(ErrorCode.STORAGE_FAILED, tr("data.stale"))
    if grid.next_id > size:
        db.execute(f"INSERT INTO {target.sql} ({projection}) SELECT {projection} FROM {work} "
                   f"WHERE {ordinal} >= {size} ORDER BY {ordinal}")
    validate_stored_keys(db, target.schema, target.name, target.sql, target.catalog)
    db.execute(f"DELETE FROM {state.table}")
    db.execute(f"INSERT INTO {state.table} SELECT p.pos, w.* EXCLUDE ({ordinal}) "
               f"FROM {work} w JOIN {positions} p ON p.id=w.{ordinal}")
    for table in (work, positions, affected):
        db.execute(f"DROP TABLE {table}")
