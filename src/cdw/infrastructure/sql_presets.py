"""DuckDB SELECT dependency analysis. Never run the user's query while discovering sources."""
import json

import duckdb

from cdw.domain.contracts import CdwError, ErrorCode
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


def _shorten_qualifiers(value, aliases):
    """Keep fully qualified column references bound to the remapped input."""
    if isinstance(value, list):
        for child in value:
            _shorten_qualifiers(child, aliases)
    elif isinstance(value, dict):
        names = value.get("column_names", ())
        if value.get("class") == "COLUMN_REF" and len(names) >= 3:
            prefix = tuple(n.casefold() for n in names[:-1])
            for parts, alias in aliases.items():
                if prefix == tuple(n.casefold() for n in parts[-len(prefix):]):
                    value["column_names"] = [alias, names[-1]]
                    break
        for child in value.values():
            _shorten_qualifiers(child, aliases)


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


def query_references(sql):
    """Parse only. Use a private cursor so a readiness check cannot consume another result."""
    try:
        with duckdb.default_connection().cursor() as cursor:
            parsed = json.loads(cursor.execute("SELECT json_serialize_sql(?)", [sql]).fetchone()[0])
        if not parsed.get("error"):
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
            statements = db.extract_statements(sql)
            if len(statements) != 1 or statements[0].type.name != "SELECT":
                raise CdwError(ErrorCode.INVALID_QUERY, tr("sqlpreset.select"))
            parsed = json.loads(db.execute("SELECT json_serialize_sql(?)", [sql]).fetchone()[0])
            if parsed.get("error"):
                raise CdwError(ErrorCode.INVALID_QUERY, parsed.get("error_message", ""))
            if reserved is not None:
                reserved.update(_cte_names(parsed))
            used = {}
            rewrite = False
            qualifiers = {}
            for node in sorted(_tables(parsed), key=lambda n: n["query_location"]):
                catalog, schema, table = _reference(node)
                source = _match((catalog, schema, table), available)
                used[source.parts] = source
                if remap and source.parts in remap:
                    dest = remap[source.parts]
                    if not node.get("alias") and (dest[-1] != node["table_name"] or schema or catalog):
                        node["alias"] = node["table_name"]
                        qualifiers[source.parts] = node["alias"]
                    if (catalog, schema, table) != dest:
                        node["catalog_name"], node["schema_name"], node["table_name"] = dest
                        rewrite = True
                elif not catalog:
                    node["catalog_name"], node["schema_name"], node["table_name"] = source.parts
                    rewrite = True
            if qualifiers:
                _shorten_qualifiers(parsed, qualifiers)
            bound = db.execute("SELECT json_deserialize_sql(?)", [json.dumps(parsed)]).fetchone()[0] if rewrite else sql
            return tuple(used.values()), query_body(bound)
    except duckdb.Error as exc:
        raise CdwError(ErrorCode.INVALID_QUERY, str(exc)) from exc


def task_query(sql, available):
    """Rebind saved SQL to private task relations. Never attach the desktop session."""
    from cdw.domain.plans import PlanSource

    names, remap, sources = set(), {}, []
    used, _ = resolve_query(sql, available, reserved=names)
    for item in used:
        alias = item.table
        suffix = 1
        while alias.casefold() in names:
            suffix += 1
            alias = f"{item.table}_{suffix}"
        names.add(alias.casefold())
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
