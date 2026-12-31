from dataclasses import replace
import json
import os
import sys

import pytest
from qtpy.QtCore import Qt
from qtpy.QtGui import QTextCursor
from qtpy.QtTest import QTest
from qtpy.QtWidgets import QStyle, QStyleOptionButton

from cdw.domain.appearance import AppearanceSettings
from cdw.domain.contracts import CdwError, ExecutionPolicy
from cdw.domain.schedules import WorkflowDefinition, WorkflowRunState
from cdw.domain.tasks import TaskDefinition, TaskInputFormat
from cdw.domain.parameters import KINDS, ArgumentToken, Parameter
from cdw.domain.serialization import preset_to_dict, preset_from_dict
from cdw.infrastructure.server_wire import WireCodec
from cdw.ui.preset_inputs import Chip, TokenCommand, format_command_line, split_arguments
from cdw.domain.plans import PlanSource, TaskPlan
from cdw.ui.pages.base import PageId
from cdw.ui.parameters import ParameterDialog, ParameterEdit
from cdw.ui.plan.sources import SourcePicker
from cdw.ui.preset_editor import PresetEditor
from helpers import make_preset
from test_task_plans import wait_for
from test_result_workflow_ui import application, idle, modal, query, window


def template(service):
    program = "import json,sys;print(json.dumps([dict(who=sys.argv[1],argc=len(sys.argv))]))"
    user = Parameter("user", required=True)
    queue = Parameter("queue")
    flag = Parameter("flag", kind="checkbox", checked="-r")
    return replace(make_preset(service.config, memory=True),
                   arguments=("-c", program, "", "", ""), parameters=(user, queue, flag),
                   tokens=(ArgumentToken(2, 0, user.id), ArgumentToken(3, 0, queue.id, "-q "),
                           ArgumentToken(4, 0, flag.id)))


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
    dialog = PresetEditor(window.service, theme=window.theme)
    dialog.show()
    dialog.name_edit.setText("tokens")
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
        form.option.setText("-q ")
        form.required.setChecked(False)
    modal(application, editor.action_button.click, ParameterEdit, queue)
    def status(form):
        form.name.setText("status")
        form.kind.setCurrentIndex(form.kind.findData("mapping"))
        label, value = form.options.rows[0]
        label.setText("Running")
        value.setText("-r")
        form.mapping_default.setCurrentText("Running")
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
    reopened = PresetEditor(window.service, stored, theme=window.theme)
    reopened.show()
    assert reopened._candidate().bind({"queue": "{status}"}).arguments == (*literals, "-q", "{status}", "-r")
    reopened.reject()


def test_prefix_spacing_is_explicit_and_survives_editing(application, window):
    dialog = PresetEditor(window.service, theme=window.theme)
    dialog.show()
    editor = dialog.command_edit
    editor.setText("tool")

    def add(form):
        form.name.setText("user")
        form.option.setText("-u")
        form.default.setText("all")
        form.required.setChecked(False)

    try:
        modal(application, editor.action_button.click, ParameterEdit, add)
        assert editor.text() == "tool -uuser"
        assert dialog._candidate(preview=True).bind().arguments == ("-uall",)
        for prefix, expected in (("-u ", ("-u", "a b")), ("--user=", ("--user=a b",))):
            pos, _ = next(editor._objects())
            modal(application, lambda: editor.edit_parameter(pos), ParameterEdit,
                  lambda form: form.option.setText(prefix))
            preset = dialog._candidate(preview=True)
            assert preset.bind({"user": "a b"}).arguments == expected
            assert preset.bind({"user": ""}).arguments == ()
            editor.load(preset_from_dict(json.loads(json.dumps(preset_to_dict(preset)))))
            assert editor.text() == "tool " + prefix + "user"
            assert dialog._candidate(preview=True).tokens[0].option == prefix
        with pytest.raises(ValueError):
            replace(preset.tokens[0], option="-u all")
    finally:
        dialog.reject()


def test_default_picker_switches_between_time_path_and_text(application, window):
    dialog = ParameterEdit(Parameter("clock", kind="time", default="10:11:12.345678+09:00"), window)
    dialog.show()
    try:
        field = dialog.default
        assert field.action_button.isVisible()
        field.action_button.click()
        picker = application.activePopupWidget()
        assert picker.calendar is None
        picker.clock[0].setCurrentIndex(13)
        picker.apply_button.click()
        assert field.text() == "13:11:12.345678+09:00"
        dialog.kind.setCurrentIndex(dialog.kind.findData("file"))
        assert field.action_button.isVisible() and field.kind == "file"
        dialog.kind.setCurrentIndex(dialog.kind.findData("text"))
        assert field.action_button.isHidden() and not field.textMargins().right()
    finally:
        dialog.reject()


def test_mapping_default_follows_row_changes(application, window):
    param = Parameter("mode", kind="mapping", options=(("전체", "-a"), ("실행", "-u all -r")),
                      default="-u all -r")
    dialog = ParameterEdit(param, window)
    dialog.show()
    try:
        assert tuple(dialog.kind.itemData(i) for i in range(dialog.kind.count())) == KINDS
        assert dialog.mapping_default.currentText() == "실행"
        dialog.options.rows[1][1].setText('-q "long queue"')
        dialog.options.select(1)
        dialog.options.actions.up.click()
        assert dialog.mapping_default.currentIndex() == 1
        dialog.options.select(1)
        dialog.options.actions.remove.click()
        assert dialog.mapping_default.currentText() == "실행"
        assert dialog.options.default_value() == '-q "long queue"'
        dialog.kind.setCurrentIndex(dialog.kind.findData("text"))
        assert not dialog.options.isVisible()
        dialog.kind.setCurrentIndex(dialog.kind.findData("mapping"))
        assert dialog.options.rows[0][1].text() == '-q "long queue"'
        dialog.submit_button.click()
        assert dialog.result()
        edited = dialog.parameter
        assert edited.resolve(edited.default) == ("-q", "long queue")
    finally:
        dialog.close()


def test_mapping_dropdown_runs_registered_options_in_collection_and_task(application, window):
    service = window.service
    dialog = PresetEditor(service, theme=window.theme)
    editor = dialog.command_edit
    editor.setText("tool")
    dialog.show()
    option = '-u all -q "long queue" -r'

    def add(form):
        form.name.setText("status")
        form.kind.setCurrentText("인자 매핑")
        form.required.setChecked(False)
        label, value = form.options.rows[0]
        label.setText("전체 실행")
        value.setText(option)
        form.options.add_button.click()
        label, value = form.options.rows[1]
        label.setText("대기 중")
        value.setText("-p")
        form.mapping_default.setCurrentText("대기 중")
        label.setText("대기")
        assert form.mapping_default.currentText() == "대기"

    try:
        modal(application, editor.action_button.click, ParameterEdit, add)
        candidate = dialog._candidate(preview=True)
        assert candidate.bind().arguments == ("-p",)
        param = candidate.parameters[0]
        with pytest.raises(ValueError):
            replace(param, options=(("오류", '"broken'),), default="")
        with pytest.raises(CdwError):
            candidate.bind({"status": "-unregistered"})
        script = "import json,sys;print(json.dumps([dict(args='|'.join(sys.argv[1:]))]))"
        saved = service.save_preset(replace(make_preset(service.config, memory=True),
                                     arguments=("-c", script, ""), parameters=(param,),
                                     tokens=(replace(candidate.tokens[0], index=2),)))
        preset = service.get_preset(saved.id)
        assert preset == saved
        picker = ParameterDialog(preset, window, table="jobs")
        field = picker.inputs.fields["status"]
        assert field.currentText() == "대기" and field.currentData() == "-p"
        field.setCurrentIndex(0)
        assert picker.inputs.bind()[2].arguments == ("-c", script)
        field.setCurrentText("전체 실행")
        assert split_arguments(picker.inputs.preview.toPlainText())[3:] == ("-u", "all", "-q", "long queue", "-r")
        values, _, bound = picker.inputs.bind()
        assert bound.command.argv == split_arguments(picker.inputs.preview.toPlainText())
        service.collect(preset.id, parameters=values)
        expected = (("-u|all|-q|long queue|-r",),)
        assert service.query(preset.id, "select args from source.host_inventory").rows == expected
        picker.reject()
        source = SourcePicker(service.tasks, None, window)
        source.alias_edit.setText("jobs")
        source.inputs.fields["status"].setCurrentText("전체 실행")
        source._run()
        selected = source.selected()
        again = SourcePicker(service.tasks, selected, window)
        assert again.inputs.fields["status"].currentText() == "전체 실행"
        again.reject()
        assert service.tasks.preview_plan(TaskPlan((selected,), ()))[0].rows == expected
    finally:
        dialog.reject()


def test_editor_delete_undo_and_clipboard(application, window):
    dialog = PresetEditor(window.service, theme=window.theme)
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


def test_literal_and_token_in_same_argument_across_process_and_metadata(window):
    s = window.service
    script = "import sys,json;print(json.dumps([dict(who=sys.argv[1],argc=len(sys.argv))]))"
    prefix = "한글/{user}/[abc]/"
    token = Chip(Parameter("user", required=True))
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
        replace(preset, tokens=(ArgumentToken(1000, 0, token.parameter.id),))
    with pytest.raises(CdwError):
        replace(preset, tokens=(ArgumentToken(2, 0, token.parameter.id, "-u"),))


@pytest.mark.parametrize("task", [False, True])
def test_mapping_omission_and_quoted_single_value(application, window, task):
    base = template(window.service)
    user, queue, flag = base.parameters
    user = replace(user, kind="mapping", options=(("모두", "all"),))
    queue = replace(queue, kind="mapping", default="normal",
                    options=(("일반", "normal"), ("전달 안 함", "literal"), ("장기", '"long queue"')))
    preset = window.service.save_preset(replace(base, parameters=(user, queue, flag)))
    dialog = (SourcePicker(window.service.tasks, None, window) if task
              else ParameterDialog(preset, window, table="jobs"))
    dialog.show()
    application.processEvents()
    try:
        inputs = dialog.inputs
        required, optional = inputs.fields["user"], inputs.fields["queue"]
        assert required.currentIndex() == -1 and required.placeholderText() == "선택하세요"
        assert required.count() == 1 and required.findData("") == -1
        with pytest.raises(CdwError):
            inputs.bind()
        required.setCurrentIndex(0)
        assert inputs.bind()[2].arguments[2:] == ("all", "-q", "normal")
        optional.setCurrentText("장기")
        assert inputs.bind()[2].arguments[2:] == ("all", "-q", "long queue")
        assert split_arguments(inputs.preview.toPlainText())[-3:] == ("all", "-q", "long queue")
        assert optional.itemText(0) == "전달 안 함" and not optional.itemIcon(0).isNull()
        optional.setCurrentIndex(0)
        values, _, bound = inputs.bind()
        assert values[queue.id] == "" and bound.arguments[2:] == ("all",)
        assert "전달 안 함" not in inputs.preview.toPlainText()
        assert optional.property("cdwChoiceHint")
        optional.setCurrentIndex(optional.findData("literal"))
        assert not optional.property("cdwChoiceHint") and optional.itemIcon(optional.currentIndex()).isNull()
        assert inputs.bind()[2].arguments[2:] == ("all", "-q", "literal")
    finally:
        dialog.reject()


def assert_checkbox_alignment(box, edit):
    option = QStyleOptionButton()
    box.initStyleOption(option)
    mark = box.style().subElementRect(QStyle.SE_CheckBoxIndicator, option, box)
    # The center of an empty line edit's cursor rectangle is the placeholder origin.
    cursor = edit.cursorRect()
    text_x = edit.mapToGlobal(cursor.topLeft()).x() + cursor.width() // 2
    assert box.mapToGlobal(mark.topLeft()).x() == text_x
    return mark


def test_parameter_editor_checks_align_with_field_text(application, window):
    dialog = ParameterEdit(None, window)
    dialog.show()
    try:
        for kind, box, title in (("text", dialog.required, "필수"), ("checkbox", dialog.initial, "기본값")):
            dialog.kind.setCurrentIndex(dialog.kind.findData(kind))
            application.processEvents()
            label = dialog.form.labelForField(box)
            assert label.isVisible() and label.text() == box.accessibleName() == title
            assert label.geometry().right() < box.x() and not box.text()
            assert box.isVisible() and box.height() == label.height()
            mark = assert_checkbox_alignment(box, dialog.name)
            checked = box.isChecked()
            QTest.mouseClick(box, Qt.LeftButton, pos=mark.center())
            assert box.isChecked() != checked
    finally:
        dialog.reject()


def test_argument_checkbox_centers_on_label_at_each_scale(application, window):
    dialog = ParameterDialog(template(window.service), window, table="jobs")
    dialog.show()
    box = dialog.inputs.fields["flag"]
    label = dialog.inputs.scroll.widget().layout().labelForField(box)
    try:
        for scale, size in ((1.0, 10), (1.25, 13), (0.8, 8)):
            window.theme.set_preferences(AppearanceSettings(ui_scale=scale, font_size=size))
            application.processEvents()
            dialog.inputs.scroll.ensureWidgetVisible(box)
            mark = assert_checkbox_alignment(box, dialog.inputs.fields["queue"])
            assert mark.width() == mark.height() == round(16 * scale)
            assert box.height() == label.height() >= window.theme.current.metric("control_height")
            # Odd row heights allow half a pixel of rounding.
            center = box.y() + mark.y() + mark.height() / 2
            assert abs(center - (label.y() + label.height() / 2)) <= 0.5
            checked = box.isChecked()
            QTest.mouseClick(box, Qt.LeftButton, pos=mark.center())
            assert box.isChecked() != checked
    finally:
        dialog.reject()


@pytest.mark.parametrize("task", [False, True])
def test_argument_labels_and_command_fit_when_resized(application, window, task):
    preset = template(window.service)
    title = "조회할 사용자 이름 긴 항목입니다"
    preset = window.service.save_preset(replace(
        preset, parameters=(replace(preset.parameters[0], label=title), *preset.parameters[1:])))
    dialog = (SourcePicker(window.service.tasks, None, window) if task
              else ParameterDialog(preset, window, table="jobs"))
    dialog.show()
    try:
        inputs = dialog.inputs
        view = inputs.preview
        name = dialog.alias_edit if task else dialog.table
        user = inputs.fields["user"]
        label = inputs.scroll.widget().layout().labelForField(user)
        assert label.text().endswith("…") and user.accessibleName() == title
        assert label.required and label.accessibleDescription() == user.accessibleDescription() == "필수"
        assert not inputs.scroll.widget().layout().labelForField(inputs.fields["queue"]).required
        inputs.extra_edit.setText("한글 sample Query10 " * 60)
        for scale, size in ((1.0, 10), (1.25, 13), (0.8, 8)):
            window.theme.set_preferences(AppearanceSettings(ui_scale=scale, font_size=size))
            dialog.resize(round(700 * scale), 1)
            QTest.qWait(60)
            assert len({w.mapToGlobal(w.rect().topLeft()).x() for w in
                        (name, user, inputs.fields["queue"], inputs.fields["flag"], inputs.extra_edit)}) == 1
            assert view.visibleRegion().boundingRect() == view.rect()
            assert not view.horizontalScrollBar().isVisible()
            assert view.verticalScrollBar().maximum() > 0
            for pos in (0, view.verticalScrollBar().maximum()):
                view.verticalScrollBar().setValue(pos)
                QTest.qWait(25)
                last = view.cursorForPosition(view.viewport().rect().bottomLeft())
                assert view.cursorRect(last).bottom() < view.viewport().height()
        inputs.extra_edit.clear()
        QTest.qWait(25)
        assert not view.viewportMargins().bottom()
    finally:
        dialog.reject()


@pytest.mark.parametrize("table", [None, "jobs"])
def test_only_argument_rows_scroll_and_command_stays_visible(application, window, table):
    params = tuple(Parameter(f"arg{i}", kind="integer", required=i == 0) for i in range(24))
    preset = replace(template(window.service), executable="example", arguments=("",) * len(params),
                     parameters=params, tokens=tuple(ArgumentToken(i, 0, p.id, f"--arg{i} ")
                                                     for i, p in enumerate(params)))
    dialog = ParameterDialog(preset, window, table=table)
    dialog.show()
    application.processEvents()
    try:
        inputs = dialog.inputs
        bar = inputs.scroll.verticalScrollBar()
        assert bar.maximum() > 0
        assert inputs.preview.toPlainText() == "example --arg0 <arg0>"
        inputs.fields["arg0"].setText("bad")
        dialog.submit_button.click()
        application.processEvents()
        assert dialog.isVisible() and dialog.feedback.text()
        assert inputs.preview.toPlainText() == "example --arg0 <arg0>"
        inputs.fields["arg0"].setText("42")
        command_position = inputs.preview.mapToGlobal(inputs.preview.rect().topLeft())
        if table:
            table_position = dialog.table.mapToGlobal(dialog.table.rect().topLeft())
            assert table_position.y() < inputs.scroll.mapToGlobal(inputs.scroll.rect().topLeft()).y()
        bar.setValue(bar.maximum())
        inputs.fields["arg23"].setText("7")
        application.processEvents()
        assert inputs.preview.mapToGlobal(inputs.preview.rect().topLeft()) == command_position
        assert inputs.preview.isVisible() and inputs.preview.toPlainText() == "example --arg0 42 --arg23 7"
        assert not inputs.fields["arg23"].visibleRegion().isEmpty()
        assert inputs.fields["arg0"].visibleRegion().isEmpty()
        if table:
            assert dialog.table.mapToGlobal(dialog.table.rect().topLeft()) == table_position
        dialog.submit_button.click()
        assert dialog.result() and inputs.preview.toPlainText() == format_command_line(dialog.bound.command.argv)
    finally:
        dialog.close()


def test_collect_split_button_runs_defaults_or_opens_settings(application, window, monkeypatch):
    service = window.service
    base = template(service)
    p = service.save_preset(replace(base, parameters=(replace(base.parameters[0], default="default"),
                                                      *base.parameters[1:])))
    page = window.page(PageId.SQL)
    page.refresh_presets(p.id)
    idle(application, window)
    arrow = page.collect_options_button
    assert arrow.isVisible() and arrow.isEnabled() and not arrow.text() and arrow.toolTip()
    assert page.collect_button.geometry().right() + 1 == arrow.x()
    with monkeypatch.context() as patch:
        patch.setattr(ParameterDialog, "exec", lambda *_: pytest.fail("unexpected settings dialog"))
        page.collect_button.setFocus()
        QTest.mouseClick(page.collect_button, Qt.LeftButton)
        assert not arrow.isEnabled()
        assert window.focusWidget() is not page.fold_button
        idle(application, window)
    assert page.result_tabs.current_pane().current_result().rows == (("default", 2),)
    assert window.focusWidget() is page.result_tabs.current_pane().view

    def fill(dialog):
        dialog.inputs.fields["user"].setText("me")
        dialog.inputs.extra_edit.setText('-o "all delimiter=\'^\'"')
        assert split_arguments(dialog.inputs.preview.toPlainText())[-3:] == ("me", "-o", "all delimiter='^'")
        dialog.table.setText("custom")

    page.fold_button.click()
    application.processEvents()
    arrow.setFocus()
    modal(application, arrow.click, ParameterDialog, fill)
    idle(application, window)
    assert page.sql_editor.height() == 0
    assert window.focusWidget() is page.result_tabs.current_pane().view
    assert service.query(p.id, "select * from source.custom").rows == (("me", 4),)
    assert service.get_preset(p.id) == p


def test_extra_arguments_without_slots_and_task_source_edits(application, window):
    service = window.service
    code = "import json,sys; print(json.dumps([dict(value='|'.join(sys.argv[1:]))]))"
    p = service.save_preset(replace(make_preset(service.config), arguments=("-c", code, "base")))
    page = window.page(PageId.SQL)
    page.refresh_presets(p.id)
    idle(application, window)
    extra = ("-o", "all delimiter='^'", "", "{x}", "$var", "a b", "한글", 'a"b')
    text = format_command_line(extra)
    assert split_arguments(text) == extra

    def fill(dialog):
        assert dialog.inputs.scroll is None and dialog.inputs.extra_edit.isVisible()
        dialog.inputs.extra_edit.setText('"unfinished')
        dialog.submit_button.click()
        assert dialog.isVisible() and dialog.feedback.text()
        dialog.inputs.extra_edit.setText(text)
        dialog.table.setText("command_result")

    modal(application, page.collect_options_button.click, ParameterDialog, fill)
    idle(application, window)
    expected = "|".join(("base", *extra))
    assert service.query(p.id, "select * from source.command_result").rows == ((expected,),)

    picker = SourcePicker(service.tasks, None, window)
    picker.alias_edit.setText("a")
    picker.inputs.extra_edit.setText(text)
    picker.submit_button.click()
    source = picker.selected()
    assert source.extra_arguments == extra
    again = SourcePicker(service.tasks, source, window)
    assert split_arguments(again.inputs.extra_edit.text()) == extra
    again.alias_edit.setText("b")
    again.inputs.extra_edit.setText('"bad')
    again.submit_button.click()
    assert not again.result() and again.feedback.text()
    again.inputs.extra_edit.setText('"two words"')
    again.submit_button.click()
    other = again.selected()
    assert other.key != source.key and other.extra_arguments == ("two words",)
    plan = TaskPlan((source, other), (dict(kind="sql", name="joined", input="a",
                                         sql="select a.value, b.value from a cross join b"),))
    assert TaskPlan.from_dict(json.loads(json.dumps(plan.to_dict()))) == plan
    assert service.tasks.preview_plan(plan)[0].rows == ((expected, "base|two words"),)
    assert service.get_preset(p.id) == p


@pytest.mark.parametrize("with_default", [False, True])
def test_quick_collect_ignores_working_table_selection(application, window, with_default):
    service = window.service
    preset = service.save_preset(make_preset(service.config))
    if with_default:
        service.collect(preset.id)
    service.collect(preset.id, table_name="alternate")
    before = {t.display_name: t.updated_at for t in service.workspace_tables()}
    page = window.page(PageId.SQL)
    page.refresh_presets(preset.id)
    idle(application, window)
    page.table_tree.setCurrentItem(page.table_tree.collected["memory.source.alternate"])
    page.collect_button.click()
    idle(application, window)
    after = {t.display_name: t.updated_at for t in service.workspace_tables()}
    expected = preset.name + ("_2" if with_default else "")
    assert after.keys() - before.keys() == {expected}
    assert all(after[k] == v for k, v in before.items())
    assert page.result_tabs.current_pane().source_alias == expected


def test_collect_arguments_into_two_tables(application, window):
    s = window.service
    p = s.save_preset(template(s))
    page = window.page(PageId.SQL)
    page.refresh_presets(p.id)
    idle(application, window)
    for i, name in enumerate(("jobs1", "jobs2"), start=1):
        def fill(dialog):
            assert dialog.inputs.preview.isVisible() and dialog.inputs.preview.isReadOnly()
            assert "<user>" in dialog.inputs.preview.toPlainText()
            dialog.inputs.fields["user"].setText("user " + str(i))
            assert "user " + str(i) in dialog.inputs.preview.toPlainText()
            dialog.table.setText(name)
        modal(application, page.collect_button.click, ParameterDialog, fill)
        idle(application, window)
        assert page.result_tabs.count() == i, window.log_dialog.log_view.toPlainText()
        assert page.result_tabs.current_pane().current_result().rows[0][0] == "user " + str(i)
    assert {t.display_name: t.preset_id for t in s.workspace_tables()} == {"jobs1": p.id, "jobs2": p.id}
    assert s.query(p.id, "select who from source.jobs1").rows == (("user 1",),)
    assert not page.schema_tree.preset_items[p.id].childCount()
    assert len(page.table_tree.collected) == 2


def test_task_inputs_distinct_and_restored(application, window, tmp_path):
    s = window.service
    p = s.save_preset(template(s))
    picker = SourcePicker(s.tasks, None, window)
    picker.inputs.fields["user"].setText("Alice")
    picker.inputs.extra_edit.setText('-q "long queue"')
    picker.alias_edit.setText("a")
    picker._run()
    source = picker.selected()
    assert source.preset_id == p.id
    again = SourcePicker(s.tasks, source, window)
    assert again.inputs.fields["user"].text() == "Alice"
    assert again.inputs.extra_edit.text() == '-q "long queue"'
    again.reject()
    other = PlanSource("b", preset_id=p.id, parameters=((p.parameters[0].id, "Bob"),))
    assert source.key != other.key
    plan = TaskPlan((source, other), (dict(kind="sql", name="joined", input="a",
                                           sql="select a.who, b.who, a.argc from a cross join b"),))
    assert TaskPlan.from_dict(json.loads(json.dumps(plan.to_dict()))) == plan
    assert s.tasks.preview_plan(plan)[0].rows == (("Alice", "Bob", 4),)
    task = TaskDefinition("params", "Parameters", sys.executable,
        ("-c", "import sys; print(open(sys.argv[1], encoding='utf8').read())", "{input}"),
        str(tmp_path), dict(os.environ), TaskInputFormat.CDW_JSON, ",", ExecutionPolicy(10, 65536), plan=plan)
    saved = s.tasks.save_task(task)
    assert saved.plan.sources[1].parameters == ((p.parameters[0].id, "Bob"),)
    workflow = s.schedules.save_workflow(WorkflowDefinition("nightly", "Nightly", task.id))
    user_id = p.parameters[0].id
    assert [dict(src.parameters)[user_id] for src in saved.plan.sources] == ["Alice", "Bob"]
    dialog = PresetEditor(s, p, theme=window.theme)
    dialog.show()
    editor = dialog.command_edit
    pos, _ = next(editor._objects())
    modal(application, lambda: editor.edit_parameter(pos), ParameterEdit, lambda f: f.name.setText("owner"))
    dialog.save_button.click()
    assert dialog.saved_preset, dialog.feedback.text()
    renamed = s.get_preset(p.id)
    assert renamed.parameters[0].name == "owner"
    assert renamed.parameters[0].id == user_id
    assert s.tasks.get_task(task.id) == saved
    again = SourcePicker(s.tasks, saved.plan.sources[0], window)
    assert again.inputs.fields["owner"].text() == "Alice"
    again.reject()
    assert s.tasks.preview_plan(saved.plan, refresh=True)[0].rows == (("Alice", "Bob", 4),)
    assert json.loads(s.tasks.run_task(task.id).stdout)["rows"] == [["Alice", "Bob", 4]]
    s.schedules.start_server()
    run_id = s.schedules.run_workflow(workflow.id)
    wait_for(lambda: s.schedules.get_run(run_id).finished_at)
    record = s.schedules.get_run(run_id)
    assert record.state == WorkflowRunState.SUCCEEDED, record.details
    assert json.loads(record.stdout)["rows"] == [["Alice", "Bob", 4]]


def test_id_conflicts_and_deleted_inputs(window):
    p = template(window.service)
    user, queue, flag = p.parameters
    assert len({user.id, queue.id, flag.id}) == 3
    with pytest.raises(CdwError):
        replace(p, parameters=(user, replace(queue, id=user.id), flag))
    with pytest.raises(CdwError):
        p.bind({user.id: "a", "user": "b"})
    fresh = Parameter("user")
    replacement = replace(p, parameters=(fresh, queue, flag),
                          tokens=(replace(p.tokens[0], parameter_id=fresh.id), *p.tokens[1:]))
    with pytest.raises(CdwError):
        replacement.bind({user.id: "a"})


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
