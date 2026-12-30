"""Serializable inputs, transformation graph and optional database destination."""
from dataclasses import asdict, dataclass
from pathlib import Path

from cdw.domain.calculations import Calculation
from cdw.domain.contracts import CdwError, DuplicatePolicy, ErrorCode, TABLE_NAME_PATTERN, WriteMode
from cdw.domain.parameters import extra_argv, valid_parameter_id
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
    extra_arguments: tuple[str, ...] = ()
    table_id: str = ""

    @property
    def key(self):
        """Aliases of the same physical input share a capture."""
        if self.preset_id:
            return self.preset_id, self.parameters, self.extra_arguments
        return self.path, self.schema, self.table, self.table_id

    def __post_init__(self):
        _name(self.alias)
        object.__setattr__(self, "extra_arguments", extra_argv(self.extra_arguments))
        pairs = self.parameters
        if (not isinstance(pairs, (tuple, list)) or ((pairs or self.extra_arguments) and not self.preset_id)
                or any(not isinstance(p, (list, tuple)) or len(p) != 2 or
                       any(not isinstance(v, str) or "\0" in v for v in p) for p in pairs)
                or any(not valid_parameter_id(key) for key, _ in pairs) or len(dict(pairs)) != len(pairs)):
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
    table_id: str = ""
    replace_empty: bool = False

    def __post_init__(self):
        if (not isinstance(self.replace_empty, bool) or not Path(self.path).is_absolute() or not TABLE_NAME_PATTERN.fullmatch(self.table)
                or not isinstance(self.mode, WriteMode)):
            raise ValueError(tr("dbfile.invalid"))
        if not isinstance(self.duplicate_policy, DuplicatePolicy):
            raise ValueError(tr("keys.invalid"))


@dataclass(frozen=True)
class TableStamp:
    rows: int
    total: int
    parity: int


class UploadConflict(CdwError):
    """The contents no longer match the version reviewed for replacement."""

    def __init__(self, current: TableStamp):
        self.current = current
        super().__init__(ErrorCode.STORAGE_FAILED, tr("upload.conflict"))


@dataclass(frozen=True)
class SheetUpload:
    target: Destination
    revision: str
    existing: int
    excluded: tuple[str, ...] = ()
    changes_only: bool = False
    expected: TableStamp | None = None


@dataclass(frozen=True)
class TaskPlan:
    sources: tuple[PlanSource, ...]
    steps: tuple[dict, ...] = ()
    sql: str = ""
    destination: Destination | None = None

    def __post_init__(self):
        if (not self.sources or not isinstance(self.sql, str)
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
            if step["kind"] == "calculate":
                Calculation.read(step.get("calculation"))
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
        if not isinstance(data, dict) or set(data) != {"sources", "steps", "sql", "destination"}:
            raise ValueError(tr("plan.invalid"))
        target = data["destination"]
        if target is not None:
            if not isinstance(target, dict) or target.keys() - {"path", "table", "duplicate_policy", "mode", "table_id", "replace_empty"}:
                raise ValueError(tr("plan.invalid"))
            target = Destination(**{**target, "duplicate_policy": DuplicatePolicy(target["duplicate_policy"]),
                                    "mode": WriteMode(target["mode"])})
        return cls(tuple(PlanSource(**s) for s in data["sources"]), tuple(data["steps"]),
                   data["sql"], destination=target)
