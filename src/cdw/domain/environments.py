"""Portable changes to an execution process. Never store an implicit copy of the parent."""
from dataclasses import dataclass
import os
from pathlib import Path
from uuid import UUID

from cdw.i18n import tr


DEFAULT_ENVIRONMENT = "default"


def _key(name):
    return name.upper() if os.name == "nt" else name


def check_environment_id(value):
    if value in ("", DEFAULT_ENVIRONMENT):
        return
    try:
        if not isinstance(value, str) or str(UUID(value)) != value:
            raise ValueError
    except ValueError as exc:
        raise ValueError(tr("execution.invalid")) from exc


@dataclass(frozen=True)
class EnvironmentChanges:
    directory: str | None = None
    variables: tuple[tuple[str, str], ...] = ()
    removed: tuple[str, ...] = ()

    def __post_init__(self):
        if self.directory is not None and (not isinstance(self.directory, str) or "\0" in self.directory
                                           or not Path(self.directory).is_absolute()):
            raise ValueError(tr("domain.contracts.validation_messages.absolute_directory"))
        if (not isinstance(self.variables, (list, tuple)) or not isinstance(self.removed, (list, tuple))
                or any(not isinstance(pair, (list, tuple)) or len(pair) != 2 for pair in self.variables)):
            raise ValueError(tr("execution.invalid"))
        keys = [key for key, _ in self.variables] + list(self.removed)
        if (any(not isinstance(k, str) or not k or "=" in k or "\0" in k for k in keys)
                or len({_key(k) for k in keys}) != len(keys)
                or any(not isinstance(v, str) or "\0" in v for _, v in self.variables)):
            raise ValueError(tr("collection.environment.invalid"))
        object.__setattr__(self, "variables", tuple(tuple(pair) for pair in self.variables))
        object.__setattr__(self, "removed", tuple(self.removed))

    @classmethod
    def difference(cls, directory, values, base, *, previous=None):
        """Keep explicit overrides even if this host already supplies the requested value."""
        supplied = {_key(k): v for k, v in base.items()}
        present = {_key(k) for k in values}
        if len(present) != len(values):
            raise ValueError(tr("collection.environment.invalid"))
        pinned = {_key(k): v for k, v in previous.variables} if previous else {}
        removed = {_key(k): k for k in previous.removed} if previous else {}
        for name in base:
            removed.setdefault(_key(name), name)
        return cls(directory, tuple((k, v) for k, v in values.items()
                                    if supplied.get(_key(k)) != v or pinned.get(_key(k)) == v),
                   tuple(name for key, name in removed.items() if key not in present))

    def apply(self, base):
        result = dict(base)
        names = {_key(k): k for k in result} if os.name == "nt" else {}
        for key in self.removed:
            result.pop(names.get(_key(key), key), None)
        for key, value in self.variables:
            result[names.get(_key(key), key)] = value
        return result


@dataclass(frozen=True)
class ExecutionProfile:
    id: str
    name: str
    changes: EnvironmentChanges

    def __post_init__(self):
        check_environment_id(self.id)
        if (self.id in ("", DEFAULT_ENVIRONMENT) or not isinstance(self.name, str)
                or not self.name.strip() or "\0" in self.name or not isinstance(self.changes, EnvironmentChanges)):
            raise ValueError(tr("execution.invalid"))
        object.__setattr__(self, "name", self.name.strip())
