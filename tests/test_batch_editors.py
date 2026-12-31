"""Exercise batch edits and ordered column selection through the visible Qt controls."""
from qtpy.QtCore import QPoint, Qt
from qtpy.QtTest import QTest

from cdw.domain.parameters import Parameter
from cdw.domain.schema import Column
from cdw.ui.command_editor import EnvironmentEditor
from cdw.ui.pages.base import PageId
from cdw.ui.parameters import ParameterEdit
from cdw.ui.sql_tools.dialog import StepDialog
from test_result_workflow_ui import application, window


def check_row(table, row, modifier=Qt.NoModifier):
    header = table.verticalHeader()
    y = header.sectionViewportPosition(row) + header.sectionSize(row) // 2
    QTest.mouseClick(header.viewport(), Qt.LeftButton, modifier, QPoint(header.box_width // 2, y))


def test_mapping_batch_actions_follow_selection_and_preserve_default(application, window):
    options = (("Running", "-r"), ("Pending", "-p"), ("Done", "-d"), ("All", "-a"))
    dialog = ParameterEdit(Parameter("status", kind="mapping", options=options, default="-p"), window)
    dialog.show()
    try:
        application.processEvents()
        editor = dialog.options
        table, tools = editor.table, editor.actions
        assert not tools.remove.isVisible()
        check_row(table, 0)
        check_row(table, 2)
        assert table.batch.selected() == (0, 2)
        assert tools.count.isVisible() and not tools.up.isEnabled()
        assert table.batch.all_box.checkState() == Qt.PartiallyChecked
        tools.down.click()
        assert table.batch.selected() == (1, 3)
        assert tuple(map(tuple, editor.values())) == (options[1], options[0], options[3], options[2])
        tools.remove.click()
        assert tuple(map(tuple, editor.values())) == (options[1], options[3])
        assert editor.default_value() == "-p"
        assert not tools.remove.isVisible()
        table.batch.all_box.click()
        assert table.batch.selected() == (0, 1)
        tools.remove.click()
        assert editor.default_value() == "" and table.rowCount() == 0
        tools.add.click()
        assert table.rowCount() == 1 and table.batch.all_box.isEnabled()
    finally:
        dialog.reject()


def test_environment_range_select_all_and_undo(application, window):
    editor = EnvironmentEditor(theme=window.theme)
    editor.load_environment(dict.fromkeys("ABCDE", "test"))
    editor.resize(720, 380)
    editor.show()
    try:
        application.processEvents()
        table, tools = editor.table, editor.row_actions
        check_row(table, 1)
        check_row(table, 3, Qt.ShiftModifier)
        assert table.selected_rows() == (1, 2, 3)
        tools.up.click()
        assert tuple(name for name, _ in table.snapshot()[1]) == tuple("BCDAE")
        tools.remove.click()
        assert tuple(editor.environment()) == ("A", "E")
        editor.undo_button.click()
        assert table.selected_rows() == (0, 1, 2)
        editor.undo_button.click()
        assert tuple(name for name, _ in table.snapshot()[1]) == tuple("ABCDE")
        table.batch.all_box.click()
        assert table.selected_rows() == tuple(range(5))
        table.batch.all_box.click()
        assert not table.selected_rows() and not tools.remove.isVisible()
        table.horizontalHeader().sectionClicked.emit(1)
        assert not tools.remove.isEnabled()
    finally:
        editor.close()


def test_schema_batch_protection_and_undo(application, window):
    page = window.page(PageId.SQL)
    page.schema_action.trigger()
    editor = page.properties
    grid, tools = editor.grid, editor.row_actions
    columns = (Column("id", "BIGINT", primary_key=True), Column("name", "VARCHAR"), Column("age", "BIGINT"))
    grid.load(columns, originals=columns)
    grid.batch.all_box.click()
    assert not tools.remove.isEnabled() and not tools.down.isEnabled()
    grid.remove_selected()
    assert grid.rowCount() == 3
    grid.load(columns)
    application.processEvents()
    check_row(grid, 0)
    check_row(grid, 2)
    tools.remove.click()
    assert [c.name for c in grid.columns()] == ["name"]
    editor.history(False)
    assert [c.name for c in grid.columns()] == ["id", "name", "age"]


def test_column_tags_preserve_order_and_drop_join_keys(application, window):
    schemas = {"jobs": {"id": "INTEGER"}, "users": dict.fromkeys(("id", "first,name", "age", "team"), "VARCHAR")}
    dialog = StepDialog("join", schemas, dict(input="jobs", name="out"), window, preparing=True)
    dialog.show()
    try:
        application.processEvents()
        picker = dialog.fields["columns"]
        assert picker.columns == ("first,name", "age", "team")
        choices = picker.choices
        for row in (2, 0, 1):
            pos = choices.visualRect(choices.model().index(row)).center()
            QTest.mouseClick(choices.viewport(), Qt.LeftButton, pos=pos)
            application.processEvents()
        assert picker.values() == ("team", "first,name", "age")
        tags = picker.tags
        pos = tags.visualRect(tags.model().index(0)).center()
        QTest.mouseClick(tags.viewport(), Qt.LeftButton, pos=pos)
        assert picker.values() == ("first,name", "age")
        dialog.fields["pairs"].rows[0][1].setCurrentText("age")
        assert picker.values() == ("first,name",)
        assert picker.columns == ("id", "first,name", "team")
        choices.setCurrentIndex(choices.model().index(1))
        QTest.keyClick(choices, Qt.Key_Space)
        assert not picker.values() and picker.empty.isVisible()
    finally:
        dialog.reject()


def test_duplicate_keys_reveal_matching_rule_only_for_multiple_keys(application, window):
    names = ("id", "host,name", "user")
    schemas = {"jobs": dict.fromkeys(names, "VARCHAR")}
    initial = dict(input="jobs", name="out", keys=["user", "id"], match="any")
    dialog = StepDialog("dedup", schemas, initial, window, preparing=True)
    dialog.show()
    try:
        application.processEvents()
        keys, match = dialog.fields["keys"], dialog.fields["match"]
        assert keys.values() == ("user", "id") and match.isVisible()
        keys.toggle("id")
        assert not match.isVisible() and "match" not in dialog.active.value()
        keys.toggle("host,name")
        step = dialog.active.value()
        assert step["keys"] == ["user", "host,name"] and step["match"] == "any"
    finally:
        dialog.reject()
