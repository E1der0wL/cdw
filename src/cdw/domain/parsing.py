"""Output-shape policy independent of Polars and any particular command."""

from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import ClassVar

from cdw.domain.calculations import Calculation
from cdw.domain.value_mappings import VALUE_TYPES, ValueMapping, normalize_mappings
from cdw.i18n import tr


class ColumnCountMode(StrEnum):
    DYNAMIC = "dynamic"
    FIXED = "fixed"


class DelimiterMode(StrEnum):
    CHARACTER = "character"
    WHITESPACE = "whitespace"


def validate_column_names(names: tuple[str, ...]) -> tuple[str, ...]:
    if any(not isinstance(name, str) or not name.strip() or "\0" in name for name in names):
        raise ValueError(tr("collection.parse.invalid_names"))
    cleaned = tuple(name.strip() for name in names)
    if len({name.casefold() for name in cleaned}) != len(cleaned):
        raise ValueError(tr("collection.parse.duplicate_names"))
    return cleaned


def validate_csv_delimiter(value: str) -> str:
    if not isinstance(value, str) or len(value.encode("utf-8")) != 1 or value in '\r\n\0"':
        raise ValueError(tr("collection.parse.invalid_delimiter"))
    return value


@dataclass(frozen=True)
class ColumnUnit:
    column: str
    category: str
    unit: str
    unmatched: int
    converted: bool
    eligible: int = 0


@dataclass(frozen=True)
class ListSpec:
    separator: str
    element_type: str = "string"
    trim: bool = True
    drop_empty: bool = True

    def __post_init__(self):
        if not isinstance(self.separator, str) or not self.separator or "\0" in self.separator:
            raise ValueError(tr("list.separator_error"))
        if (not isinstance(self.element_type, str) or self.element_type not in VALUE_TYPES
                or type(self.trim) is not bool or type(self.drop_empty) is not bool):
            raise ValueError(tr("units.invalid_override"))


@dataclass(frozen=True)
class ParseSpec:
    GENERATED_COLUMN: ClassVar[str] = "column_{index}"
    COLUMN_TYPES: ClassVar = VALUE_TYPES

    has_header: bool = True
    column_mode: ColumnCountMode = ColumnCountMode.DYNAMIC
    column_count: int | None = None
    column_names: tuple[str, ...] = ()
    delimiter_mode: DelimiterMode = DelimiterMode.CHARACTER
    unit_rules_path: str | None = None
    null_on_mismatch: bool = False
    default_rules: bool = False
    min_match_ratio: float | None = None
    column_types: Mapping[str, str | ListSpec] = field(default_factory=dict)
    value_mappings: tuple[ValueMapping, ...] = ()
    calculations: tuple[Calculation, ...] = ()

    def __post_init__(self):
        if any(type(flag) is not bool for flag in (self.has_header, self.null_on_mismatch, self.default_rules)):
            raise ValueError(tr("collection.parse.invalid_flags"))
        self._normalize_rules()
        self._validate_columns()
        if not isinstance(self.calculations, (list, tuple)):
            raise ValueError(tr("calc.invalid"))
        calculations = tuple(Calculation.read(item) for item in self.calculations)
        validate_column_names((*self.column_names, *(spec.name for spec in calculations)))
        object.__setattr__(self, "calculations", calculations)

    def _normalize_rules(self):
        if self.default_rules and self.unit_rules_path is not None:
            raise ValueError(tr("collection.parse.invalid_flags"))
        if self.min_match_ratio is not None and (
                type(self.min_match_ratio) not in (float, int) or not 0 <= self.min_match_ratio <= 1):
            raise ValueError(tr("units.ratio_error"))
        if not isinstance(self.column_types, Mapping):
            raise ValueError(tr("units.invalid_override"))
        overrides = {}
        for name, kind in self.column_types.items():
            if isinstance(kind, dict) and kind.get("type") == "list":
                try:
                    kind = ListSpec(**{k: v for k, v in kind.items() if k != "type"})
                except TypeError as exc:
                    raise ValueError(tr("units.invalid_override")) from exc
            if not isinstance(name, str) or not name.strip():
                raise ValueError(tr("units.invalid_override"))
            if not isinstance(kind, ListSpec) and (not isinstance(kind, str) or
                    (kind not in self.COLUMN_TYPES and not (kind.startswith("unit:") and kind[5:]))):
                raise ValueError(tr("units.invalid_override"))
            overrides[name] = kind
        object.__setattr__(self, "column_types", MappingProxyType(overrides))
        object.__setattr__(self, "value_mappings", normalize_mappings(self.value_mappings))
        if self.unit_rules_path is None and (self.column_types or self.value_mappings or self.min_match_ratio is not None):
            object.__setattr__(self, "default_rules", True)
        if self.unit_rules_path is not None:
            if (not isinstance(self.unit_rules_path, str) or "\0" in self.unit_rules_path
                    or not Path(self.unit_rules_path).is_absolute()):
                raise ValueError(tr("units.path"))

    def _validate_columns(self):
        if not isinstance(self.column_mode, ColumnCountMode) or not isinstance(self.delimiter_mode, DelimiterMode):
            raise ValueError(tr("collection.parse.invalid_mode"))
        if not isinstance(self.column_names, (tuple, list)):
            raise ValueError(tr("collection.parse.invalid_names"))
        names = validate_column_names(tuple(self.column_names))
        if self.column_mode is ColumnCountMode.FIXED:
            if type(self.column_count) is not int or self.column_count < 1:
                raise ValueError(tr("collection.parse.invalid_count"))
            if names and len(names) != self.column_count:
                raise ValueError(tr("collection.parse.name_count"))
        elif self.column_count is not None or names:
            raise ValueError(tr("collection.parse.dynamic_names"))
        object.__setattr__(self, "column_names", names)

    @classmethod
    def generated_names(cls, count: int) -> tuple[str, ...]:
        return tuple(cls.GENERATED_COLUMN.format(index=index + 1) for index in range(count))

    def resolve_column_names(self, width: int, header: list[str] | None) -> tuple[str, ...]:
        if self.column_mode is ColumnCountMode.FIXED:
            return self.column_names or self.generated_names(width)
        return validate_column_names(tuple(header)) if header is not None else self.generated_names(width)

    def to_dict(self) -> dict:
        return {"has_header": self.has_header, "column_mode": self.column_mode.value,
                "column_count": self.column_count, "column_names": list(self.column_names),
                "delimiter_mode": self.delimiter_mode.value,
                "unit_rules_path": self.unit_rules_path, "null_on_mismatch": self.null_on_mismatch,
                "default_rules": self.default_rules, "min_match_ratio": self.min_match_ratio,
                "column_types": {name: {"type": "list", **asdict(kind)} if isinstance(kind, ListSpec) else kind
                                 for name, kind in self.column_types.items()},
                "calculations": [spec.to_dict() for spec in self.calculations],
                "value_mappings": [rule.to_dict() for rule in self.value_mappings]}

    @classmethod
    def from_dict(cls, data: dict) -> "ParseSpec":
        return cls(**{**data, "column_mode": ColumnCountMode(data["column_mode"]),
                      "delimiter_mode": DelimiterMode(data["delimiter_mode"])})
