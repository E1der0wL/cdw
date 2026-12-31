"""Competing editors must not silently replace persisted settings or revive removals."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from threading import Barrier

import duckdb
import pytest

from cdw.config import build_config
from cdw.desktop import DesktopService
from cdw.domain.contracts import CdwError, ErrorCode, WriteMode
from cdw.domain.plans import Destination, PlanSource, TaskPlan
from cdw.domain.sql_presets import SqlPreset, SqlSource
from test_sql_presets import command, save
from test_table_schema import service, upload
from test_task_plans import save_task
from test_workspace_integration import tables


def test_rename_from_stale_task_cannot_restore_replace_or_revive_task(service, tmp_path):
    path, _, history = tables(service, tmp_path)
    upload(service, Destination(path, "history"), "SELECT 77 AS id")
    source = PlanSource("src", path=path, schema="main", table="jobs")
    target = Destination(path, "history", mode=WriteMode.REPLACE)
    task = service.tasks.save_task(save_task(TaskPlan((source,), destination=target)))
    with closing(DesktopService(build_config(tmp_path))) as other:
        stale = other.tasks.get_task(task.id)
        append = replace(task.plan.destination, mode=WriteMode.APPEND)
        edited = service.tasks.save_task(replace(task, plan=replace(task.plan, destination=append)))
        with pytest.raises(CdwError) as error:
            other.tasks.save_task(replace(stale, name="rename only"), revision=history.revision)
        assert error.value.code == ErrorCode.EDIT_CONFLICT
        assert other.tasks.get_task(task.id) == edited
        service.tasks.run_task(task.id)
        assert sorted(service.read_database(path, "main", "history", None).rows) == [(42,), (77,)]
        service.tasks.delete_task(task.id)
        with pytest.raises(CdwError) as error:
            other.tasks.save_task(edited)
        assert error.value.code == ErrorCode.NOT_FOUND
        assert not service.tasks.list_tasks()


def test_stale_task_list_cannot_run_or_delete_changed_destination(service, tmp_path):
    path, _, _ = tables(service, tmp_path)
    upload(service, Destination(path, "history"), "SELECT 77 AS id")
    source = PlanSource("src", path=path, schema="main", table="jobs")
    target = Destination(path, "history", mode=WriteMode.APPEND)
    service.tasks.save_task(save_task(TaskPlan((source,), destination=target)))
    listed, = service.tasks.list_tasks()
    overwrite = replace(listed.plan.destination, mode=WriteMode.REPLACE)
    updated = service.tasks.save_task(replace(listed, plan=replace(listed.plan, destination=overwrite)))
    with pytest.raises(CdwError) as error:
        service.tasks.run_task(listed.id, expected_token=listed.edit_token)
    assert error.value.code == ErrorCode.EDIT_CONFLICT
    assert list(service.read_database(path, "main", "history", None).rows) == [(77,)]
    with pytest.raises(CdwError) as error:
        service.tasks.delete_task(listed.id, expected=listed)
    assert error.value.code == ErrorCode.EDIT_CONFLICT
    assert service.tasks.get_task(listed.id) == updated
    service.tasks.delete_task(listed.id, expected=updated)


@pytest.mark.parametrize("sql", [False, True])
def test_simultaneous_preset_changes_have_a_single_winner(service, sql):
    if sql:
        item = save(service, "SELECT 1 AS id")
        store = service.sql_presets.save
        load = lambda: service.sql_presets.definitions()[item.id]
    else:
        item = command(service, "jobs")
        store = service.save_preset
        load = lambda: service.get_preset(item.id)
    ready = Barrier(2)

    def rename(name):
        original = load()
        ready.wait(timeout=5)
        try:
            return store(replace(original, name=name))
        except CdwError as exc:
            assert exc.code == ErrorCode.EDIT_CONFLICT
            return None

    with ThreadPoolExecutor(2) as pool:
        winners = [result for result in pool.map(rename, ("first", "second")) if result]
    assert winners == [load()]
    latest = store(replace(winners[0], name="third"))
    assert latest.edit_token == load().edit_token != item.edit_token
    with pytest.raises(CdwError) as error:
        service.delete_preset(item.id, expected=item)
    assert error.value.code == ErrorCode.EDIT_CONFLICT
    service.delete_preset(item.id, expected=latest)
    with pytest.raises(CdwError) as error:
        store(latest)
    assert error.value.code == ErrorCode.NOT_FOUND
    assert item.id not in service.default_tables()


def test_concurrent_sql_presets_cannot_introduce_a_cycle(service, monkeypatch):
    left, right = (save(service, "SELECT 1 AS id", name) for name in ("alpha", "beta"))
    ready = Barrier(2)
    commit = service.metadata.save_sql_preset

    def synchronized(preset):
        ready.wait(timeout=5)
        return commit(preset)

    monkeypatch.setattr(service.metadata, "save_sql_preset", synchronized)

    def link(source, target):
        ref = SqlSource(target.table_name, target.id)
        try:
            return service.sql_presets.save(replace(source, sql=f"FROM {target.table_name}", sources=(ref,)))
        except CdwError as exc:
            assert exc.code == ErrorCode.INVALID_PRESET
            return None

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(link, (left, right), (right, left)))
    assert results.count(None) == 1
    assert sum(bool(p.sources) for p in service.sql_presets.definitions().values()) == 1


def test_broken_table_does_not_block_healthy_sources_or_become_unmanaged(service, tmp_path):
    path, jobs, _ = tables(service, tmp_path)
    with duckdb.connect(path) as db:
        db.execute("CREATE TABLE broken AS SELECT 1 AS id")
        db.execute("COMMENT ON TABLE broken IS 'cdw.schema.v1:{invalid'")
        db.execute("CREATE TABLE incomplete AS SELECT 3 AS id")
        db.execute("""COMMENT ON TABLE incomplete IS 'cdw.schema.v1:{"table_id":"0123456789abcdef0123456789abcdef"}'""")
        db.execute("CREATE TABLE external_data AS SELECT 2 AS id")
    service.attach_database(path)
    available = {t.display_name: t for t in service.workspace_tables()}
    assert set(available) == {"jobs", "history", "external_data"}
    assert {name for _, name in service.tasks.database_tables(path)} == set(available)
    assert {name for name, _ in service.schema_tables(path)} == set(available)
    assert available["jobs"].table_id == jobs.table_id
    assert available["external_data"].table_id == ""
    for name in ("broken", "incomplete"):
        with pytest.raises(CdwError) as error:
            service.read_database(path, "main", name, None)
        assert error.value.code == ErrorCode.SCHEMA_MISMATCH
        with pytest.raises(CdwError):
            upload(service, Destination(path, name, mode=WriteMode.REPLACE), "SELECT 8 AS id")
    report = save(service, f"FROM {available['jobs'].name}")
    assert report.sources[0].table_id == jobs.table_id
    source = PlanSource("src", path=path, schema="main", table="jobs")
    task = service.tasks.save_task(save_task(TaskPlan((source,), destination=Destination(path, "history"))))
    service.tasks.run_task(task.id)
    assert list(service.read_database(path, "main", "history", None).rows) == [(42,)]
    broken = replace(source, table="broken")
    with pytest.raises(CdwError) as error:
        service.tasks.save_task(replace(task, plan=replace(task.plan, sources=(broken,))))
    assert error.value.code == ErrorCode.SCHEMA_MISMATCH
    with pytest.raises(CdwError) as error:
        service.sql_presets.save(SqlPreset("bad", "bad", "bad", "FROM broken", (SqlSource("broken", path=path, schema="main"),)))
    assert error.value.code == ErrorCode.SCHEMA_MISMATCH
    assert service.tasks.get_task(task.id) == task
    service.detach_database(path)
    with duckdb.connect(path, read_only=True) as db:
        assert db.execute("FROM broken").fetchall() == [(1,)]
        assert db.execute("FROM incomplete").fetchall() == [(3,)]
