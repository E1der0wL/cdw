"""Window sizing, shared SQL gutters and keyboard focus during UI updates."""

from qtpy.QtCore import QMargins, QPoint, QRect, QSize, Qt
from qtpy.QtTest import QTest

from cdw.domain.appearance import AppearanceSettings
from cdw.ui.design.icons import IconName
from cdw.ui.main_window import MainWindow
from cdw.ui.panels import Panel, PaneIconButton
from cdw.ui.plan.sidebar import PanelList
from cdw.ui.pages.base import PageId
from cdw.ui.parameters import ParameterEdit
from cdw.ui.sql_tools.dialog import StepDialog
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
        fields = dialog.options
        assert fields.table.columnCount() == 2
        assert fields.toolbar.height() == 44
        assert [fields.table.horizontalHeaderItem(i).text() for i in range(2)] == ["표시 이름", "실제 옵션"]
        for _ in range(3):
            fields.add_button.click()
        QTest.qWait(80)
        four_rows = dialog.height()
        assert four_rows <= round(available.height() * .85)
        for _ in range(27):
            fields.add_button.click()
        wait_for(lambda: fields.table.verticalScrollBar().maximum() > 0)
        assert dialog.height() == four_rows
        assert fields.table.rowCount() == 31 and fields.table.currentRow() == 30
        assert fields.table.rowAt(0) == 27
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


def test_pages_apply_outer_margin_once(application, window):
    for key in PageId:
        window.show_page(key)
        page = window.page(key)
        application.processEvents()
        # A page transition briefly paints the previous page at a sliding offset.
        wait_for(lambda: not window.pages.transition.running)
        margin = window.theme.current.metric("page_margin")
        assert page.page_layout.contentsMargins() == QMargins(margin, margin, margin, margin)
        assert page.overview.geometry() == page.rect().adjusted(margin, margin, -margin, -margin)
        inset = 0 if key == PageId.SQL else window.theme.current.metric("card_margin")
        assert page.content.contentsMargins() == QMargins(inset, inset, inset, inset)
        image = page.grab().toImage()
        colors = window.theme.current.colors
        y = margin + 16
        shell = window.shell_splitter
        frame = shell.grab().toImage()
        left = shell.handle(1).geometry().right() + 1
        assert frame.pixelColor(left - 1, y).name() in (colors["border"], colors["accent"])
        for start, direction in ((left, 1), (frame.width() - 1, -1)):
            assert all(frame.pixelColor(start + direction * x, y).name() == colors["page_background"]
                       for x in range(margin)), (key, start)
            assert frame.pixelColor(start + direction * margin, y).name() == colors["border"]
        assert image.pixelColor(margin - 1, y).name() == colors["page_background"]
        assert image.pixelColor(margin, y).name() == colors["border"]
        assert image.pixelColor(margin + 1, y).name() == colors["window"]
        if key == PageId.SQL:
            for splitter in (page.workspace_split, page.query_split):
                point = splitter.handle(1).mapTo(page, QPoint(1, 1))
                assert image.pixelColor(point).name() == colors["page_background"]
        for section in page.findChildren(CdwSection):
            assert section.content.contentsMargins().isNull()
        if key == PageId.PROFILE:
            assert page.content.itemAt(0).widget().contentsMargins().isNull()


def test_log_click_keeps_editor_focus_after_close(application, window):
    page = window.page(PageId.SQL)
    window.activateWindow()
    page.sql_editor.setFocus()
    application.processEvents()
    assert page.sql_editor.hasFocus()
    for close in (window.log_dialog.close_button.click, window.log_dialog.close,
                  lambda: QTest.keyClick(window.log_dialog, Qt.Key_Escape)):
        QTest.mouseClick(window.log_bar, Qt.LeftButton)
        application.processEvents()
        assert window.log_dialog.isVisible()
        close()
        window.activateWindow()
        application.processEvents()
        assert page.sql_editor.hasFocus() and not window.log_bar.hasFocus()


def test_splitter_line_and_dots_at_all_scales(application, window):
    page = window.page(PageId.SQL)
    for scale, diameter in ((1, 2), (1.1, 2), (1.25, 2), (1.4, 2), (1.5, 3)):
        window.theme.set_preferences(AppearanceSettings(ui_scale=scale))
        application.processEvents()
        accent = window.theme.current.colors["accent"]
        for split in (page.workspace_split, page.query_split):
            handle = split.handle(1)
            handle.setAttribute(Qt.WA_UnderMouse, True)
            image = handle.grab().toImage()
            handle.setAttribute(Qt.WA_UnderMouse, False)
            if split.orientation() == Qt.Horizontal:
                colors = [image.pixelColor(x, image.height() // 3).name() for x in range(image.width())]
            else:
                colors = [image.pixelColor(image.width() // 3, y).name() for y in range(image.height())]
            assert accent in colors
            tolerance = 0 if image.devicePixelRatio() == 1 else 1
            assert abs(colors.index(accent) - colors[::-1].index(accent)) <= tolerance

            idle_image = handle.grab().toImage()
            if split.orientation() == Qt.Horizontal:
                strip = [idle_image.pixel(idle_image.width() // 2, y) for y in range(idle_image.height())]
            else:
                strip = [idle_image.pixel(x, idle_image.height() // 2) for x in range(idle_image.width())]
            dots = [i for i, pixel in enumerate(strip) if pixel != strip[0]]
            assert dots
            # Three dots and two gaps, with fractional edges from antialiasing.
            assert abs(dots[-1] - dots[0] + 1 - 5 * diameter * idle_image.devicePixelRatio()) <= 2
            assert abs(dots[0] - (len(strip) - 1 - dots[-1])) <= 1


def test_data_and_task_share_editor_gutter(application, window):
    page = window.page(PageId.SQL)
    def check(outer, split, sql, results):
        panel = outer.widget(0)
        assert panel.contentsRect() == panel.rect()
        frame = panel.grab().toImage()
        for y in (0, frame.height() - 1):
            assert frame.pixelColor(frame.width() // 2, y).name() == window.theme.current.colors["border"]
        assert split.contentsRect() == split.rect()
        handle = outer.handle(1)
        assert handle.width() == window.theme.current.metric("gap_small")
        assert handle.height() == outer.widget(0).height() == outer.widget(1).height()
        line = split.handle(1)
        assert line.height() == handle.width()
        assert line.width() == sql.width() == results.width() == split.width()
        assert sql.mapTo(split, sql.rect().bottomLeft()).y() + 1 == line.y()
        assert results.mapTo(split, results.rect().topLeft()).y() == line.y() + line.height()

    check(page.workspace_split, page.query_split, page.sql_editor, page.results.toolbar)
    margin = window.theme.current.metric("page_margin")
    assert page.sidebar.mapTo(page, QPoint()) == QPoint(margin, margin)
    assert page.sql_panel.mapTo(page, QPoint()).y() == margin
    assert page.results.mapTo(page, page.results.rect().bottomRight()) == page.rect().bottomRight() - QPoint(margin, margin)
    for key, kind in ((PageId.SQL, PresetEditor), (PageId.TASKS, TaskEditor)):
        window.show_page(key)
        page = window.page(key)
        page.new_button.click()
        QTest.qWait(60)
        editor = page.editor
        assert isinstance(editor, kind)
        style = window.theme.current
        for index in range(editor.tabs.count()):
            scroll = editor.tabs.widget(index)
            assert scroll.parentWidget().contentsMargins().isNull()
            inset = style.metric("section_padding")
            tab = scroll.widget()
            assert tab.layout().contentsMargins() == QMargins(inset, inset, inset, inset)
        border = style.metric("border")
        bounds = editor.tabs.geometry()
        assert bounds.left() == editor.width() - 1 - bounds.right() == editor.height() - 1 - bounds.bottom() == border
        image = editor.grab().toImage()
        for x, y in ((0, image.height() // 2), (image.width() - 1, image.height() // 2),
                     (image.width() // 2, image.height() - 1)):
            assert image.pixelColor(x, y).name() == style.colors["border"].lower()
        assert editor.name_edit.property("cdwEditorName")
        assert not editor.name_edit.property("cdwOutlined")
        assert editor.save_button.icon_name == IconName.CHECK
        assert not editor.save_button.icon().isNull()
        assert editor.save_button.minimumWidth() == 0
        assert editor.toolbar.height() == style.metric("toolbar_height")
        assert editor.save_button.height() == style.metric("editor_action_height") == 31
        assert editor.toolbar.y() + editor.save_button.y() == style.metric("editor_bar_inset")
        assert abs(editor.save_button.geometry().center().y() - editor.toolbar.rect().center().y()) <= 1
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
            check(plan.workspace_split, plan.split, plan.sql, plan.preview_toolbar)
            tabs = editor.tabs
            inset = style.metric("section_padding")
            start = plan.sidebar.mapTo(tabs, QPoint())
            end = plan.preview.mapTo(tabs, plan.preview.rect().bottomRight())
            assert start == QPoint(inset, tabs.tabBar().geometry().bottom() + 1 + inset)
            assert end == tabs.rect().bottomRight() - QPoint(inset, inset)
            assert plan.sidebar.sources.heading.text() == "데이터"
            assert plan.preview.isVisible() and plan.preview.frameWidth() > 0
            assert plan.preview_toolbar.height() == plan.toolbar.height()
            assert plan.preview_toolbar.geometry().bottom() + 1 == plan.preview.y()
            assert plan.preview_toolbar.title_divider.isHidden()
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


def test_sql_fold_mouse_and_keyboard_highlight(application, window):
    page = window.page(PageId.SQL)
    button = page.fold_button
    wait_for(lambda: not window.pages.transition.running)

    def move_to(widget):
        QTest.mouseMove(window.windowHandle(), widget.mapTo(window, widget.rect().center()))
        application.processEvents()

    def fill():
        image = button.grab().toImage()
        return image.pixelColor(4, image.height() // 2)

    page.sql_editor.setFocus()
    move_to(page.sql_panel.heading)
    normal = fill()
    move_to(button)
    assert fill() != normal
    QTest.mouseClick(button, Qt.LeftButton)
    move_to(page.sql_panel.heading)
    assert not button.hasFocus() and fill() == normal
    assert page.sql_editor.height() == 0

    page.table_tree.setFocus()
    QTest.keyClick(page.table_tree, Qt.Key_Tab)
    assert button.hasFocus() and fill() != normal
    QTest.keyClick(button, Qt.Key_Space)
    assert page.sql_editor.height() > 0 and fill() != normal
    move_to(button)
    QTest.mouseClick(button, Qt.LeftButton)
    move_to(page.sql_panel.heading)
    assert fill() == normal


def test_refresh_keeps_focus_in_the_selected_panel(application, window):
    page = window.page(PageId.SQL)
    for tree in (page.table_tree, page.schema_tree):
        tree.setFocus()
        assert tree.hasFocus()
        page.refresh_tables()
        assert not page.fold_button.hasFocus()
        idle(application, window)
        assert tree.hasFocus()


def test_preset_save_edit_refresh_do_not_focus_sql_fold(application, window):
    page = window.page(PageId.SQL)
    page.fold_button.click()
    application.processEvents()

    def save():
        dialog = page.editor
        if dialog.original:
            assert not dialog.name_edit.hasFocus()
        dialog.name_edit.setText("focus")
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
    assert sidebar.property("cdwSurface") == "sidePanel"
    assert handle.width() == sidebar.width() - 2 * window.theme.current.metric("border")
    style = window.theme.current
    padding = style.metric("padding_x") - style.metric("border")
    outer = sidebar.layout().contentsMargins()
    assert outer.bottom() == style.metric("padding_x")
    assert a.toggle.mapTo(sidebar, QPoint()).y() == outer.bottom()
    toolbar = tasks.editor.data_editor.toolbar
    assert a.heading.mapTo(sidebar, a.heading.rect().center()).y() == toolbar.rect().center().y()
    for pane in (a, b):
        assert pane.toggle.x() == padding
        assert pane.toggle.width() == pane.toggle.height() == style.metric("pane_action")
        assert pane.heading.x() - pane.toggle.geometry().right() - 1 == style.metric("gap_small")
        actions = [pane.header.itemAt(i).widget() for i in range(pane.header.count())]
        assert all(button.size() == pane.toggle.size() for button in actions)
        assert pane.actions.x() + actions[-1].geometry().right() == pane.rect().right() - pane.toggle.x()
        for left, right in zip(actions, actions[1:]):
            assert right.x() - left.geometry().right() - 1 == style.metric("header_gap")
    assert a.items.x() == b.items.x() == padding
    assert a.items.width() == b.items.width() == handle.width() - 2 * padding
    image = handle.grab().toImage()
    y = round(handle.rect().center().y() * image.devicePixelRatio())
    line = image.pixelColor(image.width() // 2, y)
    assert line != image.pixelColor(image.width() // 2, 0)
    assert image.pixelColor(0, y) == line == image.pixelColor(image.width() - 1, y)
    def check_title_insets():
        divider = handle.mapTo(sidebar, handle.rect().center()).y()
        for first, second in ((a.heading, b.heading), (a.toggle, b.toggle)):
            top = first.mapTo(sidebar, first.rect().topLeft()).y() - sidebar.contentsRect().top()
            after_line = second.mapTo(sidebar, second.rect().topLeft()).y() - divider
            assert after_line == top

    check_title_insets()
    header_height = a.title_row.geometry().height()
    QTest.mouseClick(a.heading, Qt.LeftButton)
    wait_for(lambda: a.height() < sizes[0] and b.height() > sizes[1])
    assert not a.items.isVisible() and a.height() == a.title_row.sizeHint().height() == header_height
    b.toggle.click()
    wait_for(lambda: b.height() == b.title_row.sizeHint().height())
    assert b.y() == a.height() + sidebar.panes.handleWidth()
    check_title_insets()
    a.toggle.click()
    wait_for(lambda: a.height() > sizes[0])
    b.toggle.click()
    wait_for(lambda: sidebar.panes.sizes() == sizes)
    assert a.items.isVisible() and b.items.isVisible()
    check_title_insets()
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


def test_catalog_sections_fold_independently_and_panel_handle_resizes(application, window):
    page = window.page(PageId.SQL)
    split = page.workspace_split
    split.setSizes([298, 680])
    application.processEvents()
    panel = page.sidebar
    assert panel.property("cdwSurface") == "sidePanel"
    for header, view, other in ((page.catalog, page.schema_tree, page.table_tree),
                                (page.table_panel, page.table_tree, page.schema_tree)):
        assert view.isVisible()
        QTest.mouseClick(header.toggle, Qt.LeftButton)
        assert not view.isVisible() and other.isVisible()
        QTest.mouseClick(header.toggle, Qt.LeftButton)
        assert view.isVisible()
    assert page.collect_button.isVisible()
    handle = split.handle(1)
    assert handle.x() == panel.width()
    assert page.sql_editor.mapTo(split, page.sql_editor.rect().topLeft()).x() == panel.width() + handle.width()
    before = panel.width()
    center = handle.rect().center()
    QTest.mousePress(handle, Qt.LeftButton, pos=center)
    QTest.mouseMove(handle, center + QPoint(45, 0), delay=20)
    QTest.mouseRelease(handle, Qt.LeftButton, pos=center)
    assert panel.width() > before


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
    fields = (schema.name_edit, schema.path_edit, schema.match_combo)
    assert all(field.property("cdwOutlined") for field in fields)
    assert len({field.height() for field in fields}) == 1
    assert schema.name_edit.height() < schema.save_button.height()
    assert type(schema.save_button) is type(data.query_button)
    assert schema.save_button.variant == data.query_button.variant
    margins = data.sql_panel.diagnostic.contentsMargins()
    assert margins.left() == margins.right() == window.theme.current.metric("padding_x")
    assert schema.import_button.geometry().right() < schema.save_button.x()
    assert schema.import_button.x() > schema.actions.width() // 2
    assert schema.grid.property("cdwEmbedded") and schema.grid.frameWidth() == 0
    assert schema.grid.showGrid() and schema.add_button is schema.row_actions.add
    assert schema.create_button.width() == schema.create_button.height() == schema.path_edit.height()
    assert not schema.add_button.text() and not schema.add_button.icon().isNull()
    assert isinstance(window.page(PageId.SQL).catalog, Panel)
