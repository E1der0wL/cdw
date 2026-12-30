"""Exercise the transitions between preview, task execution, and a linked worksheet."""
from dataclasses import replace
import threading

import pytest
from qtpy.QtCore import Qt

from cdw.domain.contracts import CdwError, ErrorCode, WriteMode
from cdw.domain.filtering import ColumnFilter, FilterOperator
from cdw.domain.plans import Destination, SheetUpload, TaskPlan
from cdw.domain.schema import Column, DefaultKind, TableSchema
from cdw.i18n import tr
from cdw.infrastructure.plan_references import unused_sources
from cdw.ui.database_dialogs import CHANGES_ONLY, SaveDatabaseDialog
from cdw.ui.pages.base import PageId
from cdw.ui.pages.tasks import HistoryDialog
from cdw.ui.task_editor import TaskEditor
from cdw.ui.widgets import CdwMessageBox
from test_result_workflow_ui import application, idle, query, window
from test_table_schema import service, upload
from test_task_plans import save_task, sources, sql_plan, wait_for


def linked(application, window, tmp_path):
    app = window.service
    path = app.create_database(tmp_path / "items.duckdb")
    schema = app.save_schema(path, TableSchema("items", (
        Column("id", "BIGINT", primary_key=True, default_kind=DefaultKind.AUTO, start=10, increment=5),
        Column("tag", "VARCHAR", required=True))))
    target = Destination(path, "items", table_id=schema.table_id)
    upload(app, target, "SELECT * FROM (VALUES ('a'), ('b'), ('c')) t(tag)")
    app.attach_database(path)
    table = next(t for t in app.workspace_tables() if t.display_name == "items")
    sql = f"SELECT * FROM {table.name} ORDER BY id"
    pane = query(application, window, sql)
    return pane, sql, SheetUpload(target, schema.revision, 3, changes_only=True)


def test_change_upload_preserves_ids_and_resolves_new_rows(application, window, tmp_path, monkeypatch):
    pane, sql, request = linked(application, window, tmp_path)
    app = window.service
    grid = pane.source_model.grid.fill([0], [1], "updated").delete([1]).insert(2).fill([2], [1], "new")
    pane.source_model.apply(grid)
    assert app.query_workspace(None, sql).result.rows == ((10, "a"), (15, "b"), (20, "c"))
    dialog = SaveDatabaseDialog(app, window, pane=pane)
    assert dialog.destination.mode_combo.currentData() == CHANGES_ONLY
    assert not dialog.issue
    prompts = []
    monkeypatch.setattr(CdwMessageBox, "question", lambda _, title, text: prompts.append(text) or CdwMessageBox.Yes)
    dialog._save()
    assert prompts and dialog.upload == request
    saved = app.upload_sheet(pane.snapshot, grid, None, dialog.upload)
    assert tuple(saved.result.rows) == ((10, "updated"), (20, "c"), (25, "new"))
    assert tuple(saved.result.rows) == tuple(app.query_workspace(None, sql).result.rows)
    dialog.close()


def test_change_upload_rejects_id_edits_and_stale_rows(application, window, tmp_path):
    pane, sql, request = linked(application, window, tmp_path)
    app = window.service
    grid = pane.source_model.grid
    with pytest.raises(CdwError) as exc:
        app.upload_sheet(pane.snapshot, grid.fill([0], [0], 999), None, request)
    assert exc.value.details == tr("upload.auto_locked")
    other = app.query_workspace(None, sql)
    app.upload_sheet(other, grid.start(other.result).fill([0], [1], "other"), None, request)
    with pytest.raises(CdwError):
        app.upload_sheet(pane.snapshot, grid.fill([0, 1], [1], "stale"), None, request)
    assert tuple(app.query_workspace(None, sql).result.rows) == ((10, "other"), (15, "b"), (20, "c"))


def test_filtered_upload_confirms_scope_regenerates_ids_and_rechecks_count(application, window, tmp_path, monkeypatch):
    pane, sql, request = linked(application, window, tmp_path)
    app = window.service
    pane.source_model.setData(pane.source_model.index(0, 1), "hidden")
    pane.proxy.apply_filter(0, ColumnFilter(FilterOperator.EQUAL, "15"))
    dialog = SaveDatabaseDialog(app, window, pane=pane)
    assert dialog.issue == tr("upload.hidden")
    mode = dialog.destination.mode_combo
    mode.setCurrentIndex(mode.findData(WriteMode.REPLACE))
    assert tr("upload.filtered") in dialog.summary.text()
    assert tr("upload.replaced") in dialog.summary.text()
    monkeypatch.setattr(CdwMessageBox, "question", lambda *_: CdwMessageBox.No)
    dialog._save()
    assert not dialog.result()
    monkeypatch.setattr(CdwMessageBox, "question", lambda *_: CdwMessageBox.Yes)
    dialog._save()
    assert dialog.result() and dialog.upload.excluded == ("id",)
    app.upload_sheet(pane.snapshot, pane.output_grid(), pane.proxy.selection(), dialog.upload)
    assert tuple(app.query_workspace(None, sql).result.rows) == ((25, "b"),)
    with pytest.raises(CdwError) as exc:
        app.upload_sheet(pane.snapshot, None, None, dialog.upload)
    assert exc.value.details == tr("upload.stale")
    dialog.close()


def test_final_step_and_unused_sources(sources):
    plan = sql_plan(sources, "WITH people AS (SELECT * FROM jobs) SELECT * FROM people")
    assert unused_sources(plan) == ("people", "updates")
    disabled = dict(kind="sql", name="next_step", input="output", sql="FROM updates", enabled=False)
    assert unused_sources(replace(plan, steps=(*plan.steps, disabled))) == ("people", "updates")
    assert unused_sources(sql_plan(sources, "SELECT * FROM query_table('jobs')")) == ()


def test_editor_checks_final_output_without_recapture(application, window, sources, tmp_path, monkeypatch):
    app = window.service
    path = app.create_database(tmp_path / "output.duckdb")
    app.save_schema(path, TableSchema("bad", (Column("id", "VARCHAR"),)))
    app.save_schema(path, TableSchema("good", (Column("id", "BIGINT"),)))
    plan = replace(sql_plan(sources, "SELECT id FROM jobs"), destination=Destination(path, "bad"))
    editor = TaskEditor(app.tasks, save_task(plan), theme=window.theme)
    editor.show()
    try:
        ed = editor.data_editor
        wait_for(lambda: not ed.preview_busy)
        assert tr("plan.final_name").format(name="output") in ed.status.text()
        assert "people" in ed.status.text()
        ed.run_preview(steps=(), source=1)
        wait_for(lambda: not ed.preview_busy)
        assert ed.output_columns() == (("id", "INTEGER"),)
        monkeypatch.setattr(app.tasks, "preview_plan", lambda *a, **k: pytest.fail("recaptured"))
        editor._save()
        assert editor.saved_task is None and "VARCHAR" in editor.feedback.text()
        editor.destination.table_combo.setCurrentText("good")
        editor._save()
        assert editor.saved_task, editor.feedback.text()
    finally:
        editor.reject()


def test_history_persists_row_count_and_failed_runs(application, window, sources, tmp_path):
    app = window.service
    path = app.create_database(tmp_path / "history.duckdb")
    app.save_schema(path, TableSchema("outcome", (Column("id", "INTEGER", primary_key=True),)))
    plan = replace(sql_plan(sources[:1], "SELECT DISTINCT id FROM jobs"), destination=Destination(path, "outcome"))
    task = app.tasks.save_task(save_task(plan))
    window.show_page(PageId.TASKS)
    page = window.page(PageId.TASKS)
    page.table.selectRow(0)
    page.run_button.click()
    idle(application, window)
    assert page.history_button.isEnabled()
    assert "outcome" in page.table.item(0, 4).text()
    assert tr("task.history_ok") in page.table.item(0, 5).text()
    with pytest.raises(CdwError):
        app.tasks.run_task(task.id)
    cancelled = threading.Event()
    cancelled.set()
    with pytest.raises(CdwError) as exc:
        app.tasks.run_task(task.id, cancel=cancelled)
    assert exc.value.code == ErrorCode.CANCELLED
    runs = app.tasks.history.recent(task.id)
    assert [r["state"] for r in runs] == ["cancelled", "failed", "ok"]
    assert runs[-1]["rows"] == 2 and runs[-1]["seconds"] > 0
    assert app.tasks.history.latest()[task.id] == runs[0]
    dialog = HistoryDialog(task.name, runs, page)
    assert dialog.table.rowCount() == 3
    dialog.close()


def test_filter_sort_and_choices_run_off_gui_thread(application, window, monkeypatch):
    from cdw.ui import result_table
    pane = query(application, window, "select i AS id, i % 2 AS flag from range(12000) t(i)")
    threads = []
    for name in ("ordered_rows", "column_choices"):
        original = getattr(result_table, name)

        def worker(*args, fn=original):
            threads.append(threading.get_ident())
            return fn(*args)

        monkeypatch.setattr(result_table, name, worker)
    pane.open_filter(1)
    idle(application, window)
    assert len(pane.filter_popup.values) == 2
    pane.filter_popup.close()
    pane.proxy.sort(0, Qt.DescendingOrder)
    idle(application, window)
    pane.proxy.apply_filter(1, ColumnFilter(FilterOperator.EQUAL, "0"))
    idle(application, window)
    assert pane.proxy.rowCount() == 6000 and pane.proxy.source_row(0) == 11998
    assert len(threads) == 3 and threading.get_ident() not in threads
    pane.proxy.clear_filters_and_sort()
    assert pane.proxy.rowCount() == 12000 and pane.proxy.source_row(0) == 0
