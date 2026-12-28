"""Task editor, isolated SQL, preview reuse, full actions and scheduling."""
from dataclasses import replace
import json
import os
from pathlib import Path
import sys
import threading
import time

import duckdb
import pytest
from qtpy.QtCore import QCoreApplication, QPoint, Qt, QTimer
from qtpy.QtTest import QTest

from cdw.application.tasks import TaskService
from cdw.config import build_config
from cdw.domain.contracts import CdwError, ExecutionPolicy, WriteMode
from cdw.domain.plans import Destination, PlanSource, TaskPlan
from cdw.domain.schema import Column, TableSchema
from cdw.infrastructure.plan_engine import private_files
from cdw.domain.schedules import WorkflowRunState
from cdw.domain.tasks import TaskDefinition, TaskInputFormat
from cdw.ui.pages.base import PageId
from cdw.ui.plan_step import StepDialog
from cdw.ui.schedule_dialog import ScheduleDialog
from cdw.ui.task_dialog import TaskDialog
from cdw.ui.widgets import CdwButton, CdwFileDialog, CdwMenu, CdwMessageBox
from cdw.i18n import tr
from helpers import make_preset
from test_result_workflow_ui import application, idle, query, window


@pytest.fixture
def sources(tmp_path):
    path = str(tmp_path / "sources.duckdb")
    with duckdb.connect(path) as db:
        db.execute("""CREATE TABLE jobs AS SELECT * FROM
            (VALUES (1,'RUN',10),(2,'PEND',22),(1,'PEND',18)) t(id,status,cpu)""")
        db.execute("CREATE TABLE people AS SELECT * FROM (VALUES (1,'kim'),(2,'lee')) t(id,username)")
        db.execute("CREATE TABLE updates AS SELECT * FROM (VALUES (2,'RUN',30),(3,'PEND',15)) t(id,status,cpu)")
    return tuple(PlanSource(tbl, path=path, schema="main", table=tbl) for tbl in ("jobs", "people", "updates"))


JOIN = dict(kind="join", name="joined", input="jobs", mode="LEFT", right="people",
            pairs=[["id", "id"]], columns=["username"])
PIVOT = dict(kind="pivot", name="summary", input="joined", groups=["username"],
             axes=["status"], values=[["cpu", "sum", ""]])


def save_task(plan):
    return TaskDefinition("saved", "Stats", "", (), None, {}, TaskInputFormat.NONE, ",",
                          ExecutionPolicy(10, 65536), plan=plan)


def register_table(target, fields):
    definition = TableSchema(target.table, tuple(Column(*item) for item in fields))
    with private_files() as files:
        files.create_database(target.path, ())
        files.save_schema(target.path, definition, None, ())


def wait_for(check):
    deadline = time.monotonic() + 15
    while not check() and time.monotonic() < deadline:
        QCoreApplication.processEvents()
        time.sleep(0.01)
    assert check()


@pytest.mark.parametrize("mode,expected", [("append", 5), ("update", 3), ("ignore", 3)])
def test_merge_and_branching(tmp_path, sources, mode, expected):
    service = TaskService(build_config(tmp_path))
    merge = dict(kind="merge", name="merged", input="jobs", right="updates", conflict=mode,
                 keys=[] if mode == "append" else ["id"])
    plan = TaskPlan(sources, (merge, dict(JOIN, input="merged")))
    result, schemas, generated, warnings = service.preview_plan(plan)
    assert warnings == ()
    assert len(result.rows) == expected
    if mode != "append":
        assert {r[0]: r[2] for r in result.rows} == ({1: 18, 2: 30, 3: 15} if mode == "update" else {1: 10, 2: 22, 3: 15})
    assert schemas["joined"] == ("id", "status", "cpu", "username")
    assert sorted(service.preview_plan(replace(plan, sql=generated, manual=True))[0].rows) == sorted(result.rows)
    if mode != "append":
        merge = dict(merge, keys=["id", "cpu"], match="any")
        result, _, generated, _ = service.preview_plan(replace(plan, steps=(merge,)))
        assert len(result.rows) == 3 and not generated


def test_join_group_sort_filter_and_full_preview(tmp_path, sources):
    service = TaskService(build_config(tmp_path))
    steps = (JOIN, dict(kind="filter", name="chosen", input="joined", conditions=[["cpu", ">", "11"]]),
             dict(kind="group", name="by user", input="chosen", groups=["username"],
                  values=[["cpu", "sum", "total"], ["id", "rows", "n"]]),
             dict(kind="sort", name="sorted", input="by user", sort=[["total", "desc"]]))
    plan = TaskPlan(sources[:2], steps)
    assert service.preview_plan(plan)[0].rows == (("lee", 22, 1), ("kim", 18, 1))
    manual = replace(plan, manual=True, sql="select * from jobs cross join range(1000)")
    preview = service.preview_plan(manual)[0]
    assert not preview.truncated and len(preview.rows) == 3000
    assert len(service.preview_plan(replace(manual, sql=manual.sql + " LIMIT 25"))[0].rows) == 25
    assert service.preview_plan(replace(manual, sql="select count(*) from jobs cross join range(1000)"))[0].rows == ((3000,),)
    for bad in ("drop table jobs", "SELECT 1; SELECT 2", "SELECT * FROM read_csv('missing.csv')"):
        with pytest.raises(CdwError):
            service.preview_plan(replace(manual, sql=bad))
    with pytest.raises(ValueError):
        save_task(replace(plan, steps=()))


def test_fresh_preset_inputs_and_external_program(window, tmp_path):
    service = window.service
    marker = tmp_path / "marker"
    preset = replace(make_preset(service.config, memory=True), arguments=("-c",
        "import sys,pathlib; p=pathlib.Path(sys.argv[1]); n=int(p.read_text())+1 if p.exists() else 1; "
        "p.write_text(str(n)); import json; print(json.dumps([{'n': n}]))", str(marker)), executable=sys.executable)
    service.save_preset(preset)
    plan = TaskPlan((PlanSource("fresh", preset_id=preset.id),))
    tasks = service.tasks
    assert str(tasks.preview_plan(plan)[0].rows[0][0]) == "1"
    assert str(tasks.preview_plan(plan)[0].rows[0][0]) == "1"
    assert str(tasks.preview_plan(plan, True)[0].rows[0][0]) == "2"
    task = TaskDefinition("external", "Process", sys.executable,
        ("-c", "import sys; print(open(sys.argv[1], encoding='utf8').read())", "{input}"),
        str(tmp_path), dict(os.environ), TaskInputFormat.CDW_JSON, ",", ExecutionPolicy(10, 65536), plan=plan)
    tasks.save_task(task)
    assert TaskDefinition.from_dict(json.loads(json.dumps(task.to_dict()))) == task
    assert str(json.loads(tasks.run_task(task.id).stdout)["rows"][0][0]) == "3"
    assert not service.workspace_tables()
    assert not tasks.result_task_choices()


def test_editor_only_runs_new_presets_until_explicit_refresh(application, window, tmp_path):
    service = window.service
    log = tmp_path / "commands"
    command = ("import sys; open(sys.argv[1], 'a').write(sys.argv[2]); "
               "print('[{\"id\": 1}]')")
    presets = [service.save_preset(replace(make_preset(service.config, memory=True),
               name=name, table_name=name, arguments=("-c", command, str(log), name))) for name in ("a", "b")]
    dialog = TaskDialog(service.tasks, parent=window.page(PageId.TASKS))
    dialog.show()
    ed = dialog.data_editor
    preview = ed.preview
    for preset, alias, expected in ((presets[0], "first", "a"), (presets[1], "second", "ab"),
                                    (presets[0], "again", "ab")):
        def choose():
            picker = application.activeModalWidget()
            picker.preset_combo.setCurrentIndex(picker.preset_combo.findData(preset.id))
            picker.alias_edit.setText(alias)
            picker.submit_button.click()
        QTimer.singleShot(30, choose)
        ed.source()
        wait_for(lambda: ed.worker is None)
        assert ed.actions.isEnabled() and alias in ed.schemas, ed.status.text()
        assert log.read_text() == expected
    ed.run_button.click()
    wait_for(lambda: ed.worker is None)
    assert log.read_text() == "ab"
    ed.load_button.click()
    wait_for(lambda: ed.worker is None)
    assert log.read_text() == "abab"
    while ed.sources:
        ed.source_table.selectRow(0)
        ed.delete_source()
        wait_for(lambda: ed.worker is None)
    assert log.read_text() == "abab"
    assert ed.preview is preview and preview.isVisible() and preview.model().result is None
    assert not ed.actions.isEnabled() and ed.sql.isVisible()
    dialog.reject()


def test_file_preview_survives_failed_addition_and_alias_change(tmp_path, sources):
    service = TaskService(build_config(tmp_path))
    first = sources[0]
    original = service.preview_plan(TaskPlan((first,)))[0]
    with duckdb.connect(first.path) as db:
        db.execute("DELETE FROM jobs")
    missing = replace(sources[1], path=str(tmp_path / "missing.duckdb"))
    with pytest.raises(CdwError):
        service.preview_plan(TaskPlan((first, missing)))
    plan = TaskPlan((replace(first, alias="renamed"), sources[1]))
    result, schemas, *_ = service.preview_plan(plan)
    assert result.rows == original.rows and set(schemas) == {"renamed", "people"}
    assert service.preview_plan(plan, session="other")[0].rows == ()
    service.clear_preview()
    assert service.preview_plan(plan)[0].rows == ()


def test_manual_sql_and_buttons_share_one_editable_query(application, window, sources, tmp_path):
    service = window.service.tasks
    dialog = TaskDialog(service, parent=window.page(PageId.TASKS))
    dialog.show()
    ed = dialog.data_editor
    ed._commit([sources[0]], [], source_index=0)
    wait_for(lambda: ed.worker is None)
    raw = "SELECT id, cpu * 2 AS doubled, '한글;' AS label FROM jobs WHERE cpu > 10; -- keep"
    ed.sql.setPlainText(raw)
    ed._commit(list(sources[:2]), [], source_index=1)
    wait_for(lambda: ed.worker is None)
    assert ed.sql.toPlainText() == raw and ed.actions.isEnabled()
    from test_result_workflow_ui import modal

    def configure_filter(step):
        column, op, value = step.fields["conditions"].rows[0]
        column.setCurrentText("doubled")
        assert column.currentText() == "doubled"
        op.setCurrentText(">")
        value.setText("40")

    ed.run_button.click()
    wait_for(lambda: ed.worker is None)
    modal(application, lambda: ed.configure("filter"), StepDialog, configure_filter)
    wait_for(lambda: ed.worker is None)
    combined = ed.sql.toPlainText()
    assert "cpu * 2" in combined and "WHERE cpu > 10" in combined and '"doubled" >' in combined
    assert ed.preview.model().result.rows == ((2, 44, "한글;"),), ed.status.text()
    target = Destination(str(tmp_path / "edited.duckdb"), "saved")
    register_table(target, [("id", "INTEGER"), ("doubled", "INTEGER"), ("label", "VARCHAR")])
    task = service.save_task(save_task(ed.plan(target)))
    assert task.plan.sql == combined
    ed.sql.undo()
    assert ed.sql.toPlainText() == raw and ed.plan().manual
    ed.sql.redo()
    assert ed.sql.toPlainText() == combined
    ed.sql.setPlainText(combined + " LIMIT 0")
    assert service.preview_plan(ed.plan())[0].rows == ()
    dialog.reject()
    reopened = TaskDialog(service, service.get_task(task.id), parent=window.page(PageId.TASKS))
    assert reopened.data_editor.sql.toPlainText() == combined
    reopened.reject()
    service.run_task(task.id)
    with duckdb.connect(target.path) as db:
        assert db.execute("SELECT * FROM saved").fetchall() == [(2, 44, "한글;")]


def test_task_table_shows_last_row_for_source_sql_and_step(window, sources):
    with duckdb.connect(sources[0].path) as db:
        db.execute("CREATE OR REPLACE TABLE jobs AS SELECT i AS id FROM range(2501) r(i)")
    dialog = TaskDialog(window.service.tasks, parent=window.page(PageId.TASKS))
    dialog.show()
    ed = dialog.data_editor
    ed._commit([sources[0]], [], source_index=0)
    wait_for(lambda: ed.worker is None)
    model = ed.preview.model()
    assert model.rowCount() == 2501 and not model.result.truncated
    ed.sql.setPlainText("SELECT id FROM jobs ORDER BY id DESC")
    ed.run_button.click()
    wait_for(lambda: ed.worker is None)
    assert model.rowCount() == 2501 and model.index(2500, 0).data() == "0"
    ed._commit(ed.sources, [dict(kind="sort", name="ordered", input="jobs", sort=[["id", "asc"]])])
    wait_for(lambda: ed.worker is None)
    assert model.rowCount() == 2501 and model.index(2500, 0).data() == "2500"
    ed.preview.scrollToBottom()
    QTest.qWait(30)
    assert ed.preview.visualRect(model.index(2500, 0)).intersects(ed.preview.viewport().rect())
    assert tr("plan.show_rows").format(rows=2501, cols=1) in ed.status.text()
    dialog.reject()


@pytest.mark.parametrize("action", ["cancel", "escape", "close", "success", "failure"])
def test_task_loading_overlay_guards_the_dialog(window, sources, monkeypatch, action):
    tasks = window.service.tasks
    preview = tasks.preview_plan
    release = threading.Event()

    def gated(*args, **kwargs):
        assert release.wait(10)
        if action == "failure":
            raise ValueError("loading failed")
        return preview(*args, **kwargs)

    monkeypatch.setattr(tasks, "preview_plan", gated)
    dialog = TaskDialog(tasks, parent=window.page(PageId.TASKS))
    dialog.show()
    ed = dialog.data_editor
    overlay = dialog.busy_overlay
    try:
        ed._commit([sources[0]], [], source_index=0)
        assert ed.preview_busy and not dialog.save_button.isEnabled()
        assert not overlay.isVisible()
        bar = dialog.tabs.tabBar()
        QTest.mouseClick(bar, Qt.LeftButton, pos=bar.tabRect(1).center())
        assert dialog.tabs.currentIndex() == 0
        wait_for(overlay.isVisible)
        assert overlay.status.text() == tr("plan.loading") and overlay.cancel_button.isVisible()
        dialog.resize(1100, 720)
        wait_for(lambda: overlay.geometry() == dialog.contentsRect())
        QTest.keyClicks(dialog.name_edit, "blocked")
        assert not dialog.name_edit.text()
        if action == "cancel":
            QTest.mouseClick(overlay.cancel_button, Qt.LeftButton)
        elif action == "escape":
            QTest.keyClick(overlay, Qt.Key_Escape)
        elif action == "close":
            dialog.close()
        if action in ("cancel", "escape", "close"):
            assert ed.cancel.is_set() and dialog.isVisible()
            assert overlay.status.text() == tr("busy.cancel") and not overlay.cancel_button.isVisible()
        release.set()
        wait_for(lambda: not ed.preview_busy)
        assert not overlay.isVisible() and dialog.save_button.isEnabled()
        if action == "close":
            assert not dialog.isVisible()
            return
        assert dialog.isVisible()
        if action == "failure":
            assert ed.status.text() == "loading failed"
        elif action == "success":
            assert ed.preview.model().rowCount() == 3
        else:
            assert ed.preview.model().result is None
            ed.load_button.click()
            wait_for(lambda: not ed.preview_busy)
            assert ed.preview.model().rowCount() == 3
        QTest.keyClicks(dialog.name_edit, "ready")
        assert dialog.name_edit.text() == "ready"
    finally:
        release.set()
        wait_for(lambda: not ed.preview_busy)
        dialog.reject()


def test_table_header_connects_db_and_selects_tables_alongside_presets(application, window, sources, monkeypatch):
    page = window.page(PageId.SQL)
    preset = window.service.save_preset(make_preset(window.service.config, memory=True))
    page.refresh_presets(preset.id)
    idle(application, window)
    combo = page.preset_combo
    assert page.attach_button.parentWidget() is combo.parentWidget()
    assert combo.parentWidget().heading.text() == "테이블"
    assert page.schema_tree.parentWidget().heading.text() == "속성"
    assert page.attach_button.text() == "DB 연결"
    assert page.collect_button.text() == "수집" and page.collect_button.isEnabled()
    monkeypatch.setattr(CdwFileDialog, "getOpenFileName", lambda *_: ("", ""))
    page.attach_button.click()
    assert combo.count() == 1 and page.selected_preset_id == preset.id
    path = sources[0].path
    monkeypatch.setattr(CdwFileDialog, "getOpenFileName", lambda *_: (str(path), ""))
    page.sql_editor.setPlainText("SELECT 42")
    page.attach_button.click()
    idle(application, window)
    assert page.sql_editor.toPlainText() == "SELECT 42"
    assert combo.count() == 4 and page.selected_preset_id == preset.id
    assert all(Path(path).name in combo.itemText(i) for i in range(1, 4))
    combo.setCurrentIndex(next(i for i in range(1, 4) if combo.itemText(i).startswith("people")))
    assert not page.selected_preset_id
    assert not page.collect_button.isEnabled() and not page.edit_button.isEnabled()
    assert page.collect_button.text() == "DB 연결됨"
    assert page.schema_tree.currentItem().text(1) == "people"
    assert "people" in page.sql_editor.toPlainText()
    page.query_button.click()
    idle(application, window)
    assert page.result_tabs.current_pane().source_model.rowCount() == 2
    page.refresh_tables_button.click()
    idle(application, window)
    assert combo.currentText().startswith("people")
    page.detach_button.click()
    idle(application, window)
    assert combo.count() == 1 and page.selected_preset_id == preset.id
    assert page.collect_button.isEnabled() and page.edit_button.isEnabled()
    assert page.collect_button.text() == "수집"
    assert preset.table_name in page.sql_editor.toPlainText()


def test_same_named_tables_remain_distinct_and_keep_manual_sql(application, window, tmp_path, monkeypatch):
    page = window.page(PageId.SQL)
    combo = page.preset_combo
    page.sql_editor.setPlainText("SELECT 42")
    for index in range(2):
        path = tmp_path / str(index) / "output.duckdb"
        path.parent.mkdir()
        with duckdb.connect(path) as db:
            db.execute(f'CREATE TABLE "job hosts" AS SELECT {index} AS id')
        monkeypatch.setattr(CdwFileDialog, "getOpenFileName", lambda *_: (str(path), ""))
        page.attach_button.click()
        idle(application, window)
    assert combo.count() == 2 and combo.itemText(0) != combo.itemText(1)
    assert combo.currentIndex() == -1 and page.sql_editor.toPlainText() == "SELECT 42"
    assert page.collect_button.text() == "수집" and not page.collect_button.isEnabled()
    combo.setCurrentIndex(0)
    sql = page.sql_editor.toPlainText()
    assert '"job hosts"' in sql
    combo.setCurrentIndex(1)
    assert sql != page.sql_editor.toPlainText()
    page.detach_button.click()
    idle(application, window)
    assert combo.count() == 1 and page.sql_editor.toPlainText() == sql


def test_properties_tree_refreshes_only_selected_file_and_keeps_presets(application, window, tmp_path, monkeypatch):
    page = window.page(PageId.SQL)
    tree = page.schema_tree
    service = window.service
    preset = service.save_preset(make_preset(service.config, memory=True))
    page.refresh_presets(preset.id)
    idle(application, window)
    page.collect_button.click()
    idle(application, window)
    files = [service.create_database(tmp_path / name) for name in ("first.db", "second.db")]
    for path in files:
        service.save_schema(path, TableSchema("original", (Column("id", "BIGINT"),)))
        window.controller.attach_database(path)
        idle(application, window)
    assert tree.font().pointSizeF() < page.font().pointSizeF()
    assert tree.header().height() >= tree.header().fontMetrics().height()
    root, first, second = (tree.topLevelItem(i) for i in range(3))
    assert root.text(1) == "프리셋" and root.child(0).text(1) == preset.table_name
    assert first.text(1) == "first.db" and second.text(1) == "second.db"
    assert first.child(0).child(0).text(1) == "id"
    first_label = page.preset_combo.itemText(1)
    tree.setCurrentItem(root.child(0))
    tree.itemDoubleClicked.emit(root.child(0), 1)
    assert page.selected_preset_id == preset.id and not page.detach_button.isEnabled()
    assert page.collect_button.text() == "수집" and page.collect_button.isEnabled()
    for path in files:
        service.save_schema(path, TableSchema("added", (Column("value", "INTEGER"),)))
    second.setExpanded(False)
    first.child(0).setExpanded(True)
    tree.setCurrentItem(first)
    assert page.detach_button.isEnabled() and not page.drop_button.isEnabled()
    page.refresh_tables_button.click()
    idle(application, window)
    assert tree.currentItem() is first
    assert first.childCount() == 2 and second.childCount() == 1
    assert first.child(1).isExpanded() and not second.isExpanded()
    assert [t.storage_key for t in tree.tables if t.display_name == "added"] == [files[0]]
    assert page.preset_combo.count() == 4
    assert page.preset_combo.itemText(2) == first_label
    assert page.selected_preset_id == preset.id and preset.table_name in page.sql_editor.toPlainText()
    monkeypatch.setattr(CdwMenu, "exec", lambda menu, pos: menu.actions()[0])
    tree.customContextMenuRequested.emit(tree.visualItemRect(second).center())
    idle(application, window)
    assert second.childCount() == 2 and tree.selected_file() == files[1]
    monkeypatch.setattr(CdwMenu, "exec", lambda menu, pos: menu.actions()[1])
    tree.customContextMenuRequested.emit(tree.visualItemRect(first).center())
    idle(application, window)
    assert set(tree.linked_files) == {files[1]}
    assert [tree.topLevelItem(i).text(1) for i in range(2)] == ["프리셋", "second.db"]
    assert page.preset_combo.count() == 3
    with pytest.raises(CdwError):
        service.linked_tables(files[0])


def test_connect_task_output_edit_original_and_detach(application, window, sources, tmp_path, monkeypatch):
    service = window.service
    path = tmp_path / "task's output.duckdb"
    destination = Destination(str(path), "people")
    register_table(destination, [("id", "INTEGER"), ("username", "VARCHAR")])
    task = service.tasks.save_task(save_task(TaskPlan(sources[1:2], destination=destination)))
    service.tasks.run_task(task.id)
    page = window.page(PageId.SQL)
    idle(application, window)
    monkeypatch.setattr(CdwFileDialog, "getOpenFileName", lambda *_: (str(path), ""))
    for _ in range(2):
        page.attach_button.click()
        idle(application, window)
        assert page.schema_tree.topLevelItemCount() == 1
        assert page.preset_combo.count() == 1 and page.preset_combo.currentText().startswith("people")
        assert page.collect_button.text() == "DB 연결됨" and not page.collect_button.isEnabled()
        assert "people" in page.sql_editor.toPlainText()
    file = page.schema_tree.topLevelItem(0)
    assert file.text(1) == path.name and file.childCount() == 1
    page.schema_tree.setCurrentItem(file)
    assert page.detach_button.isEnabled() and not page.drop_button.isEnabled()
    item = file.child(0)
    page.schema_tree.setCurrentItem(item)
    assert item.text(1) == "people" and page.drop_button.isEnabled()
    page.schema_tree.itemDoubleClicked.emit(item, 1)
    sql = page.sql_editor.toPlainText()
    pane = query(application, window, sql)
    assert pane.proxy.setData(pane.proxy.index(0, 1), "edited")
    changed_id = pane.snapshot.result.rows[0][0]
    warnings = []
    monkeypatch.setattr(CdwMessageBox, "warning", lambda *args: warnings.append(args))
    page.detach_button.click()
    assert warnings and pane.dirty and page.schema_tree.topLevelItemCount() == 1
    page.save_table_button.click()
    idle(application, window)
    assert not pane.dirty
    monkeypatch.setattr(CdwMessageBox, "question", lambda *_: CdwMessageBox.Yes)
    table = service.workspace_tables()[0].name
    page.sql_editor.setPlainText(f"INSERT INTO {table} VALUES (3,'new')")
    page.query_button.click()
    idle(application, window)
    page.schema_tree.setCurrentItem(page.schema_tree.topLevelItem(0))
    page.detach_button.click()
    idle(application, window)
    assert not page.schema_tree.topLevelItemCount() and not pane.source_model.editable
    assert not pane.proxy.setData(pane.proxy.index(0, 1), "stale")
    with duckdb.connect(str(path)) as db:
        assert db.execute("SELECT username FROM people WHERE id=?", [changed_id]).fetchone() == ("edited",)
        assert db.execute("SELECT username FROM people WHERE id=3").fetchone() == ("new",)
    page.attach_button.click()
    idle(application, window)
    with pytest.raises(CdwError):
        service.save_edits(pane.snapshot.id, [(0, 1, "stale")])
    assert query(application, window, sql).source_model.editable


def test_task_splitter_can_collapse_sql_without_hiding_tools(application, window):
    dialog = TaskDialog(window.service.tasks, parent=window.page(PageId.TASKS))
    dialog.show()
    ed = dialog.data_editor
    QTest.qWait(100)
    ed.sql.setPlainText("SELECT 42")
    handle = ed.split.handle(1)
    assert handle.width() == ed.preview.width() == ed.sql.width()
    image = handle.grab().toImage()
    y = round(handle.rect().center().y() * image.devicePixelRatio())
    line = image.pixelColor(image.width() // 2, y)
    assert line != image.pixelColor(image.width() // 2, 0)
    assert image.pixelColor(0, y) == line == image.pixelColor(image.width() - 1, y)

    def drag(dy):
        center = handle.rect().center()
        QTest.mousePress(handle, Qt.LeftButton, pos=center)
        QTest.mouseMove(handle, center + QPoint(0, dy), delay=20)
        QTest.mouseRelease(handle, Qt.LeftButton, pos=center)
        application.processEvents()

    height = ed.sql.height()
    before = ed.preview.height()
    drag(-ed.split.height())
    assert ed.sql.height() == 0 and not ed.sql.isEnabled()
    assert ed.preview.height() >= before + height
    assert ed.actions.isVisible() and ed.run_button.isVisible()
    drag(height)
    assert ed.sql.height() > 0 and ed.sql.isEnabled() and ed.sql.toPlainText() == "SELECT 42"
    dialog.reject()


def test_editor_preview_file_run_and_schedule(application, window, sources, tmp_path):
    target = tmp_path / "stats.duckdb"
    page = window.page(PageId.TASKS)
    service = window.service
    dialog = TaskDialog(service.tasks, parent=page)
    dialog.show()
    ed = dialog.data_editor
    dialog.name_edit.setText("Scheduled summaries")
    preview = ed.preview
    assert preview.isVisible() and preview.model().result is None
    assert ed.sql.isVisible() and not ed.sql.isReadOnly()
    assert not ed.actions.isEnabled()
    for source in sources[:2]:
        def choose():
            picker = application.activeModalWidget()
            picker.source_combo.setCurrentIndex(1)
            picker.path_edit.setText(source.path)
            picker.path_edit.editingFinished.emit()
            picker.table_combo.setCurrentText("main." + source.table)
            picker.submit_button.click()
        QTimer.singleShot(40, choose)
        ed.source()
        wait_for(lambda: ed.worker is None)
        assert ed.preview is preview and ed.actions.isEnabled(), ed.status.text()
        assert ed.preview.model().result.columns == ed.schemas[source.alias]
        assert sources[0].alias in ed.sql.toPlainText()
    assert ed.sources == list(sources[:2])
    for spec in (JOIN, PIVOT):
        def fill():
            step = application.activeModalWidget()
            assert isinstance(step, StepDialog)
            step.name_edit.setText(spec["name"])
            if spec == JOIN:
                assert step.right.currentData() == "people"
                step.right.setCurrentText("jobs")
                step.right.setCurrentText("people")
                step.fields["columns"].rows[0].field.setText("username")
            else:
                step.fields["groups"].rows[0].field.setText("username")
                step.fields["axes"].rows[0].field.setText("status")
                step.fields["values"].rows[0][0].setCurrentText("cpu")
            step.submit_button.click()
        QTimer.singleShot(40, fill)
        ed.configure(spec["kind"])
        wait_for(lambda: ed.worker is None)
        assert ed.preview.model().result is not None, ed.status.text()
        assert spec["name"] in ed.sql.toPlainText()
    assert sorted(ed.preview.model().result.rows) == [("kim", 18, 10), ("lee", 22, None)]
    if output := os.getenv("CDW_CAPTURE_DIR"):
        dialog.resize(1100, 720)
        QTest.qWait(200)
        dialog.grab().save(str(Path(output) / "plan-example.png"))
    dialog.tabs.setCurrentIndex(1)
    dialog.action_combo.setCurrentIndex(1)
    register_table(Destination(str(target), "summary"), [("username", "VARCHAR"),
                   ("PEND", "HUGEINT"), ("RUN", "HUGEINT")])
    dialog.destination.path_edit.setText(str(target))
    dialog.destination.path_edit.editingFinished.emit()
    assert dialog.destination.table_combo.currentData() == "summary"
    assert dialog.destination.mode_combo.currentData() == "append"
    dialog.save_button.click()
    assert dialog.saved_task, dialog.feedback.text()
    with duckdb.connect(str(target)) as db:
        assert db.execute("SELECT count(*) FROM summary").fetchone() == (0,)
    task = service.tasks.get_task(dialog.saved_task.id)
    assert task == dialog.saved_task
    service.tasks.run_task(task.id)
    with duckdb.connect(str(target)) as db:
        assert db.execute("SELECT * FROM summary ORDER BY username").fetchall() == [("kim", 18, 10), ("lee", 22, None)]
    sched = ScheduleDialog(service.schedules, service, service.tasks, theme=window.theme)
    sched.show()
    sched.name_edit.setText("Test timer")
    assert not sched.preset_combo.isVisible() and sched.task_combo.currentData() == task.id
    sched.enabled_combo.setCurrentIndex(1)
    sched.save_button.click()
    assert sched.saved_schedule, sched.feedback.text()
    key = sched.saved_schedule.definition.workflow_id
    assert service.schedules.get_workflow(key).preset_id is None
    assert task.plan.to_dict()["destination"] == {"path": str(target), "table": "summary",
                                                  "duplicate_policy": "error", "mode": "append"}
    assert not service.schedules.server_status()["running"]
    service.schedules.start_server()
    run = service.schedules.run_workflow(key)
    wait_for(lambda: service.schedules.get_run(run).finished_at)
    record = service.schedules.get_run(run)
    assert record.state == WorkflowRunState.SUCCEEDED, record.details
    with duckdb.connect(str(target)) as db:
        assert db.execute("SELECT count(*) FROM summary").fetchone() == (4,)
    replacement = replace(task.plan.destination, mode=WriteMode.REPLACE)
    service.tasks.save_task(replace(task, plan=replace(task.plan, destination=replacement)))
    run = service.schedules.run_workflow(key)
    wait_for(lambda: service.schedules.get_run(run).finished_at)
    record = service.schedules.get_run(run)
    assert record.state == WorkflowRunState.SUCCEEDED, record.details
    with duckdb.connect(str(target)) as db:
        assert db.execute("SELECT * FROM summary ORDER BY username").fetchall() == [("kim", 18, 10), ("lee", 22, None)]
    with pytest.raises(CdwError):
        service.tasks.delete_task(task.id)
    dialog.deleteLater()
    sched.deleteLater()


def test_saved_pivot_still_runs_without_creation_buttons(application, window, sources, tmp_path):
    tasks = window.service.tasks
    destination = Destination(str(tmp_path / "legacy.duckdb"), "summary")
    task = tasks.save_task(save_task(TaskPlan(sources[:2], (JOIN, PIVOT), destination=destination)))
    dialog = TaskDialog(tasks, tasks.get_task(task.id), parent=window.page(PageId.TASKS))
    dialog.show()
    try:
        editor = dialog.data_editor
        for area in (window.page(PageId.SQL).results, editor.actions):
            assert tr("plan.pivot") not in [b.text() for b in area.findChildren(CdwButton)]
        assert tr("plan.pivot") not in [action.text() for action in editor.menu.actions()]
        assert editor.steps[-1]["kind"] == "pivot"
        editor.run_button.click()
        wait_for(lambda: editor.worker is None)
        assert sorted(editor.preview.model().result.rows) == [("kim", 18, 10), ("lee", 22, None)]
    finally:
        dialog.reject()


def test_result_pivot_respects_selection_and_preserves_source(application, window):
    original = query(application, window, "SELECT * FROM (VALUES ('kim','RUN',10),('kim','PEND',22),"
                                         "('lee','PEND',18)) t(username,status,cpu)")
    from cdw.domain.filtering import ColumnFilter, FilterOperator
    original.proxy.apply_filter(2, ColumnFilter(FilterOperator.GREATER, "10"))
    page = window.page(PageId.SQL)
    assert window.controller.pivot(original.snapshot.id, original.proxy.selection(), PIVOT)
    idle(application, window)
    pivot = page.result_tabs.current_pane()
    assert pivot is not original and pivot.proxy.result.columns == ("username", "PEND")
    assert sorted(pivot.proxy.result.rows) == [("kim", 22), ("lee", 18)]
    assert original.proxy.rowCount() == 2


def test_offline_task_page_runs_without_starting_scheduler(application, window, sources, tmp_path):
    service = window.service
    service.schedules.stop_server()
    dest = Destination(str(tmp_path / "standalone.duckdb"), "output")
    register_table(dest, [("id", "INTEGER"), ("status", "VARCHAR"), ("cpu", "INTEGER")])
    task = save_task(TaskPlan(sources[:1], destination=dest))
    service.tasks.save_task(task)
    assert service.tasks.preview_plan(task.plan)[0].rows[0] == (1, "RUN", 10)
    service.tasks.clear_preview()
    window.show_page(PageId.TASKS)
    page = window.page(PageId.TASKS)
    page.table.selectRow(0)
    page.run_button.click()
    idle(application, window)
    assert not service.schedules.server_status()["running"]
    with duckdb.connect(dest.path, read_only=True) as db:
        assert db.execute("SELECT count(*) FROM output").fetchone() == (3,)


def test_join_expansion_and_input_references(tmp_path, sources):
    service = TaskService(build_config(tmp_path))
    steps = (dict(JOIN, right="jobs", columns=["cpu"]),)
    data, _, _, warnings = service.preview_plan(TaskPlan(sources[:1], steps))
    assert warnings == ("joined",) and len(data.rows) == 5
    with pytest.raises(ValueError):
        TaskPlan(sources, (PIVOT, JOIN))
    with pytest.raises(ValueError):
        TaskPlan((sources[0], replace(sources[1], alias="JOBS")))


def test_pivot_totals_use_original_rows_and_can_be_unpivoted(tmp_path, sources):
    service = TaskService(build_config(tmp_path))
    pivot = dict(PIVOT, totals="both", values=[["cpu", "avg", ""]])
    plan = TaskPlan(sources[:2], (JOIN, pivot))
    result, _, _, _ = service.preview_plan(plan)
    total = result.columns.index(tr("plan.grand"))
    assert {r[0]: r[total] for r in result.rows} == {
        "kim": 14, "lee": 22, tr("plan.grand"): pytest.approx(50 / 3)}
    unpivot = dict(kind="unpivot", name="tall", input="summary", columns=["PEND", "RUN"], key="state", value="average")
    result = service.preview_plan(replace(plan, steps=(*plan.steps, unpivot)))[0]
    assert result.columns[-2:] == ("state", "average")


def test_edited_dynamic_pivot_is_a_valid_input_to_next_button(tmp_path, sources):
    service = TaskService(build_config(tmp_path))
    inputs = sources[:2]
    sql = service.plan_sql(inputs, (JOIN, PIVOT)) + " WHERE username = 'lee';"
    original = TaskPlan(inputs, sql=sql, manual=True)
    expected = service.preview_plan(original)[0]
    assert expected.rows == (("lee", 22, None),)
    base = dict(kind="sql", name="current", sql=sql, input="jobs")
    step = dict(kind="select", name="picked", input="current", columns=["PEND"])
    plan = TaskPlan(inputs, (base, step))
    assert service.preview_plan(plan)[0].rows == ((22,),)
    assert service.preview_plan(replace(original, sql=service.plan_sql(inputs, plan.steps)))[0].rows == ((22,),)
    for bad in ("DELETE FROM jobs", "SELECT 1; SELECT 2", "SELECT '한글'; DROP TABLE jobs"):
        with pytest.raises(CdwError):
            service.preview_plan(replace(plan, steps=(dict(base, sql=bad),)))


def test_two_distinct_files_mapped_merge_steps_and_failure_before_write(tmp_path, sources):
    service = TaskService(build_config(tmp_path))
    second = str(tmp_path / "new.duckdb")
    with duckdb.connect(second) as db:
        db.execute("CREATE TABLE fresh AS SELECT 1 AS new_id, 45 AS n, 'DONE' AS state")
    source = PlanSource("new", path=second, schema="main", table="fresh")
    dest = Destination(str(tmp_path / "copy.duckdb"), "res")
    register_table(dest, [("id", "INTEGER"), ("status", "VARCHAR"), ("cpu, usage", "INTEGER"), ("twice", "INTEGER")])
    merge = dict(kind="merge", name="merged", input="jobs", right="new", keys=["id"], conflict="update",
                 pairs=[["new_id", "id"], ["n", "cpu"], ["state", "status"]])
    rename = dict(kind="rename", name="renamed", input="merged", pairs=[["cpu", "cpu, usage"]])
    calc = dict(kind="calculate", name="double", input="renamed", left="cpu, usage", operand="cpu, usage",
                operator="+", label="twice")
    plan = TaskPlan((sources[0], source), (merge, rename, calc), destination=dest)
    task = service.save_task(save_task(plan))
    service.run_task(task.id)
    with duckdb.connect(dest.path, read_only=True) as db:
        assert db.execute("SELECT id, twice FROM res ORDER BY id").fetchall() == [(1, 90), (2, 44)]
    broken = replace(source, table="missing")
    service.save_task(replace(task, plan=replace(plan, sources=(sources[0], broken))))
    with pytest.raises(CdwError):
        service.run_task(task.id)
    with duckdb.connect(dest.path, read_only=True) as db:
        assert db.execute("SELECT count(*) FROM res").fetchone() == (2,)


def test_text_date_and_type_steps(tmp_path, sources):
    service = TaskService(build_config(tmp_path))
    steps = (
        dict(kind="replace", name="one", input="jobs", column="status", old="RUN", value="2026-12-22 13:00"),
        dict(kind="limit", name="first", input="one", count=1),
        dict(kind="split", name="parts", input="first", column="status", separator=" ", piece=1, label="d"),
        dict(kind="cast", name="typed", input="parts", pairs=[["d", "DATE"]]),
        dict(kind="date", name="calendar", input="typed", column="d", part="year", label="yr"),
        dict(kind="select", name="year only", input="calendar", columns=["yr"]),
        dict(kind="tail", name="tail", input="year only", count=2),
    )
    result = service.preview_plan(TaskPlan(sources[:1], steps))[0]
    assert result.rows == ((2026,),)
