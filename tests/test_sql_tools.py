"""SQL helper contracts for generated DuckDB queries and the two live editor hosts."""
import duckdb
import pytest

from cdw.i18n import tr
from cdw.infrastructure.plan_sql import join_sql, step_sql
from cdw.ui.option_form import OptionForm, OptionHeading
from cdw.ui.pages.base import PageId
from cdw.ui.sql_tools.dialog import KINDS, StepDialog
from cdw.ui.result_table import CdwResultTableView
from cdw.ui.task_editor import TaskEditor
from cdw.ui.widgets import CdwDivider, OptionButtons
from test_result_workflow_ui import application, idle, window
from test_task_plans import sources, wait_for


@pytest.mark.parametrize("choice, keys", [
    ("left", ("user",)), ("right", ("user id",)), ("both", ("user", "user id")),
    ("combine", ("user",)), ("omit", ()),
])
@pytest.mark.parametrize("columns", [[], ["team"]])
def test_different_key_names_and_payload(choose_db, choice, keys, columns):
    spec = dict(right="owners", mode="FULL", pairs=[["user", "user id"]], key_outputs=[choice], columns=columns)
    result = choose_db.sql(join_sql("jobs", spec))
    assert tuple(c for c in result.columns if "user" in c) == keys
    assert "team" in result.columns
    assert ("site" in result.columns) == (not columns)
    if choice == "combine":
        assert {r[0] for r in result.fetchall()} == {1, 2, 3}


@pytest.fixture
def choose_db():
    with duckdb.connect() as db:
        db.execute("""CREATE TABLE jobs AS FROM (VALUES (1, 'x'), (2, 'y')) t("user", site_a);
                      CREATE TABLE owners AS FROM (VALUES (2, 'y', 'a'), (3, 'z', 'b')) t("user id", site, team)""")
        yield db


def test_composite_and_using_sql(choose_db):
    step = dict(right="owners", mode="FULL", pairs=[["user", "user id"], ["site_a", "site"]],
                key_outputs=["combine", "omit"], columns=[])
    result = choose_db.sql(join_sql("jobs", step))
    assert result.columns == ["user", "team"]
    assert sorted(result.fetchall()) == [(1, None), (2, "a"), (3, "b")]
    choose_db.execute('ALTER TABLE owners RENAME COLUMN "user id" TO "user"')
    step.update(pairs=[["user", "user"]], key_outputs=["combine"])
    statement = join_sql("jobs", step)
    assert 'USING ("user")' in statement
    result = choose_db.sql(statement)
    assert result.columns.count("user") == 1
    assert sorted(r[0] for r in result.fetchall()) == [1, 2, 3]
    for mode in ("ANTI", "SEMI"):
        step.update(mode=mode, key_outputs=["omit"])
        assert choose_db.sql(join_sql("jobs", step)).columns == ["site_a"]


def test_cast_and_extract_temporal_parts(application, window):
    schema = {"stamp": "TIMESTAMP", "day": "DATE", "clock": "TIME"}
    dialog = StepDialog("cast", {"data": dict.fromkeys(schema, "VARCHAR")},
                        dict(input="data", name="typed"), window)
    try:
        dialog.show()
        pairs = dialog.fields["pairs"]
        for i, (name, dtype) in enumerate(schema.items()):
            if i:
                pairs.add_button.click()
            column, target = pairs.rows[i]
            column.setCurrentText(name)
            target.setCurrentText(dtype)
            assert target.currentText() == dtype
        cast_sql = step_sql(dialog.active.value())
    finally:
        dialog.reject()

    dialog = StepDialog("date", {"typed": schema}, dict(input="typed", name="result"), window)
    try:
        dialog.show()
        column, part = dialog.fields["column"], dialog.fields["part"]
        for name, expected in (("stamp", ("year", "month", "day", "isodow", "hour", "minute", "second")),
                               ("day", ("year", "month", "day", "isodow")),
                               ("clock", ("hour", "minute", "second"))):
            column.setCurrentText(name)
            assert tuple(part.itemData(i) for i in range(part.count())) == expected
        part.setCurrentIndex(part.findData("second"))
        dialog.fields["label"].setText("seconds")
        extract_sql = step_sql(dialog.active.value())
    finally:
        dialog.reject()
    with duckdb.connect() as db:
        db.execute("CREATE TABLE data AS SELECT '2028-02-29 13:24:56' stamp, '2028-02-29' AS day, '13:24:56' clock")
        db.execute("CREATE TABLE typed AS " + cast_sql)
        result = db.sql(extract_sql)
        assert [str(t) for t in result.types[:3]] == list(schema.values())
        assert result.fetchone()[-1] == 56


@pytest.mark.parametrize("part,expected", [("day", 29), ("hour", 18), ("minute", 4), ("second", 5)])
def test_extract_from_zoned_timestamp_uses_utc(part, expected):
    step = dict(kind="date", input="jobs", column="stamp", label="part", part=part)
    with duckdb.connect() as db:
        db.execute("CREATE TABLE jobs AS SELECT TIMESTAMPTZ '2028-03-01 03:04:05+09:00' AS stamp")
        assert db.sql(step_sql(step)).fetchone()[-1] == expected


def test_filter_value_picker_follows_selected_column(application, window):
    dialog = StepDialog("filter", {"jobs": {"name": "VARCHAR", "start": "TIMESTAMP", "day": "DATE"}},
                        dict(input="jobs", name="selected"), window)
    dialog.show()
    try:
        column, _, field = dialog.fields["conditions"].rows[0]
        assert field.action_button.isHidden()
        for name, kind in (("start", "datetime"), ("day", "date")):
            column.setCurrentIndex(column.findData(name))
            assert field.kind == kind and not field.action_button.isHidden()
        column.setCurrentIndex(column.findData("name"))
        assert field.action_button.isHidden()
    finally:
        dialog.reject()


def test_join_inputs_defaults_and_one_tab_submission(application, window):
    dialog = StepDialog("join", {"jobs": {"id": "BIGINT", "dept": "VARCHAR"},
                                 "owners": {"id": "BIGINT", "dept": "VARCHAR", "team": "VARCHAR"}},
                        dict(input="jobs", name="joined"), window, preparing=True)
    dialog.show()
    try:
        assert dialog.windowTitle() == tr("tools.title")
        mode, pairs = dialog.fields["mode"], dialog.fields["pairs"]
        key = pairs.rows[0][2]
        for name, expected in (("LEFT", "left"), ("RIGHT", "right"), ("FULL", "combine"),
                               ("INNER", "left"), ("SEMI", "left"), ("ANTI", "left")):
            mode.setCurrentIndex(mode.findData(name))
            assert key.currentData() == expected
            assert key.count() == (2 if name in ("ANTI", "SEMI") else 5)
        mode.setCurrentIndex(mode.findData("FULL"))
        pairs.add_button.click()
        assert dialog.fields["columns"].columns == ("team",)
        output = pairs.rows[1][2]
        output.setCurrentIndex(output.findData("omit"))
        dialog.tabs.setCurrentIndex(4)
        dialog.fields["sort"].rows[0][0].setCurrentText("dept")
        dialog.tabs.setCurrentIndex(1)
        dialog.submit_button.click()
        assert dialog.step["key_outputs"] == ["combine", "omit"]
        assert dialog.step["pairs"] == [["id", "id"], ["dept", "dept"]]
        assert "sort" not in dialog.step
    finally:
        dialog.reject()
        dialog.deleteLater()


def test_tool_form_repeated_fields_use_full_width_toolbars(application, window):
    dialog = StepDialog("join", {"a": {"id": "BIGINT"}, "b": {"id": "BIGINT", "team": "VARCHAR"}},
                        dict(input="a", name="out"), window, preparing=True)
    dialog.show()
    try:
        application.processEvents()
        metric = dialog.theme.current.metric
        bar = dialog.tabs.tabBar()
        first = dialog.active.findChild(OptionHeading)
        assert not dialog.findChildren(CdwResultTableView)
        assert not dialog.findChildren(CdwDivider)
        pairs = dialog.fields["pairs"]
        columns = dialog.fields["columns"]
        buttons = dialog.findChild(OptionButtons)

        def bounds(widget):
            return widget.rect().translated(widget.mapTo(dialog, widget.rect().topLeft()))

        assert dialog.tabs.tabText(dialog.tabs.currentIndex()) == tr("plan.join")
        assert isinstance(dialog.form, OptionForm)
        assert bounds(first).top() - bounds(bar).bottom() - 1 == metric("section_gap")
        assert bounds(first).left() == bounds(dialog.tabs).left()
        assert bounds(dialog.base).left() == bounds(dialog.right).left()
        assert bounds(dialog.right).top() - bounds(dialog.base).bottom() - 1 == metric("option_row_gap")
        assert [label.text() for label in dialog.active.findChildren(OptionHeading)] == [
            tr("tools.input"), tr("tools.join_settings")]
        for field in (pairs, columns):
            assert field.isVisible() and field.toolbar.isVisible()
            assert field.toolbar.height() == metric("toolbar_height")
            assert bounds(field.toolbar).left() == bounds(first).left()
            assert bounds(field.toolbar).right() == bounds(dialog.base).right()
        assert pairs.add_button.parentWidget() is pairs.toolbar
        assert columns.choices.isVisible() and columns.empty.isVisible()
        assert columns.empty.text() == tr("plan.all")
        assert bounds(dialog.tabs).bottom() < bounds(buttons).top()
    finally:
        dialog.reject()
        dialog.deleteLater()


def test_workspace_tool_inserts_only_active_sql_without_running_it(application, window, monkeypatch):
    page = window.page(PageId.SQL)
    page.sql_editor.setPlainText("SELECT range AS id FROM range(250)")
    checks = []

    def use(dialog):
        dialog.show()
        try:
            assert dialog.kind == "sort"
            assert not dialog.findChildren(CdwResultTableView)
            dialog.tabs.setCurrentIndex(6)
            choose = dialog.selectors[6]
            choose.setCurrentIndex(choose.findData("limit"))
            dialog.fields["count"].setText("12")
            dialog.fields["count"].setText("4")
            assert page.result_tabs.count() == 0
            dialog.submit_button.click()
            checks.append(dialog.step["name"])
            return dialog.result()
        finally:
            dialog.hide()

    monkeypatch.setattr(StepDialog, "exec", use)
    page.sql_panel.buttons["sort"].click()
    idle(application, window)
    assert checks == [KINDS["limit"]]
    assert "LIMIT 4" in page.sql_editor.toPlainText() and "ORDER BY" not in page.sql_editor.toPlainText()


def test_task_tool_leaves_editor_preview_unchanged(application, window, sources, monkeypatch):
    tasks = window.service.tasks
    task = TaskEditor(tasks, theme=window.theme)
    task.show()
    try:
        editor = task.data_editor
        editor._commit(list(sources[:2]), [], source_index=0)
        wait_for(lambda: not editor.preview_busy)
        captured = []
        monkeypatch.setattr(tasks._plans, "capture", lambda *args, **kwargs: captured.append(True))
        before = editor.preview.model().result

        def inspect(dialog):
            dialog.show()
            assert not dialog.findChildren(CdwResultTableView)
            key = dialog.fields["pairs"].rows[0][2]
            key.setCurrentIndex(key.findData("both"))
            assert editor.preview.model().result is before
            dialog.submit_button.click()
            return dialog.result()

        monkeypatch.setattr(StepDialog, "exec", inspect)
        editor.tools.configure("join")
        assert "JOIN" in editor.sql.toPlainText() and not captured
        assert not editor.steps
    finally:
        task.reject()


def test_join_edit_restores_explicit_keys_and_rejects_empty_result(application, window):
    initial = dict(name="out", input="a", right="b", mode="FULL", pairs=[["id", "code"]],
                   key_outputs=["right"], columns=[])
    dialog = StepDialog("join", {"a": {"id": "INTEGER"}, "b": {"code": "INTEGER"}}, initial, window)
    dialog.show()
    try:
        output = dialog.fields["pairs"].rows[0][2]
        assert output.currentData() == "right"
        assert dialog.active.value() == dict(kind="join", **initial)
        output.setCurrentIndex(output.findData("omit"))
        dialog.submit_button.click()
        assert dialog.feedback.text() == tr("tools.no_columns")
        assert dialog.step is None
    finally:
        dialog.reject()
        dialog.deleteLater()
