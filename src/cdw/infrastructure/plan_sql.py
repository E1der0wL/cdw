"""DuckDB queries for structured steps. Values and identifiers never become SQL syntax."""
from types import MappingProxyType
from uuid import uuid4

import duckdb

from cdw.domain.calculations import Calculation, CalculationSchema, runtime_step
from cdw.infrastructure.calculations import expression
from cdw.domain.contracts import CdwError, ErrorCode
from cdw.domain.join_keys import JoinKeys
from cdw.domain.steps import CAST_TYPES
from cdw.domain.temporal import TIME_PARTS
from cdw.i18n import tr
from cdw.infrastructure.duckdb_session import quote_identifier as col, quote_literal as literal


def fields(names):
    return ", ".join(map(col, names))


def aggregate(row):
    name, function, label = row
    arg = col(name)
    if function == "rows":
        expr = "count(*)"
    elif function == "distinct":
        expr = f"count(DISTINCT {arg})"
    elif function == "concat":
        expr = f"string_agg(CAST({arg} AS VARCHAR), ', ')"
    elif function in ("sum", "avg", "min", "max", "count", "median", "stddev", "first", "last"):
        expr = f"{function}({arg})"
    else:
        raise ValueError(tr("plan.invalid"))
    return expr + (f" AS {col(label)}" if label else "")


def _pivot_totals(source, groups, axes, include_subtotals):
    # Expand only when requested. Re-aggregate original values even for averages and distinct counts.
    levels = range(len(groups), -1, -1) if include_subtotals else (len(groups), 0)
    queries = []
    for level in levels:
        for total_column in (False, True):
            labels = {}
            if level < len(groups):
                labels[groups[level]] = tr("plan.subtotal") if level else tr("plan.grand")
                labels.update(dict.fromkeys(groups[level + 1:], ""))
            if total_column:
                labels[axes[0]] = tr("plan.grand")
                labels.update(dict.fromkeys(axes[1:], ""))
            project = []
            for key in (*groups, *axes):
                raw = f"CAST({col(key)} AS VARCHAR)"
                reserved = literal(tr("plan.grand")) + ", " + literal(tr("plan.subtotal"))
                expr = (literal(labels[key]) if key in labels else
                        f"CASE WHEN {raw} IN ({reserved}) THEN error({literal(tr('plan.reserved_total'))}) "
                        f"ELSE {raw} END")
                project.append(f"{expr} AS {col(key)}")
            queries.append(f"SELECT * REPLACE ({', '.join(project)}) FROM {source}")
    return "(" + " UNION ALL ".join(queries) + ")"


def grouped(source, step):
    groups = step["groups"]
    values = ", ".join(map(aggregate, step["values"]))
    if not values:
        raise ValueError(tr("plan.invalid"))
    by = " GROUP BY " + fields(groups) if groups else ""
    if step["kind"] == "pivot":
        if not step["axes"] or not groups:
            raise ValueError(tr("plan.invalid"))
        totals = step.get("totals", "none")
        if totals != "none":
            source = _pivot_totals(source, groups, step["axes"], totals == "both")
        return f"PIVOT {source} ON {fields(step['axes'])} USING {values}{by}"
    prefix = fields(groups) + ", " if groups else ""
    return f"SELECT {prefix}{values} FROM {source}{by}"


def condition(row):
    name, op, value = row
    key = col(name)
    if op in ("empty", "filled"):
        return f"{key} IS " + ("NULL" if op == "empty" else "NOT NULL")
    if op in ("contains", "starts_with", "ends_with"):
        return f"{op}(CAST({key} AS VARCHAR), {literal(value)})"
    if op not in ("=", "<>", ">", "<", ">=", "<="):
        raise ValueError(tr("plan.invalid"))
    return f"{key} {op} {literal(value)}"


def join_sql(left, step, relation=col):
    mode = step["mode"]
    if mode not in ("LEFT", "INNER", "RIGHT", "FULL", "ANTI", "SEMI"):
        raise ValueError(tr("plan.invalid"))
    keys = JoinKeys.read(step)
    pairs = step["pairs"]
    using = len(keys.combine) == len(pairs) and all(a == b for a, b in pairs)
    if using:
        condition = f"USING ({fields(a for a, _ in pairs)})"
    else:
        condition = "ON " + " AND ".join(f"a.{col(a)} = b.{col(b)}" for a, b in pairs)

    def star(alias, excluded):
        return alias + ".*" + (f" EXCLUDE ({fields(excluded)})" if excluded else "")

    projection = star("a", keys.left_drop)
    if keys.combine:
        # A qualified star alone would lose unmatched right-side keys even with USING.
        replacements = []
        for a, b in keys.combine:
            value = col(a) if using else f"COALESCE(a.{col(a)}, b.{col(b)})"
            replacements.append(f"{value} AS {col(a)}")
        projection += " REPLACE (" + ", ".join(replacements) + ")"
    if mode not in ("ANTI", "SEMI"):
        if selected := step["columns"]:
            projection += "".join(f", b.{col(c)}" for c in keys.right_columns(selected, ()))
        else:
            projection += ", " + star("b", keys.right_drop)
    return f"SELECT {projection} FROM {left} a {mode} JOIN {relation(step['right'])} b {condition}"


def repeated_join_keys(db, step):
    """Check duplicate keys on both sides without materializing the join."""
    def repeated(name, keys):
        return f"(SELECT {fields(keys)} FROM {col(name)} GROUP BY ALL HAVING count(*) > 1)"

    left, right = zip(*step["pairs"])
    on = " AND ".join(f"a.{col(x)} = b.{col(y)}" for x, y in step["pairs"])
    return db.execute(f"SELECT 1 FROM {repeated(step['input'], left)} a "
                      f"JOIN {repeated(step['right'], right)} b ON {on} LIMIT 1").fetchone() is not None


def merge_sql(left, step, relation=col):
    sql = f"SELECT * FROM {left}"
    if step["kind"] == "merge":
        projection = ", ".join(f"{col(old)} AS {col(new)}" for old, new in step.get("pairs", [])) or "*"
        sql += f" UNION ALL BY NAME SELECT {projection} FROM {relation(step['right'])}"
    if not step.get("keys") or step.get("match") == "any":
        return sql
    position = col("_cdw_" + uuid4().hex)
    order = "DESC" if step["conflict"] == "update" else "ASC"
    return (f"SELECT * EXCLUDE ({position}) FROM (SELECT row_number() OVER () AS {position}, * FROM ({sql})) "
            f"QUALIFY row_number() OVER (PARTITION BY {fields(step['keys'])} ORDER BY {position} {order}) = 1 "
            f"ORDER BY {position}")


def can_transform_sql(text):
    """Parse only. No catalog binding or execution while typing."""
    try:
        statements = duckdb.extract_statements(text)
    except duckdb.Error:
        return False
    return len(statements) == 1 and statements[0].type.name == "SELECT"


def query_body(text):
    """Remove only a terminating semicolon, respecting literals and comments."""
    raw = text.encode("utf-8")
    tokens = duckdb.tokenize(text)
    for offset, _ in tokens:
        if raw[offset:offset + 1] == b";":
            if offset != tokens[-1][0]:
                raise CdwError(ErrorCode.INVALID_QUERY)
            return (raw[:offset] + raw[offset + 1:]).decode("utf-8")
    return text


def requires_materialization(step):
    return step["kind"] in ("merge", "dedup") and step.get("keys") and step.get("match") == "any"


def _ordered_merge_sql(step, relation):
    """Render any-key conflicts in one query, including ordered key release."""
    keys = [col(key) for key in step["keys"]]
    position = col("_cdw_pos_" + uuid4().hex)
    # Separate the user's columns from the working columns and their aliases.
    nulls = " OR ".join(f"{key} IS NULL" for key in keys)
    projected = ", ".join(f"{key} AS k{i}" for i, key in enumerate(keys))
    columns = ", ".join(f"k{i}" for i in range(len(keys)))
    windows = [f"PARTITION BY k{i}" for i in range(len(keys))]
    if step["conflict"] == "update":
        # A row is replaced by the first later row sharing any key. Two rows
        # replaced at the same position would make that update ambiguous.
        following = ", ".join(f"lead(pos) OVER ({window} ORDER BY pos)" for window in windows)
        choose = f"""replacements AS (
    SELECT pos, least({following}) AS replaced_by FROM keyed
  )
  SELECT pos FROM replacements WHERE replaced_by IS NULL
    AND CASE WHEN EXISTS (
      SELECT 1 FROM replacements WHERE replaced_by IS NOT NULL GROUP BY replaced_by HAVING count(*) > 1
    ) THEN error({literal(tr("keys.ambiguous"))}) ELSE true END"""
    else:
        # In each round accept all rows first on every key, then remove those
        # rows and their direct conflicts. Reconsider the rest in source order.
        first = " AND ".join(f"pos = min(pos) OVER ({window})" for window in windows)
        blocked = " OR ".join(f"bool_or(chosen) OVER ({window})" for window in windows)
        choose = f"""rounds AS (
    SELECT *, {first} AS chosen FROM keyed
    UNION ALL
    SELECT *, {first} AS chosen FROM (
      SELECT pos, {columns} FROM rounds QUALIFY NOT ({blocked})
    )
  )
  SELECT pos FROM rounds WHERE chosen"""
    return f"""WITH batch AS MATERIALIZED (
    SELECT row_number() OVER () AS {position}, * FROM ({step_sql(step, relation)})
  ), keyed AS (
    SELECT CASE WHEN {nulls} THEN error({literal(tr("keys.null"))}) ELSE {position} END AS pos,
           {projected} FROM batch
  ), retained AS (
    WITH RECURSIVE {choose}
  )
  SELECT * EXCLUDE ({position}) FROM batch
  WHERE {position} IN (SELECT pos FROM retained) ORDER BY {position}"""


def execution_steps(steps):
    """Skip unchecked operations, retaining aliases needed by subsequent SQL."""
    end = len(steps)
    while end and not steps[end - 1].get("enabled", True):
        end -= 1
    for index in range(end):
        step = steps[index]
        if step.get("enabled", True):
            yield step
        else:
            # A view preserves quoted table references without rewriting user SQL.
            yield dict(kind="sql", name=step["name"], input=step["input"],
                       sql=f"SELECT * FROM {col(step['input'])}")


def standalone_step_sql(step, relation=col):
    """Render one operation without relying on the plan engine's temporary tables."""
    return _ordered_merge_sql(step, relation) if requires_materialization(step) else step_sql(step, relation)


def plan_sql(sources, steps, *, base=None, schemas=None):
    """Render transformations as one executable, editable query."""
    if not sources:
        return ""
    prepared = []
    for step in execution_steps(steps):
        if step["kind"] == "calculate":
            spec = Calculation.read(step["calculation"])
            if runtime_step(step) or spec.hidden:
                return ""
            needs_position = spec.position_key is not None and "column_prefix" not in step
            if needs_position and (not schemas or step["input"] not in schemas):
                return ""
            if needs_position or (spec.mode == "formula" and schemas and step["input"] in schemas):
                schema = schemas[step["input"]]
                if not isinstance(schema, CalculationSchema):
                    schema = CalculationSchema(schema)
                step = schema.bind_calculation(step)
        prepared.append(step)
    return _render_query(prepared, base or sources[0].alias, col)


def workspace_sql(tables, steps):
    """Use catalog-qualified identifiers only for known workspace tables."""
    qualified = {table.name for table in tables}
    names = {table.display_name.casefold() for table in tables}

    def relation(name):
        if name in qualified:
            return name
        if name.casefold() in names:
            return f"temp.main.{col(name)}"
        return col(name)

    return _render_query(steps, None, relation)


def _render_query(steps, name, relation):
    statements = []
    for step in steps:
        name = step["name"]
        body = standalone_step_sql(step, relation)
        statements.append(f"{col(name)} AS (\n  {body}\n)")
    prefix = "WITH " + ",\n".join(statements) + "\n" if statements else ""
    return prefix + f"SELECT * FROM {col(name)}"


def _list_sql(source, step):
    key = col(step["column"])
    operation = step["operation"]
    if operation == "expand":
        return f"SELECT * REPLACE (unnest({key}) AS {key}) FROM {source}"
    if operation == "contains":
        return f"SELECT * FROM {source} WHERE list_contains({key}, {literal(step['value'])})"
    if operation == "length":
        expression = f"array_length({key})"
    elif operation == "extract":
        index = step["piece"]
        if type(index) is not int or not 1 <= index <= 2**63 - 1:
            raise ValueError(tr("list.position_error"))
        expression = f"CASE WHEN array_length({key}) >= {index} THEN list_extract({key}, {index}) END"
    elif operation == "join":
        expression = (f"CASE WHEN array_length({key}) = 0 THEN '' "
                      f"ELSE array_to_string({key}, {literal(step['separator'])}) END")
    else:
        raise ValueError(tr("plan.invalid"))
    return f"SELECT *, {expression} AS {col(step['label'])} FROM {source}"


def _render_sql(step, relation):
    return query_body(step["sql"])


def _render_group(step, relation):
    source = relation(step["input"])
    return grouped(source, step)


def _render_join(step, relation):
    source = relation(step["input"])
    return join_sql(source, step, relation)


def _render_merge(step, relation):
    source = relation(step["input"])
    return merge_sql(source, step, relation)


def _render_filter(step, relation):
    source = relation(step["input"])
    op = " OR " if step.get("any") else " AND "
    return f"SELECT * FROM {source} WHERE " + op.join(map(condition, step["conditions"]))


def _render_sort(step, relation):
    source = relation(step["input"])
    keys = [col(key) + (" DESC" if direction == "desc" else " ASC") for key, direction in step["sort"]]
    return f"SELECT * FROM {source} ORDER BY " + ", ".join(keys)


def _render_select(step, relation):
    source = relation(step["input"])
    return f"SELECT {fields(step['columns'])} FROM {source}"


def _render_rename(step, relation):
    source = relation(step["input"])
    names = ", ".join(f"{col(a)} AS {col(b)}" for a, b in step["pairs"])
    return f"SELECT * RENAME ({names}) FROM {source}"


def _render_cast(step, relation):
    source = relation(step["input"])
    casts = []
    for key, dtype in step["pairs"]:
        if dtype not in CAST_TYPES:
            raise ValueError(tr("plan.invalid"))
        casts.append(f"CAST({col(key)} AS {dtype}) AS {col(key)}")
    return f"SELECT * REPLACE ({', '.join(casts)}) FROM {source}"


def _render_limit(step, relation):
    source = relation(step["input"])
    if int(step["count"]) <= 0:
        raise CdwError(ErrorCode.INVALID_QUERY, tr("plan.invalid"))
    return f"SELECT * FROM {source} LIMIT {int(step['count'])}"


def _render_tail(step, relation):
    source = relation(step["input"])
    if int(step["count"]) <= 0:
        raise CdwError(ErrorCode.INVALID_QUERY, tr("plan.invalid"))
    order = col("_cdw_" + uuid4().hex)
    return (f"SELECT * EXCLUDE ({order}) FROM (SELECT *, row_number() OVER () AS {order} "
            f"FROM {source} ORDER BY {order} DESC LIMIT {int(step['count'])}) ORDER BY {order}")


def _render_unpivot(step, relation):
    source = relation(step["input"])
    return (f"UNPIVOT {source} ON {fields(step['columns'])} INTO "
            f"NAME {col(step['key'])} VALUE {col(step['value'])}")


def _render_list(step, relation):
    source = relation(step["input"])
    return _list_sql(source, step)


def _render_split(step, relation):
    source = relation(step["input"])
    return (f"SELECT *, split_part(CAST({col(step['column'])} AS VARCHAR), "
            f"{literal(step['separator'])}, {int(step['piece'])}) AS {col(step['label'])} FROM {source}")


def _render_date(step, relation):
    source = relation(step["input"])
    part = literal(step["part"])
    key = col(step["column"])
    dtype = "TIME" if step["part"] in TIME_PARTS else "TIMESTAMP"
    # The same saved SQL may bind a different source type on the next run.
    # DuckDB cannot cast TIMESTAMPTZ directly to TIME. Project it in UTC first.
    stamp = (f"CASE WHEN typeof({key}) = 'TIMESTAMP WITH TIME ZONE' "
             f"THEN CAST(timezone('UTC', CAST({key} AS TIMESTAMPTZ)) AS {dtype}) "
             f"ELSE CAST({key} AS {dtype}) END")
    return f"SELECT *, date_part({part}, {stamp}) AS {col(step['label'])} FROM {source}"


def _render_replace(step, relation):
    source = relation(step["input"])
    key, value = col(step["column"]), literal(step["value"])
    test = f"{key} IS NULL" if step["kind"] == "fill" else f"{key} = {literal(step['old'])}"
    return f"SELECT * REPLACE (CASE WHEN {test} THEN {value} ELSE {key} END AS {key}) FROM {source}"


def _render_calculate(step, relation):
    source = relation(step["input"])
    spec = Calculation.read(step["calculation"])
    value = f"{expression(spec, types=step.get('formula_types'))} AS {col(spec.name)}"
    if spec.position_key is not None:
        if "column_prefix" not in step and spec.position_key != 1:
            raise ValueError(tr("calc.invalid_position"))
        prefix = step.get("column_prefix", ())
        if prefix is not None:
            if not prefix:
                return f"SELECT {value}, * FROM {source}"
            names = fields(prefix)
            return f"SELECT {names}, {value}, * EXCLUDE ({names}) FROM {source}"
    return f"SELECT *, {value} FROM {source}"


STEP_RENDERERS = MappingProxyType({
    "sql": _render_sql,
    "group": _render_group,
    "pivot": _render_group,
    "join": _render_join,
    "merge": _render_merge,
    "dedup": _render_merge,
    "filter": _render_filter,
    "sort": _render_sort,
    "select": _render_select,
    "rename": _render_rename,
    "cast": _render_cast,
    "limit": _render_limit,
    "tail": _render_tail,
    "unpivot": _render_unpivot,
    "list": _render_list,
    "split": _render_split,
    "date": _render_date,
    "replace": _render_replace,
    "fill": _render_replace,
    "calculate": _render_calculate,
})


def step_sql(step, relation=col):
    render = STEP_RENDERERS.get(step["kind"])
    if render is None:
        raise CdwError(ErrorCode.INVALID_QUERY, tr("plan.invalid"))
    return render(step, relation)
