"""Unit aliases and whole-column voting, independent of the output reader."""

from collections import Counter
import json
import sys

from cdw.domain.value_mappings import normalize_mappings
from cdw.i18n import tr


def _unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(tr("units.duplicate").format(key=key))
        result[key] = value
    return result


class UnitRules:
    FIELDS = frozenset(("units", "ignorecase", "typical", "factor"))

    @classmethod
    def from_json(cls, text: str):
        try:
            data = json.loads(text, object_pairs_hook=_unique_keys)
        except json.JSONDecodeError as error:
            raise ValueError(tr("units.syntax").format(line=error.lineno, column=error.colno)) from error
        if not isinstance(data, dict) or not data:
            raise ValueError(tr("units.categories"))
        return cls(data)

    def __init__(self, data):
        self.min_match_ratio = data.get("min_match_ratio", 0.9)
        if type(self.min_match_ratio) not in (int, float) or not 0 <= self.min_match_ratio <= 1:
            raise ValueError(tr("units.ratio_error"))
        self.null_values = self._tokens(data.get("null_values", []))
        self.zero_values = self._tokens(data.get("zero_values", []))
        self.value_mappings = normalize_mappings(data.get("value_mappings", ()))
        if self.null_values & self.zero_values:
            raise ValueError(tr("units.mapping"))
        self.typical = {}
        self.priority = {}
        self._exact = {}
        self._folded = {}
        for category, spec in data.items():
            if category in ("null_values", "zero_values", "min_match_ratio", "value_mappings"):
                continue
            if isinstance(spec, list):
                spec = {"units": spec}
            if (not category.strip() or "\0" in category or not isinstance(spec, dict)
                    or spec.keys() - {"priority", "units"} or not isinstance(spec.get("units"), list)
                    or type(spec.get("priority", 0)) is not int):
                raise ValueError(tr("units.categories"))
            self.priority[category] = spec.get("priority", 0)
            for group in spec["units"]:
                self._add_group(category, group)
            if category not in self.typical:
                raise ValueError(tr("units.typical").format(category=category))
        if not self.priority:
            raise ValueError(tr("units.categories"))

    @staticmethod
    def _tokens(values):
        if not isinstance(values, list) or any(not isinstance(v, str) for v in values):
            raise ValueError(tr("units.mapping"))
        return frozenset(v.strip() for v in values)

    def _add_group(self, category, group):
        if not isinstance(group, dict) or group.keys() - self.FIELDS:
            raise ValueError(tr("units.group").format(category=category))
        names = group.get("units")
        ignorecase = group.get("ignorecase", False)
        typical = group.get("typical", False)
        factor = group.get("factor", 1)
        if (type(ignorecase) is not bool or type(typical) is not bool or not isinstance(names, list)
                or not names or any(not isinstance(s, str) or not s.strip() or s != s.strip() or "\0" in s for s in names)):
            raise ValueError(tr("units.group").format(category=category))
        if type(factor) not in (int, float) or not 0 < factor <= sys.float_info.max:
            raise ValueError(tr("units.factor").format(category=category))
        factor = float(factor)
        if typical:
            if category in self.typical or factor != 1:
                raise ValueError(tr("units.typical").format(category=category))
            self.typical[category] = names[0]
        for name in names:
            index = self._folded if ignorecase else self._exact
            entry = index.setdefault(name.casefold() if ignorecase else name, {})
            if entry.setdefault(category, factor) != factor:
                raise ValueError(tr("units.conflict").format(category=category, unit=name))

    def classify(self, counts, forced=None):
        """One vote per cell per category. Exact aliases override folded aliases."""
        votes = Counter()
        matches = {}
        for unit, count in counts:
            if not unit:
                continue
            factors = self._folded.get(unit.casefold(), {}) | self._exact.get(unit, {})
            if factors:
                matches[unit] = factors
                for category in factors:
                    votes[category] += count
        if not votes and forced is None:
            return None
        winner = forced or max(self.priority, key=lambda name: (votes[name], self.priority[name]))
        return winner, {unit: factors[winner] for unit, factors in matches.items() if winner in factors}
