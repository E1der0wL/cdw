"""Task editor, isolated SQL, preview reuse, full actions and scheduling."""
from dataclasses import replace
import json
import os
from pathlib import Path
import sys
import time

import duckdb
import pytest
from qtpy.QtCore import Qt, QTimer
from qtpy.QtTest import QTest

from cdw.application.tasks import TaskService
from cdw.config import build_config
from cdw.domain.contracts import CdwError, ExecutionPolicy, WriteMode
from cdw.domain.plans import Destination, PlanSource, TaskPlan
from cdw.domain.schedules import WorkflowRunState
from cdw.domain.tasks import TaskDefinition, TaskInputFormat
from cdw.ui.pages.base import PageId
from cdw.ui.plan_step import StepDialog
from cdw.ui.schedule_dialog import ScheduleDialog
from cdw.ui.task_dialog import TaskDialog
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


def wait_for(check):
    deadline = time.monotonic() + 15
    while not check() and time.monotonic() < deadline:
        QTest.qWait(15)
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


def test_join_group_sort_filter_and_preview_limit(tmp_path, sources):
    service = TaskService(build_config(tmp_path))
    steps = (JOIN, dict(kind="filter", name="chosen", input="joined", conditions=[["cpu", ">", "11"]]),
             dict(kind="group", name="by user", input="chosen", groups=["username"],
                  values=[["cpu", "sum", "total"], ["id", "rows", "n"]]),
             dict(kind="sort", name="sorted", input="by user", sort=[["total", "desc"]]))
    plan = TaskPlan(sources[:2], steps)
    assert service.preview_plan(plan)[0].rows == (("lee", 22, 1), ("kim", 18, 1))
    manual = replace(plan, manual=True, sql="select * from jobs cross join range(1000)")
    assert service.preview_plan(manual)[0].truncated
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


def test_editor_preview_file_run_and_schedule(application, window, sources, tmp_path):
    target = tmp_path / "stats.duckdb"
    page = window.page(PageId.TASKS)
    service = window.service
    dialog = TaskDialog(service.tasks, parent=page)
    dialog.show()
    ed = dialog.data_editor
    dialog.name_edit.setText("Scheduled summaries")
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
    assert ed.sources == list(sources[:2])
    ed.run_preview()
    wait_for(lambda: ed.worker is None)
    assert ed.preview is not None, ed.status.text()
    for spec in (JOIN, PIVOT):
        def fill():
            step = application.activeModalWidget()
            assert isinstance(step, StepDialog)
            step.name_edit.setText(spec["name"])
            if spec == JOIN:
                step.fields["columns"].rows[0].field.setText("username")
            else:
                step.fields["groups"].rows[0].field.setText("username")
                step.fields["axes"].rows[0].field.setText("status")
                step.fields["values"].rows[0][0].setCurrentText("cpu")
            step.submit_button.click()
        QTimer.singleShot(40, fill)
        ed.configure(spec["kind"])
        wait_for(lambda: ed.worker is None)
        assert ed.preview is not None, ed.status.text()
    assert sorted(ed.preview.model().result.rows) == [("kim", 18, 10), ("lee", 22, None)]
    if output := os.getenv("CDW_CAPTURE_DIR"):
        dialog.resize(1100, 720)
        QTest.qWait(200)
        dialog.grab().save(str(Path(output) / "plan-example.png"))
    dialog.tabs.setCurrentIndex(1)
    dialog.action_combo.setCurrentIndex(1)
    dialog.destination.path_edit.setText(str(target))
    dialog.destination.table_edit.setText("summary")
    dialog.save_button.click()
    assert dialog.saved_task, dialog.feedback.text()
    assert not target.exists()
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
    service.tasks.save_task(replace(task, plan=replace(task.plan, destination=Destination(str(target), "summary", WriteMode.APPEND))))
    assert not service.schedules.server_status()["running"]
    service.schedules.start_server()
    run = service.schedules.run_workflow(key)
    wait_for(lambda: service.schedules.get_run(run).finished_at)
    record = service.schedules.get_run(run)
    assert record.state == WorkflowRunState.SUCCEEDED, record.details
    with duckdb.connect(str(target)) as db:
        assert db.execute("SELECT count(*) FROM summary").fetchone() == (4,)
    with pytest.raises(CdwError):
        service.tasks.delete_task(task.id)
    dialog.deleteLater()
    sched.deleteLater()


def test_result_pivot_respects_selection_and_preserves_source(application, window):
    original = query(application, window, "SELECT * FROM (VALUES ('kim','RUN',10),('kim','PEND',22),"
                                         "('lee','PEND',18)) t(username,status,cpu)")
    from cdw.domain.filtering import ColumnFilter, FilterOperator
    original.proxy.apply_filter(2, ColumnFilter(FilterOperator.GREATER, "10"))
    def fill():
        step = application.activeModalWidget()
        step.fields["groups"].rows[0].field.setText("username")
        step.fields["axes"].rows[0].field.setText("status")
        step.fields["values"].rows[0][0].setCurrentText("cpu")
        step.submit_button.click()
    QTimer.singleShot(40, fill)
    page = window.page(PageId.SQL)
    page.pivot_button.click()
    idle(application, window)
    pivot = page.result_tabs.current_pane()
    assert pivot is not original and pivot.proxy.result.columns == ("username", "PEND")
    assert sorted(pivot.proxy.result.rows) == [("kim", 22), ("lee", 18)]
    assert original.proxy.rowCount() == 2


def test_offline_task_page_runs_without_starting_scheduler(application, window, sources, tmp_path):
    service = window.service
    service.schedules.stop_server()
    dest = Destination(str(tmp_path / "standalone.duckdb"), "output")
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


def test_two_distinct_files_mapped_merge_steps_and_failure_before_write(tmp_path, sources):
    service = TaskService(build_config(tmp_path))
    second = str(tmp_path / "new.duckdb")
    with duckdb.connect(second) as db:
        db.execute("CREATE TABLE fresh AS SELECT 1 AS new_id, 45 AS n, 'DONE' AS state")
    source = PlanSource("new", path=second, schema="main", table="fresh")
    dest = Destination(str(tmp_path / "copy.duckdb"), "res")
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
