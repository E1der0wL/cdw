"""Exercise actual view selections, clipboard, history and the desktop database worker."""
import duckdb
from qtpy.QtCore import QItemSelection, QItemSelectionModel, Qt
from qtpy.QtTest import QTest

from cdw.domain.filtering import ColumnFilter, FilterOperator
from cdw.ui.pages.base import PageId
from cdw.ui.widgets import CdwLineEdit, CdwCommandMenu
from test_result_workflow_ui import application, idle, modal, query, window


def select(pane, top, left, bottom, right):
    pane.view.setCurrentIndex(pane.proxy.index(top, left))
    pane.view.selectionModel().select(QItemSelection(pane.proxy.index(top, left), pane.proxy.index(bottom, right)),
                                      QItemSelectionModel.ClearAndSelect)


def test_toolbar_find_replace_tracks_visible_order_selection_and_history(application, window):
    page = window.page(PageId.SQL)
    bar = page.results.find_bar
    assert not page.results.toolbar.find_button.isEnabled()
    pane = query(application, window, "SELECT i, 'Host host' AS label FROM range(4) t(i)")
    model = pane.source_model
    pane.proxy.apply_filter(0, ColumnFilter(FilterOperator.GREATER, "0"))
    pane.proxy.sort(0, Qt.DescendingOrder)
    pane.view.setFocus()
    select(pane, 0, 1, 1, 1)
    QTest.keyClick(pane.view, Qt.Key_F, Qt.ControlModifier)
    assert bar.isVisible() and bar.query.hasFocus() and bar.replacement.isHidden()
    assert page.results.toolbar.find_button.isHidden()
    bar.query.setText("host")
    assert bar.count.text() == "1/6"
    bar.query.case.click()
    assert bar.count.text() == "1/3"
    bar.selection.click()
    assert bar.count.text() == "1/2"
    QTest.keyClick(bar.query, Qt.Key_F3, Qt.ShiftModifier)
    assert bar.count.text() == "2/2" and pane.view.currentIndex().row() == 1
    assert len(pane.view.selectedIndexes()) == 2
    QTest.keyClick(bar.query, Qt.Key_H, Qt.ControlModifier)
    assert bar.replacement.isVisible()
    bar.replacement.setText("node")
    bar.replace_one.click()
    assert model.grid[3][1] == "Host node"
    assert bar.count.text() == "1/1"
    page.undo_button.click()
    bar.query.case.click()
    bar.replace_all.click()
    assert [model.grid[i][1] for i in range(4)] == ["Host host"] * 2 + ["node node"] * 2
    assert not bar.replace_one.isEnabled() and not bar.hits
    page.undo_button.click()
    assert not pane.dirty and bar.count.text() == "1/4"
    page.redo_button.click()
    assert model.grid[2][1] == "node node"
    bar.selection.click()
    assert bar.count.text() == "1/2"
    pane.proxy.clear_filters_and_sort()
    assert bar.count.text() == "1/4"
    bar.dismiss.click()
    assert not pane.view.itemDelegate().matches and bar.isHidden()


def test_find_stays_inline_across_splitter_widths(application, window):
    page = window.page(PageId.SQL)
    query(application, window, "SELECT 'host' AS label")
    tool, bar = page.results.toolbar, page.results.find_bar
    window.resize(1600, 880)
    page.workspace_split.setSizes([280, 1000])
    QTest.qWait(50)
    height = tool.height()
    launcher = tool.find_button.geometry()

    def check_divider():
        divider = tool.find_divider
        first = tool.share_button if tool.share_button.isVisible() else tool.database_button
        assert divider.isVisible() and divider.size() == tool.output_divider.size()
        current = bar if bar.isVisible() else tool.find_button
        assert current.geometry().right() + 1 == divider.x()
        assert divider.geometry().right() + 1 == first.mapTo(tool, first.rect().topLeft()).x()
        assert divider.geometry().center().y() == launcher.center().y()

    check_divider()
    tool.find_button.click()
    bar.query.setText("host")
    for left in (280, 950, 280):
        page.workspace_split.setSizes([left, 1280 - left])
        QTest.qWait(50)
        assert bar.isVisible() and tool.height() == height
        assert tool.rect().contains(bar.geometry())
        assert bar.query.text() == "host" and bar.count.text() == "1/1"
        assert tool.share_button.isVisible() == (left == 280)
        assert tool.find_button.isHidden() and tool.database_button.isVisible()
        check_divider()
        assert tool.width() - tool.database_button.geometry().right() - 1 == tool.theme.current.metric("padding_x")
        if left == 280:
            assert tool.menu_button.mapTo(tool, tool.menu_button.rect().topRight()).x() < bar.x()
            assert bar.geometry().right() == launcher.right()
    anchor = tool.database_button.geometry()
    bar.toggle.click()
    application.processEvents()
    assert tool.database_button.geometry() == anchor
    assert tool.find_button.isHidden()
    assert bar.geometry().right() == launcher.right()
    check_divider()
    bar.dismiss.click()
    application.processEvents()
    assert bar.isHidden() and tool.find_button.isVisible() and tool.share_button.isVisible()
    assert tool.find_button.geometry() == launcher


def test_toolbar_regex_replacement_and_tab_switch(application, window):
    page = window.page(PageId.SQL)
    first = query(application, window, "SELECT '😀job1/job2' AS label, 1 AS n")
    second = query(application, window, "SELECT 'job7' AS label, NULL::VARCHAR AS note")
    bar = page.results.find_bar
    page.results.toolbar.find_button.click()
    bar.toggle.click()
    bar.query.regex.click()
    bar.query.setText("[")
    assert not bar.replace_all.isEnabled()
    bar.query.setText(r"job(\d)")
    assert bar.count.text() == "1/1"
    page.result_tabs.setCurrentWidget(first)
    assert bar.count.text() == "1/2" and not second.view.itemDelegate().matches
    bar.replacement.setText("task$1")
    bar.replace_one.click()
    assert first.source_model.grid[0][0] == "😀task1/job2"
    bar.replace_all.click()
    assert first.source_model.grid[0][0] == "😀task1/task2"
    assert second.source_model.grid[0][0] == "job7"
    bar.query.setText("1")
    bar.replacement.setText("bad")
    original = first.source_model.grid
    bar.replace_all.click()
    assert first.source_model.grid is original
    bar.query.setFocus()
    QTest.keyClick(bar.query, Qt.Key_Escape)
    assert bar.isHidden() and not page.results.toolbar.find_button.isChecked()


def test_large_sheet_search_and_atomic_bulk_replace(application, window):
    from test_task_plans import wait_for

    page = window.page(PageId.SQL)
    pane = query(application, window, "SELECT 'host-' || i AS label FROM range(12000) t(i)")
    bar = page.results.find_bar
    bar.open_find(True)
    bar.query.setText("missing")
    bar.query.setText("host")
    assert not bar.replace_all.isEnabled()
    wait_for(lambda: bar.count.text() == "1/12000")
    bar.replacement.setText("node")
    bar.replace_all.click()
    idle(application, window)
    assert pane.source_model.grid[11999] == ("node-11999",)
    wait_for(lambda: not bar.hits and bar.count.text() != "…")
    page.undo_button.click()
    wait_for(lambda: bar.count.text() == "1/12000")
    assert not pane.dirty and pane.source_model.grid[0] == ("host-0",)
    bar.query.setText("abc")
    bar.close_find()
    assert not bar.timer.isActive() and not bar.hits


def test_new_sheet_paste_history_and_share(application, window, monkeypatch):
    page = window.page(PageId.SQL)
    page.results.toolbar.new_button.click()
    pane = page.result_tabs.current_pane()
    assert pane.snapshot.sheet
    model = pane.source_model
    application.clipboard().setText("id\tname\r\n1\tfirst\r\n2\tsecond\r\n3\tthird\r\n")
    pane.sheet_actions.paste(headers=True)
    assert model.result.columns == ("id", "name")
    assert model.grid[1] == ("2", "second")
    select(pane, 0, 1, 2, 1)
    application.clipboard().setText("a")
    QTest.keyClick(pane.view, Qt.Key_V, Qt.ControlModifier)
    assert model.grid[2] == ("3", "a")
    QTest.keyClick(pane.view, Qt.Key_X, Qt.ControlModifier)
    assert model.grid[2] == ("3", None)
    assert application.clipboard().text().splitlines() == ["a"]*3
    page.undo_button.click()
    page.undo_button.click()
    assert model.grid[2] == ("3", "third")
    page.undo_button.click()
    assert model.rowCount() == model.columnCount() == 1
    page.redo_button.click()
    pane.view.selectRow(1)
    monkeypatch.setattr(CdwCommandMenu, "exec", lambda menu, pos: menu.actions()[2])
    pane.sheet_actions.rows(pane.view.visualRect(pane.proxy.index(1, 0)).center())
    assert model.grid[1] == model.grid[2] == ("2", "second")
    pane.sheet_actions.dedup()
    assert model.rowCount() == 3
    monkeypatch.setattr(pane.sheet_actions, "ask", lambda *args: {"dtype": "INTEGER"})
    pane.open_filter(0).type_button.click()
    idle(application, window)
    assert model.grid[0] == (1, "first")
    monkeypatch.setattr(pane.sheet_actions, "ask", lambda *args: {
        "name": "cost", "expression": "[id] * 10", "dtype": "INTEGER"})
    pane.sheet_actions.column_dialog("calc")
    idle(application, window)
    assert model.grid[2] == (3, "third", 30)
    page.copy_result("text")
    idle(application, window)
    assert pane.dirty and page.undo_button.isEnabled()
    assert "3\tthird\t30" in application.clipboard().text()
    assert page.share_button.isEnabled()
    pane.sheet_actions.find("third")
    assert pane.view.currentIndex() == pane.proxy.index(2, 1)


def test_clear_filters_and_sort_only_on_active_sheet(application, window):
    page = window.page(PageId.SQL)
    button = page.results.toolbar.clear_view_button
    assert not button.isEnabled()
    other = query(application, window, "SELECT i FROM range(3) t(i)")
    other.proxy.sort(0, Qt.DescendingOrder)
    assert button.isEnabled()
    pane = query(application, window, "SELECT i, i % 2 AS n, 'abc' AS s FROM range(6) t(i)")
    assert not button.isEnabled()
    model = pane.source_model
    assert model.setData(model.index(2, 2), "edited", Qt.EditRole)
    proxy = pane.proxy
    proxy.apply_filter(0, ColumnFilter(FilterOperator.GREATER, "1"))
    assert button.isEnabled()
    proxy.apply_filter(1, ColumnFilter(FilterOperator.EQUAL, "0"))
    proxy.sort(1)
    proxy.sort(0, Qt.DescendingOrder, extend=True)
    assert proxy.selection() == (4, 2)
    updates = []
    proxy.changed.connect(lambda: updates.append(proxy.selection()))
    button.click()
    assert updates == [None] and not button.isEnabled()
    assert not proxy.sort_levels and not any(proxy.filter_for(i).active for i in (0, 1))
    assert pane.row_indices() == tuple(range(6))
    assert model.grid[2][2] == "edited" and model.can_undo
    page.undo_button.click()
    assert model.grid[2][2] == "abc"
    proxy.apply_filter(0, ColumnFilter(FilterOperator.GREATER, "99"))
    assert proxy.rowCount() == 0 and button.isEnabled()
    button.click()
    assert proxy.rowCount() == 6 and not button.isEnabled()
    page.result_tabs.setCurrentWidget(other)
    assert button.isEnabled() and other.row_indices() == (2, 1, 0)
    button.click()
    assert not button.isEnabled() and other.row_indices() == (0, 1, 2)


def test_readonly_and_sorted_selection_isolation(application, window):
    page = window.page(PageId.SQL)
    original = query(application, window, "SELECT i, 'abc' AS s FROM range(4) t(i)")
    original.sheet_actions.copy_sheet()
    pane = page.result_tabs.current_pane()
    pane.proxy.sort(0, Qt.DescendingOrder)
    pane.proxy.apply_filter(0, ColumnFilter(FilterOperator.NOT_EQUAL, "2"))
    select(pane, 0, 1, 1, 1)
    application.clipboard().setText("x\ny")
    pane.sheet_actions.paste()
    assert pane.source_model.grid[:] == ((0, "abc"), (1, "y"), (2, "abc"), (3, "x"))
    pane.sheet_actions.append_row()
    assert pane.proxy.rowCount() == 5
    assert pane.source_model.grid[4] == (None, None)
    assert original.snapshot.result.rows[3] == (3, "abc")
    page.undo_button.click()
    page.undo_button.click()
    assert not pane.dirty
    original.sheet_actions.change(lambda g: g.rename(1, "label"))
    assert original.source_model.result.columns == ("i", "label")
    assert pane.source_model.result.columns == ("i", "s")


def test_large_paste_and_undo(application, window):
    page = window.page(PageId.SQL)
    pane = page.result_tabs.new_sheet()
    application.clipboard().setText("n\ttag\r\n"+"1\tok\r\n"*100000)
    pane.sheet_actions.paste(headers=True)
    idle(application, window)
    assert pane.proxy.rowCount() == 100000 and pane.source_model.grid[99999] == ("1", "ok")
    page.undo_button.click()
    assert pane.proxy.rowCount() == 1
    page.redo_button.click()
    assert pane.proxy.rowCount() == 100000
    assert pane.source_model.result.rows[-1] == ("1", "ok")


def test_sheet_schema_and_direct_upload(application, window, tmp_path):
    from cdw.domain.schema import TableSchema
    from cdw.ui.database_dialogs import SaveDatabaseDialog
    page = window.page(PageId.SQL)
    pane = page.result_tabs.new_sheet()
    application.clipboard().setText("name\tcity\nBob\tParis\nAlice\tSeoul")
    pane.sheet_actions.paste(headers=True)
    page.results.schema_requested.emit()
    columns = page.properties.grid.columns()
    page.results.close_result_tab(page.result_tabs.currentIndex())
    assert page.result_tabs.current_pane() is pane
    assert [c.name for c in columns] == ["name", "city"]
    path = tmp_path / "target.duckdb"
    window.service.create_database(path)
    window.service.save_schema(path, TableSchema("people", tuple(columns)))
    pane.proxy.sort(0, Qt.AscendingOrder)
    def choose(dialog):
        dialog.destination.path_edit.setText(str(path))
        dialog.destination.path_edit.editingFinished.emit()
        from test_task_plans import wait_for
        wait_for(lambda: not dialog.destination.busy)
    modal(application, page.database_button.click, SaveDatabaseDialog, choose)
    idle(application, window)
    assert pane.dirty and pane.source_model.can_undo
    with duckdb.connect(str(path), read_only=True) as db:
        assert db.execute("FROM people").fetchall() == [("Alice", "Seoul"), ("Bob", "Paris")]


def test_handle_drag_autofills_and_undoes_once(application, window):
    pane = window.page(PageId.SQL).result_tabs.new_sheet()
    model = pane.source_model
    model.apply(model.grid.insert(1, 3).paste([["2"], ["4"]], [0], [0]))
    select(pane, 0, 0, 1, 0)
    application.processEvents()
    handle = pane.sheet_actions.handle
    assert handle.isVisible()
    end = handle.mapFromGlobal(pane.view.viewport().mapToGlobal(pane.view.visualRect(pane.proxy.index(3, 0)).center()))
    QTest.mousePress(handle, Qt.LeftButton)
    QTest.mouseMove(handle, end)
    QTest.mouseRelease(handle, Qt.LeftButton, pos=end)
    assert model.grid[3] == ("8",)
    model.undo()
    assert model.grid[2] == model.grid[3] == (None,)


def test_type_into_selection_and_fill_right(application, window):
    pane = window.page(PageId.SQL).result_tabs.new_sheet()
    model = pane.source_model
    model.apply(model.grid.paste([["1", "3", "", ""], ["4", "5", "", ""]], [0], [0]))
    select(pane, 0, 0, 1, 1)
    pane.sheet_actions.extend_right(range(2), range(2), range(2, 4), True)
    assert model.grid[0] == ("1", "3", "5", "7")
    assert model.grid[1] == ("4", "5", "6", "7")
    QTest.keyClick(pane.view, Qt.Key_F2)
    application.processEvents()
    editor = pane.view.findChild(CdwLineEdit)
    QTest.keyClicks(editor, "new")
    QTest.keyClick(editor, Qt.Key_Return, Qt.ControlModifier)
    application.processEvents()
    assert model.grid[0][:2] == model.grid[1][:2] == ("new", "new")
    model.undo()
    assert model.grid[0] == ("1", "3", "5", "7")


def test_linked_table_is_unchanged_until_upload(application, window, tmp_path, monkeypatch):
    from cdw.domain.contracts import WriteMode
    from cdw.domain.schema import Column, TableSchema
    from cdw.ui.database_dialogs import SaveDatabaseDialog
    from cdw.ui.widgets import CdwMessageBox
    service = window.service
    page = window.page(PageId.SQL)
    from threading import Event
    cancel = Event()
    path = tmp_path / "linked.duckdb"
    service.create_database(path)
    service.save_schema(path, TableSchema("items", (Column("id", "INTEGER"), Column("label", "VARCHAR"))))
    with duckdb.connect(str(path)) as db:
        db.execute("insert into items values (1,'before'),(2,'discard')")
    window.controller.attach_database(path)
    idle(application, window)
    table = service.workspace_tables()[0].name
    pane = query(application, window, f"select * from {table}")
    pane.sheet_actions.change(lambda g: g.delete([1]).fill([0], [1], "after").insert(1).paste([["3","new"]], [1], [0]))
    assert service.read_database(path, "main", "items", cancel).rows == ((1, "before"), (2, "discard"))
    def choose(dialog):
        dialog.destination.path_edit.setText(str(path))
        dialog.destination.path_edit.editingFinished.emit()
        from test_task_plans import wait_for
        wait_for(lambda: not dialog.destination.busy)
        mode = dialog.destination.mode_combo
        mode.setCurrentIndex(mode.findData(WriteMode.REPLACE))
    monkeypatch.setattr(CdwMessageBox, "question", lambda *_: CdwMessageBox.Yes)
    modal(application, page.database_button.click, SaveDatabaseDialog, choose)
    idle(application, window)
    assert service.read_database(path, "main", "items", cancel).rows == ((1, "after"), (3, "new"))
    assert not pane.dirty and not page.undo_button.isEnabled()
    assert tuple(pane.source_model.grid) == ((1, "after"), (3, "new"))
    pane.source_model.setData(pane.source_model.index(0, 1), "local")
    page.undo_button.click()
    assert pane.source_model.grid[0] == (1, "after")
    assert service.read_database(path, "main", "items", cancel).rows[0] == (1, "after")
