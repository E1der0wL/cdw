"""Full-column conversions shared by interactive previews and scheduled collections."""

from datetime import datetime, timezone
from functools import lru_cache
import re

import polars as pl
from dateutil import parser as date_parser

from cdw.domain.parsing import ColumnUnit, ParseSpec
from cdw.domain.unit_rules import UnitRules


DATE = r"[0-9]{4}[-/.][0-9]{1,2}[-/.][0-9]{1,2}"
CLOCK = r"[0-9]{1,2}:[0-9]{2}(?::[0-9]{2}(?:\.[0-9]{1,6})?)?"
TIMESTAMP = rf"{DATE}[ Tt]{CLOCK}(?:[Zz]|[+-][0-9]{{2}}:?[0-9]{{2}})?"
ISO_STAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}(?:[ Tt][0-9]{2}:.*)?")
TEMPORAL = {"date": DATE, "time": CLOCK, "datetime": TIMESTAMP}
QUANTITY = (r"^(?<number>[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?)"
            r"\s*(?<unit>[^0-9\s.].*)$")


def _temporal(source, kind):
    # Require complete dates and clocks. Never fill in the current day or
    # interpret a bare number, unit or identifier as a calendar field.
    pattern = re.compile(TEMPORAL[kind])

    @lru_cache(maxsize=4096)
    def parse(text):
        if not text or not pattern.fullmatch(text):
            return None
        try:
            if kind != "time" and ISO_STAMP.fullmatch(text):
                if text[11:13] == "24":
                    return None
                value = date_parser.isoparse(text)
            else:
                value = date_parser.parse(text, yearfirst=True, default=datetime(2000, 1, 1))
            if kind == "date":
                return value.date()
            if kind == "time":
                return value.time()
            return value.astimezone(timezone.utc) if value.tzinfo is not None else value
        except (ValueError, OverflowError):
            return None

    values = [parse(value) for value in source]
    dtype = {"date": pl.Date, "time": pl.Time, "datetime": pl.Datetime("us")}[kind]
    if kind == "datetime":
        aware = {v.tzinfo is not None for v in values if v is not None}
        if len(aware) > 1:
            return None
        if aware == {True}:
            dtype = pl.Datetime("us", "UTC")
    return pl.Series(source.name, values, dtype=dtype)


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
        temporal = _temporal(text.set(nulls.fill_null(True), None), kind)
        if temporal is None:
            return column, None
        return _resolve(column, temporal, kind, "", text.set(nulls.fill_null(True), None), policy, 0)
    if not kind and source.null_count() < len(source) and not zeros.any():
        for target, pattern in TEMPORAL.items():
            if source.str.contains("^" + pattern + "$").all():
                temporal = _temporal(source, target)
                if temporal is not None and temporal.null_count() == source.null_count():
                    return temporal, None
                return column, None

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
