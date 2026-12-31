"""Stable names shared by the SQL editor and the databases it queries."""
import hashlib
import os
from pathlib import Path
import re


MAX_NAME_LENGTH = 63
MEMORY_STORAGE_KEY = ":memory:"
MEMORY_CATALOG = "memory"
SOURCE_SCHEMA = "source"
FILE_CATALOG_PREFIX = "db_"
_SIMPLE_IDENTIFIER = re.compile(r"^[a-z_][a-z0-9_]*$")


def valid_name(name: object) -> bool:
    return isinstance(name, str) and len(name) <= MAX_NAME_LENGTH and _SIMPLE_IDENTIFIER.fullmatch(name) is not None


def unique_name(label, names=(), *, fallback="query_result"):
    """Generate a SQL name. Explicit user input must be validated, never rewritten."""
    used = {name.casefold() for name in names if name}
    base = label.lower()
    if not _SIMPLE_IDENTIFIER.fullmatch(base):
        base = re.sub(r"[^a-z0-9_]+", "_", base).strip("_")
        if not base or base[0].isdigit():
            base = fallback
    candidate = base[:MAX_NAME_LENGTH]
    number = 1
    while candidate in used:
        number += 1
        suffix = f"_{number}"
        candidate = base[:MAX_NAME_LENGTH - len(suffix)] + suffix
    return candidate


def catalog_name(storage_key: str) -> str:
    """Use the same alias before and after attaching a database file."""
    if storage_key == MEMORY_STORAGE_KEY:
        return MEMORY_CATALOG
    stem = re.sub(r"[^a-z0-9_]", "_", Path(storage_key).stem.lower())[:24]
    digest = hashlib.sha256(os.path.normcase(storage_key).encode("utf-8")).hexdigest()[:8]
    return f"{FILE_CATALOG_PREFIX}{stem}_{digest}"


def quote_identifier(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


def display_qualified(catalog: str, schema: str, table: str) -> str:
    return ".".join(part if _SIMPLE_IDENTIFIER.fullmatch(part) else quote_identifier(part)
                    for part in (catalog, schema, table))


def source_table_name(table: str, storage_key: str = MEMORY_STORAGE_KEY) -> str:
    return display_qualified(catalog_name(storage_key), SOURCE_SCHEMA, table)
