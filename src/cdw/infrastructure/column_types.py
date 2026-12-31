"""Full-column conversions shared by interactive previews and scheduled collections."""

from dataclasses import replace
from datetime import date, datetime, time
from functools import lru_cache
from importlib.resources import files

import polars as pl

from cdw.domain.parsing import ColumnUnit, ListSpec, ParseSpec
from cdw.domain.temporal import MAX_TEMPORAL_LENGTH, TEMPORAL, TEMPORAL_TYPES, parse_temporal
from cdw.domain.unit_rules import UnitRules
from cdw.domain.value_mappings import index_mappings
from cdw.i18n import tr


QUANTITY = (r"^(?<number>[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?)"
            r"\s*(?<unit>[^0-9\s.].*)$")


@lru_cache(maxsize=1)
def default_rules():
    return UnitRules.from_json(files("cdw").joinpath("assets/units.json").read_text(encoding="utf-8-sig"))


def _temporal(source, kind=None, *, project=False):
    # Automatic inference needs a single type for every non-null cell. Stop
    # at the first mismatch so ordinary text and unit columns stay cheap.
    expected = TEMPORAL.get(kind)
    values = []
    aware = None
    for text in source:
        if text is None:
            values.append(None)
            continue
        value = parse_temporal(text) if len(text) <= MAX_TEMPORAL_LENGTH else None
        if project and isinstance(value, datetime):
            if expected is date:
                value = value.date()
            elif expected is time:
                value = value.time()
            else:
                value = value.replace(tzinfo=None)
        elif project and type(value) is date and expected is datetime:
            value = datetime.combine(value, time.min)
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


def _matched_type(original, matches, mappings):
    # A column has one physical type. Only replacements that actually ran can influence it.
    if all(rule.target_type == "auto" for rule in mappings.values()):
        return None
    kinds = {mappings[key].target_type for key in original.filter(matches).unique()}
    kinds.discard("auto")
    if len(kinds) <= 1:
        return next(iter(kinds), None)
    return "float" if kinds == {"integer", "float"} else "string"


def _map_cells(column, rules, mappings):
    # Built-in markers and explicit replacements both match the original token.
    original = column.str.strip_chars()
    zeros = original.is_in(list(rules.zero_values.difference(mappings))).fill_null(False)
    nulls = original.is_in(list(rules.null_values.difference(mappings))) | original.eq("")
    text = original
    mapped = None
    target_type = None
    if mappings:
        matches = original.is_in(list(mappings)).fill_null(False)
        if matches.any():
            mapped = matches
            target_type = _matched_type(original, matches, mappings)
            targets = {key: rule.target for key, rule in mappings.items()}
            column = original.replace_strict(targets, default=column, return_dtype=pl.String)
            text = column.str.strip_chars()
            nulls = nulls | text.is_null()
            zeros = zeros | (mapped & text.eq("0").fill_null(False))
    return column, text, nulls, zeros, mapped, target_type


def _list_column(column, spec, rules, policy, mappings):
    # Whole-cell mappings run once, before the literal split. A missing cell
    # stays NULL and a row containing only separators can produce an empty list.
    column, _, nulls, zeros, _, _ = _map_cells(column, rules, mappings)
    source = column.set(nulls.fill_null(True), None)
    if spec.element_type in ("integer", "float"):
        source = source.set(zeros, "0")
    lists = source.str.split(spec.separator)
    item = pl.element().str.strip_chars() if spec.trim else pl.element()
    if spec.drop_empty:
        item = item.filter(item != "")
    if spec.trim or spec.drop_empty:
        lists = lists.list.eval(item)
    if spec.element_type == "string":
        return lists, None

    # Convert one contiguous child array, retaining the offsets of empty and
    # null lists without grouping by row or creating per-row Python objects.
    import pyarrow as pa

    array = lists.to_arrow()
    elements = pl.from_arrow(array.values).rename(column.name)
    text = elements.set(elements == "", None)
    if spec.element_type in TEMPORAL:
        values = _temporal(text, spec.element_type)
    else:
        values = _numbers(text, spec.element_type)
    if values is None:
        return column, ColumnUnit(column.name, "list", "", len(text), False, len(text))
    failures = values.null_count() - text.null_count()
    convert = not failures or policy.null_on_mismatch
    report = ColumnUnit(column.name, "list", "", failures, convert, len(text) - text.null_count())
    if not convert:
        return column, report
    result = pa.LargeListArray.from_arrays(array.offsets, values.to_arrow(), mask=array.is_null())
    return pl.from_arrow(result).rename(column.name), report


def _convert_column(column, rules, policy, mappings):
    kind = policy.column_types.get(column.name)
    if column.dtype != pl.String:
        # JSON readers already supply typed scalars and nested arrays/objects.
        # Only reinterpret scalars when an override or a matching mapping asks for it.
        if column.dtype.is_nested() or (kind is None and not mappings):
            return column, None
        text = column.cast(pl.String)
        if kind is None and not text.is_in(list(mappings)).any():
            return column, None
        column = text
    if isinstance(kind, ListSpec):
        return _list_column(column, kind, rules, policy, mappings)
    if kind == "string" and not mappings:
        return column, None
    column, text, nulls, zeros, mapped, target_type = _map_cells(column, rules, mappings)
    use_mapping_type = kind is None and target_type is not None
    kind = kind or target_type
    if kind == "string":
        return column, None
    source = text.set((nulls | zeros).fill_null(True), None)
    numeric_text = source.set(zeros, "0")
    if kind in ("integer", "float", None):
        numeric = _numbers(numeric_text, kind)
        if kind:
            if use_mapping_type and numeric.null_count() > numeric_text.null_count():
                # An integer replacement can coexist with decimals or quantities.
                if kind == "integer":
                    widened = _numbers(numeric_text, None)
                    if widened is not None and widened.null_count() == numeric_text.null_count():
                        return _resolve(column, widened, "float", "", source, policy, 0)
                quantity, report = _convert_quantity(column, source, zeros, None, rules, policy, mapped)
                if report is not None:
                    return quantity, report
            return _resolve(column, numeric, kind, "", source, policy, 0)
        if (numeric is not None and numeric.null_count() < len(column)
                and numeric.null_count() == numeric_text.null_count()):
            return numeric.rename(column.name), None

    # A dash means a missing estimate only when FINISH_TIME contains a real
    # calendar value. A numeric or all-dash column keeps the normal zero rule.
    if (policy.default_rules and column.name.casefold() == "finish_time"
            and kind in (None, "date", "datetime") and "-" not in mappings and zeros.any()):
        dates = text.set((nulls | text.eq("-")).fill_null(True), None)
        temporal = _temporal(dates, kind)
        if (temporal is not None and temporal.dtype in (pl.Date, pl.Datetime)
                and temporal.null_count() < len(temporal)):
            if kind:
                return _resolve(column, temporal, kind, "", dates, policy, 0)
            return temporal, None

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

    return _convert_quantity(column, source, zeros, kind, rules, policy, mapped)


def _convert_quantity(column, source, zeros, kind, rules, policy, mapped):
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
    if mapped is not None:
        # A numeric replacement without a suffix is in the category's base unit.
        numbers = source.cast(pl.Float64, strict=False)
        direct = mapped & numbers.is_finite().fill_null(False)
        values = numbers.zip_with(direct, values)
    values = values.set(zeros, 0.0)
    ratio = rules.min_match_ratio if policy.min_match_ratio is None else policy.min_match_ratio
    return _resolve(column, values, category, rules.typical[category], source, policy, 0 if kind else ratio)


def convert_columns(frame: pl.DataFrame, rules: UnitRules, policy: ParseSpec):
    columns, reports = [], []
    index = index_mappings(rules.value_mappings, policy.value_mappings)
    for column in frame:
        mappings = index.get(None, {}) | index.get(column.name.casefold(), {})
        converted, report = _convert_column(column, rules, policy, mappings)
        columns.append(converted)
        if report:
            reports.append(report)
    return pl.DataFrame(columns), tuple(reports)


def interpret_calculated(values, spec, rules=None, policy=None):
    """Classify the entire generated column, including all worksheet batches."""
    rules = rules or default_rules()
    policy = policy or ParseSpec(default_rules=True)
    column = pl.from_arrow(values).rename(spec.name)
    temporal = TEMPORAL_TYPES.get(spec.dtype)
    if temporal is None:
        if spec.null_on_error and not policy.null_on_mismatch:
            policy = replace(policy, null_on_mismatch=True)
        frame, reports = convert_columns(column.to_frame(), rules, policy)
        return frame.to_series().to_arrow(), reports

    kind = temporal.kind
    # An explicit timestamp can promote a date, and DATE/TIME can select a
    # component. Automatic inference above still requires a homogeneous type.
    index = index_mappings(rules.value_mappings, policy.value_mappings)
    mappings = index.get(None, {}) | index.get(spec.name.casefold(), {})
    _, text, nulls, _, _, _ = _map_cells(column, rules, mappings)
    if policy.default_rules and spec.name.casefold() == "finish_time" and "-" not in mappings:
        nulls = nulls | text.eq("-")
    source = text.set(nulls.fill_null(True), None)
    result = _temporal(source, kind, project=True)
    failures = result.null_count() - source.null_count()
    if failures and not spec.null_on_error:
        raise ValueError(tr("calc.temporal_failed").format(count=failures, dtype=spec.dtype))
    report = ColumnUnit(spec.name, kind, "", failures, True, len(source) - source.null_count())
    return result.to_arrow(), (report,)
