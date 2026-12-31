"""DuckDB SELECT dependency analysis. Never run the user's query while discovering sources."""
import json

import duckdb

from cdw.domain.contracts import CdwError, ErrorCode
from cdw.domain.sql_names import unique_name
from cdw.i18n import tr
from cdw.infrastructure.duckdb_session import DuckDBSession, MEMORY_TARGET, transaction, qualified
from cdw.infrastructure.plan_sql import query_body


def _tables(value, visible=frozenset()):
    if isinstance(value, list):
        for child in value:
            yield from _tables(child, visible)
    elif isinstance(value, dict):
        if value.get("type") == "BASE_TABLE":
            if value["catalog_name"] or value["schema_name"] or value["table_name"].casefold() not in visible:
                yield value
            return
        for entry in value.get("cte_map", {}).get("map", ()):
            name = entry["key"].casefold()
            query = entry["value"]["query"]
            recursive = query["node"]["type"] == "RECURSIVE_CTE_NODE"
            yield from _tables(query, visible | {name} if recursive else visible)
            visible = visible | {name}
        for key, child in value.items():
            if key != "cte_map":
                yield from _tables(child, visible)


def _unique_name(name, taken):
    alias = name
    suffix = 1
    while alias.casefold() in taken:
        suffix += 1
        alias = f"{name}_{suffix}"
    taken.add(alias.casefold())
    return alias


def _relations(node):
    """Only the FROM bindings in one SELECT, without descending into subqueries."""
    if node.get("type") == "JOIN":
        yield from _relations(node["left"])
        yield from _relations(node["right"])
    else:
        yield node


def _select_aliases(node, remapped, outer, reserved):
    # A correlated subquery must not hide the alias selected for an outer input.
    taken = reserved.union(alias.casefold() for alias in outer.values() if alias)
    local = {}
    relations = list(_relations(node["from_table"]))
    for relation in relations:
        if id(relation) not in remapped:
            name = relation.get("alias") or relation.get("table_name")
            if name:
                taken.add(name.casefold())
                local[(name.casefold(),)] = name
    for relation in relations:
        if id(relation) not in remapped:
            continue
        (catalog, schema, table), name = remapped[id(relation)]
        alias = _unique_name(name, taken)
        relation["alias"] = alias
        prefixes = {(table,), (schema, table), (catalog, schema, table)}
        if schema == "main":
            prefixes.add((catalog, table))
        for prefix in prefixes:
            # Two inputs with the same short name require a qualified reference.
            local[prefix] = alias if prefix not in local else None
    return outer | local


def _qualifier(aliases, prefix):
    key = tuple(n.casefold() for n in prefix)
    if key in aliases and aliases[key] is None:
        raise CdwError(ErrorCode.INVALID_QUERY, tr("sqlpreset.ambiguous").format(name=".".join(prefix)))
    return aliases.get(key)


def _shorten_qualifiers(value, remapped, reserved, aliases):
    """Resolve a qualifier in its SELECT scope before dropping the catalog name."""
    if isinstance(value, list):
        for child in value:
            _shorten_qualifiers(child, remapped, reserved, aliases)
    elif isinstance(value, dict):
        if value.get("type") == "SELECT_NODE":
            aliases = _select_aliases(value, remapped, aliases, reserved)
        names = value.get("column_names", ())
        if value.get("class") == "COLUMN_REF" and len(names) >= 2:
            alias = _qualifier(aliases, names[:-1])
            if alias:
                value["column_names"] = [alias, names[-1]]
        elif value.get("class") == "STAR" and value.get("relation_name"):
            name = value["relation_name"]
            value["relation_name"] = _qualifier(aliases, (name,)) or name
        for child in value.values():
            _shorten_qualifiers(child, remapped, reserved, aliases)


def _cte_names(node):
    if isinstance(node, list):
        for child in node:
            yield from _cte_names(child)
    elif isinstance(node, dict):
        for entry in node.get("cte_map", {}).get("map", ()):
            yield entry["key"].casefold()
        for child in node.values():
            yield from _cte_names(child)


def _reference(node):
    return tuple(node[k].casefold() for k in ("catalog_name", "schema_name", "table_name"))


def _match(reference, available):
    catalog, schema, table = reference
    name = ".".join(filter(None, (catalog, schema, table)))
    candidates = []
    for src in available:
        cat, sch, tbl = (part.casefold() for part in src.parts)
        if tbl != table or catalog and catalog != cat:
            continue
        if not schema or schema == sch or (not catalog and schema == cat and sch == "main"):
            candidates.append(src)
    if len(candidates) != 1:
        error = tr("sqlpreset.ambiguous") if candidates else tr("sqlpreset.missing")
        raise CdwError(ErrorCode.INVALID_QUERY, error.format(name=name))
    return candidates[0]


def validate_table_functions(parsed):
    """Workspace queries may generate rows but cannot look up another table by string or path."""
    pending = [parsed]
    while pending:
        item = pending.pop()
        if isinstance(item, list):
            pending.extend(item)
        elif isinstance(item, dict):
            if item.get("type") == "TABLE_FUNCTION":
                function = item["function"].get("function_name", "").casefold()
                if function not in {"range", "generate_series", "unnest", "repeat", "repeat_row",
                                    "json_each", "json_tree", "histogram", "histogram_values"}:
                    raise CdwError(ErrorCode.INVALID_QUERY, tr("data.open_target"))
            pending.extend(item.values())


def query_references(sql):
    """Parse only. Use a private cursor so a readiness check cannot consume another result."""
    try:
        with duckdb.default_connection().cursor() as cursor:
            parsed = json.loads(cursor.execute("SELECT json_serialize_sql(?)", [sql]).fetchone()[0])
        if not parsed.get("error"):
            validate_table_functions(parsed)
            return tuple(_reference(node) for node in _tables(parsed))
    except (duckdb.Error, RecursionError):
        pass
    raise CdwError(ErrorCode.INVALID_QUERY, tr("sqlpreset.select"))


def resolve_inputs(references, available):
    return tuple(_match(ref, available) for ref in references)


def resolve_query(sql, available, *, remap=None, reserved=None):
    """Return unique physical inputs in SQL order and a catalog-bound SELECT."""
    try:
        with duckdb.connect(config=DuckDBSession.CONNECTION_OPTIONS) as db:
            return bind_select(db, sql, available, remap=remap, reserved=reserved)
    except duckdb.Error as exc:
        raise CdwError(ErrorCode.INVALID_QUERY, str(exc)) from exc


def bind_select(db, sql, available, *, remap=None, reserved=None, parsed=None):
    """Bind on an existing connection, optionally reusing the editor's parsed SELECT."""
    statements = db.extract_statements(sql)
    if len(statements) != 1 or statements[0].type.name != "SELECT":
        raise CdwError(ErrorCode.INVALID_QUERY, tr("sqlpreset.select"))
    parsed = parsed or json.loads(db.execute("SELECT json_serialize_sql(?)", [sql]).fetchone()[0])
    if parsed.get("error"):
        raise CdwError(ErrorCode.INVALID_QUERY, parsed.get("error_message", ""))
    if reserved is not None:
        reserved.update(_cte_names(parsed))
    used = {}
    rewrite = False
    qualifiers = {}
    tables = sorted(_tables(parsed), key=lambda n: n["query_location"])
    for node in tables:
        catalog, schema, table = _reference(node)
        source = _match((catalog, schema, table), available)
        used[source.parts] = source
        if remap and source.parts in remap:
            dest = remap[source.parts]
            if not node.get("alias") and (dest[-1] != node["table_name"] or schema or catalog):
                parts = tuple(part.casefold() for part in source.parts)
                qualifiers[id(node)] = (parts, node["table_name"])
            if (catalog, schema, table) != dest:
                node["catalog_name"], node["schema_name"], node["table_name"] = dest
                rewrite = True
        elif not catalog:
            node["catalog_name"], node["schema_name"], node["table_name"] = source.parts
            rewrite = True
    if qualifiers:
        explicit = {node["alias"].casefold() for node in tables if node.get("alias")}
        _shorten_qualifiers(parsed, qualifiers, explicit, {})
    bound = db.execute("SELECT json_deserialize_sql(?)", [json.dumps(parsed)]).fetchone()[0] if rewrite else sql
    return tuple(used.values()), query_body(bound)


def task_query(sql, available):
    """Rebind saved SQL to private task relations. Never attach the desktop session."""
    from cdw.domain.plans import PlanSource

    names, remap, sources = set(), {}, []
    used, _ = resolve_query(sql, available, reserved=names)
    for item in used:
        alias = unique_name(item.table, names, fallback="source_data")
        names.add(alias)
        if item.path:
            source = PlanSource(alias, path=item.path, schema=item.schema, table=item.table, table_id=item.table_id)
        else:
            source = PlanSource(alias, preset_id=item.preset_id, parameters=item.parameters,
                                extra_arguments=item.extra_arguments)
        sources.append(source)
        remap[item.parts] = ("", "", alias)
    _, query = resolve_query(sql, used, remap=remap)
    return tuple(sources), query


def materialize(session, name, sql, cancel):
    """Publish a complete table or leave its previous version untouched."""
    try:
        db = session.connection(MEMORY_TARGET, create=False)
        table = qualified("memory", "source", name)
        statements = db.extract_statements(sql)
        if len(statements) != 1 or statements[0].type.name != "SELECT":
            raise CdwError(ErrorCode.INVALID_QUERY, tr("sqlpreset.select"))
        with transaction(db):
            rows = db.execute(f"CREATE OR REPLACE TABLE {table} AS\n{sql}\n").fetchone()[0]
            if cancel.is_set():
                raise CdwError(ErrorCode.CANCELLED)
        session.mark_updated(MEMORY_TARGET, "source", name)
        return rows
    except duckdb.InterruptException as exc:
        raise CdwError(ErrorCode.CANCELLED) from exc
    except duckdb.Error as exc:
        raise CdwError(ErrorCode.QUERY_FAILED, str(exc)) from exc
