"""Convert editable text and choices to immutable preset contracts without Qt."""

from dataclasses import dataclass, field
import os
import shlex

from cdw.config import DEFAULT_CSV_DELIMITER
from cdw.domain.calculations import Calculation
from cdw.domain.command_line import InvalidCommandLine, split_arguments
from cdw.domain.contracts import OutputFormat, Preset, StorageMode, StorageTarget, checked_name
from cdw.domain.parameters import ArgumentToken, Parameter
from cdw.domain.parsing import ColumnCountMode, DelimiterMode, ListSpec, ParseSpec
from cdw.domain.sql_names import valid_name
from cdw.domain.value_mappings import ValueMapping
from cdw.i18n import tr
from cdw.ui.formatting import TEMPORAL_LABELS

TAB_LITERAL = r"\t"
COLUMN_TYPE_LABELS = {
    "string": tr("units.string"), "integer": tr("units.integer"), "float": tr("units.float"),
    **TEMPORAL_LABELS,
}


def format_command_line(argv: tuple[str, ...]) -> str:
    """Prefer readable double quotes around paths and inline scripts."""
    def quote(value):
        if value and not any(c.isspace() or c in "'\"\\" for c in value):
            return value
        if '"' in value:
            return shlex.quote(value)
        if os.name != "nt":
            value = value.replace("\\", "\\\\")
        return f'"{value}"'

    return " ".join(quote(value) for value in argv)


def split_command_line(text: str) -> tuple[str, ...]:
    argv = split_arguments(text)
    if not argv or not argv[0].strip():
        raise InvalidCommandLine(tr("collection.preset.missing_command"))
    return argv


@dataclass(frozen=True)
class ColumnReference:
    name: str

    @property
    def id(self):
        return self.name


@dataclass(frozen=True)
class Chip:
    parameter: Parameter | ColumnReference
    option: str = ""

    @property
    def label(self):
        return self.option + self.parameter.name


def _separator(text):
    # Only used across the quoting pass. No character is reserved in user input.
    return next(chr(i) for i in range(0xe000, 0x110000) if chr(i) not in text)


@dataclass(frozen=True)
class TokenCommand:
    """Alternating literal strings and inline fields, independent of the Qt document."""
    parts: tuple[str | Chip, ...]

    def split(self):
        marker = _separator("".join(p for p in self.parts if isinstance(p, str)))
        chips = [p for p in self.parts if isinstance(p, Chip)]
        line = "".join(p if isinstance(p, str) else marker for p in self.parts)
        executable, *args = split_command_line(line)
        if marker in executable:
            raise InvalidCommandLine(tr("args.executable"))
        slots = []
        for i, arg in enumerate(args):
            prefix, *pieces = arg.split(marker)
            for piece in pieces:
                chip = chips[len(slots)]
                slots.append((i, len(prefix), chip))
                prefix += piece
            args[i] = prefix
        return (executable, *args), slots

    def parse(self):
        argv, parts = self.split()
        parameters, slots = {}, []
        for index, offset, chip in parts:
            spec = chip.parameter
            if parameters.setdefault(spec.name, spec) != spec:
                raise InvalidCommandLine(tr("args.duplicate"))
            slots.append(ArgumentToken(index, offset, spec.id, chip.option))
        return argv, tuple(parameters.values()), tuple(slots)

    @classmethod
    def load(cls, preset):
        specs = {p.id: p for p in preset.parameters}
        return cls.compose(preset.command.argv, preset.tokens, lambda slot: Chip(specs[slot.parameter_id], slot.option))

    @classmethod
    def compose(cls, argv, slots, make_chip):
        executable, *args = argv
        marker = _separator(executable + "".join(args))
        for slot in reversed(slots):
            arg = args[slot.index]
            args[slot.index] = arg[:slot.offset] + marker + arg[slot.offset:]
        pieces = format_command_line((executable, *args)).split(marker)
        parts = [pieces[0]]
        for slot, literal in zip(slots, pieces[1:], strict=True):
            parts.extend((make_chip(slot), literal))
        return cls(tuple(parts))


@dataclass
class RuleSettings:
    path: str | None = None
    min_match_ratio: float | None = .9
    null_on_mismatch: bool = False
    column_types: dict[str, str | ListSpec] = field(default_factory=dict)
    value_mappings: tuple[ValueMapping, ...] = ()

    @classmethod
    def from_spec(cls, spec: ParseSpec):
        return cls(spec.unit_rules_path, spec.min_match_ratio, spec.null_on_mismatch,
                   dict(spec.column_types), spec.value_mappings)

    def update(self, path, ratio, null_on_mismatch, categories):
        self.path = path
        self.min_match_ratio = None if path else ratio
        self.null_on_mismatch = null_on_mismatch
        self.column_types = {
            name: kind for name, kind in self.column_types.items()
            if isinstance(kind, ListSpec) or not kind.startswith("unit:") or kind.removeprefix("unit:") in categories
        }

    def set_column_type(self, name: str, kind: str | ListSpec) -> None:
        if kind == "reset":
            self.column_types.clear()
        elif kind == "auto":
            self.column_types.pop(name, None)
        else:
            self.column_types[name] = kind


@dataclass(frozen=True, kw_only=True)
class ParsingInputs:
    output_format: OutputFormat
    has_header: bool
    column_mode: ColumnCountMode
    count: str
    names: str
    delimiter_mode: DelimiterMode
    delimiter: str
    rules: RuleSettings | None
    calculations: tuple[Calculation, ...] = ()

    def resolve(self) -> tuple[ParseSpec, str]:
        rules = self.rules if self.output_format.supports_rules else None
        options = dict(
            calculations=self.calculations,
            unit_rules_path=rules.path if rules else None,
            default_rules=rules is not None and rules.path is None,
            min_match_ratio=rules.min_match_ratio if rules else None,
            column_types=rules.column_types if rules else {},
            value_mappings=rules.value_mappings if rules else (),
            null_on_mismatch=rules.null_on_mismatch if rules else False,
        )
        if self.output_format is not OutputFormat.CSV:
            return ParseSpec(**options), DEFAULT_CSV_DELIMITER
        fixed = self.column_mode is ColumnCountMode.FIXED
        spec = ParseSpec(
            **options, has_header=self.has_header, column_mode=self.column_mode,
            column_count=int(self.count) if fixed else None,
            column_names=tuple(self.names.splitlines()) if fixed else (),
            delimiter_mode=self.delimiter_mode,
        )
        delimiter = "\t" if self.delimiter == TAB_LITERAL else self.delimiter
        if self.delimiter_mode is DelimiterMode.WHITESPACE:
            delimiter = DEFAULT_CSV_DELIMITER
        return spec, delimiter


@dataclass(frozen=True, kw_only=True)
class PresetInputs:
    name: str
    command: str | TokenCommand
    environment: dict[str, str]
    working_directory: str | None = None
    environment_id: str = ""
    removed_variables: tuple[str, ...] = ()
    encoding: str
    parsing: ParsingInputs

    def build(self, preset_id: str, *, preview: bool = False) -> Preset:
        command = self.command if isinstance(self.command, TokenCommand) else TokenCommand((self.command,))
        argv, parameters, tokens = command.parse()
        parsing, delimiter = self.parsing.resolve()
        name = self.name.strip()
        name = "preview" if preview and not valid_name(name) else checked_name(name)
        return Preset(
            id=preset_id, name=name,
            executable=argv[0], arguments=argv[1:], working_directory=(self.working_directory or "").strip() or None,
            environment_id=self.environment_id, removed_variables=self.removed_variables,
            environment=self.environment, output_format=self.parsing.output_format,
            encoding=self.encoding.strip(), csv_delimiter=delimiter,
            storage=StorageTarget(StorageMode.MEMORY, None), table_name=name,
            parsing=parsing, parameters=parameters, tokens=tokens,
        )
