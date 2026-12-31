"""Exercise actual registration/collection/query widgets, not mocked handlers."""

import json
import os
import shlex
import subprocess
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest
from qtpy.QtCore import QPoint, Qt, QTimer
from qtpy.QtGui import QFontDatabase
from qtpy.QtTest import QTest
from qtpy.QtWidgets import QApplication, QLabel, QLineEdit

from cdw.application.service import ApplicationService
from cdw.config import build_config
from cdw.domain.contracts import (
    CdwError, CommandMode, DuplicatePolicy, ErrorCode, KeyMatch, OutputFormat,
    Progress, RunState, StorageMode,
)
from cdw.i18n import tr
from cdw.desktop import DesktopService
from cdw.ui.command_editor import EnvironmentEditor
from cdw.ui.controller import Operation
from cdw.ui.main_window import MainWindow
from cdw.ui.pages.base import PageId
from cdw.ui.log_dialog import LogDialog
from cdw.ui.preset_editor import PresetEditor
from cdw.ui.rules_dialog import RulesDialog, RulesJsonDialog
from cdw.ui.widgets import CdwComboBox, CdwFileDialog, CdwLabel, CdwMenu, CdwTabWidget
from helpers import make_preset, stop_server


@pytest.fixture(scope="module")
def application():
    app = QApplication.instance() or QApplication([])
    # The Windows offscreen plugin does not enumerate system fonts.
    if os.name == "nt" and os.environ.get("QT_QPA_PLATFORM") == "offscreen":
        for filename in ("malgun.ttf", "malgunbd.ttf", "consola.ttf"):
            QFontDatabase.addApplicationFont(str(Path(os.environ["WINDIR"]) / "Fonts" / filename))
    yield app


def wait_idle(application, window):
    deadline = time.monotonic() + 15
    while window.controller.busy and time.monotonic() < deadline:
        application.processEvents()
        QTest.qWait(10)
    application.processEvents()
    assert not window.controller.busy, window.log_bar.message_label.text()


@pytest.fixture
def desktop_service(tmp_path):
    service = DesktopService(build_config(tmp_path))
    try:
        yield service
    finally:
        service.close()
        stop_server(service.config)


def test_exit_after_closing_preset_editor(tmp_path):
    """Exercise Python/Qt teardown in its own process, beyond the pytest Qt fixture."""
    program = """
import os
from qtpy.QtCore import QTimer
from qtpy.QtWidgets import QApplication
from cdw.__main__ import main
from cdw.ui.main_window import MainWindow
from cdw.ui.pages.base import PageId
from cdw.ui.preset_editor import PresetEditor
from cdw.ui.rules_dialog import RulesDialog, RulesJsonDialog

app = QApplication([])
os.environ["QT_API"] = "launcher-value"
opened = []
def close_editor():
    window = next(w for w in app.topLevelWidgets() if isinstance(w, MainWindow))
    dialog = window.page(PageId.SQL).editor
    opened.append(isinstance(dialog, PresetEditor) and
                  dialog.environment_editor.environment().get("QT_API") == "launcher-value")
    if dialog:
        dialog.reject()

def open_editor():
    window = next(w for w in app.topLevelWidgets() if isinstance(w, MainWindow))
    if window.controller.busy:
        QTimer.singleShot(50, open_editor)
        return
    window.show_page(PageId.SQL)
    QTimer.singleShot(100, close_editor)
    window.page(PageId.SQL).create_preset()
    QTimer.singleShot(200, window.close)

QTimer.singleShot(0, open_editor)
exit_code = main()
assert exit_code == 0 and opened == [True], (exit_code, opened)
"""
    try:
        result = subprocess.run([sys.executable, "-c", program, "--data-dir", str(tmp_path)],
                                capture_output=True, timeout=45, env=dict(os.environ, QT_QPA_PLATFORM="offscreen"))
        assert result.returncode == 0, result.stderr
    finally:
        stop_server(build_config(tmp_path))


@pytest.mark.parametrize("line", ["", '  "" --flag', 'tool "unfinished'])
def test_invalid_command_returns_to_command_tab_without_saving(application, tmp_path, line):
    service = ApplicationService(build_config(tmp_path))
    dialog = PresetEditor(service)
    try:
        dialog.show()
        dialog.name_edit.setText("invalid")
        dialog.command_edit.setText(line)
        dialog.tabs.setCurrentIndex(1)
        dialog.save_button.click()
        assert dialog.feedback.isVisible() and dialog.feedback.text()
        assert dialog.tabs.currentWidget() is dialog.command_page
        assert not service.list_presets()
    finally:
        dialog.close()
        service.close()


def test_command_line_quotes_and_literal_arguments_survive_edit(application, tmp_path):
    service = ApplicationService(build_config(tmp_path))
    dialog = PresetEditor(service)
    try:
        dialog.name_edit.setText("quoted_command")
        dialog.cwd_edit.setText(str(tmp_path))
        dialog.command_edit.setText(r'''"C:\Program Files\tool.exe" --label "two words" '한 글' "" #tag | $HOME''')
        dialog.save_button.click()
        preset = dialog.saved_preset
        assert preset.command.argv == (r"C:\Program Files\tool.exe", "--label", "two words", "한 글", "", "#tag", "|", "$HOME")
        assert preset.working_directory == str(tmp_path)
        reopened = PresetEditor(service, service.get_preset(preset.id))
        reopened.save_button.click()
        assert reopened.saved_preset == preset
    finally:
        dialog.close()
        service.close()


def test_launch_environment_isolated_and_ordered_for_remote_preview(application, desktop_service, monkeypatch):
    launch = {"Z_SITE": "first", "LSF_ENVDIR": "launch", "A_SITE": "last"}
    if "SystemRoot" in os.environ:
        launch["SystemRoot"] = os.environ["SystemRoot"]
    monkeypatch.setattr(application, EnvironmentEditor.LAUNCH_ENVIRONMENT, None, raising=False)
    EnvironmentEditor.set_launch_environment(application, launch)
    monkeypatch.setenv("LSF_ENVDIR", "modified")
    monkeypatch.setenv("CDW_ONLY", "gui")
    original = desktop_service.save_preset(replace(make_preset(desktop_service.config, memory=True),
                                                   environment={"ONLY_SAVED": "saved"}))
    dialog = PresetEditor(desktop_service, original)
    try:
        editor = dialog.environment_editor
        assert editor.environment() == {"ONLY_SAVED": "saved"}
        editor.capture_button.click()
        assert list(editor.environment().items()) == list(launch.items())
        assert editor.table.item(0, 0).text() == "A_SITE"
        dialog.command_edit.setText(
            f'''"{sys.executable}" -c "import os; print(os.environ['LSF_ENVDIR'], 'CDW_ONLY' in os.environ)"''')
        dialog.format_combo.setCurrentIndex(dialog.format_combo.findData(OutputFormat.TEXT))
        candidate = dialog._candidate(preview=True)
        assert desktop_service.preview(candidate).stdout.strip() == "launch False"
        assert dict(desktop_service.get_preset(original.id).environment) == {"ONLY_SAVED": "saved"}
        editor.table.removeRow(0)
        editor.add_variable()
        row = editor.table.rowCount() - 1
        editor.table.item(row, 0).setText("CUSTOM")
        editor.table.item(row, 1).setText("value")
        expected = {name: value for name, value in launch.items() if name != "A_SITE"}
        expected["CUSTOM"] = "value"
        desktop_service.save_preset(dialog._candidate())
        assert list(desktop_service.get_preset(original.id).environment.items()) == list(expected.items())
    finally:
        dialog.close()


def test_environment_history_edits_rows_and_recovers_refresh(application, monkeypatch):
    launch = {"Z": "last", "A": "first", "CDW_DB": "runtime"}
    monkeypatch.setattr(application, EnvironmentEditor.LAUNCH_ENVIRONMENT, launch, raising=False)
    editor = EnvironmentEditor()
    editor.show()
    application.processEvents()
    table = editor.table
    saved = {"C": "three", "A": "one", "B": "two"}
    try:
        editor.load_environment(saved)
        assert not any(b.isEnabled() for b in (editor.remove_button, editor.undo_button, editor.redo_button))
        table.setCurrentCell(1, 1)
        table.editItem(table.item(1, 1))
        QTest.keyClicks(table.findChild(QLineEdit), "updated")
        QTest.mouseClick(editor.undo_button, Qt.LeftButton)
        assert editor.environment() == saved and editor.redo_button.isEnabled()
        QTest.mouseClick(editor.redo_button, Qt.LeftButton)
        assert editor.environment()["B"] == "updated"
        table.setFocus()
        QTest.keyClick(table, Qt.Key_Z, Qt.ControlModifier)
        assert editor.environment() == saved
        QTest.keyClick(table, Qt.Key_Y, Qt.ControlModifier)
        assert editor.environment()["B"] == "updated"

        QTest.mouseClick(table.viewport(), Qt.LeftButton, Qt.NoModifier,
                         table.visualItemRect(table.item(0, 0)).center())
        QTest.mouseClick(table.viewport(), Qt.LeftButton, Qt.ControlModifier,
                         table.visualItemRect(table.item(2, 0)).center())
        editor.remove_button.click()
        assert editor.environment() == {"B": "updated"}
        editor.undo_button.click()
        assert list(editor.environment()) == list(saved)
        assert [table.item(i, 0).text() for i in range(3)] == ["A", "B", "C"]
        assert {i.row() for i in table.selectionModel().selectedRows()} == {0, 2}
        editor.redo_button.click()
        editor.undo_button.click()
        table.item(1, 0).setText("A")
        assert not editor.redo_button.isEnabled()
        with pytest.raises(ValueError):
            editor.environment()
        editor.capture_button.click()
        assert list(editor.environment().items()) == list(launch.items())
        editor.undo_button.click()
        assert table.item(1, 0).text() == "A"
        assert {i.row() for i in table.selectionModel().selectedRows()} == {0, 2}
        editor.undo_button.click()
        assert list(editor.environment().items()) == list(dict(saved, B="updated").items())
        editor.redo_button.click()
        editor.redo_button.click()
        assert list(editor.environment().items()) == list(launch.items())

        editor.load_environment(saved)
        assert not editor.undo_button.isEnabled() and not editor.redo_button.isEnabled()
        QTest.mouseClick(editor.add_button, Qt.LeftButton)
        QTest.mouseClick(editor.capture_button, Qt.LeftButton)
        editor.undo_button.click()
        assert table.rowCount() == 4 and table.item(3, 0).text() == ""
        editor.undo_button.click()
        assert editor.environment() == saved
        editor.redo_button.click()
        assert table.rowCount() == 4 and table.item(3, 0).text() == ""
    finally:
        editor.close()
        editor.deleteLater()


def test_registration_previews_real_output_and_saves_the_edited_environment(application, tmp_path, monkeypatch):
    monkeypatch.setenv("CDW_REMOVE_IN_DIALOG", "removed before collection")
    service = ApplicationService(build_config(tmp_path))
    dialog = PresetEditor(service)
    dialog.show()
    try:
        dialog.name_edit.setText("parsed_commands")
        labels = {label.text() for label in dialog.command.findChildren(QLabel)}
        assert tr("ui.preset_dialog.labels.table") not in labels
        assert tr("ui.preset_dialog.labels.timeout") not in labels
        assert tr("ui.preset_dialog.labels.output") not in labels
        dialog.infer_types_combo.setCurrentIndex(dialog.infer_types_combo.findData("strings"))
        assert dialog.findChildren(CdwTabWidget) == [dialog.tabs]
        assert [dialog.tabs.tabText(i) for i in range(dialog.tabs.count())] == [
            tr("collection.preset.command_tab"), tr("collection.preset.parsing_tab")]
        assert dialog.command_page.findChildren(CdwComboBox) == [dialog.environment_picker.combo]
        assert all(widget.isVisible() for widget in (dialog.command_edit, dialog.cwd_edit, dialog.environment_editor))
        dialog.command_edit.setText(f'''"{sys.executable}" -c "print('host,count\\nalpha,2\\nbeta,3')"''')
        dialog.cwd_edit.clear()
        assert not hasattr(dialog.command, "table_edit")
        environment = dialog.environment_editor
        assert environment.find_bar.isHidden() and environment.find_button.isVisible()
        headings = [label for label in dialog.command_page.findChildren(CdwLabel) if label.text() == "환경변수"]
        assert len(headings) == 1
        buttons = (environment.capture_button, environment.add_button, environment.remove_button,
                   environment.undo_button, environment.redo_button)
        assert [button.toolTip() for button in buttons] == ["새로고침", "추가", "삭제", "되돌리기", "다시 실행"]
        assert all(not b.text() and not b.icon().isNull() and b.accessibleName() == b.toolTip() for b in buttons)
        assert environment.toolbar.geometry().bottom() + 1 == environment.table.y()
        margins = environment.table.contentsMargins()
        style = environment.theme.current
        assert margins.top() == style.metric("radius")
        assert margins.left() == margins.right() == margins.bottom() == margins.top() + style.metric("border")
        assert environment.table._top_rule.pos() == environment.table.contentsRect().topLeft()
        assert environment.toolbar.width() == environment.table.width()
        title, refresh = headings[0], environment.capture_button
        assert title.mapTo(environment.toolbar, title.rect().center()).y() == refresh.mapTo(
            environment.toolbar, refresh.rect().center()).y()
        count = environment.table.rowCount()
        QTest.mouseClick(environment.add_button, Qt.LeftButton)
        assert environment.table.rowCount() == count + 1
        QTest.mouseClick(environment.capture_button, Qt.LeftButton)
        assert environment.table.rowCount() == count
        removed = next(row for row in range(environment.table.rowCount())
                       if environment.table.item(row, environment.NAME_COLUMN).text() == "CDW_REMOVE_IN_DIALOG")
        application.processEvents()
        environment.table.selectRow(removed)
        QTest.mouseClick(environment.remove_button, Qt.LeftButton)
        assert "CDW_REMOVE_IN_DIALOG" not in environment.environment()
        assert not hasattr(dialog, "storage") and not hasattr(dialog, "table_edit")
        QTest.mouseClick(dialog.preview_button, Qt.LeftButton)
        deadline = time.monotonic() + 10
        while dialog._preview_busy and time.monotonic() < deadline:
            application.processEvents()
            QTest.qWait(10)
        application.processEvents()
        assert not dialog._preview_busy
        assert dialog.tabs.currentWidget() is dialog.parsing_page
        assert dialog.preview_table.isVisible()
        model = dialog.preview_table.model()
        assert model.rowCount() == 2, dialog.feedback.text()
        assert model.headerData(0, Qt.Horizontal) == "host"
        assert dialog.preview_table.horizontalHeader().button_rect(0).isEmpty()
        dialog.preview_format.setCurrentIndex(dialog.preview_views.indexOf(dialog.raw_output))
        assert dialog.preview_views.currentWidget() is dialog.raw_output
        assert dialog.raw_output.toPlainText() == "host,count\nalpha,2\nbeta,3\n"
        assert service.list_presets() == [] and service.list_runs() == []
        QTest.mouseClick(dialog.save_button, Qt.LeftButton)
        preset = dialog.saved_preset
        assert preset is not None, dialog.feedback.text()
        assert preset.name == preset.table_name == "parsed_commands"
        assert preset.command.execution is None and preset.storage.mode is StorageMode.MEMORY
        assert preset.command.mode is CommandMode.DIRECT
        assert preset.executable == sys.executable
        assert preset.arguments == ("-c", "print('host,count\\nalpha,2\\nbeta,3')")
        assert "CDW_REMOVE_IN_DIALOG" not in preset.environment
        assert service.get_preset(preset.id) == preset
        service.collect(preset.id)
        assert service.query(preset.id, "SELECT * FROM source.parsed_commands").rows == (("alpha", "2"), ("beta", "3"))
    finally:
        dialog.close()
        application.processEvents()
        service.close()


def edit_rules(application, dialog, action):
    failures = []

    def edit():
        editor = application.activeModalWidget()
        try:
            assert isinstance(editor, RulesDialog)
            action(editor)
        except Exception as error:
            failures.append(error)
        finally:
            if isinstance(editor, RulesDialog) and editor.isVisible():
                editor.reject()

    QTimer.singleShot(80, edit)
    dialog.edit_rules_button.click()
    assert not failures, failures


def test_rules_json_editor_validates_and_saves_a_copy(application, tmp_path, monkeypatch):
    service = ApplicationService(build_config(tmp_path))
    dialog = PresetEditor(service)
    dialog.command_edit.setText("example")
    path = tmp_path / "rules.json"
    monkeypatch.setattr(CdwFileDialog, "getSaveFileName", lambda *args: (str(path), ""))
    try:
        rules = RulesDialog(dialog, None, .9, False)
        original = rules._read()
        rules.threshold.setValue(75)
        assert json.loads(rules._read())["min_match_ratio"] == .75
        rules.threshold.setValue(90)
        editor = RulesJsonDialog(rules, original)
        editor.editor.setPlainText("{")
        editor._save_as()
        assert not path.exists() and editor.feedback.text()
        editor.editor.setPlainText(original.replace('"priority": 30', '"priority": 31'))
        editor._save_as()
        assert editor.path == str(path) and '"priority": 31' in path.read_text(encoding="utf-8")
        assert rules._read() == original
        rules.close()

        def cancel(editor):
            editor.threshold.setValue(75)
            editor.reject()

        edit_rules(application, dialog, cancel)
        assert dialog._candidate(preview=True).parsing.min_match_ratio == .9
    finally:
        dialog.close()
        service.close()


def test_json_unit_rules_preview_and_collect_locally(application, desktop_service):
    dialog = PresetEditor(desktop_service)
    path = str(Path(__file__).resolve().parents[1] / "docs" / "units.example.json")
    dialog.name_edit.setText("unit_rules")
    dialog.command_edit.setText(f'''"{sys.executable}" -c "print('size\\n1m\\n10 MB\\n-\\nN/A\\nunknown' + '\\n2kb'*7)"''')
    dialog.show()
    try:
        dialog.tabs.setCurrentWidget(dialog.parsing_page)
        assert dialog.tabs.tabText(1) == tr("collection.preset.parsing_tab")
        assert dialog.infer_types_combo.count() == 2
        assert dialog.infer_types_combo.currentText() == "규칙 적용"
        assert not dialog.edit_rules_button.text() and not dialog.edit_rules_button.icon().isNull()
        assert dialog.edit_rules_button.toolTip() == dialog.edit_rules_button.accessibleName() == "규칙 수정"
        dialog.infer_types_combo.setCurrentIndex(1)
        assert dialog.infer_types_combo.currentText() == "문자열"
        assert not dialog.edit_rules_button.isEnabled()
        dialog.infer_types_combo.setCurrentIndex(0)
        assert dialog.edit_rules_button.isEnabled()

        def choose_file():
            picker = application.activeModalWidget()
            if isinstance(picker, CdwFileDialog):
                QTimer.singleShot(2000, picker, picker.reject)
                picker.setDirectory(str(Path(path).parent))
                picker.findChild(QLineEdit, "fileNameEdit").setText(Path(path).name)
                picker.accept()

        def set_file(editor):
            assert editor.threshold.isVisible() and not editor.rules_path_edit.isVisible()
            editor.source_combo.setCurrentIndex(1)
            assert editor.rules_path_edit.isVisible() and not editor.threshold.isVisible()
            editor.apply_button.click()
            assert editor.feedback.text() and editor.isVisible()
            QTimer.singleShot(100, choose_file)
            editor.rules_path_edit.action_button.click()
            assert Path(editor.rules_path_edit.text()) == Path(path)
            editor.mismatch_combo.setCurrentIndex(1)
            editor.apply_button.click()

        edit_rules(application, dialog, set_file)
        dialog.preview_button.click()
        deadline = time.monotonic() + 10
        while dialog._preview_busy and time.monotonic() < deadline:
            application.processEvents()
            time.sleep(.01)
        assert not dialog._preview_busy
        table = dialog.preview_table
        model = table.model()
        header = table.horizontalHeader()
        assert model.rowCount() == 12, dialog.feedback.text()
        assert model.headerData(0, Qt.Horizontal) == tr("units.type_header").format(column="size", type="kb")
        assert not model.headerData(0, Qt.Horizontal, Qt.ToolTipRole)
        assert not header.toolTip()
        assert header.button_rect(0).isValid()
        assert header.text_rect(0).right() < header.button_rect(0).left()
        assert model.index(2, 0).data() == "0.0"
        assert model.index(2, 0).data(Qt.TextAlignmentRole) == Qt.AlignRight | Qt.AlignVCenter
        assert model.index(3, 0).data() == model.index(4, 0).data() == "NULL"
        assert model.index(3, 0).data(Qt.ForegroundRole).name() == table.theme.current.colors["muted"].lower()
        assert table.property("cdwAttached") and table.alternatingRowColors()
        assert dialog.preview_panel.toolbar.geometry().bottom() + 1 == dialog.preview_views.y()
        assert tr("units.unmatched").format(count=1) in dialog.preview_status.text()
        dialog.save_button.click()
        saved = desktop_service.get_preset(dialog.saved_preset.id)
        assert saved.parsing.null_on_mismatch and Path(saved.parsing.unit_rules_path) == Path(path)
        desktop_service.collect(saved.id)
        assert desktop_service.query(saved.id, "SELECT * FROM source.unit_rules").rows == (
            (1000,), (10000,), (0,), (None,), (None,)) + ((2,),) * 7
        reopened = PresetEditor(desktop_service, saved)
        assert reopened._candidate() == saved
        reopened.infer_types_combo.setCurrentIndex(1)
        assert reopened._candidate().parsing.unit_rules_path is None
        reopened.close()
    finally:
        dialog.close()
        application.processEvents()


def test_value_mappings_reparse_preview_and_persist_locally(application, desktop_service, tmp_path):
    dialog = PresetEditor(desktop_service)
    dialog.name_edit.setText("mapped")
    dialog.cwd_edit.setText(str(tmp_path))
    program = "open('calls','a').write('x');print('id,mem,state,code\\n?,?,?,?\\n12,5Mbytes,RUN,007')"
    dialog.command_edit.setText(shlex.join((sys.executable, "-c", program)))
    dialog.show()

    def wait_preview():
        deadline = time.monotonic() + 10
        while dialog._preview_busy and time.monotonic() < deadline:
            QTest.qWait(20)
        QTest.qWait(260)
        assert not dialog._preview_busy and not dialog.feedback.text()

    def configure(editor):
        table = editor.mapping_table
        for i in range(4):
            editor.add_mapping.click()
            table.cellWidget(i, 2).setText("?")
        editor.apply_button.click()
        assert editor.isVisible() and editor.feedback.text()
        for row, name, kind in ((1, "mem", "zero"), (2, "state", "auto"), (3, "code", "string")):
            table.cellWidget(row, 0).setCurrentIndex(1)
            column = table.cellWidget(row, 1)
            assert column.isEnabled() and column.findText(name) >= 0
            column.setCurrentIndex(column.findText(name))
            action = table.cellWidget(row, 3)
            action.setCurrentIndex(action.findData(kind))
        table.cellWidget(2, 4).setText("미정")
        table.cellWidget(3, 4).setText("0")
        editor.apply_button.click()
        assert not editor.isVisible()

    try:
        dialog.preview_button.click()
        wait_preview()
        edit_rules(application, dialog, configure)
        wait_preview()
        expected = ((None, 0, "미정", "0"), (12, 5000, "RUN", "007"))
        assert dialog._preview_result.rows == expected
        assert (tmp_path / "calls").read_text() == "x"
        dialog.save_button.click()
        assert dialog.saved_preset is not None, dialog.feedback.text()
        saved = desktop_service.get_preset(dialog.saved_preset.id)
        reopened = PresetEditor(desktop_service, saved)
        reopened.show()

        def cancel_edit(editor):
            table = editor.mapping_table
            assert table.rules() == saved.parsing.value_mappings
            table.setCurrentCell(1, 2)
            editor.row_actions.remove.click()
            assert table.rowCount() == 3
            editor.reject()

        edit_rules(application, reopened, cancel_edit)
        assert reopened._candidate() == saved
        reopened.close()
        desktop_service.collect(saved.id)
        assert desktop_service.query(saved.id, "SELECT * FROM source.mapped").rows == expected
    finally:
        dialog.close()
        application.processEvents()


@pytest.mark.parametrize(("fmt", "raw"), [
    (OutputFormat.CSV, "id,duration\n001,1m\n003,2m"),
    (OutputFormat.JSON, '{"id":["001","003"],"duration":["1m","2m"]}'),
    (OutputFormat.NDJSON, '{"id":"001","duration":"1m"}\n{"id":"003","duration":"2m"}'),
])
def test_click_preview_header_retypes_cached_output_and_persists_by_name(application, desktop_service, tmp_path, fmt, raw):
    dialog = PresetEditor(desktop_service)
    dialog.name_edit.setText("manual")
    marker = tmp_path / "invocations.txt"
    dialog.cwd_edit.setText(str(tmp_path))
    dialog.format_combo.setCurrentIndex(dialog.format_combo.findData(fmt))
    assert dialog.infer_types_combo.itemText(1) == (tr("units.string") if fmt == OutputFormat.CSV else tr("units.original"))
    program = f"open('invocations.txt','a').write('x');print({raw!r})"
    dialog.command_edit.setText(shlex.join((sys.executable, "-c", program)))
    dialog.show()

    def wait_preview():
        deadline = time.monotonic() + 10
        while dialog._preview_busy and time.monotonic() < deadline:
            application.processEvents()
            time.sleep(.01)
        QTest.qWait(260)
        assert not dialog._preview_busy and not dialog.feedback.text()

    def select_string():
        menu = application.activePopupWidget()
        if isinstance(menu, CdwMenu):
            QTimer.singleShot(1500, menu, menu.close)
            action = next(a for a in menu.actions() if a.data() == "string")
            QTest.mouseClick(menu, Qt.LeftButton, pos=menu.actionGeometry(action).center())

    try:
        dialog.preview_button.click()
        wait_preview()
        assert dialog._preview_result.rows == ((1, 1000), (3, 2000))
        def change_ratio(editor):
            assert editor.threshold.value() == 90
            editor.threshold.setValue(75)
            editor.apply_button.click()

        edit_rules(application, dialog, change_ratio)
        wait_preview()
        assert dialog._preview_result.rows == ((1, 1000), (3, 2000))
        header = dialog.preview_table.horizontalHeader()
        QTimer.singleShot(100, select_string)
        QTest.mouseClick(header.viewport(), Qt.LeftButton, pos=QPoint(header.sectionSize(0) // 2, header.height() // 2))
        wait_preview()
        assert dialog._preview_result.rows[0] == ("001", 1000)
        dialog._set_column_type("duration", "unit:time")
        wait_preview()
        assert dialog._preview_result.rows == (("001", 60), ("003", 120))
        dialog.infer_types_combo.setCurrentIndex(1)
        wait_preview()
        assert dialog._preview_result.rows[0] == ("001", "1m")
        dialog.infer_types_combo.setCurrentIndex(0)
        wait_preview()
        assert dialog._preview_result.rows[0] == ("001", 60)
        assert marker.read_text() == "x"
        dialog.save_button.click()
        preset = desktop_service.get_preset(dialog.saved_preset.id)
        assert preset.parsing.column_types == {"id": "string", "duration": "unit:time"}
        assert preset.parsing.min_match_ratio == .75
        reopened = PresetEditor(desktop_service, preset)
        assert reopened._candidate() == preset
        reopened.close()
        desktop_service.collect(preset.id)
        assert desktop_service.query(preset.id, "SELECT * FROM source.manual").rows == (("001", 60), ("003", 120))
        assert marker.read_text() == "xx"
    finally:
        dialog.close()
        application.processEvents()


def test_data_edit_reports_load_error_then_opens_and_saves(application, desktop_service, monkeypatch):
    preset = desktop_service.save_preset(make_preset(desktop_service.config, memory=True))
    window = MainWindow(desktop_service)
    window.show()
    wait_idle(application, window)
    window.show_page(PageId.SQL)
    page = window.page(PageId.SQL)

    def missing(identifier):
        raise CdwError(ErrorCode.NOT_FOUND, identifier)

    opened = []

    def rename():
        dialog = window.page(PageId.SQL).editor
        if isinstance(dialog, PresetEditor):
            opened.append(dialog.original.id)
            dialog.name_edit.setText("renamed_inventory")
            QTest.mouseClick(dialog.save_button, Qt.LeftButton)
        if dialog and dialog.isVisible():
            dialog.reject()

    try:
        with monkeypatch.context() as patch:
            patch.setattr(desktop_service, "get_preset", missing)
            QTest.mouseClick(page.edit_button, Qt.LeftButton)
            assert window.log_dialog.isVisible()
            assert preset.id in window.log_dialog.log_view.toPlainText()
            window.log_dialog.close()
        QTest.mouseClick(page.edit_button, Qt.LeftButton)
        rename()
        wait_idle(application, window)
        assert opened == [preset.id]
        assert page.selected_preset_id == preset.id
        assert page.schema_tree.currentItem().text(1) == "renamed_inventory"
        assert desktop_service.get_preset(preset.id).name == "renamed_inventory"
    finally:
        window.close()
        application.processEvents()


def test_user_registers_collects_and_queries(application, desktop_service, monkeypatch):
    window = MainWindow(desktop_service)
    window.show()
    wait_idle(application, window)
    window.show_page(PageId.SQL)
    failures = []

    def register():
        dialog = window.page(PageId.SQL).editor
        try:
            assert isinstance(dialog, PresetEditor)
            preset = make_preset(dialog.service.config, memory=True)
            dialog.name_edit.setText(preset.name)
            dialog.command_edit.setText(shlex.join(preset.command.argv))
            dialog.cwd_edit.clear()
            dialog.environment_editor.load_environment(preset.environment)
            dialog.format_combo.setCurrentIndex(dialog.format_combo.findData(OutputFormat.JSON))
            if os.environ.get("CDW_CAPTURE_DIR"):
                directory = Path(os.environ["CDW_CAPTURE_DIR"])
                directory.mkdir(parents=True, exist_ok=True)
                dialog.grab().save(str(directory / "preset.png"))
            QTest.mouseClick(dialog.save_button, Qt.LeftButton)
        except Exception as exc:
            failures.append(exc)
            if dialog:
                dialog.reject()

    try:
        QTest.mouseClick(window.page(PageId.SQL).new_button, Qt.LeftButton)
        register()
        assert not failures, failures
        wait_idle(application, window)
        assert window.page(PageId.SQL).selected_preset_id
        selected = window.service.get_preset(window.page(PageId.SQL).selected_preset_id)
        assert window.page(PageId.SQL).schema_tree.currentItem().text(1) == selected.name
        QTest.mouseClick(window.page(PageId.SQL).collect_button, Qt.LeftButton)
        wait_idle(application, window)
        assert "5행 저장" in window.log_dialog.log_view.toPlainText(), window.log_dialog.log_view.toPlainText()
        assert window.page(PageId.SQL).schema_tree.topLevelItemCount() == 1
        page = window.page(PageId.SQL)
        assert not page.sql_editor.toPlainText()
        assert page.result_tabs.current_pane().source_model.rowCount() == 5
        page.schema_tree.sql_requested.emit(page.schema_tree.collected[selected.qualified_table])
        assert page.sql_editor.toPlainText() == f"SELECT * FROM memory.source.{selected.table_name};"
        QTest.mouseClick(window.page(PageId.SQL).query_button, Qt.LeftButton)
        wait_idle(application, window)
        assert window.page(PageId.SQL).result_tabs.current_pane().source_model.rowCount() == 5
        window.page(PageId.SQL).sql_editor.setPlainText("SELECT hostname, cpu_percent, memory_percent, status FROM source.host_inventory ORDER BY cpu_percent DESC")
        QTest.mouseClick(window.page(PageId.SQL).query_button, Qt.LeftButton)
        wait_idle(application, window)
        assert window.page(PageId.SQL).result_tabs.current_pane().current_result().rows[0] == ("rhel-db-01", 67.2, 79.4, "warning")
        capture = os.environ.get("CDW_CAPTURE_DIR")
        if capture:
            directory = Path(capture)
            directory.mkdir(parents=True, exist_ok=True)
            assert window.grab().save(str(directory / "workspace.png"))
            QTest.mouseClick(window.log_bar, Qt.LeftButton)
            application.processEvents()
            assert window.log_dialog.grab().save(str(directory / "logs.png"))
            window.log_dialog.close()
            window.show_page(PageId.HOME)
            application.processEvents()
            assert window.grab().save(str(directory / "home.png"))
            window.show_page(PageId.SQL)
        # Editing another sheet must not overwrite its own SQL draft.
        submitted_from = page.result_tabs.current_pane()
        page.sql_editor.setPlainText("DELETE FROM host_inventory")
        QTest.mouseClick(window.page(PageId.SQL).query_button, Qt.LeftButton)
        wait_idle(application, window)
        deleted = page.result_tabs.current_pane()
        assert deleted.dirty and deleted.source_model.rowCount() == 0
        page.undo_button.click()
        assert deleted.source_model.rowCount() == 5 and not deleted.dirty
        assert len(window.service.query(window.page(PageId.SQL).selected_preset_id,
                                        "SELECT * FROM source.host_inventory").rows) == 5
        assert deleted is not submitted_from
        assert not page.sql_editor.toPlainText() and not page.query_button.isEnabled()
        page.result_tabs.setCurrentWidget(submitted_from)
        assert page.sql_editor.toPlainText() == "DELETE FROM host_inventory"
        assert page.query_button.isEnabled()
    finally:
        wait_idle(application, window)
        window.close()
        application.processEvents()


def test_log_bar_opens_live_log_and_preserves_it_when_reopened(application, desktop_service):
    window = MainWindow(desktop_service)
    window.show()
    wait_idle(application, window)
    bar = window.log_bar
    dialog = window.log_dialog
    try:
        window.log("첫 번째 실행\n상세 기록")
        QTest.mouseClick(bar, Qt.RightButton)
        assert not dialog.isVisible()
        # Both edges, the message, and the otherwise empty bar are clickable.
        for point in (QPoint(1, bar.height() // 2),
                      window.log_bar.message_label.mapTo(bar, window.log_bar.message_label.rect().center()),
                      QPoint(bar.width() - 2, bar.height() // 2)):
            QTest.mouseClick(bar, Qt.LeftButton, pos=point)
            application.processEvents()
            assert dialog.isVisible()
            assert not dialog.isModal()
            assert "첫 번째 실행\n상세 기록" in dialog.log_view.toPlainText()
            QTest.keyClick(dialog, Qt.Key_Escape)
            assert not dialog.isVisible()

        for key in (Qt.Key_Return, Qt.Key_Space):
            bar.setFocus()
            QTest.keyClick(bar, key)
            assert dialog.isVisible()
            QTest.mouseClick(dialog.close_button, Qt.LeftButton)
            assert not dialog.isVisible()

        QTest.mouseClick(bar, Qt.LeftButton)
        window.log("두 번째 실행")
        assert "두 번째 실행" in dialog.log_view.toPlainText()
        assert window.log_bar.message_label.text() == "두 번째 실행"
        QTest.mouseClick(bar, Qt.LeftButton)
        assert window.findChildren(LogDialog) == [dialog]
        assert dialog.log_view.isReadOnly()
    finally:
        wait_idle(application, window)
        window.close()
        application.processEvents()
    assert not dialog.isVisible()


def test_file_action_inside_input_opens_picker_and_preserves_text_on_cancel(application, desktop_service):
    from cdw.ui.database_dialogs import SaveDatabaseDialog
    dialog = SaveDatabaseDialog(desktop_service)
    dialog.show()
    application.processEvents()
    original = dialog.destination.path_edit.text()
    failures = []
    def cancel_picker():
        picker = application.activeModalWidget()
        try:
            assert isinstance(picker, CdwFileDialog)
        except Exception as exc:
            failures.append(exc)
        finally:
            if picker is not None:
                picker.reject()
    try:
        button = dialog.destination.path_edit.action_button
        assert not button.text() and not button.icon().isNull()
        assert button.toolTip() == button.accessibleName() == tr("common.choose")
        assert button.parentWidget() is dialog.destination.path_edit
        assert dialog.destination.path_edit.rect().contains(button.geometry())
        QTimer.singleShot(100, cancel_picker)
        QTest.mouseClick(button, Qt.LeftButton)
        assert not failures
        assert dialog.destination.path_edit.text() == original
        if capture := os.environ.get("CDW_CAPTURE_DIR"):
            directory = Path(capture)
            directory.mkdir(parents=True, exist_ok=True)
            assert dialog.grab().save(str(directory / "cdw-integrated-file-field.png"))
    finally:
        dialog.close()
        application.processEvents()


@pytest.mark.parametrize("close_window", [False, True])
def test_preview_cancel_ignores_late_success_and_waits_for_worker(application, tmp_path, monkeypatch, close_window):
    service = ApplicationService(build_config(tmp_path))
    dialog = PresetEditor(service, make_preset(service.config, memory=True))
    started, cancelled, release = threading.Event(), threading.Event(), threading.Event()

    def slow_preview(candidate, cancel):
        started.set()
        if cancel.wait(5):
            cancelled.set()
        release.wait(5)
        return object()  # A late result must never reach the preview renderer.

    monkeypatch.setattr(service, "preview", slow_preview)
    dialog.show()
    try:
        dialog.preview_button.click()
        assert started.wait(3)
        if close_window:
            dialog.close()
        else:
            QTest.qWait(dialog.busy_overlay.DELAY_MS + 100)
            assert dialog.busy_overlay.isVisible()
            assert dialog.busy_overlay.cancel_button.isVisible()
            QTest.mouseClick(dialog.busy_overlay.cancel_button, Qt.LeftButton)
            assert dialog.busy_overlay.status.text() == tr("busy.cancel")
        assert cancelled.wait(3)
        assert dialog.isVisible() and dialog._preview_busy and not dialog.save_button.isEnabled()
        release.set()
        deadline = time.monotonic() + 5
        while dialog._preview_busy and time.monotonic() < deadline:
            QTest.qWait(10)
        assert not dialog.busy_overlay.isVisible()
        assert not dialog._preview_busy and dialog._preview_result is None
        assert dialog.isVisible() is (not close_window)
        if not close_window:
            assert dialog.save_button.isEnabled() and dialog.preview_button.isVisible()
            assert dialog.feedback.text()
    finally:
        release.set()
        dialog.close()
        application.processEvents()
        service.close()


def test_literal_unique_column_names_belong_to_schema(application, desktop_service, tmp_path):
    import duckdb
    from cdw.ui.database_dialogs import SaveDatabaseDialog
    from cdw.domain.schema import Column, TableSchema
    from cdw.domain.contracts import UniqueKey

    names = ('host, name', 'role "A" & type')
    data = json.dumps([dict.fromkeys(names, "one"), dict.fromkeys(names, "one")])
    preset = replace(make_preset(desktop_service.config, memory=True),
                     arguments=("-c", f"print({data!r})"))
    desktop_service.save_preset(preset)
    assert desktop_service.collect(preset.id).total_rows == 2
    snapshot = desktop_service.query_workspace(preset.id, f"SELECT * FROM {preset.qualified_table}")
    path = desktop_service.create_database(tmp_path / "items.duckdb")
    schema = TableSchema("sample", tuple(Column(name, "VARCHAR") for name in names),
                         keys=UniqueKey(names, KeyMatch.ALL))
    desktop_service.save_schema(path, schema)
    dialog = SaveDatabaseDialog(desktop_service)
    dialog.show()
    try:
        dialog.destination.path_edit.setText(path)
        dialog.destination.load()
        from test_task_plans import wait_for
        wait_for(lambda: not dialog.destination.busy)
        combo = dialog.destination.conflict_combo
        assert combo.isVisible() and combo.currentData() == DuplicatePolicy.ERROR
        combo.setCurrentIndex(combo.findData(DuplicatePolicy.IGNORE))
        dialog._save()
        assert dialog.schema.keys.unique_columns == names
        assert dialog.target.duplicate_policy == DuplicatePolicy.IGNORE
        desktop_service.upload_result(snapshot.id, dialog.target, revision=dialog.schema.revision)
        with duckdb.connect(path, read_only=True) as db:
            assert db.execute("SELECT * FROM sample").fetchall() == [("one", "one")]
        assert desktop_service.collect(preset.id).total_rows == 2
    finally:
        desktop_service.release_result(snapshot.id)
        dialog.close()


def test_upload_rejects_unmanaged_or_missing_files(application, desktop_service, tmp_path):
    from cdw.ui.database_dialogs import SaveDatabaseDialog
    dialog = SaveDatabaseDialog(desktop_service)
    path = tmp_path / "sample.duckdb"
    dialog.destination.path_edit.setText(str(path))
    from test_task_plans import wait_for
    dialog._save()
    wait_for(lambda: not dialog.destination.busy)
    assert dialog.feedback.text() and not path.exists()
    desktop_service.create_database(path)
    dialog._save()
    wait_for(lambda: not dialog.destination.busy)
    assert dialog.feedback.text() == tr("schema.empty")
    assert not dialog.destination.table_combo.count()
    assert not hasattr(dialog.destination, "write")
    dialog.close()


def test_busy_overlay_blocks_content_and_restores_input_on_cancel(application, desktop_service, monkeypatch):
    cancelled = threading.Event()
    release = threading.Event()

    def slow_query(preset_id, sql, cancel, *, sheets):
        if cancel.wait(5):
            cancelled.set()
        release.wait(5)
        raise CdwError(ErrorCode.CANCELLED)

    monkeypatch.setattr(desktop_service, "run_editor_sql", slow_query)
    window = MainWindow(desktop_service)
    window.show()
    try:
        wait_idle(application, window)
        window.show_page(PageId.SQL)
        page = window.page(PageId.SQL)
        page.sql_editor.setPlainText("SELECT 42")
        page.sql_editor.setFocus()
        overlay = window.busy_overlay
        page.run_query()
        assert not overlay.isVisible()
        home = window.nav_buttons[PageId.HOME]
        QTest.mouseClick(home, Qt.LeftButton)
        assert page.isVisible()
        QTest.qWait(overlay.DELAY_MS + 100)
        assert overlay.isVisible() and overlay.cancel_button.isVisible()
        assert overlay.status.text() == tr("busy.query")
        assert overlay.spinner.percent is None
        assert overlay.hint.text() == "잠시만 기다려 주세요"
        stack = [overlay.spinner, overlay.status, overlay.hint, overlay.cancel_button]
        for upper, lower in zip(stack, stack[1:]):
            assert upper.geometry().bottom() < lower.geometry().top()
            assert abs(upper.geometry().center().x() - lower.geometry().center().x()) <= 1
        window.resize(1070, 700)
        QTest.qWait(100)
        assert overlay.geometry() == window.contentsRect()
        assert window.childAt(home.mapTo(window, home.rect().center())) is overlay
        triggered = []
        page.query_shortcut.activated.connect(lambda: triggered.append(True))
        QTest.keyClick(page.sql_editor, Qt.Key_Return, Qt.ControlModifier)
        QTest.mouseClick(home, Qt.LeftButton)
        assert page.isVisible() and not triggered
        QTest.keyClick(overlay, Qt.Key_Escape)
        assert cancelled.wait(2)
        assert overlay.status.text() == tr("busy.cancel") and not overlay.cancel_button.isVisible()
        release.set()
        wait_idle(application, window)
        assert not overlay.isVisible() and page.sql_editor.hasFocus()
        QTest.mouseClick(home, Qt.LeftButton)
        assert window.page(PageId.HOME).isVisible()
    finally:
        release.set()
        window.controller.cancel()
        wait_idle(application, window)
        window.close()


def test_busy_overlay_tracks_saving_and_does_not_flash_after_completion(application, desktop_service, monkeypatch):
    release = threading.Event()

    def saving(preset_id, cancel, report):
        report(Progress("run", RunState.SAVING, "saving"))
        release.wait(5)
        raise CdwError(ErrorCode.STORAGE_FAILED)

    monkeypatch.setattr(desktop_service, "collect", saving)
    window = MainWindow(desktop_service)
    window.show()
    try:
        wait_idle(application, window)
        overlay = window.busy_overlay
        assert window.controller.collect("preset")
        QTest.qWait(overlay.DELAY_MS + 100)
        assert overlay.isVisible() and overlay.status.text() == tr("run.saving")
        assert overlay.spinner.percent == 75
        assert not overlay.cancel_button.isVisible()
        QTest.keyClick(overlay, Qt.Key_Escape)
        assert not window.controller.state.cancellation_requested
        release.set()
        wait_idle(application, window)
        assert not overlay.isVisible() and window.log_dialog.isVisible()
        window.log_dialog.close()
        assert window.controller.submit(Operation.CONTEXT, lambda: [])
        wait_idle(application, window)
        QTest.qWait(overlay.DELAY_MS + 80)
        assert not overlay.isVisible()
    finally:
        release.set()
        wait_idle(application, window)
        window.close()


def test_environment_find_navigates_occurrences_and_retains_selection(application):
    editor = EnvironmentEditor()
    values = {"SITE": "서울", "WORKDIR": "/opt/site/site2", "PATH": "/bin"}
    editor.load_environment(values)
    editor.show()
    table, bar = editor.table, editor.find_bar
    try:
        editor.activateWindow()
        table.setFocus()
        QTest.qWait(50)
        table.selectRow(2)
        QTest.keyClick(table, Qt.Key_F, Qt.ControlModifier)
        assert bar.query.hasFocus()
        QTest.keyClicks(bar.query, "site")
        assert bar.count.text() == "1/3" and table.currentRow() == 1
        assert all(not table.isRowHidden(i) for i in range(3))
        QTest.keyClick(bar.query, Qt.Key_Return, Qt.ShiftModifier)
        assert bar.count.text() == "3/3" and table.currentRow() == 2
        QTest.keyClick(bar.query, Qt.Key_Return)
        assert bar.count.text() == "1/3" and table.selected_rows() == (2,)
        bar.query.word.click()
        assert bar.count.text() == "1/2"
        bar.query.case.click()
        assert bar.count.text() == "1/1" and table.currentColumn() == 1
        bar.query.case.click()
        bar.selection.click()
        assert bar.count.text() == "1/1" and table.selected_rows() == (2,)
        table.clearSelection()
        assert not bar.hits and not bar.replace_all.isEnabled()
        bar.selection.click()
        bar.query.setText("서울")
        assert bar.count.text() == "1/1"
        assert editor.environment() == values and not table.history.canUndo()
        QTest.keyClick(bar.query, Qt.Key_Escape)
        assert bar.isHidden() and not table.itemDelegate().matches
        editor.find_button.click()
        assert bar.query.hasFocus()
        editor.add_button.click()
        assert bar.isHidden() and table.rowCount() == 4 and table.currentRow() == 3
    finally:
        editor.close()


def test_environment_replacement_undo_regex_and_selection(application):
    editor = EnvironmentEditor()
    values = {"DIR": "😀/bin1/bin2", "OTHER": "bin3", "bin4": "other"}
    editor.load_environment(values)
    editor.show()
    table, bar = editor.table, editor.find_bar
    try:
        editor.activateWindow()
        table.setFocus()
        QTest.qWait(50)
        QTest.keyClick(table, Qt.Key_H, Qt.ControlModifier)
        assert bar.replacement.isVisible()
        bar.query.regex.click()
        bar.query.setText("[")
        assert bar.count.text() == tr("find.invalid") and not bar.replace_one.isEnabled()
        bar.query.setText(r"bin(\d)")
        bar.replacement.setText("lib$1")
        assert bar.count.text() == "1/4"
        table.selectRow(0)
        bar.selection.click()
        assert bar.count.text() == "1/2"
        bar.replace_one.click()
        assert editor.environment()["DIR"] == "😀/lib1/bin2" and bar.count.text() == "1/1"
        bar.replace_all.click()
        assert editor.environment() == {**values, "DIR": "😀/lib1/lib2"}
        editor.undo_button.click()
        assert editor.environment()["DIR"] == "😀/lib1/bin2"
        editor.undo_button.click()
        assert editor.environment() == values
        bar.selection.click()
        bar.replace_all.click()
        assert editor.environment() == {"DIR": "😀/lib1/lib2", "OTHER": "lib3", "lib4": "other"}
        assert not bar.hits
        editor.undo_button.click()
        assert editor.environment() == values and not table.history.canUndo()
        assert bar.count.text() == "1/4"
        editor.redo_button.click()
        assert not bar.hits
        editor.load_environment({"DIR": "/bin7"})
        assert bar.count.text() == "1/1"
        bar.query.setText("^")
        assert bar.count.text() == "1/2" and bar.query.hasFocus()
        bar.next.click()
        assert bar.count.text() == "2/2" and bar.query.hasFocus()
        table.viewport().grab()
        bar.replacement.setText("root")
        bar.replace_one.click()
        assert editor.environment() == {"DIR": "root/bin7"}
        bar.toggle.click()
        assert not bar.replacement.isVisible()
        bar.dismiss.click()
        assert bar.isHidden()
    finally:
        editor.close()
