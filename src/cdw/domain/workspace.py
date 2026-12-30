"""Immutable query-tab and accessible-table contracts shared by UI and service."""

from cdw.i18n import tr

from dataclasses import dataclass, replace
from enum import StrEnum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from cdw.domain.sheets import Grid

from cdw.domain.contracts import QueryResult, StorageMode, StorageTarget
from cdw.domain.sql_names import quote_identifier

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

    def renamed(self, name):
        prefix, _, _ = self.editable_table.rpartition(".")
        return replace(self, title=name, main_table=name, editable_table=f"{prefix}.{quote_identifier(name)}")


@dataclass(frozen=True, slots=True)
class EditorSheet:
    name: str
    snapshot: QuerySnapshot
    grid: "Grid"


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
