"""Bind the data editor to its visible, session-local table catalog."""
from collections import Counter
from dataclasses import replace
import json
from uuid import uuid4

from cdw.domain.contracts import CdwError, ErrorCode
from cdw.domain.sheets import Grid
from cdw.domain.sql_names import quote_identifier
from cdw.domain.workspace import EditorSheet
from cdw.i18n import tr
from cdw.infrastructure.editor_sql import _NAME, _tokens, execute_staged, sheet_views
from cdw.infrastructure.sql_presets import bind_select, resolve_inputs, validate_table_functions


def _direct(node):
    """Only an unmodified SELECT * can reuse the original working table."""
    fields = node.get("select_list", ())
    source = node.get("from_table", {})
    return (node["type"] == "SELECT_NODE" and source.get("type") == "BASE_TABLE"
            and not node.get("cte_map", {}).get("map") and not source.get("sample")
            and not source.get("column_name_alias") and not source.get("at_clause")
            and not any(node.get(key) for key in ("where_clause", "modifiers", "sample", "group_expressions",
                                                 "group_sets", "having", "qualify"))
            and len(fields) == 1 and fields[0]["class"] == "STAR"
            and not any(fields[0].get(k) for k in ("relation_name", "alias", "exclude_list", "replace_list", "rename_list",
                                                  "qualified_exclude_list", "columns", "expr")))


def bind_read(db, sql, catalog):
    parsed = json.loads(db.execute("SELECT json_serialize_sql(?)", [sql]).fetchone()[0])
    if parsed.get("error"):
        raise CdwError(ErrorCode.INVALID_QUERY, parsed.get("error_message", ""))
    validate_table_functions(parsed)
    node = parsed["statements"][0]["node"]
    direct = _direct(node)
    # Give only referenced grids transient aliases. Two files can contain the same table.
    sources = {s.name: s for s in catalog.tables}
    aliases = {}
    for sheet in catalog.sheets:
        if sheet.source:
            aliases[sources[sheet.source].parts] = ("", "", "_input_" + uuid4().hex)
        else:
            aliases[sheet.parts] = ("", "", sheet.name)
    used, bound = bind_select(db, sql, catalog.available, remap=aliases, parsed=parsed)
    sheets = tuple(replace(catalog.sheet_for(s), name=aliases[s.parts][-1]) for s in used if s.parts in aliases)
    return bound, sheets, used[0] if direct else None


def _reference(parts):
    return ("",) * (3 - len(parts)) + tuple(p.casefold() for p in parts)


def _input_names(available):
    """Recognize qualified names in expressions without touching unrelated identifiers."""
    names = Counter()
    prefixes = set()
    for source in available:
        db, schema, name = (part.casefold() for part in source.parts)
        names[name] += 1
        prefixes.update(((db, schema, name), (schema, name)))
        if schema == "main":
            prefixes.add((db, name))
    return names, prefixes


def _relation_starts(words):
    """Find table positions in DML. FROM in an expression does not introduce a table."""
    in_list = False
    scopes = []
    expression = False
    for i, word in enumerate(words[:-1]):
        if word == "(":
            scopes.append((in_list, expression))
            expression = i > 0 and words[i-1] in {"EXTRACT", "SUBSTRING", "TRIM", "OVERLAY"}
            in_list = False
        elif word == ")" and scopes:
            in_list, expression = scopes.pop()
        elif word in {"WHERE", "ON", "SET", "GROUP", "HAVING", "ORDER", "UNION", "LIMIT"}:
            in_list = False
        elif word == "FROM" and (expression or (i and words[i-1] == "DISTINCT")):
            continue
        elif word in {"FROM", "JOIN", "USING"} or (word == "," and in_list):
            in_list = True
            if not words[i+1]:
                # A quoted string in FROM is DuckDB's implicit file reader.
                raise CdwError(ErrorCode.INVALID_QUERY, tr("data.open_target"))
            yield i + 1


def _read_sources(statement, catalog, target):
    """Bind read operands of DML, which DuckDB does not serialize as a SELECT."""
    inputs = {target.name: target}
    available = catalog.available
    names, prefixes = _input_names(available)
    local = set()

    def rewrite(sql):
        raw = sql.encode()
        tokens = list(_tokens(sql))
        words = [token.upper() for _, token in tokens]
        starts = set(_relation_starts(words))
        edits = []
        i = 0
        while i < len(tokens):
            start, word = tokens[i]
            relation = i in starts
            i += 1
            if not _NAME.fullmatch(word):
                continue
            parts = [word]
            while i + 1 < len(tokens) and words[i] == "." and _NAME.fullmatch(tokens[i+1][1]):
                parts.append(tokens[i+1][1])
                i += 2
            key = tuple(s.strip('"').replace('""', '"').casefold() for s in parts)
            if words[i:i+2] == ["AS", "("]:
                local.add(key[0])
            size = next((n for n in (3, 2) if len(key) >= n and key[:n] in prefixes), 0)
            if not size:
                if not relation or key[0] in local:
                    continue
                if words[i:i+1] == ["("]:
                    continue
                if len(parts) != 1 or key[0] not in names:
                    raise CdwError(ErrorCode.INVALID_QUERY, tr("sqlpreset.missing").format(name=".".join(parts)))
                size = 1
            source, = resolve_inputs((_reference(key[:size]),), available)
            sheet = catalog.sheet_for(source)
            if sheet:
                alias = key[size-1] if names[key[size-1]] == 1 else sheet.name
                inputs[alias] = replace(sheet, name=alias)
                replacement = quote_identifier(alias)
            else:
                replacement = source.quoted_name
            end = tokens[i-1-2*(len(parts)-size)][0] + len(parts[size-1].encode())
            edits.append((start, end, replacement.encode()))
        for start, end, text in reversed(edits):
            raw = raw[:start] + text + raw[end:]
        return raw.decode()

    rewritten = replace(statement, prefix=rewrite(statement.prefix), suffix=rewrite(statement.suffix))
    return rewritten, tuple(inputs.values())


def stage_table(db, catalog, statement, snapshots, open_table, check_cancel):
    source, = resolve_inputs((_reference(statement.parts),), catalog.available)
    sheet = catalog.sheet_for(source)
    created = None
    if not sheet:
        created = open_table(source)
        sheet = EditorSheet(source.display_name, created, Grid.start(created.result), source=source.name)
    try:
        target = replace(sheet, name="_target_" + uuid4().hex)
        edit, sheets = _read_sources(statement, catalog, target)
        with sheet_views(db, edit.redirect(target.name), sheets, snapshots.state, check_cancel) as views:
            return execute_staged(db, views[target.name], edit, check_cancel)
    except BaseException:
        if created:
            snapshots.release_result(created.id)
        raise
