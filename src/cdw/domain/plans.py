"""Serializable inputs, transformation graph and optional database destination."""
from dataclasses import asdict, dataclass
from pathlib import Path

from cdw.domain.contracts import DuplicatePolicy, TABLE_NAME_PATTERN, WriteMode
from cdw.i18n import tr


def _name(value):
    if not isinstance(value, str) or not value.strip() or "\0" in value:
        raise ValueError(tr("plan.invalid"))
    return value.casefold()


@dataclass(frozen=True)
class PlanSource:
    alias: str
    preset_id: str = ""
    path: str = ""
    schema: str = ""
    table: str = ""
    parameters: tuple[tuple[str, str], ...] = ()

    @property
    def key(self):
        """Aliases of the same physical input share a capture."""
        return (self.preset_id, self.parameters) if self.preset_id else (self.path, self.schema, self.table)

    def __post_init__(self):
        _name(self.alias)
        pairs = self.parameters
        if (not isinstance(pairs, (tuple, list)) or (pairs and not self.preset_id)
                or any(not isinstance(p, (list, tuple)) or len(p) != 2 or
                       any(not isinstance(v, str) or "\0" in v for v in p) for p in pairs)
                or len(dict(pairs)) != len(pairs)):
            raise ValueError(tr("args.invalid"))
        object.__setattr__(self, "parameters", tuple(sorted(dict(pairs).items())))
        if self.preset_id:
            _name(self.preset_id)
            if self.path or self.schema or self.table:
                raise ValueError(tr("plan.invalid"))
        else:
            _name(self.schema)
            _name(self.table)
            if not Path(self.path).is_absolute():
                raise ValueError(tr("dbfile.invalid"))


@dataclass(frozen=True)
class Destination:
    path: str
    table: str
    duplicate_policy: DuplicatePolicy = DuplicatePolicy.ERROR
    mode: WriteMode = WriteMode.APPEND

    def __post_init__(self):
        if (not Path(self.path).is_absolute() or not TABLE_NAME_PATTERN.fullmatch(self.table)
                or not isinstance(self.mode, WriteMode)):
            raise ValueError(tr("dbfile.invalid"))
        if not isinstance(self.duplicate_policy, DuplicatePolicy):
            raise ValueError(tr("keys.invalid"))


@dataclass(frozen=True)
class TaskPlan:
    sources: tuple[PlanSource, ...]
    steps: tuple[dict, ...] = ()
    sql: str = ""
    manual: bool = False
    destination: Destination | None = None

    def __post_init__(self):
        if (not self.sources or not isinstance(self.sql, str) or type(self.manual) is not bool
                or (self.manual and not self.sql.strip())
                or self.destination is not None and not isinstance(self.destination, Destination)
                or not all(isinstance(s, PlanSource) for s in self.sources)):
            raise ValueError(tr("plan.invalid"))
        names = {_name(source.alias) for source in self.sources}
        if len(names) != len(self.sources):
            raise ValueError(tr("plan.duplicate"))
        for step in self.steps:
            if (not isinstance(step, dict) or not step.get("kind")
                    or type(step.get("enabled", True)) is not bool):
                raise ValueError(tr("plan.invalid"))
            if step["kind"] == "sql" and (not isinstance(step.get("sql"), str) or not step["sql"].strip()):
                raise ValueError(tr("plan.invalid"))
            name = _name(step.get("name"))
            if name in names:
                raise ValueError(tr("plan.duplicate"))
            refs = [step.get("input")]
            if step["kind"] in ("join", "merge"):
                refs.append(step.get("right"))
            if any(_name(ref) not in names for ref in refs):
                raise ValueError(tr("plan.order"))
            names.add(name)

    def to_dict(self):
        return asdict(self)

    def check_connections(self):
        if self.manual:
            return
        required = {self.steps[-1]["name"] if self.steps else self.sources[0].alias}
        for step in reversed(self.steps):
            if step["name"] not in required:
                raise ValueError(tr("plan.disconnected"))
            if step["kind"] == "sql":
                # As for a direct query, DuckDB resolves the SQL input references.
                return
            required.add(step["input"])
            if "right" in step:
                required.add(step["right"])
        if any(s.alias not in required for s in self.sources):
            raise ValueError(tr("plan.disconnected"))

    @classmethod
    def from_dict(cls, data):
        if not isinstance(data, dict) or set(data) != {"sources", "steps", "sql", "manual", "destination"}:
            raise ValueError(tr("plan.invalid"))
        target = data["destination"]
        if target is not None:
            # Older tasks stored the action alongside the key definition.
            legacy = target.get("keys", {})
            if not isinstance(legacy, dict):
                raise ValueError(tr("plan.invalid"))
            action = target.get("duplicate_policy", legacy.get("duplicate_policy", DuplicatePolicy.ERROR))
            mode = WriteMode(target.get("mode", WriteMode.APPEND))
            target = Destination(target["path"], target["table"], DuplicatePolicy(action), mode)
        return cls(tuple(PlanSource(**s) for s in data["sources"]), tuple(data["steps"]),
                   data["sql"], data["manual"], target)
