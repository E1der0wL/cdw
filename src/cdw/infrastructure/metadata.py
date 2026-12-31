from __future__ import annotations

from cdw.i18n import tr

import json
import sqlite3
from pathlib import Path
from contextlib import contextmanager, suppress
from cdw.infrastructure.definition_edits import check_removal, require_current, snapshot
from hashlib import sha256
from cdw.infrastructure.metadata_database import MetadataDatabase
from cdw.infrastructure.profile_lock import ProfileLock
from cdw.infrastructure.table_renames import TableRenames, rename_preset_sources
from cdw.infrastructure.history import HistoryRetention
from cdw.domain.contracts import CdwError, ErrorCode, MEMORY_STORAGE_KEY, Preset, RunRecord, RunState, StorageMode, StorageTarget
from cdw.domain.sql_names import source_table_name
from cdw.domain.sql_presets import SqlPreset
from cdw.domain.serialization import preset_from_dict, preset_to_dict
from cdw.domain.appearance import AppearanceSettings
from cdw.domain.workspace import WorkspaceSource
from cdw.infrastructure.environments import EnvironmentRepository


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
    # Another writer may have changed a different node since the application
    # validated the proposed query. Check just the reachable graph under lock.
    SQL_CYCLE = """
        WITH RECURSIVE dependencies(id) AS (
            SELECT json_extract(s.value, '$.preset_id')
            FROM json_each(?, '$.sources') s
            UNION
            SELECT json_extract(s.value, '$.preset_id')
            FROM dependencies d JOIN sql_presets p ON p.id=d.id
            JOIN json_each(p.definition, '$.sources') s
        )
        SELECT 1 FROM dependencies WHERE id=? LIMIT 1"""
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
    error_code=?,details=?,stderr=? WHERE id=? AND finished_at IS NULL"""
    RUN_FIELDS = "id,preset_id,preset_name,state,started_at,finished_at,row_count,elapsed_seconds,error_code,details,stderr,storage_key,table_name"
    HISTORY_SQL = f"SELECT {RUN_FIELDS} FROM runs ORDER BY started_at DESC LIMIT ?"
    PENDING_SQL = f"SELECT {RUN_FIELDS} FROM runs WHERE state IN (?, ?, ?)"
    LAST_SUCCESS_SQL = f"SELECT {RUN_FIELDS} FROM runs WHERE preset_id=? AND state=? ORDER BY started_at DESC LIMIT 1"

    def __init__(self, database: MetadataDatabase):
        self.database = database
        self.environments = EnvironmentRepository(database)
        self.renames = TableRenames(database)

    def save_preset(self, preset: Preset) -> Preset:
        definition = preset_to_dict(preset)
        raw = json.dumps(definition, ensure_ascii=False)
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self.environments.require(connection, definition)
            previous = require_current(connection, "presets", preset)
            if connection.execute("SELECT 1 FROM sql_presets WHERE id=? OR name=? OR table_name=?",
                                  (preset.id, preset.name, preset.table_name)).fetchone():
                raise CdwError(ErrorCode.PRESET_CONFLICT)
            try:
                connection.execute(MetadataRepository.UPSERT_PRESET_SQL, (
                    preset.id, preset.name, preset.storage.key, preset.table_name,
                    raw,
                ))
            except sqlite3.IntegrityError as exc:
                raise CdwError(ErrorCode.PRESET_CONFLICT) from exc
            if previous is not None:
                rename_preset_sources(connection, preset.id, json.loads(previous)["table_name"], preset.table_name)

        return snapshot(preset, raw)

    def sql_presets(self):
        with self.database.connect() as connection:
            return [snapshot(SqlPreset.read(json.loads(raw)), raw) for raw, in connection.execute(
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

    def preset_references(self, identifier):
        with self.database.connect() as connection:
            return self._preset_references(connection, identifier)

    @contextmanager
    def removing_preset(self, identifier, *, expected=None):
        """Hold the reference check and definition removal until any requested DROP succeeds."""
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            table = "sql_presets" if isinstance(expected, SqlPreset) else "presets"
            check_removal(connection, table, identifier, expected)
            refs = self._preset_references(connection, identifier)
            if refs:
                names = ", ".join(name for _, name in refs)
                raise CdwError(ErrorCode.PRESET_CONFLICT, tr("sqlpreset.required").format(name=names))
            if not connection.execute("DELETE FROM presets WHERE id=?", (identifier,)).rowcount:
                if not connection.execute("DELETE FROM sql_presets WHERE id=?", (identifier,)).rowcount:
                    raise CdwError(ErrorCode.NOT_FOUND, identifier)
            yield

    def save_sql_preset(self, preset):
        raw = json.dumps(preset.to_dict(), ensure_ascii=False)
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            previous = require_current(connection, "sql_presets", preset)
            self.database.require_sources(connection, preset.sources, allow_sql=True)
            if preset.sources and connection.execute(self.SQL_CYCLE, (raw, preset.id)).fetchone():
                raise CdwError(ErrorCode.INVALID_PRESET, tr("sqlpreset.cycle").format(name=preset.name))
            if connection.execute("SELECT 1 FROM presets WHERE id=? OR name=? COLLATE NOCASE OR table_name=?",
                                  (preset.id, preset.name, preset.table_name)).fetchone():
                raise CdwError(ErrorCode.PRESET_CONFLICT)
            try:
                connection.execute("""INSERT INTO sql_presets VALUES (?,?,?,?)
                    ON CONFLICT(id) DO UPDATE SET name=excluded.name, table_name=excluded.table_name,
                    definition=excluded.definition""", (preset.id, preset.name, preset.table_name, raw))
            except sqlite3.IntegrityError as exc:
                raise CdwError(ErrorCode.PRESET_CONFLICT) from exc
            if previous is not None:
                rename_preset_sources(connection, preset.id, json.loads(previous)["table_name"], preset.table_name)

        return snapshot(preset, raw)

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
            return [snapshot(preset_from_dict(json.loads(raw)), raw)
                    for raw, in connection.execute(MetadataRepository.PRESET_LIST_SQL)]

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
        return snapshot(preset_from_dict(json.loads(row[0])), row[0])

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
                # The bound command contains one-off arguments. History needs no replay payload.
                "{}",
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
            HistoryRetention.trim(connection, "runs")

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
                    # The owner may have finished and retention may already have removed the entry.
                    current = self.run_details(candidate.id)
                    if current.finished_at is None:
                        pending.append(current)
            except CdwError as exc:
                if exc.code not in (ErrorCode.PROFILE_BUSY, ErrorCode.NOT_FOUND):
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
