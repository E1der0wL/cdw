"""Scalar calculation engine shared by preset conversion, plan steps and local sheets."""
import ast
from dataclasses import dataclass, field
from datetime import datetime
from functools import lru_cache
import getpass
import json
import os
import re
import socket
from uuid import uuid4

import duckdb
import pyarrow as pa

from cdw.domain.calculations import Calculation
from cdw.domain.contracts import CdwError, ErrorCode
from cdw.domain.schema import column_type
from cdw.i18n import tr
from cdw.infrastructure.duckdb_session import DuckDBSession, quote_identifier as qi, quote_literal
from cdw.infrastructure.row_function import RowFunction


@dataclass
class CalculationContext:
    table: str
    environment: dict = field(default_factory=lambda: os.environ)
    run_id: str = field(default_factory=lambda: str(uuid4()))
    clock: datetime = field(default_factory=datetime.now)

    def info(self, key):
        if key == "host":
            return socket.gethostname()
        if key == "user":
            return getpass.getuser()
        return {"time": self.clock.isoformat(" "), "date": self.clock.date().isoformat(),
                "table": self.table, "id": self.run_id}[key]


def private_engine():
    return duckdb.connect(config=dict(DuckDBSession.CONNECTION_OPTIONS, threads=1,
                                     enable_external_access=False, python_enable_replacements=False))


def _formula(text, null_on_error):
    refs = {}
    ops = {ast.Add: "+", ast.Sub: "-", ast.Mult: "*", ast.Div: "/", ast.Mod: "%"}

    def bracket(match):
        key = "_column_" + uuid4().hex
        refs[key] = match[1]
        return key

    def visit(node):
        if isinstance(node, ast.Name):
            return f"CAST({qi(refs.get(node.id, node.id))} AS DOUBLE)"
        if isinstance(node, ast.Constant) and type(node.value) in (float, int):
            return str(node.value)
        if isinstance(node, ast.BinOp) and type(node.op) in ops:
            left, right = visit(node.left), visit(node.right)
            if len(left) + len(right) > 65536:
                raise ValueError(tr("sheet.expression_error"))
            if isinstance(node.op, (ast.Div, ast.Mod)):
                right = (f"NULLIF({right}, 0)" if null_on_error else
                         f"CASE WHEN {right} = 0 THEN error('Division by zero') ELSE {right} END")
            return f"({left} {ops[type(node.op)]} {right})"
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
            return f"(-{visit(node.operand)})"
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and not node.keywords
                and node.func.id in ("abs", "round", "coalesce")):
            return node.func.id + "(" + ", ".join(map(visit, node.args)) + ")"
        raise ValueError(tr("sheet.expression_error"))

    try:
        tree = ast.parse(re.sub(r"\[([^\]]+)\]", bracket, text), mode="eval")
        if sum(1 for _ in ast.walk(tree)) > 512:
            raise ValueError(tr("sheet.expression_error"))
        return visit(tree.body)
    except (SyntaxError, RecursionError) as exc:
        raise ValueError(tr("sheet.expression_error")) from exc


@lru_cache(maxsize=128)
def _sql(text):
    """Parse without running the expression. Permit one scalar, never a query or another clause."""
    sql = f"SELECT ({text}\n) AS calculated"
    try:
        with private_engine() as db:
            parsed = json.loads(db.execute("SELECT json_serialize_sql(?)", [sql]).fetchone()[0])
        if parsed["error"] or len(parsed["statements"]) != 1:
            raise ValueError(tr("calc.scalar"))
        node = parsed["statements"][0]["node"]
        if (node["type"] != "SELECT_NODE" or node["from_table"]["type"] != "EMPTY"
                or len(node["select_list"]) != 1 or node["select_list"][0]["alias"] != "calculated"
                or any(node.get(key) for key in ("where_clause", "group_expressions", "having", "qualify", "modifiers"))):
            raise ValueError(tr("calc.scalar"))
        names = set()
        pending = [node["select_list"][0]]
        while pending:
            entry = pending.pop()
            if isinstance(entry, dict):
                if entry.get("class") == "COLUMN_REF":
                    names.add(entry["column_names"][0].casefold())
                if (entry.get("class") in ("SUBQUERY", "STAR", "WINDOW", "PARAMETER")
                        or entry.get("function_name", "").lower() in ("unnest", "unlist", "columns", "nextval", "setval")):
                    raise ValueError(tr("calc.scalar"))
                pending.extend(entry.values())
            elif isinstance(entry, list):
                pending.extend(entry)
    except (duckdb.Error, KeyError, RecursionError) as exc:
        raise ValueError(tr("calc.scalar")) from exc
    return "(" + text + "\n)", frozenset(names)


def _typed(spec, body):
    dtype = column_type(spec.dtype)
    value = f"CAST({body} AS {dtype})"
    return f"TRY({value})" if spec.null_on_error else value


def expression(spec: Calculation, context=None):
    value = spec.expression
    if spec.mode == "formula":
        body = _formula(value, spec.null_on_error)
    elif spec.mode == "sql":
        body = _sql(value)[0]
    elif spec.mode == "fixed":
        body = quote_literal(value)
    elif spec.mode == "date":
        body = f"CAST({qi(value)} AS TIMESTAMP) + INTERVAL '{spec.offset} {spec.unit}'"
    elif spec.mode == "info" and context:
        body = quote_literal(context.info(value))
    elif spec.mode == "env" and context:
        raw = context.environment.get(value)
        if raw is None and not spec.null_on_error:
            raise ValueError(tr("calc.env_missing").format(name=value))
        body = "NULL" if raw is None else quote_literal(raw)
    else:
        raise ValueError(tr("calc.runtime"))
    return _typed(spec, body)


def inputs(spec):
    if spec.mode == "python":
        return {key.casefold() for key in RowFunction(spec.expression).columns}
    if spec.mode in ("env", "info", "fixed"):
        return set()
    return _sql(expression(spec))[1]


def validate_calculation(spec: Calculation):
    column_type(spec.dtype)
    if spec.mode == "python":
        RowFunction(spec.expression)
    elif spec.mode not in ("env", "info"):
        expression(spec)


def calculate_table(db, table, spec, context, offset=0):
    """Keep source arrays intact and append exactly one value per row in input order."""
    alias = "input_" + uuid4().hex
    try:
        spec.check_name(table.column_names)
        if spec.mode == "python":
            function = RowFunction(spec.expression)
            values = pa.array(function.values(table, spec, offset), type=pa.string())
            source = pa.table({"v": values})
            sql = _typed(spec, "v")
        else:
            source = table
            sql = expression(spec, context)
        db.register(alias, source)
        try:
            # An ungrouped ordinal also makes aggregates fail binding instead of collapsing rows.
            ordinal = qi("_pos_" + uuid4().hex)
            query = (f"SELECT {sql} AS value, {ordinal} FROM "
                     f"(SELECT *, row_number() OVER () AS {ordinal} FROM {alias}) ORDER BY {ordinal}")
            values = db.execute(query).fetch_arrow_table().column(0)
        finally:
            db.unregister(alias)
        if len(values) != table.num_rows:
            raise ValueError(tr("calc.scalar"))
        return table.append_column(spec.name, values)
    except (ValueError, TypeError, duckdb.Error, OverflowError, OSError) as exc:
        raise CdwError(ErrorCode.INVALID_QUERY, tr("calc.error").format(name=spec.name, error=exc)) from exc


def apply_calculations(frame, specs, context):
    import polars as pl

    table = frame.to_arrow()
    with private_engine() as db:
        for spec in specs:
            table = calculate_table(db, table, spec, context)
    return pl.from_arrow(table)
