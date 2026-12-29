from dataclasses import replace
import json
import os
import sys

import pytest
from qtpy.QtCore import Qt
from qtpy.QtGui import QTextCursor
from qtpy.QtTest import QTest

from cdw.domain.contracts import CdwError, ExecutionPolicy
from cdw.domain.tasks import TaskDefinition, TaskInputFormat
from cdw.domain.parameters import ArgumentToken, Parameter
from cdw.domain.serialization import preset_to_dict, preset_from_dict
from cdw.infrastructure.server_wire import WireCodec
from cdw.ui.preset_inputs import Chip, TokenCommand
from cdw.domain.plans import PlanSource, TaskPlan
from cdw.ui.pages.base import PageId
from cdw.ui.parameters import ParameterDialog, ParameterEdit
from cdw.ui.plan_editor import SourcePicker
from cdw.ui.preset_dialog import PresetDialog
from helpers import make_preset
from test_result_workflow_ui import application, idle, modal, query, window


def template(service):
    program = "import json,sys;print(json.dumps([dict(who=sys.argv[1],argc=len(sys.argv))]))"
    return replace(make_preset(service.config, memory=True),
                   arguments=("-c", program, "{user}", "[-q", "{queue}]", "{flag}"),
                   parameters=(Parameter("user", required=True), Parameter("queue"),
                               Parameter("flag", kind="checkbox", checked="-r")))


def test_argument_binding_and_persistence(window):
    s = window.service
    preset = s.save_preset(template(s))
    assert s.get_preset(preset.id) == preset
    raw = "a b 'c' \"d\" $env {flag}"
    assert preset.bind({"user": raw}).arguments[2:] == (raw,)
    args = preset.bind({"user": "test", "queue": "q", "flag": "true"}).arguments
    assert args[2:] == ("test", "-q", "q", "-r")
    with pytest.raises(CdwError):
        preset.bind()
    with pytest.raises(CdwError):
        preset.bind({"user": "one", "unknown": "two"})
    old = replace(preset, parameters=(), tokens=())
    assert old.bind().arguments == preset.arguments
    for kind, value in (("integer", "1.25"), ("float", "inf"), ("date", "2026-02-29"),
                        ("time", "24:01"), ("datetime", "2025-01-01")):
        with pytest.raises(ValueError):
            Parameter("bad", kind=kind).resolve(value)


def test_only_explicit_tokens_expand_and_survive_reopening(application, window):
    dialog = PresetDialog(window.service, parent=window)
    dialog.show()
    dialog.name_edit.setText("Tokens")
    editor = dialog.command_edit
    for line, expected in (("awk '{print}'", ("{print}",)),
                           ("find . -exec echo {} ;", (".", "-exec", "echo", "{}", ";")),
                           ('tool [ -q {queue} ] [{status}] [ {x}', ("[", "-q", "{queue}", "]", "[{status}]", "[", "{x}"))):
        editor.setText(line)
        literal = dialog._candidate()
        assert not literal.parameters and not literal.tokens
        assert literal.bind().arguments == expected

    editor.setText("tool '{print}' [{queue}] {queue}")
    editor.moveCursor(QTextCursor.End)
    def queue(form):
        form.name.setText("queue")
        form.option.setText("-q")
        form.required.setChecked(False)
    modal(application, editor.action_button.click, ParameterEdit, queue)
    def status(form):
        form.name.setText("status")
        form.kind.setCurrentIndex(form.kind.findData("choice"))
        label, value = form.options.rows[0]
        label.setText("Running")
        value.setText("-r")
        form.default.setText("-r")
    modal(application, editor.action_button.click, ParameterEdit, status)
    preset = dialog._candidate()
    assert [p.name for p in preset.parameters] == ["queue", "status"]
    literals = ("{print}", "[{queue}]", "{queue}")
    assert preset.bind().arguments == (*literals, "-r")
    assert preset.bind({"queue": "a b"}).arguments == (*literals, "-q", "a b", "-r")
    dialog.save_button.click()
    assert dialog.saved_preset, dialog.feedback.text()
    stored = window.service.get_preset(dialog.saved_preset.id)
    assert stored == preset
    reopened = PresetDialog(window.service, stored, parent=window)
    reopened.show()
    assert reopened._candidate().bind({"queue": "{status}"}).arguments == (*literals, "-q", "{status}", "-r")
    reopened.reject()


def test_editor_delete_undo_and_clipboard(application, window):
    dialog = PresetDialog(window.service, parent=window)
    dialog.show()
    editor = dialog.command_edit
    editor.setText("tool --user=")
    editor.moveCursor(QTextCursor.End)
    def choose(form):
        form.name.setText("user")
        form.default.setText("kim")
    modal(application, editor.action_button.click, ParameterEdit, choose)
    def argv():
        return dialog._candidate(preview=True).bind().arguments
    assert argv() == ("--user=kim",)
    QTest.keyClick(editor, Qt.Key_Backspace)
    assert argv() == ("--user=",)
    editor.undo()
    assert argv() == ("--user=kim",)
    editor.moveCursor(QTextCursor.End)
    editor.moveCursor(QTextCursor.Left, QTextCursor.KeepAnchor)
    editor.copy()
    editor.moveCursor(QTextCursor.End)
    QTest.keyClicks(editor, " ")
    editor.paste()
    assert argv() == ("--user=kim", "kim")
    application.clipboard().setText(" '{user}' [abc]")
    editor.paste()
    assert argv() == ("--user=kim", "kim", "{user}", "[abc]")
    editor.moveCursor(QTextCursor.Start)
    pos, _ = next(editor._objects())
    cursor = editor.textCursor()
    cursor.setPosition(pos)
    left = editor.cursorRect(cursor)
    cursor.setPosition(pos + 1)
    right = editor.cursorRect(cursor)
    assert right.left() > left.left() + 8
    point = left.center()
    point.setX((right.left() + left.left()) // 2)
    modal(application, lambda: QTest.mouseDClick(editor.viewport(), Qt.LeftButton, pos=point),
          ParameterEdit, lambda form: form.default.setText("lee"))
    assert argv() == ("--user=lee", "lee", "{user}", "[abc]")
    editor.undo()
    assert argv() == ("--user=kim", "kim", "{user}", "[abc]")
    dialog.reject()


def test_old_templates_import_into_explicit_slots(window):
    old = template(window.service)
    assert old.tokens[1].option == "-q"
    dialog = PresetDialog(window.service, old, parent=window)
    args = {"user": "kim", "queue": "alpha", "flag": "true"}
    assert dialog._candidate().bind(args).arguments == old.bind(args).arguments
    assert dialog._candidate().bind({"user": "kim"}).arguments == old.bind({"user": "kim"}).arguments
    dialog.reject()
    group = replace(make_preset(window.service.config, memory=True),
                    arguments=("[--q={q}", "-u", "{user}]", "{user}"),
                    parameters=(Parameter("q"), Parameter("user")))
    assert group.bind({"user": "a"}).arguments == ("a",)
    assert group.bind({"user": "a", "q": "b"}).arguments == ("--q=b", "-u", "a", "a")
    dialog = PresetDialog(window.service, group, parent=window)
    assert dialog._candidate().bind({"user": "a", "q": "b"}).arguments == ("--q=b", "-u", "a", "a")
    dialog.reject()


def test_literal_and_token_in_same_argument_across_process_and_metadata(window):
    s = window.service
    script = "import sys,json;print(json.dumps([dict(who=sys.argv[1],argc=len(sys.argv))]))"
    prefix = "한글/{user}/[abc]/"
    token = Chip((Parameter("user", required=True),))
    line = TokenCommand(('python -c "' + script + '" ' + prefix, token, "/{user}"))
    argv, definitions, slots = line.parse()
    preset = replace(make_preset(s.config, memory=True), arguments=argv[1:], parameters=definitions, tokens=slots)
    codec = WireCodec()
    assert codec.decode(codec.encode(preset)) == preset
    assert preset_from_dict(json.loads(json.dumps(preset_to_dict(preset)))) == preset
    s.save_preset(preset)
    raw = "a b '{user}' [ ]"
    s.collect(preset.id, parameters={"user": raw})
    assert s.query(preset.id, "select who, argc from source.host_inventory").rows == (
        (prefix + raw + "/{user}", 2),)
    with pytest.raises(CdwError):
        replace(preset, tokens=(ArgumentToken(1000, 0, "user"),))
    with pytest.raises(CdwError):
        replace(preset, tokens=(ArgumentToken(2, 0, "user", "-u"),))


def test_legacy_json_only_converts_declared_presets(window):
    document = preset_to_dict(make_preset(window.service.config, memory=True))
    document["arguments"] = ["[-q", "{queue}]", "{user}"]
    assert preset_from_dict(document).bind().arguments == tuple(document["arguments"])
    document["parameters"] = [{"name": "queue"}, {"name": "user", "required": True}]
    imported = preset_from_dict(document)
    assert len(imported.tokens) == 2
    assert imported.bind({"user": "kim"}).arguments == ("kim",)
    assert imported.bind({"user": "kim", "queue": "normal"}).arguments == ("-q", "normal", "kim")
    assert preset_from_dict(preset_to_dict(imported)) == imported


def test_collect_arguments_into_two_tables(application, window):
    s = window.service
    p = s.save_preset(template(s))
    page = window.page(PageId.SQL)
    page.refresh_presets(p.id)
    idle(application, window)
    for i, name in enumerate(("jobs1", "jobs2"), start=1):
        def fill(dialog):
            dialog.inputs.fields["user"].setText("user " + str(i))
            dialog.inputs.toggle.click()
            assert "user " + str(i) in dialog.inputs.preview.text()
            dialog.table.setText(name)
        modal(application, page.collect_button.click, ParameterDialog, fill)
        idle(application, window)
        assert page.result_tabs.count() == i, window.log_dialog.log_view.toPlainText()
        assert page.result_tabs.current_pane().current_result().rows[0][0] == "user " + str(i)
    assert {t.display_name: t.preset_id for t in s.workspace_tables()} == {"jobs1": p.id, "jobs2": p.id}
    assert s.query(p.id, "select who from source.jobs1").rows == (("user 1",),)
    assert page.schema_tree.topLevelItem(0).childCount() >= 2


def test_task_inputs_distinct_and_restored(window, tmp_path):
    s = window.service
    p = s.save_preset(template(s))
    picker = SourcePicker(s.tasks, None, window)
    picker.inputs.fields["user"].setText("Alice")
    picker.alias_edit.setText("a")
    picker._run()
    source = picker.selected()
    assert source.preset_id == p.id
    again = SourcePicker(s.tasks, source, window)
    assert again.inputs.fields["user"].text() == "Alice"
    again.reject()
    other = PlanSource("b", preset_id=p.id, parameters=(("user", "Bob"),))
    assert source.key != other.key
    plan = TaskPlan((source, other), manual=True, sql="select a.who, b.who from a cross join b")
    assert TaskPlan.from_dict(json.loads(json.dumps(plan.to_dict()))) == plan
    assert s.tasks.preview_plan(plan)[0].rows == (("Alice", "Bob"),)
    task = TaskDefinition("params", "Parameters", sys.executable,
        ("-c", "import sys; print(open(sys.argv[1], encoding='utf8').read())", "{input}"),
        str(tmp_path), dict(os.environ), TaskInputFormat.CDW_JSON, ",", ExecutionPolicy(10, 65536), plan=plan)
    s.tasks.save_task(task)
    assert s.tasks.get_task(task.id).plan == plan
    assert json.loads(s.tasks.run_task(task.id).stdout)["rows"] == [["Alice", "Bob"]]


def test_type_alignment_and_atomic_paste(application, window):
    pane = query(application, window, "select 1::tinyint n, date '2026-01-01' d")
    model = pane.source_model
    index = model.index(0, 0)
    editor = pane.view.itemDelegate().createEditor(pane.view, None, pane.proxy.index(0, 0))
    assert editor.alignment() & Qt.AlignRight
    editor.deleteLater()
    assert model.setData(index, "99")
    assert index.data(Qt.TextAlignmentRole) & Qt.AlignRight
    assert model.grid[0][0] == 99
    assert not model.setData(index, "128")
    assert not model.setData(index, "1.2")
    assert not model.setData(model.index(0, 1), "2026-02-29")
    before = model.grid
    with pytest.raises(CdwError):
        before.paste([["22", "2025-02-29"]], [0], [0])
    assert model.grid is before
    model.undo()
    assert not pane.dirty
