"""Full-column conversions shared by interactive previews and scheduled collections."""

from datetime import date, datetime, time

import polars as pl

from cdw.domain.parsing import ColumnUnit, ParseSpec
from cdw.domain.unit_rules import UnitRules
from cdw.infrastructure.temporal import parse_temporal


TEMPORAL = {"date": date, "time": time, "datetime": datetime}
QUANTITY = (r"^(?<number>[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?)"
            r"\s*(?<unit>[^0-9\s.].*)$")


def _temporal(source, kind=None):
    # Automatic inference needs a single type for every non-null cell. Stop
    # at the first mismatch so ordinary text and unit columns stay cheap.
    expected = TEMPORAL.get(kind)
    values = []
    aware = None
    for text in source:
        if text is None:
            values.append(None)
            continue
        value = parse_temporal(text) if len(text) <= 256 else None
        if expected is None and value is not None:
            expected = type(value)
        if value is None or type(value) is not expected:
            if not kind:
                return None
            value = None
        if isinstance(value, datetime):
            if aware is not None and aware != (value.tzinfo is not None):
                return None
            aware = value.tzinfo is not None
        values.append(value)
    if expected is None:
        return None
    dtype = {date: pl.Date, time: pl.Time, datetime: pl.Datetime("us", "UTC" if aware else None)}
    return pl.Series(source.name, values, dtype=dtype[expected])


def _numbers(text, kind):
    if kind != "float":
        integers = text.cast(pl.Int64, strict=False)
        if kind == "integer" or integers.null_count() == text.null_count():
            return integers
        # An oversized integer must not silently lose digits through Float64.
        if (text.str.contains(r"^[+-]?[0-9]+$") & integers.is_null()).any():
            return None
    floats = text.cast(pl.Float64, strict=False)
    return floats.set(~floats.is_finite().fill_null(False), None)


def _resolve(column, values, category, unit, source, policy, threshold):
    eligible = len(source) - source.null_count()
    invalid = source.is_not_null() & values.is_null()
    failures = invalid.sum()
    matches = eligible - failures
    convert = (not failures or policy.null_on_mismatch) and (not eligible or matches / eligible >= threshold)
    report = ColumnUnit(column.name, category, unit, failures, convert, eligible)
    return (values.rename(column.name) if convert else column), report


def _convert_column(column, rules, policy):
    kind = policy.column_types.get(column.name)
    if kind == "string":
        return column, None
    text = column.str.strip_chars()
    nulls = text.eq("") | text.is_in(list(rules.null_values))
    zeros = text.is_in(list(rules.zero_values)).fill_null(False)
    source = text.set((nulls | zeros).fill_null(True), None)
    numeric_text = source.set(zeros, "0")
    if kind in ("integer", "float", None):
        numeric = _numbers(numeric_text, kind)
        if kind:
            return _resolve(column, numeric, kind, "", source, policy, 0)
        if (numeric is not None and numeric.null_count() < len(column)
                and numeric.null_count() == numeric_text.null_count()):
            return numeric.rename(column.name), None

    if kind in TEMPORAL:
        dates = text.set(nulls.fill_null(True), None)
        temporal = _temporal(dates, kind)
        if temporal is None:
            return column, None
        return _resolve(column, temporal, kind, "", dates, policy, 0)
    if not kind and source.null_count() < len(source) and not zeros.any():
        temporal = _temporal(source)
        if temporal is not None:
            return temporal, None

    return _convert_quantity(column, source, zeros, kind, rules, policy)


def _convert_quantity(column, source, zeros, kind, rules, policy):
    # Only distinct suffixes cross into Python. Their counts include all rows.
    parts = source.str.extract_groups(QUANTITY)
    suffix = parts.struct.field("unit")
    category = kind[5:] if kind else None
    decision = rules.classify(suffix.value_counts().iter_rows(), forced=category)
    if decision is None:
        return column, None
    category, factors = decision
    if factors:
        scale = suffix.replace_strict(factors, default=None, return_dtype=pl.Float64)
        numbers = parts.struct.field("number").cast(pl.Float64, strict=False)
        values = numbers * scale
        values = values.set(~values.is_finite().fill_null(False), None)
    else:
        values = pl.Series(column.name, [None] * len(column), dtype=pl.Float64)
    values = values.set(zeros, 0.0)
    ratio = rules.min_match_ratio if policy.min_match_ratio is None else policy.min_match_ratio
    return _resolve(column, values, category, rules.typical[category], source, policy, 0 if kind else ratio)


def convert_columns(frame: pl.DataFrame, rules: UnitRules, policy: ParseSpec):
    columns, reports = [], []
    for column in frame:
        converted, report = _convert_column(column, rules, policy)
        columns.append(converted)
        if report:
            reports.append(report)
    return pl.DataFrame(columns), tuple(reports)
