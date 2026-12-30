"""SQLite connection policy and the complete metadata schema."""

from cdw.i18n import tr
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from cdw.config import AppConfig
from cdw.domain.contracts import CdwError, ErrorCode


class MetadataDatabase:
    SQL_PRESETS = """CREATE TABLE IF NOT EXISTS sql_presets (
        id TEXT PRIMARY KEY, name TEXT NOT NULL COLLATE NOCASE UNIQUE,
        table_name TEXT NOT NULL UNIQUE, definition TEXT NOT NULL
    )"""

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
    RUN_INDEX_SQL = "CREATE INDEX IF NOT EXISTS runs_by_preset ON runs(preset_id, state, started_at DESC)"
    TIMEOUT_SECONDS = 10
    SCHEMA_VERSION = AppConfig.METADATA_SCHEMA_VERSION
    VERSION_SQL = "PRAGMA user_version"
    HAS_SCHEMA_SQL = "SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE name NOT LIKE 'sqlite_%')"

    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as connection:
            # A desktop and a scheduler can open a profile together.
            connection.execute("BEGIN IMMEDIATE")
            version = connection.execute(self.VERSION_SQL).fetchone()[0]
            if version == self.SCHEMA_VERSION:
                connection.execute(self.SQL_PRESETS)
                return
            if version != 0 or connection.execute(self.HAS_SCHEMA_SQL).fetchone()[0]:
                details = tr("metadata.format_details").format(
                    path=path, found=version, required=self.SCHEMA_VERSION)
                raise CdwError(ErrorCode.METADATA_FORMAT, details)
            # executescript would implicitly release the initialization lock.
            for script in (self.SCHEMA_SQL, self.CREATE_TABLE_SQL, self.SCHEDULE_SCHEMA_SQL, self.SQL_PRESETS):
                for statement in script.split(";"):
                    if statement.strip():
                        connection.execute(statement)
            connection.execute(self.RUN_INDEX_SQL)
            connection.execute(f"PRAGMA user_version={self.SCHEMA_VERSION}")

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

    @staticmethod
    def require_sources(connection, sources, *, allow_sql=False):
        """Recheck saved inputs under the same write lock as the consuming definition."""
        for key in {s.preset_id for s in sources if s.preset_id}:
            if connection.execute("SELECT 1 FROM presets WHERE id=?", (key,)).fetchone():
                continue
            if allow_sql and connection.execute("SELECT 1 FROM sql_presets WHERE id=?", (key,)).fetchone():
                continue
            raise CdwError(ErrorCode.NOT_FOUND, tr("preset.source_removed"))
