"""Rename unqualified DuckDB relations without reformatting the user's SQL."""
import json
import re

import duckdb

from cdw.i18n import tr
from cdw.infrastructure.duckdb_session import quote_identifier


def _references(node, old, new, scope=frozenset()):
    if isinstance(node, list):
        for child in node:
            yield from _references(child, old, new, scope)
    if not isinstance(node, dict):
        return
    entries = node.get("cte_map", {}).get("map", [])
    for entry in entries:
        yield from _references(entry["value"], old, new, scope)
        scope = scope | {entry["key"].casefold()}
    if (node.get("type") == "BASE_TABLE" and not node.get("schema_name")
            and not node.get("catalog_name") and node["table_name"].casefold() == old and old not in scope):
        if new in scope:
            raise ValueError(tr("plan.rename_conflict"))
        yield node
    for key, child in node.items():
        if key != "cte_map":
            yield from _references(child, old, new, scope)


def query_sources(db, sql, *, qualified=None):
    """Read source names and optionally collect schema-qualified references."""
    tree = json.loads(db.execute("SELECT json_serialize_sql(?)", [sql]).fetchone()[0])
    return None if tree["error"] else _source_names(tree, qualified=qualified)


def required_relations(plan):
    """Trace only the reachable checked output, including SQL aliases and bypassed steps."""
    from cdw.infrastructure.plan_sql import execution_steps
    steps = tuple(execution_steps(plan.steps))
    required = {(steps[-1]["name"] if steps else plan.sources[0].alias).casefold()}
    if not steps:
        return required
    try:
        with duckdb.connect(config={"threads": 1, "enable_external_access": False}) as db:
            for step in reversed(steps):
                if step["name"].casefold() not in required:
                    continue
                if step["kind"] != "sql":
                    required.add(step["input"].casefold())
                    if "right" in step:
                        required.add(step["right"].casefold())
                    continue
                # Parse only. Never evaluate an expression or read a file to identify dependencies.
                names = query_sources(db, step["sql"])
                if names is None:
                    return None
                required.update(names)
    except (duckdb.Error, ValueError, KeyError, RecursionError):
        return None
    return required


def unused_sources(plan):
    required = required_relations(plan)
    if required is None:
        return ()
    return tuple(s.alias for s in plan.sources if s.alias.casefold() not in required)


def _source_names(node, scope=frozenset(), qualified=None):
    names = set()
    if isinstance(node, list):
        children = node
    elif isinstance(node, dict):
        if node.get("type") == "TABLE_FUNCTION":
            # Dynamic relations such as query_table cannot be resolved statically.
            return None
        if node.get("type") == "BASE_TABLE":
            name = node["table_name"].casefold()
            if node.get("schema_name") or node.get("catalog_name"):
                if qualified is not None:
                    qualified.add(name)
                return {name}
            return set() if name in scope else {name}
        for entry in node.get("cte_map", {}).get("map", []):
            refs = _source_names(entry["value"], scope, qualified)
            if refs is None:
                return None
            names.update(refs)
            scope = scope | {entry["key"].casefold()}
        children = (v for k, v in node.items() if k != "cte_map")
    else:
        return set()
    for child in children:
        refs = _source_names(child, scope, qualified)
        if refs is None:
            return None
        names.update(refs)
    return names


def rename_relation(sql, old, new):
    if old == new or not sql.strip():
        return sql
    # Locations are UTF-8 byte offsets. Parse only, never run the user's query.
    with duckdb.connect(config={"threads": 1, "enable_external_access": False}) as db:
        tree = json.loads(db.execute("SELECT json_serialize_sql(?)", [sql]).fetchone()[0])
    if tree["error"]:
        raise ValueError(tr("plan.rename_conflict"))
    raw = sql.encode()
    replacements = {}
    for node in _references(tree, old.casefold(), new.casefold()):
        start = node.get("query_location")
        if not isinstance(start, int) or start >= len(raw):
            raise ValueError(tr("plan.rename_conflict"))
        name = node["table_name"]
        token = quote_identifier(name) if raw[start:start+1] == b'"' else name
        if not raw.startswith(token.encode(), start):
            raise ValueError(tr("plan.rename_conflict"))
        replacement = quote_identifier(new)
        # Keep existing column qualifiers (jobs.id) valid after a source rename.
        if not node.get("alias") and re.search(
                rf'(?<!\w)(?:{re.escape(quote_identifier(name))}|{re.escape(name)})\s*\.', sql, re.I):
            replacement += " AS " + quote_identifier(name)
        replacements[start] = len(token.encode()), replacement.encode()
    for start, (length, value) in sorted(replacements.items(), reverse=True):
        raw = raw[:start] + value + raw[start+length:]
    return raw.decode()
