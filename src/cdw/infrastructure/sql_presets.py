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


def resolve_query(sql, available):
    """Return unique physical inputs in SQL order and a catalog-bound SELECT."""
    try:
        with duckdb.connect(config=DuckDBSession.CONNECTION_OPTIONS) as db:
            statements = db.extract_statements(sql)
            if len(statements) != 1 or statements[0].type.name != "SELECT":
                raise CdwError(ErrorCode.INVALID_QUERY, tr("sqlpreset.select"))
            parsed = json.loads(db.execute("SELECT json_serialize_sql(?)", [sql]).fetchone()[0])
            if parsed.get("error"):
                raise CdwError(ErrorCode.INVALID_QUERY, parsed.get("error_message", ""))
            used = {}
            rewrite = False
            for node in sorted(_tables(parsed), key=lambda n: n["query_location"]):
                catalog, schema, table = (node[k].casefold() for k in ("catalog_name", "schema_name", "table_name"))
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
                source = candidates[0]
                used[source.parts] = source
                if not catalog:
                    node["catalog_name"], node["schema_name"], node["table_name"] = source.parts
                    rewrite = True
            bound = db.execute("SELECT json_deserialize_sql(?)", [json.dumps(parsed)]).fetchone()[0] if rewrite else sql
            return tuple(used.values()), query_body(bound)
    except duckdb.Error as exc:
        raise CdwError(ErrorCode.INVALID_QUERY, str(exc)) from exc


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
