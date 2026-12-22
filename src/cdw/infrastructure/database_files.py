"""Short-lived DuckDB attachments for table-level saves and task inputs."""

from contextlib import contextmanager
from pathlib import Path
import time
from uuid import uuid4

import duckdb

from cdw.domain.contracts import CdwError, ErrorCode, TABLE_NAME_PATTERN, WriteMode
from cdw.i18n import tr
from cdw.infrastructure.duckdb_queries import fetch_result
from cdw.infrastructure.duckdb_session import (
    INTERNAL_SCHEMA, MAIN_SCHEMA, MEMORY_TARGET, RESULT_SCHEMA, qualified, quote_identifier, quote_literal,
)


class DatabaseFiles:
    def __init__(self, session):
        self.session = session

    @contextmanager
    def _open(self, path, *, writing=False, protected=()):
        try:
            candidate_path = Path(path).expanduser()
            if not candidate_path.is_absolute():
                raise CdwError(ErrorCode.INVALID_PRESET, tr("dbfile.invalid"))
            destination = candidate_path.resolve()
            if writing:
                for other in (*protected, *self.session.file_paths()):
                    candidate = Path(other).resolve()
                    if destination == candidate or (destination.exists() and candidate.exists() and destination.samefile(candidate)):
                        raise CdwError(ErrorCode.STORAGE_FAILED, tr("infrastructure.duckdb_store.protected_export_path"))
                destination.parent.mkdir(parents=True, exist_ok=True)
            elif not destination.is_file():
                raise CdwError(ErrorCode.NOT_FOUND, str(destination))
            db = self.session.connection(MEMORY_TARGET, create=False)
            catalog = "_cdw_file_" + uuid4().hex
            alias = quote_identifier(catalog)
            option = "" if writing else " (READ_ONLY)"
            db.execute(f"ATTACH {quote_literal(str(destination))} AS {alias}{option}")
            try:
                yield db, catalog, destination
            finally:
                db.execute(f"DETACH {alias}")
        except (OSError, ValueError, TypeError, RuntimeError, duckdb.Error) as exc:
            raise CdwError(ErrorCode.STORAGE_FAILED, str(exc)) from exc

    @staticmethod
    def _tables(db, catalog):
        return db.execute("""SELECT schema_name, table_name FROM duckdb_tables()
            WHERE database_name=? AND NOT internal AND NOT temporary
            AND schema_name NOT IN (?, ?) ORDER BY schema_name, table_name""",
            [catalog, INTERNAL_SCHEMA, RESULT_SCHEMA]).fetchall()

    def tables(self, path):
        with self._open(path) as (db, catalog, _):
            return self._tables(db, catalog)

    def read(self, path, schema, name, cancel):
        with self._open(path) as (db, catalog, _):
            if (schema, name) not in self._tables(db, catalog):
                raise CdwError(ErrorCode.NOT_FOUND, str(name))
            started = time.monotonic()
            cursor = db.execute(f"SELECT * FROM {qualified(catalog, schema, name)}")
            return fetch_result(cursor, started, cancel)

    def write(self, path, name, mode, sql, parameters, protected):
        if not isinstance(name, str) or not TABLE_NAME_PATTERN.fullmatch(name) or not isinstance(mode, WriteMode):
            raise CdwError(ErrorCode.INVALID_PRESET, tr("dbfile.invalid"))
        with self._open(path, writing=True, protected=protected) as (db, catalog, destination):
            table = qualified(catalog, MAIN_SCHEMA, name)
            exists = any(schema == MAIN_SCHEMA and original.lower() == name for schema, original in self._tables(db, catalog))
            # A single statement commits atomically. Never replace the database file.
            if exists and mode == WriteMode.APPEND:
                current = db.execute(f"DESCRIBE {table}").fetchall()
                incoming = db.execute(f"DESCRIBE {sql}", parameters).fetchall()
                if [r[:2] for r in current] != [r[:2] for r in incoming]:
                    raise CdwError(ErrorCode.SCHEMA_MISMATCH)
                db.execute(f"INSERT INTO {table} {sql}", parameters)
            else:
                create = "CREATE OR REPLACE" if exists else "CREATE"
                db.execute(f"{create} TABLE {table} AS {sql}", parameters)
            return str(destination)
