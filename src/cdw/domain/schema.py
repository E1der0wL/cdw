"""File-local table definitions, independent of any collection task."""
from dataclasses import dataclass
import re

from cdw.domain.contracts import CdwError, ErrorCode, TABLE_NAME_PATTERN, UniqueKey
from cdw.i18n import tr


SCALAR_TYPES = (
    "VARCHAR", "BIGINT", "INTEGER", "DOUBLE", "BOOLEAN", "DATE", "TIMESTAMP", "TIME",
    "TIMESTAMP WITH TIME ZONE", "TIMESTAMP_NS", "TIMESTAMP_MS", "TIMESTAMP_S",
    "TINYINT", "SMALLINT", "HUGEINT", "UTINYINT", "USMALLINT", "UINTEGER", "UBIGINT",
    "UHUGEINT", "FLOAT", "DECIMAL(18,3)", "UUID", "INTERVAL", "BLOB",
)
COLUMN_TYPES = SCALAR_TYPES + (
    "VARCHAR[]", "BIGINT[]", "DOUBLE[]", "DATE[]", "TIMESTAMP[]", "TIME[]", "TIMESTAMP WITH TIME ZONE[]",
)


def column_type(value):
    if isinstance(value, str):
        value = value.strip().upper()
        if value in COLUMN_TYPES:
            return value
        match = re.fullmatch(r"DECIMAL\((\d{1,2}), *(\d{1,2})\)", value)
        if match:
            width, scale = map(int, match.groups())
            if 0 <= scale <= width <= 38 and width:
                return f"DECIMAL({width},{scale})"
    raise CdwError(ErrorCode.INVALID_PRESET, tr("schema.invalid_type").format(value=value))


@dataclass(frozen=True)
class Column:
    name: str
    dtype: str
    required: bool = False

    def __post_init__(self):
        if (not isinstance(self.name, str) or not self.name.strip() or "\x00" in self.name
                or type(self.required) is not bool):
            raise CdwError(ErrorCode.INVALID_PRESET, tr("schema.invalid_columns"))
        object.__setattr__(self, "dtype", column_type(self.dtype))


@dataclass(frozen=True)
class TableSchema:
    name: str
    columns: tuple[Column, ...]
    keys: UniqueKey = UniqueKey()
    indexes: tuple[str, ...] = ()
    revision: str = ""
    index_id: str = ""

    def __post_init__(self):
        if not isinstance(self.name, str) or not TABLE_NAME_PATTERN.fullmatch(self.name):
            raise CdwError(ErrorCode.INVALID_PRESET, tr("dbfile.invalid"))
        if (type(self.keys) is not UniqueKey
                or any(not isinstance(token, str) or (token and not re.fullmatch("[0-9a-f]{32}", token))
                       for token in (self.revision, self.index_id))):
            raise CdwError(ErrorCode.INVALID_PRESET, tr("schema.invalid"))
        if not self.columns or not all(isinstance(c, Column) for c in self.columns):
            raise CdwError(ErrorCode.INVALID_PRESET, tr("schema.invalid_columns"))
        names = {c.name for c in self.columns}
        if (len({name.casefold() for name in names}) != len(self.columns)
                or not names.issuperset(self.keys.unique_columns) or not names.issuperset(self.indexes)
                or len(set(self.indexes)) != len(self.indexes)):
            raise CdwError(ErrorCode.INVALID_PRESET, tr("schema.invalid_columns"))
