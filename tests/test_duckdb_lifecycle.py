"""Regression checks for one owner, atomic writes and snapshot lifetime."""

from concurrent.futures import ThreadPoolExecutor
import threading

import duckdb
import polars as pl
import pytest

from cdw.application.service import ApplicationService
from cdw.config import build_config
from cdw.domain.contracts import CdwError, ErrorCode, QueryPolicy, RunState
from cdw.domain.workspace import WorkspaceSource
from cdw.infrastructure.duckdb_session import DuckDBSession, MEMORY_TARGET
from cdw.infrastructure.duckdb_store import DuckDBStore
from helpers import make_preset


@pytest.fixture
def store():
    database = DuckDBStore()
    try:
        yield database
    finally:
        database.close()


def test_generated_names_keep_the_same_target_across_default_databases(tmp_path):
    session = DuckDBSession()
    file = make_preset(build_config(tmp_path))
    preset = file.in_memory()
    try:
        db = session.connection(preset.storage)
        db.execute("CREATE TABLE source.host_inventory AS SELECT 1 id")
        db.execute("CREATE TABLE main.host_inventory AS SELECT 2 id")
        session.connection(file.storage).execute("CREATE TABLE source.host_inventory AS SELECT 3 id")
        sources = [WorkspaceSource(p.id, p.storage, p.table_name) for p in (preset, file)]
        names = {t.name for t in session.workspace_tables(sources)}
        assert preset.qualified_table == "memory.source.host_inventory"
        names.remove(preset.qualified_table)
        names.remove("memory.main.host_inventory")
        linked, = names
        assert linked.startswith("db_") and linked.endswith(".source.host_inventory")
        sql = (f"SELECT a.id, b.id, c.id FROM {preset.qualified_table} a "
               f"CROSS JOIN memory.main.host_inventory b CROSS JOIN {linked} c")
        for target in (file.storage, preset.storage):
            assert session.connection(target).execute(sql).fetchone() == (1, 2, 3)
    finally:
        session.close()


def test_failed_commit_rolls_back_replacement_and_unregisters_input(store, tmp_path):
    preset = make_preset(build_config(tmp_path), memory=True)
    store.write(preset, pl.DataFrame({"id": [1]}), "original")
    with pytest.raises(CdwError) as failure:
        store.write(preset, pl.DataFrame({"id": [2, 3]}), "original")
    assert failure.value.code is ErrorCode.STORAGE_FAILED
    assert store.committed(preset.storage, "original") == (1, 1)
    assert store.query(preset.storage, "SELECT * FROM source.host_inventory", QueryPolicy(1)).rows == ((1,),)
    assert store.query(preset.storage, "SELECT count(*) FROM duckdb_views() WHERE view_name='_cdw_input_frame'",
                       QueryPolicy(1)).rows == ((0,),)
    assert store.write(preset, pl.DataFrame({"id": [4]}), "next") == (1, 1)


def test_late_cancel_discards_only_unpublished_snapshot(store):
    class CancelAfterFetch(threading.Event):
        checks = 0

        def is_set(self):
            self.checks += 1
            return self.checks > 1

    def objects():
        return store.query(MEMORY_TARGET, """
            SELECT table_name FROM information_schema.tables
            WHERE table_schema='cdw_results' OR starts_with(table_name, '_cdw_query_')
        """, QueryPolicy(10)).rows

    first = store.query_workspace(None, "SELECT 1 AS id", [])
    before = objects()
    assert len(before) == 1
    with pytest.raises(CdwError) as failure:
        store.query_workspace(None, "SELECT 2 AS id", [], CancelAfterFetch())
    assert failure.value.code is ErrorCode.CANCELLED
    assert objects() == before
    assert store.result_snapshot(first.id).rows == ((1,),)
    store.release_result(first.id)
    store.release_result(first.id)
    assert objects() == ()


def test_snapshot_access_requires_owner_and_close_clears_old_ids(store):
    snapshot = store.query_workspace(None, "SELECT 1", [])
    with ThreadPoolExecutor(max_workers=1) as worker:
        with pytest.raises(RuntimeError):
            worker.submit(store.release_result, snapshot.id).result()
    assert store.result_snapshot(snapshot.id).rows == ((1,),)
    store.close()
    store.close()
    with pytest.raises(CdwError) as failure:
        store.result_snapshot(snapshot.id)
    assert failure.value.code is ErrorCode.NOT_FOUND
    assert store.query_workspace(None, "SELECT 2", []).result.rows == ((2,),)


def test_recovery_retries_unreadable_commit_without_rerunning_command(tmp_path, monkeypatch):
    config = build_config(tmp_path)
    preset = make_preset(config)
    app = ApplicationService(config)
    try:
        for identifier in ("committed", "absent"):
            app.metadata.start_run(identifier, preset, "2026-01-01T00:00:00+00:00")
            app.metadata.set_stage(identifier, RunState.SAVING)
        app.metadata.start_run("early", preset, "2026-01-01T00:00:00+00:00")
        app._store.write(preset, pl.DataFrame({"id": [1, 2]}), "committed")
    finally:
        app.close()

    def unavailable(*args, **kwargs):
        raise duckdb.IOException("temporary read failure")

    app = ApplicationService(config)
    try:
        with monkeypatch.context() as patch:
            patch.setattr(DuckDBSession, "connection", unavailable)
            app.recover()
        runs = {run.id: run for run in app.list_runs()}
        assert runs["early"].state is RunState.INTERRUPTED
        assert runs["committed"].state is RunState.SAVING
        assert runs["committed"].finished_at is None and runs["committed"].details
        app.metadata.start_run("active", preset, "2026-01-01T00:00:01+00:00")
        app.metadata.set_stage("active", RunState.SAVING)
        app.retry_recovery()
        runs = {run.id: run for run in app.list_runs()}
        assert runs["active"].state is RunState.SAVING
        assert runs["committed"].state is RunState.SUCCEEDED
        assert runs["committed"].row_count == 2 and runs["committed"].error_code is None
        assert runs["absent"].state is RunState.INTERRUPTED
        assert len(runs) == 4
    finally:
        app.close()


def test_clipboard_formats_share_a_single_selection_read(store, monkeypatch):
    from cdw.infrastructure.duckdb_queries import ResultSelection

    snapshot = store.query_workspace(None, "SELECT i FROM range(3) t(i)", [])
    original = ResultSelection.read
    calls = []

    def count(selection, connection):
        calls.append(selection)
        return original(selection, connection)

    monkeypatch.setattr(ResultSelection, "read", count)
    text, html = store.clipboard(snapshot.id, (2, 0))
    assert len(calls) == 1 and text.splitlines() == ["i", "2", "0"]
    assert html.index("<td>2") < html.index("<td>0")
    assert store.clipboard(snapshot.id, ())[0].splitlines() == ["i"]
