"""Immutable transformation definitions shared by execution, previews and storage."""
from collections.abc import Mapping
from types import MappingProxyType

from cdw.domain.calculations import Calculation
from cdw.domain.join_keys import JoinKeys
from cdw.domain.temporal import TEMPORAL_TYPES
from cdw.i18n import tr


CAST_TYPES = ("VARCHAR", "BIGINT", "DOUBLE", *TEMPORAL_TYPES, "BOOLEAN")


def _freeze(value):
    if isinstance(value, Mapping):
        if not all(isinstance(key, str) for key in value):
            raise ValueError(tr("plan.invalid"))
        return MappingProxyType({k: _freeze(v) for k, v in value.items()})
    if isinstance(value, (tuple, list)):
        return tuple(map(_freeze, value))
    if value is None or isinstance(value, (str, bool, float, int)):
        return value
    raise ValueError(tr("plan.invalid"))


def _plain(value):
    if isinstance(value, Mapping):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, tuple):
        return list(map(_plain, value))
    return value


def _sequence(value, *, empty=False):
    if not isinstance(value, (tuple, list)) or not (value or empty):
        raise ValueError(tr("plan.invalid"))
    return value


def _column(value):
    if not isinstance(value, str) or not value or "\0" in value:
        raise ValueError(tr("plan.invalid"))


def _rows(value, size):
    for row in _sequence(value):
        if len(_sequence(row)) != size:
            raise ValueError(tr("plan.invalid"))
        _column(row[0])


class PlanStep(Mapping):
    """Step fields are value data. A new definition is required for an edit."""

    __slots__ = ("_fields",)
    references = ("input",)

    def __init__(self, fields):
        object.__setattr__(self, "_fields", _freeze(fields))

    def __setattr__(self, name, value):
        raise AttributeError(name)

    def __delattr__(self, name):
        raise AttributeError(name)

    def __deepcopy__(self, memo):
        return self

    def __len__(self):
        return len(self._fields)

    def __iter__(self):
        return iter(self._fields)

    def __getitem__(self, name):
        return self._fields[name]

    def with_enabled(self, enabled: bool):
        if type(enabled) is not bool:
            raise ValueError(tr("plan.invalid"))
        return type(self)(dict(self, enabled=enabled))

    def to_dict(self):
        return _plain(self._fields)

    @classmethod
    def read(cls, raw, names):
        if not isinstance(raw, Mapping) or type(raw.get("enabled", True)) is not bool:
            raise ValueError(tr("plan.invalid"))
        kind = raw.get("kind")
        if not isinstance(kind, str) or kind not in STEP_TYPES:
            raise ValueError(tr("plan.invalid"))
        model, required = STEP_TYPES[kind]
        if any(field not in raw for field in required):
            raise ValueError(tr("plan.invalid"))
        fields = dict(raw)
        for key in model.references:
            ref = fields.get(key)
            if not isinstance(ref, str) or ref.casefold() not in names:
                raise ValueError(tr("plan.order"))
            fields[key] = names[ref.casefold()]
        for key in ("groups", "columns", "keys", "axes"):
            if key in fields:
                for column in _sequence(fields[key], empty=True):
                    _column(column)
        for key in ("column", "label", "key"):
            if key in fields:
                _column(fields[key])
        if "pairs" in fields:
            _rows(fields["pairs"], 2)
            for _, other in fields["pairs"]:
                _column(other)
        model.validate(fields)
        return model(fields)

    @staticmethod
    def validate(fields):
        pass


class SqlStep(PlanStep):
    @staticmethod
    def validate(fields):
        if not isinstance(fields["sql"], str) or not fields["sql"].strip():
            raise ValueError(tr("plan.invalid"))


class BinaryStep(PlanStep):
    references = ("input", "right")


class JoinStep(BinaryStep):
    @staticmethod
    def validate(fields):
        if fields["mode"] not in ("INNER", "LEFT", "RIGHT", "FULL", "SEMI", "ANTI"):
            raise ValueError(tr("plan.invalid"))
        fields.setdefault("columns", ())
        if "key_outputs" in fields:
            _sequence(fields["key_outputs"])
        JoinKeys.read(fields)


class SortStep(PlanStep):
    @staticmethod
    def validate(fields):
        _rows(fields["sort"], 2)
        if any(direction not in ("asc", "desc") for _, direction in fields["sort"]):
            raise ValueError(tr("plan.invalid"))


class FilterStep(PlanStep):
    @staticmethod
    def validate(fields):
        _rows(fields["conditions"], 3)
        if type(fields.get("any", False)) is not bool:
            raise ValueError(tr("plan.invalid"))


class GroupStep(PlanStep):
    @staticmethod
    def validate(fields):
        _rows(fields["values"], 3)
        if fields["kind"] == "pivot":
            _sequence(fields["groups"])
            _sequence(fields["axes"])
            if set(fields["groups"]).intersection(fields["axes"]):
                raise ValueError(tr("plan.axis_conflict"))


class ProjectStep(PlanStep):
    @staticmethod
    def validate(fields):
        _sequence(fields["columns"])


class ListStep(PlanStep):
    REQUIRED = MappingProxyType({
        "expand": (), "contains": ("value",), "length": ("label",),
        "extract": ("label", "piece"), "join": ("label", "separator"),
    })

    @classmethod
    def validate(cls, fields):
        op = fields["operation"]
        if not isinstance(op, str) or op not in cls.REQUIRED or any(key not in fields for key in cls.REQUIRED[op]):
            raise ValueError(tr("plan.invalid"))
        if op == "extract" and (type(fields["piece"]) is not int or not 1 <= fields["piece"] <= 2**63 - 1):
            raise ValueError(tr("list.position_error"))


class CalculationStep(PlanStep):
    @staticmethod
    def validate(fields):
        fields["calculation"] = Calculation.read(fields["calculation"]).to_dict()


class CountStep(PlanStep):
    @staticmethod
    def validate(fields):
        count = fields["count"]
        if type(count) not in (str, int) or not str(count).isdecimal() or not 1 <= int(count) <= 2**63 - 1:
            raise ValueError(tr("plan.invalid"))


STEP_TYPES = MappingProxyType({
    "sql": (SqlStep, ("sql",)),
    "join": (JoinStep, ("mode", "pairs")),
    "merge": (BinaryStep, ()),
    "dedup": (PlanStep, ()),
    "group": (GroupStep, ("groups", "values")),
    "pivot": (GroupStep, ("groups", "axes", "values")),
    "filter": (FilterStep, ("conditions",)),
    "sort": (SortStep, ("sort",)),
    "select": (ProjectStep, ("columns",)),
    "rename": (PlanStep, ("pairs",)),
    "cast": (PlanStep, ("pairs",)),
    "limit": (CountStep, ("count",)),
    "tail": (CountStep, ("count",)),
    "unpivot": (ProjectStep, ("columns", "key", "value")),
    "list": (ListStep, ("column", "operation")),
    "split": (PlanStep, ("column", "piece", "separator", "label")),
    "date": (PlanStep, ("column", "part", "label")),
    "replace": (PlanStep, ("column", "old", "value")),
    "fill": (PlanStep, ("column", "value")),
    "calculate": (CalculationStep, ("calculation",)),
})
