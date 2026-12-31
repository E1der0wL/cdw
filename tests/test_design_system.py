"""Public appearance contracts and real Qt settings interactions."""

import ast
import json
import os
import sqlite3
import time
from dataclasses import replace
from pathlib import Path

import pytest
from qtpy.QtCore import QEvent, QPoint, QSize, Qt, QTimer
from qtpy.QtGui import QColor, QFontDatabase, QFontMetrics, QHelpEvent, QImage, QPalette
from qtpy.QtTest import QTest
from qtpy.QtWidgets import QAbstractButton, QApplication, QDialogButtonBox, QLineEdit, QTableWidgetItem, QToolTip

from helpers import make_preset, stop_server
from cdw.desktop import DesktopService
from cdw.config import build_config
from cdw.domain.appearance import AppearanceSettings, ColorOverrides, ThemeMode
from cdw.domain.value_mappings import ValueMapping
from cdw.i18n import tr
from cdw.ui.command_editor import EnvironmentEditor
from cdw.ui.design.colors import TEXT_CONTRAST, contrast
from cdw.ui.design.icons import IconName, IconProvider, IconVariant, svg_source
from cdw.ui.design.manager import ThemeManager
from cdw.ui.design.spec import ButtonVariant, LayoutRole, MetricMode, MetricRule, TextRole, resolve_style
from cdw.ui.main_window import MainWindow
from cdw.ui.pages.base import PageId
from cdw.ui.sql_tools.dialog import StepDialog
from cdw.ui.preset_editor import PresetEditor
from cdw.ui.row_editor import RowEditor
from cdw.ui.rules_dialog import RulesDialog
from cdw.ui.task_editor import TaskEditor
from cdw.ui.widgets import (CdwButton, CdwCard, CdwColorDialog, CdwComboBox, CdwDivider, CdwIconButton,
                            CdwLabel, CdwLineEdit, CdwListTable, CdwSection, CdwTitleArea, CdwVBoxLayout)


@pytest.fixture(scope="module")
def application():
    app = QApplication.instance() or QApplication([])
    if os.name == "nt" and os.environ.get("QT_QPA_PLATFORM") == "offscreen":
        for filename in ("malgun.ttf", "malgunbd.ttf", "consola.ttf"):
            QFontDatabase.addApplicationFont(str(Path(os.environ["WINDIR"]) / "Fonts" / filename))
    return app


def wait_idle(app, window):
    deadline = time.monotonic() + 15
    while window.controller.busy and time.monotonic() < deadline:
        app.processEvents()
        QTest.qWait(10)
    assert not window.controller.busy
    app.processEvents()


def wait_motion(app, window):
    deadline = time.monotonic() + 3
    while (window.shell_splitter.motion_running or window.pages.transition.running) and time.monotonic() < deadline:
        app.processEvents()
        QTest.qWait(5)
    app.processEvents()
    assert not window.shell_splitter.motion_running
    assert not window.pages.transition.running


@pytest.fixture
def window(application, tmp_path):
    config = build_config(tmp_path)
    window = None
    try:
        window = MainWindow(DesktopService(config))
        window.show()
        wait_idle(application, window)
        yield window
    finally:
        try:
            if window is not None:
                wait_idle(application, window)
                window.close()
                application.processEvents()
        finally:
            stop_server(config)


def capture(app, widget, name):
    if directory := os.environ.get("CDW_CAPTURE_DIR"):
        app.processEvents()
        path = Path(directory)
        path.mkdir(parents=True, exist_ok=True)
        assert widget.grab().save(str(path / f"{name}.png"))


def test_data_views_keep_their_background_when_disabled(application, window):
    window.show_page(PageId.SQL)
    wait_idle(application, window)
    wait_motion(application, window)
    tree = window.page(PageId.SQL).schema_tree
    dialog = TaskEditor(window.service.tasks, theme=window.theme)
    dialog.show()
    editor = dialog.data_editor
    try:
        for mode in ThemeMode:
            window.theme.set_preferences(AppearanceSettings(mode=mode))
            for view in (tree, editor.step_list, editor.preview):
                view.setEnabled(True)
                application.processEvents()
                viewport = view.viewport()
                image = viewport.grab().toImage()
                center = image.rect().center()
                background = image.pixelColor(center)
                view.setEnabled(False)
                application.processEvents()
                assert viewport.grab().toImage().pixelColor(center) == background
                assert viewport.palette().color(QPalette.AlternateBase).name() == window.theme.current.colors["subtle"]
    finally:
        tree.setEnabled(True)
        dialog.reject()


def test_system_is_default_and_tracks_os_without_overwriting_mode(application, window):
    window.show_page(PageId.SETTINGS)
    page = window.page(PageId.SETTINGS)
    theme = window.theme
    assert page.mode_combo.currentData() == ThemeMode.SYSTEM.value
    scheme = application.styleHints().colorSchemeChanged
    scheme.emit(Qt.ColorScheme.Dark)
    assert theme.current.mode is ThemeMode.DARK
    page._change_color("accent", "#94ccff")
    saved = window.service.load_appearance()
    assert saved.mode is ThemeMode.SYSTEM and saved.dark_colors.accent == "#94ccff"
    scheme.emit(Qt.ColorScheme.Light)
    assert theme.current.mode is ThemeMode.LIGHT
    assert page.color_edits["accent"].text() == ""
    assert window.service.load_appearance() == saved
    page.mode_combo.setCurrentIndex(page.mode_combo.findData(ThemeMode.LIGHT.value))
    scheme.emit(Qt.ColorScheme.Dark)
    assert theme.current.mode is ThemeMode.LIGHT
    page.mode_combo.setCurrentIndex(page.mode_combo.findData(ThemeMode.SYSTEM.value))
    assert theme.current.mode is ThemeMode.DARK
    assert theme.current.colors["accent"] == "#94ccff"
    scheme.emit(Qt.ColorScheme.Unknown)
    assert theme.current.mode is ThemeMode.LIGHT


def test_section_titles_use_visible_text_center(application, window):
    from cdw.ui.widgets import CdwSectionHeading

    window.show_page(PageId.SQL)
    wait_idle(application, window)
    page = window.page(PageId.SQL)
    for scale in (1, 1.25, 1.5):
        window.theme.set_preferences(AppearanceSettings(mode=ThemeMode.DARK, ui_scale=scale))
        application.processEvents()
        for title in (page.sql_panel.heading, page.results.toolbar.heading, page.catalog.heading):
            assert isinstance(title, CdwSectionHeading)
            image = title.grab().toImage()
            # Inspect rendered glyphs, independent of the label's font line box.
            rows = [y for y in range(image.height())
                    if any(image.pixelColor(x, y).alpha() > 100 and image.pixelColor(x, y).lightness() > 110
                           for x in range(image.width()))]
            assert rows and abs(rows[0] - (image.height() - 1 - rows[-1])) <= 2, title.text()
    for key in (PageId.HOME, PageId.SCHEDULER, PageId.TASKS, PageId.SETTINGS):
        for section in window.page(key).findChildren(CdwSection):
            assert isinstance(section.heading, CdwSectionHeading)


def test_toolbar_titles_balance_visible_space_before_divider(application, window):
    window.show_page(PageId.SQL)
    wait_idle(application, window)
    page = window.page(PageId.SQL)
    environment = EnvironmentEditor(theme=window.theme)
    environment.resize(900, 250)
    environment.show()
    try:
        for scale, padding in ((1, 12), (1.25, 15), (1.5, 18)):
            window.theme.set_preferences(AppearanceSettings(mode=ThemeMode.DARK, ui_scale=scale))
            application.processEvents()
            catalog = page.catalog
            sidebar = page.sidebar
            toggle = catalog.toggle.mapTo(sidebar, catalog.toggle.rect().topLeft())
            actions = catalog.actions.mapTo(sidebar, catalog.actions.rect().topRight())
            assert toggle.x() == sidebar.width() - actions.x() - 1 == actions.y() == padding
            left = page.collect_button.mapTo(sidebar, page.collect_button.rect().topLeft())
            right = page.collect_options_button.mapTo(sidebar, page.collect_options_button.rect().bottomRight())
            handle = sidebar.panes.handle(1)
            divider = handle.mapTo(sidebar, handle.rect().center())
            assert left.x() == sidebar.width() - right.x() - 1 == divider.y() - right.y() - 1 == padding
            for widget in (catalog.heading, catalog.actions):
                assert widget.mapTo(page, widget.rect().center()).y() == page.sql_panel.toolbar.mapTo(
                    page, page.sql_panel.toolbar.rect().center()).y()
            for bar in (page.results.toolbar, page.sql_panel.toolbar, environment.toolbar):
                assert bar.heading.x() == padding
                image = bar.grab().toImage()
                ratio = image.devicePixelRatio()
                limit = round(bar.title_divider.x() * ratio)
                mid = image.height() // 2
                bg = image.pixelColor(round(4 * ratio), mid).lightness()
                divider = next(x for x in range(limit, image.width())
                               if image.pixelColor(x, mid).lightness() != bg)
                last = next(x for x in reversed(range(limit))
                            if any(image.pixelColor(x, y).lightness() > bg + 30
                                   for y in range(2, image.height() - 2)))
                assert abs((divider - last - 1) / ratio - padding) <= 1, bar.heading.text()
    finally:
        environment.close()


def test_toolbar_height_matches_across_editors_and_scales(application, window):
    window.show_page(PageId.SQL)
    wait_idle(application, window)
    page = window.page(PageId.SQL)
    page.schema_action.trigger()
    preset = PresetEditor(window.service, theme=window.theme)
    preset.resize(1040, 760)
    preset.show()
    preset.tabs.setCurrentWidget(preset.parsing_page)
    preset.preview_panel.begin(reinterpret=False)
    rules = RulesDialog(window, None, None, False)
    rules.show()
    try:
        bars = (page.results.toolbar, page.sql_panel.toolbar, page.properties.toolbar, preset.toolbar,
                preset.preview_panel.toolbar, preset.parsing.calculations.toolbar, rules.toolbar)
        for scale in (1., .8, 1.1, 1.25, 1.5):
            window.theme.set_preferences(AppearanceSettings(ui_scale=scale))
            # Nested toolbars receive their parent's layout request on a later event turn.
            expected = round(44 * scale)
            deadline = time.monotonic() + 3
            application.processEvents()
            while any(b.height() != expected for b in bars) and time.monotonic() < deadline:
                QTest.qWait(5)
            assert [b.height() for b in bars] == [expected] * len(bars)
            for field, bar in ((page.properties.path_edit, page.properties.toolbar),
                               (preset.preview_format, preset.preview_panel.toolbar)):
                assert abs(field.geometry().center().y() - bar.rect().center().y()) <= 1
    finally:
        rules.close()
        preset.close()


def test_toolbar_centers_controls_with_odd_font_metrics(application, window, monkeypatch):
    from cdw.ui import primitives
    from cdw.ui.workspace_toolbar import AttachedToolbar, ToolbarLineEdit

    class OddMetrics(QFontMetrics):
        def height(self):
            return 19

    monkeypatch.setattr(primitives, "QFontMetrics", OddMetrics)
    toolbar = AttachedToolbar("SQL", theme=window.theme)
    field = ToolbarLineEdit(theme=window.theme)
    toolbar.row.addWidget(field)
    try:
        toolbar.resize(500, window.theme.current.metric("toolbar_height"))
        toolbar.show()
        application.processEvents()
        assert toolbar.contentsMargins().top() == toolbar.contentsMargins().bottom()
        assert field.geometry().center().y() == toolbar.rect().center().y()
    finally:
        toolbar.close()
        toolbar.deleteLater()


def test_wrapped_preview_status_stays_attached_to_table(application, window):
    from cdw.ui.preview_panel import PreviewPanel

    panel = PreviewPanel(theme=window.theme)
    try:
        panel.resize(480, 480)
        panel.preview_status.setText("테이블에 변환할 수 없는 값이 있습니다. " * 5)
        panel.show()
        application.processEvents()
        toolbar = panel.toolbar
        assert toolbar.height() > window.theme.current.metric("toolbar_height")
        assert toolbar.y() == 0
        assert toolbar.geometry().bottom() + 1 == panel.preview_views.y()
    finally:
        panel.close()
        panel.deleteLater()


def test_table_focus_does_not_tint_current_cell(application, window):
    from qtpy.QtCore import QItemSelectionModel
    from cdw.domain.contracts import QueryResult
    from cdw.domain.filtering import ColumnKind
    from cdw.ui.models import ResultTableModel
    from cdw.ui.result_table import CdwResultTableView

    theme = window.theme
    tables = (CdwListTable(("name",), theme=theme), CdwResultTableView(theme=theme))
    tables[0].setRowCount(2)
    tables[1].setModel(ResultTableModel(tables[1], theme=theme))
    tables[1].model().set_result(QueryResult(("name",), ("VARCHAR",), (("A",), ("B",)),
                                             False, 0, (ColumnKind.TEXT,)))
    try:
        for mode in (ThemeMode.DARK, ThemeMode.LIGHT):
            theme.set_preferences(AppearanceSettings(mode=mode))
            for table in tables:
                table.resize(360, 160)
                table.show()
                table.activateWindow()
                QTest.qWait(30)
                for row in (0, 1):
                    index = table.model().index(row, 0)
                    table.selectionModel().setCurrentIndex(index, QItemSelectionModel.NoUpdate)
                    table.clearSelection()
                    point = table.visualRect(index).center()
                    table.clearFocus()
                    base = table.viewport().grab().toImage().pixelColor(point)
                    table.setFocus()
                    assert table.hasFocus()
                    assert table.viewport().grab().toImage().pixelColor(point) == base
                    QTest.mouseClick(table.viewport(), Qt.LeftButton, pos=point)
                    assert table.selectionModel().isSelected(index)
                    assert table.viewport().grab().toImage().pixelColor(point) != base
                table.hide()
    finally:
        for table in tables:
            table.close()


def test_table_hover_leaves_cell_and_selection_unchanged(application, window):
    from qtpy.QtCore import QPointF
    from qtpy.QtGui import QHoverEvent
    from cdw.ui.plan.sidebar import PanelList

    panel = PanelList(steps=True, theme=window.theme)
    panel.populate([dict(name="One"), dict(name="Two")])
    panel.setCurrentRow(0)
    dialog = StepDialog("sort", {"a": {"id": "INTEGER"}}, dict(input="a", name="out"), window)
    panel.show()
    dialog.show()
    try:
        QTest.qWait(60)
        editor = dialog.fields["sort"]
        editor.add_button.setFocus()
        field = editor.table.cellWidget(0, 0)
        for target, point in ((panel.viewport(), panel.visualRect(panel.model().index(1, 0)).center()),
                              (field, QPoint(field.width() - 10, field.height() // 2))):
            target.setAttribute(Qt.WA_UnderMouse, False)
            before = target.grab().toImage()
            target.setAttribute(Qt.WA_UnderMouse, True)
            application.sendEvent(target, QHoverEvent(QEvent.HoverMove, QPointF(point),
                                                      QPointF(point), QPointF(-1, -1)))
            assert target.grab().toImage() == before
        assert panel.currentRow() == 0
        QTest.mouseClick(panel.viewport(), Qt.LeftButton, pos=panel.visualRect(panel.model().index(1, 0)).center())
        assert panel.currentRow() == 1
    finally:
        panel.close()
        dialog.close()


def test_find_options_and_replace_alignment_on_first_open(application, window):
    for mode in (ThemeMode.LIGHT, ThemeMode.DARK):
        window.theme.set_preferences(AppearanceSettings(mode=mode))
        editor = EnvironmentEditor(theme=window.theme)
        try:
            editor.resize(800, 280)
            editor.show()
            application.processEvents()
            assert editor.toolbar.height() == 44
            first_row = editor.capture_button.geometry()
            button = editor.find_button
            launcher = button.geometry()
            assert editor.toolbar.width() - launcher.right() - 1 == window.theme.current.metric("padding_x")
            button.setFocus(Qt.TabFocusReason)
            application.processEvents()
            assert button.hasFocus()
            image = button.grab().toImage()
            mid = image.height() // 2
            fill = image.pixelColor(0, mid)
            assert fill == image.pixelColor(3, mid) == QColor(window.theme.current.colors["tool_hover"])
            background = QColor(window.theme.current.colors["subtle"])
            assert (fill.lightness() > background.lightness()) == (mode == ThemeMode.DARK)
            editor.find_button.click()
            editor.table.setFocus()
            application.processEvents()
            bar = editor.find_bar
            query = bar.query
            assert editor.toolbar.height() == window.theme.current.metric("toolbar_height")
            assert query.mapTo(editor.toolbar, query.rect().center()).y() == editor.toolbar.rect().center().y()
            assert editor.find_button.isHidden()
            assert bar.geometry().right() == launcher.right()
            assert bar.toggle.geometry().center().y() == query.geometry().center().y()
            for button in (query.case, query.word, query.regex):
                button.setAttribute(Qt.WA_UnderMouse, False)
            image = query.grab().toImage()
            ratio = image.devicePixelRatio()

            def background(button):
                point = button.mapTo(query, QPoint(3, 6)) * ratio
                return image.pixelColor(point)

            surface = image.pixelColor(query.rect().center() * ratio)
            assert all(background(button) == surface for button in (query.case, query.word, query.regex))
            query.case.click()
            image = query.grab().toImage()
            assert background(query.case) != surface
            bar.toggle.click()
            application.processEvents()
            for button, icon, label in ((bar.replace_one, IconName.REPLACE, tr("find.replace")),
                                        (bar.replace_all, IconName.REPLACE_ALL, tr("sheet.replace_all"))):
                assert not button.text() and button.icon_name == icon and not button.icon().isNull()
                assert button.toolTip() == button.accessibleName() == label
                assert button.size() == bar.next.size()
                assert button.geometry().center().y() == bar.replacement.geometry().center().y()
            assert editor.capture_button.geometry() == first_row
            assert editor.find_button.isHidden()
            assert bar.geometry().right() == launcher.right()
            query_top = query.mapTo(editor.toolbar, QPoint()).y()
            assert query_top < window.theme.current.metric("toolbar_height")
            assert bar.replacement.mapTo(editor.toolbar, QPoint()).y() > query_top + query.height()
            inputs = query.geometry().united(bar.replacement.geometry())
            assert query.geometry().left() == bar.replacement.geometry().left()
            assert query.size() == bar.replacement.size()
            assert bar.toggle.geometry().center().y() == inputs.center().y()
            assert editor.toolbar.heading.geometry().center().y() == editor.toolbar.minimumHeight() // 2 - 1
            bar.dismiss.click()
            application.processEvents()
            assert editor.find_button.isVisible() and editor.find_button.geometry() == launcher
        finally:
            editor.close()


def test_internal_x_icons_match_window_close_at_each_scale(application, window):
    from cdw.ui.result_tabs import ResultCloseButton

    close = window.findChild(CdwButton, "window_close")
    env = EnvironmentEditor(theme=window.theme)
    tab = ResultCloseButton(theme=window.theme)
    detach = window.page(PageId.SQL).detach_action
    try:
        for scale in (1, 1.25, 1.5):
            window.theme.set_preferences(AppearanceSettings(ui_scale=scale))
            application.processEvents()
            size = close.iconSize()
            expected = close.icon().pixmap(size).toImage().convertToFormat(QImage.Format_Alpha8)
            for button in (tab, env.find_bar.dismiss, window.log_dialog.close_button):
                assert button.iconSize() == size
                assert button.icon().pixmap(size).toImage().convertToFormat(QImage.Format_Alpha8) == expected
            assert env.find_bar.dismiss.size() == env.find_bar.previous.size()
            assert detach.icon().pixmap(size).toImage().convertToFormat(QImage.Format_Alpha8) == expected
    finally:
        env.close()
        tab.close()


def test_focused_panel_icons_are_centered_at_each_scale(application, window):
    from cdw.ui.panels import PaneIconButton

    button = PaneIconButton(icon=IconName.ADD, theme=window.theme)
    try:
        button.show()
        button.setFocus()
        for scale in (1, 1.25, 1.5):
            window.theme.set_preferences(AppearanceSettings(mode=ThemeMode.DARK, ui_scale=scale))
            for icon in (IconName.ADD, IconName.EDIT, IconName.DELETE, IconName.DATABASE, IconName.REFRESH):
                button.set_icon(icon)
                application.processEvents()
                image = button.grab().toImage()
                # Measure the bright icon against the dark focus background.
                points = [(x, y) for x in range(image.width()) for y in range(image.height())
                          if image.pixelColor(x, y).red() * image.pixelColor(x, y).alpha() > 35000]
                xs, ys = zip(*points)
                assert abs(min(xs) + max(xs) + 1 - image.width()) <= 1, (icon, scale)
                assert abs(min(ys) + max(ys) + 1 - image.height()) <= 1, (icon, scale)
    finally:
        button.close()


def test_narrow_panel_actions_and_preset_section(window):
    page = window.page(PageId.SQL)
    assert page.catalog.header.spacing() == 4
    assert not page.findChildren(CdwDivider)
    assert page.collect_button.text() and page.query_button.text()
    assert page.query_button.variant == ButtonVariant.TOOL and page.query_button.icon_name == IconName.PLAY
    dialog = TaskEditor(window.service.tasks, theme=window.theme)
    try:
        buttons = dialog.data_editor.sidebar.findChildren(CdwButton)
        assert any(button.icon_name == IconName.ADD for button in buttons)
        for button in (*buttons, page.new_button, page.edit_button, page.db_menu_button, page.drop_button,
                       page.refresh_tables_button):
            assert isinstance(button, CdwIconButton) and not button.text() and not button.icon().isNull()
            assert button.toolTip() and button.toolTip() == button.accessibleName()
            assert button.property("cdwHeaderAction")
            metric = "nav_icon" if button.icon_name is IconName.CLOSE else "header_icon"
            assert button.iconSize().width() == window.theme.current.metric(metric)
            assert button.width() == button.height() < page.collect_button.minimumHeight()
        assert not page.collect_button.property("cdwHeaderAction")
        header = page.catalog.header
        assert header.count() == 5 and header.more_button is None
        assert [header.itemAt(i).widget() for i in range(5)] == [
            page.new_button, page.edit_button, page.refresh_tables_button, page.drop_button, page.db_menu_button]
        assert page.db_menu.actions() == [page.attach_action, page.detach_action, page.schema_action]
        assert dialog.data_editor.sidebar.steps.header.more_button is None
    finally:
        dialog.reject()


def test_section_header_overflows_only_after_five_buttons(application, window):
    section = CdwSection("Example", theme=window.theme)
    header = section.header
    buttons = [CdwButton(str(i), theme=window.theme) for i in range(1, 7)]
    try:
        for button in buttons[:5]:
            header.addWidget(button)
        section.show()
        application.processEvents()
        assert header.more_button is None and all(button.isVisible() for button in buttons[:5])
        header.addWidget(buttons[5])
        application.processEvents()
        assert header.count() == 6  # Heading and five action slots.
        assert header.more_button.isVisible() and all(button.isHidden() for button in buttons[4:])
        header.more_button.click()
        assert [action.text() for action in header.menu.actions()] == ["5", "6"]
        header.menu.hide()
    finally:
        section.close()


def test_sql_editor_keeps_neutral_border_on_focus(application, window):
    window.show_page(PageId.SQL)
    wait_idle(application, window)
    wait_motion(application, window)
    page = window.page(PageId.SQL)
    editor = page.sql_editor

    def border_colors():
        application.processEvents()
        image = editor.grab().toImage()
        x, y = image.width() // 2, image.height() // 2
        return [image.pixelColor(px, py) for px, py in ((0, y), (image.width() - 1, y), (x, image.height() - 1))]

    for mode in (ThemeMode.LIGHT, ThemeMode.DARK):
        window.theme.set_preferences(AppearanceSettings(mode=mode))
        page.new_button.setFocus()
        normal = border_colors()
        assert not editor.hasFocus()
        editor.setFocus()
        assert border_colors() == normal and editor.hasFocus()
        assert page.query_button.height() == page.sql_panel.buttons["join"].height()


def test_workspace_toolbar_keeps_actions_visible_at_small_widths(application, window):
    from cdw.ui.workspace_toolbar import WorkspaceToolbar

    bar = WorkspaceToolbar(theme=window.theme)
    bar.show()
    try:
        for settings in (AppearanceSettings(), AppearanceSettings(mode=ThemeMode.DARK, ui_scale=1.25)):
            window.theme.set_preferences(settings)
            application.processEvents()
            for width in (bar.sizeHint().width() + 120, bar.minimumSizeHint().width()):
                bar.resize(width, bar.sizeHint().height())
                application.processEvents()
                for button in (bar.undo_button, bar.redo_button, bar.clear_view_button, bar.menu_button):
                    assert not button.text() and button.toolTip() == button.accessibleName()
                    assert bar.rect().contains(button.geometry()) and not button.icon().isNull()
                for button in (bar.share_button, bar.task_button, bar.database_button):
                    assert bar.rect().contains(button.geometry()) and not button.icon().isNull()
                    assert button.toolTip() == (button.text() if width == bar.minimumSizeHint().width() else "")
    finally:
        bar.close()


def test_first_mapping_displays_choices_and_validates_typed_target(application, window):
    dialog = RulesDialog(window, None, None, False)
    dialog.show()
    application.processEvents()
    try:
        for _ in range(2):
            dialog.add_mapping.click()
            application.processEvents()
            table = dialog.mapping_table
            scope, column, source, action, target = (table.cellWidget(0, i) for i in range(5))
            remove = dialog.row_actions.remove
            for field in (scope, action):
                assert field.width() >= field.sizeHint().width()
            assert scope.currentText() == tr("units.all_columns") and action.currentText() == "NULL"
            scope.setCurrentIndex(1)
            column.setEditText("code")
            source.setText("?")
            action.setCurrentIndex(action.findData("date"))
            target.setText("2026-02-30")
            dialog.apply_button.click()
            assert dialog.isVisible() and dialog.feedback.text()
            action.setCurrentIndex(action.findData("string"))
            target.setText("0")
            assert table.rules() == (ValueMapping("?", "0", "code", "string"),)
            remove.click()
            application.processEvents()
    finally:
        dialog.reject()


def test_mapping_fields_follow_disabled_colors_and_restore_on_selection(application, window):
    dialog = RulesDialog(window, None, None, False, columns=("mem",), mappings=(ValueMapping("-", None),))
    dialog.show()
    try:
        edit = dialog.edit_button
        assert not edit.text() and edit.icon_name == IconName.EDIT
        assert edit.toolTip() == edit.accessibleName() == tr("common.edit")
        scope, column, _, action, target = (dialog.mapping_table.cellWidget(0, i) for i in range(5))
        for settings in (AppearanceSettings(), AppearanceSettings(mode=ThemeMode.DARK),
                         AppearanceSettings().with_active_colors(background="#fff4dc", foreground="#322717")):
            window.theme.set_preferences(settings)
            colors = window.theme.current.colors
            assert contrast(colors["disabled_bg"], colors["surface"]) > 1.25
            assert contrast(colors["disabled_text"], colors["disabled_bg"]) >= TEXT_CONTRAST
            for scope_index, action_index in ((0, 0), (1, 2), (0, 1)):
                scope.setCurrentIndex(scope_index)
                action.setCurrentIndex(action_index)
                application.processEvents()
                for field, enabled in ((column, scope_index == 1), (column.lineEdit(), scope_index == 1),
                                       (target, action_index == 2)):
                    assert field.isEnabled() == enabled
                    expected = colors["surface" if enabled else "disabled_bg"]
                    # Enabled editors let the table paint the selected row behind them.
                    viewport = dialog.mapping_table.viewport()
                    point = field.mapTo(viewport, QPoint(5, 5))
                    image = viewport.grab().toImage()
                    assert image.pixelColor(point * image.devicePixelRatio()).name() == expected
    finally:
        dialog.reject()


def test_mapping_toolbar_preserves_selection_after_resize_scale_and_removal(application, window):
    rules = tuple(ValueMapping(str(i), None) for i in range(12))
    dialog = RulesDialog(window, None, None, False, mappings=rules)
    table = dialog.mapping_table
    dialog.show()
    try:
        for scale, size in ((1.0, 10), (1.25, 13), (0.8, 8)):
            window.theme.set_preferences(AppearanceSettings(ui_scale=scale, font_size=size))
            dialog.resize(round(860 * scale), round(530 * scale))
            QTest.qWait(50)
            table.scrollToBottom()
            application.processEvents()
            last = table.rowCount() - 1
            assert table.columnCount() == 5
            assert dialog.toolbar.geometry().bottom() + 1 == table.y()
            assert dialog.add_mapping.parentWidget() == dialog.toolbar
            table.setCurrentCell(last, 2)
            assert dialog.row_actions.up.isEnabled() and not dialog.row_actions.down.isEnabled()
        dialog.row_actions.up.click()
        assert table.rules()[-2:] == (rules[-1], rules[-2])
        dialog.row_actions.remove.click()
        table.setCurrentCell(0, 2)
        dialog.row_actions.remove.click()
        assert table.rules() == rules[1:-1]
    finally:
        dialog.reject()


@pytest.mark.parametrize("kind", ["join", "group", "filter", "sort", "pivot"])
def test_repeated_form_actions_stay_with_title(window, kind):
    schemas = {"jobs": {"id": "INTEGER", "name": "VARCHAR", "cpu": "INTEGER"},
               "users": {"id": "INTEGER", "user": "VARCHAR"}}
    dialog = StepDialog(kind, schemas, {"name": "result", "input": "jobs"}, window)
    dialog.show()
    try:
        QTest.qWait(40)
        editors = [field for field in dialog.fields.values() if isinstance(field, RowEditor)]
        assert editors
        for editor in editors:
            add = editor.add_button
            label = editor.toolbar.heading
            assert not add.text() and add.icon_name == IconName.ADD
            assert label.text() in add.toolTip() and not add.autoDefault()
            assert add.isVisible() and add.parentWidget() is editor.toolbar
            assert add.x() > label.geometry().right()
            assert abs(add.geometry().center().y() - label.geometry().center().y()) <= 1
            previous = add.mapTo(dialog.active, QPoint())
            add.click()
            QTest.qWait(40)
            row = editor.table.cellWidget(1, 0)
            remove = editor.actions.remove
            assert remove.parentWidget() is editor.toolbar and remove.isEnabled()
            assert editor.current == 1 and editor.actions.up.isEnabled()
            editor.actions.up.click()
            assert editor.table.cellWidget(0, 0) is row
            editor.actions.down.click()
            assert add.mapTo(dialog.active, QPoint()) == previous
            assert add.mapTo(dialog.active, add.rect().bottomLeft()).y() < row.mapTo(dialog.active, QPoint()).y()
            remove.click()
            QTest.qWait(40)
            assert len(editor.rows) == 1 and add.mapTo(dialog.active, QPoint()) == previous
    finally:
        dialog.reject()


def test_list_tables_use_available_width_after_refresh_and_resize(application, window):
    home = window.page(PageId.HOME)
    tasks = window.page(PageId.TASKS)
    scheduler = window.page(PageId.SCHEDULER)
    for table in (home.history_table, tasks.table, scheduler.table, scheduler.history_table):
        assert isinstance(table, CdwListTable)
    window.show_page(PageId.HOME)
    wait_motion(application, window)
    table = home.history_table
    assert table.horizontalHeader().length() == table.viewport().width()
    preset = window.service.save_preset(make_preset(window.service.config, memory=True))
    window.service.collect(preset.id)
    home.refresh()
    assert table.rowCount() == 1
    for width in (1450, 1130, 1320):
        window.resize(width, window.height())
        QTest.qWait(40)
        assert table.horizontalHeader().length() == table.viewport().width()
        assert not table.horizontalScrollBar().isVisible()
    table.setColumnWidth(0, table.columnWidth(0) // 2)
    application.processEvents()
    assert table.horizontalHeader().length() == table.viewport().width()


@pytest.mark.parametrize("mode, expected", [(ThemeMode.LIGHT, "#ffffff"), (ThemeMode.DARK, "#171717")])
def test_table_headers_are_distinct_and_legible(mode, expected):
    colors = resolve_style(AppearanceSettings(mode=mode)).colors
    header = colors["table_header"]
    assert header == expected
    assert resolve_style(AppearanceSettings(), system_mode=mode).colors["table_header"] == expected
    assert header not in (colors["surface"], colors["subtle"])
    assert colors["table_grid"] not in (colors["surface"], colors["subtle"])
    assert colors["table_header_line"] != header
    for role in ("table_header_text", "table_header_active"):
        assert contrast(colors[role], header) >= TEXT_CONTRAST


def test_header_divider_aligns_with_grid_on_both_row_colors(application):
    table = CdwListTable(("Name", "Value"))
    table.setRowCount(2)
    table.resize(400, 200)
    table.show()
    try:
        application.processEvents()
        colors = table.theme.current.colors
        whole = table.grab().toImage()
        ratio = whole.devicePixelRatio()
        end = table.viewport().y() + sum(table.rowHeight(i) for i in range(2))
        for y in (0, round(end * ratio) - 1):
            assert whole.pixelColor(whole.width() // 3, y).name() == colors["table_header_line"]
        for x in (0, whole.width() - 1):
            assert whole.pixelColor(x, round((end - 5) * ratio)).name() not in (
                colors["table_header_line"], colors["table_grid"], colors["border"])
        header = table.horizontalHeader().viewport().grab().toImage()
        body = table.viewport().grab().toImage()
        scale = body.devicePixelRatio()
        x = round(table.columnViewportPosition(1) * scale) - 1
        assert header.pixelColor(x, header.height() // 2).name() == colors["table_header_line"]
        for row in (0, 1):
            y = round((table.rowViewportPosition(row) + table.rowHeight(row) // 2) * scale)
            assert body.pixelColor(x, y).name() == colors["table_grid"]
    finally:
        table.close()


def test_text_cells_and_embedded_fields_share_header_inset(application):
    table = CdwListTable(("HHH",))
    table.setRowCount(4)
    table.setItem(0, 0, QTableWidgetItem("HHH"))
    table.setCellWidget(1, 0, CdwLineEdit("HHH"))
    for row in (2, 3):
        combo = CdwComboBox()
        combo.setEditable(row == 3)
        combo.addItem("HHH")
        table.setCellWidget(row, 0, combo)
    table.resize(460, 320)
    table.show()
    try:
        application.processEvents()
        table.clearFocus()
        table.clearSelection()
        image = table.grab().toImage()
        scale = image.devicePixelRatio()
        x = round(table.viewport().x() * scale)

        def first_stroke(top, height):
            ys = range(round((top + 4) * scale), round((top + height - 4) * scale))
            return next(dx for dx in range(1, round(35 * scale))
                        if any(abs(image.pixelColor(x + dx, y).lightness()
                                   - image.pixelColor(x, y).lightness()) > 60 for y in ys))

        header = table.horizontalHeader()
        start = first_stroke(header.y(), header.height())
        for row in range(table.rowCount()):
            top = table.viewport().y() + table.rowViewportPosition(row)
            assert abs(first_stroke(top, table.rowHeight(row)) - start) <= 1, row
    finally:
        table.close()


def test_row_number_marker_follows_headers_and_keeps_select_all(application):
    table = CdwListTable(("Name", "Value"), multiple=True)
    table.setRowCount(2)
    table.show()
    try:
        corner = table.findChild(QAbstractButton, options=Qt.FindDirectChildrenOnly)
        assert not corner.isVisible()
        table.verticalHeader().show()
        application.processEvents()
        assert corner.isVisible()
        assert table.verticalHeader().defaultAlignment() == Qt.AlignCenter
        assert corner.width() == table.verticalHeader().width()
        image = corner.grab().toImage()
        background = table.theme.current.colors["table_header"]
        # A hash has two strokes either side of the open center on both axes.
        x, y = image.width() // 2, image.height() // 2
        assert image.pixelColor(x, y).name() == background
        for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            assert any(image.pixelColor(x + dx * i, y + dy * i).name() != background
                       for i in range(1, min(x, y) - 1))
        assert corner.childAt(corner.rect().center()) is None
        QTest.mouseClick(corner, Qt.LeftButton)
        assert len(table.selectionModel().selectedIndexes()) == 4
        table.horizontalHeader().hide()
        application.processEvents()
        assert not corner.isVisible()
    finally:
        table.close()


def test_horizontal_wheel_over_cells_headers_and_editor(application, window):
    from qtpy.QtGui import QWheelEvent
    from cdw.ui.widgets import CdwPlainTextEdit, CdwTableWidget

    table = CdwTableWidget(100, 25, theme=window.theme)
    combo = CdwComboBox(theme=window.theme)
    combo.addItems(["A", "B", "C"])
    combo.setCurrentIndex(1)
    table.setCellWidget(0, 0, combo)
    editor = CdwPlainTextEdit(theme=window.theme)
    editor.setLineWrapMode(CdwPlainTextEdit.LineWrapMode.NoWrap)
    editor.setPlainText(("long " * 100 + "\n") * 50)

    def wheel(target, x=0, y=0, *, pixels=0, keys=Qt.NoModifier):
        p = target.rect().center()
        event = QWheelEvent(p, target.mapToGlobal(p), QPoint(pixels, 0), QPoint(x, y),
                            Qt.NoButton, keys, Qt.NoScrollPhase, False)
        application.sendEvent(target, event)

    try:
        for view in (table, editor):
            view.resize(480, 300)
            view.show()
            application.processEvents()
            h, v = view.horizontalScrollBar(), view.verticalScrollBar()
            assert h.isVisible() and v.isVisible()
            wheel(view.viewport(), pixels=-23)
            assert h.value() == 23 and v.value() == 0
            wheel(view.viewport(), x=120)
            assert h.value() < 23
            h.setValue(0)
            wheel(view.viewport(), y=-120, keys=Qt.ShiftModifier)
            assert h.value() > 0 and v.value() == 0
            h.setValue(0)
            wheel(view.viewport(), y=-120)
            assert h.value() == 0 and v.value() > 0
            v.setValue(0)
        wheel(combo, x=-120)
        assert table.horizontalScrollBar().value() > 0 and combo.currentIndex() == 1
        wheel(table.horizontalHeader().viewport(), x=120)
        assert table.horizontalScrollBar().value() == 0
        wheel(combo, x=120)
        assert combo.currentIndex() == 1
    finally:
        table.close()
        editor.close()


def test_table_accommodates_scrollbars_and_long_values(application):
    table = CdwListTable(("Name", "Value"))
    table.resize(540, 200)
    table.show()
    try:
        table.setRowCount(100)
        table.setItem(0, 0, QTableWidgetItem("A"))
        table.setItem(0, 1, QTableWidgetItem("B" * 200))
        table.fit_columns(fill_column=1)
        QTest.qWait(50)
        assert table.verticalScrollBar().isVisible()
        assert table.horizontalHeader().length() == table.viewport().width()
        assert table.columnWidth(1) > table.columnWidth(0)
        table.fit_columns()
        QTest.qWait(50)
        assert table.horizontalScrollBar().isVisible()
        table.setRowCount(0)
        table.fit_columns()
        QTest.qWait(50)
        assert not table.verticalScrollBar().isVisible()
        assert table.horizontalHeader().length() == table.viewport().width()
    finally:
        table.close()


def test_settings_change_existing_and_new_widgets_and_survive_restart(application, window):
    window.show_page(PageId.SETTINGS)
    page = window.page(PageId.SETTINGS)
    # Open a real preset form before changing the global appearance.
    dialog = PresetEditor(window.service, theme=window.theme)
    dialog.show()
    initial_icon = window.nav_buttons[PageId.SQL].icon().cacheKey()
    initial_spacing = dialog.layout().spacing()
    page.mode_combo.setCurrentIndex(page.mode_combo.findData(ThemeMode.DARK.value))
    commit_color(application, page, "accent", "#c0a2f4")
    family = "Consolas" if "Consolas" in QFontDatabase.families() else QFontDatabase.families()[0]
    page.font_combo.setCurrentIndex(page.font_combo.findData(family))
    page.font_size_spin.setValue(12)
    page.scale_spin.setValue(125)
    application.processEvents()
    expected = AppearanceSettings(mode=ThemeMode.DARK, dark_colors=ColorOverrides(accent="#c0a2f4"),
                                  font_family=family, font_size=12, ui_scale=1.25)
    assert window.theme.preferences == expected
    assert window.service.load_appearance() == expected
    assert dialog.cwd_edit.font().pointSizeF() == 15
    assert dialog.name_edit.font().pointSizeF() == 15
    assert window.page(PageId.SQL).sql_editor.font().pointSizeF() == 18
    assert window.page(PageId.SQL).sql_editor.document().defaultFont().pointSizeF() == 18
    assert dialog.name_edit.font().family() == family
    assert page.font_size_spin.lineEdit().font().pointSizeF() == 15
    assert page.scale_spin.lineEdit().font().pointSizeF() == 15
    assert dialog.tabs.tabBar().font().pointSizeF() == 15
    assert dialog.name_edit.minimumHeight() > QFontMetrics(dialog.name_edit.font()).height()
    assert dialog.layout().spacing() > initial_spacing
    assert window.nav_buttons[PageId.SQL].icon().cacheKey() != initial_icon
    fresh = CdwLineEdit()
    assert fresh.font() == dialog.name_edit.font()
    fresh.deleteLater()
    dialog.close()
    capture(application, window, "settings-dark-violet-125")
    saved_config = window.service.config
    window.close()
    reopened = MainWindow(DesktopService(saved_config))
    try:
        wait_idle(application, reopened)
        assert reopened.theme.preferences == expected
        assert reopened.page(PageId.SETTINGS).scale_spin.value() == 125
        assert reopened.page(PageId.SETTINGS).mode_combo.currentData() == ThemeMode.DARK.value
    finally:
        reopened.close()


def test_reset_and_hidden_internal_rules(application, window):
    window.show_page(PageId.SETTINGS)
    page = window.page(PageId.SETTINGS)
    page.mode_combo.setCurrentIndex(page.mode_combo.findData(ThemeMode.DARK.value))
    page.scale_spin.setValue(150)
    QTest.mouseClick(page.reset_button, Qt.LeftButton)
    application.processEvents()
    assert window.service.load_appearance() == AppearanceSettings()
    assert window.theme.preferences == AppearanceSettings()
    expected_names = {"appearance_mode", "appearance_font", "appearance_code_font",
                      "appearance_font_size", "appearance_scale", "appearance_accent", "appearance_background",
                      "appearance_page_background", "appearance_secondary_background", "appearance_foreground"}
    assert {control.objectName() for control in page._controls} == expected_names
    assert page.findChild(CdwComboBox, "appearance_color") is None
    with sqlite3.connect(window.service.config.metadata_database) as connection:
        saved = json.loads(connection.execute("SELECT definition FROM app_settings WHERE key='appearance'").fetchone()[0])
    assert set(saved) == {"version", "mode", "font_family", "code_font_family", "font_size", "ui_scale", "light_colors", "dark_colors"}
    assert saved["light_colors"] == saved["dark_colors"] == {
        "accent": "", "page_background": "", "background": "", "foreground": "", "secondary_background": ""}
    capture(application, window, "settings-light-teal")


def assert_popup_outline(combo):
    image = combo.view().window().grab().toImage()
    colors = combo.theme.current.colors
    assert contrast(colors["surface"], colors["control_outline"]) >= 3
    right, bottom = image.width() - 1, image.height() - 1
    for x, y in ((0, bottom // 2), (right, bottom // 2), (right // 2, 0), (right // 2, bottom)):
        assert image.pixelColor(x, y) == QColor(colors["control_outline"])


@pytest.mark.parametrize("editable", [False, True])
def test_dropdown_keeps_field_width_and_scrolls_after_ten_rows(application, window, editable):
    combo = CdwComboBox(theme=window.theme)
    combo.setEditable(editable)
    combo.resize(200, combo.sizeHint().height())
    combo.move(40, 40)
    combo.addItems(["short", "long column name " * 10])
    combo.show()
    try:
        for count in (2, 25):
            combo.addItems([str(i) for i in range(combo.count(), count)])
            combo.showPopup()
            application.processEvents()
            view = combo.view()
            assert view.window().width() == combo.width() == 200
            assert view.textElideMode() == Qt.ElideMiddle
            assert view.viewport().height() == min(count, 10) * view.sizeHintForRow(0)
            assert view.verticalScrollBar().isVisible() == (count > 10)
            assert not view.horizontalScrollBar().isVisible()
            assert_popup_outline(combo)
            combo.hidePopup()
    finally:
        combo.close()


def test_dropdown_arrow_opens_selectable_options(application, window):
    window.show_page(PageId.SETTINGS)
    combo = window.page(PageId.SETTINGS).mode_combo
    application.processEvents()
    QTest.mouseClick(combo, Qt.LeftButton, pos=QPoint(combo.width() - 12, combo.height() // 2))
    application.processEvents()
    assert combo.view().isVisible()
    assert combo.view().window().mask().isEmpty()
    assert not combo.view().window().testAttribute(Qt.WA_TranslucentBackground)
    assert combo.view().window().windowFlags() & Qt.NoDropShadowWindowHint
    assert_popup_outline(combo)
    capture(application, combo.view().window(), "dropdown-options")
    # Qt suppresses release events briefly while opening its popup.
    QTest.qWait(application.doubleClickInterval())
    target = combo.model().index(combo.findData(ThemeMode.DARK.value), 0)
    QTest.mouseMove(combo.view().viewport(), combo.view().visualRect(target).center())
    QTest.mouseClick(combo.view().viewport(), Qt.LeftButton, pos=combo.view().visualRect(target).center())
    application.processEvents()
    assert window.theme.preferences.mode is ThemeMode.DARK
    assert not combo.view().isVisible()
    # Keyboard selection remains available with the custom arrow painting.
    combo.setFocus()
    QTest.keyClick(combo, Qt.Key_Up)
    assert window.theme.preferences.mode is ThemeMode.LIGHT
    window.theme.set_preferences(AppearanceSettings(mode=ThemeMode.DARK))
    QTest.mouseClick(combo, Qt.LeftButton, pos=QPoint(combo.width() - 12, combo.height() // 2))
    application.processEvents()
    assert combo.view().isVisible()
    assert_popup_outline(combo)
    capture(application, combo.view().window(), "dropdown-options-dark")
    QTest.keyClick(combo.view(), Qt.Key_Escape)
    assert not combo.view().isVisible()


def commit_color(application, page, name, value):
    edit = page.color_edits[name]
    edit.setFocus()
    edit.selectAll()
    QTest.keyClick(edit, Qt.Key_Backspace)
    QTest.keyClicks(edit, value)
    QTest.keyClick(edit, Qt.Key_Tab)
    application.processEvents()


def test_custom_colors_apply_globally_and_survive_mode_switch_and_restart(application, window):
    window.show_page(PageId.SQL)
    window.page(PageId.SQL).sql_editor.setPlainText("SELECT 1 AS value")
    QTest.mouseClick(window.page(PageId.SQL).query_button, Qt.LeftButton)
    wait_idle(application, window)
    window.show_page(PageId.SETTINGS)
    page = window.page(PageId.SETTINGS)
    page.mode_combo.setCurrentIndex(page.mode_combo.findData(ThemeMode.DARK.value))
    dialog = PresetEditor(window.service, theme=window.theme)
    original_icon = window.page(PageId.SQL).collect_button.icon().cacheKey()
    expected = ColorOverrides(accent="#ef946c", page_background="#151b22", background="#30363b",
                              foreground="#eeeeee", secondary_background="#454b50")
    for name, value in (("accent", "#EF946C"), ("page_background", "#151B22"), ("background", "#30363B"),
                        ("secondary_background", "#454B50"), ("foreground", "#EEEEEE")):
        commit_color(application, page, name, value)
    assert window.theme.preferences.active_colors == expected
    assert page.grab().toImage().pixelColor(5, 5).name() == expected.page_background
    assert page.overview.grab().toImage().pixelColor(5, 32).name() == expected.background
    for role in (QPalette.Window, QPalette.Base, QPalette.Button):
        assert application.palette().color(role).name() == expected.background
    assert QToolTip.palette().color(QPalette.ToolTipBase).name() == expected.secondary_background
    assert window.sidebar.palette().color(QPalette.Window).name() == "#141719"
    assert window.log_bar.palette().color(QPalette.Window).name() == "#202020"
    assert dialog.name_edit.palette().color(QPalette.Base).name() == expected.background
    assert window.page(PageId.SQL).sql_editor.palette().color(QPalette.Base).name() == expected.secondary_background
    assert window.page(PageId.SQL).result_tabs.current_pane().view.palette().color(QPalette.AlternateBase).name() == expected.secondary_background
    assert window.page(PageId.SQL).result_tabs.current_pane().view.palette().color(QPalette.Text).name() == expected.foreground
    # Collection is disabled until a preset exists.
    assert not window.page(PageId.SQL).collect_button.isEnabled()
    disabled = window.theme.current.colors["disabled_bg"]
    assert application.palette().color(QPalette.Disabled, QPalette.Base).name() == disabled
    assert window.page(PageId.SQL).collect_button.palette().color(QPalette.Button).name() == disabled
    primary = CdwButton("실행", variant=ButtonVariant.PRIMARY)
    primary.ensurePolished()
    assert primary.palette().color(QPalette.Button).name() == expected.accent
    primary.deleteLater()
    assert window.page(PageId.SQL).collect_button.icon().cacheKey() != original_icon
    fresh = CdwLineEdit()
    assert fresh.palette().color(QPalette.Base).name() == expected.background
    fresh.deleteLater()
    dialog.close()
    capture(application, window, "settings-custom-colors")

    page.mode_combo.setCurrentIndex(page.mode_combo.findData(ThemeMode.LIGHT.value))
    assert window.theme.preferences.active_colors == ColorOverrides()
    commit_color(application, page, "background", "#fffdf5")
    page.mode_combo.setCurrentIndex(page.mode_combo.findData(ThemeMode.DARK.value))
    assert window.theme.preferences.active_colors == expected
    assert page.color_edits["background"].text() == expected.background
    saved = window.theme.preferences
    config = window.service.config
    window.close()
    reopened = MainWindow(DesktopService(config))
    try:
        wait_idle(application, reopened)
        assert reopened.theme.preferences == saved
        assert saved.light_colors.background == "#fffdf5"
        assert reopened.theme.current.colors["surface"] == expected.background
        assert reopened.theme.current.colors["page_background"] == expected.page_background
        assert reopened.page(PageId.SETTINGS).color_edits["page_background"].text() == expected.page_background
        assert reopened.page(PageId.SETTINGS).color_edits["foreground"].text() == expected.foreground
        assert reopened.page(PageId.SETTINGS).color_edits["secondary_background"].text() == expected.secondary_background
    finally:
        reopened.close()


def test_color_validation_and_default_preserve_other_choices(application, window):
    window.show_page(PageId.SETTINGS)
    page = window.page(PageId.SETTINGS)
    commit_color(application, page, "background", "#fffdf5")
    before = window.theme.preferences
    commit_color(application, page, "background", "not-a-color")
    assert window.theme.preferences == window.service.load_appearance() == before
    assert page.color_edits["background"].text() == "#fffdf5"
    assert "#RRGGBB" in page.feedback.text()
    commit_color(application, page, "accent", "#804020")
    commit_color(application, page, "accent", "")
    assert window.theme.preferences.active_colors.accent == ""
    assert window.theme.preferences.active_colors.background == "#fffdf5"
    assert window.theme.current.colors["accent"] == "#137c6c"
    commit_color(application, page, "background", "")
    assert window.theme.current.colors["window"] == window.theme.current.colors["surface"] == "#f4f6fa"


def test_color_picker_accepts_and_cancel_preserves_saved_color(application, window):
    window.show_page(PageId.SETTINGS)
    field = window.page(PageId.SETTINGS).color_edits["accent"]
    failures = []

    def choose(accept):
        picker = application.activeModalWidget()
        try:
            assert isinstance(picker, CdwColorDialog)
            picker.setCurrentColor(QColor("#f09151" if accept else "#713c99"))
            capture(application, picker, "color-picker")
            buttons = picker.findChild(QDialogButtonBox)
            QTest.mouseClick(buttons.button(QDialogButtonBox.Ok if accept else QDialogButtonBox.Cancel), Qt.LeftButton)
        except Exception as exc:
            failures.append(exc)
            if picker is not None:
                picker.reject()

    for accept in (True, False):
        QTimer.singleShot(50, lambda accept=accept: choose(accept))
        QTest.mouseClick(field.action_button, Qt.LeftButton)
        assert not failures, failures
        assert field.text() == "#f09151"
        assert window.service.load_appearance().active_colors.accent == "#f09151"


def test_spin_buttons_and_compact_log_bar_follow_font_settings(application, window):
    window.show_page(PageId.SETTINGS)
    page = window.page(PageId.SETTINGS)
    application.processEvents()
    for spin in (page.font_size_spin, page.scale_spin):
        before = spin.value()
        QTest.mouseClick(spin, Qt.LeftButton, pos=QPoint(spin.width() - 12, spin.height() // 4))
        application.processEvents()
        assert spin.value() == before + spin.singleStep()
        QTest.mouseClick(spin, Qt.LeftButton, pos=QPoint(spin.width() - 12, spin.height() * 3 // 4))
        application.processEvents()
        assert spin.value() == before
        spin.setValue(spin.minimum())
        QTest.mouseClick(spin, Qt.LeftButton, pos=QPoint(spin.width() - 12, spin.height() * 3 // 4))
        assert spin.value() == spin.minimum()
        spin.setValue(before)
    small = window.log_bar.height()
    assert QFontMetrics(window.log_bar.font()).height() <= small < page.font_size_spin.height()
    page.font_size_spin.setValue(20)
    page.scale_spin.setValue(150)
    application.processEvents()
    large = window.log_bar.height()
    assert large > small
    assert QFontMetrics(window.log_bar.font()).height() <= large <= QFontMetrics(window.log_bar.font()).height() + 8
    page.font_size_spin.setValue(10)
    page.scale_spin.setValue(100)
    application.processEvents()
    assert window.log_bar.height() == small
    capture(application, window, "cdw-settings")


def test_sidebar_collapses_keeps_navigation_and_shows_names_on_hover(application, window):
    assert window.windowTitle().startswith("CDW")
    assert window.nav_buttons[PageId.SQL].text() == "데이터"
    assert window.nav_buttons[PageId.PIVOT].text() == "피벗"
    window.nav_buttons[PageId.PIVOT].click()
    assert window.pages.currentWidget().widget() is window.page(PageId.PIVOT)
    assert window.page(PageId.PIVOT).content.count() == 0
    window.nav_buttons[PageId.SQL].click()
    for page_id in window.nav_buttons:
        page = window.page(page_id)
        assert page.accessibleName() == page.SPEC.title
        assert not page.findChildren(CdwTitleArea, options=Qt.FindDirectChildrenOnly)
    assert not window.page(PageId.SQL).query_button.toolTip()
    assert window.page(PageId.SQL).refresh_tables_button.toolTip()
    width = window.sidebar.width()
    labels = {index: button.text() for index, button in window.nav_buttons.items()}
    QTest.mouseClick(window.sidebar.toggle_button, Qt.LeftButton)
    wait_motion(application, window)
    assert window.sidebar.collapsed
    assert window.sidebar.width() < width
    for index, button in window.nav_buttons.items():
        assert button.text() == ""
        assert button.toolTip() == labels[index]
        assert not button.icon().isNull()
    button = window.nav_buttons[PageId.SETTINGS]
    QTest.mouseClick(button, Qt.LeftButton)
    assert window.pages.currentWidget().widget().SPEC.id == PageId.SETTINGS
    center = button.rect().center()
    application.sendEvent(button, QHelpEvent(QEvent.ToolTip, center, button.mapToGlobal(center)))
    application.processEvents()
    assert QToolTip.text() == labels[PageId.SETTINGS]
    for popup in QApplication.topLevelWidgets():
        if popup.isVisible() and popup.windowType() == Qt.ToolTip:
            assert popup.windowFlags() & Qt.NoDropShadowWindowHint
            capture(application, popup, "sidebar-tooltip")
    QToolTip.hideText()
    capture(application, window, "cdw-sidebar-collapsed")
    window.theme.set_preferences(AppearanceSettings(ui_scale=1.5))
    application.processEvents()
    assert window.sidebar.collapsed
    assert all(not button.text() for button in window.nav_buttons.values())
    QTest.mouseClick(window.sidebar.toggle_button, Qt.LeftButton)
    wait_motion(application, window)
    assert not window.sidebar.collapsed
    assert {index: button.text() for index, button in window.nav_buttons.items()} == labels
    assert window.nav_buttons[PageId.SETTINGS].isChecked()


def test_theme_change_during_collection_keeps_data_and_editor(application, window):
    preset = replace(make_preset(window.service.config), arguments=("-c", "import time; time.sleep(0.3); print('[{\"value\":17}]')"))
    window.service.save_preset(preset)
    window.page(PageId.SQL).refresh_presets(preset.id)
    wait_idle(application, window)
    window.show_page(PageId.SQL)
    sql = "SELECT value FROM source.host_inventory"
    window.page(PageId.SQL).sql_editor.setPlainText(sql)
    window.page(PageId.SQL).collect()
    window.theme.set_preferences(AppearanceSettings(mode=ThemeMode.DARK).with_active_colors(accent="#85b4ff"))
    wait_idle(application, window)
    # Collection opens its own sheet. The previous draft remains available
    # through the recent SQL menu across the theme change.
    page = window.page(PageId.SQL)
    assert not page.sql_editor.toPlainText()
    page.drafts.menu.aboutToShow.emit()
    next(action for action in page.drafts.menu.actions() if action.text() == sql).trigger()
    assert page.sql_editor.toPlainText() == sql
    page.run_query()
    wait_idle(application, window)
    assert window.page(PageId.SQL).result_tabs.current_pane().current_result().rows == ((17,),)
    assert "1행 저장" in window.log_dialog.log_view.toPlainText()
    capture(application, window, "workspace-dark-blue")


def test_sidebar_drag_width_survives_collapse_and_font_scaling(application, window):
    window.show_page(PageId.SETTINGS)
    application.processEvents()
    initial = window.sidebar.width()
    handle = window.shell_splitter.handle(1)
    start = handle.rect().center()
    QTest.mousePress(handle, Qt.LeftButton, pos=start)
    QTest.mouseMove(handle, start + QPoint(80, 0), delay=50)
    QTest.mouseRelease(handle, Qt.LeftButton, pos=start + QPoint(80, 0))
    application.processEvents()
    resized = window.sidebar.width()
    assert resized > initial
    assert window.sidebar.minimumWidth() <= resized <= window.sidebar.maximumWidth()
    QTest.mouseClick(window.sidebar.toggle_button, Qt.LeftButton)
    wait_motion(application, window)
    assert window.sidebar.width() < initial
    QTest.mouseClick(window.sidebar.toggle_button, Qt.LeftButton)
    wait_motion(application, window)
    assert abs(window.sidebar.width() - resized) <= 1
    window.resize(window.width() + 100, window.height())
    application.processEvents()
    assert abs(window.sidebar.width() - resized) <= 1
    window.theme.set_preferences(AppearanceSettings(ui_scale=1.25))
    application.processEvents()
    assert abs(window.sidebar.width() - round(resized * 1.25)) <= 1
    capture(application, window, "sidebar-resized")


@pytest.mark.parametrize("mode", list(ThemeMode))
@pytest.mark.parametrize("accent", ["", "#85b4ff"])
def test_modes_and_custom_accent_are_applied(application, mode, accent):
    manager = ThemeManager(AppearanceSettings(mode=mode).with_active_colors(accent=accent))
    manager.activate()
    panel = CdwCard()
    layout = CdwVBoxLayout(panel, role=LayoutRole.CARD)
    label = CdwLabel("한글 · readable", role=TextRole.BODY)
    button = CdwButton("실행", variant=ButtonVariant.PRIMARY, icon=IconName.PLAY)
    layout.addWidget(label)
    layout.addWidget(button)
    panel.show()
    application.processEvents()
    assert button.icon().isNull() is False
    assert button.iconSize() == QSize(18, 18)
    assert label.palette().color(label.foregroundRole()).name() == manager.current.colors["text"]
    assert panel.palette().color(panel.backgroundRole()).name() == manager.current.colors["secondary_surface"]
    panel.close()
    panel.deleteLater()


def test_settings_only_show_appearance_and_reset(application, window):
    window.show_page(PageId.SETTINGS)
    page = window.page(PageId.SETTINGS)
    application.processEvents()
    assert len(page.findChildren(CdwSection)) == 1
    assert page.reset_button.isVisible()
    assert all(button.text() != "디자인 미리보기" for button in page.findChildren(CdwButton))
    assert all("현재 작업 환경" not in label.text() for label in page.findChildren(CdwLabel))


def test_dark_scaled_settings_remain_accessible(application, window):
    window.theme.set_preferences(AppearanceSettings(mode=ThemeMode.DARK, font_size=20, ui_scale=1.5))
    window.show_page(PageId.SETTINGS)
    application.processEvents()
    scroll = window.pages.currentWidget()
    assert scroll.verticalScrollBar().maximum() > 0
    for field in window.page(PageId.SETTINGS).findChildren(QLineEdit):
        # Spin-box internal editors are sized by Qt, other inputs by CDW.
        if isinstance(field, CdwLineEdit):
            assert field.height() >= QFontMetrics(field.font()).height()
    capture(application, window, "settings-large")


def test_icon_recoloring_variants_and_high_dpi(application):
    provider = IconProvider()
    for variant in IconVariant:
        for name in IconName:
            assert b"<svg" in svg_source(name, variant)
            icon = provider.icon(name, "#167cce", variant)
            pixmap = icon.pixmap(QSize(20, 20), 2.0)
            assert pixmap.size() == QSize(40, 40)
            assert pixmap.devicePixelRatio() == 2.0
            image = pixmap.toImage()
            painted = [image.pixelColor(x, y) for x in range(40) for y in range(40) if image.pixelColor(x, y).alpha() > 200]
            assert painted, (name, variant)
            assert all(abs(pixel.red() - 22) <= 1 and abs(pixel.green() - 124) <= 1 and abs(pixel.blue() - 206) <= 1 for pixel in painted)
    outline = provider.icon(IconName.HOME, "#167cce", IconVariant.OUTLINE).pixmap(24, 24).toImage()
    solid = provider.icon(IconName.HOME, "#167cce", IconVariant.SOLID).pixmap(24, 24).toImage()
    assert outline != solid


def test_internal_metric_modes_and_settings_validation():
    assert MetricRule(6).resolve(1.5) == 6
    assert MetricRule(20, MetricMode.SCALED).resolve(1.25) == 25
    bounded = MetricRule(8, MetricMode.CLAMPED, 6, 10)
    assert [bounded.resolve(scale) for scale in (0.5, 1.0, 2.0)] == [6, 8, 10]
    with pytest.raises(TypeError):
        resolve_style(AppearanceSettings()).metrics["padding_x"] = 100
    encoded = AppearanceSettings().to_dict()
    encoded["padding"] = 999
    with pytest.raises(ValueError):
        AppearanceSettings.from_dict(encoded)
    for value in (float("nan"), 0, 2):
        with pytest.raises(ValueError):
            AppearanceSettings(ui_scale=value)


def test_failed_save_preserves_running_theme(application):
    def reject(_):
        raise OSError("read-only profile")
    manager = ThemeManager(save=reject)
    manager.activate()
    before = manager.current
    with pytest.raises(OSError):
        manager.set_preferences(AppearanceSettings(mode=ThemeMode.DARK))
    assert manager.current is before


def test_page_code_uses_cdw_widget_and_layout_subclasses():
    # Architectural boundary: Qt widgets are only constructed inside the common layer.
    directory = Path(__file__).parents[1] / "src" / "cdw" / "ui"
    forbidden = {"QWidget", "QPushButton", "QLabel", "QLineEdit", "QComboBox", "QVBoxLayout", "QHBoxLayout",
                 "QFormLayout", "QDialog", "QMainWindow", "QPlainTextEdit", "QTableView", "QTableWidget", "QFrame"}
    for path in directory.rglob("*.py"):
        if path.name == "widgets.py":
            continue
        filename = str(path.relative_to(directory))
        tree = ast.parse(path.read_text(encoding="utf-8"))
        calls = {node.func.id for node in ast.walk(tree) if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)}
        assert not calls & forbidden, filename


def test_beside_field_buttons_blend_into_the_row(application, window):
    editor = PresetEditor(window.service, theme=window.theme)
    editor.tabs.setCurrentWidget(editor.parsing_page)
    dialog = RulesDialog(window, None, None, False)
    try:
        for view, field, button in (
            (editor, editor.parsing.infer_types_combo, editor.parsing.edit_rules_button),
            (dialog, dialog.source_combo, dialog.edit_button),
        ):
            view.show()
            for mode in (ThemeMode.LIGHT, ThemeMode.DARK):
                window.theme.set_preferences(AppearanceSettings(mode=mode))
                field.setFocus()
                application.processEvents()
                QTest.mouseMove(view.windowHandle(), field.mapTo(view, field.rect().center()))
                assert button.isVisible() and button.isEnabled()
                row = button.parentWidget()

                def fill(offset):
                    image = row.grab().toImage()
                    point = QPoint(button.x() + offset, button.geometry().center().y())
                    return image.pixelColor(point * image.devicePixelRatio())

                background = fill(-3)
                assert fill(4) == background
                QTest.mouseMove(view.windowHandle(), button.mapTo(view, button.rect().center()))
                application.processEvents()
                assert fill(4) == QColor(window.theme.current.colors["hover"])
                QTest.mouseMove(view.windowHandle(), field.mapTo(view, field.rect().center()))
                for reason in (Qt.MouseFocusReason, Qt.OtherFocusReason):
                    button.setFocus(reason)
                    application.processEvents()
                    assert button.hasFocus() and fill(4) == background
                    field.setFocus()
                button.setFocus(Qt.TabFocusReason)
                application.processEvents()
                assert fill(4) == QColor(window.theme.current.colors["hover"])
                button.setEnabled(False)
                application.processEvents()
                assert fill(4) == background
                button.setEnabled(True)
            view.hide()
    finally:
        dialog.close()
        editor.close()


def test_section_gap_field_buttons_and_type_width(application, window):
    from qtpy.QtWidgets import QStyle, QStyleOptionComboBox
    from cdw.ui.calculations import CalculationDialog

    editor = PresetEditor(window.service, theme=window.theme)
    editor.tabs.setCurrentWidget(editor.parsing_page)
    editor.show()
    calc = CalculationDialog(window, {})
    calc.show()
    try:
        tab = editor.parsing
        box = calc.fields.assume
        box.setCurrentIndex(box.findData("datetime"))
        for scale in (0.8, 1., 1.25, 1.5):
            window.theme.set_preferences(AppearanceSettings(ui_scale=scale))
            QTest.qWait(60)
            assert tab.calculations.y() - tab.type_row.geometry().bottom() - 1 == window.theme.current.metric("section_gap")
            assert tab.edit_rules_button.variant == ButtonVariant.TOOL
            assert tab.edit_rules_button.property("cdwBesideField")
            option = QStyleOptionComboBox()
            box.initStyleOption(option)
            rect = box.style().subControlRect(QStyle.CC_ComboBox, option, QStyle.SC_ComboBoxEditField, box)
            assert rect.width() >= box.fontMetrics().horizontalAdvance(box.currentText())
    finally:
        calc.close()
        editor.close()


def test_toolbar_tooltip_has_frame_in_both_themes(application, window):
    button = window.page(PageId.SQL).results.toolbar.new_button
    for mode in (ThemeMode.DARK, ThemeMode.LIGHT):
        window.theme.set_preferences(AppearanceSettings(mode=mode))
        center = button.rect().center()
        application.sendEvent(button, QHelpEvent(QEvent.ToolTip, center, button.mapToGlobal(center)))
        application.processEvents()
        tip = next(widget for widget in application.topLevelWidgets()
                   if widget.isVisible() and widget.windowType() == Qt.ToolTip)
        try:
            assert QToolTip.text() == button.toolTip()
            metrics = tip.fontMetrics()
            assert tip.height() <= metrics.height() + 16
            assert tip.width() <= metrics.horizontalAdvance(button.toolTip()) + 24
            image = tip.grab().toImage()
            colors = window.theme.current.colors
            x, y = image.width() // 2, image.height() // 2
            for point in ((0, y), (image.width() - 1, y), (x, 0), (x, image.height() - 1)):
                assert image.pixelColor(*point).name() == colors["control_outline"]
            assert image.pixelColor(3, 3).name() == colors["tooltip_bg"]
        finally:
            tip.hide()


def test_toolbar_menu_has_frame_in_both_themes(application, window):
    page = window.page(PageId.SQL)
    menu = page.sql_panel.menu
    for mode in (ThemeMode.DARK, ThemeMode.LIGHT):
        window.theme.set_preferences(AppearanceSettings(mode=mode))
        menu.popup(page.mapToGlobal(QPoint(10, 10)))
        try:
            application.processEvents()
            pixels = menu.grab().toImage()
            outline = window.theme.current.colors["control_outline"]
            assert pixels.pixelColor(0, pixels.height() // 2).name() == outline
            assert pixels.pixelColor(pixels.width() // 2, 0).name() == outline
        finally:
            menu.close()


def test_environment_header_selection_and_row_moves(application, window):
    editor = EnvironmentEditor(theme=window.theme)
    editor.load_environment({"A": "A", "B": "A", "C": "c"})
    editor.resize(800, 300)
    editor.show()
    try:
        application.processEvents()
        table, actions = editor.table, editor.row_actions
        header = table.horizontalHeader()
        for col in (1, 0, 1):
            point = QPoint(header.sectionViewportPosition(col) + 10, header.height() // 2)
            QTest.mouseClick(header.viewport(), Qt.LeftButton, pos=point)
            assert [(i.row(), i.column()) for i in table.selectedIndexes()] == [(r, col) for r in range(3)]
            assert not any(b.isEnabled() for b in (actions.remove, actions.up, actions.down))
        editor.find_button.click()
        bar = editor.find_bar
        bar.query.setText("A")
        bar.selection.setChecked(True)
        assert [(r, c) for r, c, _ in bar.hits] == [(0, 1), (1, 1)]
        bar.close_find()
        table.selectRow(1)
        actions.up.click()
        assert table.selected_rows() == (0,)
        assert table.item(0, 0).text() == "B"
        editor.undo_button.click()
        assert table.selected_rows() == (1,) and table.item(0, 0).text() == "A"
        editor.redo_button.click()
        assert table.selected_rows() == (0,) and table.item(0, 0).text() == "B"
        editor.load_environment(dict.fromkeys("ABCDE", "value"))
        table._select_rows([0, 1, 3])
        actions.down.click()
        assert table.selected_rows() == (1, 2, 4)
        assert [table.item(i, 0).text() for i in range(5)] == list("CABED")
        editor.undo_button.click()
        assert table.selected_rows() == (0, 1, 3)
        assert [table.item(i, 0).text() for i in range(5)] == list("ABCDE")
    finally:
        editor.close()
