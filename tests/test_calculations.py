"""Calculated columns share a definition across capture, local sheets and saved task plans."""
from dataclasses import asdict, replace
from datetime import date, datetime, time, timedelta

from threading import Event

import duckdb
import pytest
from qtpy.QtCore import QPoint, Qt, QTimer
from qtpy.QtTest import QTest

from cdw.application.calculations import prepare_calculation
from cdw.domain.calculations import Calculation, ColumnValue, Condition, Operation, RegexRule
from cdw.domain.contracts import CdwError, OutputFormat
from cdw.domain.parsing import ParseSpec
from cdw.domain.plans import Destination, PlanSource, TaskPlan
from cdw.domain.schema import Column, TableSchema
from cdw.domain.serialization import preset_from_dict, preset_to_dict
from cdw.domain.sheets import Grid
from cdw.infrastructure.parsers import OutputParser
from cdw.infrastructure.plan_engine import PlanEngine
from cdw.infrastructure.runner import SubprocessRunner
from cdw.infrastructure.parsers import OutputParser
from cdw.infrastructure.server_wire import WireCodec
from cdw.ui.calculations import CalculationDialog
from cdw.ui.option_form import OptionForm, OptionHeading
from cdw.ui.widgets import CdwDivider, OptionButtons
from cdw.ui.parameters import ParameterDialog
from cdw.ui.sql_tools.dialog import StepDialog
from cdw.ui.preset_editor import PresetEditor
from cdw.ui.task_editor import TaskEditor
from cdw.ui.widgets import CdwMenu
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
    steps = (dict(kind="calculate", name="count_rows", input="jobs", calculation=asdict(function)),
             dict(kind="calculate", name="final", input="count_rows", calculation=asdict(sql)))
    path = service.create_database(tmp_path / "history.duckdb")
    service.save_schema(path, TableSchema("items", tuple(Column(name, kind) for name, kind in (
        ("JOBID", "BIGINT"), ("SUBMIT_TIME", "TIMESTAMP"), ("EXPIRY_TIME", "TIMESTAMP"),
        ("result", "INTEGER"), ("counted", "BIGINT"), ("due", "TIMESTAMP")))))
    plan = TaskPlan((PlanSource("jobs", preset_id=p.id),), steps, destination=Destination(
        path, "items", table_id=service.table_schema(path, "items").table_id))
    saved = service.tasks.save_task(save_task(plan))
    assert service.tasks.get_task(saved.id).plan == plan
    result = service.tasks.preview_plan(plan)[0]
    assert result.rows[0][-2:] == (20, datetime(2026, 12, 31, 18, 59, 4))
    service.tasks.run_task(saved.id)
    with duckdb.connect(path, read_only=True) as db:
        assert db.execute("FROM items ORDER BY JOBID").fetchall() == list(result.rows)


def test_derived_values_share_row_and_date_semantics_across_editors(service):
    raw = "JOBID,HOST,SUBMIT_TIME\n1201,compute-01,Dec 25 13:04:27 2026\n"
    specs = (
        EXPIRY,
        Calculation("sql_due", "TIMESTAMP", "sql", "SUBMIT_TIME + INTERVAL '7 days'"),
        Calculation("py_due", "TIMESTAMP", "python",
                    'def due(row):\n    return row["SUBMIT_TIME"] + timedelta(weeks=1)'),
        Calculation("label", "VARCHAR", "sql", "concat_ws('-', HOST, JOBID)"),
        Calculation("filename", "VARCHAR", "sql", "label || '.log'"),
        Calculation("py_filename", "VARCHAR", "python",
                    'def label(row):\n    return row["HOST"] + "-" + str(row["JOBID"]) + ".log"'),
    )
    base = service.save_preset(collection_preset(raw, parsing=ParseSpec(default_rules=True)))
    preview = service.preview(replace(base, parsing=replace(base.parsing, calculations=specs)))
    assert not preview.parse_error
    expected = (1201, "compute-01", datetime(2026, 12, 25, 13, 4, 27),
                *([datetime(2027, 1, 1, 13, 4, 27)] * 3),
                "compute-01-1201", "compute-01-1201.log", "compute-01-1201.log")
    assert preview.rows == (expected,)
    service.collect(base.id)
    grid = Grid.start(service.query(base.id, "FROM " + base.qualified_table))
    steps = []
    source = "jobs"
    for i, spec in enumerate(specs):
        grid = service.transform_sheet(grid, name=spec.name, dtype=spec.dtype, calculation=spec)
        steps.append(dict(kind="calculate", input=source, name=f"step_{i}", calculation=asdict(spec)))
        source = steps[-1]["name"]
    assert grid[0] == expected
    plan = TaskPlan((PlanSource("jobs", preset_id=base.id),), tuple(steps))
    assert service.tasks.preview_plan(plan)[0].rows[0] == expected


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


def test_visual_columns_in_preset_sheet_and_saved_task(service, tmp_path):
    raw = "JOBID,HOST,CPU\n1201,compute-01,91\n1202,compute-02,9\n"
    base = service.save_preset(collection_preset(raw, parsing=ParseSpec(default_rules=True)))
    filename = Calculation("LOG_FILE", "VARCHAR", "concat", (
        ColumnValue("column", "HOST"), ColumnValue("text", "-"),
        ColumnValue("column", "JOBID"), ColumnValue("text", ".log")))
    flag = Calculation("FLAG", "VARCHAR", "condition", Condition(
        "CPU", "greater", ColumnValue("text", "90"), ColumnValue("column", "LOG_FILE"), ColumnValue("null")))
    preset = replace(base, parsing=replace(base.parsing, calculations=(filename, flag)))
    expected = ((1201, "compute-01", 91, "compute-01-1201.log", "compute-01-1201.log"),
                (1202, "compute-02", 9, "compute-02-1202.log", None))
    wire = WireCodec()
    assert wire.decode(wire.encode(preset)) == preset_from_dict(preset_to_dict(preset)) == preset
    assert service.preview(preset).rows == expected
    service.collect(base.id)
    grid = Grid.start(service.query(base.id, "FROM " + base.qualified_table))
    for spec in (filename, flag):
        grid = service.transform_sheet(grid, name=spec.name, dtype=spec.dtype, calculation=spec)
    assert tuple(grid[i] for i in range(len(grid))) == expected

    path = service.create_database(tmp_path / "logs.duckdb")
    service.save_schema(path, TableSchema("logs", (Column("JOBID", "BIGINT"), Column("HOST", "VARCHAR"),
                                                 Column("CPU", "BIGINT"), Column("LOG_FILE", "VARCHAR"),
                                                 Column("FLAG", "VARCHAR"))))
    steps = (dict(kind="calculate", name="named", input="jobs", calculation=filename.to_dict()),
             dict(kind="calculate", name="flagged", input="named", calculation=flag.to_dict()))
    plan = TaskPlan((PlanSource("jobs", preset_id=base.id),), steps, destination=Destination(
        path, "logs", table_id=service.table_schema(path, "logs").table_id))
    saved = service.tasks.save_task(save_task(plan))
    assert service.tasks.get_task(saved.id).plan == plan
    assert tuple(service.tasks.preview_plan(plan)[0].rows) == expected
    service.tasks.run_task(saved.id)
    with duckdb.connect(path, read_only=True) as db:
        assert db.execute("FROM logs ORDER BY JOBID").fetchall() == list(expected)
    service.save_preset(preset)
    assert service.get_preset(base.id) == preset
    output = service.collect(base.id)
    assert output.table_name == base.table_name + "_2"
    assert service.query(base.id, "FROM source." + output.table_name).rows == expected


def test_visual_values_keep_literals_and_handle_nulls():
    raw = '[{"a\\\"b":"Host", "x":7,"limit":5},{"a\\\"b":null,"x":2,"limit":3}]'
    specs = (
        Calculation("label", "VARCHAR", "concat", (ColumnValue("text", " x '["), ColumnValue("column", 'a"b'),
                                                    ColumnValue("text", "] "))),
        Calculation("larger", "INTEGER", "condition", Condition(
            "x", "greater", ColumnValue("column", "limit"), ColumnValue("column", "x"), ColumnValue("text", "bad")), True),
        Calculation("present", "BOOLEAN", "condition", Condition(
            'a"b', "not_null", None, ColumnValue("text", "true"), ColumnValue("text", "false"))),
        Calculation("word", "VARCHAR", "condition", Condition(
            "label", "contains", ColumnValue("text", "HOST"), ColumnValue("text", "NULL"), ColumnValue("null"))),
    )
    p = collection_preset(raw, output_format=OutputFormat.JSON, parsing=ParseSpec(calculations=specs))
    assert [r[-4:] for r in OutputParser().parse(raw.encode(), p).rows()] == [
        (" x '[Host] ", 7, True, "NULL"), (" x '[] ", None, False, None)]
    with pytest.raises(ValueError):
        Condition("x", "unsupported", None, ColumnValue("null"), ColumnValue("null"))
    with pytest.raises(ValueError):
        Calculation("empty", "VARCHAR", "concat", ())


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


def test_formula_preserves_integer_precision_in_presets_sheets_and_plans(service):
    large = 9007199254740993
    spec = Calculation("next_id", "BIGINT", "formula", "[id] + 1")
    frame = OutputParser().parse(f"id\n{large}\n".encode(), calculated(spec))
    assert frame.rows() == [(large, large + 1)]
    grid = Grid.start(service.query_workspace(None, f"SELECT {large} AS id").result)
    result = service.transform_sheet(grid, name=spec.name, dtype=spec.dtype, calculation=spec)
    assert result[0] == (large, large + 1)
    engine = PlanEngine(None, service.config, runner=None, parser=None)
    step = dict(kind="calculate", name="calc", input="data", calculation=spec.to_dict())
    plan = TaskPlan((PlanSource("data", preset_id="data"),), (step,))
    assert engine.evaluate(plan, {"data": frame.select("id").to_arrow()}, Event()).rows == ((large, large + 1),)


@pytest.mark.parametrize("query,expected,row", [
    ("SELECT * FROM a JOIN calc USING (id)", ("id", "amount"), (1, 15)),
    ("SELECT a.* FROM a JOIN calc USING (id)", ("id", "amount"), (1, 15)),
    ("SELECT calc.amount, a.amount FROM a JOIN calc USING (id)", ("amount_1",), (15,)),
    ("SELECT a.amount, calc.amount FROM a JOIN calc USING (id)", ("amount",), (15,)),
    ("WITH t AS (SELECT * FROM a JOIN calc USING (id)) SELECT * FROM t", ("id", "amount"), (1, 15)),
    ("SELECT * FROM a JOIN main.calc USING (id)", ("id", "amount"), (1, 15)),
    ("SELECT *, calc.amount + 1 AS total FROM a JOIN calc USING (id)", ("id", "amount", "total"), (1, 15, 1000)),
])
def test_hidden_join_label_tracks_origin_in_preview_and_delivery(tmp_path, query, expected, row):
    import pyarrow as pa

    spec = Calculation("amount", "BIGINT", "fixed", "999", hidden=True)
    calc = dict(kind="calculate", name="calc", input="b", calculation=spec.to_dict())
    join = dict(kind="sql", name="final", input="calc", sql=query)
    sources = tuple(PlanSource(name, preset_id=name) for name in ("a", "b"))
    inputs = {"a": pa.table({"id": [1], "amount": [15]}), "b": pa.table({"id": [1]})}
    plan = TaskPlan(sources, (calc, join))
    engine = PlanEngine(None, None, runner=None, parser=None)
    result, *_ = engine.evaluate(plan, inputs, Event(), preview=True)
    assert result.columns == expected
    assert result.rows == (row,)
    path = tmp_path / "delivery.duckdb"
    engine.evaluate(plan, inputs, Event(), database=path)
    with duckdb.connect(str(path), read_only=True) as db:
        assert db.sql("FROM result").columns == list(expected)
        assert db.execute("FROM result").fetchall() == list(result.rows)


def test_ambiguous_hidden_join_requires_alias_instead_of_writing_hidden_data():
    import pyarrow as pa

    hidden = Calculation("amount", "BIGINT", "fixed", "999", hidden=True)
    calc = dict(kind="calculate", name="calc", input="b", calculation=hidden.to_dict())
    sql = "SELECT * FROM a JOIN calc USING(id) WHERE calc.amount > a.amount"
    join = dict(kind="sql", name="final", input="calc", sql=sql)
    sources = tuple(PlanSource(name, preset_id=name) for name in ("a", "b"))
    inputs = {"a": pa.table({"id": [1], "amount": [15]}), "b": pa.table({"id": [1]})}
    engine = PlanEngine(None, None, runner=None, parser=None)
    with pytest.raises(CdwError) as error:
        engine.evaluate(TaskPlan(sources, (calc, join)), inputs, Event())
    assert "숨김 열" in error.value.details
    explicit = dict(join, sql=sql.replace("SELECT *", "SELECT a.amount AS visible"))
    assert engine.evaluate(TaskPlan(sources, (calc, explicit)), inputs, Event()).rows == ((15,),)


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
    fields.mode.setCurrentIndex(fields.mode.findData("operation"))
    fields.source.setCurrentText("SUBMIT_TIME")
    fields.unit.setCurrentIndex(fields.unit.findData("weeks"))


def test_option_forms_share_sections_and_actions(application, window):
    schema = {"SUBMIT_TIME": "TIMESTAMP"}
    collect = ParameterDialog(calculated(), window, table="jobs")
    column = CalculationDialog(window, schema)
    step = StepDialog("calculate", {"jobs": schema}, {"input": "jobs", "name": "step"}, window)
    try:
        for dialog in (collect, column, step):
            dialog.show()
            QTest.qWait(50)
            assert isinstance(dialog.form, OptionForm)
            assert not dialog.findChildren(CdwDivider)
            headings = sorted(dialog.findChildren(OptionHeading), key=lambda h: h.mapTo(dialog, h.rect().topLeft()).y())
            expected = ["수집 설정", "인자"] if dialog is collect else ["열 설정", "계산 과정", "출력 처리"]
            assert [h.text() for h in headings] == expected
            if dialog is collect:
                previous = collect.table
            else:
                previous = (column.fields if dialog is column else step.calculation).mode
            top = headings[1].mapTo(dialog, headings[1].contentsRect().topLeft()).y()
            bottom = previous.mapTo(dialog, previous.rect().bottomLeft()).y()
            assert top - bottom - 1 == dialog.theme.current.metric("section_gap")
            buttons = dialog.findChild(OptionButtons)
            if dialog is column:
                gap = buttons.y() - dialog.form_scroll.geometry().bottom() - 1
                assert gap == dialog.theme.current.metric("section_gap") + 2 * dialog.content.spacing()
            cancel, = [b for b in buttons.buttons() if buttons.buttonRole(b) == buttons.ButtonRole.RejectRole]
            assert cancel.x() < dialog.submit_button.x()
            assert dialog.submit_button.isDefault()
        assert not column.fields.preview.isVisible()
        assert column.fields.operator.y() > column.fields.source_row.y()
        assert column.fields.name.x() == column.fields.operator.x() == column.fields.dtype.x()
        assert collect.inputs.extra_edit.mapTo(collect, collect.inputs.extra_edit.rect().topLeft()).x() == (
            collect.table.mapTo(collect, collect.table.rect().topLeft()).x())
        column.submit_button.click()
        assert column.feedback.isVisible() and column.feedback.text()
    finally:
        for dialog in (collect, column, step):
            dialog.reject()


def test_temporal_choices_and_execution_values(application, window):
    dialog = CalculationDialog(window, {"item": ""})
    try:
        dialog.show()
        fields = dialog.fields
        fields.source.setCurrentText("item")
        assert fields.assume.isVisible()
        labels = ("날짜·시각", "날짜", "시각")
        operations = (("date", "year", "month", "day", "hour", "minute", "second"),
                      ("date", "year", "month", "day"), ("hour", "minute", "second"))
        fields.name.setText("derived")
        for label, expected in zip(labels, operations):
            fields.assume.setCurrentText(label)
            assert tuple(fields.operator.itemData(i) for i in range(fields.operator.count())) == (*expected, "is_null")
            fields.operator.setCurrentIndex(fields.operator.findData(expected[0]))
            saved = fields.value().to_dict()
            edit = CalculationDialog(window, {"item": ""}, saved)
            try:
                assert edit.fields.assume.currentText() == label
                assert edit.fields.value().to_dict() == saved
            finally:
                edit.reject()
        fields.mode.setCurrentIndex(fields.mode.findData("value"))
        fields.submode.setCurrentIndex(fields.submode.findData("info"))
        specs = []
        for label, dtype, name in zip(labels, ("TIMESTAMP", "DATE", "TIME"), ("stamp", "day", "clock")):
            fields.name.setText(name)
            fields.info.setCurrentText("실행 " + label)
            assert fields.info.currentText() == "실행 " + label
            assert fields.selected_type() == dtype
            specs.append(fields.value())
    finally:
        dialog.reject()

    preset = preset_from_dict(preset_to_dict(calculated(*specs)))
    parser = OutputParser()
    frame, _ = parser.parse_with_units(RAW, preset, parser.load_rules(preset),
                                       started="2028-02-29T17:44:05.123456")
    expected = (datetime(2028, 2, 29, 17, 44, 5, 123456), date(2028, 2, 29), time(17, 44, 5, 123456))
    assert frame.select("stamp", "day", "clock").rows() == [expected, expected]
    for spec, label in zip(specs, labels):
        reopened = CalculationDialog(window, {"item": "VARCHAR"}, spec)
        try:
            assert reopened.fields.info.currentText() == "실행 " + label
            assert reopened.fields.value() == spec
        finally:
            reopened.reject()


def test_date_example_tracks_real_input_and_mode(application, window):
    schema = {"SUBMIT_TIME": "TIMESTAMP", "job": "VARCHAR"}
    dialog = CalculationDialog(window, schema, EXPIRY, sample={"SUBMIT_TIME": datetime(2026, 12, 23, 18, 59)})
    try:
        dialog.show()
        fields = dialog.fields
        assert fields.preview.isVisible() and "2026-12-30" in fields.preview.text()
        fields.sign.setCurrentIndex(1)
        assert "2026-12-16" in fields.preview.text()
        fields.amount.setValue(2)
        assert "2026-12-09" in fields.preview.text()
        fields.dtype.setCurrentText("TIME")
        assert ">18:59:00<" in fields.preview.text()
        fields.source.setCurrentText("job")
        assert fields.preview.isHidden() and not fields.preview.text()
    finally:
        dialog.reject()


def test_visual_column_forms_edit_and_reopen(application, window):
    columns = ("HOST", "JOBID", "CPU")
    dialog = CalculationDialog(window, columns)
    dialog.show()
    try:
        fields = dialog.fields
        fields.name.setText("LOG_FILE")
        fields.mode.setCurrentIndex(fields.mode.findData("concat"))
        parts = fields.concat
        assert parts.isVisible() and not fields.condition.test.isVisible()
        parts.add_button.click()
        parts.parts[1].literal.setText("-")
        parts.add_button.click()
        parts.parts[2].column.setCurrentText("JOBID")
        parts.add_button.click()
        parts.parts[3].literal.setText(".log")
        filename = fields.value()
        assert [item.value for item in filename.expression] == ["HOST", "-", "JOBID", ".log"]

        fields.mode.setCurrentIndex(fields.mode.findData("condition"))
        rule = fields.condition
        assert not parts.isVisible() and rule.operand.isVisible()
        rule.column.setCurrentText("CPU")
        rule.operator.setCurrentIndex(rule.operator.findData("greater"))
        rule.operand.literal.setText("90")
        rule.yes.kind.setCurrentIndex(rule.yes.kind.findData("column"))
        rule.yes.column.setCurrentText("JOBID")
        rule.operator.setCurrentIndex(rule.operator.findData("is_null"))
        assert not rule.operand.isVisible() and fields.value().expression.operand is None
        rule.operator.setCurrentIndex(rule.operator.findData("greater"))
        condition = fields.value()
        assert condition.expression == Condition("CPU", "greater", ColumnValue("text", "90"),
                                                 ColumnValue("column", "JOBID"), ColumnValue("null"))
        for spec in (filename, condition):
            step = dict(kind="calculate", name="extra", input="jobs", calculation=spec.to_dict())
            edit = StepDialog("calculate", {"jobs": columns}, step, dialog)
            try:
                edit.show()
                edit.submit_button.click()
                assert edit.step == step
            finally:
                edit.reject()
    finally:
        dialog.reject()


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
        opened = []
        monkeypatch.setattr(CalculationDialog, "exec", lambda dialog: opened.append(dialog.fields.value()))
        header = editor.preview_table.horizontalHeader()
        QTest.mouseClick(header.viewport(), Qt.LeftButton, pos=header.button_rect(2).center())
        assert opened == [EXPIRY]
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
                f.mode.setCurrentIndex(f.mode.findData("advanced"))
                f.submode.setCurrentIndex(f.submode.findData("python"))
                f.dtype.setCurrentText("INTEGER")
                f.python.setPlainText('def calculate(row):\n    return row["cpu"] * 2')
            dialog.submit_button.click()

        QTimer.singleShot(40, step)
        ed.tools.configure("calculate")
        wait_for(lambda: not ed.preview_busy)
        assert ed.steps[0]["calculation"]["name"] == "cpu_twice", ed.status.text()
        assert ed.preview.model().result.rows[0][-1] == 20
        QTimer.singleShot(40, step)
        ed.edit_sql(0)
        wait_for(lambda: not ed.preview_busy)
        assert len(ed.steps) == 1

        def hide():
            dialog = application.activeModalWidget()
            dialog.calculation.hidden.setChecked(True)
            dialog.submit_button.click()

        QTimer.singleShot(40, hide)
        ed.edit_sql(0)
        wait_for(lambda: not ed.preview_busy)
        assert "cpu_twice" in ed.schemas[ed.steps[0]["name"]]
        assert "cpu_twice" not in dict(ed.output_columns())
        assert ed.output_columns() and ed.validated
    finally:
        editor.reject()


def test_hidden_helpers_with_regex_and_inference(service, tmp_path, monkeypatch):
    raw = "JOBID,STAMP\n1,start=Dec 23 18:59:04 2026 L\n2,start=Dec 25 13:04:27 2026 L\n"
    base = service.save_preset(collection_preset(raw, parsing=ParseSpec(default_rules=True)))
    part = Calculation("stamp_part", "VARCHAR", "regex", "STAMP", regex=RegexRule(r"start=(.+)", group=1),
                       hidden=True)
    joined = Calculation("joined", "VARCHAR", "concat", (
        ColumnValue("column", "stamp_part"), ColumnValue("text", "!")), hidden=True)
    parsed = Calculation("submitted", "AUTO", "regex", "joined", regex=RegexRule("!$", "replace"), hidden=True)
    expiry = replace(EXPIRY, expression="submitted")
    twice = Calculation("twice", "BIGINT", "operation",
                        Operation("JOBID", "*", ColumnValue("text", "2")), hidden=True)
    total = Calculation("total", "BIGINT", "operation",
                        Operation("twice", "+", ColumnValue("column", "JOBID")))
    specs = (part, joined, parsed, expiry, twice, total)
    preset = replace(base, parsing=replace(base.parsing, calculations=specs))
    assert preset_from_dict(preset_to_dict(preset)) == preset
    wire = WireCodec()
    assert wire.decode(wire.encode(preset)) == preset
    preview = service.preview(preset)
    expected = ("JOBID", "STAMP", "EXPIRY_TIME", "total")
    assert preview.columns == expected, preview.parse_error
    assert preview.rows[0][-2:] == (datetime(2026, 12, 30, 18, 59, 4), 3)
    assert set(dict(preview.hidden_types)) == {"stamp_part", "joined", "submitted", "twice"}
    assert all(r.column in expected for r in preview.units)
    service.collect(base.id)
    grid = Grid.start(service.query(base.id, "FROM " + base.qualified_table))
    monkeypatch.setattr("cdw.infrastructure.sheet_store.BATCH", 1)
    for spec in specs:
        grid = service.transform_sheet(grid, name=spec.name, dtype=spec.dtype, calculation=spec)
    assert grid.result().columns == expected
    assert tuple(grid) == preview.rows
    assert [f.name for f in grid.helpers] == ["stamp_part", "joined", "submitted", "twice"]
    assert grid.reveal("twice")[0][-1] == 2
    assert grid.insert(1, duplicate=(0,)).reveal("twice")[1][-1] == 2
    path = service.create_database(tmp_path / "helpers.duckdb")
    service.save_schema(path, TableSchema("jobs_out", tuple(Column(k, t) for k, t in zip(
        expected, ("BIGINT", "VARCHAR", "TIMESTAMP", "BIGINT")))))
    steps = tuple(dict(kind="calculate", name=f"s{i+1}", input=f"s{i}", calculation=spec.to_dict())
                  for i, spec in enumerate(specs))
    plan = TaskPlan((PlanSource("s0", preset_id=base.id),), steps, destination=Destination(path, "jobs_out"))
    saved = service.tasks.save_task(save_task(plan))
    result, schemas, _, _ = service.tasks.preview_plan(plan)
    assert result.columns == expected and tuple(result.rows) == preview.rows
    assert "twice" in schemas["s5"]
    service.tasks.run_task(saved.id)
    with duckdb.connect(path, read_only=True) as db:
        assert db.execute("FROM jobs_out ORDER BY JOBID").fetchall() == list(preview.rows)
    follow = dict(kind="sql", input="s6", name="checked", sql="SELECT *, twice + 1 AS extra FROM s6")
    result = service.tasks.preview_plan(replace(plan, steps=(*steps, follow)))[0]
    assert result.columns == (*expected, "extra") and result.rows[0][-1] == 3
    engine = PlanEngine(service.get_preset, service.config, runner=SubprocessRunner(), parser=OutputParser())
    cancel = Event()
    path = tmp_path / "delivery.duckdb"
    engine.evaluate(replace(plan, destination=None), engine.capture(plan.sources, cancel), cancel, database=path)
    with duckdb.connect(str(path), read_only=True) as db:
        assert db.sql("FROM result").columns == list(expected)
    service.save_preset(preset)
    output = service.collect(base.id)
    assert output.table_name == base.table_name + "_2"
    assert service.query(base.id, "FROM source." + output.table_name).columns == expected


def test_null_check_survives_source_and_schema_changes(application, window):
    schema = {"amount": "BIGINT", "name": "VARCHAR"}
    dialog = CalculationDialog(window, schema)
    try:
        fields = dialog.fields
        fields.name.setText("missing")
        fields.operator.setCurrentIndex(fields.operator.findData("is_null"))
        fields.source.setCurrentText("name")
        fields.set_columns(dict(schema, name="TIMESTAMP"))
        assert fields.value().expression == Operation("name", "is_null")
        assert fields.selected_type() == "BOOLEAN"
    finally:
        dialog.reject()


def test_operation_menu_and_saved_operand(application, window):
    schema = {"id": "BIGINT", "qty": "Int64", "name": "String", "flag": "BOOLEAN", "t": "timestamp[us]"}
    dialog = CalculationDialog(window, schema)
    try:
        dialog.show()
        f = dialog.fields
        assert [f.mode.itemData(i) for i in range(f.mode.count())] == [
            "operation", "concat", "condition", "value", "advanced"]
        for key, allowed, absent in (("t", "date", "*"), ("flag", "not", "date"),
                                     ("name", "upper", "/"), ("id", "*", "lower")):
            f.source.setCurrentText(key)
            assert f.operator.findData(allowed) >= 0 and f.operator.findData(absent) < 0
        f.operator.setCurrentIndex(f.operator.findData("*"))
        f.name.setText("amount")
        f.hidden.setChecked(True)
        f.operand.kind.setCurrentIndex(f.operand.kind.findData("column"))
        assert f.operand.column.count() == 2
        f.operand.column.setCurrentText("qty")
        spec = f.value()
        assert spec.expression == Operation("id", "*", ColumnValue("column", "qty"))
        assert spec.hidden
        edited = CalculationDialog(window, schema, spec)
        try:
            assert edited.fields.value() == spec
        finally:
            edited.reject()
    finally:
        dialog.reject()


def test_type_and_pattern_validation():
    with pytest.raises(ValueError):
        prepare_calculation("x", "VARCHAR", {"i": "BIGINT"}, mode="operation", expression=Operation("i", "trim"))
    with pytest.raises(ValueError):
        Operation("i", "+", ColumnValue("text", "1+2"))
    with pytest.raises(ValueError):
        prepare_calculation("x", "AUTO", ("i",), mode="regex", expression="i", regex=RegexRule("("))
    with pytest.raises(ValueError):
        prepare_calculation("x", "AUTO", ("i",), mode="regex", expression="i", regex=RegexRule("(a)", group=2))
    with pytest.raises(ValueError):
        prepare_calculation("x", "AUTO", {"i": "INTEGER"}, mode="regex", expression="i", regex=RegexRule("."))
    with pytest.raises(ValueError):
        Calculation("x", "VARCHAR", "concat", (ColumnValue("column", "i"),), regex=RegexRule("."))


def test_combination_uses_custom_units_and_date_policy(tmp_path):
    path = tmp_path / "units.json"
    path.write_text('{"size":[{"units":["piece"],"typical":true},{"units":["box"],"factor":6}]}')
    amount = Calculation("amount", "AUTO", "concat", (ColumnValue("column", "qty"), ColumnValue("text", "box")))
    stamp = Calculation("due", "TIMESTAMP", "concat", (ColumnValue("column", "stamp"),), null_on_error=True)
    raw = "qty,stamp\n2,Dec 23 18:59:04 2026 L\n1,unknown\n"
    spec = ParseSpec(unit_rules_path=str(path), column_types={"stamp": "string"}, calculations=(amount, stamp))
    p = collection_preset(raw, parsing=spec)
    parser = OutputParser()
    frame, units = parser.parse_with_units(raw, p, parser.load_rules(p))
    assert [r[-2:] for r in frame.rows()] == [(12, datetime(2026, 12, 23, 18, 59, 4)), (6, None)]
    assert any(unit.column == "amount" and unit.unit == "piece" for unit in units)
    strict = replace(spec, calculations=(replace(stamp, null_on_error=False),))
    with pytest.raises(CdwError):
        parser.parse(raw.encode(), replace(p, parsing=strict))


@pytest.mark.parametrize("rule", [RegexRule(r"job-(\d+)", group=1), RegexRule("KB", "replace", replacement="MB")])
def test_text_calculation_and_plain_concat(application, window, rule):
    spec = Calculation("number", "VARCHAR", "regex", "code", regex=rule, hidden=True)
    schema = {"id": "INTEGER", "code": "VARCHAR"}
    dialog = CalculationDialog(window, schema, spec)
    try:
        dialog.show()
        fields = dialog.fields
        assert fields.mode.currentData() == "operation"
        assert fields.operator.currentData() == rule.mode
        assert fields.regex.isVisible()
        assert fields.regex.group.isVisible() == (rule.mode == "extract")
        assert fields.regex.replacement.isVisible() == (rule.mode == "replace")
        assert fields.value() == spec
        fields.mode.setCurrentIndex(fields.mode.findData("concat"))
        assert not fields.regex.isVisible()
        plain = fields.value()
        assert plain.expression == (ColumnValue("column", "id"),) and plain.regex is None
        fields.mode.setCurrentIndex(fields.mode.findData("operation"))
        fields.source.setCurrentText("id")
        assert fields.operator.findData("extract") < 0 and fields.operator.findData("replace") < 0
        assert not fields.regex.isVisible()
    finally:
        dialog.reject()


def test_preset_calculation_list(application, window, monkeypatch):
    editor = PresetEditor(window.service, calculated(EXPIRY, PY), theme=window.theme)
    editor.resize(960, 770)
    editor.tabs.setCurrentWidget(editor.parsing_page)
    editor.show()
    try:
        editor._preview()
        wait_for(lambda: not editor._preview_busy)
        fields = editor.parsing.calculations
        table = fields.table
        assert table.rowCount() == 2 and table.columnCount() == 3
        assert table.verticalHeader().isVisible() and table.batch.numbered
        assert table.item(0, 0).text() == EXPIRY.name and not fields.up.isEnabled()
        assert not table.batch.selected()
        monkeypatch.setattr(window.service, "preview", lambda *a: pytest.fail("relaunched preset"))
        QTest.mouseClick(table.viewport(), Qt.LeftButton, pos=table.visualItemRect(table.item(0, 2)).center())
        wait_for(lambda: not editor._preview_busy)
        assert fields.specs[0].hidden and EXPIRY.name not in editor._preview_result.columns
        table.batch.select((0,))
        fields.down.click()
        wait_for(lambda: not editor._preview_busy)
        assert fields.specs == (PY, replace(EXPIRY, hidden=True))
        assert table.item(1, 0).text() == EXPIRY.name and table.item(1, 2).checkState() == Qt.Checked
        assert table.currentRow() == 1 and not fields.down.isEnabled()
        opened = []
        monkeypatch.setattr(CalculationDialog, "exec", lambda dialog: opened.append(dialog.fields.value()))
        pos = table.visualItemRect(table.item(1, 0)).center()
        QTest.mouseClick(table.viewport(), Qt.LeftButton, pos=pos)
        QTest.mouseDClick(table.viewport(), Qt.LeftButton, pos=pos)
        assert opened == [fields.specs[1]]
        fields.up.click()
        wait_for(lambda: not editor._preview_busy)
        fields.delete_button.click()
        wait_for(lambda: not editor._preview_busy)
        assert fields.specs == (PY,)
        table.batch.all_box.click()
        fields.delete_button.click()
        wait_for(lambda: not editor._preview_busy)
        assert fields.add_button.isVisible() and not table.isVisible()
    finally:
        editor.reject()


def test_batch_calculation_rows_preserve_order_and_visibility(application, window):
    from cdw.ui.calculation_list import CalculationList

    specs = tuple(Calculation(f"n{i}", "INTEGER", "fixed", str(i), hidden=i == 1) for i in range(4))
    fields = CalculationList(specs, theme=window.theme)
    fields.resize(700, 250)
    fields.show()
    try:
        application.processEvents()
        table = fields.table
        header = table.batch
        for row in (1, 3):
            pos = QPoint(header.box_width // 2, table.rowViewportPosition(row) + table.rowHeight(row) // 2)
            QTest.mouseClick(header.viewport(), Qt.LeftButton, pos=pos)
        assert header.selected() == (1, 3) and fields.specs == specs
        assert not fields.edit_button.isEnabled() and header.all_box.checkState() == Qt.PartiallyChecked
        pos = table.visualItemRect(table.item(3, table.HIDDEN)).center()
        QTest.mouseClick(table.viewport(), Qt.LeftButton, pos=pos)
        assert header.selected() == (1, 3) and fields.specs[3].hidden
        fields.up.click()
        assert header.selected() == (0, 2)
        assert fields.specs == (specs[1], specs[0], replace(specs[3], hidden=True), specs[2])
        assert table.item(0, table.HIDDEN).checkState() == Qt.Checked
        fields.delete_button.click()
        assert fields.specs == (specs[0], specs[2]) and not header.selected()
        assert header.all_box.checkState() == Qt.Unchecked
    finally:
        fields.close()


def test_hidden_column_is_available_in_sheet_and_restorable(application, window):
    pane = query(application, window, "SELECT 3 AS n")

    def add_hidden():
        dialog = application.activeModalWidget()
        f = dialog.fields
        f.name.setText("subtotal")
        f.operand.literal.setText("1")
        f.hidden.setChecked(True)
        dialog.submit_button.click()

    QTimer.singleShot(40, add_hidden)
    pane.sheet_actions.column_dialog("calc")
    idle(application, window)
    model = pane.source_model
    assert model.result.columns == ("n",)
    assert model.grid.helpers[0].name == "subtotal"

    def reuse():
        dialog = application.activeModalWidget()
        f = dialog.fields
        f.name.setText("total")
        f.source.setCurrentText("subtotal")
        f.operand.literal.setText("2")
        dialog.submit_button.click()

    QTimer.singleShot(40, reuse)
    pane.sheet_actions.column_dialog("calc")
    idle(application, window)
    assert model.grid[0] == (3, 6)
    menu = CdwMenu(pane, theme=window.theme)
    actions = pane.sheet_actions.tools(menu)
    next(callback for action, callback in actions.items() if action.text() == "subtotal")()
    assert model.grid[0] == (3, 6, 4)
    model.undo()
    assert model.grid[0] == (3, 6)
    menu.deleteLater()
