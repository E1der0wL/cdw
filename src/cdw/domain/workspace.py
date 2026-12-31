"""Immutable query-tab and accessible-table contracts shared by UI and service."""

from cdw.i18n import tr

from dataclasses import dataclass, replace
from enum import StrEnum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from cdw.domain.sheets import Grid

from cdw.domain.contracts import QueryResult, StorageMode, StorageTarget
from cdw.domain.sql_presets import SqlSource
from cdw.domain.sql_names import catalog_name, display_qualified, quote_identifier

DEFAULT_EXPORT_DELIMITER = ","
INVALID_DELIMITER = tr('domain.workspace.invalid_delimiter')


def validate_delimiter(delimiter: str) -> str:
    if not isinstance(delimiter, str) or len(delimiter) != 1 or delimiter in '\r\n\0"':
        raise ValueError(INVALID_DELIMITER)
    return delimiter


class ExportFormat(StrEnum):
    CSV = "csv"
    JSON = "json"
    DUCKDB = "duckdb"


class CopyFormat(StrEnum):
    TEXT = "text"
    HTML = "html"


@dataclass(frozen=True)
class QuerySnapshot:
    id: str
    title: str
    result: QueryResult
    created_at: str
    editable_table: str = ""
    editable_file: str = ""
    sheet: bool = False
    main_table: str = ""
    whole_table: bool = False
    executed_sql: str = ""
    from_editor: bool = False
    sheet_inputs: tuple[tuple[str, str], ...] = ()
    source_name: str = ""
    origin: SqlSource | None = None

    @property
    def upload_file(self):
        return self.origin.path if self.origin and self.origin.schema == "main" else self.editable_file

    @property
    def upload_table(self):
        return self.origin.table if self.origin and self.origin.schema == "main" else self.main_table

    @property
    def editor_sql(self):
        return self.executed_sql if self.from_editor else ""

    def renamed(self, name):
        catalog = catalog_name(self.editable_file)
        table = ".".join(map(quote_identifier, (catalog, "main", name)))
        # Only regenerate an exact full-table read. A complex query may contain
        # aliases, literals or predicates that must not be rewritten by text replacement.
        previous = display_qualified(catalog, "main", self.main_table)
        direct = not self.from_editor or self.executed_sql.strip().removesuffix(";") in (
            f"SELECT * FROM {previous}", f"SELECT * FROM {self.editable_table}")
        sql = f"SELECT * FROM {display_qualified(catalog, 'main', name)};" if direct else ""
        return replace(self, title=name, main_table=name, editable_table=table, executed_sql=sql,
                       source_name=display_qualified(catalog, "main", name))


@dataclass(frozen=True, slots=True)
class EditorSheet:
    name: str
    snapshot: QuerySnapshot
    grid: "Grid"
    # Stable across reloads, unlike the backing DuckDB snapshot.
    key: str = ""
    preset_inputs: tuple[tuple[str, str], ...] = ()
    source: str = ""

    @property
    def parts(self):
        return "temp", "main", self.name


@dataclass(frozen=True, slots=True)
class StagedChange:
    snapshot: QuerySnapshot
    grid: "Grid"
    count: int


@dataclass(frozen=True, slots=True)
class WorkspaceSource:
    """A catalog entry never needs command arguments or an environment."""
    id: str
    storage: StorageTarget
    table_name: str
    updated_at: str | None = None


@dataclass(frozen=True)
class WorkspaceTable:
    name: str
    storage_mode: StorageMode
    updated_at: str | None
    columns: tuple[tuple[str, str], ...]
    storage_key: str
    display_name: str
    preset_id: str | None = None
    schema_name: str = "main"
    table_id: str = ""
    origin: SqlSource | None = None

    @property
    def parts(self):
        return catalog_name(self.storage_key), self.schema_name, self.display_name

    @property
    def quoted_name(self):
        return ".".join(map(quote_identifier, self.parts))


@dataclass(frozen=True, slots=True)
class EditorTables:
    """Only panel tables are SQL inputs. Open and closed views share the same grid."""
    tables: tuple[WorkspaceTable, ...]
    sheets: tuple[EditorSheet, ...]

    @property
    def available(self):
        return (*self.tables, *(s for s in self.sheets if not s.source))

    def sheet_for(self, source):
        if isinstance(source, EditorSheet):
            return source
        return next((s for s in self.sheets if s.source == source.name), None)
