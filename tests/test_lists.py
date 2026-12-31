"""List parsing, file collection and the shared SQL editor."""
from datetime import date, datetime, time
import json
import shlex
import sys

import duckdb
import pytest

from cdw.application.sql_assist import SqlCatalog
from cdw.config import build_config
from cdw.desktop import DesktopService
from cdw.domain.parsing import ListSpec, ParseSpec
from cdw.domain.plans import Destination, PlanSource, TaskPlan
from cdw.domain.serialization import preset_from_dict, preset_to_dict
from cdw.domain.value_mappings import ValueMapping
from cdw.infrastructure.result_pages import PagedRows
from cdw.infrastructure.server_wire import WireCodec
from cdw.ui.pages.base import PageId
from cdw.ui.sql_tools.dialog import StepDialog
from cdw.ui.preset_editor import PresetEditor
from cdw.ui.task_editor import TaskEditor
from cdw.ui.preview_table import ListOptionsDialog
from cdw.ui.widgets import CdwCommandMenu
from test_collection_v2 import collection_preset
from test_result_workflow_ui import application, window
from test_sql_editor import helper
from test_task_plans import configure_helper, register_table, save_task, wait_for


@pytest.fixture
def service(tmp_path):
    instance = DesktopService(build_config(tmp_path))
    try:
        yield instance
    finally:
        instance.close()


@pytest.mark.parametrize("kind,raw,expected", [
    ("integer", "1||-2", [1, -2]),
    ("float", "1.5||2e3", [1.5, 2000.0]),
    ("date", "2026-12-23", [date(2026, 12, 23)]),
    ("time", "14:10:15", [time(14, 10, 15)]),
    ("datetime", "2026-12-23 14:10:15", [datetime(2026, 12, 23, 14, 10, 15)]),
])
def test_element_types_and_empty_lists(service, kind, raw, expected):
    spec = ParseSpec(column_types={"items": ListSpec("||", kind)})
    preset = collection_preset(f"id,items\n1,NULL\n2,||||\n3,  {raw}||\n", parsing=spec)
    assert service.preview(preset).rows == ((1, None), (2, []), (3, expected))
    empty = collection_preset("id,items\n1,NULL\n2,||||\n", parsing=spec)
    assert service.preview(empty).rows == ((1, None), (2, []))


def test_literal_split_and_mismatch_policy(service):
    raw = "id,items\n1, 1 :bad::3:\n2,missing\n"

    def rows(spec, drop=False):
        parsing = ParseSpec(column_types={"items": spec}, null_on_mismatch=drop,
                            value_mappings=(ValueMapping("missing", None, "items"),))
        return service.preview(collection_preset(raw, parsing=parsing)).rows

    assert rows(ListSpec(":", trim=False, drop_empty=False)) == ((1, [" 1 ", "bad", "", "3", ""]), (2, None))
    assert rows(ListSpec(":", element_type="integer"), True) == ((1, [1, None, 3]), (2, None))
    assert rows(ListSpec(":", element_type="integer"))[0][1] == " 1 :bad::3:"
    with pytest.raises(ValueError):
        ListSpec("")
    with pytest.raises(ValueError):
        ListSpec(":", element_type="list")


def test_native_lists_in_memory_task_sql_and_file(service, tmp_path):
    spec = ParseSpec(column_types={"hosts": ListSpec(":")})
    preset = collection_preset("id,hosts\n1,a:b::b\n2,NULL\n3,::\n4,bb\n", parsing=spec)
    assert WireCodec().decode(WireCodec().encode(preset)) == preset
    assert preset_from_dict(json.loads(json.dumps(preset_to_dict(preset)))) == preset
    service.save_preset(preset)
    service.collect(preset.id)
    result = service.query_workspace(preset.id, "SELECT * FROM memory.source.collected_data ORDER BY id").result
    assert result.types == ("BIGINT", "VARCHAR[]")
    expected = [(1, ["a", "b", "b"]), (2, None), (3, []), (4, ["bb"])]
    assert list(result.rows) == expected
    sources = (PlanSource("jobs", preset_id=preset.id),)

    def run(operation, **params):
        step = dict(kind="list", name="out", input="jobs", column="hosts", operation=operation, **params)
        return list(service.tasks.preview_plan(TaskPlan(sources, (step,)))[0].rows)

    assert run("expand") == [(1, "a"), (1, "b"), (1, "b"), (4, "bb")]
    assert run("contains", value="b") == [expected[0]]
    assert [r[-1] for r in run("length", label="n")] == [3, None, 0, 1]
    assert [r[-1] for r in run("extract", piece=2, label="item")] == ["b", None, None, None]
    assert [r[-1] for r in run("join", separator="'", label="text")] == ["a'b'b", None, "", "bb"]
    target = Destination(str(tmp_path / "lists.duckdb"), "saved")
    register_table(target, [("id", "BIGINT"), ("hosts", "VARCHAR[]")])
    task = service.tasks.save_task(save_task(TaskPlan(sources, (), destination=target)))
    service.tasks.run_task(task.id)
    with duckdb.connect(target.path) as db:
        assert db.execute("SELECT * FROM saved ORDER BY id").fetchall() == expected


def test_preset_list_menu_reuses_preview_and_persists(application, service, tmp_path, monkeypatch):
    dialog = PresetEditor(service)
    dialog.name_edit.setText("Hosts")
    dialog.cwd_edit.setText(str(tmp_path))
    program = "open('runs','a').write('x');print('JOBID,EXEC_HOST\\n1,a|b||b\\n2,c')"
    dialog.command_edit.setText(shlex.join((sys.executable, "-c", program)))
    dialog.show()

    def submit(options):
        assert not options.separator.text() and options.separator.placeholderText()
        options.submit_button.click()
        assert options.feedback.text()
        options.separator.setText("|")
        options.submit_button.click()
        return options.result()

    try:
        dialog.preview_button.click()
        wait_for(lambda: not dialog._preview_busy)
        monkeypatch.setattr(CdwCommandMenu, "exec", lambda menu, *args: next(a for a in menu.actions() if a.data() == "list"))
        monkeypatch.setattr(ListOptionsDialog, "exec", submit)
        dialog.preview_table._choose_column_type(1)
        wait_for(lambda: not dialog._preview_busy)
        assert dialog._preview_result.rows == ((1, ["a", "b", "b"]), (2, ["c"]))
        assert (tmp_path / "runs").read_text() == "x"
        dialog.save_button.click()
        preset = service.get_preset(dialog.saved_preset.id)
        assert preset.parsing.column_types == {"EXEC_HOST": ListSpec("|")}
        options = ListOptionsDialog(dialog, preset.parsing.column_types["EXEC_HOST"])
        assert options.separator.text() == "|"
        options.close()
        reopened = PresetEditor(service, preset)
        assert reopened._candidate() == preset
        reopened.close()
    finally:
        dialog.close()
        application.processEvents()


def test_workspace_list_helper_chains_without_running(application, window, monkeypatch):
    page = window.page(PageId.SQL)
    page.sql_editor.setPlainText("SELECT ['a', 'b''s'] AS hosts UNION ALL SELECT ['b'] AS hosts")

    def apply(operation, **values):
        def fill(dialog):
            field = dialog.fields["operation"]
            field.setCurrentIndex(field.findData(operation))
            if operation == "join":
                separator = dialog.fields["separator"]
                assert not separator.text() and separator.placeholderText()
            for key, value in values.items():
                dialog.fields[key].setText(value)
        return helper(application, window, monkeypatch, "list", fill)

    apply("contains", value="b's")
    apply("length")
    apply("extract", piece="2")
    sql = apply("join", separator=" | ")
    with duckdb.connect() as db:
        assert db.execute(sql).fetchall() == [(["a", "b's"], 2, "b's", "a | b's")]


def test_task_register_and_edit_list_helper(application, window, monkeypatch):
    preset = collection_preset("id,slots\n1,8:2\n2,1\n",
                               parsing=ParseSpec(column_types={"slots": ListSpec(":", element_type="integer")}))
    window.service.save_preset(preset)
    dialog = TaskEditor(window.service.tasks, theme=window.page(PageId.TASKS).theme)
    dialog.show()
    ed = dialog.data_editor
    try:
        ed._commit([PlanSource("jobs", preset_id=preset.id)], [], source_index=0)
        wait_for(lambda: ed.worker is None)

        def extract(step):
            assert step.fields["column"].count() == 1 and step.fields["column"].currentText() == "slots"
            op = step.fields["operation"]
            op.setCurrentIndex(op.findData("extract"))
            step.fields["piece"].setText("0")
            step.submit_button.click()
            assert step.step is None and step.feedback.text()
            step.fields["piece"].setText("2")

        configure_helper(ed, "list", extract, monkeypatch, register=True)
        assert ed.steps[0]["operation"] == "extract"
        assert ed.preview.model().result.rows == ((1, [8, 2], 2), (2, [1], None))

        def edit(step):
            assert step.fields["piece"].text() == "2"
            step.fields["piece"].setText("1")
            step.submit_button.click()
            return step.result()

        monkeypatch.setattr(StepDialog, "exec", edit)
        ed.tools.configure("list", 0)
        wait_for(lambda: ed.worker is None)
        assert ed.preview.model().result.rows == ((1, [8, 2], 8), (2, [1], 1))
    finally:
        dialog.reject()


def test_list_column_selection_tracks_the_current_source(application, window):
    schemas = {"plain": {"job": "BIGINT"}, "jobs": {"host": "VARCHAR[]", "cpu": "BIGINT"}}
    initial = dict(input="plain", name="out")
    dialog = StepDialog("list", schemas, initial, window.page(PageId.SQL), preparing=True, register=True)
    try:
        assert not dialog.submit_button.isEnabled() and not dialog.register_button.isEnabled()
        dialog.base.setCurrentText("jobs")
        assert dialog.submit_button.isEnabled() and dialog.register_button.isEnabled()
        assert dialog.fields["column"].count() == 1
        assert dialog.fields["column"].currentData() == "host"
    finally:
        dialog.close()


def test_list_function_completions():
    catalog = SqlCatalog({("jobs",): ("hosts",)})
    for name in ("ARRAY_LENGTH", "LIST_CONTAINS", "LIST_EXTRACT", "ARRAY_TO_STRING", "UNNEST"):
        text = "SELECT " + name.lower()[:-1]
        assert name in catalog.complete(text, len(text))[1]


def test_large_list_result_keeps_paged_rows(service):
    sql = "SELECT i, [i, NULL, i+1] AS slots FROM range(20000) t(i)"
    result = service.query_workspace(None, sql).result
    assert isinstance(result.rows, PagedRows)
    assert result.rows[16384] == (16384, [16384, None, 16385])
    assert result.rows[-1] == (19999, [19999, None, 20000])
