"""Context commands should behave like the button for the clicked target."""

from dataclasses import replace

import sys

from qtpy.QtCore import QPoint, Qt
from qtpy.QtWidgets import QTableWidgetItem

from cdw.domain.tasks import TaskDefinition, TaskInputFormat
from cdw.i18n import tr
from cdw.ui.command_editor import EnvironmentEditor
from cdw.ui.context_menu import Command, bind_rows
from cdw.ui.design.icons import IconName
from cdw.ui.pages.base import PageId
from cdw.ui.plan.editor import PlanEditor
from cdw.ui.widgets import CdwCommandMenu, CdwLineEdit, CdwListTable, CdwMessageBox, CdwPlainTextEdit
from test_result_workflow_ui import application, window
from test_task_plans import sources, sql_plan


def capture(monkeypatch, label=None):
    seen = []

    def choose(menu, _):
        actions = [a for a in menu.actions() if not a.isSeparator()]
        seen.append((menu.property("cdwCommandMenu"), {a.text(): a.isEnabled() for a in actions},
                     all(not a.icon().isNull() for a in actions)))
        return next((a for a in actions if a.text() == label), None)

    monkeypatch.setattr(CdwCommandMenu, "exec", choose)
    return seen


def request(view, row, col=0):
    pos = view.visualRect(view.model().index(row, col)).center()
    view.customContextMenuRequested.emit(pos)


def test_common_frame_and_native_editor_commands(application):
    for edit in (CdwLineEdit(), CdwPlainTextEdit()):
        edit.setReadOnly(True)
        menu = edit.createStandardContextMenu()
        menu.ensurePolished()
        assert menu.property("cdwCommandMenu")
        actions = {a.objectName(): a for a in menu.actions() if not a.isSeparator()}
        assert all(not a.icon().isNull() for a in actions.values())
        assert actions["edit-copy"].text().startswith(tr("sheet.copy"))
        assert not actions["edit-copy"].isEnabled()
        assert "edit-cut" not in actions or not actions["edit-cut"].isEnabled()
        menu.deleteLater()
        edit.deleteLater()


def test_sheet_headers_cells_and_tab_close_retains_edits(application, window, monkeypatch):
    tabs = window.page(PageId.SQL).result_tabs
    first = tabs.new_sheet()
    first.sheet_actions.append_row()
    second = tabs.new_sheet()
    application.processEvents()
    seen = capture(monkeypatch, tr("common.close"))
    request(second.view, 0)
    for header in (second.header, second.view.verticalHeader()):
        header.customContextMenuRequested.emit(QPoint(4, 4))
    questions = []
    monkeypatch.setattr(CdwMessageBox, "question", lambda *args: questions.append(args) or CdwMessageBox.No)
    bar = tabs.tabBar()
    bar.customContextMenuRequested.emit(bar.tabRect(tabs.indexOf(first)).center())
    assert len(seen) == 4 and all(frame and icons for frame, _, icons in seen)
    assert tr("sheet.copy") in seen[0][1]
    assert not seen[1][1][tr("sheet.left")]
    assert tr("sheet.above") in seen[2][1]
    assert tr("sheet.tab_name") in seen[3][1]
    assert not questions and tabs.indexOf(first) == -1
    assert first in tabs.retained() and first.dirty
    assert tabs.indexOf(second) >= 0
    assert not tabs.confirm_discard() and len(questions) == 1
    assert tabs.show_table(first) is first and tabs.currentWidget() is first
    assert first.dirty


def test_task_sources_steps_and_preview(application, window, sources, monkeypatch):
    plan = sql_plan(sources[:2], "SELECT * FROM jobs")
    ed = PlanEditor(window.service.tasks, plan, window.theme)
    ed.resize(900, 650)
    ed.show()
    application.processEvents()
    seen = capture(monkeypatch)
    ed.source_list.setCurrentRow(1)
    request(ed.source_list, 0)
    request(ed.step_list, 0)
    ed.preview.customContextMenuRequested.emit(QPoint(1, 1))
    assert ed.source_list.currentRow() == 0
    assert all(frame and icons for frame, _, icons in seen)
    assert seen[0][1][tr("common.edit")]
    assert not seen[1][1][tr("plan.up")] and not seen[1][1][tr("plan.down")]
    assert not seen[2][1][tr("sheet.copy")]
    assert not ed.inspect_timer.isActive()
    ed.close()
    ed.deleteLater()


def test_environment_multiselection_blank_area_and_undo(application, monkeypatch):
    editor = EnvironmentEditor()
    editor.load_environment({"FOO": "1", "BAR": "2"})
    view = editor.table
    view.selectAll()
    capture(monkeypatch, tr("sheet.copy"))
    request(view, 0)
    assert set(application.clipboard().text().splitlines()) == {"FOO\t1", "BAR\t2"}
    seen = capture(monkeypatch, tr("common.delete"))
    view.customContextMenuRequested.emit(QPoint(-1, -1))
    assert tr("common.delete") not in seen[0][1] and view.rowCount() == 2
    request(view, 1)
    assert view.rowCount() == 0
    editor.undo_button.click()
    assert view.rowCount() == 2
    editor.deleteLater()


def test_refresh_during_menu_cannot_retarget_command(application, monkeypatch):
    table = CdwListTable(["name"])
    table.setRowCount(1)
    item = QTableWidgetItem("a")
    item.setData(Qt.UserRole, "first")
    table.setItem(0, 0, item)
    calls = []
    bind_rows(table, lambda row: [Command("run", IconName.PLAY, lambda: calls.append(row))])

    def replace_target(menu, pos):
        item.setData(Qt.UserRole, "next")
        return menu.actions()[0]

    monkeypatch.setattr(CdwCommandMenu, "exec", replace_target)
    request(table, 0)
    assert not calls
    table.deleteLater()


def test_task_delete_prompts_for_clicked_task_and_respects_busy(application, window, monkeypatch):
    for name in ("first", "second"):
        window.service.tasks.save_task(TaskDefinition(name, name, sys.executable, ("-V",), None, {},
                                                      TaskInputFormat.NONE, ","))
    window.show_page(PageId.TASKS)
    page = window.page(PageId.TASKS)
    page.table.selectRow(0)
    prompts = []
    monkeypatch.setattr(CdwMessageBox, "question", lambda *args: prompts.append(args[-1]) or CdwMessageBox.No)
    seen = capture(monkeypatch, tr("common.delete"))
    request(page.table, 1)
    assert page.table.currentRow() == 1 and page.table.rowCount() == 2
    assert len(prompts) == 1 and page.table.item(1, 0).text() in prompts[0]
    page.set_busy(True)
    request(page.table, 0)
    assert not seen[-1][1][tr("common.delete")] and len(prompts) == 1
    page.set_busy(False)


def test_properties_tab_and_column_menu(application, window, monkeypatch):
    page = window.page(PageId.SQL)
    page.schema_action.trigger()
    prop = page.properties
    application.processEvents()
    seen = capture(monkeypatch, tr("schema.add_column"))
    request(prop.grid, 0, prop.grid.UNIQUE)
    assert prop.grid.rowCount() == 2 and prop.grid.frameWidth() == 0
    bar = page.result_tabs.tabBar()
    bar.customContextMenuRequested.emit(bar.tabRect(bar.currentIndex()).center())
    assert not seen[-1][1][tr("schema.apply")]
    assert tr("sheet.tab_name") not in seen[-1][1]
    assert all(frame and icons for frame, _, icons in seen)
    page.result_tabs.remove_properties(prop)
