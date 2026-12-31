"""Named profiles shared by the desktop, CLI and scheduler in one CDW data directory."""
from dataclasses import asdict, replace
import json
import os

from cdw.domain.contracts import CdwError, ErrorCode
from cdw.domain.environments import DEFAULT_ENVIRONMENT, EnvironmentChanges, ExecutionProfile
from cdw.i18n import tr


def _references(value):
    if isinstance(value, dict):
        identifier = value.get("environment_id")
        if isinstance(identifier, str) and identifier not in ("", DEFAULT_ENVIRONMENT):
            yield identifier
        for key in ("parsing", "calculations", "plan", "steps", "calculation", "expression"):
            if key in value:
                yield from _references(value[key])
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _references(item)


class EnvironmentRepository:
    PREFIX = "execution."

    def __init__(self, database):
        self.database = database
        self.launch = dict(os.environ)

    @classmethod
    def require(cls, connection, definition):
        for identifier in set(_references(definition)):
            if not connection.execute("SELECT 1 FROM app_settings WHERE key=?", (cls.PREFIX + identifier,)).fetchone():
                raise CdwError(ErrorCode.NOT_FOUND, tr("execution.missing"))

    @staticmethod
    def _read(raw):
        try:
            data = json.loads(raw)
            return ExecutionProfile(data["id"], data["name"], EnvironmentChanges(**data["changes"]))
        except (ValueError, KeyError, TypeError) as exc:
            raise CdwError(ErrorCode.STORAGE_FAILED, tr("execution.invalid")) from exc

    def _list(self, db):
        return [self._read(row[0]) for row in db.execute(
            "SELECT definition FROM app_settings WHERE key LIKE ?", (self.PREFIX + "%",))]

    def list(self):
        with self.database.connect() as db:
            return sorted(self._list(db), key=lambda p: p.name.casefold())

    def get(self, identifier):
        with self.database.connect() as db:
            row = db.execute("SELECT definition FROM app_settings WHERE key=?", (self.PREFIX + identifier,)).fetchone()
        if not row:
            raise CdwError(ErrorCode.NOT_FOUND, tr("execution.missing"))
        return self._read(row[0])

    def save(self, profile, *, previous=None):
        with self.database.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            current = None
            for item in self._list(db):
                if item.id == profile.id:
                    current = item
                elif profile.name.casefold() == item.name.casefold():
                    raise CdwError(ErrorCode.STORAGE_FAILED, tr("execution.duplicate"))
            if current != previous:
                raise CdwError(ErrorCode.STORAGE_FAILED, tr("execution.changed"))
            db.execute("INSERT INTO app_settings VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET definition=excluded.definition",
                       (self.PREFIX + profile.id, json.dumps(asdict(profile), ensure_ascii=False)))

    def delete(self, profile):
        with self.database.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if profile not in self._list(db):
                raise CdwError(ErrorCode.STORAGE_FAILED, tr("execution.changed"))
            definitions = db.execute("SELECT name, definition FROM presets UNION ALL SELECT name, definition FROM workspace_tasks")
            for name, raw in definitions:
                if profile.id in raw and profile.id in _references(json.loads(raw)):
                    raise CdwError(ErrorCode.STORAGE_FAILED, tr("execution.in_use").format(name=name))
            db.execute("DELETE FROM app_settings WHERE key=?", (self.PREFIX + profile.id,))

    def resolve(self, identifier):
        changes = self.get(identifier).changes if identifier != DEFAULT_ENVIRONMENT else EnvironmentChanges()
        return changes.directory, changes.apply(self.launch)

    def bind(self, definition):
        if not definition.environment_id:
            return definition
        directory, base = self.resolve(definition.environment_id)
        changes = EnvironmentChanges(definition.working_directory, tuple(definition.environment.items()),
                                     definition.removed_variables)
        return replace(definition, environment=changes.apply(base), working_directory=changes.directory or directory,
                       environment_id="", removed_variables=())
