"""Exercise the transitions between preview, task execution, and a linked worksheet."""
from dataclasses import replace
import threading

import pytest
from qtpy.QtCore import Qt

from cdw.domain.contracts import CdwError, ErrorCode, WriteMode
from cdw.domain.filtering import ColumnFilter, FilterOperator
from cdw.domain.plans import Destination, SheetUpload, TaskPlan, UploadConflict
from cdw.domain.schema import Column, DefaultKind, TableSchema
from cdw.i18n import tr
from cdw.infrastructure.plan_references import unused_sources
from cdw.ui.database_dialogs import CHANGES_ONLY, SaveDatabaseDialog
from cdw.ui.pages.base import PageId
from cdw.ui.pages.tasks import HistoryDialog
from cdw.ui.sql_tools.dialog import StepDialog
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
    window.controller.attach_database(path)
    idle(application, window)
    table = next(t for t in app.workspace_tables() if t.display_name == "items")
    sql = f"SELECT * FROM {table.name} ORDER BY id"
    page = window.page(PageId.SQL)
    page.collect()
    idle(application, window)
    pane = page.result_tabs.current_pane()
    return pane, sql, SheetUpload(target, schema.revision, 3, changes_only=True)


def test_change_upload_preserves_ids_and_resolves_new_rows(application, window, tmp_path, monkeypatch):
    pane, sql, request = linked(application, window, tmp_path)
    app = window.service
    grid = pane.source_model.grid.fill([0], [1], "updated").delete([1]).insert(2).fill([2], [1], "new")
    pane.source_model.apply(grid)
    assert app.query_workspace(None, sql).result.rows == ((10, "a"), (15, "b"), (20, "c"))
    dialog = SaveDatabaseDialog(app, window, pane=pane)
    wait_for(lambda: not dialog.destination.busy)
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
    wait_for(lambda: not dialog.destination.busy)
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
        final = ed.preview.model().result
        assert not ed.compare_button.isHidden()
        with monkeypatch.context() as guard:
            guard.setattr(app.tasks._plans, "capture", lambda *a, **k: pytest.fail("recaptured"))
            ed.compare_button.click()
            wait_for(lambda: not ed.preview_busy)
            assert ed.preview.model().result.columns == ("id", "status", "cpu")
            assert tr("plan.show_rows").format(rows=3, cols=1) in ed.status.text()
            ed.compare_button.click()
            assert ed.preview.model().result is final
            assert not ed.preview_busy
        ed.run_preview(steps=(), source=1)
        wait_for(lambda: not ed.preview_busy)
        assert ed.output_columns() == (("id", "INTEGER"),)
        assert ed.step_list.item(0).text() == ed.step_list.output_name
        assert ed.source_list.item(0).text() != ed.source_list.output_name
        editor.tabs.setCurrentIndex(1)
        assert editor.output_label.text() == tr("plan.output_summary").format(name="output", rows=3, count=1)
        monkeypatch.setattr(app.tasks, "preview_plan", lambda *a, **k: pytest.fail("recaptured"))
        editor._save()
        wait_for(lambda: not editor.saving.busy)
        assert editor.saved_task is None and "VARCHAR" in editor.feedback.text()
        editor.destination.table_combo.setCurrentText("good")
        wait_for(lambda: not editor.destination.busy)
        editor._save()
        wait_for(lambda: not editor.saving.busy)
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
    page.refresh()
    assert tr("task.stage.save") in page.status_label.text()
    assert page.run_button.text() == tr("task.retry")
    assert str(tmp_path) not in page.status_label.text()
    corrected = replace(task.plan.destination, mode=WriteMode.REPLACE)
    app.tasks.save_task(replace(task, plan=replace(task.plan, destination=corrected)))
    page.refresh()
    page.run_button.click()
    idle(application, window)
    assert page.run_button.text() == tr("tasks.page.run")
    assert tr("task.stage.save") not in page.status_label.text()
    cancelled = threading.Event()
    cancelled.set()
    with pytest.raises(CdwError) as exc:
        app.tasks.run_task(task.id, cancel=cancelled)
    assert exc.value.code == ErrorCode.CANCELLED
    runs = app.tasks.history.recent(task.id)
    assert [r["state"] for r in runs] == ["cancelled", "ok", "failed", "ok"]
    assert runs[-1]["rows"] == 2 and runs[-1]["seconds"] > 0
    assert app.tasks.history.latest()[task.id] == runs[0]
    dialog = HistoryDialog(task.name, runs, page)
    assert dialog.table.rowCount() == 4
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
    summary = window.page(PageId.SQL).results.toolbar.view_summary
    application.processEvents()
    assert not summary.isHidden()
    assert tr("sheet.filter_count").format(count=1) in summary.accessibleName()
    assert tr("sheet.sort_count").format(count=1) in summary.accessibleName()
    assert "6,000/12,000" in summary.accessibleName()
    pane.proxy.clear_filters_and_sort()
    assert summary.isHidden()
    assert pane.proxy.rowCount() == 12000 and pane.proxy.source_row(0) == 0


def test_replace_conflict_review_retry_and_refresh(application, window, tmp_path, monkeypatch):
    pane, sql, request = linked(application, window, tmp_path)
    page = window.page(PageId.SQL)
    service = window.service
    model = pane.source_model
    model.setData(model.index(0, 1), "local")
    pane.proxy.apply_filter(0, ColumnFilter(FilterOperator.EQUAL, "10"))
    upload = replace(request, target=replace(request.target, mode=WriteMode.REPLACE),
                     changes_only=False, excluded=("id",))

    def concurrent_edit(tag):
        other = service.query_workspace(None, sql)
        grid = model.grid.start(other.result).fill([2], [1], tag)
        service.upload_sheet(other, grid, None, request)

    concurrent_edit("remote")
    with pytest.raises(UploadConflict) as conflict:
        service.upload_sheet(pane.snapshot, model.grid, pane.proxy.selection(), upload)
    confirmed = replace(upload, expected=conflict.value.current)
    concurrent_edit("newer")
    with pytest.raises(UploadConflict):
        service.upload_sheet(pane.snapshot, model.grid, pane.proxy.selection(), confirmed)

    def review(box):
        button = next(b for b in box.buttons.buttons() if b.text() == tr("upload.open_latest"))
        button.click()
        return box.result()

    monkeypatch.setattr(CdwMessageBox, "exec", review)
    page.results.uploader.submit(pane.snapshot, model.grid, pane.proxy.selection(), upload)
    idle(application, window)
    latest = page.result_tabs.current_pane()
    assert latest is not pane and latest.snapshot.result.rows[2][1] == "newer"
    assert pane.dirty and model.grid.cell(0, 1) == "local"
    page.result_tabs.setCurrentWidget(pane)
    monkeypatch.setattr(CdwMessageBox, "exec", lambda box: 1)
    page.results.uploader.submit(pane.snapshot, model.grid, pane.proxy.selection(), upload)
    idle(application, window)
    assert tuple(model.grid) == tuple(service.query_workspace(None, sql).result.rows) == ((25, "local"),)
    assert not pane.dirty and not model.can_undo and not pane.proxy.has_filters_or_sort
    assert "*" not in page.result_tabs.tabText(page.result_tabs.indexOf(pane))


def test_other_destination_checked_without_replacing_open_sheet(application, window, tmp_path, monkeypatch):
    pane, sql, request = linked(application, window, tmp_path)
    app = window.service
    source = query(application, window, "SELECT 'source' AS tag")
    dialog = SaveDatabaseDialog(app, window, pane=source)
    try:
        dest = dialog.destination
        dest.path_edit.setText(request.target.path)
        dest.load("items")
        wait_for(lambda: not dest.busy)
        dest.mode_combo.setCurrentIndex(dest.mode_combo.findData(WriteMode.REPLACE))
        assert not dialog.submit_button.isEnabled()
        wait_for(lambda: dialog.submit_button.isEnabled())
        monkeypatch.setattr(CdwMessageBox, "question", lambda *_: CdwMessageBox.Yes)
        dialog._save()
        assert dialog.upload.expected.rows == 3
        grid = pane.source_model.grid.fill([1], [1], "updated")
        app.upload_sheet(pane.snapshot, grid, None, request)
        with pytest.raises(UploadConflict):
            app.upload_sheet(source.snapshot, None, None, dialog.upload)
        assert app.query_workspace(None, sql).result.rows[1][1] == "updated"
        assert tuple(source.source_model.grid) == (("source",),)
    finally:
        dialog.close()


def test_active_sheet_and_current_query_have_distinct_priority(application, window, tmp_path, monkeypatch):
    pane, sql, _ = linked(application, window, tmp_path)
    page = window.page(PageId.SQL)
    window.controller.context()
    idle(application, window)
    pane.source_model.setData(pane.source_model.index(0, 1), "local")
    page.sql_editor.clear()
    observed = []

    def inspect(dialog):
        observed.append((dialog.base.currentData(), dialog.base.currentText()))
        return 0

    monkeypatch.setattr(StepDialog, "exec", inspect)
    page.tools.configure("sort")
    assert observed == [(pane.source, "items")]
    page.sql_editor.setPlainText(f"SELECT * FROM {pane.source} ORDER BY id")
    page.tools.configure("sort")
    idle(application, window)
    assert observed[-1] == ("current_sql", tr("plan.current_sql"))


def test_source_preview_and_task_output_are_independent(application, window, sources, monkeypatch):
    task = TaskEditor(window.service.tasks, theme=window.theme)
    task.show()
    try:
        ed = task.data_editor
        ed._commit(list(sources[:2]), [], source_index=1)
        wait_for(lambda: not ed.preview_busy)
        assert ed.source_list.item(0).text() == ed.source_list.output_name
        assert ed.source_list.item(1).text() != ed.source_list.output_name

        def prepare(dialog):
            assert dialog.base.currentData() == "people"
            assert dialog.submit_button.isDefault() and dialog.submit_button.text() == tr("plan.prepare")
            assert not dialog.register_button.isHidden()
            dialog.fields["count"].setText("1")
            dialog.submit_button.click()
            return dialog.result()

        monkeypatch.setattr(StepDialog, "exec", prepare)
        ed.tools.configure("limit")
        assert "people" in ed.sql.toPlainText() and not ed.steps
        assert ed.output_name == "jobs"
        assert ed.output_rows == 3
        assert ed.compare_button.text() == tr("plan.all_steps")
        ed.compare_button.click()
        wait_for(lambda: not ed.preview_busy)
        assert ed.preview.model().result.columns == ("id", "status", "cpu")
        assert ed.output_rows == 3
    finally:
        task.reject()


def test_task_menu_creation_and_delivery(application, window, tmp_path, monkeypatch):
    from cdw.ui.result_actions import ChooseTaskDialog

    page = window.page(PageId.SQL)
    pane, _, request = linked(application, window, tmp_path)
    window.controller.context()
    idle(application, window)
    page.sql_editor.clear()
    page.task_button.click()
    assert page.task_menu.isVisible()
    assert [a.text() for a in page.task_menu.actions()] == [tr("plan.make_task"), tr("plan.send_task")]
    page.task_menu.close()
    assert page.make_task.isEnabled() and page.send_task.isEnabled()
    page.make_task.trigger()
    editor = window.page(PageId.TASKS).editor
    wait_for(lambda: not editor.data_editor.preview_busy)
    assert editor.data_editor.sources[0].path == request.target.path
    assert tuple(editor.data_editor.preview.model().result.rows) == tuple(pane.source_model.grid)
    editor.reject()
    window.show_page(PageId.SQL)
    monkeypatch.setattr(window.task_service, "result_task_choices",
                        lambda: [("skip", "no input", False), ("send", "input", True)])
    choices = []

    def inspect(dialog):
        choices.extend(dialog.task_combo.itemData(i) for i in range(dialog.task_combo.count()))
        return 0

    monkeypatch.setattr(ChooseTaskDialog, "exec", inspect)
    page.send_task.trigger()
    assert choices == ["send"]


def test_same_target_append_refreshes_rows_and_allows_next_edit(application, window, tmp_path):
    pane, sql, request = linked(application, window, tmp_path)
    page = window.page(PageId.SQL)
    upload = replace(request, changes_only=False, excluded=("id",))
    page.results.uploader.submit(pane.snapshot, None, (1,), upload)
    idle(application, window)
    assert tuple(pane.source_model.grid) == ((10, "a"), (15, "b"), (20, "c"), (25, "b"))
    pane.source_model.setData(pane.source_model.index(3, 1), "latest")
    page.results.uploader.submit(pane.snapshot, pane.output_grid(), None, replace(request, existing=4))
    idle(application, window)
    assert not pane.dirty
    assert tuple(pane.source_model.grid) == tuple(window.service.query_workspace(None, sql).result.rows)
    assert pane.source_model.grid[3] == (25, "latest")


def test_partial_snapshot_detects_changes_outside_query(application, window, tmp_path):
    pane, sql, request = linked(application, window, tmp_path)
    service = window.service
    partial = service.query_workspace(None, sql + " LIMIT 1")
    assert not partial.whole_table
    grid = pane.source_model.grid.fill([2], [1], "outside")
    service.upload_sheet(pane.snapshot, grid, None, request)
    upload = replace(request, target=replace(request.target, mode=WriteMode.REPLACE),
                     changes_only=False, excluded=("id",))
    with pytest.raises(UploadConflict):
        service.upload_sheet(partial, None, None, upload)
    assert tuple(service.query_workspace(None, sql).result.rows) == ((10, "a"), (15, "b"), (20, "outside"))


def test_task_actions_require_reusable_inputs(application, window, tmp_path):
    page = window.page(PageId.SQL)
    query(application, window, "SELECT 1 AS example")
    assert not page.make_task.isEnabled() and page.send_task.isEnabled()
    for sql in ("SELECT * FROM range(3)", "WITH v AS (SELECT 1) SELECT * FROM v",
                "SELECT 'FROM jobs' AS example"):
        page.sql_editor.setPlainText(sql)
        assert page.save_sql_button.isEnabled()
        assert not page.create_task_action.isEnabled()
    _, _, request = linked(application, window, tmp_path)
    window.controller.context()
    idle(application, window)
    name = next(t.quoted_name for t in page.table_tree.tables if t.origin.path == request.target.path)
    page.sql_editor.setPlainText(f"WITH v AS (SELECT * FROM {name}) SELECT * FROM v")
    assert page.create_task_action.isEnabled()
    page.sql_editor.appendPlainText("JOIN missing ON true")
    assert not page.save_sql_button.isEnabled()
    assert not page.create_task_action.isEnabled()
