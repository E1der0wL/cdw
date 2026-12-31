"""The user's tab → filter → share/save/task workflow through actual Qt controls."""

import csv
import io
import json
import os
import sys
import time
import weakref
from unittest.mock import patch
from pathlib import Path

import duckdb
import pytest
from qtpy.QtCore import QEvent, QPoint, Qt, QTimer
from qtpy.QtGui import QFontDatabase
from qtpy.QtTest import QTest
from qtpy.QtWidgets import QApplication, QLabel, QTabBar

from cdw.config import build_config
from cdw.domain.appearance import AppearanceSettings, ThemeMode
from cdw.domain.contracts import CdwError, ErrorCode, ExecutionPolicy
from cdw.domain.filtering import ColumnFilter, FilterOperator
from cdw.domain.tasks import TaskDefinition, TaskInputFormat
from cdw.domain.workspace import ExportFormat
from cdw.desktop import DesktopService
from cdw.ui.design.icons import IconName
from cdw.ui.main_window import MainWindow
from cdw.ui.pages.base import PageId
from cdw.ui.preset_delete import CatalogDeleteDialog
from cdw.ui.result_actions import ChooseTaskDialog, ExportResultDialog
from cdw.ui.result_tabs import ResultTab
from cdw.ui.widgets import CdwLineEdit, CdwMenu, CdwMessageBox, CdwSectionSplitter
from helpers import make_preset, stop_server


@pytest.fixture(scope="module")
def application():
    app = QApplication.instance() or QApplication([])
    if os.name == "nt" and os.environ.get("QT_QPA_PLATFORM") == "offscreen":
        for filename in ("malgun.ttf", "malgunbd.ttf", "consola.ttf"):
            QFontDatabase.addApplicationFont(str(Path(os.environ["WINDIR"]) / "Fonts" / filename))
    return app


def idle(app, window):
    deadline = time.monotonic() + 20
    while window.controller.busy and time.monotonic() < deadline:
        app.processEvents()
        QTest.qWait(10)
    app.processEvents()
    assert not window.controller.busy, window.log_dialog.log_view.toPlainText()


@pytest.fixture
def window(application, tmp_path):
    service = DesktopService(build_config(tmp_path))
    window = None
    try:
        window = MainWindow(service)
        window.show()
        idle(application, window)
        window.show_page(PageId.SQL)
        yield window
    finally:
        try:
            if window is not None:
                idle(application, window)
                tabs = window.page(PageId.SQL).result_tabs
                for editor in tabs.properties_tabs():
                    tabs.remove_properties(editor)
                for pane in tabs.findChildren(ResultTab):
                    pane.editing = False
                    pane.source_model.finish()
                # Failed tests can leave an editor dirty. Never hang CI in a teardown-only prompt.
                with patch.object(CdwMessageBox, "question", return_value=CdwMessageBox.Yes):
                    window.close()
                application.processEvents()
        finally:
            service.close()
            stop_server(service.config)


def query(app, window, sql):
    window.show_page(PageId.SQL)
    window.page(PageId.SQL).sql_editor.setPlainText(sql)
    before = window.page(PageId.SQL).result_tabs.count()
    QTest.mouseClick(window.page(PageId.SQL).query_button, Qt.LeftButton)
    idle(app, window)
    assert window.page(PageId.SQL).result_tabs.count() == before + 1, window.log_dialog.log_view.toPlainText()
    assert window.log_bar.message_label.text().endswith("SQL 조회 완료")
    return window.page(PageId.SQL).result_tabs.current_pane()


def modal(app, action, dialog_type, fill):
    errors = []

    def complete():
        dialog = app.activeModalWidget()
        try:
            assert isinstance(dialog, dialog_type)
            fill(dialog)
            QTest.mouseClick(dialog.submit_button, Qt.LeftButton)
            assert not dialog.isVisible(), dialog.feedback.text()
        except Exception as exc:
            errors.append(exc)
            if dialog:
                dialog.reject()

    QTimer.singleShot(30, complete)
    action()
    assert not errors, errors


def capture(app, widget, name):
    if folder := os.environ.get("CDW_CAPTURE_DIR"):
        app.processEvents()
        path = Path(folder)
        path.mkdir(parents=True, exist_ok=True)
        assert widget.grab().save(str(path / f"{name}.png"))


def test_tabs_filter_share_edit_and_task_round_trip(application, window, tmp_path):
    preset = window.service.save_preset(make_preset(window.service.config))
    window.page(PageId.SQL).refresh_presets(preset.id)
    idle(application, window)
    QTest.mouseClick(window.page(PageId.SQL).collect_button, Qt.LeftButton)
    idle(application, window)
    sql = "SELECT hostname, cpu_percent, memory_percent, status FROM source.host_inventory"
    first = window.page(PageId.SQL).result_tabs.current_pane()
    second = query(application, window, sql)
    assert [window.page(PageId.SQL).result_tabs.tabText(i) for i in range(2)] == ["host_inventory", "host_inventory_2"]
    assert first is not second and first.source_model.rowCount() == second.source_model.rowCount() == 5
    root = window.page(PageId.SQL).schema_tree.topLevelItem(0)
    assert root.text(1) == "프리셋"
    assert root.child(0).text(1) == "host_inventory"
    assert not root.child(0).childCount()
    assert window.page(PageId.SQL).table_tree.topLevelItem(0).text(1) == "host_inventory"

    # Use the column's real button and popup rather than setting a proxy filter.
    QTest.mouseClick(second.header.viewport(), Qt.LeftButton, pos=second.header.button_rect(1).center())
    popup = second.filter_popup
    popup.operator_combo.setCurrentIndex(popup.operator_combo.findData(FilterOperator.GREATER_EQUAL.value))
    popup.lower_edit.setText("30")
    QTest.mouseClick(popup.apply_button, Qt.LeftButton)
    second.open_filter(1)
    QTest.mouseClick(second.filter_popup.descending_button, Qt.LeftButton)
    expected = ("rhel-db-01", "rhel-app-02", "rhel-log-01")
    assert tuple(row[0] for row in second.current_result().rows) == expected
    assert len(first.current_result().rows) == 5
    second.view.setCurrentIndex(second.proxy.index(0, 0))
    # Finish popup teardown and queued focus/layout changes before the next click.
    application.processEvents()

    # Choose the actual share menu action; copying includes the whole filtered table.
    errors = []
    def copy_from_menu():
        menu = application.activePopupWidget()
        try:
            assert isinstance(menu, CdwMenu)
            assert all("저장" not in item.text() for item in menu.actions())
            action = next(action for action in menu.actions() if action.text() == "텍스트로 복사")
            menu.setActiveAction(action)
            QTest.keyClick(menu, Qt.Key_Return)
        except Exception as exc:
            errors.append(exc)
            if menu:
                menu.close()
    QTimer.singleShot(30, copy_from_menu)
    assert window.page(PageId.SQL).share_button.isEnabled() and window.page(PageId.SQL).share_button.isVisible()
    QTest.mouseClick(window.page(PageId.SQL).share_button, Qt.LeftButton)
    assert not errors, errors
    idle(application, window)
    text_rows = list(csv.reader(io.StringIO(application.clipboard().text()), delimiter="\t"))
    assert tuple(row[0] for row in text_rows[1:]) == expected, window.log_dialog.log_view.toPlainText()
    window.page(PageId.SQL).copy_result("html")
    idle(application, window)
    mime = application.clipboard().mimeData()
    assert mime.hasHtml() and mime.hasText()
    assert mime.html().count("<tr>") == 4

    page = window.page(PageId.SQL)
    assert not hasattr(page, "save_table_button")
    second.view.setCurrentIndex(second.proxy.index(0, 3))
    second.view.setFocus()
    QTest.keyClick(second.view, Qt.Key_F2)
    application.processEvents()
    editor = second.view.findChild(CdwLineEdit)
    assert editor is not None and editor.isVisible()
    QTest.keyClicks(editor, "edited")
    assert page.share_button.isEnabled()
    QTest.keyClick(editor, Qt.Key_Return)
    page.copy_result("text")
    idle(application, window)
    assert second.current_result().rows[0][3] == "edited", window.log_dialog.log_view.toPlainText()
    assert second.proxy.selection() is not None
    assert "edited" in application.clipboard().text() and page.share_button.isEnabled()
    check = sql + " WHERE cpu_percent >= 30 ORDER BY cpu_percent DESC"
    saved = query(application, window, check)
    assert saved.current_result().rows[0][3] != "edited"
    page.result_tabs.setCurrentWidget(second)
    assert page.result_tabs.tabText(2) == "host_inventory_3"

    # The chooser gets the definition from the real task page's persisted repository.
    program = "import json,sys; d=json.load(open(sys.argv[1],encoding='utf-8')); print('task-rows:'+','.join(r[0] for r in d['rows']), d['rows'][0][3])"
    task = TaskDefinition("inspect-cpu", "CPU 결과 확인", sys.executable, ("-c", program, "{input}"),
                          None, dict(os.environ), TaskInputFormat.CDW_JSON, ",", ExecutionPolicy(5, 1024 * 1024))
    window.task_service.save_task(task)
    window.page(PageId.TASKS).refresh()
    modal(application, page.send_task.trigger, ChooseTaskDialog,
          lambda dialog: dialog.task_combo.setCurrentIndex(dialog.task_combo.findData(task.id)))
    idle(application, window)
    assert "task-rows:" + ",".join(expected) + " edited" in window.log_dialog.log_view.toPlainText()
    assert "작업 완료" in window.log_bar.message_label.text()
    page.result_tabs.setCurrentWidget(saved)
    capture(application, window, "workspace-result-tabs")

    # Each collection adds a new snapshot. Filtered and edited results stay intact.
    QTest.mouseClick(page.collect_button, Qt.LeftButton)
    idle(application, window)
    tabs = page.result_tabs
    assert tabs.count() == 4 and tabs.current_pane().source == preset.qualified_table + "_4"
    assert tabs.table(preset.qualified_table) is first
    assert tuple(row[0] for row in second.current_result().rows) == expected
    assert tabs.current_pane().source_model.rowCount() == 5
    tabs.closeRequested.emit(3)
    tabs.closeRequested.emit(1)
    close = tabs.tabBar().tabButton(0, QTabBar.RightSide)
    QTest.mouseClick(close, Qt.LeftButton)
    idle(application, window)
    assert tabs.count() == 1 and tabs.current_pane() is saved
    query(application, window, check)
    assert tabs.tabText(1) == "host_inventory_5"


def test_resize_cursor_clears_over_scrollable_page(application, window):
    page = window.page(PageId.SQL)
    QTest.qWait(300)
    y = page.mapTo(window, page.rect().center()).y()

    def hover(x):
        point = QPoint(x, y)
        target = window.childAt(point) or window
        QTest.mouseMove(target, target.mapFrom(window, point), delay=5)
        application.processEvents()

    previous = page.cursor().shape()
    for edge, inside in ((window.width() - 3, window.width() - 14), (2, 14)):
        hover(inside)
        hover(edge)
        assert window.windowHandle().cursor().shape() == Qt.SizeHorCursor
        hover(inside)
        assert window.windowHandle().cursor().shape() == Qt.ArrowCursor
        assert page.cursor().shape() == previous


def test_catalog_keeps_row_selection_without_cell_focus_and_marks_uncollected(application, window):
    from qtpy.QtGui import QColor

    page = window.page(PageId.SQL)
    preset = window.service.save_preset(make_preset(window.service.config, memory=True))
    page.refresh_presets(preset.id)
    idle(application, window)
    tree = page.schema_tree
    item = tree.preset_items[preset.id]
    tree.setCurrentItem(item, 0)
    tree.clearSelection()
    page.sql_editor.setFocus()
    application.processEvents()
    before = tree.viewport().grab().toImage()
    tree.setFocus()
    application.processEvents()
    assert tree.hasFocus() and tree.viewport().grab().toImage() == before
    rect = tree.visualItemRect(item)
    point = QPoint(rect.x() - tree.indentation() // 2, rect.center().y())
    assert before.pixelColor(point * before.devicePixelRatio()) == QColor(window.theme.current.colors["muted"])
    QTest.mouseClick(tree.viewport(), Qt.LeftButton, pos=rect.center())
    assert tree.selectedItems() == [item] and tree.viewport().grab().toImage() != before
    page.collect()
    idle(application, window)
    collected = tree.preset_items[preset.id]
    assert not collected.childCount() and collected is tree.currentItem()
    assert page.table_tree.currentItem().childCount()
    QTest.mouseClick(tree.viewport(), Qt.LeftButton, pos=point)
    assert not collected.isExpanded()


def test_result_text_matches_header_in_read_and_edit_modes(application, window):
    pane = query(application, window, "SELECT 'region' AS region")
    view = pane.view
    view.clearSelection()
    window.page(PageId.SQL).sql_editor.setFocus()
    application.processEvents()

    def first_ink(widget):
        image = widget.viewport().grab().toImage()
        height = min(image.height(), round(view.rowHeight(0) * image.devicePixelRatio()))
        y = height // 2
        background = image.pixelColor(0, y)
        return next(x for x in range(image.width()) if any(
            abs(image.pixelColor(x, row).lightness() - background.lightness()) > 40
            for row in range(y - 5, y + 6)))

    expected = first_ink(view.horizontalHeader())
    assert first_ink(view) == expected
    view.edit(view.model().index(0, 0))
    editor = view.itemDelegate().editor
    editor.deselect()
    editor.setCursorPosition(len(editor.text()))
    assert first_ink(view) == expected
    QTest.keyClick(editor, Qt.Key_Escape)


def test_column_heading_selects_whole_column_without_sorting(application, window):
    pane = query(application, window, "SELECT * FROM (VALUES (3, 7), (1, 9), (2, 8)) t(a, b)")
    header = pane.header
    for col in (0, 1):
        QTest.mouseClick(header.viewport(), Qt.LeftButton, pos=header.text_rect(col).center())
        assert pane.row_indices() == (0, 1, 2) and not pane.proxy.sort_levels
        assert [(s.top(), s.bottom(), s.left(), s.right()) for s in pane.view.selectionModel().selection()] == [
            (0, 2, col, col)]
    QTest.mouseClick(header.viewport(), Qt.LeftButton, Qt.ShiftModifier, pos=header.text_rect(0).center())
    assert not pane.proxy.sort_levels and len(pane.view.selectionModel().selectedColumns()) == 2


def test_drag_results_over_sql_input_keeps_header_and_query(application, window):
    page = window.page(PageId.SQL)
    sql = "SELECT * FROM range(200)"
    query(application, window, sql)
    QTest.qWait(300)
    split = page.findChild(CdwSectionSplitter, "query_split")
    handle = split.handle(1)

    def drag(dy):
        center = handle.rect().center()
        QTest.mousePress(handle, Qt.LeftButton, pos=center)
        QTest.mouseMove(handle, center + QPoint(0, dy), delay=20)
        QTest.mouseRelease(handle, Qt.LeftButton, pos=center)
        application.processEvents()

    editor = page.sql_editor
    button = page.fold_button
    row = page.sql_panel.toolbar.row
    assert row.indexOf(page.sql_panel.heading) == 0 and row.indexOf(button) == 1
    assert row.indexOf(page.sql_panel.actions) == 3
    original = split.sizes()
    QTest.mouseClick(button, Qt.LeftButton)
    assert editor.height() == 0 and page.query_button.isVisible()
    assert button.toolTip() == "SQL 편집기 펼치기"
    QTest.mouseClick(button, Qt.LeftButton)
    assert split.sizes() == original and editor.toPlainText() == sql
    assert button.toolTip() == "SQL 편집기 접기"
    editor.setFocus()
    before = page.results.height()
    height = editor.height()
    assert height > 0
    drag(-split.height())
    assert button.toolTip() == "SQL 편집기 펼치기"
    assert editor.height() == 0 and not editor.isEnabled()
    assert page.results.height() >= before + height
    panel = split.widget(0)
    for widget in (panel.heading, page.query_button):
        assert widget.isVisible() and panel.rect().contains(widget.geometry())
    window.resize(window.width(), window.height() + 60)
    application.processEvents()
    assert editor.height() == 0
    QTest.mouseClick(page.query_button, Qt.LeftButton)
    idle(application, window)
    assert page.result_tabs.count() == 2
    drag(height)
    assert button.toolTip() == "SQL 편집기 접기"
    assert editor.isEnabled() and editor.height() > 0
    assert editor.toPlainText() == sql


def test_workspace_tab_icons_follow_content_and_theme(application, window):
    page = window.page(PageId.SQL)
    tabs = page.result_tabs
    result = query(application, window, "SELECT 1 AS id")
    sheet = tabs.new_sheet()
    properties = page.open_schema()

    def check_icons():
        color = window.theme.current.colors["muted"]
        for pane, name in ((result, IconName.TABLE), (sheet, IconName.TABLE), (properties, IconName.SETTINGS)):
            icon = tabs.tabIcon(tabs.indexOf(pane))
            assert not icon.isNull()
            expected = window.theme.icons.icon(name, color, centered=True)
            assert icon.pixmap(16, 16).toImage() == expected.pixmap(16, 16).toImage()

    check_icons()
    tabs.tabBar().moveTab(tabs.indexOf(properties), 0)
    for mode in (ThemeMode.DARK, ThemeMode.LIGHT):
        window.theme.set_preferences(AppearanceSettings(mode=mode))
        application.processEvents()
        check_icons()


def test_tab_icon_and_label_share_visible_center(application, window):
    from qtpy.QtWidgets import QStyle, QStyleOptionTab

    window.resize(1740, 900)
    page = window.page(PageId.SQL)
    tabs = page.result_tabs
    tabs.new_sheet(title="command_result")
    page.open_schema().name_edit.setText("command_result")
    bar = tabs.tabBar()
    for scale in (0.8, 1., 1.25):
        window.theme.set_preferences(AppearanceSettings(ui_scale=scale))
        QTest.qWait(60)
        image = bar.grab().toImage()
        ratio = image.devicePixelRatio()
        for i in range(bar.count()):
            option = QStyleOptionTab()
            bar.initStyleOption(option, i)
            text = bar.style().subElementRect(QStyle.SE_TabBarTabText, option, bar)
            for left, right in ((option.rect.left(), text.x()), (text.x(), text.right())):
                ys = [y for y in range(image.height())
                      if any(image.pixelColor(x, y).alpha() > 90
                             for x in range(round(left * ratio), round(right * ratio)))]
                assert ys and abs(min(ys) + max(ys) + 1 - image.height()) <= 2 * ratio


def test_close_retains_table_until_explicit_deletion_and_reuses_lowest_available_label(application, window):
    tabs = window.page(PageId.SQL).result_tabs
    sql = "SELECT i FROM range(5000) t(i)"
    first = query(application, window, sql)
    base = tabs.tabText(0)
    middle = query(application, window, sql)
    last = query(application, window, sql)
    assert tabs.tabText(2) == f"{base}_3"
    identifier = middle.snapshot.id
    result = weakref.ref(middle.snapshot.result)
    tabs.tabBar().moveTab(1, 0)
    tabs.closeRequested.emit(0)
    page = window.page(PageId.SQL)
    item = page.table_tree.temporary_items[middle.label]
    assert item.parent() is None
    assert tabs.count() == 2 and result() is not None
    page._open_table(item)
    assert tabs.current_pane() is middle
    tabs.closeRequested.emit(tabs.currentIndex())
    del middle
    page.table_tree.setCurrentItem(item)
    modal(application, page.delete_table_button.click, CatalogDeleteDialog, lambda d: None)
    idle(application, window)
    application.sendPostedEvents(None, QEvent.DeferredDelete)
    assert result() is None
    with pytest.raises(CdwError) as missing:
        window.service.copy_result(identifier, "text")
    assert missing.value.code == ErrorCode.NOT_FOUND
    assert tabs.widget(0) is first and tabs.widget(1) is last
    assert tabs.tabText(1) == f"{base}_3"
    query(application, window, sql)
    assert tabs.tabText(2) == f"{base}_2"
    for index in (2, 1, 0):
        tabs.closeRequested.emit(index)
        idle(application, window)
    query(application, window, sql)
    assert tabs.tabText(0) == f"{base}_4"


@pytest.mark.parametrize("format", list(ExportFormat))
def test_export_active_filtered_order_from_dialog(application, window, tmp_path, format):
    pane = query(application, window, "SELECT n, '서울;' || n AS label FROM range(620) AS t(n)")
    pane.open_filter(0)
    popup = pane.filter_popup
    popup.operator_combo.setCurrentIndex(popup.operator_combo.findData(FilterOperator.GREATER_EQUAL.value))
    popup.lower_edit.setText("2")
    QTest.mouseClick(popup.apply_button, Qt.LeftButton)
    pane.open_filter(0)
    QTest.mouseClick(pane.filter_popup.descending_button, Qt.LeftButton)
    output = tmp_path / f"table.{format.value}"
    def fill(dialog):
        dialog.path_edit.setText(str(output))
        if format is ExportFormat.CSV:
            dialog.delimiter_edit.setText(";")
    modal(application, lambda: window.page(PageId.SQL).export_result(format), ExportResultDialog, fill)
    idle(application, window)
    assert output.is_file(), window.log_dialog.log_view.toPlainText()
    if format is ExportFormat.CSV:
        with output.open(encoding="utf-8", newline="") as stream:
            rows = list(csv.reader(stream, delimiter=";"))
        assert rows[0] == ["n", "label"] and len(rows) == 619
        assert rows[1] == ["619", "서울;619"] and rows[-1][0] == "2"
    elif format is ExportFormat.JSON:
        rows = json.loads(output.read_text(encoding="utf-8"))
        assert len(rows) == 618 and rows[0] == {"n": 619, "label": "서울;619"}
        assert rows[-1]["n"] == 2
    else:
        with duckdb.connect(str(output), read_only=True) as connection:
            rows = connection.execute("SELECT * FROM result").fetchall()
        assert len(rows) == 618 and rows[0] == (619, "서울;619") and rows[-1][0] == 2


def test_failed_query_and_missing_task_leave_tabs_usable(application, window):
    pane = query(application, window, "SELECT 42 AS answer")
    window.page(PageId.SQL).sql_editor.setPlainText("SELECT * FROM missing")
    QTest.mouseClick(window.page(PageId.SQL).query_button, Qt.LeftButton)
    idle(application, window)
    assert window.page(PageId.SQL).result_tabs.count() == 1 and window.page(PageId.SQL).result_tabs.current_pane() is pane
    assert pane.snapshot.executed_sql == "SELECT 42 AS answer"
    assert window.page(PageId.SQL).sql_editor.toPlainText() == "SELECT * FROM missing"
    assert window.log_dialog.isVisible()
    window.log_dialog.close()
    window.page(PageId.SQL).send_task.trigger()
    assert window.pages.currentWidget().widget().SPEC.id == PageId.TASKS and "먼저 등록" in window.log_bar.message_label.text()
    window.show_page(PageId.SQL)
    QTest.mouseClick(window.page(PageId.SQL).result_tabs.tabBar().tabButton(0, QTabBar.RightSide), Qt.LeftButton)
    idle(application, window)
    assert window.page(PageId.SQL).result_tabs.count() == 0
    assert all(label.text() != "조회 결과가 없습니다." for label in window.page(PageId.SQL).findChildren(QLabel))
    assert not window.page(PageId.SQL).share_button.isEnabled()


def test_task_repository_error_is_reported_without_losing_result(application, window, monkeypatch):
    pane = query(application, window, "SELECT 1")
    def unavailable():
        raise CdwError(ErrorCode.INTERNAL, "task metadata unavailable")
    monkeypatch.setattr(window.task_service, "result_task_choices", unavailable)
    window.page(PageId.SQL).send_task.trigger()
    assert window.log_dialog.isVisible() and "task metadata unavailable" in window.log_dialog.log_view.toPlainText()
    assert window.page(PageId.SQL).result_tabs.current_pane() is pane and window.page(PageId.SQL).query_button.isEnabled()


def test_export_invalid_path_and_delimiter_keep_dialog_open(application, window, tmp_path):
    dialog = ExportResultDialog(ExportFormat.CSV, "result", tmp_path, window)
    dialog.show()
    dialog.path_edit.setText("invalid\0path")
    QTest.mouseClick(dialog.submit_button, Qt.LeftButton)
    assert dialog.isVisible() and "파일 경로" in dialog.feedback.text()
    dialog.path_edit.setText(str(tmp_path / "result.csv"))
    dialog.delimiter_edit.setText("too long")
    QTest.mouseClick(dialog.submit_button, Qt.LeftButton)
    assert dialog.isVisible() and dialog.feedback.text()
    dialog.close()


def test_unfiltered_copy_skips_mapping_and_failed_release_keeps_tab(application, window, monkeypatch):
    pane = query(application, window, "SELECT 12 AS n")
    page = window.page(PageId.SQL)
    assert pane.proxy.selection() is None
    with monkeypatch.context() as patch:
        patch.setattr(pane.proxy, "row_indices", lambda: pytest.fail("unnecessary mapping"))
        page.copy_result("html")
        idle(application, window)
        assert "12" in application.clipboard().text()

        def unavailable(identifier):
            raise CdwError(ErrorCode.STORAGE_FAILED)

        patch.setattr(window.service, "release_result", unavailable)
        page.table_tree.setCurrentItem(page.table_tree.temporary_items[pane.label])
        modal(application, page.delete_table_button.click, CatalogDeleteDialog, lambda d: None)
        idle(application, window)
        assert page.result_tabs.current_pane() is pane
        query(application, window, "SELECT 13 AS n")
        assert page.result_tabs.tabText(1) == page.result_tabs.tabText(0) + "_2"
    page.result_tabs.closeRequested.emit(1)
    idle(application, window)
    page.result_tabs.closeRequested.emit(0)
    idle(application, window)
    assert page.result_tabs.count() == 0


def test_stage_sql_and_drop_table(application, window, monkeypatch):
    preset = window.service.save_preset(make_preset(window.service.config, memory=True))
    page = window.page(PageId.SQL)
    page.refresh_presets(preset.id)
    idle(application, window)
    page.collect()
    idle(application, window)
    confirmations = []

    def approve(parent, title, text):
        confirmations.append(text)
        return CdwMessageBox.Yes

    monkeypatch.setattr(CdwMessageBox, "question", approve)
    page.sql_editor.setPlainText("UPDATE host_inventory SET status='new'")
    page.run_query()
    idle(application, window)
    pane = page.result_tabs.current_pane()
    col = pane.snapshot.result.columns.index("status")
    assert pane.dirty and pane.source_model.grid.cell(0, col) == "new"
    page.undo_button.click()
    assert not pane.dirty
    page.redo_button.click()
    assert pane.dirty and pane.source_model.grid.cell(0, col) == "new"
    source = query(application, window, "SELECT DISTINCT status FROM source.host_inventory")
    assert tuple(source.current_result().rows) == (("new",),)
    assert ("new",) not in window.service.query(preset.id, "SELECT DISTINCT status FROM source.host_inventory").rows
    root = page.schema_tree.topLevelItem(0)
    page.schema_tree.setCurrentItem(root)
    assert not page.drop_button.isEnabled() and not page.detach_action.isEnabled()
    page.table_tree.setCurrentItem(page.table_tree.collected[preset.qualified_table])
    assert page.delete_table_button.isEnabled() and page.delete_table_button.isVisible()
    def table_only(dialog):
        assert dialog.table == preset.table_name
        assert dialog.preset is None

    modal(application, page.delete_table_button.click, CatalogDeleteDialog, table_only)
    idle(application, window)
    assert not confirmations
    assert not page.table_tree.tables and not page.schema_tree.preset_items[preset.id].childCount()
    page.schema_tree.setCurrentItem(page.schema_tree.preset_items[preset.id])
    assert window.service.get_preset(preset.id).id == preset.id
    assert page.drop_button.isEnabled()
    modal(application, page.drop_button.click, CatalogDeleteDialog, lambda d: None)
    idle(application, window)
    assert preset.id not in page.schema_tree.preset_items
    assert not window.service.list_presets() and window.service.list_runs()

def test_workspace_history_uses_source_cells_and_isolated_tabs(application, window):
    preset = window.service.save_preset(make_preset(window.service.config, memory=True))
    window.service.collect(preset.id)
    page = window.page(PageId.SQL)
    page.refresh_presets(preset.id)
    idle(application, window)
    sql = "SELECT * FROM source.host_inventory ORDER BY hostname"
    first = query(application, window, sql)
    model = first.source_model
    toolbar = page.results.toolbar
    assert page.results.heading.text() == "작업 공간"
    assert toolbar.geometry().bottom() + 1 == page.result_tabs.y()
    assert not page.undo_button.isEnabled() and not page.redo_button.isEnabled()
    first.proxy.sort(0, Qt.DescendingOrder)
    index = first.proxy.index(0, 4)
    key = (model.rowCount() - 1, 4)
    assert first.proxy.setData(index, None)
    assert first.proxy.setData(index, "")
    assert first.proxy.setData(index, "changed")
    assert first.proxy.setData(index, "changed")
    first.proxy.apply_filter(0, ColumnFilter(FilterOperator.NOT_EQUAL, str(model.index(key[0], 0).data())))
    assert first.proxy.rowCount() == model.rowCount() - 1
    page.undo_button.click()
    assert model.pending == {key: ""}
    page.undo_button.click()
    assert model.pending == {key: None}
    page.undo_button.click()
    assert not first.dirty and not page.undo_button.isEnabled() and page.redo_button.isEnabled()
    first.proxy.apply_filter(0, ColumnFilter())
    first.proxy.sort(0, Qt.AscendingOrder)
    page.redo_button.click()
    assert model.pending == {key: None}
    second = query(application, window, sql)
    assert not page.undo_button.isEnabled() and not page.redo_button.isEnabled()
    assert second.proxy.setData(second.proxy.index(0, 4), "second")
    page.result_tabs.setCurrentIndex(0)
    assert page.undo_button.isEnabled() and page.redo_button.isEnabled()
    page.redo_button.click()
    assert model.pending == {key: ""}
    assert first.proxy.setData(first.proxy.index(*key), "first")
    assert not page.redo_button.isEnabled()
    assert second.source_model.pending == {(0, 4): "second"}
    page.copy_result("text")
    idle(application, window)
    assert first.dirty and page.undo_button.isEnabled() and not page.redo_button.isEnabled()
    assert model.index(*key).data() == "first"
    page.result_tabs.setCurrentIndex(1)
    page.undo_button.click()
    assert not second.dirty


def test_workspace_shortcuts_for_edits_do_not_capture_sql_undo(application, window, tmp_path):
    path = tmp_path / "undo.duckdb"
    with duckdb.connect(path) as db:
        db.execute("CREATE TABLE inventory AS SELECT 1 id, NULL::VARCHAR AS label")
    page = window.page(PageId.SQL)
    window.controller.attach_database(str(path))
    idle(application, window)
    page.collect()
    idle(application, window)
    pane = page.result_tabs.current_pane()
    pane.view.setCurrentIndex(pane.proxy.index(0, 1))
    pane.view.setFocus()
    QTest.keyClick(pane.view, Qt.Key_F2)
    application.processEvents()
    editor = pane.view.findChild(CdwLineEdit)
    QTest.keyClicks(editor, "test")
    QTest.keyClick(editor, Qt.Key_Return)
    application.processEvents()
    assert pane.dirty
    page.sql_editor.setFocus()
    page.sql_editor.insertPlainText("x")
    QTest.keyClick(page.sql_editor, Qt.Key_Z, Qt.ControlModifier)
    assert pane.dirty and not page.sql_editor.toPlainText().startswith("x")
    pane.view.setFocus()
    QTest.keyClick(pane.view, Qt.Key_Z, Qt.ControlModifier)
    assert not pane.dirty and page.redo_button.isEnabled()
    QTest.keyClick(pane.view, Qt.Key_Y, Qt.ControlModifier)
    assert pane.source_model.pending == {(0, 1): "test"}
    QTest.keyClick(pane.view, Qt.Key_S, Qt.ControlModifier)
    idle(application, window)
    assert pane.dirty and page.undo_button.isEnabled()
    assert pane.proxy.index(0, 1).data() == "test"
    pane.proxy.setData(pane.proxy.index(0, 1), None)
    page.undo_button.click()
    assert page.redo_button.isEnabled()
    page.detach_action.trigger()
    idle(application, window)
    assert page.redo_button.isEnabled() and pane.source_model.editable


def test_invalid_number_keeps_edits_and_protects_unsaved_tab(application, window, monkeypatch):
    preset = window.service.save_preset(make_preset(window.service.config, memory=True))
    window.service.collect(preset.id)
    page = window.page(PageId.SQL)
    page.refresh_presets(preset.id)
    idle(application, window)
    pane = query(application, window, "SELECT * FROM source.host_inventory ORDER BY hostname")
    before = pane.current_result()
    assert pane.proxy.setData(pane.proxy.index(0, 4), "edited")
    assert not pane.proxy.setData(pane.proxy.index(1, 2), "invalid number")
    assert pane.proxy.index(1, 2).data() == str(before.rows[1][2])
    assert pane.dirty and page.share_button.isEnabled()
    assert page.undo_button.isEnabled()
    assert pane.proxy.index(0, 4).data() == "edited"
    assert window.service.query(preset.id, page.sql_editor.toPlainText()).rows == before.rows
    window.log_dialog.close()
    monkeypatch.setattr(CdwMessageBox, "question", lambda *_: CdwMessageBox.No)
    page.result_tabs.closeRequested.emit(0)
    idle(application, window)
    assert page.result_tabs.count() == 0 and pane.dirty
    page._open_table(page.table_tree.temporary_items[pane.label])
    assert page.result_tabs.current_pane() is pane and pane.dirty
    query(application, window, "SELECT * FROM source.host_inventory")
    assert page.result_tabs.tabText(0) == "host_inventory_2 *"
    assert page.result_tabs.tabText(1) == "host_inventory"
    page.result_tabs.setCurrentIndex(0)
    monkeypatch.setattr(CdwMessageBox, "question", lambda *_: CdwMessageBox.Yes)
    monkeypatch.setattr(CdwMenu, "exec", lambda menu, pos: menu.actions()[0])
    QTest.mouseClick(page.results.toolbar.menu_button, Qt.LeftButton)
    assert not pane.dirty and pane.proxy.index(0, 4).data() == before.rows[0][4]
    assert not page.undo_button.isEnabled() and not page.redo_button.isEnabled()


def test_database_button_and_both_task_sources(application, window, tmp_path):
    from cdw.ui.database_dialogs import SaveDatabaseDialog, TaskSourceDialog
    preset = window.service.save_preset(make_preset(window.service.config))
    page = window.page(PageId.SQL)
    page.refresh_presets(preset.id)
    idle(application, window)
    pane = query(application, window, "SELECT i AS n FROM range(4) t(i)")
    pane.proxy.sort(0, Qt.DescendingOrder)
    output = tmp_path / "selected.duckdb"
    from cdw.domain.schema import Column, TableSchema
    window.service.create_database(output)
    window.service.save_schema(output, TableSchema("chosen", (Column("n", "BIGINT"),)))

    from cdw.ui.design.icons import IconName
    assert page.results.toolbar.menu_button.icon_name == IconName.MORE
    assert not page.results.toolbar.menu_button.text()
    assert page.database_button.text() == "올리기"

    def choose_file(dialog):
        assert dialog.windowTitle() == dialog.submit_button.text() == "올리기"
        dialog.destination.path_edit.setText(str(output))
        dialog.destination.path_edit.editingFinished.emit()
        from test_task_plans import wait_for
        wait_for(lambda: not dialog.destination.busy)
        assert dialog.destination.table_combo.currentData() == "chosen"
        assert dialog.destination.conflict_combo.isHidden()
        assert not hasattr(dialog.destination, "write")

    modal(application, page.database_button.click, SaveDatabaseDialog, choose_file)
    idle(application, window)
    with duckdb.connect(str(output), read_only=True) as db:
        assert db.execute("SELECT * FROM chosen").fetchall() == [(3,), (2,), (1,), (0,)]
    script = "import json,sys; d=json.load(open(sys.argv[1], encoding='utf-8')); print('input-rows',len(d['rows']))"
    task = TaskDefinition("count", "Count", sys.executable, ("-c", script, "{input}"), None,
                          dict(os.environ), TaskInputFormat.CDW_JSON, ",", ExecutionPolicy(10, 1024))
    window.task_service.save_task(task)
    window.show_page(PageId.TASKS)
    tasks = window.page(PageId.TASKS)
    tasks.table.selectRow(0)
    assert tasks.run_button.isEnabled()

    def from_file(dialog):
        dialog.source_combo.setCurrentIndex(1)
        dialog.path_edit.setText(str(output))
        dialog.path_edit.editingFinished.emit()
        from test_task_plans import wait_for
        wait_for(lambda: not dialog.lookup.busy)
        assert dialog.table_combo.currentText() == "main.chosen"

    modal(application, tasks.run_button.click, TaskSourceDialog, from_file)
    idle(application, window)
    assert "input-rows 4" in window.log_dialog.log_view.toPlainText()
    assert window.service.last_success(preset.id) is None
    modal(application, tasks.run_button.click, TaskSourceDialog, lambda dialog: None)
    idle(application, window)
    assert "input-rows 5" in window.log_dialog.log_view.toPlainText()
    assert window.service.last_success(preset.id).row_count == 5
