"""Calculated columns share a definition across capture, local sheets and saved task plans."""
from dataclasses import asdict, replace
from datetime import datetime, timedelta

import duckdb
import pytest
from qtpy.QtCore import QTimer

from cdw.application.calculations import prepare_calculation
from cdw.domain.calculations import Calculation
from cdw.domain.contracts import CdwError, OutputFormat
from cdw.domain.parsing import ParseSpec
from cdw.domain.plans import Destination, PlanSource, TaskPlan
from cdw.domain.schema import Column, TableSchema
from cdw.domain.serialization import preset_from_dict, preset_to_dict
from cdw.domain.sheets import Grid
from cdw.infrastructure.parsers import OutputParser
from cdw.infrastructure.server_wire import WireCodec
from cdw.ui.calculations import CalculationDialog
from cdw.ui.plan_step import StepDialog
from cdw.ui.preset_editor import PresetEditor
from cdw.ui.task_editor import TaskEditor
from test_collection_v2 import collection_preset
from test_result_workflow_ui import application, idle, query, window
from test_table_schema import service
from test_task_plans import save_task, sources, wait_for

RAW = "JOBID,SUBMIT_TIME\n1,Dec 23 18:59:04 2026\n2,Dec 25 13:04:27 2026\n"
EXPIRY = Calculation("EXPIRY_TIME", "TIMESTAMP", "date", "SUBMIT_TIME", offset=1, unit="weeks")
PY = Calculation("result", "INTEGER", "python", '''def calculate(row):
    value = row["JOBID"]
    if value == 1:
        return 10
    return value * 10''')


def calculated(*items):
    return collection_preset(RAW, parsing=ParseSpec(default_rules=True, calculations=items))


def test_preset_to_task_and_database(service, tmp_path):
    p = service.save_preset(calculated(EXPIRY, PY))
    assert preset_from_dict(preset_to_dict(p)) == p == service.get_preset(p.id)
    wire = WireCodec()
    assert wire.decode(wire.encode(p)) == p
    preview = service.preview(p)
    assert not preview.parse_error
    assert preview.rows[1][-2:] == (datetime(2027, 1, 1, 13, 4, 27), 20)
    service.collect(p.id)
    assert service.query(p.id, "FROM " + p.qualified_table).rows == preview.rows
    sql = Calculation("due", "TIMESTAMP", "sql", "EXPIRY_TIME + INTERVAL '1 day'")
    function = Calculation("counted", "BIGINT", "python", 'def twice(row):\n    return row["result"] * 2')
    steps = (dict(kind="calculate", name="count rows", input="jobs", calculation=asdict(function)),
             dict(kind="calculate", name="final", input="count rows", calculation=asdict(sql)))
    path = service.create_database(tmp_path / "history.duckdb")
    service.save_schema(path, TableSchema("items", tuple(Column(name, kind) for name, kind in (
        ("JOBID", "BIGINT"), ("SUBMIT_TIME", "TIMESTAMP"), ("EXPIRY_TIME", "TIMESTAMP"),
        ("result", "INTEGER"), ("counted", "BIGINT"), ("due", "TIMESTAMP")))))
    plan = TaskPlan((PlanSource("jobs", preset_id=p.id),), steps, destination=Destination(path, "items"))
    saved = service.tasks.save_task(save_task(plan))
    assert service.tasks.get_task(saved.id).plan == plan
    result = service.tasks.preview_plan(plan)[0]
    assert result.rows[0][-2:] == (20, datetime(2026, 12, 31, 18, 59, 4))
    service.tasks.run_task(saved.id)
    with duckdb.connect(path, read_only=True) as db:
        assert db.execute("FROM items ORDER BY JOBID").fetchall() == list(result.rows)


def test_dynamic_columns_and_error_policy(service):
    specs = (Calculation("job_run", "VARCHAR", "info", "id"),
             Calculation("CLUSTER", "VARCHAR", "env", "CLUSTER_NAME"),
             Calculation("note", "VARCHAR", "fixed", "a'b"),
             Calculation("parsed", "INTEGER", "sql", "CAST(x AS INTEGER)", True),
             Calculation("n", "INTEGER", "python", 'def f(row):\n    return int(row["x"])', True))
    p = collection_preset('[{"x":"0"},{"x":"bad"}]', output_format=OutputFormat.JSON,
                          parsing=ParseSpec(calculations=specs))
    p = service.save_preset(replace(p, environment={**p.environment, "CLUSTER_NAME": "alpha"}))
    run = service.collect(p.id)
    values = service.query(p.id, "FROM " + p.qualified_table).rows
    assert values == (("0", run.run_id, "alpha", "a'b", 0, 0),
                      ("bad", run.run_id, "alpha", "a'b", None, None))
    for item in specs[-2:]:
        strict = replace(p, parsing=ParseSpec(calculations=(replace(item, null_on_error=False),)))
        with pytest.raises(CdwError):
            service.collect_definition(strict)
        assert service.query(p.id, "FROM " + p.qualified_table).rows == values


@pytest.mark.parametrize("mode,expression", [
    ("sql", "1); DROP TABLE jobs; SELECT (1"),
    ("sql", "(SELECT 1)"), ("sql", "unnest([1,2])"), ("sql", "1, 2 FROM jobs"),
    ("python", "def f(row):\n    import os\n    return os.getcwd()"),
    ("python", "def f(row):\n    return row.__class__"),
    ("python", "def f(row):\n    return open('file')"),
    ("formula", "open('file')"),
    ("python", "def calculate(row):\n    return "),
])
def test_only_scalar_expressions(mode, expression):
    with pytest.raises(ValueError):
        prepare_calculation("v", "VARCHAR", (), mode=mode, expression=expression)


def test_reinterpret_only_successful_commands(service):
    p = collection_preset(arguments=("-c", "print('a'); print(1); raise SystemExit(9)"))
    preview = service.preview(p)
    assert preview.return_code == 9 and preview.parse_error
    assert service.reinterpret(calculated(EXPIRY), preview) == preview
    failed = service.preview(calculated(replace(EXPIRY, expression="missing")))
    assert failed.parse_error
    recovered = service.reinterpret(calculated(EXPIRY), failed)
    assert recovered.rows[0][-1] == datetime(2026, 12, 30, 18, 59, 4)


def test_validate_before_save_and_arithmetic_errors(service):
    with pytest.raises(CdwError):
        service.save_preset(calculated(replace(PY, expression="bad syntax")))
    ratio = Calculation("ratio", "DOUBLE", "formula", "2 / ([JOBID] - 1)")
    parser = OutputParser()
    with pytest.raises(CdwError):
        parser.parse(RAW.encode(), calculated(ratio))
    result = parser.parse(RAW.encode(), calculated(replace(ratio, null_on_error=True)))
    assert result["ratio"].to_list() == [None, 2.0]


def test_duplicate_and_missing_columns():
    with pytest.raises(ValueError):
        ParseSpec(calculations=(EXPIRY, replace(EXPIRY, name="expiry_time")))
    for spec in (replace(EXPIRY, name="jobid"), replace(EXPIRY, expression="not_present"),
                 replace(PY, expression='def f(row):\n    return row["absent"]', null_on_error=True)):
        with pytest.raises(CdwError):
            OutputParser().parse(RAW.encode(), calculated(spec))


def test_sheet_reuses_calculations_on_edited_rows(service):
    snapshot = service.query_workspace(None, "SELECT 1 JOBID, TIMESTAMP '2026-12-23 18:59:04' SUBMIT_TIME")
    grid = Grid.start(snapshot.result).fill([0], [0], 2)
    for item in (EXPIRY, PY, Calculation("days", "DOUBLE", "formula", "[result] / 2")):
        grid = service.transform_sheet(grid, name=item.name, dtype=item.dtype, calculation=item)
    assert grid[0][2:] == (snapshot.result.rows[0][1] + timedelta(weeks=1), 20, 10.0)
    assert service.result_snapshot(snapshot.id).columns == ("JOBID", "SUBMIT_TIME")


def fill_date(fields):
    fields.name.setText("EXPIRY_TIME")
    fields.mode.setCurrentIndex(fields.mode.findData("date"))
    fields.source.setCurrentText("SUBMIT_TIME")
    fields.unit.setCurrentIndex(fields.unit.findData("weeks"))


def test_preset_editor_reinterprets_without_launch(application, window, monkeypatch):
    editor = PresetEditor(window.service, calculated(), theme=window.theme)
    editor.show()
    try:
        editor._preview()
        wait_for(lambda: not editor._preview_busy)
        fields = editor.parsing.calculations
        assert fields.columns == ("JOBID", "SUBMIT_TIME")
        monkeypatch.setattr(window.service, "preview", lambda *a: pytest.fail("ran command again"))

        def add():
            dialog = application.activeModalWidget()
            fill_date(dialog.fields)
            dialog.submit_button.click()

        QTimer.singleShot(40, add)
        fields.add_button.click()
        wait_for(lambda: not editor._preview_busy)
        assert editor._candidate().parsing.calculations == (EXPIRY,)
        assert editor._preview_result.rows[0][-1] == datetime(2026, 12, 30, 18, 59, 4)
        fields.delete_button.click()
        wait_for(lambda: not editor._preview_busy)
        assert editor._preview_result.columns == ("JOBID", "SUBMIT_TIME")
    finally:
        editor.reject()


def test_sheet_and_task_editor_use_shared_fields(application, window, sources):
    pane = query(application, window, "SELECT DATE '2026-12-23' SUBMIT_TIME")

    def add():
        dialog = application.activeModalWidget()
        if isinstance(dialog, CalculationDialog):
            fill_date(dialog.fields)
        dialog.submit_button.click()

    QTimer.singleShot(40, add)
    pane.sheet_actions.column_dialog("calc")
    idle(application, window)
    assert pane.source_model.grid[0][1] == datetime(2026, 12, 30)
    pane.source_model.undo()
    assert pane.source_model.columnCount() == 1
    editor = TaskEditor(window.service.tasks, theme=window.theme)
    editor.show()
    try:
        ed = editor.data_editor
        ed._commit(list(sources[:1]), [], source_index=0)
        wait_for(lambda: not ed.preview_busy)

        def step():
            dialog = application.activeModalWidget()
            if isinstance(dialog, StepDialog):
                f = dialog.calculation
                f.name.setText("cpu_twice")
                f.mode.setCurrentIndex(f.mode.findData("python"))
                f.dtype.setCurrentText("INTEGER")
                f.python.setPlainText('def calculate(row):\n    return row["cpu"] * 2')
            dialog.submit_button.click()

        QTimer.singleShot(40, step)
        ed.configure("calculate")
        wait_for(lambda: not ed.preview_busy)
        assert ed.steps[0]["calculation"]["name"] == "cpu_twice", ed.status.text()
        assert ed.preview.model().result.rows[0][-1] == 20
        QTimer.singleShot(40, step)
        ed.edit_sql(0)
        wait_for(lambda: not ed.preview_busy)
        assert len(ed.steps) == 1
    finally:
        editor.reject()
