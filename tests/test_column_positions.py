"""Output order, independent of the order in which expressions are evaluated."""
from dataclasses import replace
from datetime import datetime
from threading import Event

import duckdb
import pytest

from cdw.domain.calculations import Calculation, CalculationSchema
from cdw.domain.contracts import CdwError
from cdw.domain.plans import PlanSource, TaskPlan
from cdw.domain.sheets import Grid
from cdw.infrastructure.plan_engine import PlanEngine
from cdw.infrastructure.runner import SubprocessRunner
from cdw.infrastructure.parsers import OutputParser
from cdw.ui.calculations import CalculationDialog
from cdw.ui.pages.base import PageId
from cdw.ui.sql_tools.dialog import StepDialog
from test_calculations import EXPIRY, PY, calculated
from test_result_workflow_ui import application, window
from test_sql_editor import helper
from test_table_schema import service


def steps_for(specs):
    return tuple(dict(kind="calculate", input=f"s{i}", name=f"s{i+1}", calculation=spec.to_dict())
                 for i, spec in enumerate(specs))


def test_same_positions_dependencies_hidden_and_storage(service, tmp_path):
    base = service.save_preset(calculated())
    specs = (
        replace(PY, hidden=True),
        replace(EXPIRY, position="first"),
        Calculation("cost", "BIGINT", "formula", "[result] + 2", position="ordinal", ordinal=2),
        Calculation("double", "BIGINT", "python", "def f(row):\n    return row['cost'] * 2",
                    position="ordinal", ordinal=2),
        Calculation("fixed", "AUTO", "fixed", "77", position="after", after="JOBID"),
        Calculation("tail", "VARCHAR", "fixed", "end", position="ordinal", ordinal=999),
        Calculation("also", "BIGINT", "sql", "cost - 1", position="after", after="JOBID"),
    )
    names = ("EXPIRY_TIME", "cost", "double", "JOBID", "fixed", "also", "SUBMIT_TIME", "tail")
    first = (datetime(2026, 12, 30, 18, 59, 4), 12, 24, 1, 77, 11, datetime(2026, 12, 23, 18, 59, 4), "end")
    preset = replace(base, parsing=replace(base.parsing, calculations=specs))
    preview = service.preview(preset)
    assert preview.columns == names, preview.parse_error
    assert preview.rows[0] == first
    service.collect(base.id)
    grid = Grid.start(service.query(base.id, "FROM " + base.qualified_table))
    for spec in specs:
        grid = service.transform_sheet(grid, name=spec.name, dtype=spec.dtype, calculation=spec)
    assert grid.result().columns == names
    assert tuple(grid) == preview.rows
    assert [field.name for field in grid.helpers] == ["result"]
    plan = TaskPlan((PlanSource("s0", preset_id=base.id),), steps_for(specs))
    assert TaskPlan.from_dict(plan.to_dict()) == plan
    result, schemas, _, _ = service.tasks.preview_plan(plan)
    assert result.columns == names and tuple(result.rows) == preview.rows
    assert schemas["s7"].hidden == {"result"}
    engine = PlanEngine(service.get_preset, service.config, runner=SubprocessRunner(), parser=OutputParser())
    cancel = Event()
    path = tmp_path / "result.duckdb"
    engine.evaluate(plan, engine.capture(plan.sources, cancel), cancel, database=path)
    with duckdb.connect(str(path), read_only=True) as db:
        assert tuple(db.sql("FROM result").columns) == names
        assert db.sql("FROM result ORDER BY JOBID").fetchall() == list(preview.rows)
    service.save_preset(preset)
    assert service.get_preset(base.id).parsing.calculations == specs
    output = service.collect(base.id)
    assert output.table_name == base.table_name + "_2"
    assert service.query(base.id, "FROM source." + output.table_name).columns == names


def test_ordered_projection_and_editable_sql(service):
    base = service.save_preset(calculated())
    specs = (replace(EXPIRY, position="after", after="JOBID"),
             Calculation("new", "VARCHAR", "fixed", "x", position="ordinal", ordinal=2))
    plan = TaskPlan((PlanSource("s0", preset_id=base.id),), steps_for(specs))
    result, schemas, rendered, _ = service.tasks.preview_plan(plan)
    assert result.columns == ("JOBID", "new", "EXPIRY_TIME", "SUBMIT_TIME")
    sql = service.tasks.plan_sql(plan.sources, plan.steps, schemas=schemas)
    assert rendered == sql
    query = dict(kind="sql", name="check", input="s0", sql=sql)
    check = service.tasks.preview_plan(replace(plan, steps=(query,)))[0]
    assert check.columns == result.columns and tuple(check.rows) == tuple(result.rows)


def test_position_form_only_shows_the_relevant_control(application, window):
    schema = CalculationSchema({"JOBID": "BIGINT", "SUBMIT_TIME": "TIMESTAMP", "helper": "VARCHAR"},
                               hidden=("helper",))
    init = replace(EXPIRY, position="after", after="JOBID")
    dialog = CalculationDialog(window, schema, init)
    dialog.show()
    try:
        f = dialog.fields
        pos = f.position
        assert pos.after.isVisible() and not pos.ordinal.isVisible()
        assert pos.after.findText("helper") < 0 and f.source.findText("helper") >= 0
        assert f.value() == init
        pos.mode.setCurrentIndex(pos.mode.findData("ordinal"))
        pos.ordinal.setValue(3)
        assert not pos.after.isVisible() and pos.ordinal.isVisible()
        assert f.value() == replace(EXPIRY, position="ordinal", ordinal=3)
        f.hidden.setChecked(True)
        assert not pos.isVisible()
        assert f.value() == replace(EXPIRY, position="ordinal", ordinal=3, hidden=True)
        f.hidden.setChecked(False)
        pos.mode.setCurrentIndex(pos.mode.findData("last"))
        assert not pos.after.isVisible() and not pos.ordinal.isVisible()
        assert f.value() == EXPIRY
    finally:
        dialog.reject()
    step = dict(kind="calculate", input="jobs", name="step", calculation=init.to_dict())
    edit = StepDialog("calculate", {"jobs": schema}, step, window)
    try:
        edit.show()
        edit.submit_button.click()
        assert edit.step == step
    finally:
        edit.reject()


def test_invalid_and_unknown_placement(service):
    for value in (0, -1, True, 1.5):
        with pytest.raises(ValueError):
            replace(EXPIRY, position="ordinal", ordinal=value)
    missing = replace(EXPIRY, position="after", after="missing")
    assert "missing" in service.preview(calculated(missing)).parse_error
    with pytest.raises(CdwError):
        service.tasks.preview_plan(TaskPlan((PlanSource("s0", preset_id=service.save_preset(calculated()).id),),
                                            steps_for((missing,))))


def test_sql_tool_places_quoted_column(application, window, monkeypatch):
    page = window.page(PageId.SQL)
    page.sql_editor.setPlainText('SELECT 1 AS "a,b", 2 AS "x""y", 3 AS z')

    def add(dialog, name="inserted"):
        f = dialog.calculation
        f.name.setText(name)
        f.mode.setCurrentIndex(f.mode.findData("value"))
        f.fixed.setText("ok")
        f.position.mode.setCurrentIndex(f.position.mode.findData("after"))
        f.position.after.setCurrentText('x"y')

    sql = helper(application, window, monkeypatch, "calculate", add)
    with duckdb.connect() as db:
        result = db.sql(sql)
        assert result.columns == ["a,b", 'x"y', "inserted", "z"]
        assert result.fetchall() == [(1, 2, "ok", 3)]
        sql = helper(application, window, monkeypatch, "calculate", lambda d: add(d, "second"))
        assert db.sql(sql).columns == ["a,b", 'x"y', "inserted", "second", "z"]
