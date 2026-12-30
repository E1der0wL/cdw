from __future__ import annotations

from cdw.i18n import tr

import json
import sqlite3
from pathlib import Path
from contextlib import contextmanager, suppress
from dataclasses import asdict, replace
from hashlib import sha256
from cdw.infrastructure.metadata_database import MetadataDatabase
from cdw.infrastructure.profile_lock import ProfileLock

from cdw.domain.contracts import CdwError, ErrorCode, MEMORY_STORAGE_KEY, Preset, RunRecord, RunState, StorageMode, StorageTarget
from cdw.domain.sql_names import source_table_name
from cdw.domain.sql_presets import SqlPreset
from cdw.domain.serialization import preset_from_dict, preset_to_dict
from cdw.domain.appearance import AppearanceSettings
from cdw.domain.workspace import WorkspaceSource


class MetadataRepository:

    APPEARANCE_KEY = "appearance"
    GET_SETTING_SQL = "SELECT definition FROM app_settings WHERE key=?"
    SAVE_SETTING_SQL = "INSERT INTO app_settings VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET definition=excluded.definition"
    INVALID_APPEARANCE_MESSAGE = tr('infrastructure.metadata.invalid_appearance_message')
    UPSERT_PRESET_SQL = """INSERT INTO presets VALUES (?, ?, ?, ?, ?)
    ON CONFLICT(id) DO UPDATE SET name=excluded.name, storage_key=excluded.storage_key,
    table_name=excluded.table_name, definition=excluded.definition"""
    PRESET_LIST_SQL = "SELECT definition FROM presets ORDER BY name COLLATE NOCASE"
    PRESET_GET_SQL = "SELECT definition FROM presets WHERE id=?"
    SOURCES_SQL = "SELECT id, storage_key, table_name, NULL FROM presets ORDER BY name COLLATE NOCASE"
    CATALOG_SQL = """SELECT p.id, p.storage_key, p.table_name, (
        SELECT finished_at FROM runs WHERE preset_id=p.id AND state=?
        ORDER BY started_at DESC, rowid ASC LIMIT 1
    ) FROM presets AS p ORDER BY p.name COLLATE NOCASE"""
    INSERT_RUN_SQL = """INSERT INTO runs
    (id,preset_id,preset_name,state,started_at,storage_key,table_name,preset_snapshot)
    VALUES (?,?,?,?,?,?,?,?)"""
    UPDATE_STAGE_SQL = "UPDATE runs SET state=? WHERE id=?"
    FINISH_RUN_SQL = """UPDATE runs SET state=?,finished_at=?,row_count=?,elapsed_seconds=?,
    error_code=?,details=?,stderr=? WHERE id=?"""
    RUN_FIELDS = "id,preset_id,preset_name,state,started_at,finished_at,row_count,elapsed_seconds,error_code,details,stderr,storage_key,table_name"
    HISTORY_SQL = f"SELECT {RUN_FIELDS} FROM runs ORDER BY started_at DESC LIMIT ?"
    PENDING_SQL = f"SELECT {RUN_FIELDS} FROM runs WHERE state IN (?, ?, ?)"
    LAST_SUCCESS_SQL = f"SELECT {RUN_FIELDS} FROM runs WHERE preset_id=? AND state=? ORDER BY started_at DESC LIMIT 1"

    def __init__(self, database: MetadataDatabase):
        self.database = database

    def save_preset(self, preset: Preset) -> None:
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if connection.execute("SELECT 1 FROM sql_presets WHERE id=? OR name=? OR table_name=?",
                                  (preset.id, preset.name, preset.table_name)).fetchone():
                raise CdwError(ErrorCode.PRESET_CONFLICT)
            try:
                connection.execute(MetadataRepository.UPSERT_PRESET_SQL, (
                    preset.id, preset.name, preset.storage.key, preset.table_name,
                    json.dumps(preset_to_dict(preset), ensure_ascii=False),
                ))
            except sqlite3.IntegrityError as exc:
                raise CdwError(ErrorCode.PRESET_CONFLICT) from exc

    def sql_presets(self):
        with self.database.connect() as connection:
            return [SqlPreset.read(json.loads(r[0])) for r in connection.execute(
                "SELECT definition FROM sql_presets ORDER BY name")]

    @staticmethod
    def _preset_references(connection, identifier):
        rows = connection.execute("""
            SELECT 'task', t.name FROM workspace_tasks t
            WHERE EXISTS (SELECT 1 FROM json_each(t.definition, '$.plan.sources') s
                          WHERE json_extract(s.value, '$.preset_id')=?)
            UNION ALL
            SELECT 'sql', p.name FROM sql_presets p
            WHERE EXISTS (SELECT 1 FROM json_each(p.definition, '$.sources') s
                          WHERE json_extract(s.value, '$.preset_id')=?)
            ORDER BY 2 COLLATE NOCASE""", (identifier, identifier))
        return tuple((kind, name) for kind, name in rows)

    def table_references(self, path, table):
        """Find file sources and collection destinations for the rename confirmation."""
        with self.database.connect() as connection:
            rows = connection.execute("""
                WITH refs(kind, name, source) AS (
                    SELECT 'task', t.name, s.value FROM workspace_tasks t, json_each(t.definition, '$.plan.sources') s
                    UNION ALL
                    SELECT 'task', t.name, json_extract(t.definition, '$.plan.destination') FROM workspace_tasks t
                    UNION ALL
                    SELECT 'sql', p.name, s.value FROM sql_presets p, json_each(p.definition, '$.sources') s
                )
                SELECT DISTINCT kind, name, json_extract(source, '$.path') FROM refs
                WHERE json_extract(source, '$.table') = ? COLLATE NOCASE
                  AND coalesce(json_extract(source, '$.schema'), 'main') = 'main' COLLATE NOCASE
                ORDER BY name COLLATE NOCASE""", (table,))
            target = Path(path).resolve()
            return tuple(dict.fromkeys((kind, name) for kind, name, file in rows
                                       if file and Path(file).resolve() == target))

    @contextmanager
    def renaming_table(self, path, previous, name):
        """Stage saved references under one write lock. Roll back if DuckDB rejects ALTER."""
        from cdw.infrastructure.sql_presets import resolve_query

        def matches(ref):
            return (ref and ref.get("path") and Path(ref["path"]).resolve() == target
                    and ref.get("schema", "main") == "main" and ref.get("table") == previous.name
                    and (not ref.get("table_id") or ref["table_id"] == previous.table_id))

        target = Path(path).resolve()
        with self.database.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            for key, raw in db.execute("SELECT id, definition FROM workspace_tasks").fetchall():
                task = json.loads(raw)
                plan = task.get("plan")
                if not plan:
                    continue
                refs = [r for r in (*plan["sources"], plan["destination"]) if matches(r)]
                if refs:
                    for ref in refs:
                        ref.update(table=name, table_id=previous.table_id)
                    db.execute("UPDATE workspace_tasks SET definition=? WHERE id=?",
                               (json.dumps(task, ensure_ascii=False), key))
            for key, raw in db.execute("SELECT id, definition FROM sql_presets").fetchall():
                preset = SqlPreset.read(json.loads(raw))
                sources = tuple(replace(s, table=name, table_id=previous.table_id)
                                if matches(asdict(s)) else s for s in preset.sources)
                mapping = {a.parts: b.parts for a, b in zip(preset.sources, sources) if a != b}
                if mapping:
                    _, sql = resolve_query(preset.sql, preset.sources, remap=mapping)
                    updated = replace(preset, sql=sql, sources=sources)
                    db.execute("UPDATE sql_presets SET definition=? WHERE id=?",
                               (json.dumps(asdict(updated), ensure_ascii=False), key))
            yield

    def preset_references(self, identifier):
        with self.database.connect() as connection:
            return self._preset_references(connection, identifier)

    @contextmanager
    def removing_preset(self, identifier):
        """Hold the reference check and definition removal until any requested DROP succeeds."""
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            refs = self._preset_references(connection, identifier)
            if refs:
                names = ", ".join(name for _, name in refs)
                raise CdwError(ErrorCode.PRESET_CONFLICT, tr("sqlpreset.required").format(name=names))
            if not connection.execute("DELETE FROM presets WHERE id=?", (identifier,)).rowcount:
                if not connection.execute("DELETE FROM sql_presets WHERE id=?", (identifier,)).rowcount:
                    raise CdwError(ErrorCode.NOT_FOUND, identifier)
            yield

    def save_sql_preset(self, preset):
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self.database.require_sources(connection, preset.sources, allow_sql=True)
            if connection.execute("SELECT 1 FROM presets WHERE id=? OR name=? COLLATE NOCASE OR table_name=?",
                                  (preset.id, preset.name, preset.table_name)).fetchone():
                raise CdwError(ErrorCode.PRESET_CONFLICT)
            try:
                connection.execute("""INSERT INTO sql_presets VALUES (?,?,?,?)
                    ON CONFLICT(id) DO UPDATE SET name=excluded.name, table_name=excluded.table_name,
                    definition=excluded.definition""", (preset.id, preset.name, preset.table_name,
                                                         json.dumps(asdict(preset), ensure_ascii=False)))
            except sqlite3.IntegrityError as exc:
                raise CdwError(ErrorCode.PRESET_CONFLICT) from exc

    def load_appearance(self) -> AppearanceSettings:
        with self.database.connect() as connection:
            row = connection.execute(MetadataRepository.GET_SETTING_SQL, (MetadataRepository.APPEARANCE_KEY,)).fetchone()
        if row is None:
            return AppearanceSettings()
        try:
            return AppearanceSettings.from_dict(json.loads(row[0]))
        except (ValueError, TypeError, KeyError) as exc:
            raise CdwError(ErrorCode.STORAGE_FAILED, MetadataRepository.INVALID_APPEARANCE_MESSAGE) from exc

    def save_appearance(self, settings: AppearanceSettings) -> None:
        with self.database.connect() as connection:
            connection.execute(MetadataRepository.SAVE_SETTING_SQL, (MetadataRepository.APPEARANCE_KEY, json.dumps(settings.to_dict(), ensure_ascii=False)))

    def list_presets(self) -> list[Preset]:
        with self.database.connect() as connection:
            return [preset_from_dict(json.loads(row[0])) for row in connection.execute(MetadataRepository.PRESET_LIST_SQL)]

    def preset_choices(self):
        with self.database.connect() as connection:
            rows = connection.execute("SELECT id,name,storage_key,table_name FROM presets ORDER BY name COLLATE NOCASE")
            return [(identifier, name, StorageMode.MEMORY if key == MEMORY_STORAGE_KEY else StorageMode.FILE,
                     source_table_name(table, key)) for identifier, name, key, table in rows]

    def home_summary(self, limit):
        with self.database.connect() as connection:
            count = connection.execute("SELECT (SELECT count(*) FROM presets) + (SELECT count(*) FROM sql_presets)").fetchone()[0]
            rows = connection.execute("""SELECT id,preset_name,state,started_at,row_count,elapsed_seconds,
                substr(details,1,512) AS details FROM runs ORDER BY started_at DESC LIMIT ?""", (limit,))
            return count, [dict(row) for row in rows]

    def run_details(self, run_id):
        with self.database.connect() as connection:
            row = connection.execute(f"SELECT {self.RUN_FIELDS} FROM runs WHERE id=?", (run_id,)).fetchone()
        if row is None:
            raise CdwError(ErrorCode.NOT_FOUND, run_id)
        return self._run(row)

    def workspace_sources(self, *, include_updates=False) -> list[WorkspaceSource]:
        sql, parameters = ((self.CATALOG_SQL, (RunState.SUCCEEDED.value,)) if include_updates
                           else (self.SOURCES_SQL, ()))
        targets = {MEMORY_STORAGE_KEY: StorageTarget(StorageMode.MEMORY, None)}
        sources = []
        with self.database.connect() as connection:
            locations = f"SELECT * FROM ({sql}) UNION ALL SELECT id, ?, table_name, NULL FROM sql_presets"
            for preset_id, key, table_name, updated_at in connection.execute(locations, (*parameters, MEMORY_STORAGE_KEY)):
                if key not in targets:
                    targets[key] = StorageTarget(StorageMode.FILE, key)
                sources.append(WorkspaceSource(preset_id, targets[key], table_name, updated_at))
        return sources

    def get_preset(self, preset_id: str) -> Preset:
        with self.database.connect() as connection:
            row = connection.execute(MetadataRepository.PRESET_GET_SQL, (preset_id,)).fetchone()
        if row is None:
            raise CdwError(ErrorCode.NOT_FOUND, preset_id)
        return preset_from_dict(json.loads(row[0]))

    @contextmanager
    def own_run(self, run_id):
        # A process crash releases the lock. Only the owning process may finish
        # a live collection while other applications reconcile old runs.
        name = sha256(run_id.encode()).hexdigest()[:24] + ".lock"
        lock = ProfileLock(self.database.path.parent / ".runtime" / "runs" / name)
        lock.acquire()
        try:
            yield
        finally:
            lock.close()
            with suppress(OSError):
                lock.path.unlink(missing_ok=True)

    def start_run(self, run_id: str, preset: Preset, timestamp: str) -> None:
        with self.database.connect() as connection:
            connection.execute(MetadataRepository.INSERT_RUN_SQL, (
                run_id, preset.id, preset.name, RunState.RUNNING.value, timestamp,
                preset.storage.key, preset.table_name,
                json.dumps(preset_to_dict(preset, include_environment=False), ensure_ascii=False),
            ))

    def set_stage(self, run_id: str, state: RunState) -> None:
        with self.database.connect() as connection:
            connection.execute(MetadataRepository.UPDATE_STAGE_SQL, (state.value, run_id))

    def finish_run(self, run_id: str, state: RunState, timestamp: str, *, rows: int | None,
                   elapsed: float | None, error_code: str | None = None,
                   details: str = "", stderr: str = "") -> None:
        with self.database.connect() as connection:
            connection.execute(MetadataRepository.FINISH_RUN_SQL, (
                state.value, timestamp, rows, elapsed, error_code, details, stderr, run_id,
            ))

    def list_runs(self, limit: int) -> list[RunRecord]:
        with self.database.connect() as connection:
            return [self._run(row) for row in connection.execute(MetadataRepository.HISTORY_SQL, (limit,))]

    def pending_runs(self) -> list[RunRecord]:
        with self.database.connect() as connection:
            candidates = [self._run(row) for row in connection.execute(MetadataRepository.PENDING_SQL, (
                RunState.RUNNING.value, RunState.PARSING.value, RunState.SAVING.value,
            ))]
        pending = []
        for candidate in candidates:
            try:
                with self.own_run(candidate.id):
                    # The owner might have finished since the initial read.
                    current = self.run_details(candidate.id)
                    if current.finished_at is None:
                        pending.append(current)
            except CdwError as exc:
                if exc.code is not ErrorCode.PROFILE_BUSY:
                    raise
        return pending

    def last_success(self, preset_id: str) -> RunRecord | None:
        with self.database.connect() as connection:
            row = connection.execute(MetadataRepository.LAST_SUCCESS_SQL, (preset_id, RunState.SUCCEEDED.value)).fetchone()
        return self._run(row) if row else None

    @staticmethod
    def _run(row: sqlite3.Row) -> RunRecord:
        fields = dict(row)
        fields["state"] = RunState(fields["state"])
        return RunRecord(**fields)
