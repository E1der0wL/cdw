"""Stable names shared by the SQL editor and the databases it queries."""
import hashlib
import os
from pathlib import Path
import re


MEMORY_STORAGE_KEY = ":memory:"
MEMORY_CATALOG = "memory"
SOURCE_SCHEMA = "source"
FILE_CATALOG_PREFIX = "db_"
_SIMPLE_IDENTIFIER = re.compile(r"^[a-z_][a-z0-9_]*$")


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
