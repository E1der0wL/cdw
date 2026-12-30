"""Window sizing, shared SQL gutters and keyboard focus during UI updates."""

from qtpy.QtCore import QRect, QSize, Qt
from qtpy.QtTest import QTest

from cdw.domain.appearance import AppearanceSettings
from cdw.ui.design.icons import IconName
from cdw.ui.main_window import MainWindow
from cdw.ui.panels import Panel, PanelList, PaneIconButton
from cdw.ui.pages.base import PageId
from cdw.ui.parameters import ParameterEdit
from cdw.ui.plan_step import StepDialog
from cdw.ui.preset_editor import PresetEditor
from cdw.ui.rules_dialog import RulesDialog
from cdw.ui.task_editor import TaskEditor
from cdw.ui.widgets import CdwButton, CdwDialogScrollArea, CdwMessageBox, CdwSection
from test_result_workflow_ui import application, idle, window
from test_task_plans import wait_for


def test_main_window_reopens_normal_and_maximized(application, window, monkeypatch):
    # The offscreen platform's default display is narrower than CDW's minimum width.
    screen = window.screen()
    monkeypatch.setattr(screen, "availableGeometry", lambda: QRect(0, 0, 1600, 1000))
    size = QSize(1188, 741)
    window.resize(size)
    application.processEvents()
    window.close()
    for maximized in (False, True):
        reopened = MainWindow(window.service)
        try:
            reopened.show()
            idle(application, reopened)
            assert reopened.isMaximized() == maximized
            if maximized:
                reopened.showNormal()
                application.processEvents()
            assert reopened.size() == size
            reopened.showMaximized()
            application.processEvents()
        finally:
            reopened.close()
    monkeypatch.setattr(screen, "availableGeometry", lambda: QRect(0, 0, 1050, 690))
    smaller = MainWindow(window.service)
    try:
        smaller.show()
        idle(application, smaller)
        smaller.showNormal()
        application.processEvents()
        assert smaller.size() == QSize(1050, 690)
    finally:
        smaller.close()


def test_parameter_dialog_fits_content_caps_height_and_respects_resize(application, window):
    dialog = ParameterEdit(None, window)
    try:
        dialog.show()
        QTest.qWait(40)
        available = dialog.screen().availableGeometry()
        initial = dialog.size()
        assert initial.width() == min(560, round(available.width() * .85))
        dialog.kind.setCurrentIndex(dialog.kind.findData("mapping"))
        wait_for(lambda: dialog.height() > initial.height())
        for _ in range(30):
            dialog.options.add_button.click()
        wait_for(lambda: dialog.height() == round(available.height() * .85))
        assert dialog.form_scroll.verticalScrollBar().maximum() > 0
        assert dialog.submit_button.visibleRegion().boundingRect() == dialog.submit_button.rect()
        dialog.kind.setCurrentIndex(0)
        wait_for(lambda: dialog.size() == initial)
        resized = initial + QSize(12, 20)
        dialog.resize(resized)
        dialog.kind.setCurrentIndex(dialog.kind.findData("mapping"))
        QTest.qWait(40)
        assert dialog.size() == resized
    finally:
        dialog.reject()


def test_dialog_widths_and_wrapping(application, window):
    window.theme.set_preferences(AppearanceSettings(ui_scale=1.25))
    box = CdwMessageBox(window)
    box.setText("Details\n" * 300)
    step = StepDialog("filter", {"jobs": ("name", "id")}, {"name": "result", "input": "jobs"}, window)
    rules = RulesDialog(window, None, None, False)
    for dialog, width in ((box, 420), (step, 560), (rules, 760)):
        try:
            dialog.show()
            QTest.qWait(50)
            available = dialog.screen().availableGeometry()
            assert dialog.width() == min(round(available.width() * .85), round(width * 1.25))
            assert dialog.height() <= round(available.height() * .85)
            if dialog is box:
                assert box.findChild(CdwDialogScrollArea).verticalScrollBar().maximum() > 0
                assert box.buttons.visibleRegion().boundingRect() == box.buttons.rect()
            if dialog is step:
                assert not step.form_scroll.verticalScrollBar().maximum()
        finally:
            dialog.reject()


def test_data_and_task_share_editor_gutter(application, window):
    page = window.page(PageId.SQL)
    def check(outer, split, sql, results):
        padding = window.theme.current.metric("section_padding")
        handle = outer.handle(1)
        assert handle.width() == window.theme.current.metric("section_gap")
        assert handle.height() == outer.widget(0).height() == outer.widget(1).height()
        line = split.handle(1)
        assert line.height() == window.theme.current.metric("section_gap")
        assert line.width() - 2 * padding == sql.width() == results.width()
        assert sql.mapTo(split, sql.rect().bottomLeft()).y() + 1 + padding == line.y()
        assert results.mapTo(split, results.rect().topLeft()).y() == line.y() + line.height() + padding

    check(page.workspace_split, page.query_split, page.sql_editor, page.results.toolbar)
    for key, kind in ((PageId.SQL, PresetEditor), (PageId.TASKS, TaskEditor)):
        window.show_page(key)
        page = window.page(key)
        page.new_button.click()
        QTest.qWait(60)
        editor = page.editor
        assert isinstance(editor, kind)
        style = window.theme.current
        assert editor.name_edit.property("cdwEditorName")
        assert not editor.name_edit.property("cdwOutlined")
        assert editor.save_button.icon_name == IconName.CHECK
        assert not editor.save_button.icon().isNull()
        assert editor.save_button.minimumWidth() == 0
        assert editor.save_button.y() >= style.metric("gap")
        assert editor.toolbar.width() - editor.save_button.geometry().right() - 1 == style.metric("editor_bar_inset")
        back = editor.back_button
        assert all(editor.toolbar.isAncestorOf(widget) for widget in (back, editor.name_edit, editor.save_button))
        if isinstance(editor, PresetEditor):
            assert editor.toolbar.isAncestorOf(editor.preview_button)
        assert not back.text() and not back.icon().isNull()
        assert back.toolTip() == back.accessibleName() == ("데이터" if key == PageId.SQL else "작업 목록")
        assert editor.window() is window and editor.isVisible() and not page.overview.isVisible()
        assert application.activeModalWidget() is None
        if isinstance(editor, TaskEditor):
            plan = editor.data_editor
            check(plan.workspace_split, plan.split, plan.sql, plan.preview)
            field = plan.step_name.geometry()
            assert plan.step_name.property("cdwOutlined")
            assert field.height() == max(style.metric("header_action"), plan.step_name.fontMetrics().height()) + 4 * style.metric("border")
            assert field.top() >= style.metric("gap_small")
            assert plan.toolbar.height() - field.bottom() - 1 >= style.metric("gap_small")
            assert plan.toolbar.width() - field.right() - 1 == style.metric("padding_x")
        editor.back_button.click()
        assert page.editor is None and page.overview.isVisible()


def test_narrow_task_toolbar_keeps_step_name_and_moves_helpers_to_menu(application, window):
    window.show_page(PageId.TASKS)
    tasks = window.page(PageId.TASKS)
    tasks.new_button.click()
    plan = tasks.editor.data_editor
    panel = plan.sql_panel
    window.resize(960, 680)
    wait_for(lambda: not window.pages.transition.running and panel.buttons["sort"].isHidden())
    assert plan.step_name.width() >= plan.step_name.minimumSizeHint().width()
    wait_for(lambda: panel.more_button.visibleRegion().boundingRect().width() == panel.more_button.width())
    for button in panel.buttons.values():
        action = next(a for a in panel.menu.actions() if a.text() == button.accessibleName())
        assert action.isVisible() == button.isHidden()
    window.resize(1480, 850)
    wait_for(lambda: all(b.isVisible() for b in panel.buttons.values()))
    labels = {b.accessibleName() for b in panel.buttons.values()}
    assert all(not a.isVisible() for a in panel.menu.actions() if a.text() in labels)
    tasks.editor.reject()


def test_editor_inline_title_and_tab_underline(application, window):
    for key in (PageId.SQL, PageId.TASKS):
        window.show_page(key)
        page = window.page(key)
        page.new_button.click()
        editor = page.editor
        try:
            field, tabs = editor.name_edit, editor.tabs
            bar = tabs.tabBar()
            wait_for(lambda: field.hasFocus() and not window.pages.transition.running)
            QTest.keyClicks(field, "daily")
            QTest.keyClick(field, Qt.Key_Return)
            assert not field.hasFocus() and field.text() == "daily"
            assert page.editor is editor
            QTest.mouseClick(field, Qt.LeftButton)
            assert field.hasFocus()
            field.selectAll()
            QTest.keyClicks(field, "discard")
            QTest.keyClick(field, Qt.Key_Escape)
            assert not field.hasFocus() and field.text() == "daily"
            assert page.editor is editor

            QTest.mouseClick(field, Qt.LeftButton)
            long_name = "inventory " * 35
            field.setText(long_name)
            application.processEvents()
            assert editor.save_button.visibleRegion().boundingRect() == editor.save_button.rect()
            assert field.geometry().right() < editor.save_button.x()
            for index in (1, 0):
                QTest.mouseClick(bar, Qt.LeftButton, pos=bar.tabRect(index).center())
                application.processEvents()
                assert tabs.currentIndex() == index and field.text() == long_name
                image = tabs.grab().toImage()
                ratio = image.devicePixelRatio()
                y = round(bar.geometry().bottom() * ratio)
                for i in (0, 1):
                    x = round((bar.x() + bar.tabRect(i).center().x()) * ratio)
                    color = window.theme.current.colors["accent" if i == index else "border"]
                    assert image.pixelColor(x, y).name() == color
        finally:
            editor.reject()


def test_preset_save_edit_refresh_do_not_focus_sql_fold(application, window):
    page = window.page(PageId.SQL)
    page.fold_button.click()
    application.processEvents()

    def save():
        dialog = page.editor
        if dialog.original:
            assert not dialog.name_edit.hasFocus()
        dialog.name_edit.setText("Focus")
        dialog.command_edit.setText("echo 42")
        dialog.save_button.click()
        if dialog.isVisible():
            dialog.reject()

    for button in (page.new_button, page.edit_button, page.refresh_tables_button):
        button.setFocus()
        QTest.mouseClick(button, Qt.LeftButton)
        if button is not page.refresh_tables_button:
            save()
        assert window.focusWidget() is not page.fold_button
        idle(application, window)
        assert page.selected_preset_id
        assert window.focusWidget() is page.schema_tree
        assert page.sql_editor.height() == 0
    page.fold_button.click()
    page.sql_editor.setFocus()
    page.refresh_tables()
    idle(application, window)
    assert window.focusWidget() is page.sql_editor


def test_main_window_keeps_both_drafts_and_asks_before_discard(application, window, monkeypatch):
    prompts = []
    answer = CdwMessageBox.No

    def confirm(parent, *args):
        prompts.append(parent)
        return answer

    monkeypatch.setattr(CdwMessageBox, "question", confirm)
    sql, tasks = window.page(PageId.SQL), window.page(PageId.TASKS)
    sql.sql_editor.setPlainText("SELECT 42")
    sql.new_button.click()
    preset = sql.editor
    preset.command_edit.setText("echo sample")
    preset.tabs.setCurrentIndex(1)
    window.show_page(PageId.TASKS)
    tasks.new_button.click()
    task = tasks.editor
    task.data_editor.sql.setPlainText("SELECT unfinished")
    window.show_page(PageId.SQL)
    assert preset is sql.editor and preset.tabs.currentIndex() == 1
    assert not prompts
    preset.back_button.click()
    assert prompts == [preset] and sql.editor is preset
    window.show_page(PageId.TASKS)
    assert task is tasks.editor and task.data_editor.sql.toPlainText() == "SELECT unfinished"
    assert not window.close()
    assert prompts[-1] is task and tasks.editor is task and sql.editor is preset
    answer = CdwMessageBox.Yes
    window.show_page(PageId.SQL)
    preset.back_button.click()
    assert sql.editor is None and sql.sql_editor.toPlainText() == "SELECT 42"
    assert window.close()
    assert tasks.editor is None


def test_sidebar_collapse_reclaims_space_and_restores_sizes(application, window):
    window.show_page(PageId.TASKS)
    tasks = window.page(PageId.TASKS)
    tasks.new_button.click()
    sidebar = tasks.editor.data_editor.sidebar
    QTest.qWait(60)
    sizes = sidebar.panes.sizes()
    a, b = sidebar.sources, sidebar.steps
    handle = sidebar.panes.handle(1)
    assert handle.width() == sidebar.width()
    padding = window.theme.current.metric("section_padding")
    for pane in (a, b):
        assert pane.toggle.x() == 0
        style = window.theme.current
        assert pane.toggle.width() == pane.toggle.height() == style.metric("pane_action")
        assert pane.heading.x() - pane.toggle.width() == style.metric("gap_small")
        actions = [pane.header.itemAt(i).widget() for i in range(pane.header.count())]
        assert all(button.size() == pane.toggle.size() for button in actions)
        assert pane.actions.x() + actions[-1].geometry().right() == pane.rect().right()
        for left, right in zip(actions, actions[1:]):
            assert right.x() - left.geometry().right() - 1 == style.metric("header_gap")
    assert a.table.x() == b.table.x() == padding
    assert a.table.width() == b.table.width() == sidebar.width() - 2 * padding
    image = handle.grab().toImage()
    y = round(handle.rect().center().y() * image.devicePixelRatio())
    line = image.pixelColor(image.width() // 2, y)
    assert line != image.pixelColor(image.width() // 2, 0)
    assert image.pixelColor(0, y) == line == image.pixelColor(image.width() - 1, y)
    header_height = a.title_row.geometry().height()
    QTest.mouseClick(a.heading, Qt.LeftButton)
    wait_for(lambda: a.height() < sizes[0] and b.height() > sizes[1])
    assert not a.table.isVisible() and a.height() == a.title_row.sizeHint().height() == header_height
    b.toggle.click()
    wait_for(lambda: b.height() == b.title_row.sizeHint().height())
    assert b.y() == a.height() + sidebar.panes.handleWidth()
    a.toggle.click()
    wait_for(lambda: a.height() > sizes[0])
    b.toggle.click()
    wait_for(lambda: sidebar.panes.sizes() == sizes)
    assert a.table.isVisible() and b.table.isVisible()
    tasks.editor.back_button.click()
    assert tasks.editor is None


def test_close_cancels_editor_preview_before_disposing_service(application, window, monkeypatch):
    from threading import Event
    started, cancelled = Event(), Event()

    def preview(candidate, cancel):
        started.set()
        if cancel.wait(8):
            cancelled.set()

    monkeypatch.setattr(window.service, "preview", preview)
    monkeypatch.setattr(CdwMessageBox, "question", lambda *_: CdwMessageBox.Yes)
    page = window.page(PageId.SQL)
    page.new_button.click()
    editor = page.editor
    editor.name_edit.setText("preview")
    editor.command_edit.setText("echo example")
    editor.preview_button.click()
    wait_for(started.is_set)
    assert editor.busy_overlay.parentWidget() is window
    assert not window.close()
    wait_for(lambda: not window.isVisible())
    assert cancelled.is_set() and page.editor is None


def test_catalog_folding_returns_space_and_restores_custom_width(application, window):
    page = window.page(PageId.SQL)
    split = page.workspace_split
    split.setSizes([298, 680])
    application.processEvents()
    sizes = split.sizes()
    panel = page.catalog
    panel.toggle.click()
    wait_for(lambda: split.sizes()[0] < sizes[0] and split.sizes()[1] > sizes[1])
    assert not page.schema_tree.isVisible() and not page.collect_button.isVisible()
    assert split.handle(1).x() == panel.width()
    left = panel.mapTo(window, panel.toggle.geometry().topLeft()).x()
    right = panel.mapTo(window, panel.heading.geometry().topRight()).x()
    nav = window.shell_splitter.handle(1)
    divider = split.handle(1)
    start = nav.mapTo(window, nav.rect().center()).x()
    end = divider.mapTo(window, divider.rect().center()).x()
    # The folded chevron occupies the middle third of its square button.
    assert abs(left + panel.toggle.width() // 3 - start - (end - right)) <= 3
    panel.toggle.click()
    wait_for(lambda: split.sizes() == sizes)
    assert page.schema_tree.isVisible() and page.collect_button.isVisible()


def test_compact_actions_and_foldable_sections_are_limited_to_sidebars(application, window):
    for key in (PageId.HOME, PageId.SCHEDULER, PageId.TASKS, PageId.SETTINGS):
        page = window.page(key)
        assert not page.findChildren(Panel)
        assert not page.findChildren(PanelList)
        assert not page.findChildren(PaneIconButton)
        buttons = [section.header.itemAt(i).widget() for section in page.findChildren(CdwSection)
                   for i in range(1, section.header.count())]
        assert buttons
        for button in buttons:
            assert isinstance(button, CdwButton) and button.text()
            assert not button.property("cdwHeaderAction")
            assert button.iconSize().width() == window.theme.current.metric("icon")
    window.show_page(PageId.SQL)
    data = window.page(PageId.SQL)
    data.db_menu_button.click()
    schema_action = data.schema_action
    QTest.mouseClick(data.db_menu, Qt.LeftButton, pos=data.db_menu.actionGeometry(schema_action).center())
    schema = data.properties
    assert schema.actions.isVisible() and schema.grid.verticalHeader().isVisible()
    fields = (schema.name_edit, schema.path_edit, schema.table_combo, schema.match_combo)
    assert all(field.property("cdwOutlined") for field in fields)
    assert len({field.height() for field in fields}) == 1
    assert schema.name_edit.height() < schema.save_button.height()
    assert schema.grid.property("cdwAttached")
    assert schema.grid.showGrid() and schema.add_button.text()
    assert isinstance(window.page(PageId.SQL).catalog, Panel)
