"""Parse drafts and bind SELECT names against an isolated, empty schema."""
from dataclasses import dataclass
import json
import re

import duckdb

from cdw.i18n import tr
from cdw.infrastructure.duckdb_session import qualified, quote_identifier


@dataclass(frozen=True)
class Diagnostic:
    message: str
    start: int
    end: int


def _diagnostic(sql, error, prefix=""):
    _, _, raw = str(error).partition(": ")
    if not raw.startswith("{"):
        return None
    info = json.loads(raw)
    message = info["exception_message"].splitlines()[0]
    if info["exception_type"] == "Parser" and not prefix:
        label = tr("sql.syntax")
    elif info.get("error_subtype") == "COLUMN_NOT_FOUND":
        label = tr("sql.column").format(name=info["name"])
    elif info.get("error_subtype") == "MISSING_ENTRY" and info.get("type") == "Table":
        label = tr("sql.table").format(name=info["name"])
    elif match := re.search(r'does not have a column named "(.+)"', message):
        label = tr("sql.column").format(name=match[1])
    elif match := re.match(r'(?:Referenced table|Catalog) "(.+)" (?:not found|does not exist)', message):
        label = tr("sql.table").format(name=match[1])
    elif match := re.match(r'Ambiguous reference to column name "(.+?)"', message):
        label = tr("sql.ambiguous").format(name=match[1])
    else:
        # Placeholder types are intentionally unknown. Leave type checking to execution.
        return None
    if "position" not in info:
        return Diagnostic(label, 0, 0)
    offset = max(0, int(info["position"]) - len(prefix))
    start = len(sql.encode()[:offset].decode(errors="ignore"))
    if start >= len(sql):
        start = max(0, len(sql.rstrip()) - 1)
    token = re.match(r'(?:"(?:[^"]|"")*"|[\w$]+)(?:\.(?:"(?:[^"]|"")*"|[\w$]+))*', sql[start:])
    line = sql.count("\n", 0, start) + 1
    return Diagnostic(tr("sql.line").format(line=line, message=label), start, start + (token.end() if token else 1))


def _references(db, sql):
    # Inspect the parsed tree before binding. In particular never bind file readers,
    # query(), or other table functions that can perform work during planning.
    tree = db.execute("SELECT json_serialize_sql(?, skip_empty:=true, skip_null:=true)", [sql]).fetchone()[0]
    root = json.loads(tree)
    if root["error"]:
        return None
    pending = [root]
    names = set()
    while pending:
        item = pending.pop()
        if isinstance(item, dict):
            if item.get("type") in ("TABLE_FUNCTION", "PIVOT"):
                return None
            if item.get("type") == "BASE_TABLE":
                names.add(item["table_name"].casefold())
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)
    return names


def _prepare_schema(db, catalog, names):
    attached = {"memory", "temp"}
    short = {}
    for parts, columns in catalog.items():
        if parts[-1].casefold() not in names:
            continue
        if not columns:
            return False  # Source still loading.
        key = parts[-1].casefold()
        short[key] = parts if key not in short and len(parts) == 3 else None
        if len(parts) == 3:
            database, schema, _ = parts
            if database not in attached:
                db.execute(f"ATTACH ':memory:' AS {quote_identifier(database)}")
                attached.add(database)
            if schema != "main":
                db.execute(f"CREATE SCHEMA IF NOT EXISTS {qualified(database, schema)}")
        fields = ", ".join(f"{quote_identifier(name)} VARCHAR" for name in columns)
        storage = "TEMP TABLE" if len(parts) == 1 or parts[:2] == ("temp", "main") else "TABLE"
        db.execute(f"CREATE {storage} {qualified(*parts)} ({fields})")
    # Mirror the editor's unambiguous short names without duplicating suggestions.
    for parts in short.values():
        if parts and parts[:2] not in (("memory", "main"), ("temp", "main")):
            db.execute(f"CREATE TEMP VIEW {quote_identifier(parts[-1])} AS FROM {qualified(*parts)}")
    return True


def diagnose_sql(sql, catalog):
    config = {"enable_external_access": "false", "python_enable_replacements": "false", "threads": "1",
              "autoinstall_known_extensions": "false", "autoload_known_extensions": "false"}
    with duckdb.connect(config=config) as db:
        db.execute("SET errors_as_json=true")
        try:
            statements = db.extract_statements(sql)
        except duckdb.Error as error:
            return _diagnostic(sql, error)
        if len(statements) != 1 or statements[0].type.name != "SELECT":
            return None
        names = _references(db, sql)
        if names is None or not _prepare_schema(db, catalog, names):
            return None
        prefix = "DESCRIBE "
        try:
            db.execute(prefix + sql)
        except duckdb.Error as error:
            return _diagnostic(sql, error, prefix)
    return None
