"""End-to-end boundaries between the data editor, saved definitions and tasks."""
from contextlib import closing
from dataclasses import replace
from uuid import uuid4

import duckdb
import pytest

from cdw.config import build_config
from cdw.desktop import DesktopService
from cdw.domain.contracts import CdwError, ErrorCode, WriteMode
from cdw.domain.plans import Destination, PlanSource, TaskPlan
from cdw.domain.schema import Column, TableSchema
from cdw.domain.sheets import Grid
from cdw.domain.sql_presets import SqlPreset, SqlSource
from cdw.domain.workspace import EditorSheet
from cdw.ui.main_window import MainWindow
from cdw.ui.pages.base import PageId
from cdw.ui.plan.sources import SourcePicker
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
    run(app, preset)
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


def test_automatic_names_and_explicit_collisions(application, window):
    service = window.service
    jobs = command(service, "jobs")
    picker = SourcePicker(service.tasks, None, window, taken={"jobs", "jobs_2"})
    for invalid in ("Bad alias", "jobs"):
        picker.alias_edit.setText(invalid)
        picker._run()
        assert not picker.result() and picker.feedback.text()
    picker.alias_edit.clear()
    picker._run()
    assert picker.selected().alias == "jobs_3"

    page = window.page(PageId.SQL)
    page.refresh_presets(jobs.id)
    idle(application, window)
    page.collect_button.click()
    idle(application, window)
    query(application, window, "SELECT hostname FROM memory.source.jobs LIMIT 1")
    tabs = page.result_tabs
    assert tabs.tabText(1) == "jobs_2"
    assert query(application, window, "SELECT count(*) FROM jobs_2").current_result().rows == ((1,),)

    def choose_name(dialog):
        edit = dialog.findChild(CdwLineEdit)
        for invalid in ("jobs", "jobs (2)", "9jobs"):
            edit.setText(invalid)
            dialog.submit_button.click()
            assert dialog.isVisible() and dialog.feedback.text()
        edit.setText("local_jobs")

    modal(application, lambda: tabs.rename_sheet(1), ResultActionDialog, choose_name)
    assert tabs.tabText(1) == "local_jobs"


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
    assert ("local",) in page.sql_editor.catalog.tables
    assert page.result_tabs.table("local") is pane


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


def test_locked_metadata_does_not_rename_duckdb(service, tmp_path, monkeypatch):
    path, jobs, _ = tables(service, tmp_path)
    monkeypatch.setattr(service.database, "TIMEOUT_SECONDS", 0.05)
    with service.database.connect() as reader:
        reader.execute("BEGIN")
        reader.execute("SELECT id FROM workspace_tasks").fetchall()
        with pytest.raises(CdwError):
            service.save_schema(path, replace(jobs, name="queue"), jobs)
    assert service.table_schema(path, "jobs") == jobs


def test_reconcile_rename_after_interrupted_metadata_commit(service, tmp_path, monkeypatch):
    path, jobs, _ = tables(service, tmp_path)
    src = PlanSource("src", path=path, schema="main", table="jobs")
    task = service.tasks.save_task(save_task(TaskPlan((src,), destination=Destination(path, "history"))))
    service.attach_database(path)
    table = next(t for t in service.workspace_tables() if t.display_name == "jobs")
    report = save(service, f"SELECT * FROM {table.name}")
    save_schema = service._store.save_schema

    def interrupted(*args):
        save_schema(*args)
        raise RuntimeError("simulated interruption")

    with monkeypatch.context() as scope:
        scope.setattr(service._store, "save_schema", interrupted)
        with pytest.raises(RuntimeError, match="interruption"):
            service.save_schema(path, replace(jobs, name="queue"), jobs)
    service.detach_database(path)
    with closing(DesktopService(service.config)) as reopened:
        reopened.recover()
        reopened.recover()
        assert reopened.tasks.get_task(task.id).plan.sources[0].table == "queue"
        assert reopened.sql_presets.definitions()[report.id].sources[0].table == "queue"
        reopened.tasks.run_task(task.id)


def test_history_setting_requires_confirmation_before_trimming(application, window, monkeypatch):
    from cdw.ui.widgets import CdwMessageBox

    window.show_page(PageId.SETTINGS)
    settings = window.page(PageId.SETTINGS)
    combo = settings.history_combo
    wait_for(combo.isEnabled)
    assert combo.currentData() == 0
    monkeypatch.setattr(CdwMessageBox, "question", lambda *_: CdwMessageBox.No)
    combo.setCurrentIndex(combo.findData(1000))
    assert combo.currentData() == 0 and window.service.history_retention.limit() == 0
    monkeypatch.setattr(CdwMessageBox, "question", lambda *_: CdwMessageBox.Yes)
    combo.setCurrentIndex(combo.findData(1000))
    wait_for(combo.isEnabled)
    assert combo.currentData() == 1000 and window.service.history_retention.limit() == 1000


@pytest.mark.parametrize("recreate", [False, True])
def test_stale_source_drafts_cannot_undo_rename(service, tmp_path, recreate):
    path, jobs, _ = tables(service, tmp_path)
    service.attach_database(path)
    table = next(t for t in service.workspace_tables() if t.display_name == "jobs")
    sql = f"SELECT * FROM {table.name}"
    inputs = service.sql_presets.discover(sql, service.workspace_tables())
    draft = SqlPreset(str(uuid4()), "report", "report", sql, inputs)
    plan = service.sql_presets.plan_from_inputs(sql, inputs)
    task = save_task(replace(plan, destination=Destination(path, "history")))
    saved = service.sql_presets.save(draft)
    original = service.tasks.save_task(task)
    service.save_schema(path, replace(jobs, name="queue"), jobs)
    if recreate:
        service.save_schema(path, TableSchema("jobs", jobs.columns))
        upload(service, Destination(path, "jobs"), "SELECT 999 AS id")
    for save_definition, stale in ((service.tasks.save_task, original), (service.sql_presets.save, saved),
                                   (service.tasks.save_task, task), (service.sql_presets.save, draft)):
        with pytest.raises(CdwError) as error:
            save_definition(replace(stale, name="edited"))
        assert error.value.code == (ErrorCode.SCHEMA_MISMATCH if recreate else ErrorCode.NOT_FOUND)
    updated = service.sql_presets.definitions()[saved.id]
    assert updated.sources[0].table == "queue"
    assert service.tasks.get_task(original.id).plan.sources[0].table == "queue"
    run(service, updated)
    assert service.query_workspace(None, "FROM memory.source.report").result.rows[0] == (42,)
    service.tasks.run_task(original.id)
    assert service.read_database(path, "main", "history", None).rows[0] == (42,)


@pytest.mark.parametrize("schema", ["main", "analytics"])
def test_missing_file_input_without_identity_cannot_be_saved(service, tmp_path, schema):
    path, _, _ = tables(service, tmp_path)
    source = PlanSource("src", path=path, schema=schema, table="gone")
    task = save_task(TaskPlan((source,), destination=Destination(path, "history")))
    item = SqlSource("gone", path=path, schema=schema)
    report = SqlPreset(str(uuid4()), "report", "report", f"FROM {item.qualified}", (item,))
    for save_definition, draft in ((service.tasks.save_task, task), (service.sql_presets.save, report)):
        with pytest.raises(CdwError) as error:
            save_definition(draft)
        assert error.value.code == ErrorCode.NOT_FOUND
    assert not service.sql_presets.definitions() and not service.tasks.list_tasks()


@pytest.mark.parametrize("form", ["qualified", "mixed", "cte", "alias", "correlated", "nested", "reserved"])
def test_same_table_names_across_databases_keep_distinct_inputs(service, tmp_path, form):
    names = []
    for number in (1, 2):
        path = service.create_database(tmp_path / f"source_{number}.duckdb")
        service.save_schema(path, TableSchema("jobs", (Column("id", "INTEGER"),)))
        upload(service, Destination(path, "jobs"), f"SELECT {number} AS id")
        service.attach_database(path)
        names.append(service.linked_tables(path)[0].name)
    a, b = names
    sql = {
        "qualified": f"SELECT {a}.id AS x, {b}.id AS y FROM {a} JOIN {b} ON {a}.id < {b}.id",
        "mixed": f"SELECT jobs_2.id AS x, {b}.id AS y FROM {a} AS jobs_2 CROSS JOIN {b}",
        "cte": f"WITH jobs AS (SELECT 3 AS id) SELECT {a}.id AS x, {b}.id AS y, c.id AS z "
               f"FROM {a} CROSS JOIN {b} CROSS JOIN jobs c",
        "alias": f"SELECT a.id AS x, b.id AS y FROM {a} AS a CROSS JOIN {b} AS b",
        "correlated": f"SELECT {a}.id AS x, (SELECT {b}.id FROM {b} WHERE {a}.id < {b}.id) AS y FROM {a}",
        "nested": f"SELECT {a}.id AS x, (SELECT jobs.id FROM {b} WHERE {a}.id < jobs.id) AS y FROM {a}",
        "reserved": f"SELECT {a}.id AS x, {b}.id AS y, jobs_2.id AS z FROM {a} CROSS JOIN {b} "
                    f"CROSS JOIN (SELECT 3 AS id) jobs_2",
    }[form]
    expected = service.query_workspace(None, sql).result.rows[0]
    plan = service.sql_presets.task_plan(sql, service.workspace_tables())
    preview = service.tasks.preview_plan(plan, final_only=True)[0]
    assert preview.rows[0] == expected


def test_editing_source_does_not_automatically_select_replacement(application, window, tmp_path):
    service = window.service
    path, jobs, _ = tables(service, tmp_path)
    old = PlanSource("src", path=path, schema="main", table=jobs.name, table_id=jobs.table_id)
    service.save_schema(path, replace(jobs, name="queue"), jobs)
    replacement = service.save_schema(path, TableSchema("jobs", jobs.columns))
    picker = SourcePicker(service.tasks, old, window.page(PageId.SQL))
    try:
        wait_for(lambda: not picker.lookup.busy)
        assert picker.table_combo.currentIndex() == -1 and picker.feedback.text()
        picker.table_combo.setCurrentText("main.jobs")
        picker._run()
        assert picker.selected().table_id == replacement.table_id
    finally:
        picker.deleteLater()


def test_rename_guard_prevents_racing_file_definitions(service, tmp_path):
    path, jobs, _ = tables(service, tmp_path)
    service.attach_database(path)
    table = next(t for t in service.workspace_tables() if t.display_name == "jobs")
    report = save(service, f"FROM {table.name}")
    task = save_task(TaskPlan((PlanSource("jobs", path=path, schema="main", table="jobs"),),
                              destination=Destination(path, "history")))
    with service.metadata.renames.guard():
        for save_definition, draft in ((service.tasks.save_task, task), (service.sql_presets.save, report)):
            with pytest.raises(CdwError) as error:
                save_definition(replace(draft, name="racing"))
            assert error.value.code == ErrorCode.PROFILE_BUSY
    assert not service.tasks.list_tasks()
    assert service.sql_presets.definitions()[report.id] == report
    assert service.tasks.save_task(task).plan.sources[0].table_id == jobs.table_id


def test_repeated_file_sources_share_one_validation_and_external_views_work(service, tmp_path, monkeypatch):
    path = tmp_path / "unmanaged.duckdb"
    with duckdb.connect(str(path)) as db:
        db.execute("CREATE TABLE events AS SELECT 7 AS id")
        db.execute("CREATE VIEW report AS SELECT * FROM events")
    service.attach_database(path)
    seen = []
    lookup = service._store.source_tables

    def inspect(path, **options):
        seen.append(path)
        return lookup(path, **options)

    monkeypatch.setattr(service._store, "source_tables", inspect)
    preset = save(service, "SELECT events.id FROM events JOIN report USING (id)")
    assert seen == [str(path)]
    run(service, preset)
    assert service.query_workspace(None, "FROM memory.source.combined").result.rows[0] == (7,)


@pytest.mark.parametrize("column", ["jobs.id", "jobs.*"])
def test_ambiguous_qualifier_never_defaults_to_first_database(service, tmp_path, column):
    sources = [SqlSource("jobs", path=str(tmp_path / filename), schema="main")
               for filename in ("first.duckdb", "second.duckdb")]
    sql = f"SELECT {column} FROM {sources[0].qualified} CROSS JOIN {sources[1].qualified}"
    with pytest.raises(CdwError) as ambiguous:
        service.sql_presets.plan_from_inputs(sql, sources)
    assert ambiguous.value.code == ErrorCode.INVALID_QUERY


def test_saved_join_task_survives_both_tables_being_renamed(service, tmp_path):
    tables_to_rename = []
    for number in (1, 2):
        path = service.create_database(tmp_path / f"db_{number}.duckdb")
        schema = service.save_schema(path, TableSchema("jobs", (Column("id", "INTEGER"),)))
        upload(service, Destination(path, "jobs"), f"SELECT {number} AS id")
        service.attach_database(path)
        tables_to_rename.append((path, schema, service.linked_tables(path)[0].name))
    a, b = (name for _, _, name in tables_to_rename)
    preset = save(service, f"SELECT {a}.id AS x, {b}.id AS y FROM {a} JOIN {b} ON {a}.id < {b}.id")
    target = service.create_database(tmp_path / "output.duckdb")
    service.save_schema(target, TableSchema("saved", (Column("x", "INTEGER"), Column("y", "INTEGER"))))
    plan = TaskPlan((PlanSource("src", preset_id=preset.id),), destination=Destination(target, "saved"))
    task = service.tasks.save_task(save_task(plan))
    service.tasks.run_task(task.id)
    for path, schema, _ in tables_to_rename:
        service.save_schema(path, replace(schema, name="queue"), schema)
        run(service, service.sql_presets.definitions()[preset.id])
        assert service.query_workspace(None, "FROM memory.source.combined").result.rows[0] == (1, 2)
        service.tasks.run_task(task.id)
    assert list(service.read_database(target, "main", "saved", None).rows) == [(1, 2)] * 3
