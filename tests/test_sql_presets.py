from dataclasses import replace
from threading import Barrier, Event
from uuid import uuid4

import duckdb
import pytest

from cdw.config import build_config
from cdw.desktop import DesktopService
from cdw.domain.contracts import CdwError, ErrorCode
from cdw.domain.sql_presets import SqlPreset, SqlSource
from cdw.infrastructure.sql_presets import resolve_query
from cdw.ui.formatting import format_time
from cdw.ui.pages.base import PageId
from cdw.ui.sql_presets import BatchDialog, SqlPresetDialog
from cdw.ui.widgets import CdwCommandMenu
from helpers import make_preset
from test_parameters import template
from test_result_workflow_ui import application, idle, modal, window


def command(service, name):
    return service.save_preset(replace(make_preset(service.config), name=name, table_name=name))


def save(service, sql, name="combined"):
    sources = service.sql_presets.discover(sql, service.workspace_tables())
    return service.sql_presets.save(SqlPreset(str(uuid4()), name, name, sql, sources))


def run(service, preset, **kwargs):
    presets = service.sql_presets
    return presets.run(presets.plan((SqlSource(preset.table_name, preset.id),)), **kwargs)


def test_renaming_preset_preserves_registered_sql_source_binding(tmp_path):
    service = DesktopService(build_config(tmp_path))
    try:
        source = command(service, "jobs")
        summary = save(service, "SELECT count(*) AS n FROM memory.source.jobs", "summary")
        renamed = service.save_preset(replace(source, name="active_jobs"))
        assert renamed.table_name == "active_jobs" and renamed.id == source.id
        run(service, summary)
        assert service.query_workspace(None, "FROM memory.source.summary").result.rows == ((5,),)
        assert service.get_preset(source.id).table_name == "active_jobs"
    finally:
        service.close()


@pytest.mark.parametrize("sql_source", [False, True])
def test_renamed_source_keeps_identity_when_name_is_reused(tmp_path, sql_source):
    cfg = build_config(tmp_path)
    service = DesktopService(cfg)
    try:
        old = save(service, "SELECT 'original' AS hostname", "jobs") if sql_source else command(service, "jobs")
        stale = save(service, "SELECT jobs.hostname, 'jobs' AS label FROM memory.source.jobs", "summary")
        rename = service.sql_presets.save if sql_source else service.save_preset
        rename(replace(old, name="active_jobs"))
        new = save(service, "SELECT 'unrelated' AS hostname", "jobs")
        run(service, new)
        inputs = service.sql_presets.persistent_inputs(stale.sql, service.workspace_tables(), (), stale.sources)
        assert inputs == stale.sources
        with pytest.raises(CdwError):
            service.sql_presets.save(replace(stale, sources=inputs))
    finally:
        service.close()
    service = DesktopService(cfg)
    try:
        summary = service.sql_presets.definitions()[stale.id]
        assert summary.sources == (SqlSource("active_jobs", old.id),)
        run(service, new)
        run(service, summary)
        rows = service.query_workspace(None, "FROM source.summary").result.rows
        assert rows[0] == ("original" if sql_source else "rhel-app-01", "jobs")
        assert service.query_workspace(None, "FROM source.jobs").result.rows == (("unrelated",),)
        assert service.sql_presets.persistent_inputs(summary.sql, service.workspace_tables(), (),
                                                     summary.sources) == summary.sources
    finally:
        service.close()


def test_rename_to_existing_input_alias_rolls_back(tmp_path):
    service = DesktopService(build_config(tmp_path))
    try:
        source = command(service, "jobs")
        query = "FROM source.jobs UNION ALL FROM source.alternate"
        inputs = (SqlSource("jobs", source.id), SqlSource("alternate", source.id))
        report = service.sql_presets.save(SqlPreset("report", "report", "report", query, inputs))
        with pytest.raises(CdwError) as exc:
            service.save_preset(replace(source, name="alternate"))
        assert exc.value.code == ErrorCode.PRESET_CONFLICT
        assert service.get_preset(source.id) == source
        assert service.sql_presets.definitions()[report.id] == report
    finally:
        service.close()


def test_restart_join_nested_sources_and_file(tmp_path):
    cfg = build_config(tmp_path)
    path = tmp_path / "test.duckdb"
    with duckdb.connect(str(path)) as db:
        db.execute('create table "host info" as select 1 as n')
    service = DesktopService(cfg)
    try:
        a = command(service, "nodes")
        b = command(service, "metrics")
        service.attach_database(path)
        table, = service.linked_tables(str(path))
        sql = f"""-- FROM missing
        WITH x AS (SELECT * FROM {a.qualified_table}), y AS (FROM x)
        SELECT hostname, n, 'FROM unused' AS txt FROM y
        JOIN source.metrics USING(hostname) CROSS JOIN {table.name}
        WHERE hostname IN (SELECT hostname FROM nodes);"""
        saved = save(service, sql)
        assert [s.table for s in saved.sources] == ["nodes", "metrics", "host info"]
        assert saved.sources[1].preset_id == b.id
        nested = save(service, "SELECT * FROM combined JOIN nodes USING(hostname)", "nested")
        assert not service.list_runs()
    finally:
        service.close()
    service = DesktopService(cfg)
    try:
        assert service.workspace_tables() == []
        assert service.sql_presets.definitions()[saved.id] == saved
        result = run(service, nested)
        assert str(path) in result.files
        assert len(service.list_runs()) == 2
        assert {t.display_name for t in result.tables} == {"nodes", "metrics", "host info", "combined", "nested"}
        data = service.query_workspace(nested.id, "SELECT n, txt FROM source.nested").result.rows
        assert data and all(row == (1, "FROM unused") for row in data)
        with pytest.raises(CdwError):
            service.delete_preset(saved.id)
        service.delete_preset(nested.id)
        service.delete_preset(saved.id)
        assert service.query_workspace(None, "from source.combined").result.rows
    finally:
        service.close()


def test_missing_file_table_releases_new_connection_before_commands(tmp_path):
    path = tmp_path / "original.duckdb"
    with duckdb.connect(str(path)) as db:
        db.execute("create table info as select 1 as n")
    service = DesktopService(build_config(tmp_path))
    try:
        command(service, "nodes")
        service.attach_database(path)
        saved = save(service, "from nodes cross join info")
        service.detach_database(path)
        with duckdb.connect(str(path)) as db:
            db.execute("drop table info")
        with pytest.raises(CdwError) as exc:
            run(service, saved)
        assert exc.value.code == ErrorCode.NOT_FOUND
        assert not service._store.linked_paths()
        assert not service.list_runs()
    finally:
        service.close()


def test_batch_outputs_follow_requested_tables_not_dependencies(tmp_path):
    service = DesktopService(build_config(tmp_path))
    try:
        jobs = command(service, "jobs")
        summary = save(service, "SELECT count(*) AS n FROM jobs", "summary")
        nested = save(service, "FROM summary", "nested")
        registry = service.sql_presets
        select = SqlSource("report", nested.id)
        direct = SqlSource("jobs", jobs.id)
        plan = registry.plan((select, direct, direct))
        assert len(plan.sources) == 1 and plan.queries[0].id == summary.id
        assert registry.run(plan).outputs == (select.qualified, direct.qualified)
        only = registry.plan((select,))
        renamed = replace(only, queries=(*only.queries[:-1], replace(only.queries[-1], table_name="new_report")))
        assert registry.run(renamed, reuse={direct.qualified}).outputs == ("memory.source.new_report",)
        assert len(service.list_runs()) == 1
        command_plan = replace(registry.plan((direct,)), sources=(replace(direct, table="alias_jobs"),))
        assert registry.run(command_plan).outputs == ("memory.source.alias_jobs",)
    finally:
        service.close()


def test_bounded_parallel_and_reuse(tmp_path, monkeypatch):
    service = DesktopService(build_config(tmp_path))
    try:
        a, b = command(service, "alpha"), command(service, "beta")
        saved = save(service, "from alpha union all from beta")
        barrier = Barrier(2, timeout=10)
        original = service._runner.run

        def synchronized(*args, **kwargs):
            barrier.wait()
            return original(*args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(service._runner, "run", synchronized)
            events = []
            run(service, saved, progress=events.append)
        assert list(dict.fromkeys(event.percent for event in events)) == [0, 33, 66, 100]
        assert len(service.list_runs()) == 2
        events.clear()
        run(service, saved, reuse={a.qualified_table, b.qualified_table}, progress=events.append)
        assert list(dict.fromkeys(event.percent for event in events)) == [0, 100]
        assert len(service.list_runs()) == 2
        cancelled = Event()
        cancelled.set()
        with pytest.raises(CdwError) as exc:
            run(service, saved, cancel=cancelled)
        assert exc.value.code == ErrorCode.CANCELLED
        with pytest.raises(CdwError):
            service.sql_presets.save(
                replace(saved, sql="select * from combined", sources=(SqlSource("combined", saved.id),)))
        with pytest.raises(CdwError):
            service.sql_presets.save(replace(saved, name="alpha"))
        original_rows = service.query_workspace(None, "from source.combined").result.rows
        service.sql_presets.save(replace(saved, sql="select missing from alpha", sources=(saved.sources[0],)))
        with pytest.raises(CdwError):
            run(service, saved, reuse={a.qualified_table})
        assert service.query_workspace(None, "from source.combined").result.rows == original_rows
    finally:
        service.close()


@pytest.mark.parametrize("sql", ["delete from source.jobs", "select 1; select 2", "select * from unknown", "from jobs"])
def test_reject_invalid_or_ambiguous_sources(sql):
    with pytest.raises(CdwError):
        resolve_query(sql, [SqlSource("jobs", "p"), SqlSource("jobs", path="jobs.db", schema="main")])


def test_collect_sql_only_and_context_edit(application, window, monkeypatch):
    page = window.page(PageId.SQL)
    first = save(window.service, "SELECT 1 AS n", "query_result")
    second = save(window.service, "SELECT 2 AS n", "second")
    page.refresh_presets(first.id)
    idle(application, window)
    tree = page.schema_tree
    tree.preset_items[second.id].setSelected(True)

    def collect(d):
        assert not d.pages and len(d.plan.queries) == 2
        assert d.form_scroll.isVisible()

    modal(application, page.collect_button.click, BatchDialog, collect)
    idle(application, window)
    assert set(tree.collected) == {first.qualified_table, second.qualified_table}
    item = tree.preset_items[first.id]
    item.setSelected(True)
    tree.preset_items[second.id].setSelected(True)
    monkeypatch.setattr(CdwCommandMenu, "exec", lambda menu, pos: menu.actions()[0])
    tree._file_menu(tree.visualItemRect(item).center())
    assert tree.selectedItems() == [item]
    assert page.sql_editor.toPlainText() == first.sql
    page.sql_editor.setPlainText("SELECT 3 AS n")
    dialog = SqlPresetDialog(page, page.sql_editor.toPlainText(), ())
    assert not hasattr(dialog, "table")
    dialog.name.setText("not valid")
    dialog._save()
    assert dialog.feedback.text() and not dialog.result()
    dialog.deleteLater()


def test_sql_preset_only_collected_under_alias_has_no_uncollected_row(application, window):
    service = window.service
    page = window.page(PageId.SQL)
    preset = save(service, "SELECT 1 AS n", "summary")
    registry = service.sql_presets
    registry.run(registry.plan((SqlSource("alias_sql", preset.id),)))
    page.refresh_presets(preset.id)
    idle(application, window)
    tree = page.schema_tree
    assert tree.groups[None].childCount() == 1
    item = tree.preset_items[preset.id]
    assert item.child(0) is tree.collected["memory.source.alias_sql"]
    assert item.text(0) == "SQL" and item.text(1) == "summary" and not item.text(2)
    assert item.child(0).text(1) == "alias_sql"
    run(service, preset)
    page.refresh_presets(preset.id)
    idle(application, window)
    assert tree.groups[None].childCount() == 1
    item = tree.preset_items[preset.id]
    assert item.childCount() == 2
    assert item is tree.collected[preset.qualified_table].parent()


@pytest.mark.parametrize("edited", [False, True])
def test_failed_batch_refreshes_only_published_tables(application, window, monkeypatch, edited):
    from cdw.ui.widgets import CdwMessageBox

    page, service = window.page(PageId.SQL), window.service
    first = save(service, "SELECT 1 AS n", "first_table")
    second = save(service, "SELECT n FROM first_table", "second_table")
    run(service, second)
    page.refresh_presets()
    idle(application, window)
    tree, tabs = page.schema_tree, page.result_tabs
    for preset in (first, second):
        tree.open_requested.emit(tree.collected[preset.qualified_table])
        idle(application, window)
    original, unchanged = tabs.table(first.qualified_table), tabs.table(second.qualified_table)
    if edited:
        assert original.proxy.setData(original.proxy.index(0, 0), "7")
        monkeypatch.setattr(CdwMessageBox, "question", lambda *args: CdwMessageBox.Yes)
    service.sql_presets.save(replace(first, sql="SELECT 2 AS new_value"))
    errors = []
    monkeypatch.setattr(window, "_show_error", errors.append)
    tree.setCurrentItem(tree.preset_items[second.id])
    page.collect()
    idle(application, window)
    assert len(errors) == 1
    assert tabs.table(second.qualified_table) is unchanged
    assert tabs.table(first.qualified_table) is None
    assert tree.collected[first.qualified_table].child(0).text(1) == "new_value"
    if edited:
        assert tabs.table("first_table") is original
        assert original.dirty and original.current_result().rows[0][0] == 7
    else:
        assert original not in tabs.retained()
    tree.open_requested.emit(tree.collected[first.qualified_table])
    idle(application, window)
    assert tabs.table(first.qualified_table).current_result().rows == ((2,),)


def test_preset_toggle_refresh_and_default_collection(application, window):
    page, service = window.page(PageId.SQL), window.service
    preset = save(service, "SELECT 1 AS n", "summary")
    registry = service.sql_presets
    registry.run(registry.plan((SqlSource("alias_sql", preset.id),)))
    page.refresh_presets(preset.id)
    idle(application, window)
    tree = page.schema_tree
    root = tree.preset_items[preset.id]
    assert root.isExpanded()
    alias = tree.collected["memory.source.alias_sql"]
    alias.setExpanded(True)
    tree.itemDoubleClicked.emit(root, 1)
    assert not root.isExpanded() and not page.sql_editor.toPlainText() and not page.result_tabs.count()
    page.refresh_tables()
    idle(application, window)
    parent = tree.preset_items[preset.id]
    assert not parent.isExpanded() and tree.currentItem() is parent

    page.collect_button.click()
    idle(application, window)
    parent = tree.preset_items[preset.id]
    assert parent.isExpanded() and parent.childCount() == 2
    assert tree.currentItem() is tree.collected[preset.qualified_table]
    assert page.collect_button.text() == "재수집" and page.edit_button.toolTip() == "속성"
    alias = tree.collected["memory.source.alias_sql"]
    assert alias.isExpanded()
    field = alias.child(0)
    tree.setCurrentItem(field)
    assert not page.collect_button.isEnabled() and not page.drop_button.isEnabled()
    page.refresh_tables()
    idle(application, window)
    alias = tree.collected["memory.source.alias_sql"]
    assert tree.currentItem() is alias.child(0) and alias.isExpanded()
    tree.setCurrentItem(alias)
    tree.itemDoubleClicked.emit(alias, 1)
    idle(application, window)
    assert tree.currentItem().isExpanded()
    assert page.result_tabs.current_pane().snapshot.title == "alias_sql"
    page.edit_button.click()
    idle(application, window)
    assert page.properties.source_key == "memory.source.alias_sql"


def test_sql_preset_ui_and_manual_multi_selection(application, window):
    page = window.page(PageId.SQL)
    service = window.service
    first, second = command(service, "first_table"), command(service, "second_table")
    page.refresh_presets(first.id)
    idle(application, window)
    page.sql_editor.setPlainText("delete from source.first_table")
    assert not page.save_sql_button.isEnabled()
    query = "SELECT * FROM memory.source.first_table UNION ALL SELECT * FROM source.second_table"
    page.sql_editor.setPlainText(query)
    assert not page.save_sql_button.isEnabled() and not page.create_task_action.isEnabled()
    for preset in (first, second):
        service.collect(preset.id)
    page.refresh_presets(first.id)
    idle(application, window)
    assert page.save_sql_button.isEnabled()

    def register(d):
        assert len(d.sources) == 2
        d.name.setText("all_hosts")

    modal(application, page.save_sql_button.click, SqlPresetDialog, register)
    idle(application, window)
    preset, = service.sql_presets.definitions().values()
    assert page.selected_preset_id == preset.id
    tree = page.schema_tree
    sources = ((first, "명령어"), (second, "명령어"), (preset, "SQL"))
    for source, kind in sources:
        item = tree.preset_items[source.id]
        assert (item.text(0), item.text(2)) == (kind, "미수집" if source is preset else "")
    assert all(not s.parameters and not s.extra_arguments for s in preset.sources)
    page.sql_editor.clear()
    page.edit_button.click()
    assert page.sql_editor.toPlainText() == query

    def collect(d):
        assert d.list.topLevelItemCount() == 2
        assert d.table.text() == "all_hosts"
        d.table.clear()
        d.list.setCurrentItem(d.list.topLevelItem(1))
        assert d.stack.currentIndex() == 1

    modal(application, page.collect_button.click, BatchDialog, collect)
    idle(application, window)
    assert len(service.list_runs()) == 4
    assert page.result_tabs.current_pane().snapshot.title == "all_hosts"
    updated = {table.name: format_time(table.updated_at) for table in tree.tables if table.updated_at}
    for source, kind in sources:
        item = tree.preset_items[source.id]
        assert (item.text(0), item.text(2)) == (kind, "")
        child = tree.collected[source.qualified_table]
        assert child.parent() is item and child.text(1) == source.name
        assert (child.text(0), child.text(2)) == ("테이블", updated[source.qualified_table])
    tree.setCurrentItem(tree.preset_items[first.id])
    tree.preset_items[second.id].setSelected(True)
    assert not page.drop_button.isEnabled() and not page.edit_button.isEnabled()
    assert page.collect_button.isEnabled()

    def manual(d):
        assert d.table is None and len(d.pages) == 2
        d.pages[0].method.setCurrentIndex(1)
        d.pages[1].table.setText("another_table")
        assert d.list.topLevelItem(1).text(0).startswith("another_table")

    modal(application, page.collect_button.click, BatchDialog, manual)
    idle(application, window)
    assert len(service.list_runs()) == 5
    assert "memory.source.another_table" in tree.collected
    assert tree.collected["memory.source.another_table"].text(0) == "테이블"


def test_aliases_independent_arguments_and_opt_in(application, window):
    service = window.service
    p = service.save_preset(template(service))
    for table, who in (("active", "alpha"), ("pending", "beta")):
        service.collect(p.id, parameters={"user": who}, table_name=table, extra_arguments=("-r",))
    page = window.page(PageId.SQL)
    page.refresh_presets(p.id)
    idle(application, window)
    page.sql_editor.setPlainText("from source.active union all from source.pending")

    def register(d):
        assert len(d.remember) == 2
        for check in d.remember.values():
            assert not check.isChecked()
            check.setChecked(True)
        d.name.setText("summary")

    modal(application, page.save_sql_button.click, SqlPresetDialog, register)
    idle(application, window)
    preset, = service.sql_presets.definitions().values()
    assert [dict(s.parameters)[p.parameters[0].id] for s in preset.sources] == ["alpha", "beta"]
    run(service, preset)
    assert service.query_workspace(None, "select who from source.summary order by who").result.rows == (("alpha",), ("beta",))

    def defaults(d):
        assert all(check.isChecked() for check in d.remember.values())
        d.remember[preset.sources[0]].setChecked(False)

    modal(application, page.save_sql_button.click, SqlPresetDialog, defaults)
    idle(application, window)
    updated = service.sql_presets.definitions()[preset.id]
    assert not updated.sources[0].parameters and not updated.sources[0].extra_arguments
    assert updated.sources[1] == preset.sources[1]
