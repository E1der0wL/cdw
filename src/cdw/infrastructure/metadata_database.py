"""SQLite connection policy and the complete metadata schema."""

from cdw.i18n import tr
import json
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from cdw.domain.contracts import CdwError, ErrorCode, MEMORY_STORAGE_KEY
from cdw.domain.serialization import migrate_preset_document_v1, preset_from_dict
from cdw.domain.tasks import TaskDefinition, migrate_task_document_v1


class MetadataDatabase:

    SCHEMA_SQL = """
    CREATE TABLE IF NOT EXISTS presets (
        id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE, storage_key TEXT NOT NULL,
        table_name TEXT NOT NULL, definition TEXT NOT NULL,
        UNIQUE(storage_key, table_name)
    );
    CREATE TABLE IF NOT EXISTS runs (
        id TEXT PRIMARY KEY, preset_id TEXT NOT NULL, preset_name TEXT NOT NULL,
        state TEXT NOT NULL, started_at TEXT NOT NULL, finished_at TEXT,
        row_count INTEGER, elapsed_seconds REAL, error_code TEXT,
        details TEXT NOT NULL DEFAULT '', stderr TEXT NOT NULL DEFAULT '',
        storage_key TEXT NOT NULL, table_name TEXT NOT NULL, preset_snapshot TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS runs_started ON runs(started_at DESC);
    CREATE TABLE IF NOT EXISTS app_settings (key TEXT PRIMARY KEY, definition TEXT NOT NULL);
    """
    CREATE_TABLE_SQL = """CREATE TABLE IF NOT EXISTS workspace_tasks (
        id TEXT PRIMARY KEY, name TEXT NOT NULL COLLATE NOCASE UNIQUE, definition TEXT NOT NULL
    )"""

    SCHEDULE_SCHEMA_SQL = """
    CREATE TABLE IF NOT EXISTS workflows (
        id TEXT PRIMARY KEY, name TEXT NOT NULL COLLATE NOCASE UNIQUE, definition TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS schedules (
        id TEXT PRIMARY KEY, name TEXT NOT NULL COLLATE NOCASE UNIQUE, workflow_id TEXT NOT NULL,
        definition TEXT NOT NULL, next_run_at TEXT
    );
    CREATE INDEX IF NOT EXISTS schedules_due ON schedules(next_run_at);
    CREATE TABLE IF NOT EXISTS workflow_runs (
        id TEXT PRIMARY KEY, workflow_id TEXT NOT NULL, workflow_name TEXT NOT NULL,
        schedule_id TEXT, scheduled_at TEXT NOT NULL, started_at TEXT, finished_at TEXT,
        state TEXT NOT NULL, collection_run_id TEXT, details TEXT NOT NULL DEFAULT '',
        stdout TEXT NOT NULL DEFAULT '', stderr TEXT NOT NULL DEFAULT ''
    );
    CREATE INDEX IF NOT EXISTS workflow_runs_time ON workflow_runs(scheduled_at DESC);
    CREATE INDEX IF NOT EXISTS workflow_runs_schedule ON workflow_runs(schedule_id, scheduled_at DESC);
    """
    # An additive index also works with existing v3 databases.
    RUN_INDEX_SQL = "CREATE INDEX IF NOT EXISTS runs_by_preset ON runs(preset_id, state, started_at DESC)"
    TIMEOUT_SECONDS = 10
    SCHEMA_VERSION = 3
    VERSION_SQL = "PRAGMA user_version"
    HAS_SCHEMA_SQL = "SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE name NOT LIKE 'sqlite_%')"
    PRESETS_FOR_MIGRATION_SQL = "SELECT id, definition FROM presets"
    TASKS_FOR_MIGRATION_SQL = "SELECT id, definition FROM workspace_tasks"
    UPDATE_PRESET_DEFINITION_SQL = "UPDATE presets SET definition=? WHERE id=?"
    UPDATE_TASK_DEFINITION_SQL = "UPDATE workspace_tasks SET definition=? WHERE id=?"

    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as connection:
            # A desktop and a scheduler can open an empty or old profile together.
            connection.execute("BEGIN IMMEDIATE")
            version = connection.execute(self.VERSION_SQL).fetchone()[0]
            if version == self.SCHEMA_VERSION:
                connection.execute(self.RUN_INDEX_SQL)
                self._memory_presets(connection)
                return
            if version not in (0, 2) or (version == 0 and connection.execute(self.HAS_SCHEMA_SQL).fetchone()[0]):
                raise CdwError(ErrorCode.STORAGE_FAILED, tr('infrastructure.metadata_database.metadatadatabase.init'))
            # executescript would implicitly commit the lock before migration.
            for script in (self.SCHEMA_SQL, self.CREATE_TABLE_SQL, self.SCHEDULE_SCHEMA_SQL):
                for statement in script.split(";"):
                    if statement.strip():
                        connection.execute(statement)
            connection.execute(self.RUN_INDEX_SQL)
            if version == 2:
                self._migrate_definitions(connection, dict(os.environ))
                self._memory_presets(connection)
            connection.execute(f"PRAGMA user_version={self.SCHEMA_VERSION}")

    @staticmethod
    def _memory_presets(connection):
        # Prior files and run records are never modified. Retain existing memory
        # names and disambiguate file presets that used the same table name.
        if not connection.execute("SELECT 1 FROM presets WHERE storage_key<>? LIMIT 1", (MEMORY_STORAGE_KEY,)).fetchone():
            return
        if not connection.in_transaction:
            connection.execute("BEGIN IMMEDIATE")
        rows = connection.execute("SELECT id, table_name, definition FROM presets WHERE storage_key<>? ORDER BY rowid",
                                  (MEMORY_STORAGE_KEY,)).fetchall()
        names = {r[0] for r in connection.execute("SELECT table_name FROM presets WHERE storage_key=?", (MEMORY_STORAGE_KEY,))}
        for key, original, raw in rows:
            name, index = original, 1
            while name in names:
                index += 1
                suffix = f"_{index}"
                name = original[:63 - len(suffix)] + suffix
            names.add(name)
            document = json.loads(raw)
            document.pop("storage", None)
            document.pop("execution", None)
            document["table_name"] = name
            preset_from_dict(document)
            connection.execute("UPDATE presets SET storage_key=?, table_name=?, definition=? WHERE id=?",
                               (MEMORY_STORAGE_KEY, name, json.dumps(document, ensure_ascii=False), key))

    def _migrate_definitions(self, connection, environment):
        try:
            for row in connection.execute(self.PRESETS_FOR_MIGRATION_SQL).fetchall():
                document = json.loads(row["definition"])
                if not isinstance(document, dict):
                    raise ValueError(tr("server.migration_failed"))
                if document.get("version") == 1:
                    document = migrate_preset_document_v1(document, environment)
                preset_from_dict(document)
                connection.execute(self.UPDATE_PRESET_DEFINITION_SQL, (json.dumps(document, ensure_ascii=False), row["id"]))
            for row in connection.execute(self.TASKS_FOR_MIGRATION_SQL).fetchall():
                document = json.loads(row["definition"])
                if not isinstance(document, dict):
                    raise ValueError(tr("server.migration_failed"))
                if document.get("version") == 1:
                    document = migrate_task_document_v1(document, environment)
                TaskDefinition.from_dict(document)
                connection.execute(self.UPDATE_TASK_DEFINITION_SQL, (json.dumps(document, ensure_ascii=False), row["id"]))
        except (CdwError, ValueError, TypeError, KeyError) as error:
            raise CdwError(ErrorCode.STORAGE_FAILED, tr("server.migration_failed").format(details=str(error))) from error

    @contextmanager
    def connect(self):
        connection = None
        try:
            connection = sqlite3.connect(self.path, timeout=self.TIMEOUT_SECONDS)
            connection.row_factory = sqlite3.Row
            with connection:
                yield connection
        except sqlite3.Error as exc:
            raise CdwError(ErrorCode.STORAGE_FAILED, str(exc)) from exc
        finally:
            if connection is not None:
                connection.close()
