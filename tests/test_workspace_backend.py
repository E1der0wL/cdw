"""Acceptance tests for durable query tabs, memory SQL and complete exports."""

import csv
import io
import json
import subprocess
import sys
import textwrap
import threading
from dataclasses import replace
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import duckdb
import pytest

from helpers import make_preset
from cdw.application.service import ApplicationService
from cdw.config import build_config
from cdw.domain.contracts import CdwError, DuplicatePolicy, ErrorCode, KeyMatch, KeyPolicy, StorageMode, StorageTarget, WriteMode
from cdw.domain.workspace import WorkspaceSource
from cdw.infrastructure.duckdb_store import DuckDBStore


@pytest.fixture
def service(tmp_path):
    service = ApplicationService(build_config(tmp_path))
    yield service
    service.close()


def collected(service, *, memory=False, name=None, database=None, payload='[{"id":1}]'):
    preset = replace(make_preset(service.config, memory=memory), id=str(uuid4()), name=name or str(uuid4()),
                     arguments=("-c", f"print({payload!r})"))
    if database:
        preset = replace(preset, storage=StorageTarget(StorageMode.FILE, str(database)))
    preset = service.save_preset(preset)
    service.collect(preset.id)
    return preset


def test_full_snapshot_exceeds_cli_preview_and_is_not_reexecuted(service, tmp_path):
    preset = collected(service)
    sql = "SELECT i AS id, random() AS sample FROM range(750) t(i) ORDER BY i"
    assert service.query(preset.id, sql).truncated
    snapshot = service.query_workspace(preset.id, sql)
    assert snapshot.title == "range"
    assert len(snapshot.result.rows) == 750
    assert snapshot.result.truncated is False
    filename = service.export_result(snapshot.id, tmp_path / "all.duckdb", "duckdb")
    with duckdb.connect(filename, read_only=True) as exported:
        assert tuple(exported.execute("SELECT * FROM result").fetchall()) == snapshot.result.rows
    assert service.copy_result(snapshot.id, "text").splitlines()[0] == "id\tsample"
    assert len(service.copy_result(snapshot.id, "text").splitlines()) == 751


def test_selection_and_exports_use_snapshot_after_source_changes(service, tmp_path):
    preset = collected(service, payload='[{"id":1,"name":"<old>&"},{"id":2,"name":"second"}]')
    snapshot = service.query_workspace(preset.id, "SELECT * FROM source.host_inventory ORDER BY id")
    service.save_preset(replace(preset, arguments=("-c", "print('[{\"id\":99,\"name\":\"new\"}]')")))
    service.collect(preset.id)
    assert service.result_snapshot(snapshot.id, (1, 0)).rows == ((2, "second"), (1, "<old>&"))
    assert service.copy_result(snapshot.id, "text", (0,)) == "id\tname\n1\t<old>&\n"
    markup = service.copy_result(snapshot.id, "html", (0,))
    assert "&lt;old&gt;&amp;" in markup and "second" not in markup
    filename = service.export_result(snapshot.id, tmp_path / "rows.csv", "csv", "|", (1, 0))
    assert list(csv.reader(io.StringIO(Path(filename).read_text(encoding="utf-8")), delimiter="|")) == [
        ["id", "name"], ["2", "second"], ["1", "<old>&"]]
    filename = service.export_result(snapshot.id, tmp_path / "rows.json", "json", row_indices=(1, 0))
    assert json.loads(Path(filename).read_text(encoding="utf-8")) == [{"id": 2, "name": "second"}, {"id": 1, "name": "<old>&"}]


def test_native_types_duplicate_names_and_rowid_survive_memory_and_duckdb(service, tmp_path):
    snapshot = service.query_workspace(None, """SELECT
        17::BIGINT AS rowid, 1 AS same, 2 AS same,
        1234567890123.4500::DECIMAL(20,4) AS amount,
        DATE '2026-11-14' AS day, TIMESTAMP '2026-11-14 12:30:00' AS moment,
        NULL::INTEGER AS missing, from_hex('00ff41') AS payload,
        [1,2,NULL] AS values, {'city':'서울','count':3} AS details""")
    assert len(set(snapshot.result.columns)) == len(snapshot.result.columns)
    assert snapshot.result.rows[0][3:7] == (Decimal("1234567890123.4500"), date(2026, 11, 14), datetime(2026, 11, 14, 12, 30), None)
    assert service.result_snapshot(snapshot.id, (0,)) == snapshot.result
    filename = service.export_result(snapshot.id, tmp_path / "typed.duckdb", "duckdb", row_indices=(0,))
    with duckdb.connect(filename, read_only=True) as exported:
        cursor = exported.execute("SELECT * FROM result")
        assert tuple(str(column[1]) for column in cursor.description) == snapshot.result.types
        assert tuple(cursor.fetchall()) == snapshot.result.rows
    filename = service.export_result(snapshot.id, tmp_path / "typed.json", "json")
    row = json.loads(Path(filename).read_text(encoding="utf-8"))[0]
    assert row["amount"] == "1234567890123.4500"
    assert row["day"] == "2026-11-14"
    assert row["payload"] == {"$binary": "AP9B"}


def test_empty_typed_results_and_empty_filter_export_keep_schema(service, tmp_path):
    snapshot = service.query_workspace(None, "SELECT 1::INTEGER AS id, DATE '2026-01-01' AS day WHERE false")
    assert snapshot.result.rows == ()
    result = service.result_snapshot(snapshot.id)
    assert result.columns == ("id", "day") and result.types == ("INTEGER", "DATE") and result.rows == ()
    source = service.query_workspace(None, "SELECT 1::INTEGER AS id, DATE '2026-01-01' AS day")
    filename = service.export_result(source.id, tmp_path / "empty.duckdb", "duckdb", row_indices=())
    with duckdb.connect(filename) as exported:
        assert exported.execute("SELECT * FROM result").fetchall() == []
        assert [row[1] for row in exported.execute("DESCRIBE result").fetchall()] == ["INTEGER", "DATE"]


def test_release_preserves_collected_table(service):
    preset = collected(service, memory=True)
    snapshot = service.query_workspace(preset.id, "SELECT * FROM source.host_inventory")
    service.release_result(snapshot.id)
    service.release_result(snapshot.id)
    with pytest.raises(CdwError) as gone:
        service.copy_result(snapshot.id, "text")
    assert gone.value.code is ErrorCode.NOT_FOUND
    assert service.query_workspace(None, "SELECT * FROM memory.source.host_inventory").result.rows == ((1,),)


def test_catalog_lists_files_and_cross_file_queries(tmp_path):
    store = DuckDBStore()
    sources = []
    for number in (1, 2):
        path = tmp_path / f"{number}.duckdb"
        with duckdb.connect(str(path)) as database:
            database.execute(f"CREATE TABLE host_inventory AS SELECT {number} AS id")
        sources.append(WorkspaceSource(str(number), StorageTarget(StorageMode.FILE, str(path)), "host_inventory"))
    try:
        entries = store.workspace_tables(sources)
        assert len(entries) == 2 and all(item.updated_at for item in entries)
        names = sorted(item.name for item in entries)
        sql = f"SELECT a.id,b.id FROM {names[0]} a CROSS JOIN {names[1]} b"
        assert store.query_workspace(None, sql, sources).result.rows == ((1, 2),)
    finally:
        store.close()


def test_file_input_lists_existing_tables_and_rejects_missing_files(service, tmp_path):
    existing = tmp_path / "existing.duckdb"
    with duckdb.connect(str(existing)) as database:
        database.execute('CREATE TABLE "odd name" AS SELECT 7 AS value')
    assert service.database_tables(existing) == [("main", "odd name")]
    assert service.read_database(existing, "main", "odd name", None).rows == ((7,),)
    missing = tmp_path / "missing.duckdb"
    with pytest.raises(CdwError):
        service.database_tables(missing)
    assert not missing.exists()


@pytest.mark.parametrize("sql,title", [
    ("SELECT 'from fake' x", "결과"),
    ("WITH example AS (SELECT 1 id) SELECT * FROM example", "example"),
    ('SELECT * FROM (SELECT 1 id) AS nested', "결과"),
    ("SELECT * FROM range(2) a JOIN range(2) b ON a.range=b.range", "range"),
])
def test_tab_titles_use_sql_parser_not_text_matching(service, sql, title):
    assert service.query_workspace(None, sql).title == title


def test_failed_exports_leave_existing_target_and_protect_source_and_metadata(service, tmp_path):
    preset = collected(service)
    snapshot = service.query_workspace(preset.id, "SELECT * FROM source.host_inventory")
    target = tmp_path / "existing.csv"
    target.write_text("keep me", encoding="utf-8")
    for delimiter in ("", "||", "\n", '"'):
        with pytest.raises(CdwError):
            service.export_result(snapshot.id, target, "csv", delimiter)
        assert target.read_text(encoding="utf-8") == "keep me"
    with pytest.raises(CdwError):
        service.export_result(snapshot.id, service.config.metadata_database, "duckdb")
    with pytest.raises(CdwError):
        service.save_database(snapshot.id, service.config.metadata_database, "test", WriteMode.REPLACE)
    assert service.query(preset.id, "SELECT count(*) FROM source.host_inventory").rows == ((1,),)
    assert service.get_preset(preset.id) == preset
    assert not list(tmp_path.glob(".cdw-export-*"))


@pytest.mark.parametrize("indices", [(-1,), (1,), (True,), (0.5,)])
def test_invalid_row_selections_fail(service, indices):
    snapshot = service.query_workspace(None, "SELECT 1 id")
    with pytest.raises(CdwError):
        service.result_snapshot(snapshot.id, indices)
    assert service.workspace_tables() == []


def test_workspace_query_cancellation_keeps_engine_usable(service):
    cancellation = threading.Event()
    cancellation.set()
    with pytest.raises(CdwError) as stopped:
        service.query_workspace(None, "SELECT 1", cancellation)
    assert stopped.value.code is ErrorCode.CANCELLED
    assert service.query_workspace(None, "SELECT 2").result.rows == ((2,),)


def test_running_workspace_query_is_interruptible_and_can_be_retried(service):
    service.query_workspace(None, "SELECT 1")
    cancellation = threading.Event()

    def interrupt():
        cancellation.set()
        service.interrupt_query()

    timer = threading.Timer(0.2, interrupt)
    timer.start()
    try:
        with pytest.raises(CdwError) as stopped:
            service.query_workspace(None, "SELECT sum(a.i*b.i) FROM range(1000000) a(i), range(1000000) b(i)", cancellation)
        assert stopped.value.code is ErrorCode.CANCELLED
    finally:
        timer.cancel()
        timer.join()
    assert service.query_workspace(None, "SELECT 2").result.rows == ((2,),)
    assert service.workspace_tables() == []


def test_atomic_export_preserves_existing_output_on_replace_failure(service, tmp_path, monkeypatch):
    import cdw.infrastructure.duckdb_store as storage

    snapshot = service.query_workspace(None, "SELECT 1 AS id")
    output = tmp_path / "existing.csv"
    output.write_text("previous", encoding="utf-8")

    def fail_replace(source, destination):
        raise PermissionError("output is in use")

    monkeypatch.setattr(storage.os, "replace", fail_replace)
    with pytest.raises(CdwError) as failed:
        service.export_result(snapshot.id, output, "csv")
    assert failed.value.code is ErrorCode.STORAGE_FAILED
    assert output.read_text(encoding="utf-8") == "previous"
    assert not list(tmp_path.glob(".cdw-export-*"))


def test_query_does_not_create_staging_view_inside_source_file(service, tmp_path):
    preset = collected(service)
    service.query_workspace(preset.id, "SELECT * FROM source.host_inventory; -- trailing comment")
    # The catalog contents are observable through SQL; query staging must remain
    # temporary even while the SELECT is running.
    result = service.query_workspace(preset.id, """SELECT count(*) AS persistent_staging
        FROM duckdb_views() WHERE view_name LIKE '_cdw_query_%' AND NOT temporary""")
    assert result.result.rows == ((0,),)


def test_collected_memory_tables_disappear_after_restart_but_file_catalog_remains(tmp_path):
    config = build_config(tmp_path)
    service = ApplicationService(config)
    preset = collected(service)
    service.save_collection_file(preset, config.default_database, WriteMode.REPLACE)
    service.close()
    reopened = ApplicationService(config)
    try:
        assert reopened.workspace_tables() == []
        assert reopened.database_tables(config.default_database) == [("main", preset.table_name)]
        with pytest.raises(CdwError):
            reopened.query_workspace(preset.id, "SELECT * FROM memory.source.host_inventory")
    finally:
        reopened.close()


def test_fresh_qt_worker_exports_large_selection_before_any_collection(tmp_path):
    # An isolated interpreter is essential: previous Polars/Arrow collections
    # otherwise warm optional imports and conceal the first-export regression.
    script = textwrap.dedent("""
        import csv
        import json
        import sys
        from concurrent.futures import ThreadPoolExecutor
        from pathlib import Path
        import duckdb
        from qtpy.QtTest import QTest
        from qtpy.QtWidgets import QApplication
        from cdw.application.service import ApplicationService
        from cdw.config import build_config

        directory = Path(sys.argv[1])
        app = QApplication([])
        service = ApplicationService(build_config(directory))

        def work():
            try:
                snapshot = service.query_workspace(None,
                    "SELECT n, 'server;' || n AS label FROM range(620) t(n)")
                selected = tuple(range(619, 1, -1))
                for format in ('csv', 'json', 'duckdb'):
                    service.export_result(snapshot.id, directory / ('rows.' + format),
                                          format, ';', selected)
                assert len(service.result_snapshot(snapshot.id, selected).rows) == 618
            finally:
                service.close()

        with ThreadPoolExecutor(max_workers=1) as worker:
            pending = worker.submit(work)
            while not pending.done():
                app.processEvents()
                QTest.qWait(10)
            pending.result()
        with (directory / 'rows.csv').open(encoding='utf-8', newline='') as stream:
            rows = list(csv.reader(stream, delimiter=';'))
            assert len(rows) == 619 and rows[1] == ['619', 'server;619']
        rows = json.loads((directory / 'rows.json').read_text(encoding='utf-8'))
        assert len(rows) == 618 and rows[-1] == {'n': 2, 'label': 'server;2'}
        with duckdb.connect(str(directory / 'rows.duckdb')) as database:
            rows = database.execute('SELECT * FROM result').fetchall()
            assert len(rows) == 618 and rows[0] == (619, 'server;619') and rows[-1][0] == 2
    """)
    completed = subprocess.run([sys.executable, "-c", script, str(tmp_path)], capture_output=True,
                               text=True, timeout=30)
    assert completed.returncode == 0, completed.stdout + completed.stderr


def test_database_append_preserves_rows_on_schema_failure_and_releases_file(service, tmp_path):
    path = tmp_path / "saved file's data.duckdb"
    first = service.query_workspace(None, "SELECT i, i * 3 AS value FROM range(4) t(i)")
    service.save_database(first.id, path, "sample", WriteMode.APPEND, (2, 0))
    service.save_database(first.id, path, "sample", WriteMode.APPEND, (1,))
    bad = service.query_workspace(None, "SELECT 'bad' AS i, 'value' AS value")
    with pytest.raises(CdwError) as failure:
        service.save_database(bad.id, path, "sample", WriteMode.APPEND)
    assert failure.value.code == ErrorCode.SCHEMA_MISMATCH
    assert service.read_database(path, "main", "sample", None).rows == ((2, 6), (0, 0), (1, 3))
    with duckdb.connect(str(path)) as conn:
        conn.execute("CREATE TABLE other AS SELECT 42")
    service.save_database(first.id, path, "sample", WriteMode.REPLACE, ())
    assert service.read_database(path, "main", "sample", None).rows == ()
    assert service.read_database(path, "main", "other", None).rows == ((42,),)


def test_archive_keys_are_per_write_and_failures_are_atomic(service, tmp_path):
    path = tmp_path / "archive.duckdb"
    source = service.query_workspace(None, 'SELECT * FROM (VALUES (1, 2, 10), (1, 2, 11), (3, 4, 20)) t("a,b", b, v)')
    keys = ("a,b", "b")

    def save(snapshot, mode, policy, rows=None):
        service.save_database(snapshot.id, path, "items", mode, rows, keys=policy)

    def read():
        return sorted(service.read_database(path, "main", "items", None).rows)

    ignore = KeyPolicy(keys, KeyMatch.ALL, DuplicatePolicy.IGNORE)
    update = KeyPolicy(keys, KeyMatch.ALL, DuplicatePolicy.UPDATE)
    save(source, WriteMode.REPLACE, ignore, (1, 0, 2))
    assert read() == [(1, 2, 11), (3, 4, 20)]
    save(source, WriteMode.APPEND, update, (1, 0))
    original = [(1, 2, 10), (3, 4, 20)]
    assert read() == original
    for mode in WriteMode:
        for policy in (KeyPolicy(keys), KeyPolicy(("missing",))):
            with pytest.raises(CdwError):
                save(source, mode, policy)
            assert read() == original
    ambiguous = service.query_workspace(None, 'SELECT 1 AS "a,b", 4 AS b, 30 AS v')
    with pytest.raises(CdwError):
        save(ambiguous, WriteMode.APPEND, KeyPolicy(keys, KeyMatch.ANY, DuplicatePolicy.UPDATE))
    assert read() == original
    save(ambiguous, WriteMode.APPEND, KeyPolicy(keys, KeyMatch.ANY, DuplicatePolicy.IGNORE))
    assert read() == original
    save(source, WriteMode.APPEND, KeyPolicy(), (0,))
    assert read() == sorted(original + [(1, 2, 10)])
    with pytest.raises(CdwError):
        save(source, WriteMode.APPEND, update)
    assert read() == sorted(original + [(1, 2, 10)])
