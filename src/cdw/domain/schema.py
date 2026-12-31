"""File-local table definitions, independent of any collection task."""
from dataclasses import dataclass
from enum import StrEnum
import re

from cdw.domain.contracts import CdwError, ErrorCode, TABLE_NAME_PATTERN, UniqueKey
from cdw.domain.temporal import TEMPORAL_TYPES
from cdw.i18n import tr


SCALAR_TYPES = (
    "VARCHAR", "BIGINT", "INTEGER", "DOUBLE", "BOOLEAN", *TEMPORAL_TYPES,
    "TIMESTAMP WITH TIME ZONE", "TIMESTAMP_NS", "TIMESTAMP_MS", "TIMESTAMP_S",
    "TINYINT", "SMALLINT", "HUGEINT", "UTINYINT", "USMALLINT", "UINTEGER", "UBIGINT",
    "UHUGEINT", "FLOAT", "DECIMAL(18,3)", "UUID", "INTERVAL", "BLOB",
)
COLUMN_TYPES = SCALAR_TYPES + (
    "VARCHAR[]", "BIGINT[]", "DOUBLE[]", *(f"{dtype}[]" for dtype in TEMPORAL_TYPES), "TIMESTAMP WITH TIME ZONE[]",
)


class DefaultKind(StrEnum):
    NONE = "none"
    FIXED = "fixed"
    CURRENT_TIME = "current_time"
    AUTO = "auto"


AUTO_TYPES = frozenset(("TINYINT", "SMALLINT", "INTEGER", "BIGINT", "HUGEINT",
                        "UTINYINT", "USMALLINT", "UINTEGER", "UBIGINT", "UHUGEINT"))
TIME_TYPES = frozenset((*TEMPORAL_TYPES, "TIMESTAMP WITH TIME ZONE",
                        "TIMESTAMP_NS", "TIMESTAMP_MS", "TIMESTAMP_S"))
MAX_SEQUENCE = 2**63 - 1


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
    primary_key: bool = False
    default_kind: DefaultKind = DefaultKind.NONE
    default_value: str = ""
    start: int = 1
    increment: int = 1

    def __post_init__(self):
        if (not isinstance(self.name, str) or not self.name.strip() or "\x00" in self.name
                or type(self.required) is not bool or type(self.primary_key) is not bool):
            raise CdwError(ErrorCode.INVALID_PRESET, tr("schema.invalid_columns"))
        object.__setattr__(self, "dtype", column_type(self.dtype))
        if (not isinstance(self.default_kind, DefaultKind) or not isinstance(self.default_value, str)
                or "\0" in self.default_value or (self.default_kind != DefaultKind.FIXED and self.default_value)
                or any(type(n) is not int or not 1 <= n <= MAX_SEQUENCE for n in (self.start, self.increment))
                or (self.default_kind != DefaultKind.AUTO and (self.start, self.increment) != (1, 1))
                or (self.default_kind == DefaultKind.AUTO and self.dtype not in AUTO_TYPES)
                or (self.default_kind == DefaultKind.CURRENT_TIME and self.dtype not in TIME_TYPES)):
            raise CdwError(ErrorCode.INVALID_PRESET, tr("schema.bad_default").format(name=self.name))
        if self.primary_key or self.default_kind == DefaultKind.AUTO:
            object.__setattr__(self, "required", True)


@dataclass(frozen=True)
class TableSchema:
    name: str
    columns: tuple[Column, ...]
    keys: UniqueKey = UniqueKey()
    indexes: tuple[str, ...] = ()
    revision: str = ""
    index_id: str = ""
    sequence_id: str = ""
    table_id: str = ""

    @property
    def primary_key(self):
        return tuple(c.name for c in self.columns if c.primary_key)

    def __post_init__(self):
        if not isinstance(self.name, str) or not TABLE_NAME_PATTERN.fullmatch(self.name):
            raise CdwError(ErrorCode.INVALID_PRESET, tr("dbfile.invalid"))
        if (type(self.keys) is not UniqueKey
                or any(not isinstance(token, str) or (token and not re.fullmatch("[0-9a-f]{32}", token))
                       for token in (self.revision, self.index_id, self.sequence_id, self.table_id))):
            raise CdwError(ErrorCode.INVALID_PRESET, tr("schema.invalid"))
        if not self.columns or not all(isinstance(c, Column) for c in self.columns):
            raise CdwError(ErrorCode.INVALID_PRESET, tr("schema.invalid_columns"))
        for column in self.columns:
            if column.default_kind == DefaultKind.AUTO and column.name in self.keys.unique_columns:
                raise CdwError(ErrorCode.INVALID_PRESET, tr("schema.auto_key"))
        names = {c.name for c in self.columns}
        if (len({name.casefold() for name in names}) != len(self.columns)
                or not names.issuperset(self.keys.unique_columns) or not names.issuperset(self.indexes)
                or len(set(self.indexes)) != len(self.indexes)):
            raise CdwError(ErrorCode.INVALID_PRESET, tr("schema.invalid_columns"))

    @property
    def automatic(self):
        return tuple(c.name for c in self.columns if c.default_kind == DefaultKind.AUTO)

    def validate_input(self, columns):
        """Validate the final projection both before registration and inside the write transaction."""
        columns = tuple(columns)
        types = dict(columns)
        expected = {c.name for c in self.columns}
        required = {c.name for c in self.columns if c.default_kind == DefaultKind.NONE}
        if not types or len(columns) != len(types) or not required <= types.keys() <= expected:
            raise CdwError(ErrorCode.SCHEMA_MISMATCH, tr("schema.mismatch").format(
                expected=", ".join(c.name for c in self.columns), actual=", ".join(types)))
        for c in self.columns:
            if c.name not in types:
                continue
            if c.default_kind == DefaultKind.AUTO:
                raise CdwError(ErrorCode.SCHEMA_MISMATCH, tr("schema.auto_input").format(name=c.name))
            if not _compatible(types[c.name], c.dtype):
                raise CdwError(ErrorCode.SCHEMA_MISMATCH, tr("schema.type_mismatch").format(
                    column=c.name, expected=c.dtype, actual=types[c.name]))


def _compatible(source, target):
    if source == target:
        return True
    # DuckDB transports HUGEINT aggregates through Arrow as decimal128.
    if source == "DECIMAL(38,0)" and target == "HUGEINT":
        return True
    for types in (("TINYINT", "SMALLINT", "INTEGER", "BIGINT", "HUGEINT"),
                  ("UTINYINT", "USMALLINT", "UINTEGER", "UBIGINT", "UHUGEINT"), ("FLOAT", "DOUBLE")):
        if source in types and target in types and types.index(source) < types.index(target):
            return True
    return False
