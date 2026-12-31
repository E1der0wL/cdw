"""Short-lived DuckDB attachments for table-level saves and task inputs."""

from contextlib import contextmanager
from pathlib import Path
import time
from uuid import uuid4

import duckdb

from cdw.domain.sql_names import valid_name
from cdw.domain.contracts import CdwError, ErrorCode, KeyPolicy, WriteMode
from cdw.domain.plans import Destination
from cdw.i18n import tr
from cdw.infrastructure.duckdb_queries import fetch_result
from cdw.infrastructure.duckdb_session import (
    INTERNAL_SCHEMA, MAIN_SCHEMA, MEMORY_TARGET, RESULT_SCHEMA, qualified, quote_identifier, quote_literal, transaction,
)
from cdw.infrastructure.unique_keys import write_archive_rows
from cdw.infrastructure.schema_comments import catalog_id
from cdw.infrastructure.table_schema import (
    collect_rows, define_table, managed_id, read_schema, registered_tables, row_count, table_stamp,
)


class DatabaseFiles:
    def __init__(self, session):
        self.session = session

    @contextmanager
    def _open(self, path, *, writing=False, protected=(), existing=False):
        try:
            candidate_path = Path(path).expanduser()
            if not candidate_path.is_absolute():
                raise CdwError(ErrorCode.INVALID_PRESET, tr("dbfile.invalid"))
            destination = candidate_path.resolve()
            linked = self.session.linked_catalog(destination)
            if existing and not destination.is_file():
                raise CdwError(ErrorCode.NOT_FOUND, tr("schema.no_file"))
            if writing:
                for other in (*protected, *self.session.file_paths()):
                    candidate = Path(other).resolve()
                    if existing and linked and candidate == destination and other not in protected:
                        if self.session.is_read_only(str(destination)):
                            raise CdwError(ErrorCode.STORAGE_FAILED, self.session.READ_ONLY_MESSAGE)
                        continue
                    if destination == candidate or (destination.exists() and candidate.exists() and destination.samefile(candidate)):
                        raise CdwError(ErrorCode.STORAGE_FAILED, tr("infrastructure.duckdb_store.protected_export_path"))
                if not existing:
                    destination.parent.mkdir(parents=True, exist_ok=True)
            elif not destination.is_file():
                raise CdwError(ErrorCode.NOT_FOUND, str(destination))
            db = self.session.connection(MEMORY_TARGET, create=False)
            if linked:
                yield db, linked, destination
                return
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
    def _entries(db, catalog):
        return db.execute("""SELECT schema_name, table_name, comment FROM duckdb_tables()
            WHERE database_name=? AND NOT internal AND NOT temporary
            AND schema_name NOT IN (?, ?) ORDER BY schema_name, table_name""",
            [catalog, INTERNAL_SCHEMA, RESULT_SCHEMA]).fetchall()

    @classmethod
    def _tables(cls, db, catalog):
        return [(schema, name) for schema, name, _ in cls._entries(db, catalog)]

    def source_tables(self, path, *, include_views=False):
        with self._open(path) as (db, catalog, _):
            tables = {(schema, name): catalog_id(comment) if schema == MAIN_SCHEMA else ""
                      for schema, name, comment in self._entries(db, catalog)}
            if include_views:
                views = db.execute("""SELECT schema_name, view_name FROM duckdb_views()
                    WHERE database_name=? AND NOT internal AND NOT temporary
                    AND schema_name NOT IN (?, ?)""", [catalog, INTERNAL_SCHEMA, RESULT_SCHEMA])
                tables.update(dict.fromkeys(views.fetchall(), ""))
            return tables

    def tables(self, path):
        return [key for key, identity in self.source_tables(path).items() if identity is not None]

    def create_database(self, path, protected):
        if Path(path).expanduser().exists():
            raise CdwError(ErrorCode.STORAGE_FAILED, tr("schema.file_exists"))
        with self._open(path, writing=True, protected=protected) as (_, _, destination):
            return str(destination)

    def schema_destination(self, path):
        """Validate an existing DuckDB file without enumerating its tables."""
        with self._open(path) as (_, _, destination):
            return str(destination)

    def schema_tables(self, path):
        with self._open(path) as (db, catalog, _):
            return registered_tables(db, catalog, available_only=True)

    def table_schema(self, path, name, *, allow_unmanaged=False):
        with self._open(path) as (db, catalog, _):
            return read_schema(db, catalog, name, allow_unmanaged=allow_unmanaged)

    def save_schema(self, path, schema, previous, protected):
        with self._open(path, writing=True, existing=True, protected=protected) as (db, catalog, _):
            with transaction(db):
                return define_table(db, catalog, schema, previous)

    def table_count(self, path, name):
        with self._open(path) as (db, catalog, _):
            return row_count(db, catalog, name)

    def table_stamp(self, path, name):
        with self._open(path) as (db, catalog, _):
            return table_stamp(db, qualified(catalog, MAIN_SCHEMA, name))

    @contextmanager
    def edit_source(self, origin, protected):
        with self._open(origin.path, writing=True, existing=True, protected=protected) as (db, catalog, _):
            self._require_readable(db, catalog, origin.schema, origin.table, origin.table_id)
            yield db, catalog

    def collect(self, target, sql, parameters, protected, revision=None, *, upload=None, refresh=None, validate_only=False):
        with self._open(target.path, writing=True, existing=True, protected=protected) as (db, catalog, destination):
            with transaction(db):
                collect_rows(db, catalog, target, sql, parameters, revision, upload=upload, validate_only=validate_only)
                result = refresh(db, catalog) if refresh else str(destination)
            if not validate_only and self.session.linked_catalog(destination):
                self.session.record_change(catalog, MAIN_SCHEMA, target.table)
            return result

    def collect_arrow(self, target, data, protected):
        db = self.session.connection(MEMORY_TARGET, create=False)
        alias = "_cdw_output_" + uuid4().hex
        db.register(alias, data)
        try:
            return self.collect(target, f"SELECT * FROM {alias}", (), protected,
                                validate_only=data.num_rows == 0 and not target.replace_empty)
        finally:
            db.unregister(alias)

    @staticmethod
    def _require_readable(db, catalog, schema, name, table_id="", *, views=False):
        row = db.execute("""SELECT comment FROM duckdb_tables()
            WHERE database_name=? AND schema_name=? AND table_name=? AND NOT internal AND NOT temporary
            AND schema_name NOT IN (?, ?)""", [catalog, schema, name, INTERNAL_SCHEMA, RESULT_SCHEMA]).fetchone()
        if row is None and views and not table_id:
            row = db.execute("""SELECT NULL FROM duckdb_views()
                WHERE database_name=? AND schema_name=? AND view_name=? AND NOT internal AND NOT temporary
                AND schema_name NOT IN (?, ?)""", [catalog, schema, name, INTERNAL_SCHEMA, RESULT_SCHEMA]).fetchone()
        if row is None:
            raise CdwError(ErrorCode.NOT_FOUND, str(name))
        identity = catalog_id(row[0]) if schema == MAIN_SCHEMA else ""
        if identity is None:
            raise CdwError(ErrorCode.SCHEMA_MISMATCH, tr("schema.corrupt_comment").format(name=name))
        if table_id and identity != table_id:
            raise CdwError(ErrorCode.SCHEMA_MISMATCH, tr("schema.replaced").format(name=name))

    def read(self, path, schema, name, cancel):
        with self._open(path) as (db, catalog, _):
            self._require_readable(db, catalog, schema, name)
            started = time.monotonic()
            cursor = db.execute(f"SELECT * FROM {qualified(catalog, schema, name)}")
            return fetch_result(cursor, started, cancel)

    def table_identity(self, path, name):
        with self._open(path) as (db, catalog, _):
            return managed_id(db, catalog, name)

    def read_arrow(self, path, schema, name, table_id=""):
        with self._open(path) as (db, catalog, _):
            self._require_readable(db, catalog, schema, name, table_id, views=True)
            return db.execute(f"SELECT * FROM {qualified(catalog, schema, name)}").fetch_arrow_table()

    def write(self, path, name, mode, sql, parameters, protected, keys=None):
        if keys is not None and not isinstance(keys, KeyPolicy):
            raise CdwError(ErrorCode.INVALID_PRESET, tr("keys.invalid"))
        if not valid_name(name) or not isinstance(mode, WriteMode):
            raise CdwError(ErrorCode.INVALID_PRESET, tr("dbfile.invalid"))
        with self._open(path, writing=True, protected=protected) as (db, catalog, destination):
            table = qualified(catalog, MAIN_SCHEMA, name)
            if (name, True) in registered_tables(db, catalog):
                target = Destination(str(destination), name, (keys or KeyPolicy()).duplicate_policy, mode)
                with transaction(db):
                    collect_rows(db, catalog, target, sql, parameters)
                return str(destination)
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
