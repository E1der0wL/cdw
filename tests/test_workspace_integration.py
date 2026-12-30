"""End-to-end boundaries between the data editor, saved definitions and tasks."""
from dataclasses import replace

import duckdb
import pytest

from cdw.config import build_config
from cdw.desktop import DesktopService
from cdw.domain.contracts import CdwError, WriteMode
from cdw.domain.plans import Destination, PlanSource, TaskPlan
from cdw.domain.schema import Column, TableSchema
from cdw.domain.sheets import Grid
from cdw.domain.workspace import EditorSheet
from cdw.ui.main_window import MainWindow
from cdw.ui.pages.base import PageId
from cdw.ui.plan_editor import SourcePicker
from cdw.ui.result_actions import ResultActionDialog
from cdw.ui.widgets import CdwLineEdit
from test_result_workflow_ui import application, idle, modal, query, window
from test_sql_presets import command, run, save
from test_table_schema import service, upload
from test_task_plans import save_task, wait_for


def tables(service, tmp_path):
    path = service.create_database(tmp_path / "data.duckdb")
    jobs, history = [service.save_schema(path, TableSchema(n, (Column("id", "INTEGER"),)))
                     for n in ("jobs", "history")]
    upload(service, Destination(path, "jobs"), "SELECT 42 AS id")
    return path, jobs, history


def test_rename_follows_references_and_rejects_reused_name(service, tmp_path):
    path, jobs, history = tables(service, tmp_path)
    source = PlanSource("src", path=path, schema="main", table="jobs")
    dest = Destination(path, "history", mode=WriteMode.REPLACE)
    task = service.tasks.save_task(save_task(TaskPlan((source,), destination=dest)))
    service.attach_database(path)
    table = next(t for t in service.workspace_tables() if t.display_name == "jobs")
    report = save(service, f"SELECT jobs.id, 'jobs' AS label FROM {table.name}")
    for original, name in ((jobs, "queue"), (history, "archive")):
        new = service.save_schema(path, replace(original, name=name), original)
        assert new.table_id == original.table_id and new.revision != original.revision
        service.save_schema(path, TableSchema(original.name, original.columns))
        upload(service, Destination(path, original.name), "SELECT 999 AS id")
    run(service, service.sql_presets.definitions()[report.id])
    assert service.query_workspace(None, "FROM memory.source.combined").result.rows[0] == (42, "jobs")
    service.tasks.run_task(task.id)
    with pytest.raises(CdwError):
        service.tasks.save_task(task)
    with pytest.raises(CdwError):
        upload(service, task.plan.destination, "SELECT 10 AS id")
    service.detach_database(path)
    with duckdb.connect(path) as db:
        assert db.execute("FROM archive").fetchall() == [(42,)]
        assert db.execute("FROM history").fetchall() == [(999,)]
        db.execute("DROP TABLE archive")
    service.save_schema(path, TableSchema("archive", history.columns))
    upload(service, Destination(path, "archive"), "SELECT 777 AS id")
    with pytest.raises(CdwError):
        service.tasks.run_task(task.id)
    with duckdb.connect(path) as db:
        assert db.execute("FROM archive").fetchall() == [(777,)]


def test_unused_source_and_unreachable_step_skipped(service, tmp_path):
    path, *_ = tables(service, tmp_path)
    sources = tuple(PlanSource(n, path=path, schema="main", table=n) for n in ("jobs", "absent"))
    steps = (dict(kind="sql", name="skip", input="absent", sql="FROM absent"),
             dict(kind="sql", name="outcome", input="skip", sql="FROM jobs"),
             dict(kind="sql", name="off", input="outcome", enabled=False, sql="FROM absent"))
    task = service.tasks.save_task(save_task(TaskPlan(sources, steps, destination=Destination(path, "history"))))
    assert service.tasks.preview_plan(task.plan, final_only=True)[0].rows[0] == (42,)
    service.tasks.run_task(task.id)
    with duckdb.connect(path) as db:
        assert db.execute("FROM history").fetchall() == [(42,)]


def test_sql_preset_as_task_source_and_reopen(tmp_path):
    config = build_config(tmp_path)
    app = DesktopService(config)
    try:
        command(app, "nodes")
        save(app, "WITH nodes AS (SELECT 0 AS id) SELECT hostname FROM memory.source.nodes", "node_list")
        report = save(app, "SELECT count(*) AS n FROM node_list", "summary")
        path = app.create_database(tmp_path / "history.duckdb")
        app.save_schema(path, TableSchema("counts", (Column("n", "BIGINT"),)))
        plan = TaskPlan((PlanSource("src", preset_id=report.id),), destination=Destination(path, "counts"))
        task = app.tasks.save_task(save_task(plan))
        with pytest.raises(CdwError):
            app.delete_preset(report.id)
    finally:
        app.close()
    app = DesktopService(config)
    try:
        app.tasks.run_task(task.id)
        assert not app.workspace_tables()
        with duckdb.connect(path) as db:
            assert db.execute("FROM counts").fetchall() == [(5,)]
    finally:
        app.close()


def test_named_sheet_dml_join_structural_edits_and_cleanup(service, tmp_path):
    path, *_ = tables(service, tmp_path)
    service.attach_database(path)
    name = next(t.name for t in service.workspace_tables() if t.display_name == "jobs")
    snap = service.run_editor_sql(None, f"FROM {name}")
    grid = Grid.start(snap.result).rename(0, "new_id").fill([0], [0], "11")
    rhs = service.run_editor_sql(None, "SELECT 11 AS id, 23 AS new_value")
    sheets = (EditorSheet("jobs", snap, grid), EditorSheet("other result", rhs, Grid.start(rhs.result)))

    def execute(sql):
        return service.run_editor_sql(None, sql, sheets=sheets)

    sql = 'SELECT j.new_id, o.new_value FROM jobs j JOIN "other result" o ON j.new_id=o.id'
    assert execute(sql).result.rows[0] == (11, 23)
    assert execute(f"FROM {name}").result.rows[0] == (42,)
    assert service.workspace_columns(None, sql, sheets=sheets) == {"new_id": "INTEGER", "new_value": "INTEGER"}
    changed = execute('UPDATE jobs SET new_id = (SELECT new_value FROM "other result")')
    assert changed.grid[0] == (23,) and changed.snapshot.id == snap.id
    assert execute("INSERT INTO jobs VALUES (9)").grid[:] == ((11,), (9,))
    with pytest.raises(CdwError):
        execute(f"DELETE FROM {name}")
    with pytest.raises(CdwError):
        execute("FROM jobs SELECT missing")
    with pytest.raises(CdwError):
        service.run_editor_sql(None, "FROM jobs")
    with pytest.raises(CdwError):
        service.sql_presets.task_plan(sql, service.workspace_tables(), sheets)
    assert execute(sql).result.rows[0] == (11, 23)


def test_sql_to_task_draft_and_picker(application, window):
    page, app = window.page(PageId.SQL), window.service
    command(app, "nodes")
    preset = save(app, "FROM nodes", "report")
    page.refresh_presets()
    idle(application, window)
    sql = "SELECT count(*) AS total FROM memory.source.report"
    page.sql_editor.setPlainText(sql)
    page.create_task_action.trigger()
    task_page = window.page(PageId.TASKS)
    editor = task_page.editor
    data = editor.data_editor
    wait_for(lambda: not data.preview_busy)
    assert data.validated and data.preview.model().result.rows[0] == (5,)
    assert data.sources[0].preset_id == preset.id and len(data.steps) == 1
    picker = SourcePicker(app.tasks, data.sources[0], data)
    assert picker.preset_combo.currentData() == preset.id and picker.inputs is None
    picker._run()
    assert picker.selected().preset_id == preset.id
    picker.deleteLater()
    assert not app.tasks.list_tasks()
    editor.reject()
    window.show_page(PageId.SQL)
    assert page.sql_editor.toPlainText() == sql


def test_draft_and_sheet_name(application, window):
    page = window.page(PageId.SQL)
    pane = query(application, window, "SELECT 1 AS id")
    tabs = page.result_tabs
    modal(application, lambda: tabs.rename_sheet(0), ResultActionDialog,
          lambda d: d.findChild(CdwLineEdit).setText("local"))
    assert ("local",) in page.sql_editor.catalog.tables
    page.sql_editor.setPlainText("UPDATE local SET id=2")
    page.run_query()
    idle(application, window)
    assert pane.source_model.grid[0] == (2,)
    page.undo_button.click()
    page.sql_editor.setPlainText("SELECT 777 AS unsaved")
    page.results.close_result_tab(0)
    idle(application, window)
    assert page.sql_editor.toPlainText() == "SELECT 777 AS unsaved"
    assert not page.drafts.settings.contains("sql/drafts")
    assert ("local",) not in page.sql_editor.catalog.tables


def test_draft_restore_opt_in(application, tmp_path):
    for index in range(3):
        app = DesktopService(build_config(tmp_path))
        window = MainWindow(app)
        try:
            window.show()
            idle(application, window)
            page = window.page(PageId.SQL)
            assert page.sql_editor.toPlainText() == ("SELECT 7" if index == 1 else "")
            if index == 0:
                page.drafts.persist.setChecked(True)
                page.sql_editor.setPlainText("SELECT 7")
            elif index == 1:
                page.drafts.persist.setChecked(False)
        finally:
            window.close()
            app.close()
