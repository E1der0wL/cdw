"""Short-lived DuckDB attachments for table-level saves and task inputs."""

from contextlib import contextmanager
from pathlib import Path
import time
from uuid import uuid4

import duckdb

from cdw.domain.contracts import CdwError, ErrorCode, KeyPolicy, TABLE_NAME_PATTERN, WriteMode
from cdw.i18n import tr
from cdw.infrastructure.duckdb_queries import fetch_result
from cdw.infrastructure.duckdb_session import (
    INTERNAL_SCHEMA, MAIN_SCHEMA, MEMORY_TARGET, RESULT_SCHEMA, qualified, quote_identifier, quote_literal, transaction,
)
from cdw.infrastructure.unique_keys import write_archive_rows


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

    def read_arrow(self, path, schema, name):
        with self._open(path) as (db, catalog, _):
            if (schema, name) not in self._tables(db, catalog):
                raise CdwError(ErrorCode.NOT_FOUND, str(name))
            return db.execute(f"SELECT * FROM {qualified(catalog, schema, name)}").fetch_arrow_table()

    def write(self, path, name, mode, sql, parameters, protected, keys=None):
        if keys is not None and not isinstance(keys, KeyPolicy):
            raise CdwError(ErrorCode.INVALID_PRESET, tr("keys.invalid"))
        if not isinstance(name, str) or not TABLE_NAME_PATTERN.fullmatch(name) or not isinstance(mode, WriteMode):
            raise CdwError(ErrorCode.INVALID_PRESET, tr("dbfile.invalid"))
        with self._open(path, writing=True, protected=protected) as (db, catalog, destination):
            table = qualified(catalog, MAIN_SCHEMA, name)
            exists = any(schema == MAIN_SCHEMA and original.lower() == name for schema, original in self._tables(db, catalog))
            append = exists and mode == WriteMode.APPEND
            if append:
                current = db.execute(f"DESCRIBE {table}").fetchall()
                incoming = db.execute(f"DESCRIBE {sql}", parameters).fetchall()
                if [r[:2] for r in current] != [r[:2] for r in incoming]:
                    raise CdwError(ErrorCode.SCHEMA_MISMATCH)
            create = "CREATE OR REPLACE" if exists else "CREATE"
            if keys and keys.unique_columns:
                # Materialize the filtered, ordered rows once so duplicate resolution
                # uses the same order on every pass, including for positional queries.
                source = quote_identifier("_cdw_archive_" + uuid4().hex)
                with transaction(db):
                    db.execute(f"CREATE TEMP TABLE {source} AS {sql}", parameters)
                    columns = [row[0] for row in db.execute(f"DESCRIBE {source}").fetchall()]
                    if not append:
                        db.execute(f"{create} TABLE {table} AS SELECT * FROM {source} LIMIT 0")
                    write_archive_rows(db, keys, table, columns, source, append=append)
                    db.execute(f"DROP TABLE {source}")
            elif append:
                db.execute(f"INSERT INTO {table} {sql}", parameters)
            else:
                db.execute(f"{create} TABLE {table} AS {sql}", parameters)
            return str(destination)
