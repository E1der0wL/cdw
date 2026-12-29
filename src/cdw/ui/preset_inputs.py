"""Convert editable text and choices to immutable preset contracts without Qt."""

from dataclasses import dataclass, field
import os
import shlex

from cdw.config import DEFAULT_CSV_DELIMITER
from cdw.domain.contracts import CommandMode, OutputFormat, Preset, StorageMode, StorageTarget
from cdw.domain.parameters import ArgumentToken, Parameter
from cdw.domain.parsing import ColumnCountMode, DelimiterMode, ParseSpec
from cdw.domain.value_mappings import ValueMapping
from cdw.i18n import tr

TAB_LITERAL = r"\t"
COLUMN_TYPE_LABELS = {
    "string": tr("units.string"), "integer": tr("units.integer"), "float": tr("units.float"),
    "date": tr("units.date"), "datetime": tr("units.datetime"), "time": tr("units.time"),
}


class InvalidCommandLine(ValueError):
    """The command field needs correction."""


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
    """Tokenize arguments only. Never expand variables, globs or shell operators."""
    lexer = shlex.shlex(text, posix=True)
    lexer.whitespace_split = True
    lexer.commenters = ""
    if os.name == "nt":
        # Paths such as C:\tools\app.exe must keep their backslashes.
        lexer.escape = ""
    try:
        argv = tuple(lexer)
    except ValueError as error:
        raise InvalidCommandLine(tr("collection.preset.invalid_quotes")) from error
    if not argv or not argv[0].strip():
        raise InvalidCommandLine(tr("collection.preset.missing_command"))
    return argv


@dataclass(frozen=True)
class Chip:
    parameters: tuple[Parameter, ...]
    option: str = ""
    legacy_group: tuple[str, ...] = ()

    @property
    def name(self):
        return self.parameters[0].name

    @property
    def label(self):
        if self.legacy_group:
            return " ".join(self.legacy_group)
        return (self.option + " " if self.option else "") + self.name


def _separator(text):
    # Only used across the quoting pass. No character is reserved in user input.
    return next(chr(i) for i in range(0xe000, 0x110000) if chr(i) not in text)


@dataclass(frozen=True)
class TokenCommand:
    """Alternating literal strings and inline fields, independent of the Qt document."""
    parts: tuple[str | Chip, ...]

    def parse(self):
        marker = _separator("".join(p for p in self.parts if isinstance(p, str)))
        chips = [p for p in self.parts if isinstance(p, Chip)]
        line = "".join(p if isinstance(p, str) else marker for p in self.parts)
        executable, *args = split_command_line(line)
        if marker in executable:
            raise InvalidCommandLine(tr("args.executable"))
        parameters, slots = {}, []
        for i, arg in enumerate(args):
            prefix, *pieces = arg.split(marker)
            for piece in pieces:
                chip = chips[len(slots)]
                for spec in chip.parameters:
                    if parameters.setdefault(spec.name, spec) != spec:
                        raise InvalidCommandLine(tr("args.duplicate"))
                slots.append(ArgumentToken(i, len(prefix), chip.name, chip.option, chip.legacy_group))
                prefix += piece
            args[i] = prefix
        return (executable, *args), tuple(parameters.values()), tuple(slots)

    @classmethod
    def load(cls, preset):
        executable, *args = preset.command.argv
        slots = preset.tokens
        marker = _separator(executable + "".join(args))
        for slot in reversed(slots):
            arg = args[slot.index]
            args[slot.index] = arg[:slot.offset] + marker + arg[slot.offset:]
        pieces = format_command_line((executable, *args)).split(marker)
        specs = {p.name: p for p in preset.parameters}
        parts = [pieces[0]]
        for slot, literal in zip(slots, pieces[1:], strict=True):
            parts.extend((Chip(tuple(specs[k] for k in slot.keys), slot.option, slot.legacy_group), literal))
        return cls(tuple(parts))


@dataclass
class RuleSettings:
    path: str | None = None
    min_match_ratio: float | None = .9
    null_on_mismatch: bool = False
    column_types: dict[str, str] = field(default_factory=dict)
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
            if not kind.startswith("unit:") or kind.removeprefix("unit:") in categories
        }

    def set_column_type(self, name: str, kind: str) -> None:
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

    def resolve(self) -> tuple[ParseSpec, str]:
        if self.output_format is not OutputFormat.CSV:
            return ParseSpec(), DEFAULT_CSV_DELIMITER
        fixed = self.column_mode is ColumnCountMode.FIXED
        rules = self.rules
        spec = ParseSpec(
            has_header=self.has_header, column_mode=self.column_mode,
            column_count=int(self.count) if fixed else None,
            column_names=tuple(self.names.splitlines()) if fixed else (),
            delimiter_mode=self.delimiter_mode, infer_types=False,
            unit_rules_path=rules.path if rules else None,
            default_rules=rules is not None and rules.path is None,
            min_match_ratio=rules.min_match_ratio if rules else None,
            column_types=rules.column_types if rules else {},
            value_mappings=rules.value_mappings if rules else (),
            null_on_mismatch=rules.null_on_mismatch if rules else False,
        )
        delimiter = "\t" if self.delimiter == TAB_LITERAL else self.delimiter
        if self.delimiter_mode is DelimiterMode.WHITESPACE:
            delimiter = DEFAULT_CSV_DELIMITER
        return spec, delimiter


@dataclass(frozen=True, kw_only=True)
class PresetInputs:
    name: str
    command: str | TokenCommand
    directory: str
    environment: dict[str, str]
    encoding: str
    parsing: ParsingInputs
    table: str

    def build(self, preset_id: str, *, preview: bool = False) -> Preset:
        command = self.command if isinstance(self.command, TokenCommand) else TokenCommand((self.command,))
        argv, parameters, tokens = command.parse()
        parsing, delimiter = self.parsing.resolve()
        return Preset(
            id=preset_id, name=self.name.strip() or (tr("collection.preset.preview") if preview else ""),
            executable=argv[0], arguments=argv[1:], working_directory=self.directory.strip() or None,
            environment=self.environment, output_format=self.parsing.output_format,
            encoding=self.encoding.strip(), csv_delimiter=delimiter,
            storage=StorageTarget(StorageMode.MEMORY, None), table_name=self.table.strip(),
            command_mode=CommandMode.DIRECT, parsing=parsing, parameters=parameters, tokens=tokens,
        )
