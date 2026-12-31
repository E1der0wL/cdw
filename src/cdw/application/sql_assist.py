"""SQL completion for a snapshot of visible tables and their column names."""
import re

from cdw.domain.sql_names import display_qualified, quote_identifier
from cdw.infrastructure.sql_diagnostics import diagnose_sql


FUNCTIONS = (
    "CAST", "COUNT", "SUM", "AVG", "MIN", "MAX", "COALESCE",
    "UNNEST", "LIST_CONTAINS", "ARRAY_LENGTH", "LIST_EXTRACT", "ARRAY_TO_STRING",
)
KEYWORDS = (
    "SELECT", "FROM", "WHERE", "AS", "JOIN", "LEFT JOIN", "INNER JOIN", "RIGHT JOIN",
    "FULL JOIN", "ON", "USING", "GROUP BY", "HAVING", "ORDER BY", "ASC", "DESC",
    "DISTINCT", "LIMIT", "OFFSET", "WITH", "UNION ALL", "UNION", "BY NAME", "AND", "OR",
    "NOT", "NULL", "IS NULL", "IS NOT NULL", "IN", "BETWEEN", "LIKE", "ILIKE",
    "CASE", "WHEN", "THEN", "ELSE", "END", *FUNCTIONS,
    "OVER", "PARTITION BY", "UPDATE", "SET", "INSERT INTO", "DELETE FROM",
)
RESERVED = {word for clause in KEYWORDS for word in clause.split()} | {
    "TABLE", "PRIMARY", "KEY", "DEFAULT", "CHECK", "COLUMN", "CREATE", "DROP", "VALUES",
    "USER", "ALL", "TRUE", "FALSE", "FILTER", "WINDOW", "QUALIFY", "RETURNING", "CROSS",
}
TABLE_WORDS = {"FROM", "JOIN", "INTO", "UPDATE", "TABLE"}
TOKEN = re.compile(r"""--[^\n]*|/\*.*?(?:\*/|\Z)|'(?:[^']|'')*(?:'|\Z)|"(?:[^"]|"")*(?:"|\Z)|[\w$]+|[^\s]""", re.S)


def _raw(token):
    return token.strip('"').replace('""', '"')


def _identifier(name):
    if re.fullmatch(r"[^\W\d]\w*", name) and name.upper() not in RESERVED:
        return name
    return quote_identifier(name)


def _aliases(tokens):
    for i, word in enumerate(tokens[:-1]):
        if word.upper() not in TABLE_WORDS:
            continue
        i += 1
        parts = [_raw(tokens[i])]
        while i + 2 < len(tokens) and tokens[i + 1] == ".":
            i += 2
            parts.append(_raw(tokens[i]))
        i += 1
        if i < len(tokens) and tokens[i].upper() == "AS":
            i += 1
        alias = parts[-1]
        if i < len(tokens) and tokens[i].upper() not in RESERVED and re.match(r'[\w"]', tokens[i]):
            alias = _raw(tokens[i])
        yield alias.casefold(), tuple(p.casefold() for p in parts)


class SqlCatalog:
    """Keys are (alias,) in a task or (database, schema, table) in the workspace."""

    def __init__(self, tables, *, ddl=False, workspace=False):
        self.workspace = workspace
        self.ddl = ddl
        self.keywords = ("CREATE TABLE", "ALTER TABLE", "ADD COLUMN", "DROP COLUMN", "CREATE INDEX",
                         "ON", "DEFAULT", "PRIMARY KEY", "NOT NULL") if ddl else KEYWORDS
        self.tables = tables
        self._paths = [(tuple(p.casefold() for p in parts), parts, fields)
                       for parts, fields in tables.items()]
        self._short = {path for path, _, _ in self._paths if len(path) == 1}
        self.table_labels = frozenset(display_qualified(*parts) if len(parts) == 3 else _identifier(parts[0])
                                      for parts in tables)
        self.sheet_labels = frozenset(
            _identifier(parts[0]) if len(parts) == 1 else display_qualified(*parts)
            for parts in tables if workspace and (len(parts) == 1 or parts[:2] == ("temp", "main")))
        # Many files expose the same schema. Deduplicate once per catalog update.
        self._columns = tuple(dict.fromkeys(name for fields in tables.values() for name in fields))

    def diagnose(self, sql):
        return diagnose_sql(sql, self.tables)

    def complete(self, sql, position, *, manual=False):
        before, starts, fragment = [], [], ""
        for match in TOKEN.finditer(sql[:position]):
            token = match[0]
            if token.startswith(("'", "--", "/*")):
                if match.end() == position:
                    return "", []
                continue
            if match.end() == position and re.match(r'[\w"$]', token):
                fragment = token
            else:
                before.append(token)
                starts.append(match.start())
        prefix = _raw(fragment).casefold()
        if not manual and len(prefix) < 2 and before[-1:] != ["."]:
            return fragment, []
        if fragment[:1].isdigit():
            return fragment, []
        qualifier = ()
        while len(before) >= 2 and before[-1] == ".":
            before.pop()
            qualifier = (_raw(before.pop()).casefold(), *qualifier)
        table_only = bool(before and before[-1].upper() in TABLE_WORDS)
        if table_only and qualifier:
            # Replace the entire partial path, so "main.jobs" can distinguish
            # identically named tables in different attached databases.
            fragment = sql[starts[len(before)]:position]
            if any(m[0].startswith(("--", "/*", "'")) for m in TOKEN.finditer(fragment)):
                return "", []
        following = [m[0] for m in TOKEN.finditer(sql, position) if not m[0].startswith(("--", "/*"))]
        aliases = dict(_aliases(before + [fragment] + following))
        target = aliases.get(qualifier[0], qualifier) if len(qualifier) == 1 else qualifier
        tables, scoped = [], {}
        for path, parts, fields in self._paths:
            if not qualifier and (path[-1].startswith(prefix) or path[0].startswith(prefix)):
                tables.append(display_qualified(*parts) if len(parts) == 3 else _identifier(parts[0]))
            elif table_only and len(path) == 3 and qualifier:
                if ((qualifier in (path[:2], path[1:2]) and path[-1].startswith(prefix))
                        or (qualifier == path[:1] and path[1].startswith(prefix))):
                    tables.append(display_qualified(*parts))
            if table_only:
                continue
            refs = (target,) if target else aliases.values()
            if any(path == ref or (ref not in self._short and path[-len(ref):] == ref) for ref in refs):
                scoped.update(dict.fromkeys(fields))
        if table_only:
            return fragment, list(dict.fromkeys(tables))
        if scoped:
            tables.clear()
        available = scoped if scoped or target else self._columns
        columns = [_identifier(name) for name in available if name.casefold().startswith(prefix)]
        words = [] if qualifier or fragment.startswith('"') else [
            word for word in self.keywords if word.casefold().startswith(prefix)]
        candidates = [*columns, *words, *tables] if before else [*words, *tables, *columns]
        return fragment, list(dict.fromkeys(candidates))
