"""Path pickers inside command fields and parameter editors."""
from pathlib import Path

import pytest
from qtpy.QtCore import QTimer, Qt
from qtpy.QtTest import QTest

from cdw.domain.parameters import Parameter
from cdw.ui.parameters import ParameterEdit
from cdw.ui.preset_editor import PresetEditor
from cdw.ui.task_editor import TaskEditor
from cdw.ui.widgets import CdwFileDialog
from test_ui import application, desktop_service


@pytest.mark.parametrize("task", [False, True])
def test_workspace_picker_uses_current_path_and_preserves_input_on_cancel(application, desktop_service, tmp_path, task):
    editor = TaskEditor(desktop_service.tasks) if task else PresetEditor(desktop_service)
    if task:
        editor.tabs.setCurrentIndex(1)
    editor.show()
    application.processEvents()
    field = editor.cwd_edit
    button = field.action_button
    folder = tmp_path / "작업 폴더"
    folder.mkdir()
    field.setText(str(tmp_path))
    seen = []

    def choose(accept):
        picker = application.activeModalWidget()
        if not isinstance(picker, CdwFileDialog):
            return
        seen.append((picker.fileMode(), picker.testOption(CdwFileDialog.ShowDirsOnly),
                     Path(picker.directory().absolutePath())))
        if accept:
            picker.setDirectory(str(folder))
            picker.accept()
        else:
            picker.reject()

    try:
        assert button.isVisible() and not button.text() and not button.icon().isNull()
        assert button.geometry().right() == field.rect().right()
        assert field.textMargins().right() == button.width()
        for accept in (True, False):
            before = field.text()
            QTimer.singleShot(80, lambda: choose(accept))
            QTest.mouseClick(button, Qt.LeftButton)
            assert seen.pop() == (CdwFileDialog.Directory, True, Path(before))
            assert Path(field.text()) == folder
            if not accept:
                assert field.text() == before
    finally:
        editor.reject()


def test_parameter_default_switches_picker_and_restores_text_width(application, desktop_service, monkeypatch, tmp_path):
    parent = PresetEditor(desktop_service)
    editor = ParameterEdit(Parameter("input", kind="file"), parent)
    editor.show()
    application.processEvents()
    field = editor.default
    file = tmp_path / "sample data.txt"
    monkeypatch.setattr(CdwFileDialog, "getOpenFileName", lambda *_: (str(file), ""))
    monkeypatch.setattr(CdwFileDialog, "getExistingDirectory", lambda *_: str(tmp_path))
    try:
        assert field.action_button.isVisible()
        field.action_button.click()
        assert field.text() == str(file)
        editor.kind.setCurrentIndex(editor.kind.findData("text"))
        assert not field.action_button.isVisible() and not field.textMargins().right()
        assert field.text() == str(file)
        editor.kind.setCurrentIndex(editor.kind.findData("directory"))
        assert field.action_button.isVisible() and field.textMargins().right() > 0
        field.action_button.click()
        editor.submit_button.click()
        assert editor.parameter.kind == "directory" and editor.parameter.default == str(tmp_path)
    finally:
        editor.close()
        parent.close()
