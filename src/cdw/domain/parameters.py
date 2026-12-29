"""Explicit command slots and runtime parameter values."""
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, time
from math import isfinite
import re
from uuid import UUID, uuid4

from cdw.domain.command_line import split_arguments
from cdw.i18n import tr

CHOICE_KINDS = ("choice", "mapping")
KINDS = ("text", "integer", "float", *CHOICE_KINDS, "checkbox", "date", "time", "datetime", "file", "directory")


def validate_option(option):
    """Only an explicit trailing space separates the prefix from its value."""
    if not isinstance(option, str) or "\0" in option:
        raise ValueError(tr("args.invalid"))
    prefix = option.rstrip(" ")
    if option and (not prefix or any(c.isspace() for c in prefix)):
        raise ValueError(tr("args.option_error"))


def valid_parameter_id(value):
    try:
        return isinstance(value, str) and str(UUID(value)) == value
    except ValueError:
        return False


@dataclass(frozen=True)
class Parameter:
    name: str
    label: str = ""
    kind: str = "text"
    default: str = ""
    required: bool = False
    options: tuple[tuple[str, str], ...] = ()
    checked: str = "1"
    unchecked: str = ""
    id: str = field(default_factory=lambda: str(uuid4()))

    @property
    def title(self):
        return self.label or self.name

    def __post_init__(self):
        # Hyphenated UUIDs never overlap with identifier-style CLI names.
        if not valid_parameter_id(self.id):
            raise ValueError(tr("args.invalid"))
        if (self.kind not in KINDS or type(self.required) is not bool or
                any(not isinstance(v, str) or "\0" in v for v in
                    (self.name, self.label, self.default, self.checked, self.unchecked))
                or not self.name.isidentifier() or not isinstance(self.options, (tuple, list))):
            raise ValueError(tr("args.invalid"))
        if any(not isinstance(pair, (list, tuple)) or len(pair) != 2 or
               any(not isinstance(x, str) or "\0" in x or not x.strip() for x in pair) for pair in self.options):
            raise ValueError(tr("args.invalid"))
        object.__setattr__(self, "options", tuple(tuple(p) for p in self.options))
        if self.kind in CHOICE_KINDS and (not self.options or
                any(len({p[i] for p in self.options}) != len(self.options) for i in (0, 1))):
            raise ValueError(tr("args.options_error").format(name=self.title))
        if self.kind == "mapping":
            for _, option in self.options:
                split_arguments(option)
        if self.kind == "checkbox" and (not self.checked or self.checked == self.unchecked):
            raise ValueError(tr("args.invalid"))
        if self.default:
            self.resolve(self.default)

    def resolve(self, value):
        try:
            if not isinstance(value, str) or "\0" in value:
                raise ValueError
            if self.kind == "checkbox":
                if value not in ("", "true", "false"):
                    raise ValueError
                value = self.checked if value == "true" else self.unchecked
            if not value:
                if self.required:
                    raise ValueError
                return ""
            if self.kind == "integer" and not re.fullmatch(r"[+-]?[0-9]+", value):
                raise ValueError
            if self.kind == "float" and ("_" in value or not isfinite(float(value))):
                raise ValueError
            if self.kind in CHOICE_KINDS and not any(arg == value for _, arg in self.options):
                raise ValueError
            if self.kind == "mapping":
                return split_arguments(value)
            if self.kind == "date":
                date.fromisoformat(value)
            if self.kind == "time":
                time.fromisoformat(value)
            if self.kind == "datetime":
                if not re.search(r"[ T]", value):
                    raise ValueError
                datetime.fromisoformat(value)
            return value
        except (ValueError, OverflowError) as exc:
            raise ValueError(tr("args.bad_value").format(name=self.title)) from exc


def parameter_values(parameters, values):
    """Normalize public names and persisted IDs without losing or shadowing inputs."""
    keys = {key: p.id for p in parameters for key in (p.id, p.name)}
    result = {}
    pairs = values.items() if isinstance(values, Mapping) else values or ()
    for key, value in pairs:
        identifier = keys.get(key)
        if not identifier:
            raise ValueError(tr("args.missing") if valid_parameter_id(key) else tr("args.invalid"))
        if identifier in result:
            raise ValueError(tr("args.duplicate"))
        result[identifier] = value
    return result


@dataclass(frozen=True)
class ArgumentToken:
    """Position in the literal argv, excluding the executable and previous slots."""
    index: int
    offset: int
    parameter_id: str
    option: str = ""

    def __post_init__(self):
        if (type(self.index) is not int or type(self.offset) is not int or self.index < 0 or self.offset < 0
                or not valid_parameter_id(self.parameter_id)):
            raise ValueError(tr("args.invalid"))
        validate_option(self.option)


def validate_template(arguments, parameters, tokens):
    if (not all(isinstance(p, Parameter) for p in parameters)
            or len({p.id for p in parameters}) != len(parameters)
            or len({p.name for p in parameters}) != len(parameters)):
        raise ValueError(tr("args.invalid"))
    previous = None
    keys = {}
    for token in tokens:
        if (not isinstance(token, ArgumentToken) or token.index >= len(arguments)
                or token.offset > len(arguments[token.index])
                or previous and (token.index, token.offset) < (previous.index, previous.offset)):
            raise ValueError(tr("args.invalid"))
        if (token.option and arguments[token.index]
                or previous and previous.index == token.index and
                (previous.option or token.option)):
            raise ValueError(tr("args.separate"))
        keys[token.parameter_id] = None
        previous = token
    if tuple(keys) != tuple(p.id for p in parameters):
        raise ValueError(tr("args.invalid"))


def extra_argv(arguments):
    """Keep trailing arguments as literal argv entries, including empty strings."""
    if (not isinstance(arguments, (list, tuple))
            or any(not isinstance(arg, str) or "\0" in arg for arg in arguments)):
        raise ValueError(tr("args.invalid"))
    return tuple(arguments)


def expand(arguments, parameters, values, tokens):
    supplied = parameter_values(parameters, values)
    resolved = {p.id: p.resolve(supplied.get(p.id, p.default)) for p in parameters}
    return render_arguments(arguments, tokens, resolved)


def render_arguments(arguments, tokens, resolved):
    """Insert already resolved values into the literal argument list."""
    if not tokens:
        return tuple(arguments)
    output = []
    remaining = iter(tokens)
    slot = next(remaining, None)
    for index, literal in enumerate(arguments):
        if slot is None or slot.index != index:
            output.append(literal)
            continue
        parts, start = [], 0
        mapped = False
        while slot is not None and slot.index == index:
            parts.append(literal[start:slot.offset])
            value = resolved[slot.parameter_id]
            if value and slot.option.endswith(" "):
                output.append(slot.option.rstrip(" "))
            elif value:
                parts.append(slot.option)
            if isinstance(value, tuple):
                # Only preconfigured mappings can introduce argument boundaries.
                mapped = True
                for word in value[:-1]:
                    output.append("".join(parts) + word)
                    parts.clear()
                parts.append(value[-1])
            else:
                parts.append(value)
            start = slot.offset
            slot = next(remaining, None)
        value = "".join(parts) + literal[start:]
        if value or mapped:
            output.append(value)
    return tuple(output)
