"""SQL authoring on live workspace tables, without running the draft."""
from dataclasses import replace

import duckdb
import pytest
from qtpy.QtCore import Qt
from qtpy.QtTest import QTest

from cdw.domain.contracts import CdwError
from cdw.i18n import tr
from cdw.ui.pages.base import PageId
from cdw.ui.sql_tools.dialog import KINDS, StepDialog
from helpers import make_preset
from test_result_workflow_ui import application, idle, query, window


def helper(app, window, monkeypatch, kind, fill):
    page = window.page(PageId.SQL)
    previous = page.result_tabs.count()
    submitted = []

    def submit(dialog):
        fill(dialog)
        dialog.submit_button.click()
        submitted.append((dialog.kind, dialog.step, dialog.feedback.text()))
        return dialog.result()

    with monkeypatch.context() as patch:
        patch.setattr(StepDialog, "exec", submit)
        if kind in page.sql_panel.buttons:
            QTest.mouseClick(page.sql_panel.buttons[kind], Qt.LeftButton)
        else:
            next(a for a in page.sql_panel.menu.actions() if a.text() == KINDS[kind]).trigger()
        idle(app, window)
    assert submitted and submitted[0][0] == kind and submitted[0][1], (submitted, window.log_bar.message_label.text())
    assert page.result_tabs.count() == previous
    return page.sql_editor.toPlainText()


def test_long_drafts_debounce_off_thread_and_ignore_old_result(application, window, monkeypatch):
    from threading import Event, get_ident
    from test_task_plans import wait_for

    page = window.page(PageId.SQL)
    editor, status = page.sql_editor, page.readiness
    owner = get_ident()
    calls = []
    started, release, finished = Event(), Event(), Event()
    original = status._analyze

    def analyze(sql):
        calls.append((sql, get_ident()))
        if "slow" in sql:
            started.set()
            release.wait(5)
            finished.set()
        return original(sql)

    monkeypatch.setattr(status, "_analyze", analyze)
    query_text = "SELECT 1 " + " " * status.IMMEDIATE_LIMIT
    for n in range(5):
        editor.setPlainText(query_text + f"-- {n}")
    assert not calls and not page.save_sql_button.isEnabled() and page.query_button.isEnabled()
    wait_for(page.save_sql_button.isEnabled)
    assert len(calls) == 1 and calls[0][1] != owner and calls[0][0].endswith("-- 4")
    page._update_helpers()
    assert len(calls) == 1
    try:
        editor.setPlainText(query_text + "-- slow")
        wait_for(started.is_set)
        editor.setPlainText("SELECT * FROM missing")
    finally:
        release.set()
    wait_for(finished.is_set)
    QTest.qWait(100)
    assert not page.save_sql_button.isEnabled() and not page.create_task_action.isEnabled()
    assert not page.result_tabs.count()


def test_workspace_helpers_chain_until_explicit_run(application, window, monkeypatch):
    page = window.page(PageId.SQL)
    original = query(application, window, "SELECT 42")
    sql = """SELECT i%2 AS team, i * 2 AS score, ';' AS label
             FROM range(6) t(i); -- keep this comment"""
    page.sql_editor.setPlainText(sql)
    assert page.sql_panel.heading.text() == "SQL" and page.query_button.text() == "실행"
    assert set(page.sql_panel.buttons) == {"merge", "join", "group", "filter", "sort"}
    assert all(b.toolTip() == KINDS[k] and not b.text() for k, b in page.sql_panel.buttons.items())

    def filter_scores(dialog):
        column, op, value = dialog.fields["conditions"].rows[0]
        column.setCurrentText("score")
        op.setCurrentText(">")
        value.setText("2")

    def total_scores(dialog):
        dialog.fields["groups"].toggle("team")
        column, function, label = dialog.fields["values"].rows[0]
        column.setCurrentText("score")
        function.setCurrentIndex(function.findData("sum"))
        label.setText("points")

    def sort_scores(dialog):
        column, direction = dialog.fields["sort"].rows[0]
        column.setCurrentText("points")
        direction.setCurrentIndex(direction.findData("desc"))

    filtered = helper(application, window, monkeypatch, "filter", filter_scores)
    assert '"score" >' in filtered and "-- keep this comment" in filtered
    page.sql_editor.undo()
    assert page.sql_editor.toPlainText() == sql
    page.sql_editor.redo()
    helper(application, window, monkeypatch, "group", total_scores)
    sorted_sql = helper(application, window, monkeypatch, "sort", sort_scores)
    assert sorted_sql.count("WITH ") == 1 and '"points" DESC' in sorted_sql
    final = helper(application, window, monkeypatch, "limit", lambda d: d.fields["count"].setText("1"))
    assert "LIMIT 1" in final and page.result_tabs.current_pane() is original
    QTest.keyClick(page.sql_editor, Qt.Key_Return, Qt.ControlModifier)
    idle(application, window)
    assert page.result_tabs.count() == 2, window.log_dialog.log_view.toPlainText()
    model = page.result_tabs.current_pane().source_model
    assert model.rowCount() == 1 and model.index(0, 1).data() == "16"


def test_manual_query_keeps_editor_focus(application, window):
    page = window.page(PageId.SQL)
    page.sql_editor.setPlainText("SELECT 42")
    page.sql_editor.setFocus()
    page.run_query()
    idle(application, window)
    assert page.result_tabs.count() == 1
    assert window.focusWidget() is page.sql_editor


def test_workspace_joins_preset_and_attached_file(application, window, monkeypatch, tmp_path):
    page = window.page(PageId.SQL)
    service = window.service
    preset = service.save_preset(replace(make_preset(service.config, memory=True), name="jobs",
        arguments=("-c", """print('[{"id": 1}, {"id": 2}]')""")))
    page.refresh_presets()
    idle(application, window)
    expected = "SELECT * FROM memory.source.jobs;"
    assert page.selected_preset_id == preset.id and page.collect_button.isEnabled()
    assert not page.sql_editor.toPlainText() and not page.sql_editor.placeholderText()
    assert not page.query_button.isEnabled()
    assert not page.schema_tree.preset_items[preset.id].data(0, Qt.UserRole)
    page.collect_button.click()
    idle(application, window)
    assert not page.sql_editor.toPlainText()
    page.sql_editor.setPlainText("SELECT 42")
    page.refresh_presets()
    idle(application, window)
    assert page.sql_editor.toPlainText() == "SELECT 42"
    page.table_tree.itemDoubleClicked.emit(page.table_tree.collected[preset.qualified_table], 1)
    idle(application, window)
    assert page.result_tabs.count() == 1
    assert page.sql_editor.toPlainText() == "SELECT 42"
    assert window.focusWidget() is page.result_tabs.current_pane().view
    path = tmp_path / "names.duckdb"
    with duckdb.connect(str(path)) as db:
        db.execute("""CREATE TABLE "user names" AS SELECT 1 id, 'kim' username""")
    window.controller.attach_database(path)
    idle(application, window)
    linked = next(iter(page.schema_tree.linked_items))
    assert page.schema_tree.selectedItems() == [page.schema_tree.linked_items[linked]]
    assert linked.startswith("db_") and linked.endswith('.main."user names"')
    assert page.sql_editor.toPlainText() == "SELECT 42"
    page.collect()
    idle(application, window)
    page.table_tree.setCurrentItem(page.table_tree.collected[preset.qualified_table])
    page.table_tree.sql_requested.emit(page.table_tree.currentItem())
    assert page.sql_editor.toPlainText() == expected

    def join(dialog):
        dialog.right.setCurrentText("user_names")
        mode = dialog.fields["mode"]
        assert mode.currentText() == "기준 데이터 모두 유지 LEFT JOIN"
        for key in ("INNER", "RIGHT", "FULL", "ANTI", "SEMI", "LEFT"):
            mode.setCurrentIndex(mode.findData(key))
            assert mode.currentText().endswith(f" {key} JOIN")
        dialog.fields["columns"].toggle("username")

    sql = helper(application, window, monkeypatch, "join", join)
    assert 'JOIN' in sql and "memory.source.user_names" in sql and "memory.source.jobs" in sql
    page.query_button.click()
    idle(application, window)
    assert page.result_tabs.count() == 3, window.log_dialog.log_view.toPlainText()
    model = page.result_tabs.current_pane().source_model
    assert model.rowCount() == 2 and any(model.index(i, 1).data() == "kim" for i in range(2))


def test_merge_same_named_tables_and_block_writes(application, window, monkeypatch, tmp_path):
    page = window.page(PageId.SQL)
    for index in range(2):
        path = tmp_path / f"{index}.duckdb"
        with duckdb.connect(str(path)) as db:
            db.execute(f'CREATE TABLE "same table" AS SELECT {index} AS id')
        window.controller.attach_database(path)
        idle(application, window)
        page.collect()
        idle(application, window)
    sql = helper(application, window, monkeypatch, "merge", lambda d: None)
    assert "UNION ALL BY NAME" in sql
    assert all(table.name in sql for table in page.table_tree.tables)
    page.query_button.click()
    idle(application, window)
    model = page.result_tabs.current_pane().source_model
    assert sorted(model.index(i, 0).data() for i in range(model.rowCount())) == ["0", "1"]
    target = page.table_tree.tables[0].name
    for write in ("UPDATE x SET y=1", "DROP TABLE x", "INSERT INTO x VALUES (1)",
                  f"/* comment */ WITH c AS (SELECT 1) DELETE FROM {target}",
                  f"SELECT 1; DELETE FROM {target}"):
        page.sql_editor.setPlainText(write)
        assert not any(b.isEnabled() for b in page.sql_panel.buttons.values())
        assert page.query_button.isEnabled() and not page.create_task_action.isEnabled()
    with pytest.raises(CdwError):
        window.service.workspace_columns(None, f"DELETE FROM {target}")
    page.sql_editor.setPlainText("SELECT 'DELETE FROM x;' AS text")
    assert page.sql_panel.actions.isEnabled() and page.result_tabs.count() == 3
    assert window.service.workspace_columns(None, "SELECT error('must not run')::VARCHAR AS x") == {"x": "VARCHAR"}
