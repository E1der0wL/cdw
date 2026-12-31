"""Recover a table rename if the process exits between two independent commits."""
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
import json
import logging
from pathlib import Path
from uuid import uuid4

from cdw.domain.contracts import CdwError, ErrorCode
from cdw.domain.sql_presets import SqlPreset
from cdw.infrastructure.profile_lock import ProfileLock
from cdw.infrastructure.sql_presets import resolve_query


@dataclass(frozen=True)
class Rename:
    path: str
    old: str
    new: str
    table_id: str


class TableRenames:
    PREFIX = "pending_rename."

    def __init__(self, database):
        self.database = database

    @contextmanager
    def guard(self):
        """Keep file validation and the metadata write on the same side of a rename."""
        lock = ProfileLock(self.database.path.parent / ".runtime" / "rename.lock")
        lock.acquire()
        try:
            yield
        finally:
            lock.close()

    def recover(self, identity):
        try:
            with self.guard():
                self._recover(identity)
        except CdwError as exc:
            if exc.code != ErrorCode.PROFILE_BUSY:
                raise

    def _recover(self, identity, *, path=None):
        with self.database.connect() as db:
            rows = db.execute("SELECT key, definition FROM app_settings WHERE key GLOB ?",
                              (self.PREFIX + "*",)).fetchall()
        for key, raw in rows:
            change = Rename(**json.loads(raw))
            if path is not None and Path(change.path) != Path(path):
                continue
            try:
                # An unrelated table reusing either name must never inherit references.
                applied = identity(change.path, change.new) == change.table_id
                with self.database.connect() as db:
                    db.execute("BEGIN EXCLUSIVE")
                    if applied:
                        self._rewrite(db, change)
                    db.execute("DELETE FROM app_settings WHERE key=?", (key,))
            except CdwError:
                if path is not None:
                    raise
                # An offline database should not prevent the rest of CDW from starting.
                logging.getLogger(__name__).warning("Deferred table rename recovery for %s", key)

    @contextmanager
    def stage(self, path, previous, name, identity):
        change = Rename(str(Path(path).expanduser().resolve()), previous.name, name, previous.table_id or uuid4().hex)
        key = self.PREFIX + uuid4().hex
        with self.guard():
            self._recover(identity, path=change.path)
            # Reserve the writer and exclude readers before touching DuckDB.
            # Persist only the intent, never a second copy of command definitions.
            with self.database.connect() as db:
                db.execute("BEGIN EXCLUSIVE")
                db.execute("INSERT INTO app_settings VALUES (?, ?)", (key, json.dumps(asdict(change))))
            with self.database.connect() as db:
                db.execute("BEGIN EXCLUSIVE")
                self._rewrite(db, change)
                db.execute("DELETE FROM app_settings WHERE key=?", (key,))
                yield change.table_id

    @staticmethod
    def _rewrite(db, change):
        target = Path(change.path)
        name = change.new

        def matches(ref):
            return (ref and ref.get("path") and Path(ref["path"]).expanduser().resolve() == target
                    and ref.get("schema", "main") == "main" and ref.get("table") == change.old
                    and (not ref.get("table_id") or ref["table_id"] == change.table_id))

        for key, raw in db.execute("SELECT id, definition FROM workspace_tasks").fetchall():
            task = json.loads(raw)
            plan = task.get("plan")
            if not plan:
                continue
            refs = [r for r in (*plan["sources"], plan["destination"]) if matches(r)]
            if refs:
                for ref in refs:
                    ref.update(table=name, table_id=change.table_id)
                db.execute("UPDATE workspace_tasks SET definition=? WHERE id=?",
                           (json.dumps(task, ensure_ascii=False), key))
        for key, raw in db.execute("SELECT id, definition FROM sql_presets").fetchall():
            preset = SqlPreset.read(json.loads(raw))
            sources = tuple(replace(s, table=name, table_id=change.table_id)
                            if matches(asdict(s)) else s for s in preset.sources)
            _rewrite_sources(db, preset, sources)


def rename_preset_sources(db, identifier, old, new):
    """Follow default names by ID in the same transaction as a preset rename."""
    if old == new:
        return
    rows = db.execute("""
        SELECT definition FROM sql_presets p
        WHERE EXISTS (SELECT 1 FROM json_each(p.definition, '$.sources') s
                      WHERE json_extract(s.value, '$.preset_id')=?
                        AND json_extract(s.value, '$.table')=?)""", (identifier, old)).fetchall()
    for raw, in rows:
        preset = SqlPreset.read(json.loads(raw))
        sources = tuple(replace(s, table=new) if s.preset_id == identifier and s.table == old else s
                        for s in preset.sources)
        _rewrite_sources(db, preset, sources)


def _rewrite_sources(db, preset, sources):
    mapping = {a.parts: b.parts for a, b in zip(preset.sources, sources, strict=True) if a != b}
    if not mapping:
        return
    if len({s.parts for s in sources}) != len(sources):
        raise CdwError(ErrorCode.PRESET_CONFLICT, preset.name)
    _, sql = resolve_query(preset.sql, preset.sources, remap=mapping)
    updated = replace(preset, sql=sql, sources=sources)
    db.execute("UPDATE sql_presets SET definition=? WHERE id=?",
               (json.dumps(updated.to_dict(), ensure_ascii=False), preset.id))
