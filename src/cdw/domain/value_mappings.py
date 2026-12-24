"""Exact, single-pass cell replacements, optionally scoped to a column."""

from dataclasses import dataclass
from math import isfinite

from cdw.i18n import tr


@dataclass(frozen=True)
class ValueMapping:
    source: str
    target: str | None
    column: str | None = None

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

    def to_dict(self):
        return {"source": self.source, "target": self.target, "column": self.column}

    @classmethod
    def from_dict(cls, data):
        if (not isinstance(data, dict) or not {"source", "target"} <= data.keys()
                or data.keys() - {"source", "target", "column"}):
            raise ValueError(tr("units.mapping_invalid"))
        target = data["target"]
        if type(target) is int or (type(target) is float and isfinite(target)):
            target = str(target)
        return cls(data["source"], target, data.get("column"))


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
            index.setdefault(column, {})[rule.source] = rule.target
    return index
