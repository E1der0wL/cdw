"""Output-shape policy independent of Polars and any particular command."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import ClassVar

from cdw.domain.value_mappings import ValueMapping, normalize_mappings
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
class ParseSpec:
    GENERATED_COLUMN: ClassVar[str] = "column_{index}"
    COLUMN_TYPES: ClassVar = frozenset(("string", "integer", "float", "date", "datetime", "time"))

    has_header: bool = True
    column_mode: ColumnCountMode = ColumnCountMode.DYNAMIC
    column_count: int | None = None
    column_names: tuple[str, ...] = ()
    delimiter_mode: DelimiterMode = DelimiterMode.CHARACTER
    infer_types: bool = True  # Retain the behavior of existing version 2 presets.
    unit_rules_path: str | None = None
    null_on_mismatch: bool = False
    default_rules: bool = False
    min_match_ratio: float | None = None
    column_types: Mapping[str, str] = field(default_factory=dict)
    value_mappings: tuple[ValueMapping, ...] = ()

    def __post_init__(self):
        if any(type(flag) is not bool for flag in (self.has_header, self.infer_types, self.null_on_mismatch, self.default_rules)):
            raise ValueError(tr("collection.parse.invalid_flags"))
        self._normalize_rules()
        self._validate_columns()

    def _normalize_rules(self):
        if self.default_rules and self.unit_rules_path is not None:
            raise ValueError(tr("collection.parse.invalid_flags"))
        if self.min_match_ratio is not None and (
                type(self.min_match_ratio) not in (float, int) or not 0 <= self.min_match_ratio <= 1):
            raise ValueError(tr("units.ratio_error"))
        if not isinstance(self.column_types, Mapping):
            raise ValueError(tr("units.invalid_override"))
        for name, kind in self.column_types.items():
            if (not isinstance(name, str) or not name.strip() or not isinstance(kind, str)
                    or (kind not in self.COLUMN_TYPES and not (kind.startswith("unit:") and kind[5:]))):
                raise ValueError(tr("units.invalid_override"))
        object.__setattr__(self, "column_types", MappingProxyType(dict(self.column_types)))
        object.__setattr__(self, "value_mappings", normalize_mappings(self.value_mappings))
        if self.unit_rules_path is None and (self.column_types or self.value_mappings or self.min_match_ratio is not None):
            object.__setattr__(self, "default_rules", True)
        if self.default_rules:
            object.__setattr__(self, "infer_types", False)
        if self.unit_rules_path is not None:
            if (not isinstance(self.unit_rules_path, str) or "\0" in self.unit_rules_path
                    or not Path(self.unit_rules_path).is_absolute()):
                raise ValueError(tr("units.path"))
            object.__setattr__(self, "infer_types", False)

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
                "delimiter_mode": self.delimiter_mode.value, "infer_types": self.infer_types,
                "unit_rules_path": self.unit_rules_path, "null_on_mismatch": self.null_on_mismatch,
                "default_rules": self.default_rules, "min_match_ratio": self.min_match_ratio,
                "column_types": dict(self.column_types),
                "value_mappings": [rule.to_dict() for rule in self.value_mappings]}

    @classmethod
    def from_dict(cls, data: dict) -> "ParseSpec":
        return cls(has_header=data["has_header"], column_mode=ColumnCountMode(data["column_mode"]),
                   column_count=data["column_count"], column_names=data["column_names"],
                   delimiter_mode=DelimiterMode(data["delimiter_mode"]), infer_types=data["infer_types"],
                   unit_rules_path=data.get("unit_rules_path"), null_on_mismatch=data.get("null_on_mismatch", False),
                   default_rules=data.get("default_rules", False), min_match_ratio=data.get("min_match_ratio"),
                   column_types=data.get("column_types", {}), value_mappings=data.get("value_mappings", ()))
