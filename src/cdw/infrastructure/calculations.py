"""Scalar calculation engine shared by preset conversion, plan steps and local sheets."""
import ast
from dataclasses import dataclass, field, replace
from datetime import datetime
from functools import lru_cache
import getpass
import json
import os
import re
import socket
from types import MappingProxyType
from uuid import uuid4

import duckdb
import pyarrow as pa

from cdw.domain.calculations import AUTO_TYPE, Calculation, is_integer_type, operation_kind
from cdw.domain.contracts import CdwError, ErrorCode
from cdw.domain.parsing import ColumnUnit, ParseSpec
from cdw.domain.unit_rules import UnitRules
from cdw.domain.filtering import FilterOperator
from cdw.domain.schema import column_type
from cdw.domain.temporal import TEMPORAL_INFO
from cdw.i18n import tr
from cdw.infrastructure.column_types import interpret_calculated
from cdw.infrastructure.duckdb_session import DuckDBSession, quote_identifier as qi, quote_literal
from cdw.infrastructure.row_function import RowFunction
from cdw.infrastructure.column_commands import ColumnCommands


@dataclass
class CalculationContext:
    table: str
    environment: dict = field(default_factory=lambda: os.environ)
    run_id: str = field(default_factory=lambda: str(uuid4()))
    clock: datetime = field(default_factory=datetime.now)
    rules: UnitRules | None = None
    policy: ParseSpec | None = None
    reports: list[ColumnUnit] = field(default_factory=list)
    directory: str | None = None
    encoding: str = "utf-8"
    environments: object = None
    runner: object = None
    cancel: object = None
    command_progress: object = None

    def info(self, key):
        if key == "host":
            return socket.gethostname()
        if key == "user":
            return getpass.getuser()
        if key in TEMPORAL_INFO:
            return str(TEMPORAL_INFO[key].project(self.clock))
        return {"table": self.table, "id": self.run_id}[key]


def private_engine():
    return duckdb.connect(config=dict(DuckDBSession.CONNECTION_OPTIONS, threads=1,
                                     enable_external_access=False, python_enable_replacements=False))


def _formula(text, null_on_error, types):
    # Preserve decimal scales and widen integers before arithmetic. A valid
    # BIGINT result can exceed the range of either INTEGER operand.
    casts = {}
    for name, dtype in (types or {}).items():
        key = str(dtype).strip().upper()
        if operation_kind(key) != "number":
            casts[name.casefold()] = "DOUBLE"
        elif key not in ("UHUGEINT", "UINT128") and is_integer_type(key):
            casts[name.casefold()] = "HUGEINT"
    refs = {}
    ops = {ast.Add: "+", ast.Sub: "-", ast.Mult: "*", ast.Div: "/", ast.Mod: "%"}

    def bracket(match):
        key = "_column_" + uuid4().hex
        refs[key] = match[1]
        return key

    def visit(node):
        if isinstance(node, ast.Name):
            name = refs.get(node.id, node.id)
            cast = casts.get(name.casefold())
            return f"CAST({qi(name)} AS {cast})" if cast else qi(name)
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


_COMPARISONS = {
    FilterOperator.EQUAL: "=", FilterOperator.NOT_EQUAL: "<>",
    FilterOperator.LESS: "<", FilterOperator.LESS_EQUAL: "<=",
    FilterOperator.GREATER: ">", FilterOperator.GREATER_EQUAL: ">=",
}
_TEXT_CHECKS = {
    FilterOperator.CONTAINS: "contains", FilterOperator.STARTS_WITH: "starts_with",
    FilterOperator.ENDS_WITH: "ends_with",
}


def _value(item):
    if item.kind == "column":
        return qi(item.value)
    if item.kind == "null":
        return "NULL"
    return quote_literal(item.value)


@lru_cache(maxsize=128)
def _validate_regex(rule):
    # Use the same regex dialect for validation, execution and generated SQL.
    try:
        with private_engine() as db:
            if rule.mode == "extract" and rule.group:
                names = [str(i) for i in range(rule.group)]
                db.execute("SELECT regexp_extract('', ?, ?)", [rule.pattern, names])
            else:
                db.execute("SELECT regexp_matches('', ?)", [rule.pattern])
    except duckdb.Error as exc:
        raise ValueError(tr("domain.filtering.errors.regex").format(details=exc)) from exc


def _regex(text, rule):
    _validate_regex(rule)
    pattern = quote_literal(rule.pattern)
    if rule.mode == "extract":
        return f"regexp_extract({text}, {pattern}, {rule.group})"
    return f"regexp_replace({text}, {pattern}, {quote_literal(rule.replacement)}, 'g')"


def _predicate(condition):
    left, op = qi(condition.column), condition.operator
    if op == FilterOperator.IS_NULL:
        return f"{left} IS NULL"
    if op == FilterOperator.NOT_NULL:
        return f"{left} IS NOT NULL"
    if op == FilterOperator.IS_EMPTY:
        return f"CAST({left} AS VARCHAR) = ''"
    right = _value(condition.operand)
    if op in _TEXT_CHECKS:
        return f"{_TEXT_CHECKS[op]}(lower(CAST({left} AS VARCHAR)), lower(CAST({right} AS VARCHAR)))"
    return f"{left} {_COMPARISONS[op]} {right}"


def _operation(value):
    source = qi(value.column)
    op = value.operator
    if value.operand:
        other = value.operand
        right = qi(other.value) if other.kind == "column" else other.value.strip()
        if op in ("/", "%"):
            right = f"CASE WHEN ({right}) = 0 THEN error('Division by zero') ELSE ({right}) END"
        return f"({source} {op} ({right}))"
    if op == "is_null":
        return f"({source} IS NULL)"
    if op == "not":
        return f"(NOT {source})"
    return f"{op}({source})"


def _typed(spec, body):
    dtype = column_type(spec.dtype)
    if spec.mode == "condition":
        # Cast each branch separately so DuckDB never coerces a text label to the other branch's type.
        rule = spec.expression
        value = (f"CASE WHEN {body} THEN CAST({_value(rule.when_true)} AS {dtype}) "
                 f"ELSE CAST({_value(rule.when_false)} AS {dtype}) END")
    else:
        value = f"CAST({body} AS {dtype})"
    return f"TRY({value})" if spec.null_on_error else value


def _concat(spec, context, types):
    parts = (f"CAST({_value(part)} AS VARCHAR)" for part in spec.expression)
    return "concat(" + ", ".join(parts) + ")"


def _environment(spec, context, types):
    raw = context.environment.get(spec.expression)
    if raw is None and not spec.null_on_error:
        raise ValueError(tr("calc.env_missing").format(name=spec.expression))
    return "NULL" if raw is None else quote_literal(raw)


# Python row functions run on Arrow arrays before the common type conversion.
SQL_EXPRESSIONS = MappingProxyType({
    "operation": lambda spec, ctx, types: _operation(spec.expression),
    "formula": lambda spec, ctx, types: _formula(spec.expression, spec.null_on_error, types),
    "sql": lambda spec, ctx, types: _sql(spec.expression)[0],
    "fixed": lambda spec, ctx, types: quote_literal(spec.expression),
    "concat": _concat,
    "regex": lambda spec, ctx, types: _regex(qi(spec.expression), spec.regex),
    "condition": lambda spec, ctx, types: _predicate(spec.expression),
    "date": lambda spec, ctx, types: f"CAST({qi(spec.expression)} AS TIMESTAMP) + INTERVAL '{spec.offset} {spec.unit}'",
    "info": lambda spec, ctx, types: quote_literal(ctx.info(spec.expression)),
    "env": _environment,
})


def expression(spec: Calculation, context=None, *, types=None):
    render = SQL_EXPRESSIONS.get(spec.mode)
    if render is None or (spec.mode in ("info", "env") and context is None):
        raise ValueError(tr("calc.runtime"))
    return _typed(spec, render(spec, context, types))


def inputs(spec):
    if spec.mode == "command":
        return {key.casefold() for key in spec.expression.columns}
    if spec.mode == "python":
        return {key.casefold() for key in RowFunction(spec.expression).columns}
    if spec.mode in ("env", "info", "fixed"):
        return set()
    if spec.mode == "regex":
        return {spec.expression.casefold()}
    if spec.mode == "operation":
        op = spec.expression
        refs = {op.column.casefold()}
        if op.operand and op.operand.kind == "column":
            refs.add(op.operand.value.casefold())
        return refs
    if spec.mode == "concat":
        return {p.value.casefold() for p in spec.expression if p.kind == "column"}
    return _sql(expression(replace(spec, dtype="VARCHAR") if spec.interpret else spec))[1]


def validate_calculation(spec: Calculation):
    if spec.dtype != AUTO_TYPE:
        column_type(spec.dtype)
    if spec.mode == "python":
        RowFunction(spec.expression)
    elif spec.mode not in ("env", "info", "command"):
        expression(replace(spec, dtype="VARCHAR") if spec.interpret else spec)


def _project_values(db, source, sql):
    alias = "input_" + uuid4().hex
    db.register(alias, source)
    try:
        # An ungrouped ordinal also makes aggregates fail binding instead of collapsing rows.
        ordinal = qi("_pos_" + uuid4().hex)
        query = (f"SELECT {sql} AS value, {ordinal} FROM "
                 f"(SELECT *, row_number() OVER () AS {ordinal} FROM {alias}) ORDER BY {ordinal}")
        return db.execute(query).fetch_arrow_table().column(0)
    finally:
        db.unregister(alias)


def _interpret(values, spec, context):
    if spec.interpret:
        values, reports = interpret_calculated(values, spec, context.rules, context.policy)
        if not spec.hidden:
            context.reports.extend(reports)
    return values


def command_values(db, tables, spec, context, offset=0):
    values = ColumnCommands(spec, context).values(tables, offset)
    if spec.interpret or spec.dtype == "VARCHAR":
        return _interpret(values, spec, context)
    return _project_values(db, pa.table({"v": values}), _typed(spec, "v"))


def calculate_table(db, table, spec, context, offset=0):
    """Keep source arrays intact and append exactly one value per row in input order."""
    try:
        spec.check_name(table.column_names)
        if spec.mode == "command":
            return table.append_column(spec.name, command_values(db, (table,), spec, context, offset))
        types = None
        if spec.mode in ("operation", "date", "regex", "formula"):
            types = {f.name: str(f.type) for f in table.schema}
            spec.check_types(types)
        raw = replace(spec, dtype="VARCHAR") if spec.interpret else spec
        if spec.mode == "python":
            function = RowFunction(spec.expression)
            data = pa.array(function.values(table, spec, offset), type=pa.string())
            values = _project_values(db, pa.table({"v": data}), _typed(raw, "v"))
        else:
            values = _project_values(db, table, expression(raw, context, types=types))
        if len(values) != table.num_rows:
            raise ValueError(tr("calc.scalar"))
        return table.append_column(spec.name, _interpret(values, spec, context))
    except (ValueError, TypeError, duckdb.Error, OverflowError, OSError) as exc:
        raise CdwError(ErrorCode.INVALID_QUERY, tr("calc.error").format(name=spec.name, error=exc)) from exc


def apply_calculations(frame, specs, context, *, hidden_types=None):
    import polars as pl

    table = frame.to_arrow()
    with private_engine() as db:
        for spec in specs:
            table = calculate_table(db, table, spec, context)
    # Evaluate in definition order. Only the final projection changes display order.
    names = list(frame.columns)
    placements = {}
    for spec in specs:
        if spec.hidden:
            if hidden_types is not None:
                hidden_types[spec.name] = str(table.schema.field(spec.name).type)
            continue
        names.insert(spec.insertion_index(names, placements=placements), spec.name)
        if spec.position_key is not None:
            placements[spec.name] = spec.position_key
    return pl.from_arrow(table.select(names))
