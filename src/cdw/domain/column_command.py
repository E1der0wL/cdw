"""A direct executable and explicit insertions into individual argv elements."""
from dataclasses import dataclass, field

from cdw.domain.environments import EnvironmentChanges, check_environment_id
from cdw.i18n import tr


@dataclass(frozen=True)
class ColumnSlot:
    index: int
    offset: int
    column: str


@dataclass(frozen=True)
class ColumnCommand:
    executable: str
    arguments: tuple[str, ...]
    slots: tuple[ColumnSlot, ...]
    environment_id: str = ""
    changes: EnvironmentChanges = field(default_factory=EnvironmentChanges)

    def __post_init__(self):
        check_environment_id(self.environment_id)
        if (not isinstance(self.executable, str) or not self.executable.strip() or "\0" in self.executable
                or not isinstance(self.arguments, (tuple, list)) or not isinstance(self.slots, (tuple, list))
                or any(not isinstance(v, str) or "\0" in v for v in self.arguments)):
            raise ValueError(tr("calc.invalid"))
        if not self.slots:
            raise ValueError(tr("command.need_column"))
        try:
            changes = self.changes
            if not isinstance(changes, EnvironmentChanges):
                changes = EnvironmentChanges(**changes)
            slots = tuple(s if isinstance(s, ColumnSlot) else ColumnSlot(**s) for s in self.slots)
        except TypeError as exc:
            raise ValueError(tr("calc.invalid")) from exc
        last = (0, 0)
        for slot in slots:
            if (type(slot.index) is not int or type(slot.offset) is not int or
                    not 0 <= slot.index < len(self.arguments) or not 0 <= slot.offset <= len(self.arguments[slot.index])
                    or (slot.index, slot.offset) < last or not isinstance(slot.column, str)
                    or not slot.column.strip() or "\0" in slot.column):
                raise ValueError(tr("calc.invalid"))
            last = (slot.index, slot.offset)
        object.__setattr__(self, "arguments", tuple(self.arguments))
        object.__setattr__(self, "slots", slots)
        object.__setattr__(self, "changes", changes)

    @property
    def columns(self):
        return tuple(dict.fromkeys(s.column for s in self.slots))

    def bind(self, values):
        args = list(self.arguments)
        by_name = dict(zip(self.columns, values, strict=True))
        for slot in reversed(self.slots):
            arg = args[slot.index]
            args[slot.index] = arg[:slot.offset] + by_name[slot.column] + arg[slot.offset:]
        return tuple(args)
