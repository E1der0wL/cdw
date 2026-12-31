"""One thread owns each DuckDB engine and all its attached catalogs."""

from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
import threading

import duckdb

from cdw.domain.contracts import CdwError, ErrorCode, Preset, SOURCE_SCHEMA, StorageMode, StorageTarget, TableInfo
from cdw.domain.sql_names import FILE_CATALOG_PREFIX, MEMORY_CATALOG, catalog_name, display_qualified, quote_identifier
from cdw.domain.workspace import WorkspaceSource, WorkspaceTable
from cdw.i18n import tr
from cdw.infrastructure.schema_comments import catalog_id

INTERNAL_SCHEMA = "cdw_internal"
COMMIT_TABLE = "cdw_internal.commits"
MAIN_SCHEMA = "main"
RESULT_SCHEMA = "cdw_results"
MEMORY_TARGET = StorageTarget(StorageMode.MEMORY, None)


@contextmanager
def transaction(db):
    db.execute("BEGIN TRANSACTION")
    try:
        yield
        db.execute("COMMIT")
    except BaseException:
        db.execute("ROLLBACK")
        raise


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def quote_literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def qualified(*parts: str) -> str:
    return ".".join(quote_identifier(part) for part in parts)


class DuckDBSession:
    INITIALIZE_STATEMENTS = (
        f'CREATE SCHEMA IF NOT EXISTS "{SOURCE_SCHEMA}"',
        f'CREATE SCHEMA IF NOT EXISTS "{INTERNAL_SCHEMA}"',
        f"CREATE TABLE IF NOT EXISTS {COMMIT_TABLE} (run_id VARCHAR PRIMARY KEY, inserted_rows BIGINT, total_rows BIGINT)",
    )
    THREAD_ERROR_MESSAGE = tr('database.thread_error')
    READ_DATABASE_MISSING_MESSAGE = tr('infrastructure.duckdb_store.read_database_missing_message')
    CONNECTION_OPTIONS = {"autoinstall_known_extensions": "false", "autoload_known_extensions": "false"}
    CATALOG_PREFIX = FILE_CATALOG_PREFIX
    READ_ONLY_MESSAGE = tr('infrastructure.duckdb_store.read_only_message')

    def __init__(self) -> None:
        self._engine: duckdb.DuckDBPyConnection | None = None
        self._catalogs: dict[str, str] = {":memory:": MEMORY_CATALOG}
        self._readonly: set[str] = set()
        self._linked: dict[str, str] = {}
        self._updates: dict[tuple[str, str, str], str] = {}
        self._owner: int | None = None

    def check_thread(self) -> None:
        owner = threading.get_ident()
        if self._owner is None:
            self._owner = owner
        if self._owner != owner:
            raise RuntimeError(self.THREAD_ERROR_MESSAGE)

    def connection(self, target: StorageTarget, *, create: bool = True) -> duckdb.DuckDBPyConnection:
        self.check_thread()
        opening = self._engine is None
        if opening:
            self._engine = duckdb.connect(":memory:", config=self.CONNECTION_OPTIONS)
            for statement in self.INITIALIZE_STATEMENTS:
                self._engine.execute(statement)
            self._engine.execute(f"CREATE SCHEMA {quote_identifier(RESULT_SCHEMA)}")
        connection = self._engine
        if target.key not in self._catalogs:
            path = Path(target.key)
            if not create and not path.is_file():
                raise CdwError(ErrorCode.NOT_FOUND, self.READ_DATABASE_MISSING_MESSAGE)
            if create:
                path.parent.mkdir(parents=True, exist_ok=True)
            catalog = catalog_name(target.key)
            attach = f"ATTACH {quote_literal(target.key)} AS {quote_identifier(catalog)}"
            try:
                connection.execute(attach)
            except duckdb.Error:
                if create:
                    raise
                connection.execute(attach + " (READ_ONLY)")
                self._readonly.add(target.key)
            self._catalogs[target.key] = catalog
        connection.execute(f"USE {quote_identifier(self._catalogs[target.key])}")
        if create and not (opening and target == MEMORY_TARGET):
            if target.key in self._readonly:
                raise CdwError(ErrorCode.STORAGE_FAILED, self.READ_ONLY_MESSAGE)
            for statement in self.INITIALIZE_STATEMENTS:
                connection.execute(statement)
        return connection

    def tables(self, target: StorageTarget) -> list[TableInfo]:
        try:
            connection = self.connection(target, create=False)
            return WorkspaceCatalog.source_tables(connection)
        except duckdb.Error as exc:
            raise CdwError(ErrorCode.QUERY_FAILED, str(exc)) from exc

    def _connect_known(self, presets: list[WorkspaceSource | Preset]) -> None:
        self.connection(MEMORY_TARGET, create=False)
        for target in dict.fromkeys(preset.storage for preset in presets):
            if target.mode is StorageMode.FILE and target.key not in self._catalogs:
                try:
                    self.connection(target, create=False)
                except (CdwError, duckdb.Error):
                    # A stale/inaccessible registered file must not hide other tables.
                    continue

    def workspace_tables(self, sources: list[WorkspaceSource]) -> list[WorkspaceTable]:
        self._connect_known(sources)
        return WorkspaceCatalog(self._catalogs, self._updates).tables(self.engine, sources)

    def workspace_catalog(self, table: WorkspaceTable) -> str:
        self.check_thread()
        catalog = self._catalogs.get(table.storage_key)
        if not catalog:
            raise CdwError(ErrorCode.NOT_FOUND, table.name)
        return catalog

    def has_catalog(self, target: StorageTarget | None) -> bool:
        return target is None or target.key in self._catalogs

    def workspace_connection(self, target: StorageTarget | None,
                             sources: list[WorkspaceSource | Preset]) -> duckdb.DuckDBPyConnection:
        self._connect_known(sources)
        # Missing selected files must not block queries on other catalogs.
        context = target if target and self.has_catalog(target) else MEMORY_TARGET
        return self.connection(context, create=False)

    @property
    def engine(self) -> duckdb.DuckDBPyConnection:
        self.check_thread()
        if self._engine is None:
            raise RuntimeError(self.THREAD_ERROR_MESSAGE)
        return self._engine

    def file_paths(self) -> tuple[str, ...]:
        return tuple(key for key in self._catalogs if key != MEMORY_TARGET.key)

    def attach_database(self, path, protected):
        """Open an existing user file without initializing CDW schemas in it."""
        self.check_thread()
        try:
            target = StorageTarget(StorageMode.FILE, str(Path(path).expanduser()))
            file = Path(target.key)
            if not file.is_file():
                raise CdwError(ErrorCode.NOT_FOUND, self.READ_DATABASE_MISSING_MESSAGE)
            if protected and Path(protected).exists() and file.samefile(protected):
                raise CdwError(ErrorCode.INVALID_PRESET, tr("dbfile.protected"))
            for key in self.file_paths():
                if file == Path(key) or (Path(key).is_file() and file.samefile(key)):
                    if key not in self._linked:
                        raise CdwError(ErrorCode.STORAGE_FAILED, tr("dbfile.in_use"))
                    return key, key in self._readonly
            self.connection(target, create=False)
            self._linked[target.key] = self._catalogs[target.key]
            return target.key, target.key in self._readonly
        except (duckdb.Error, OSError, TypeError, ValueError, RuntimeError) as exc:
            raise CdwError(ErrorCode.STORAGE_FAILED, str(exc)) from exc

    def linked_file(self, catalog):
        return next((path for path, alias in self._linked.items() if alias == catalog), "")

    def linked_catalog(self, path):
        return self._linked.get(str(path))

    def linked_tables(self, path) -> list[WorkspaceTable]:
        self.check_thread()
        catalog = self.linked_catalog(path)
        if not catalog:
            raise CdwError(ErrorCode.NOT_FOUND, str(path))
        if not Path(path).is_file():
            raise CdwError(ErrorCode.NOT_FOUND, self.READ_DATABASE_MISSING_MESSAGE)
        workspace = WorkspaceCatalog({str(path): catalog}, self._updates)
        return workspace.tables(self.engine, (), catalog=catalog)

    def is_read_only(self, path):
        return path in self._readonly

    def detach_database(self, path):
        self.check_thread()
        path = str(path)
        if path not in self._linked:
            path = str(Path(path).expanduser().resolve())
        if path not in self._linked:
            raise CdwError(ErrorCode.NOT_FOUND, str(path))
        catalog = self._linked[path]
        try:
            db = self.connection(MEMORY_TARGET, create=False)
            db.execute(f"DETACH {quote_identifier(catalog)}")
        except duckdb.Error as exc:
            raise CdwError(ErrorCode.STORAGE_FAILED, str(exc)) from exc
        del self._linked[path]
        del self._catalogs[path]
        self._readonly.discard(path)
        self._updates = {key: value for key, value in self._updates.items() if key[0] != catalog}
        return path

    def record_change(self, catalog, schema, name, *, dropped=False):
        key = (catalog, schema, name)
        if dropped:
            self._updates.pop(key, None)
        else:
            self._updates[key] = utc_now()

    def mark_updated(self, target: StorageTarget, schema: str, table: str) -> str:
        timestamp = utc_now()
        self._updates[(self._catalogs[target.key], schema, table)] = timestamp
        return timestamp

    def interrupt(self, cancel: threading.Event | None = None) -> None:
        # DuckDB's interrupt API may be invoked from another thread.
        if self._engine is not None:
            self._engine.interrupt()

    def close(self) -> None:
        if self._engine is not None:
            self.check_thread()
            self._engine.close()
            self._engine = None
        self._catalogs = {":memory:": MEMORY_CATALOG}
        self._updates.clear()
        self._linked.clear()
        self._readonly.clear()
        self._owner = None


class WorkspaceCatalog:
    """Read ordered column metadata in one round trip, without opening each table."""

    COLUMNS_SQL = """
        SELECT c.table_catalog, c.table_schema, c.table_name, c.column_name, c.data_type, t.comment
        FROM (SELECT * FROM information_schema.columns WHERE {condition}) c
        LEFT JOIN (
            SELECT database_name, schema_name, table_name, 1 AS first_column, comment
            FROM duckdb_tables() WHERE schema_name='main' AND comment IS NOT NULL
        ) t ON c.ordinal_position=t.first_column AND c.table_catalog=t.database_name
            AND c.table_schema=t.schema_name AND c.table_name=t.table_name
        ORDER BY c.table_catalog, c.table_schema, c.table_name, c.ordinal_position"""

    def __init__(self, catalogs, updates):
        self._keys = {catalog: key for key, catalog in catalogs.items()}
        self._updates = updates

    @classmethod
    def _columns(cls, connection, condition, parameters):
        columns = {}
        identities = {}
        for catalog, schema, name, column, dtype, comment in connection.execute(
                cls.COLUMNS_SQL.format(condition=condition), parameters).fetchall():
            key = catalog, schema, name
            columns.setdefault(key, []).append((column, dtype))
            if comment:
                identities[key] = catalog_id(comment)
        return columns, identities

    @classmethod
    def source_tables(cls, connection):
        columns, _ = cls._columns(connection, "table_catalog=current_database() AND table_schema=?", [SOURCE_SCHEMA])
        return [TableInfo(f"{SOURCE_SCHEMA}.{name}", tuple(items)) for (_, _, name), items in columns.items()]

    def tables(self, connection, sources, *, catalog=None):
        condition = "table_schema NOT IN (?, ?) AND table_catalog != 'temp'"
        parameters = [INTERNAL_SCHEMA, RESULT_SCHEMA]
        if catalog is not None:
            condition += " AND table_catalog = ?"
            parameters.append(catalog)
        columns, identities = self._columns(connection, condition, parameters)
        # Only a successful collection links a session-local table to a preset.
        # A retained table can share its name with an unrelated new definition.
        lookup = {(s.storage.key, SOURCE_SCHEMA, s.table_name): s for s in sources
                  if s.storage.mode == StorageMode.FILE}
        modified = {}
        for catalog, key in self._keys.items():
            if catalog != MEMORY_CATALOG:
                try:
                    modified[key] = datetime.fromtimestamp(Path(key).stat().st_mtime, timezone.utc).isoformat()
                except OSError:
                    continue
        result = []
        for (catalog, schema, name), fields in columns.items():
            identity = identities.get((catalog, schema, name), "")
            if identity is None:
                continue
            key = self._keys.get(catalog)
            memory = catalog == MEMORY_CATALOG
            if not memory and key not in modified:
                continue
            source = lookup.get((key, schema, name))
            updated = (self._updates.get((catalog, schema, name)) or
                       (source.updated_at if source else None) or modified.get(key))
            sql_name = display_qualified(catalog, schema, name)
            result.append(WorkspaceTable(sql_name, StorageMode.MEMORY if memory else StorageMode.FILE,
                                         updated, tuple(fields), key, name, source.id if source else None, schema,
                                         identity))
        return result
