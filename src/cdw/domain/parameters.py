"""Explicit command slots. Brace parsing is confined to legacy template import."""
from dataclasses import dataclass
from datetime import date, datetime, time
from math import isfinite
import re

from cdw.i18n import tr

KINDS = ("text", "integer", "float", "choice", "checkbox", "date", "time", "datetime", "file", "directory")
TOKEN = re.compile(r"(?<!\{)\{([^\W\d]\w*)\}(?!\})")


def names(arguments):
    return tuple(dict.fromkeys(name for arg in arguments for name in TOKEN.findall(arg)))


def _legacy_groups(arguments):
    """Read brackets only from older presets that already define parameters."""
    pending = []
    for token in arguments:
        if pending or token.startswith("["):
            pending.append(token)
            if not token.endswith("]"):
                continue
            if names(pending):
                pending[0] = pending[0][1:]
                pending[-1] = pending[-1][:-1]
                yield tuple(v for v in pending if v), True
            else:
                for value in pending:
                    yield (value,), False
            pending = []
        else:
            yield (token,), False
    if names(pending):
        raise ValueError(tr("args.brackets"))
    for value in pending:
        yield (value,), False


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

    @property
    def title(self):
        return self.label or self.name

    def __post_init__(self):
        if (self.kind not in KINDS or type(self.required) is not bool or
                any(not isinstance(v, str) or "\0" in v for v in
                    (self.name, self.label, self.default, self.checked, self.unchecked))
                or not self.name.isidentifier() or not isinstance(self.options, (tuple, list))):
            raise ValueError(tr("args.invalid"))
        if any(not isinstance(pair, (list, tuple)) or len(pair) != 2 or
               any(not isinstance(x, str) or "\0" in x or not x.strip() for x in pair) for pair in self.options):
            raise ValueError(tr("args.invalid"))
        object.__setattr__(self, "options", tuple(tuple(p) for p in self.options))
        if self.kind == "choice" and (not self.options or
                any(len({p[i] for p in self.options}) != len(self.options) for i in (0, 1))):
            raise ValueError(tr("args.options_error").format(name=self.title))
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
            if self.kind == "choice" and value not in dict(self.options).values():
                raise ValueError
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


def _resolve(parameters, values):
    supplied = dict(values or ())
    if supplied.keys() - {p.name for p in parameters}:
        raise ValueError(tr("args.invalid"))
    return {p.name: p.resolve(supplied.get(p.name, p.default)) for p in parameters}


@dataclass(frozen=True)
class ArgumentToken:
    """Position in the literal argv, excluding the executable and previous slots."""
    index: int
    offset: int
    name: str
    option: str = ""
    legacy_group: tuple[str, ...] = ()

    def __post_init__(self):
        if (type(self.index) is not int or type(self.offset) is not int or self.index < 0 or self.offset < 0
                or not isinstance(self.name, str) or not self.name.isidentifier()
                or not isinstance(self.option, str) or "\0" in self.option or any(c.isspace() for c in self.option)
                or not isinstance(self.legacy_group, (tuple, list))
                or any(not isinstance(s, str) or "\0" in s for s in self.legacy_group)):
            raise ValueError(tr("args.invalid"))
        object.__setattr__(self, "legacy_group", tuple(self.legacy_group))
        if self.legacy_group and (self.option or names(self.legacy_group)[:1] != (self.name,)):
            raise ValueError(tr("args.invalid"))

    @property
    def keys(self):
        return names(self.legacy_group) if self.legacy_group else (self.name,)


def import_legacy(arguments):
    """Translate existing parameterized presets once, preserving compound optional groups."""
    literals, slots = [], []
    for group, optional in _legacy_groups(arguments):
        if optional:
            match = TOKEN.fullmatch(group[-1])
            if match and (len(group) == 1 or (len(group) == 2 and not names(group[:1])
                          and not any(c.isspace() for c in group[0]))):
                slots.append(ArgumentToken(len(literals), 0, match[1], group[0] if len(group) == 2 else ""))
            else:
                slots.append(ArgumentToken(len(literals), 0, names(group)[0], legacy_group=group))
            literals.append("")
            continue
        arg = group[0]
        literal, start = "", 0
        for match in TOKEN.finditer(arg):
            literal += arg[start:match.start()]
            slots.append(ArgumentToken(len(literals), len(literal), match[1]))
            start = match.end()
        literals.append(literal + arg[start:])
    return tuple(literals), tuple(slots)


def validate_template(arguments, parameters, tokens):
    if not all(isinstance(p, Parameter) for p in parameters):
        raise ValueError(tr("args.invalid"))
    previous = None
    keys = {}
    for token in tokens:
        if (not isinstance(token, ArgumentToken) or token.index >= len(arguments)
                or token.offset > len(arguments[token.index])
                or previous and (token.index, token.offset) < (previous.index, previous.offset)):
            raise ValueError(tr("args.invalid"))
        if ((token.option or token.legacy_group) and arguments[token.index]
                or previous and previous.index == token.index and
                (previous.option or token.option or previous.legacy_group or token.legacy_group)):
            raise ValueError(tr("args.separate"))
        keys.update(dict.fromkeys(token.keys))
        previous = token
    if tuple(keys) != tuple(p.name for p in parameters):
        raise ValueError(tr("args.invalid"))


def expand(arguments, parameters, values, tokens):
    resolved = _resolve(parameters, values)
    if not parameters:
        return tuple(arguments)
    output = []
    remaining = iter(tokens)
    slot = next(remaining, None)
    for index, literal in enumerate(arguments):
        if slot is None or slot.index != index:
            output.append(literal)
            continue
        parts, start = [], 0
        while slot is not None and slot.index == index:
            parts.append(literal[start:slot.offset])
            if slot.legacy_group:
                if all(resolved[k] for k in slot.keys):
                    output.extend(TOKEN.sub(lambda m: resolved[m[1]], v) for v in slot.legacy_group)
            else:
                value = resolved[slot.name]
                if slot.option and value:
                    output.append(slot.option)
                parts.append(value)
            start = slot.offset
            slot = next(remaining, None)
        value = "".join(parts) + literal[start:]
        if value:
            output.append(value)
    return tuple(output)
