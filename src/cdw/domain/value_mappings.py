"""Exact, single-pass cell replacements, optionally scoped to a column."""

from dataclasses import dataclass
from math import isfinite
import re

from cdw.domain.temporal import MAX_TEMPORAL_LENGTH, TEMPORAL, parse_temporal
from cdw.i18n import tr


VALUE_TYPES = frozenset(("string", "integer", "float", *TEMPORAL))


def _valid_target(value, kind):
    if kind == "auto":
        return True
    if value is None:
        return False
    if kind == "string":
        return True
    text = value.strip()
    if kind == "integer":
        try:
            return re.fullmatch(r"[+-]?[0-9]+", text) is not None and -(2**63) <= int(text) < 2**63
        except ValueError:
            return False
    if kind == "float":
        return (re.fullmatch(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?", text) is not None
                and isfinite(float(text)))
    return len(text) <= MAX_TEMPORAL_LENGTH and type(parse_temporal(text)) is TEMPORAL[kind]


@dataclass(frozen=True)
class ValueMapping:
    source: str
    target: str | None
    column: str | None = None
    target_type: str = "auto"

    def __post_init__(self):
        for name in ("source", "column"):
            value = getattr(self, name)
            if name == "column" and value is None:
                continue
            if not isinstance(value, str) or not value.strip() or "\0" in value:
                raise ValueError(tr("units.mapping_invalid"))
            object.__setattr__(self, name, value.strip())
        if self.target is not None and (not isinstance(self.target, str) or "\0" in self.target):
            raise ValueError(tr("units.mapping_invalid"))
        if not isinstance(self.target_type, str) or (self.target_type != "auto" and self.target_type not in VALUE_TYPES):
            raise ValueError(tr("units.mapping_type_invalid"))
        if not _valid_target(self.target, self.target_type):
            raise ValueError(tr("units.mapping_target_invalid").format(source=self.source))

    def to_dict(self):
        data = {"source": self.source, "target": self.target, "column": self.column}
        if self.target_type != "auto":
            data["target_type"] = self.target_type
        return data

    @classmethod
    def from_dict(cls, data):
        if (not isinstance(data, dict) or not {"source", "target"} <= data.keys()
                or data.keys() - {"source", "target", "column", "target_type"}):
            raise ValueError(tr("units.mapping_invalid"))
        target = data["target"]
        if type(target) is int or (type(target) is float and isfinite(target)):
            target = str(target)
        return cls(data["source"], target, data.get("column"), data.get("target_type", "auto"))


def normalize_mappings(entries):
    if not isinstance(entries, (list, tuple)):
        raise ValueError(tr("units.mapping_invalid"))
    mappings = []
    seen = set()
    for item in entries:
        rule = item if isinstance(item, ValueMapping) else ValueMapping.from_dict(item)
        key = (rule.column.casefold() if rule.column else None, rule.source)
        if key in seen:
            raise ValueError(tr("units.mapping_duplicate").format(
                source=rule.source, column=rule.column or tr("units.all_columns")))
        seen.add(key)
        mappings.append(rule)
    return tuple(mappings)


def index_mappings(*groups):
    """Later groups override the same scope. Specific columns override global rules."""
    index = {}
    for entries in groups:
        for rule in entries:
            column = rule.column.casefold() if rule.column else None
            index.setdefault(column, {})[rule.source] = rule
    return index
