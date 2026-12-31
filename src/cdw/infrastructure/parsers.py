"""Command output parsing; library-specific CSV/type inference ends here."""

from __future__ import annotations

import csv
from datetime import datetime
import io
import json
from itertools import chain
from importlib.resources import files
from pathlib import Path

import polars as pl

from cdw.domain.contracts import CdwError, ErrorCode, OutputFormat, Preset
from cdw.domain.parsing import ColumnCountMode, DelimiterMode
from cdw.domain.unit_rules import UnitRules
from cdw.i18n import tr
from cdw.infrastructure.calculations import CalculationContext, apply_calculations, validate_calculation
from cdw.infrastructure.column_types import convert_columns


class OutputParser:
    TEXT_LINE_COLUMN = "line_number"
    TEXT_VALUE_COLUMN = "text"

    def __init__(self, *, readers=None, environments=None, runner=None):
        self.environments = environments
        self.runner = runner
        self._readers = {
            OutputFormat.JSON: self._json,
            OutputFormat.NDJSON: self._ndjson,
            OutputFormat.CSV: self._delimited,
            OutputFormat.TEXT: self._text,
        }
        if readers:
            self._readers.update(readers)

    @staticmethod
    def load_rules(preset: Preset) -> UnitRules | None:
        policy = preset.parsing
        for spec in policy.calculations:
            try:
                validate_calculation(spec)
            except ValueError as exc:
                raise CdwError(ErrorCode.INVALID_PRESET, tr("calc.error").format(name=spec.name, error=exc)) from exc
        if not (policy.default_rules or policy.unit_rules_path):
            return None
        path = (Path(policy.unit_rules_path) if policy.unit_rules_path
                else files("cdw").joinpath("assets/units.json"))
        try:
            rules = UnitRules.from_json(path.read_text(encoding="utf-8-sig"))
            for kind in policy.column_types.values():
                if isinstance(kind, str) and kind.startswith("unit:") and kind[5:] not in rules.typical:
                    raise ValueError(tr("units.unknown_category").format(category=kind[5:]))
            return rules
        except (OSError, ValueError, RecursionError) as error:
            raise CdwError(ErrorCode.INVALID_PRESET, tr("units.file_error").format(
                path=path, error=error)) from error

    def parse(self, raw: bytes, preset: Preset) -> pl.DataFrame:
        return self.parse_with_units(raw, preset, self.load_rules(preset))[0]

    def parse_with_units(self, raw: bytes | str, preset: Preset, rules: UnitRules | None, *,
                         run_id=None, started=None, hidden_types=None, cancel=None, command_progress=None):
        if not raw.strip():
            raise CdwError(ErrorCode.EMPTY_OUTPUT)
        try:
            text = (raw if isinstance(raw, str) else raw.decode(preset.encoding)).removeprefix("\ufeff")
            reader = self._readers.get(preset.output_format)
            if reader is None:
                raise ValueError(tr("infrastructure.parsers.unsupported_format_message"))
            frame = reader(text, preset)
            if frame.height == 0 or frame.width == 0:
                raise CdwError(ErrorCode.EMPTY_OUTPUT)
            units = ()
            if preset.output_format.supports_rules and rules is not None:
                frame, units = convert_columns(frame, rules, preset.parsing)
            if preset.parsing.calculations:
                context = CalculationContext(preset.table_name, preset.environment, rules=rules,
                                             directory=preset.working_directory, encoding=preset.encoding,
                                             runner=self.runner, environments=self.environments,
                                             cancel=cancel, command_progress=command_progress,
                                             policy=preset.parsing if rules else None)
                if run_id:
                    context.run_id = run_id
                if started:
                    context.clock = datetime.fromisoformat(started).astimezone().replace(tzinfo=None)
                frame = apply_calculations(frame, preset.parsing.calculations, context, hidden_types=hidden_types)
                units += tuple(context.reports)
            return frame, units
        except (ValueError, UnicodeError, pl.exceptions.PolarsError, StopIteration, csv.Error) as exc:
            raise CdwError(ErrorCode.PARSE_FAILED, str(exc)) from exc

    @staticmethod
    def _records(records):
        if not isinstance(records, list) or any(not isinstance(row, dict) for row in records):
            raise ValueError(tr("infrastructure.parsers.json_shape_message"))
        return pl.DataFrame(records, infer_schema_length=None)

    def _json(self, text, preset):
        records = json.loads(text)
        if isinstance(records, dict):
            first = next(iter(records.values()), None)
            if isinstance(first, list) and all(isinstance(v, list) and len(v) == len(first)
                                               for v in records.values()):
                # Feed columns directly to Polars without allocating a dictionary per row.
                return pl.DataFrame(records, strict=False, infer_schema_length=None)
            records = [records]
        return self._records(records)

    def _ndjson(self, text, preset):
        return self._records([json.loads(line) for line in text.splitlines() if line.strip()])

    def _text(self, text, preset):
        lines = text.splitlines()
        return pl.DataFrame({self.TEXT_LINE_COLUMN: range(1, len(lines) + 1), self.TEXT_VALUE_COLUMN: lines})

    @staticmethod
    def _rows(text, preset):
        if preset.parsing.delimiter_mode is DelimiterMode.WHITESPACE:
            policy = preset.parsing
            use_header_width = policy.has_header and policy.column_mode is ColumnCountMode.DYNAMIC
            splits = -1
            for number, line in enumerate(io.StringIO(text, newline=None), 1):
                row = line.rstrip().split(None, splits)
                if not row:
                    continue
                if use_header_width and splits == -1:
                    # The first nonblank line defines the fields. Keep the final
                    # field intact, including any whitespace inside its value.
                    splits = len(row) - 1
                yield number, row
        else:
            reader = csv.reader(io.StringIO(text, newline=""), delimiter=preset.csv_delimiter, strict=True)
            for row in reader:
                if row:
                    yield reader.line_num, row

    @staticmethod
    def _validated_rows(rows, width):
        for number, row in rows:
            if len(row) != width:
                raise ValueError(tr("collection.parse.ragged_row").format(
                    line=number, expected=width, actual=len(row)))
            yield row

    def _delimited(self, text: str, preset: Preset) -> pl.DataFrame:
        policy = preset.parsing
        rows = self._rows(text, preset)
        header = next(rows, (None, None))[1] if policy.has_header else None
        first = next(rows, None)
        if first is None:
            raise CdwError(ErrorCode.EMPTY_OUTPUT)
        width = (policy.column_count if policy.column_mode is ColumnCountMode.FIXED
                 else len(header) if header is not None else len(first[1]))
        if header is not None and len(header) != width:
            raise ValueError(tr("collection.parse.header_count").format(expected=width, actual=len(header)))
        names = policy.resolve_column_names(width, header)
        validated = self._validated_rows(chain((first,), rows), width)
        data = [row if width == 1 or "" not in row else [value or None for value in row]
                for row in validated]
        return pl.DataFrame(data, schema=dict.fromkeys(names, pl.String), orient="row")
