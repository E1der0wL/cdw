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
from cdw.ui.sql_tools.dialog import KINDS, StepDialog
from cdw.ui.schedule_dialog import ScheduleDialog
from cdw.ui.task_editor import TaskEditor
from cdw.ui.widgets import CdwButton, CdwFileDialog, CdwCommandMenu, CdwMessageBox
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


def sql_plan(sources, sql):
    return TaskPlan(sources, (dict(kind="sql", name="output", sql=sql, input=sources[0].alias),))


def wait_for(check):
    deadline = time.monotonic() + 15
    while not check() and time.monotonic() < deadline:
        QCoreApplication.processEvents()
        time.sleep(0.01)
    assert check()


def register_step(ed, name):
    ed.step_name.setText(name)
    assert ed.apply_button.isEnabled()
    ed.apply_button.click()
    wait_for(lambda: ed.worker is None)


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
    assert schemas["joined"] == {"id": "INTEGER", "status": "VARCHAR", "cpu": "INTEGER", "username": "VARCHAR"}
    assert sorted(service.preview_plan(sql_plan(sources, generated))[0].rows) == sorted(result.rows)
    if mode != "append":
        merge = dict(merge, keys=["id", "cpu"], match="any")
        result, _, generated, _ = service.preview_plan(replace(plan, steps=(merge,)))
        assert len(result.rows) == 3 and not generated
        sql = service.plan_sql(sources, [merge])
        single = dict(kind="sql", name="output", input="jobs", sql=sql)
        applied = TaskPlan(sources, (single,))
        assert service.preview_plan(applied)[0].rows == result.rows


def test_join_group_sort_filter_and_full_preview(tmp_path, sources):
    service = TaskService(build_config(tmp_path))
    steps = (JOIN, dict(kind="filter", name="chosen", input="joined", conditions=[["cpu", ">", "11"]]),
             dict(kind="group", name="by user", input="chosen", groups=["username"],
                  values=[["cpu", "sum", "total"], ["id", "rows", "n"]]),
             dict(kind="sort", name="sorted", input="by user", sort=[["total", "desc"]]))
    plan = TaskPlan(sources[:2], steps)
    assert service.preview_plan(plan)[0].rows == (("lee", 22, 1), ("kim", 18, 1))
    statement = "select * from jobs cross join range(1000)"
    preview = service.preview_plan(sql_plan(plan.sources, statement))[0]
    assert not preview.truncated and len(preview.rows) == 3000
    assert len(service.preview_plan(sql_plan(plan.sources, statement + " LIMIT 25"))[0].rows) == 25
    assert service.preview_plan(sql_plan(plan.sources, "select count(*) from jobs cross join range(1000)"))[0].rows == ((3000,),)
    for bad in ("drop table jobs", "SELECT 1; SELECT 2", "SELECT * FROM read_csv('missing.csv')"):
        with pytest.raises(CdwError):
            service.preview_plan(sql_plan(plan.sources, bad))
    with pytest.raises(ValueError):
        save_task(replace(plan, steps=()))


def test_inspect_only_selected_source_preserves_cached_output(window, sources, tmp_path, monkeypatch):
    from cdw.ui.plan.editor import PlanEditor

    missing = replace(sources[2], path=str(tmp_path / "missing.duckdb"))
    plan = sql_plan((*sources[:2], missing), "FROM jobs")
    service = window.service.tasks
    loaded = []
    original = service._plans.capture

    def capture(inputs, *args, **kwargs):
        loaded.extend(s.alias for s in inputs)
        return original(inputs, *args, **kwargs)

    monkeypatch.setattr(service._plans, "capture", capture)
    editor = PlanEditor(service, plan, window.theme)
    try:
        editor.run_preview(refresh=True, final_only=True)
        wait_for(lambda: not editor.worker)
        assert loaded == ["jobs"] and editor.validated
        output = editor.output_columns()
        for row in (1, 0, 1):
            editor.previews.inspect_source(row)
            wait_for(lambda: not editor.worker)
            assert editor.preview.model().result is not None, editor.status.text()
            assert editor.preview.model().result.columns == tuple(editor.schemas[sources[row].alias])
            assert editor.validated and editor.output_columns() == output
        # Inspecting the same input with a complete plan must also skip its SQL steps.
        result, schemas, _, _ = service.preview_source(plan, 1, editor.previews.cancel, editor.previews.session)
        assert set(schemas) == {"people"} and result.columns == tuple(schemas["people"])
        assert loaded == ["jobs", "people"]
        editor.previews.compare()
        assert len(editor.preview.model().result.rows) == 3
    finally:
        editor.dispose()
        editor.deleteLater()


def test_injected_plan_engine_handles_preview_and_execution(tmp_path, sources):
    from unittest.mock import Mock

    engine = Mock()
    store = Mock()
    store.table_schema.return_value = TableSchema("jobs", (Column("id", "INTEGER"),), table_id="a" * 32)
    service = TaskService(build_config(tmp_path), plan_engine=engine, file_store=store)
    target = Destination(str(tmp_path / "output.duckdb"), "jobs", table_id="a" * 32)
    plan = TaskPlan(sources, (dict(kind="sql", name="selected", sql="FROM jobs", input="jobs"),),
                    destination=target)
    engine.capture.return_value = {"jobs": object()}
    service.preview_plan(plan, final_only=True)
    assert engine.capture.call_args.args[0] == sources[:1]
    assert engine.evaluate.call_args.kwargs["preview"] is True
    engine.evaluate.return_value = 3
    service.run_plan(save_task(plan), run=Mock())
    assert engine.capture.call_count == engine.evaluate.call_count == 2
    assert engine.capture.call_args.args[0] == sources[:1]
    assert engine.evaluate.call_args.args[1] is engine.capture.return_value
    assert "saving" in engine.evaluate.call_args.kwargs


def test_step_edit_and_task_save_skip_inactive_file(window, sources, tmp_path, monkeypatch):
    from cdw.ui.plan.editor import PlanEditor

    service = window.service.tasks
    path = tmp_path / "other.duckdb"
    with duckdb.connect(str(path)) as db:
        db.execute("CREATE TABLE updates AS SELECT 42 AS id")
    other = replace(sources[2], path=str(path))
    plan = sql_plan((sources[0], other), "FROM jobs")
    task = TaskDefinition("unused", "Unused", sys.executable, ("-c", "pass"), None, {},
                          TaskInputFormat.CSV, ",", plan=plan)
    saved = service.save_task(task)
    path.rename(tmp_path / "moved.duckdb")
    editor = PlanEditor(service, saved.plan, window.theme)
    try:
        editor.run_preview(refresh=True, final_only=True)
        wait_for(lambda: not editor.worker)
        editor.edit_sql(0)
        wait_for(lambda: not editor.worker)
        editor.sql.setPlainText("SELECT id FROM jobs")
        offered = []
        monkeypatch.setattr(editor.sql_panel, "prepare",
                            lambda kind, schemas, base, **kw: offered.append((base, set(schemas))))
        editor.tools.configure("limit")
        wait_for(lambda: not editor.worker)
        assert offered == [("current_sql", {"jobs", "current_sql"})], editor.status.text()
        editor.apply_button.click()
        wait_for(lambda: not editor.worker)
        assert editor.steps[0]["sql"] == "SELECT id FROM jobs", editor.status.text()
        editor.tools.configure("limit")
        wait_for(lambda: not editor.worker)
        assert offered[-1] == ("output", {"jobs", "output"})
        assert editor.output_columns() == (("id", "INTEGER"),)
        updated = service.save_task(replace(saved, name="Edited", plan=editor.plan()))
        assert updated.plan.sources[1] == saved.plan.sources[1]
        active = sql_plan(updated.plan.sources, "FROM updates")
        with pytest.raises(CdwError):
            service.save_task(replace(updated, plan=active))
        with pytest.raises(CdwError):
            service.preview_plan(active, final_only=True)
    finally:
        editor.dispose()
        editor.deleteLater()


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
    window.show_page(PageId.TASKS)
    page = window.page(PageId.TASKS)
    page.table.selectRow(0)
    assert marker.read_text() == "2"
    page.edit_button.click()
    editor = page.editor
    assert editor.window() is window
    wait_for(lambda: not editor.data_editor.preview_busy)
    assert str(editor.data_editor.preview.model().result.rows[0][0]) == "3"
    editor.tabs.setCurrentIndex(1)
    editor.tabs.setCurrentIndex(0)
    window.show_page(PageId.SQL)
    window.show_page(PageId.TASKS)
    assert page.editor is editor and not editor.data_editor.preview_busy and marker.read_text() == "3"
    editor.back_button.click()
    assert page.editor is None
    assert str(json.loads(tasks.run_task(task.id).stdout)["rows"][0][0]) == "4"
    assert not service.workspace_tables()
    assert not tasks.result_task_choices()


def test_editor_only_runs_new_presets_until_explicit_refresh(application, window, tmp_path):
    service = window.service
    log = tmp_path / "commands"
    command = ("import sys; open(sys.argv[1], 'a').write(sys.argv[2]); "
               "print('[{\"id\": 1}]')")
    presets = [service.save_preset(replace(make_preset(service.config, memory=True),
               name=name, table_name=name, arguments=("-c", command, str(log), name))) for name in ("a", "b")]
    dialog = TaskEditor(service.tasks, theme=window.page(PageId.TASKS).theme)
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
    ed.run_preview()
    wait_for(lambda: ed.worker is None)
    assert log.read_text() == "ab"
    ed.load_button.click()
    wait_for(lambda: ed.worker is None)
    assert log.read_text() == "abab"
    while ed.sources:
        ed.source_list.setCurrentRow(0)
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


def configure_helper(ed, kind, fill, monkeypatch, *, register=False):
    def submit(dialog):
        fill(dialog)
        (dialog.register_button if register else dialog.submit_button).click()
        return dialog.result()

    with monkeypatch.context() as patch:
        patch.setattr(StepDialog, "exec", submit)
        ed.tools.configure(kind)
        wait_for(lambda: ed.worker is None)


def test_manual_sql_and_buttons_share_one_editable_query(application, window, sources, tmp_path, monkeypatch):
    service = window.service.tasks
    dialog = TaskEditor(service, theme=window.page(PageId.TASKS).theme)
    dialog.show()
    ed = dialog.data_editor
    ed._commit([sources[0]], [], source_index=0)
    wait_for(lambda: ed.worker is None)
    raw = "SELECT id, cpu * 2 AS doubled, '한글;' AS label FROM jobs WHERE cpu > 10; -- keep"
    ed.sql.setPlainText(raw)
    ed._commit(list(sources[:2]), [], source_index=1)
    wait_for(lambda: ed.worker is None)
    assert ed.sql.toPlainText() == raw and ed.actions.isEnabled()
    previous = ed.preview.model().result

    def configure_filter(step):
        column, op, value = step.fields["conditions"].rows[0]
        column.setCurrentText("doubled")
        assert column.currentText() == "doubled"
        op.setCurrentText(">")
        value.setText("40")

    configure_helper(ed, "filter", configure_filter, monkeypatch)
    combined = ed.sql.toPlainText()
    assert "cpu * 2" in combined and "WHERE cpu > 10" in combined and '"doubled" >' in combined
    assert ed.preview.model().result is previous
    target = Destination(str(tmp_path / "edited.duckdb"), "saved")
    register_table(target, [("id", "INTEGER"), ("doubled", "INTEGER"), ("label", "VARCHAR")])
    assert not ed.steps and not ed.plan(target).steps
    ed.sql.undo()
    assert ed.sql.toPlainText() == raw and not ed.steps
    ed.sql.redo()
    assert ed.sql.toPlainText() == combined
    register_step(ed, "filtered")
    assert ed.preview.model().result.rows == ((2, 44, "한글;"),), ed.status.text()
    assert ed.steps == [dict(kind="sql", name="filtered", sql=combined, input="jobs")]
    assert ed.step_list.count() == 1 and not ed.step_name.text()
    assert not ed.apply_button.isEnabled()
    task = service.save_task(save_task(ed.plan(target)))
    assert task.plan.steps[0]["sql"] == combined and '"filtered"' in task.plan.sql
    assert ed.sql.toPlainText() == ""
    previous = ed.preview.model().result
    ed.sql.setPlainText('SELECT * FROM "filtered" LIMIT 0')
    assert ed.worker is None and ed.preview.model().result is previous
    assert service.preview_plan(ed.plan())[0].rows == ((2, 44, "한글;"),)
    dialog.reject()
    reopened = TaskEditor(service, service.get_task(task.id), theme=window.page(PageId.TASKS).theme)
    assert not reopened.data_editor.sql.toPlainText()
    assert reopened.data_editor.steps == list(task.plan.steps)
    reopened.reject()
    service.run_task(task.id)
    with duckdb.connect(target.path) as db:
        assert db.execute("SELECT * FROM saved").fetchall() == [(2, 44, "한글;")]


def test_checking_steps_refreshes_only_applied_sql_and_persists(window, sources, tmp_path):
    tasks = window.service.tasks
    dialog = TaskEditor(tasks, theme=window.page(PageId.TASKS).theme)
    dialog.show()
    ed = dialog.data_editor
    steps = [dict(kind="sql", name="high_cpu", input="jobs", sql="SELECT * FROM jobs WHERE cpu > 10"),
             dict(kind="sql", name="top", input="high_cpu",
                  sql='SELECT cpu FROM "high_cpu" ORDER BY cpu DESC LIMIT 1'),
             dict(kind="sql", name="total", input="top", sql="SELECT sum(cpu)::BIGINT AS value FROM top")]
    ed._commit([sources[0]], steps, source_index=0)
    wait_for(lambda: ed.worker is None)
    assert ed.preview.model().result.rows == ((22,),)
    table = ed.step_list
    assert all(table.item(row).checkState() == Qt.Checked for row in range(3))
    ed.sql.setPlainText("SELECT unfinished FROM")
    ed.step_name.setText("next")
    pos = table.leading_rect(table.visualItemRect(table.item(1))).center()
    QTest.mouseClick(table.viewport(), Qt.LeftButton, pos=pos)
    wait_for(lambda: ed.worker is None)
    assert ed.preview.model().result.rows == ((40,),), ed.status.text()
    assert ed.steps[1] == dict(steps[1], enabled=False)
    assert ed.sql.toPlainText() == "SELECT unfinished FROM" and ed.step_name.text() == "next"
    target = Destination(str(tmp_path / "checked.duckdb"), "saved")
    register_table(target, [("value", "BIGINT")])
    task = tasks.save_task(save_task(ed.plan(target)))
    assert "LIMIT 1" not in task.plan.sql
    assert tasks.preview_plan(sql_plan(task.plan.sources, task.plan.sql))[0].rows == ((40,),)
    dialog.reject()
    tasks.run_task(task.id)
    with duckdb.connect(target.path) as db:
        assert db.execute("SELECT * FROM saved").fetchall() == [(40,)]
    reopened = TaskEditor(tasks, tasks.get_task(task.id), theme=window.page(PageId.TASKS).theme)
    reopened.show()
    ed = reopened.data_editor
    table = ed.step_list
    assert table.item(1).checkState() == Qt.Unchecked
    wait_for(lambda: ed.worker is None)
    assert ed.preview.model().result.rows == ((40,),)
    with duckdb.connect(target.path) as db:
        assert db.execute("SELECT * FROM saved").fetchall() == [(40,)]
    table.item(2).setCheckState(Qt.Unchecked)
    wait_for(lambda: ed.worker is None)
    assert ed.sql.toPlainText() == ""
    assert ed.preview.model().rowCount() == 2 and not ed.has_draft
    table.item(0).setCheckState(Qt.Unchecked)
    wait_for(lambda: ed.worker is None)
    assert ed.sql.toPlainText() == ""
    assert ed.preview.model().rowCount() == 3 and not ed.has_draft
    for row in reversed(range(3)):
        table.item(row).setCheckState(Qt.Checked)
    wait_for(lambda: ed.worker is None)
    assert ed.preview.model().result.rows == ((22,),)
    assert ed.sql.toPlainText() == ""
    reopened.reject()


def test_multiple_helpers_register_the_exact_editor_text_as_one_step(application, window, sources, monkeypatch):
    dialog = TaskEditor(window.service.tasks, theme=window.page(PageId.TASKS).theme)
    dialog.show()
    ed = dialog.data_editor
    ed._commit(list(sources[:2]), [], source_index=1)
    wait_for(lambda: ed.worker is None)
    previous = ed.preview.model().result
    ed.tools.insert_sql([JOIN])
    assert ed.worker is None
    configure_helper(ed, "limit", lambda d: d.fields["count"].setText("2"), monkeypatch)
    assert not ed.steps and ed.preview.model().result is previous
    text = ed.sql.toPlainText()
    assert text.count("WITH ") == 1 and "JOIN" in text and "LIMIT 2" in text
    register_step(ed, "joined_subset")
    assert ed.preview.model().rowCount() == 2
    assert ed.steps == [dict(kind="sql", name="joined_subset", input="jobs", sql=text)]
    assert ed.sql.toPlainText() == ""
    ed.sql.setPlainText('SELECT count(*) FROM "joined_subset"')
    register_step(ed, "total")
    assert ed.preview.model().result.rows == ((2,),)
    assert ed.step_list.item(1).data(Qt.AccessibleDescriptionRole) == "2."
    dialog.reject()


def test_apply_sql_and_edit_steps_with_unfinished_draft(application, window, sources, monkeypatch):
    dialog = TaskEditor(window.service.tasks, theme=window.page(PageId.TASKS).theme)
    dialog.show()
    ed = dialog.data_editor
    ed._commit([sources[0]], [], source_index=0)
    wait_for(lambda: ed.worker is None)
    ed.sql.setPlainText("SELECT * FROM jobs WHERE cpu > 10")
    register_step(ed, "high_cpu")
    assert len(ed.steps) == 1 and ed.preview.model().rowCount() == 2
    assert ed.step_list.item(0).data(Qt.AccessibleDescriptionRole) == "1."
    assert ed.step_list.item(0).text() == "high_cpu"
    assert ed.step_list.currentRow() == -1 and not ed.step_list.selectedItems()
    assert ed.sql.toPlainText() == ""
    assert ed.step_name.placeholderText() == tr("plan.new_step_name")
    assert ed.steps[0]["sql"] == "SELECT * FROM jobs WHERE cpu > 10"
    ed.sql.setPlainText("SELECT bad FROM")
    previous = ed.preview.model().result
    register_step(ed, "invalid")
    assert ed.preview.model().result is previous
    assert ed.step_name.text() == "invalid"
    assert len(ed.steps) == 1 and ed.sql.toPlainText() == "SELECT bad FROM"
    ed.step_list.setCurrentRow(0)
    assert ed.step_list.isEnabled() and ed.step_buttons[0].isEnabled()
    monkeypatch.setattr(CdwMessageBox, "question", lambda *_: CdwMessageBox.No)
    ed.step_buttons[0].click()
    assert ed.sql.toPlainText() == "SELECT bad FROM" and ed.step_name.text() == "invalid"
    assert not ed.reload_step_button.isVisible()
    monkeypatch.setattr(CdwMessageBox, "question", lambda *_: CdwMessageBox.Yes)
    ed.step_buttons[0].click()
    assert ed.sql.toPlainText() == ed.steps[0]["sql"] and ed.step_name.text() == "high_cpu"
    assert ed.reload_step_button.isVisible() and ed.apply_button.toolTip() == tr("plan.apply")
    ed.sql.setPlainText("SELECT * FROM jobs WHERE cpu > 20")
    assert ed.preview.model().result is previous and not ed.worker
    ed.apply_button.click()
    wait_for(lambda: ed.worker is None)
    assert ed.preview.model().rowCount() == 1 and ed.steps[0]["sql"].endswith("> 20")
    assert ed.sql.toPlainText() == "" and not ed.step_name.text()
    assert len(ed.steps) == 1 and not ed.reload_step_button.isVisible()
    ed.sql.setPlainText("SELECT bad FROM")
    monkeypatch.setattr(CdwMessageBox, "question", lambda *_: CdwMessageBox.No)
    dialog.save_button.click()
    wait_for(lambda: not dialog.saving.busy)
    assert not dialog.saved_task and ed.sql.toPlainText() == "SELECT bad FROM"
    ed.step_list.setCurrentRow(0)
    ed.step_buttons[1].click()
    wait_for(lambda: ed.worker is None)
    assert not ed.steps and ed.sql.toPlainText() == "SELECT bad FROM"
    dialog.reject()


def test_double_click_edits_step_in_place_and_preserves_following_steps(application, window, sources, monkeypatch):
    dialog = TaskEditor(window.service.tasks, theme=window.page(PageId.TASKS).theme)
    dialog.show()
    ed = dialog.data_editor
    first = dict(kind="sql", name="filtered", input="jobs", sql="SELECT * FROM jobs WHERE cpu > 10; -- keep")
    second = dict(kind="sql", name="total", input="filtered", sql="SELECT count(*) FROM filtered")
    ed._commit([sources[0]], [first, second], source_index=0)
    wait_for(lambda: not ed.preview_busy)
    assert ed.preview.model().result.rows == ((2,),)
    assert set(ed.sql.catalog.tables) == {("jobs",), ("filtered",), ("total",)}
    assert "cpu" in ed.sql.catalog.tables[("filtered",)]
    ed.split.setSizes((0, 400))
    application.processEvents()
    table = ed.step_list
    pos = table.visualItemRect(table.item(0)).center()
    QTest.mouseClick(table.viewport(), Qt.LeftButton, pos=pos)
    QTest.mouseDClick(table.viewport(), Qt.LeftButton, pos=pos)
    wait_for(lambda: not ed.preview_busy)
    application.processEvents()
    assert application.activeModalWidget() is None
    assert ed.sql.isEnabled() and ed.sql.height() > 0 and ed.sql.toPlainText() == first["sql"]
    assert ed.step_name.text() == "filtered" and not ed.has_unapplied_changes
    assert set(ed.sql.catalog.tables) == {("jobs",)}
    ed.sql.setPlainText("SELECT missing FROM jobs")
    wait_for(lambda: "missing" in ed.sql_panel.diagnostic.text())
    filtered = ((2, "PEND", 22), (1, "PEND", 18))
    assert ed.preview.model().result.rows == filtered
    register_step(ed, "total")
    assert ed.status.text() == tr("plan.duplicate")
    ed.step_name.setText("filtered")
    ed.apply_button.click()
    wait_for(lambda: not ed.preview_busy)
    assert ed.steps == [first, second] and ed.reload_step_button.isVisible()
    assert ed.preview.model().result.rows == filtered
    table.setCurrentRow(1)
    monkeypatch.setattr(CdwMessageBox, "question", lambda *_: CdwMessageBox.No)
    ed.edit()
    assert ed.sql.toPlainText() == "SELECT missing FROM jobs" and table.currentRow() == 0
    ed.sql.setPlainText("SELECT * FROM jobs WHERE cpu > 20")
    configure_helper(ed, "limit", lambda d: d.fields["count"].setText("5"), monkeypatch)
    assert "LIMIT 5" in ed.sql.toPlainText()
    QTest.keyClick(ed.step_name, Qt.Key_Return)
    wait_for(lambda: not ed.preview_busy)
    assert ed.preview.model().result.rows == ((1,),), ed.status.text()
    assert len(ed.steps) == 2 and ed.steps[1] == second and ed.steps[0]["input"] == "jobs"
    assert ed.sql.toPlainText() == "" and not ed.has_unapplied_changes
    assert ("total",) in ed.sql.catalog.tables
    assert ed.apply_button.toolTip() == tr("plan.register")
    dialog.reject()


def test_switch_step_confirms_only_unsaved_input(window, sources, monkeypatch):
    dialog = TaskEditor(window.service.tasks, theme=window.page(PageId.TASKS).theme)
    dialog.show()
    ed = dialog.data_editor
    steps = [dict(kind="sql", name="first", input="jobs", sql="SELECT * FROM jobs"),
             dict(kind="sql", name="second", input="first", sql="SELECT count(*) FROM first")]
    ed._commit([sources[0]], steps, source_index=0)
    wait_for(lambda: not ed.preview_busy)
    prompts = []
    def confirm(parent, title, text):
        prompts.append(text)
        return CdwMessageBox.Yes

    monkeypatch.setattr(CdwMessageBox, "question", confirm)
    ed.step_name.setText("draft")
    ed.step_list.doubleClicked.emit(ed.step_list.model().index(0, 0))
    wait_for(lambda: not ed.preview_busy)
    assert prompts == [tr("plan.discard_for_edit").format(name="first")]
    ed.step_list.doubleClicked.emit(ed.step_list.model().index(1, 0))
    wait_for(lambda: not ed.preview_busy)
    assert ed.step_name.text() == "second" and len(prompts) == 1
    ed.sql.setPlainText("changed SQL")
    ed.step_list.doubleClicked.emit(ed.step_list.model().index(1, 0))
    wait_for(lambda: not ed.preview_busy)
    assert ed.sql.toPlainText() == "changed SQL" and len(prompts) == 1
    ed.step_list.doubleClicked.emit(ed.step_list.model().index(0, 0))
    wait_for(lambda: not ed.preview_busy)
    assert len(prompts) == 2 and ed.sql.toPlainText() == steps[0]["sql"]
    ed.step_name.setText("renamed")
    ed.step_list.doubleClicked.emit(ed.step_list.model().index(1, 0))
    wait_for(lambda: not ed.preview_busy)
    assert len(prompts) == 3 and ed.step_name.text() == "second"
    ed.apply_button.click()
    assert ed.steps == steps and ed.sql.toPlainText() == ""
    assert not ed.has_unapplied_changes
    dialog.reject()


def test_add_step_starts_a_draft_without_changing_preview(application, window, sources, monkeypatch):
    dialog = TaskEditor(window.service.tasks, theme=window.page(PageId.TASKS).theme)
    dialog.show()
    ed = dialog.data_editor
    button = ed.add_step_button
    assert not button.isEnabled() and not button.text() and button.toolTip() == tr("plan.add_step")
    ed._commit(list(sources[:2]), [], source_index=1)
    wait_for(lambda: not ed.preview_busy)
    assert button.isEnabled() and button.geometry().right() < ed.step_buttons[0].x()
    previous = ed.preview.model().result
    ed.step_name.setText("unfinished")
    prompts = []

    def confirm(parent, title, prompt):
        prompts.append(prompt)
        return CdwMessageBox.Yes

    monkeypatch.setattr(CdwMessageBox, "question", confirm)
    ed.split.setSizes((0, 400))
    application.processEvents()
    QTest.mouseClick(button, Qt.LeftButton)
    application.processEvents()
    assert prompts == [tr("plan.discard_for_new")]
    assert ed.sql.height() > 0 and ed.sql.toPlainText() == ""
    assert not ed.step_name.text() and not ed.steps and not ed.apply_button.isEnabled()
    assert ed.preview.model().result is previous and not ed.preview_busy
    ed.step_name.setText("first")
    assert not ed.apply_button.isEnabled()
    ed.sql.setPlainText('SELECT * FROM "jobs"')
    assert ed.has_draft
    register_step(ed, "first")
    assert ed.steps[0]["input"] == "jobs"
    dialog.reject()


def test_add_step_switches_from_saved_edit_to_last_checked_step(window, sources, monkeypatch):
    first = dict(kind="sql", name="filtered", input="jobs", sql="SELECT * FROM jobs WHERE cpu > 10")
    skipped = dict(kind="limit", name="skipped", input="filtered", count="1", enabled=False)
    tasks = window.service.tasks
    task = TaskDefinition("saved", "Stats", sys.executable, ("{input}",), None, {}, TaskInputFormat.CDW_JSON,
                          ",", ExecutionPolicy(10, 65536), plan=TaskPlan(sources[:1], (first, skipped)))
    tasks.save_task(task)
    dialog = TaskEditor(tasks, tasks.get_task(task.id), theme=window.page(PageId.TASKS).theme)
    dialog.show()
    ed = dialog.data_editor
    wait_for(lambda: not ed.preview_busy and ed.preview.model().result is not None)
    previous = ed.preview.model().result
    answers = iter([CdwMessageBox.No, CdwMessageBox.Yes])
    monkeypatch.setattr(CdwMessageBox, "question", lambda *_: next(answers))
    ed.edit_sql(0)
    ed.add_step_button.click()
    assert ed.sql.toPlainText() == "" and not ed.step_name.text()
    ed.edit_sql(0)
    ed.sql.setPlainText("SELECT id FROM jobs")
    ed.add_step_button.click()
    assert ed.step_name.text() == "filtered" and ed.sql.toPlainText() == "SELECT id FROM jobs"
    assert ed.step_list.currentRow() == 0 and ed.reload_step_button.isVisible()
    ed.add_step_button.click()
    assert ed.sql.toPlainText() == "" and not ed.step_name.text()
    assert ed.step_list.currentRow() == -1 and not ed.step_list.selectedItems()
    assert not ed.reload_step_button.isVisible() and ed.apply_button.toolTip() == tr("plan.register")
    assert ed.steps == [first, skipped] and ed.preview.model().result is previous and not ed.preview_busy
    def prepare(dlg):
        assert dlg.base.currentData() == "filtered"
        dlg.fields["count"].setText("1")
        dlg.submit_button.click()
        return dlg.result()

    monkeypatch.setattr(StepDialog, "exec", prepare)
    ed.tools.configure("limit")
    assert 'FROM "filtered"' in ed.sql.toPlainText()
    assert ed.steps == [first, skipped] and ed.preview.model().result is previous
    ed.sql.setPlainText("SELECT count(*) FROM filtered")
    register_step(ed, "total")
    assert ed.steps[:2] == [first, skipped] and ed.steps[2]["input"] == "filtered"
    assert ed.preview.model().result.rows == ((2,),)
    dialog.reject()


def test_inline_edit_reload_and_unchecked_sql_step(window, sources):
    dialog = TaskEditor(window.service.tasks, theme=window.page(PageId.TASKS).theme)
    dialog.show()
    ed = dialog.data_editor
    step = dict(kind="sql", name="first", input="jobs", sql='SELECT * FROM "jobs" LIMIT 2', enabled=False)
    ed._commit([sources[0]], [step], source_index=0)
    wait_for(lambda: not ed.preview_busy)
    ed.step_list.doubleClicked.emit(ed.step_list.model().index(0, 0))
    wait_for(lambda: not ed.preview_busy)
    assert ed.sql.toPlainText() == 'SELECT * FROM "jobs" LIMIT 2'
    assert ed.toolbar.heading.text() == "SQL"
    assert not ed.reload_step_button.text() and ed.reload_step_button.toolTip() == tr("plan.reload_step")
    previous = ed.preview.model().result
    ed.sql.setPlainText("unfinished edit")
    ed.step_name.setText("renamed")
    ed.reload_step_button.click()
    assert ed.sql.toPlainText() == 'SELECT * FROM "jobs" LIMIT 2' and ed.step_name.text() == "first"
    assert ed.reload_step_button.isVisible() and not ed.has_draft
    assert ed.preview.model().result is previous and ed.worker is None
    ed.sql.setPlainText("another edit")
    QTest.keyClick(ed.sql, Qt.Key_Escape)
    assert dialog.isVisible() and ed.reload_step_button.isVisible()
    assert ed.steps == [step] and ed.sql.toPlainText() == "another edit"
    ed.sql.setPlainText("SELECT * FROM jobs LIMIT 1")
    register_step(ed, "edited")
    assert len(ed.steps) == 1 and ed.steps[0]["name"] == "edited"
    assert not ed.steps[0]["enabled"] and ed.preview.model().rowCount() == 3
    ed.step_list.item(0).setCheckState(Qt.Checked)
    wait_for(lambda: not ed.preview_busy)
    assert ed.preview.model().rowCount() == 1
    dialog.reject()


def test_edit_structured_steps_without_running_the_sql_draft(application, window, sources):
    from test_result_workflow_ui import modal
    dialog = TaskEditor(window.service.tasks, theme=window.page(PageId.TASKS).theme)
    dialog.show()
    ed = dialog.data_editor
    ed._commit([sources[0]], [dict(kind="limit", name="first", input="jobs", count="2"),
                              dict(kind="sort", name="sorted", input="first", sort=[["cpu", "desc"]])],
               source_index=0)
    wait_for(lambda: ed.worker is None)
    ed.sql.setPlainText("unfinished query")
    ed.step_list.setCurrentRow(0)
    modal(application, ed.step_buttons[0].click, StepDialog, lambda d: d.fields["count"].setText("1"))
    wait_for(lambda: ed.worker is None)
    assert ed.preview.model().result.rows == ((1, "RUN", 10),)
    ed.step_buttons[3].click()
    wait_for(lambda: ed.worker is None)
    assert [step["name"] for step in ed.steps] == ["sorted", "first"]
    items = [ed.step_list.item(r) for r in range(2)]
    assert [(item.data(Qt.AccessibleDescriptionRole), item.text()) for item in items] == [
        ("1.", "sorted"), ("2.", "first")]
    assert ed.preview.model().result.rows == ((2, "PEND", 22),)
    assert ed.sql.toPlainText() == "unfinished query"
    dialog.reject()


def test_inline_step_name_is_required_and_unique(window, sources):
    dialog = TaskEditor(window.service.tasks, theme=window.page(PageId.TASKS).theme)
    dialog.show()
    ed = dialog.data_editor
    ed._commit([sources[0]], [dict(kind="limit", name="recent", input="jobs", count="2")], source_index=0)
    wait_for(lambda: ed.worker is None)
    ed.sql.setPlainText("SELECT * FROM recent WHERE cpu > 10")
    ed.step_name.setText("  ")
    assert not ed.apply_button.isEnabled()
    for invalid in ("Jobs", "RECENT"):
        register_step(ed, invalid)
        assert ed.step_name.text() == invalid and ed.status.text() == tr("plan.duplicate")
        assert len(ed.steps) == 1 and ed.has_draft
    register_step(ed, "high cpu")
    assert ed.status.text() == tr("sql.invalid_name") and len(ed.steps) == 1
    ed.step_name.setText("high_cpu")
    QTest.keyClick(ed.step_name, Qt.Key_Return)
    wait_for(lambda: ed.worker is None)
    assert ed.steps[1]["name"] == "high_cpu" and ed.step_list.item(1).data(Qt.AccessibleDescriptionRole) == "2."
    assert not ed.step_name.text() and not ed.has_draft
    dialog.reject()


def test_task_table_shows_last_row_for_source_sql_and_step(window, sources):
    with duckdb.connect(sources[0].path) as db:
        db.execute("CREATE OR REPLACE TABLE jobs AS SELECT i AS id FROM range(2501) r(i)")
    dialog = TaskEditor(window.service.tasks, theme=window.page(PageId.TASKS).theme)
    dialog.show()
    ed = dialog.data_editor
    ed._commit([sources[0]], [], source_index=0)
    wait_for(lambda: ed.worker is None)
    model = ed.preview.model()
    assert model.rowCount() == 2501 and not model.result.truncated
    ed.sql.setPlainText("SELECT id FROM jobs ORDER BY id DESC")
    register_step(ed, "descending")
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
    dialog = TaskEditor(tasks, theme=window.page(PageId.TASKS).theme)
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
    tree = page.schema_tree
    assert page.catalog.isAncestorOf(tree) and page.catalog.heading.text() == "테이블"
    assert page.attach_action.text() == "DB 연결"
    assert page.collect_button.text() == "수집" and page.collect_button.isEnabled()
    assert tree.preset_items[preset.id].text(2) == "미수집"
    monkeypatch.setattr(CdwFileDialog, "getOpenFileName", lambda *_: ("", ""))
    page.attach_action.trigger()
    assert not tree.linked_items and page.selected_preset_id == preset.id
    page.db_menu_button.click()
    menu = page.db_menu
    assert [action.text() for action in menu.actions()] == ["DB 연결", "DB 연결 해제", "새 테이블"]
    assert [action.isEnabled() for action in menu.actions()] == [True, False, True]
    QTest.keyClick(menu, Qt.Key_Escape)
    path = sources[0].path
    monkeypatch.setattr(CdwFileDialog, "getOpenFileName", lambda *_: (str(path), ""))
    page.sql_editor.setPlainText("SELECT 42")
    page.db_menu_button.click()
    QTest.mouseClick(menu, Qt.LeftButton, pos=menu.actionGeometry(page.attach_action).center())
    idle(application, window)
    assert page.sql_editor.toPlainText() == "SELECT 42"
    assert len(tree.linked_items) == 3
    people = next(i for i in tree.linked_items.values() if i.text(1) == "people")
    tree.setCurrentItem(people)
    assert not page.selected_preset_id
    assert not page.collect_button.isEnabled() and not page.edit_button.isEnabled()
    assert page.collect_button.text() == "DB 연결됨"
    assert page.collect_options_button.isHidden() and not page.collect_options_button.isEnabled()
    assert page.result_tabs.count() == 0
    tree.itemDoubleClicked.emit(people, 1)
    idle(application, window)
    assert page.result_tabs.current_pane().source_model.rowCount() == 2
    assert not page.sql_editor.toPlainText()
    assert "SELECT 42" in page.drafts.recent
    monkeypatch.setattr(CdwCommandMenu, "exec", lambda menu, pos: menu.actions()[1])
    tree.customContextMenuRequested.emit(tree.visualItemRect(people).center())
    assert ".main.people;" in page.sql_editor.toPlainText()
    page.sql_editor.undo()
    assert not page.sql_editor.toPlainText()
    page.refresh_tables_button.click()
    idle(application, window)
    assert tree.currentItem().text(1) == "people"
    page.db_menu_button.click()
    assert all(action.isEnabled() and not action.icon().isNull() for action in menu.actions())
    detach = menu.actions()[1]
    assert detach is page.detach_action
    QTest.mouseClick(menu, Qt.LeftButton, pos=menu.actionGeometry(detach).center())
    idle(application, window)
    assert not tree.linked_items and page.selected_preset_id == preset.id
    assert page.collect_button.isEnabled() and page.edit_button.isEnabled()
    assert page.collect_button.text() == "수집"
    assert not page.collect_options_button.isHidden() and page.collect_options_button.isEnabled()
    assert not page.sql_editor.toPlainText()


def test_same_named_tables_remain_distinct_with_independent_sql(application, window, tmp_path, monkeypatch):
    page = window.page(PageId.SQL)
    tree = page.schema_tree
    page.sql_editor.setPlainText("SELECT 42")
    for index in range(2):
        path = tmp_path / str(index) / "output.duckdb"
        path.parent.mkdir()
        with duckdb.connect(path) as db:
            db.execute(f'CREATE TABLE "job hosts" AS SELECT {index} AS id')
        monkeypatch.setattr(CdwFileDialog, "getOpenFileName", lambda *_: (str(path), ""))
        page.attach_action.trigger()
        idle(application, window)
    # Catalog aliases are hashed. Follow the file order shown in the tree.
    first, second = (tree.topLevelItem(i).child(0) for i in range(2))
    assert first.parent().text(1) != second.parent().text(1)
    for i, item in enumerate((first, second)):
        tree.setCurrentItem(item)
        tree.itemDoubleClicked.emit(item, 1)
        idle(application, window)
        assert page.result_tabs.current_pane().current_result().rows == ((i,),)
        assert not page.sql_editor.toPlainText()
    page.detach_action.trigger()
    idle(application, window)
    assert len(tree.linked_items) == 1 and not page.sql_editor.toPlainText()


def test_catalog_context_refresh_reads_metadata_without_collecting(application, window, tmp_path, monkeypatch):
    page = window.page(PageId.SQL)
    tree, service = page.schema_tree, window.service
    preset = service.save_preset(make_preset(service.config))
    page.refresh_presets(preset.id)
    idle(application, window)
    service.save_preset(replace(preset, name="renamed_preset"))
    page.sql_editor.setPlainText("SELECT 42")

    def refresh(menu, pos):
        assert menu.property("cdwCommandMenu")
        commands = [a for a in menu.actions() if not a.isSeparator()]
        assert all(not a.icon().isNull() for a in commands)
        return next(a for a in commands if a.text() == tr("common.refresh"))

    monkeypatch.setattr(CdwCommandMenu, "exec", refresh)
    monkeypatch.setattr(service, "collect", lambda *a, **kw: pytest.fail("Refresh ran the preset"))
    tree._file_menu(tree.visualItemRect(tree.preset_items[preset.id]).center())
    idle(application, window)
    assert tree.preset_items[preset.id].text(1) == "renamed_preset"
    assert page.selected_preset_id == preset.id and not tree.collected

    path = service.create_database(tmp_path / "menu.duckdb")
    service.save_schema(path, TableSchema("jobs", (Column("id", "BIGINT"),)))
    window.controller.attach_database(path)
    idle(application, window)
    service.save_schema(path, TableSchema("added", (Column("status", "VARCHAR"),)))
    item = tree.groups[path].child(0)
    tree._file_menu(tree.visualItemRect(item).center())
    idle(application, window)
    assert tree.groups[path].childCount() == 2
    assert tree.currentItem().text(1) == "jobs" and tree.selected_file() == path
    assert page.sql_editor.toPlainText() == "SELECT 42" and page.result_tabs.count() == 0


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
    assert root.text(1) == "프리셋" and preset.table_name in root.child(0).text(1)
    assert first.text(1) == "first.db" and second.text(1) == "second.db"
    assert first.text(0) == "파일" and first.child(0).text(0) == "테이블"
    assert first.child(0).child(0).text(1) == "id"
    first_label = first.child(0).text(1)
    tree.setCurrentItem(root.child(0))
    tree.itemDoubleClicked.emit(root.child(0), 1)
    idle(application, window)
    assert page.selected_preset_id == preset.id and not page.detach_action.isEnabled()
    assert page.collect_button.text() == "수집" and page.collect_button.isEnabled()
    for path in files:
        service.save_schema(path, TableSchema("added", (Column("value", "INTEGER"),)))
    second.setExpanded(False)
    first.child(0).setExpanded(True)
    tree.setCurrentItem(first)
    assert page.detach_action.isEnabled() and not page.drop_button.isEnabled()
    page.refresh_tables_button.click()
    idle(application, window)
    assert tree.currentItem() is first
    assert first.childCount() == 2 and second.childCount() == 1
    assert all(item.text(0) == "테이블" for item in tree.linked_items.values())
    assert first.child(1).isExpanded() and not second.isExpanded()
    assert [t.storage_key for t in tree.tables if t.display_name == "added"] == [files[0]]
    assert len(tree.linked_items) == 3
    assert first.child(1).text(1) == first_label
    assert not page.selected_preset_id and not page.sql_editor.toPlainText()
    def choose(menu, pos):
        return next(action for action in menu.actions() if action.text() == selected)

    monkeypatch.setattr(CdwCommandMenu, "exec", choose)
    selected = tr("schema.new_table")
    tree.customContextMenuRequested.emit(tree.visualItemRect(second).center())
    idle(application, window)
    assert page.properties.path_edit.text() == files[1] and page.properties.original is None
    page.results.close_result_tab(page.result_tabs.currentIndex())
    selected = tr("common.refresh")
    tree.customContextMenuRequested.emit(tree.visualItemRect(second).center())
    idle(application, window)
    assert second.childCount() == 2 and tree.selected_file() == files[1]
    selected = tr("dbfile.detach")
    tree.customContextMenuRequested.emit(tree.visualItemRect(first).center())
    idle(application, window)
    assert set(tree.linked_files) == {files[1]}
    assert [tree.topLevelItem(i).text(1) for i in range(2)] == ["프리셋", "second.db"]
    assert len(tree.linked_items) == 2
    with pytest.raises(CdwError):
        service.linked_tables(files[0])


def test_connect_task_output_edit_locally_and_detach(application, window, sources, tmp_path, monkeypatch):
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
        page.attach_action.trigger()
        idle(application, window)
        assert page.schema_tree.topLevelItemCount() == 1
        assert len(page.schema_tree.linked_items) == 1 and page.schema_tree.currentItem().text(1) == "people"
        assert page.collect_button.text() == "DB 연결됨" and not page.collect_button.isEnabled()
        assert not page.sql_editor.toPlainText()
    file = page.schema_tree.topLevelItem(0)
    assert file.text(1) == path.name and file.childCount() == 1
    page.schema_tree.setCurrentItem(file)
    assert page.detach_action.isEnabled() and not page.drop_button.isEnabled()
    item = file.child(0)
    page.schema_tree.setCurrentItem(item)
    assert item.text(1) == "people" and page.drop_button.isEnabled()
    page.schema_tree.itemDoubleClicked.emit(item, 1)
    idle(application, window)
    sql = page.PREVIEW_SQL.format(table=item.data(0, Qt.UserRole))
    pane = page.result_tabs.current_pane()
    assert pane.proxy.setData(pane.proxy.index(0, 1), "edited")
    changed_id = pane.snapshot.result.rows[0][0]
    assert pane.dirty and page.database_button.isEnabled()
    original = pane.snapshot.result.rows[0][1]
    assert service.query_workspace(None, sql).result.rows[0][1] == original
    page.sql_editor.setPlainText("INSERT INTO people VALUES (3,'new')")
    page.query_button.click()
    idle(application, window)
    page.schema_tree.setCurrentItem(page.schema_tree.topLevelItem(0))
    page.detach_action.trigger()
    idle(application, window)
    assert page.schema_tree.topLevelItemCount() == 1 and pane.source_model.editable
    assert page.schema_tree.topLevelItem(0).text(1) == "임시"
    assert page.schema_tree.temporary_items[pane.label].parent() is page.schema_tree.topLevelItem(0)
    assert not pane.source and not pane.snapshot.editable_file
    assert pane.proxy.index(0, 1).data() == "edited"
    assert pane.proxy.setData(pane.proxy.index(0, 1), "local")
    with duckdb.connect(str(path)) as db:
        assert db.execute("SELECT username FROM people WHERE id=?", [changed_id]).fetchone() == (original,)
        assert db.execute("SELECT username FROM people WHERE id=3").fetchone() is None
    assert pane.source_model.grid[-1] == (3, "new")
    page.attach_action.trigger()
    idle(application, window)
    with pytest.raises(CdwError):
        service.save_edits(pane.snapshot.id, [(0, 1, "stale")])
    assert ("temp", "main", "people") in page.sql_editor.catalog.tables
    page._open_sql(page.schema_tree.temporary_items["people"])
    assert 'temp.main."people"' in page.sql_editor.toPlainText()
    assert page.sql_editor.catalog.diagnose(page.sql_editor.toPlainText()) is None
    temporary = query(application, window, "SELECT * FROM temp.main.people WHERE id=3")
    assert temporary.source_model.grid[0] == (3, "new")
    reconnected = query(application, window, sql)
    assert reconnected.source_model.editable and reconnected.source_model.grid[0][1] == original


def test_task_splitter_can_collapse_sql_without_hiding_tools(application, window):
    dialog = TaskEditor(window.service.tasks, theme=window.page(PageId.TASKS).theme)
    dialog.resize(1150, 780)  # Keep every helper on the toolbar while testing vertical collapse.
    dialog.show()
    ed = dialog.data_editor
    QTest.qWait(100)
    ed.sql.setPlainText("SELECT 42")
    handle = ed.split.handle(1)
    assert ed.toolbar.geometry().bottom() + 1 == ed.sql.y()
    assert ed.toolbar.width() == ed.sql.width()
    assert ed.toolbar.heading.text() == "SQL"
    buttons = [button for button in ed.toolbar.findChildren(CdwButton) if button.isVisible()]
    assert len(buttons) == 8 and ed.fold_button in buttons
    assert ed.apply_button.toolTip() == "등록"
    assert all(not button.text() and not button.icon().isNull() and button.toolTip() for button in buttons)
    assert ed.toolbar.row.indexOf(ed.step_name) == ed.toolbar.row.count() - 1
    assert ed.actions.geometry().right() < ed.step_name.x()
    assert ed.apply_button.parentWidget() is ed.step_name
    assert ed.step_name.rect().contains(ed.apply_button.geometry())
    assert ed.apply_button.geometry().right() == ed.step_name.rect().right() - window.theme.current.metric("border")
    assert ed.step_name.textMargins().right() >= ed.apply_button.width() >= ed.apply_button.sizeHint().width()
    assert ed.step_name.placeholderText() == "새 단계 이름"
    def top(widget):
        return widget.mapTo(ed.sidebar, widget.rect().topLeft()).y()
    assert top(ed.load_button) < top(ed.source_list) < top(ed.step_buttons[0]) < top(ed.step_list)
    assert ed.step_list.steps and not ed.source_list.steps
    assert not ed.step_list.frameWidth() and not ed.source_list.frameWidth()
    assert not hasattr(ed, "run_button") and not hasattr(ed, "sql_preview_button")
    assert handle.width() == ed.preview.width() == ed.sql.width()
    assert handle.height() == ed.workspace_split.handle(1).width()
    QTest.mouseMove(ed.sql, ed.sql.rect().center())
    image = handle.grab().toImage()
    y = image.height() // 2
    background = image.pixelColor(0, y)
    runs = 0
    prev = background
    for x in range(image.width()):
        color = image.pixelColor(x, y)
        if prev == background and color != background:
            runs += 1
        prev = color
    assert runs == 3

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
    assert ed.actions.isVisible() and ed.apply_button.isVisible()
    drag(height)
    assert ed.sql.height() > 0 and ed.sql.isEnabled() and ed.sql.toPlainText() == "SELECT 42"
    dialog.reject()


def test_editor_preview_file_run_and_schedule(application, window, sources, tmp_path, monkeypatch):
    target = tmp_path / "stats.duckdb"
    page = window.page(PageId.TASKS)
    service = window.service
    dialog = TaskEditor(service.tasks, theme=page.theme)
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
            wait_for(lambda: not picker.lookup.busy)
            picker.table_combo.setCurrentText("main." + source.table)
            picker.submit_button.click()
        QTimer.singleShot(40, choose)
        ed.source()
        wait_for(lambda: ed.worker is None)
        assert ed.preview is preview and ed.actions.isEnabled(), ed.status.text()
        assert ed.preview.model().result.columns == tuple(ed.schemas[source.alias])
        assert ed.preview.property("cdwAttached") and ed.preview.frameWidth() > 0
        assert ed.preview_toolbar.width() == ed.preview.width()
        assert ed.preview_toolbar.title_divider.isVisible()
        assert ed.preview_toolbar.isAncestorOf(ed.status)
        assert not ed.sql.toPlainText()
    assert ed.sources == list(sources[:2])
    for spec in (JOIN, PIVOT):
        def fill(step):
            if spec == JOIN:
                assert step.base.currentData() == "people"
                assert step.right.currentData() == "jobs"
                step.base.setCurrentText("jobs")
                step.right.setCurrentText("people")
                step.fields["columns"].toggle("username")
            else:
                step.fields["groups"].toggle("username")
                step.fields["axes"].toggle("status")
                step.fields["values"].rows[0][0].setCurrentText("cpu")
            step.submit_button.click()
            return step.result()
        with monkeypatch.context() as patch:
            patch.setattr(StepDialog, "exec", fill)
            ed.tools.configure(spec["kind"])
        wait_for(lambda: ed.worker is None)
        assert ed.preview.model().result is not None, ed.status.text()
        assert "step_" + spec["kind"] in ed.sql.toPlainText()
        assert spec["name"] not in [step["name"] for step in ed.steps]
        register_step(ed, spec["name"])
        assert ed.steps[-1]["name"] == spec["name"] and ed.steps[-1]["kind"] == "sql"
        assert tuple(ed.schemas[spec["name"]]) == ed.preview.model().result.columns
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
    wait_for(lambda: not dialog.destination.busy)
    assert dialog.destination.table_combo.currentData() == "summary"
    assert dialog.destination.mode_combo.currentData() == "append"
    dialog.save_button.click()
    wait_for(lambda: not dialog.saving.busy)
    assert dialog.saved_task, dialog.feedback.text()
    with duckdb.connect(str(target)) as db:
        assert db.execute("SELECT count(*) FROM summary").fetchone() == (0,)
    task = service.tasks.get_task(dialog.saved_task.id)
    assert task == dialog.saved_task
    service.tasks.run_task(task.id)
    with duckdb.connect(str(target)) as db:
        assert db.execute("SELECT * FROM summary ORDER BY username").fetchall() == [("kim", 18, 10), ("lee", 22, None)]
    sched = ScheduleDialog(service.schedules, service.tasks, theme=window.theme)
    sched.show()
    sched.name_edit.setText("Test timer")
    assert sched.task_combo.currentData() == task.id
    sched.enabled_combo.setCurrentIndex(1)
    sched.save_button.click()
    assert sched.saved_schedule, sched.feedback.text()
    key = sched.saved_schedule.definition.workflow_id
    assert service.schedules.get_workflow(key).task_id == task.id
    assert task.plan.to_dict()["destination"] == {"path": str(target), "table": "summary",
                                                  "duplicate_policy": "error", "mode": "append", "replace_empty": False,
                                                  "table_id": service.table_schema(str(target), "summary").table_id}
    assert not service.schedules.server_status()["running"]
    service.schedules.start_server()
    run = service.schedules.run_workflow(key)
    wait_for(lambda: service.schedules.get_run(run).finished_at)
    record = service.schedules.get_run(run)
    assert record.state == WorkflowRunState.SUCCEEDED, record.details
    with duckdb.connect(str(target)) as db:
        assert db.execute("SELECT count(*) FROM summary").fetchone() == (4,)
    history = service.tasks.history.recent(task.id)
    assert [(row["scheduled"], row["rows"]) for row in history] == [(1, 2), (0, 2)]
    replacement = replace(task.plan.destination, mode=WriteMode.REPLACE)
    skipped = dict(kind="limit", name="one_row", input=task.plan.steps[-1]["name"], count="1", enabled=False)
    scheduled = replace(task.plan, steps=(*task.plan.steps, skipped), destination=replacement)
    service.tasks.save_task(replace(task, plan=scheduled))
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


def test_schema_round_trip_from_task_create_and_edit(application, window, sources, tmp_path, monkeypatch):
    path = str(tmp_path / "history.duckdb")
    window.show_page(PageId.TASKS)
    tasks = window.page(PageId.TASKS)
    tasks.new_button.click()
    task = tasks.editor
    task.name_edit.setText("Jobs")
    data = task.data_editor
    data._commit([sources[0]], [], source_index=0)
    wait_for(lambda: data.worker is None)
    data.sql.setPlainText("SELECT id, status AS state FROM jobs")
    register_step(data, "filtered")
    data.run_preview(steps=())
    wait_for(lambda: data.worker is None)
    assert tuple(data.preview.model().result.columns) == ("id", "status", "cpu")
    task.tabs.setCurrentIndex(1)
    task.action_combo.setCurrentIndex(1)
    task.destination.create_button.click()
    workspace = window.page(PageId.SQL)
    editor = workspace.properties
    assert editor.grid.columns() == (Column("id", "INTEGER"), Column("state", "VARCHAR"))
    editor.name_edit.setText("history")
    editor.load_file(path, create=True)
    idle(application, window)
    editor.save_button.click()
    idle(application, window)
    assert tasks.editor is task and task.tabs.currentIndex() == 1 and not data.preview_busy
    assert task.name_edit.text() == "Jobs" and data.steps[0]["name"] == "filtered"
    wait_for(lambda: not task.destination.busy)
    assert task.destination.values()[0].table == "history"
    assert task.destination.path_edit.text() == path
    task.save_button.click()
    wait_for(lambda: tasks.editor is None)
    assert tasks.editor is None
    tasks.edit_button.click()
    task = tasks.editor
    wait_for(lambda: not task.data_editor.preview_busy)
    task.tabs.setCurrentIndex(1)
    target = task.destination
    wait_for(lambda: not target.busy)
    target.mode_combo.setCurrentIndex(target.mode_combo.findData(WriteMode.REPLACE))
    target.create_button.click()
    idle(application, window)
    assert workspace.properties.path_edit.text() == path
    workspace.results.close_result_tab(workspace.result_tabs.currentIndex())
    assert tasks.editor is task and target.table_combo.currentData() == "history"
    target.create_button.click()
    idle(application, window)
    workspace.properties.name_edit.setText("new_history")
    workspace.properties.save_button.click()
    idle(application, window)
    wait_for(lambda: not target.busy)
    assert target.table_combo.currentData() == "new_history"
    assert target.mode_combo.currentData() == WriteMode.REPLACE
    monkeypatch.setattr(CdwMessageBox, "question", lambda *args: CdwMessageBox.Yes)
    task.save_button.click()
    wait_for(lambda: tasks.editor is None)
    assert tasks.editor is None and tasks.selected_task.plan.destination.table == "new_history"
    with duckdb.connect(path, read_only=True) as db:
        assert db.execute("SELECT count(*) FROM new_history").fetchone() == (0,)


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
    assert page.run_button.text() == "실행"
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
    original = sql_plan(inputs, sql)
    expected = service.preview_plan(original)[0]
    assert expected.rows == (("lee", 22, None),)
    base = dict(kind="sql", name="current", sql=sql, input="jobs")
    step = dict(kind="select", name="picked", input="current", columns=["PEND"])
    plan = TaskPlan(inputs, (base, step))
    assert service.preview_plan(plan)[0].rows == ((22,),)
    assert service.preview_plan(sql_plan(inputs, service.plan_sql(inputs, plan.steps)))[0].rows == ((22,),)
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
    calc = dict(kind="calculate", name="double", input="renamed",
                calculation=dict(name="twice", mode="sql", dtype="INTEGER", expression='"cpu, usage" * 2'))
    plan = TaskPlan((sources[0], source), (merge, rename, calc), destination=dest)
    task = service.save_task(save_task(plan))
    service.run_task(task.id)
    with duckdb.connect(dest.path, read_only=True) as db:
        assert db.execute("SELECT id, twice FROM res ORDER BY id").fetchall() == [(1, 90), (2, 44)]
    broken = replace(source, table="missing")
    with pytest.raises(CdwError):
        service.save_task(replace(task, plan=replace(plan, sources=(sources[0], broken))))
    assert service.get_task(task.id) == task
    # The file can still change between saving and scheduled execution.
    with duckdb.connect(second) as db:
        db.execute("DROP TABLE fresh")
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


def test_rename_source_and_block_broken_plan(window, sources, monkeypatch):
    from cdw.ui.plan.sources import SourcePicker
    service = window.service.tasks
    sql = "SELECT jobs.cpu, 'jobs' AS txt FROM jobs WHERE cpu > 10 -- jobs"
    step = dict(kind="sql", name="filtered", input="jobs", sql=sql)
    original = TaskDefinition("safe", "Safe", sys.executable, ("-c", "pass"), None, {},
                              TaskInputFormat.CDW_JSON, ",", plan=TaskPlan(sources[:1], (step,)))
    service.save_task(original)
    d = TaskEditor(service, original, theme=window.page(PageId.TASKS).theme)
    d.show()
    ed = d.data_editor
    wait_for(lambda: not ed.preview_busy)
    assert ed.validated

    def change(picker):
        picker.alias_edit.setText("new_name")
        wait_for(lambda: not picker.lookup.busy)
        picker.submit_button.click()
        return picker.result()

    monkeypatch.setattr(SourcePicker, "exec", change)
    ed.source_list.setCurrentRow(0)
    ed.source(True)
    wait_for(lambda: not ed.preview_busy)
    assert ed.validated and ed.preview.model().rowCount() == 2
    assert ed.steps[0]["sql"] == sql.replace("FROM jobs", 'FROM "new_name" AS "jobs"')
    assert service.preview_plan(ed.plan())[0].rows[0][1] == "jobs"
    ed._commit([replace(sources[1], alias="new_name")], ed.steps, source_index=0)
    wait_for(lambda: not ed.preview_busy)
    assert not ed.validated
    ed.run_preview(steps=())
    wait_for(lambda: not ed.preview_busy)
    d.save_button.click()
    assert not d.saved_task and d.feedback.text() and service.get_task(original.id).plan == original.plan
    d.reject()


def test_appending_source_keeps_draft_and_validates_registered_steps(window, sources):
    dialog = TaskEditor(window.service.tasks, theme=window.page(PageId.TASKS).theme)
    dialog.show()
    ed = dialog.data_editor
    ed._commit([sources[0]], [], source_index=0)
    wait_for(lambda: not ed.preview_busy)
    ed.sql.setPlainText("SELECT id FROM jobs WHERE cpu > 20")
    register_step(ed, "filtered")
    ed.sql.setPlainText('SELECT * FROM "filtered"')
    ed._commit(list(sources[:2]), ed.steps, source_index=1)
    wait_for(lambda: not ed.preview_busy)
    assert ed.preview.model().result.rows == ((1, "kim"), (2, "lee"))
    assert ed.validated and ("filtered",) in ed.sql.catalog.tables
    assert ed.has_draft and ed.sql.toPlainText() == 'SELECT * FROM "filtered"'
    ed.step_list.clicked.emit(ed.step_list.model().index(0, 0))
    wait_for(lambda: not ed.inspect_timer.isActive() and not ed.preview_busy)
    assert ed.preview.model().result.rows == ((2,),)
    assert ed.has_draft and ed.sql.toPlainText() == 'SELECT * FROM "filtered"'
    dialog.reject()


def test_auto_registration_and_step_preview(window, sources, monkeypatch):
    d = TaskEditor(window.service.tasks, theme=window.page(PageId.TASKS).theme)
    d.show()
    ed = d.data_editor
    ed._commit([sources[0]], [], source_index=0)
    wait_for(lambda: not ed.preview_busy)
    ed.fold_button.click()
    QTest.qWait(20)
    assert not ed.sql.height() and ed.actions.isVisible()
    for size in ("2", "1"):
        configure_helper(ed, "limit", lambda dlg: dlg.fields["count"].setText(size), monkeypatch, register=True)
    assert [s["name"] for s in ed.steps] == ["step_limit", "step_limit_2"]
    assert ed.steps[1]["input"] == ed.steps[0]["name"] and not ed.sql.toPlainText()
    assert ed.preview.model().rowCount() == 1 and not ed.has_unapplied_changes
    ed.step_list.clicked.emit(ed.step_list.model().index(0, 0))
    wait_for(lambda: not ed.inspect_timer.isActive() and not ed.preview_busy)
    assert ed.preview.model().rowCount() == 2 and ed.validated
    assert all(s.get("enabled", True) for s in ed.steps)
    ed.step_list.doubleClicked.emit(ed.step_list.model().index(0, 0))
    wait_for(lambda: not ed.preview_busy)
    QTest.qWait(20)
    assert ed.sql.height() and ed.step_name.text() == "step_limit"
    d.reject()
