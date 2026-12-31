"""A schema belongs to its DuckDB file, including after closing the GUI."""
from dataclasses import replace
import weakref

import duckdb
import pytest
from qtpy.QtCore import Qt
from qtpy.QtTest import QTest
from qtpy.QtWidgets import QCheckBox, QRadioButton

from cdw.config import build_config
from cdw.desktop import DesktopService
from cdw.domain.contracts import CdwError, DuplicatePolicy, ErrorCode, KeyMatch, UniqueKey, WriteMode
from cdw.domain.plans import Destination, PlanSource, TaskPlan
from cdw.domain.schema import AUTO_TYPES, TIME_TYPES, Column, DefaultKind, TableSchema
from cdw.ui.database_dialogs import SaveDatabaseDialog
from cdw.ui.pages.base import PageId
from cdw.ui.schema_defaults import SequenceDialog
from cdw.ui.task_editor import TaskEditor
from cdw.ui.widgets import CdwFileDialog, CdwMenu, CdwMessageBox, CdwTableWidget
from helpers import make_preset
from test_result_workflow_ui import application, idle, query, window
from test_task_plans import save_task, wait_for


@pytest.fixture
def service(tmp_path):
    app = DesktopService(build_config(tmp_path))
    try:
        yield app
    finally:
        app.close()


def upload(service, target, sql, **kwargs):
    snapshot = service.query_workspace(None, sql)
    try:
        service.upload_result(snapshot.id, target, **kwargs)
    finally:
        service.release_result(snapshot.id)


def rows(path):
    with duckdb.connect(path, read_only=True) as db:
        return db.execute("SELECT * FROM items ORDER BY id").fetchall()


def definition(match=KeyMatch.ALL):
    return TableSchema("items", (Column("id", "BIGINT"), Column("tag", "VARCHAR"), Column("val", "INTEGER")),
                       UniqueKey(("id", "tag"), match), ("val",))


def test_data_schema_create_import_reopen_update(application, window, tmp_path, monkeypatch):
    path = tmp_path / "new.duckdb"
    query(application, window, "SELECT 1 AS id, 'one' AS tag, 10 AS val")
    data = window.page(PageId.SQL)
    data.schema_action.trigger()
    page = data.properties
    monkeypatch.setattr(CdwFileDialog, "getSaveFileName", lambda *a, **k: (str(path), ""))
    page.create_button.click()
    idle(application, window)
    assert path.exists() and not hasattr(page, "table_combo")
    assert page.name_edit.isVisible() and page.create_button.isVisible()
    assert page.refresh_button.isHidden()
    page.name_edit.setText("items")
    monkeypatch.setattr(CdwMenu, "exec", lambda menu, pos: menu.actions()[1])
    page.import_button.click()
    assert [c.name for c in page.grid.columns()] == ["id", "tag", "val"]
    assert not hasattr(page, "conflict_combo") and not page.match_combo.isEnabled()
    page.grid.item(0, 3).setCheckState(Qt.Checked)
    assert page.grid.checked(2) == ("id",)
    assert not page.match_combo.isEnabled()
    page.grid.item(1, 3).setCheckState(Qt.Checked)
    page.grid.item(2, 4).setCheckState(Qt.Checked)
    assert page.match_combo.isEnabled()
    page.match_combo.setCurrentIndex(1)
    page.save_button.click()
    idle(application, window)
    assert data.editor is None and data.overview.isVisible()
    assert data.schema_tree.selected_file() == str(path)
    table = next(t for t in data.schema_tree.tables if t.storage_key == str(path))
    data.schema_tree.schema_requested.emit(table)
    idle(application, window)
    page = data.properties
    assert page.original.keys == definition(match=KeyMatch.ANY).keys
    assert page.original.indexes == ("val",)
    assert page.original.name == "items" and data.result_tabs.count() == 2
    assert page.refresh_button.isVisible() and page.name_edit.isVisible()
    assert page.name_edit.text() == "items" and not page.name_edit.isReadOnly()
    assert page.create_button.isHidden()
    page.refresh_button.click()
    idle(application, window)
    assert page.grid.checked(3) == ("id", "tag")
    assert page.add_button.isVisible()
    monkeypatch.setattr(CdwMessageBox, "question", lambda *a: CdwMessageBox.Yes)
    assert not hasattr(page, "mode_combo")
    page.grid.item(2, 4).setCheckState(Qt.Unchecked)
    page.save_button.click()
    idle(application, window)
    assert window.service.table_schema(path, "items").indexes == ()


def test_schema_editors_keep_independent_drafts_and_guard_discard(application, window, tmp_path, monkeypatch):
    data = window.page(PageId.SQL)
    data.sql_editor.setPlainText("SELECT 42")
    data.schema_action.trigger()
    draft = data.properties
    draft.name_edit.setText("unsaved")
    window.show_page(PageId.TASKS)
    tasks = window.page(PageId.TASKS)
    tasks.new_button.click()
    task = tasks.editor
    task.tabs.setCurrentIndex(1)
    task.action_combo.setCurrentIndex(1)
    task.destination.create_button.click()
    nested = data.properties
    nested.load_file(str(tmp_path / "nested.duckdb"), create=True)
    idle(application, window)
    assert not draft.path_edit.text()
    nested.name_edit.setText("nested")
    monkeypatch.setattr(CdwMessageBox, "question", lambda *a: CdwMessageBox.No)
    data.results.close_result_tab(data.result_tabs.currentIndex())
    assert nested.name_edit.text() == "nested"
    assert not window.close()
    assert data.properties is nested
    data.result_tabs.remove_properties(nested)
    assert task.destination.table_combo.currentData() is None
    task.reject()
    window.show_page(PageId.SQL)
    assert data.properties is draft and draft.name_edit.text() == "unsaved"
    data.result_tabs.remove_properties(draft)
    assert data.sql_editor.toPlainText() == "SELECT 42"


def test_schema_imports_live_catalog_without_query(application, window, tmp_path, monkeypatch):
    service = window.service
    source = service.create_database(tmp_path / "origin.duckdb")
    original = service.save_schema(source, definition(KeyMatch.ANY))
    upload(service, Destination(source, "items"), "SELECT 1::BIGINT id, 'test' tag, 2 val")
    preset = service.save_preset(make_preset(service.config, memory=True))
    service.collect(preset.id)
    window.controller.attach_database(source)
    idle(application, window)
    data = window.page(PageId.SQL)
    data.schema_action.trigger()
    page = data.properties
    target = tmp_path / "target.duckdb"
    page.load_file(str(target), create=True)
    idle(application, window)
    choices = {}

    def choose(menu, pos):
        choices.update((action.data().display_name, action.data()) for action in menu.actions())
        return next(action for action in menu.actions() if action.data().display_name == selected)

    selected = preset.table_name
    monkeypatch.setattr(CdwMenu, "exec", choose)
    page._import_table()
    idle(application, window)
    assert set(choices) == {preset.table_name, "items"}
    assert page.name_edit.text() == preset.table_name
    assert tuple((c.name, c.dtype) for c in page.grid.columns()) == choices[selected].columns
    selected = "items"
    page.name_edit.setText("items_copy")
    monkeypatch.setattr(CdwMessageBox, "question", lambda *a: CdwMessageBox.No)
    page._import_table()
    idle(application, window)
    assert page.grid.columns()[0].name == choices[preset.table_name].columns[0][0]
    monkeypatch.setattr(CdwMessageBox, "question", lambda *a: CdwMessageBox.Yes)
    page._import_table()
    idle(application, window)
    assert page.original is None and page.name_edit.text() == "items_copy"
    assert page.grid.columns() == original.columns
    assert page.grid.checked(3) == original.keys.unique_columns
    assert page.grid.checked(4) == original.indexes
    assert page.match_combo.currentData() == KeyMatch.ANY
    assert not page.grid.cellWidget(0, 0).isReadOnly()
    assert not page.grid.item(0, 2).flags() & Qt.ItemIsUserCheckable
    page.save_button.click()
    idle(application, window)
    saved = service.table_schema(target, "items_copy")
    assert saved.keys == original.keys and saved.index_id != original.index_id
    service.detach_database(str(target))
    with duckdb.connect(target, read_only=True) as db:
        assert db.execute("SELECT count(*) FROM items_copy").fetchone() == (0,)


@pytest.mark.parametrize("create", [True, False], ids=["new-db", "existing-db"])
def test_schema_import_before_picking_destination(application, window, tmp_path, monkeypatch, create):
    service = window.service
    source = service.create_database(tmp_path / "linked.duckdb")
    original = service.save_schema(source, definition(KeyMatch.ANY))
    target = tmp_path / "output.duckdb"
    if not create:
        service.create_database(target)
        service.save_schema(target, definition())
    window.controller.attach_database(source)
    idle(application, window)
    data = window.page(PageId.SQL)
    data.schema_action.trigger()
    page = data.properties
    assert not page.path_edit.text() and not page.save_button.isEnabled()
    assert page.import_button.isEnabled() and data.result_tabs.current_pane() is None
    monkeypatch.setattr(CdwMenu, "exec", lambda menu, pos: menu.actions()[0])
    page._import_table()
    idle(application, window)
    assert page.name_edit.text() == original.name and page.grid.columns() == original.columns
    assert not page.save_button.isEnabled()
    page.name_edit.setText("copy_items")
    page.grid.cellWidget(2, 0).setText("amount")
    draft = page.grid.columns()
    picker = "getSaveFileName" if create else "getOpenFileName"
    button = page.create_button if create else page.open_button
    monkeypatch.setattr(CdwFileDialog, picker, lambda *a, **k: ("", ""))
    button.click()
    assert not page.save_button.isEnabled() and page.grid.columns() == draft
    monkeypatch.setattr(CdwFileDialog, picker, lambda *a, **k: (str(target), ""))
    button.click()
    idle(application, window)
    assert page.save_button.isEnabled() and page.original is None
    assert page.path_edit.text() == str(target)
    assert page.name_edit.text() == "copy_items" and page.grid.columns() == draft
    assert page.match_combo.currentData() == KeyMatch.ANY
    assert page.grid.checked(3) == original.keys.unique_columns and page.grid.checked(4) == ("amount",)
    page.save_button.click()
    idle(application, window)
    saved = service.table_schema(target, "copy_items")
    assert saved.columns == draft and saved.keys == original.keys and saved.indexes == ("amount",)
    assert service.table_schema(source, original.name) == original
    assert data.editor is None


def test_schema_import_distinguishes_native_tables_in_different_schemas(service, tmp_path):
    path = tmp_path / "native.duckdb"
    with duckdb.connect(path) as db:
        db.execute("CREATE TABLE items (first_id BIGINT UNIQUE, second_id BIGINT UNIQUE)")
        db.execute("CREATE SCHEMA extra")
        db.execute('CREATE TABLE extra.items (id INTEGER PRIMARY KEY, "price USD" DECIMAL(10,2) NOT NULL)')
        db.execute('CREATE INDEX ix ON extra.items ("price USD")')
    service.attach_database(str(path))
    tables = {t.schema_name: t for t in service.workspace_tables()}
    assert service.workspace_definition(tables["main"])[1] == UniqueKey(("first_id", "second_id"), KeyMatch.ANY)
    assert service.workspace_definition(tables["extra"]) == (
        (Column("id", "INTEGER", primary_key=True), Column("price USD", "DECIMAL(10,2)", True)),
        UniqueKey(), ("price USD",),
    )
    service.detach_database(str(path))
    with pytest.raises(CdwError):
        service.workspace_definition(tables["extra"])


def test_schema_cells_use_centered_mouse_targets(application, window, tmp_path):
    data = window.page(PageId.SQL)
    data.schema_action.trigger()
    page = data.properties
    page.load_file(str(tmp_path / "center.duckdb"), create=True)
    idle(application, window)
    grid = page.grid
    grid.cellWidget(0, 0).setText("id")
    for col in (3, 2, 4):
        center = grid.visualItemRect(grid.item(0, col)).center()
        QTest.mouseClick(grid.viewport(), Qt.LeftButton, pos=center)
        assert grid.checked(col) == ("id",)
    grid.setCurrentCell(0, 3)
    QTest.keyClick(grid, Qt.Key_Space)
    assert not grid.checked(3) and not grid.checked(2)
    data.result_tabs.remove_properties(page)


def test_standalone_cell_buttons_center_and_keep_exclusivity(application, window):
    grid = CdwTableWidget(1, 3, theme=window.theme)
    buttons = (QCheckBox(), QRadioButton(), QRadioButton())
    for col, button in enumerate(buttons):
        grid.setCellWidget(0, col, button)
    grid.show()
    try:
        for width in (100, 145):
            for col in range(3):
                grid.setColumnWidth(col, width)
            application.processEvents()
            for col, button in enumerate(buttons):
                center = grid.visualRect(grid.model().index(0, col)).center()
                assert (button.mapTo(grid.viewport(), button.rect().center()) - center).manhattanLength() <= 2
        for button in buttons:
            button.click()
        assert [b.isChecked() for b in buttons] == [True, False, True]
    finally:
        grid.close()


def test_unregistered_targets_cannot_be_created_by_tasks(service, tmp_path):
    path = tmp_path / "target.duckdb"
    source = service.create_database(tmp_path / "source.duckdb")
    with duckdb.connect(source) as db:
        db.execute("CREATE TABLE incoming AS SELECT 1 id")
    plan = TaskPlan((PlanSource("incoming", path=source, schema="main", table="incoming"),),
                    destination=Destination(str(path), "items"))
    with pytest.raises(CdwError):
        service.tasks.save_task(save_task(plan))
    assert not path.exists()
    service.create_database(path)
    with pytest.raises(CdwError):
        service.tasks.save_task(save_task(plan))
    assert service.database_tables(path) == []


def test_task_editor_restores_policy_and_resets_when_target_changes(application, window, tmp_path):
    service = window.service
    path = service.create_database(tmp_path / "choices.duckdb")
    service.save_schema(path, definition())
    service.save_schema(path, TableSchema("plain", (Column("id", "BIGINT"),)))
    source = PlanSource("src", path=path, schema="main", table="items")
    target = Destination(path, "items", DuplicatePolicy.UPDATE, WriteMode.REPLACE)
    task = service.tasks.save_task(save_task(TaskPlan((source,), destination=target)))
    dialog = TaskEditor(service.tasks, service.tasks.get_task(task.id), theme=window.page(PageId.TASKS).theme)
    dialog.show()
    try:
        wait_for(lambda: not dialog.data_editor.preview_busy)
        dialog.tabs.setCurrentIndex(1)
        fields = dialog.destination
        wait_for(lambda: not fields.busy)
        assert dialog._state() == dialog._initial
        assert fields.mode_combo.currentData() == WriteMode.REPLACE
        assert not fields.empty_combo.isHidden() and not fields.replace_empty
        fields.empty_combo.setCurrentIndex(1)
        assert fields.values()[0].replace_empty
        assert not fields.conflict_combo.isHidden()
        assert fields.conflict_combo.currentData() == DuplicatePolicy.UPDATE
        fields.table_combo.setCurrentText("plain")
        wait_for(lambda: not fields.busy)
        assert fields.mode_combo.currentData() == WriteMode.APPEND
        assert fields.empty_combo.isHidden() and not fields.replace_empty
        assert fields.mode_combo.isEnabled()
        assert fields.conflict_combo.isHidden()
        assert fields.values()[0].duplicate_policy == DuplicatePolicy.ERROR
        fields.table_combo.setCurrentText("items")
        wait_for(lambda: not fields.busy)
        assert not fields.conflict_combo.isHidden()
        assert fields.conflict_combo.currentData() == DuplicatePolicy.ERROR
        fields.conflict_combo.setCurrentIndex(fields.conflict_combo.findData(DuplicatePolicy.IGNORE))
        dialog.save_button.click()
        wait_for(lambda: not dialog.saving.busy)
        assert dialog.saved_task, dialog.feedback.text()
        assert service.tasks.get_task(task.id).plan.destination.duplicate_policy == DuplicatePolicy.IGNORE
        assert service.tasks.get_task(task.id).plan.destination.mode == WriteMode.APPEND
    finally:
        dialog.reject()


def test_collection_fields_release_closed_upload_dialog(application, service):
    dialog = SaveDatabaseDialog(service)
    dialog.show()
    application.processEvents()
    dialog.close()
    reference = weakref.ref(dialog)
    del dialog
    assert reference() is None


def test_replace_requires_confirmation_and_does_not_change_table_settings(application, window, tmp_path, monkeypatch):
    service = window.service
    path = service.create_database(tmp_path / "confirm.duckdb")
    schema = service.save_schema(path, TableSchema("items", (Column("id", "INTEGER"),)))
    target = Destination(path, "items")
    upload(service, target, "SELECT 1 id")
    source = PlanSource("src", path=path, schema="main", table="items")
    task = service.tasks.save_task(save_task(TaskPlan((source,), destination=target)))
    editor = TaskEditor(service.tasks, task, theme=window.page(PageId.TASKS).theme)
    dialog = SaveDatabaseDialog(service, parent=window)
    try:
        editor.show()
        wait_for(lambda: not editor.data_editor.preview_busy)
        editor.tabs.setCurrentIndex(1)
        dialog.destination.path_edit.setText(path)
        dialog.destination.load()
        for form in (editor, dialog):
            fields = form.destination
            wait_for(lambda: not fields.busy)
            assert fields.mode_combo.currentData() == WriteMode.APPEND
            assert fields.conflict_combo.isHidden()
            fields.mode_combo.setCurrentIndex(fields.mode_combo.findData(WriteMode.REPLACE))
            monkeypatch.setattr(CdwMessageBox, "question", lambda *_: CdwMessageBox.No)
            form._save()
            wait_for(lambda: form is dialog or not form.saving.busy)
            if form is editor:
                assert editor.saved_task is None
                assert service.tasks.get_task(task.id).plan.destination == task.plan.destination
            else:
                assert not dialog.result()
            monkeypatch.setattr(CdwMessageBox, "question", lambda *_: CdwMessageBox.Yes)
            form._save()
            wait_for(lambda: form is dialog or not form.saving.busy)
            if form is editor:
                assert editor.saved_task is not None, editor.feedback.text()
            else:
                assert dialog.result(), dialog.feedback.text()
        assert service.tasks.get_task(task.id).plan.destination.mode == WriteMode.REPLACE
        assert rows(path) == [(1,)]
        upload(service, dialog.target, "SELECT 2 id")
        assert rows(path) == [(2,)]
        upload(service, target, "SELECT 3 id")
        assert rows(path) == [(2,), (3,)]
        upload(service, dialog.target, "SELECT 0 id WHERE false")
        assert rows(path) == []
        assert service.table_schema(path, "items") == schema
    finally:
        editor.close()
        dialog.close()


@pytest.mark.parametrize("mode", list(WriteMode))
@pytest.mark.parametrize("match", list(KeyMatch))
@pytest.mark.parametrize("conflict", list(DuplicatePolicy))
def test_policy_preserves_constraints_on_disk(service, tmp_path, mode, match, conflict):
    path = service.create_database(tmp_path / "my'file.duckdb")
    schema = service.save_schema(path, definition(match))
    target = Destination(path, schema.name, conflict, mode)
    upload(service, target, "SELECT 1 id, 'a' tag, 10 val UNION ALL SELECT 9, 'z', 99")
    sql = "SELECT 'a' tag, 1 id, 20 val UNION ALL SELECT 'a', 1, 30"
    if conflict == DuplicatePolicy.ERROR:
        with pytest.raises(CdwError):
            upload(service, target, sql)
        assert rows(path) == [(1, "a", 10), (9, "z", 99)]
    else:
        upload(service, target, sql)
        expected = 30 if conflict == DuplicatePolicy.UPDATE else (20 if mode == WriteMode.REPLACE else 10)
        assert rows(path) == [(1, "a", expected)] + ([(9, "z", 99)] if mode == WriteMode.APPEND else [])
    assert service.table_schema(path, "items") == schema
    with duckdb.connect(path) as db:
        assert db.execute("SELECT count(*) FROM duckdb_indexes() WHERE table_name='items'").fetchone()[0] == (
            3 if match == KeyMatch.ANY else 2)
        with pytest.raises(duckdb.ConstraintException):
            db.execute("INSERT INTO items VALUES (1, 'a', 11)")
        with pytest.raises(duckdb.ConstraintException):
            db.execute("INSERT INTO items VALUES (NULL, 'a', 11)")


def test_missing_unregistered_stale_or_incompatible_destinations_do_not_write(service, tmp_path):
    path = tmp_path / "unregistered.duckdb"
    target = Destination(str(path), "items")
    sql = "SELECT 1 id, 'x' tag, 42 val"
    with pytest.raises(CdwError):
        upload(service, target, sql)
    assert not path.exists()
    with duckdb.connect(path) as db:
        db.execute("CREATE TABLE items AS SELECT 1::BIGINT id, 'a' tag, 10 val")
        db.execute("COMMENT ON TABLE items IS 'user comment'")
        db.execute("CREATE TABLE unrelated AS SELECT 3 x")
    assert service.schema_tables(path) == [("items", False), ("unrelated", False)]
    with pytest.raises(CdwError):
        upload(service, target, sql)
    old = service.table_schema(path, "items", allow_unmanaged=True)
    saved = service.save_schema(path, definition(), old)
    with pytest.raises(CdwError):
        service.save_schema(path, definition(), old)
    service.save_schema(path, replace(saved, indexes=()), saved)
    source = PlanSource("src", path=str(path), schema="main", table="items")
    with pytest.raises(CdwError) as stale:
        service.tasks.save_task(save_task(TaskPlan((source,), destination=target)), revision=saved.revision)
    assert stale.value.code == ErrorCode.SCHEMA_MISMATCH
    target = replace(target, mode=WriteMode.REPLACE)
    with pytest.raises(CdwError):
        upload(service, target, sql, revision=saved.revision)
    for bad in ("SELECT 3 id", "SELECT 1.5 id, 'a' tag, 5 val", "SELECT NULL::BIGINT id, 'b' tag, 5 val"):
        with pytest.raises(CdwError):
            upload(service, target, bad)
    assert rows(path) == [(1, "a", 10)]
    with duckdb.connect(path) as db:
        assert db.execute("SELECT comment FROM duckdb_tables() WHERE table_name='items'").fetchone()[0].startswith("user comment")
        assert db.execute("SELECT * FROM unrelated").fetchall() == [(3,)]
        db.execute("ALTER TABLE items ADD COLUMN other INTEGER")
    with pytest.raises(CdwError):
        upload(service, target, sql)


def test_task_and_upload_have_independent_policies_while_file_is_attached(service, tmp_path):
    path = service.create_database(tmp_path / "linked.duckdb")
    saved = service.save_schema(path, definition())
    with duckdb.connect(path) as db:
        db.execute("CREATE TABLE incoming AS SELECT 1 id, 'a' tag, 30 val")
    service.attach_database(path)
    target = Destination(path, "items", DuplicatePolicy.IGNORE)
    upload(service, target, "SELECT 1 id, 'a' tag, 20 val")
    source = PlanSource("incoming", path=path, schema="main", table="incoming")
    plan = TaskPlan((source,), destination=target)
    assert TaskPlan.from_dict(plan.to_dict()) == plan
    task = service.tasks.save_task(save_task(plan))
    service.tasks.run_task(task.id)
    assert service.read_database(path, "main", "items", None).rows == ((1, "a", 20),)
    upload(service, replace(target, duplicate_policy=DuplicatePolicy.UPDATE), "SELECT 1 id, 'a' tag, 25 val")
    service.tasks.run_task(task.id)
    assert service.read_database(path, "main", "items", None).rows == ((1, "a", 25),)
    service.tasks.save_task(replace(task, plan=replace(plan, destination=replace(
        target, duplicate_policy=DuplicatePolicy.UPDATE))))
    service.tasks.run_task(task.id)
    assert service.table_schema(path, "items") == saved
    service.detach_database(path)
    assert rows(path) == [(1, "a", 30)]


def test_any_key_update_releases_old_key_and_rejects_ambiguous_match(service, tmp_path):
    path = service.create_database(tmp_path / "any.duckdb")
    service.save_schema(path, definition(match=KeyMatch.ANY))
    target = Destination(path, "items", DuplicatePolicy.UPDATE)
    upload(service, target, "SELECT 1 id, 'a' tag, 10 val")
    upload(service, target, "SELECT 1 id, 'b' tag, 20 val UNION ALL SELECT 2, 'a', 30")
    assert rows(path) == [(1, "b", 20), (2, "a", 30)]
    with pytest.raises(CdwError):
        upload(service, target, "SELECT 2 id, 'b' tag, 100 val")
    assert rows(path) == [(1, "b", 20), (2, "a", 30)]


def test_key_changes_reject_existing_duplicates(service, tmp_path):
    path = tmp_path / "existing.duckdb"
    with duckdb.connect(path) as db:
        db.execute("CREATE TABLE items AS SELECT 1::BIGINT id, 'a' tag, 10 val UNION ALL SELECT 1, 'b', 20")
    stored = service.save_schema(path, definition(), service.table_schema(path, "items", allow_unmanaged=True))
    with pytest.raises(CdwError):
        service.save_schema(path, definition(match=KeyMatch.ANY), stored)
    assert service.table_schema(path, "items") == stored
    assert len(rows(path)) == 2
    with pytest.raises(CdwError):
        Column("bad", "BIGINT); DROP TABLE items; --")
    with pytest.raises(CdwError):
        TableSchema("bad", (Column("name", "VARCHAR"), Column("Name", "VARCHAR")))


def auto_definition(match=KeyMatch.ALL):
    return TableSchema("items", (
        Column("id", "BIGINT", primary_key=True, default_kind=DefaultKind.AUTO, start=10, increment=5),
        Column("tag", "VARCHAR"), Column("code", "INTEGER"), Column("val", "INTEGER"),
        Column("stamp", "TIMESTAMP", default_kind=DefaultKind.CURRENT_TIME),
        Column("comment", "VARCHAR", default_kind=DefaultKind.FIXED, default_value="O'Brien"),
    ), UniqueKey(("tag", "code"), match))


@pytest.mark.parametrize("match", list(KeyMatch))
def test_generated_columns_preserve_identity_on_update_and_reopen(service, tmp_path, match):
    path = service.create_database(tmp_path / "generated.duckdb")
    saved = service.save_schema(path, auto_definition(match))
    target = Destination(path, "items", DuplicatePolicy.UPDATE)
    upload(service, target, "SELECT 1 code, 'first' tag, 10 val, 'keep' AS comment")
    first = rows(path)[0]
    assert first[0] == 10 and first[4] is not None and first[5] == "keep"
    upload(service, target, "SELECT 'first' tag, 1 code, 20 val UNION ALL SELECT 'second', 2, 25")
    old, new = rows(path)
    assert old == (*first[:3], 20, *first[4:])
    assert new[0] == 15 and new[4] is not None and new[5] == "O'Brien"
    upload(service, replace(target, duplicate_policy=DuplicatePolicy.IGNORE),
           "SELECT 'first' tag, 1 code, 30 val")
    assert rows(path) == [old, new]
    upload(service, target, "SELECT 'second' tag, 2 code, 35 val, NULL::VARCHAR AS comment")
    assert rows(path)[1] == (*new[:3], 35, new[4], None)
    stored = service.save_schema(path, replace(saved, indexes=("val",)), saved)
    assert service.table_schema(path, "items") == stored
    upload(service, replace(target, mode=WriteMode.REPLACE), "SELECT 'third' tag, 3 code, 1 val")
    assert rows(path)[0][:4] == (20, "third", 3, 1)
    with duckdb.connect(path) as db:
        assert db.execute("DESCRIBE items").fetchone()[3] == "PRI"
        db.execute("INSERT INTO items(tag,code,val) VALUES ('fourth',4,1)")
        assert db.execute("SELECT max(id) FROM items").fetchone() == (25,)


def test_any_key_chain_keeps_original_generated_values(service, tmp_path):
    path = service.create_database(tmp_path / "any_defaults.duckdb")
    service.save_schema(path, auto_definition(KeyMatch.ANY))
    target = Destination(path, "items", DuplicatePolicy.UPDATE)
    upload(service, target, "SELECT 'a' tag, 1 code, 1 val")
    first = rows(path)[0]
    upload(service, target, "SELECT * FROM (VALUES ('a',2,2), ('b',2,3), ('a',1,4)) t(tag,code,val)")
    old, new = rows(path)
    assert old == (10, "b", 2, 3, *first[4:])
    assert new[:4] == (15, "a", 1, 4)
    with pytest.raises(CdwError):
        upload(service, target, "SELECT 'b' tag, 1 code, 5 val")
    assert rows(path) == [old, new]


def test_schema_defaults_task_upload_and_copy(service, tmp_path):
    path = service.create_database(tmp_path / "task_defaults.duckdb")
    definition = TableSchema("items", (
        Column("id", "BIGINT", primary_key=True, default_kind=DefaultKind.AUTO),
        Column("tag", "VARCHAR", required=True),
        Column("count", "INTEGER", default_kind=DefaultKind.FIXED, default_value="42"),
        Column("created", "DATE", default_kind=DefaultKind.CURRENT_TIME),
        Column("note", "VARCHAR", default_kind=DefaultKind.FIXED, default_value="'); DROP TABLE items; --"),
    ))
    stored = service.save_schema(path, definition)
    with duckdb.connect(path) as db:
        db.execute("CREATE TABLE incoming AS SELECT 'task' tag")
    service.attach_database(path)
    table = next(t for t in service.workspace_tables() if t.display_name == "items")
    columns, keys, indexes = service.workspace_definition(table)
    assert columns == definition.columns and not keys.unique_columns
    copied = service.save_schema(path, TableSchema("copy_items", columns, keys, indexes))
    assert copied.sequence_id != stored.sequence_id
    target = Destination(path, "items")
    source = PlanSource("incoming", path=path, schema="main", table="incoming")
    task = service.tasks.save_task(save_task(TaskPlan((source,), destination=target)))
    service.tasks.run_task(task.id)
    upload(service, target, "SELECT 'upload' tag")
    upload(service, replace(target, table="copy_items"), "SELECT 'copy' tag")
    service.detach_database(path)
    result = rows(path)
    assert [row[:3] for row in result] == [(1, "task", 42), (2, "upload", 42)]
    assert all(row[3] is not None and row[4] == "'); DROP TABLE items; --" for row in result)
    with duckdb.connect(path, read_only=True) as db:
        assert db.execute("SELECT id FROM copy_items").fetchall() == [(1,)]


def test_all_integer_and_temporal_default_types(service, tmp_path):
    path = service.create_database(tmp_path / "types.duckdb")
    numbers = [Column(f"id_{i}", dtype, default_kind=DefaultKind.AUTO)
               for i, dtype in enumerate(sorted(AUTO_TYPES))]
    stamps = [Column(f"ts_{i}", dtype, default_kind=DefaultKind.CURRENT_TIME)
              for i, dtype in enumerate(sorted(TIME_TYPES))]
    schema = TableSchema("items", (Column("id", "INTEGER"), *numbers, *stamps))
    saved = service.save_schema(path, schema)
    upload(service, Destination(path, "items"), "SELECT 1 id UNION ALL SELECT 2")
    assert service.table_schema(path, "items") == saved
    for i, row in enumerate(rows(path), 1):
        assert row[:1 + len(numbers)] == (i,) * (1 + len(numbers))
        assert all(value is not None for value in row[-len(stamps):])


def test_generated_defaults_reject_invalid_inputs_and_drift(service, tmp_path):
    path = service.create_database(tmp_path / "invalid.duckdb")
    for invalid in (dict(default_kind=DefaultKind.AUTO, increment=0),
                    dict(default_kind=DefaultKind.CURRENT_TIME), dict(default_kind=DefaultKind.AUTO, start=-1)):
        with pytest.raises(CdwError):
            Column("id", "INTEGER", **invalid)
    with pytest.raises(CdwError):
        Column("id", "VARCHAR", default_kind=DefaultKind.AUTO)
    with pytest.raises(CdwError):
        replace(auto_definition(), keys=UniqueKey(("id",)))
    with pytest.raises(CdwError):
        service.save_schema(path, TableSchema("items", (auto_definition().columns[0],
            Column("n", "INTEGER", default_kind=DefaultKind.FIXED, default_value="bad"))))
    with duckdb.connect(path) as db:
        assert not db.execute("SELECT * FROM duckdb_sequences()").fetchall()
    service.save_schema(path, auto_definition())
    target = Destination(path, "items", mode=WriteMode.REPLACE)
    upload(service, target, "SELECT 'a' tag, 1 code, 10 val")
    before = rows(path)
    for extra in (", 99 id", ", 'x' unknown_field", ", NULL::INTEGER wrong_name"):
        with pytest.raises(CdwError):
            upload(service, target, "SELECT 'b' tag, 2 code, 20 val" + extra)
    with pytest.raises(CdwError):
        upload(service, target, "SELECT 'b' tag, 2 code")
    assert rows(path) == before
    service.save_schema(path, TableSchema("plain", (auto_definition().columns[-1],)))
    with duckdb.connect(path) as db:
        db.execute("ALTER TABLE plain ALTER COLUMN comment SET DEFAULT 'changed'")
    with pytest.raises(CdwError):
        service.table_schema(path, "plain")


def test_compound_primary_key_and_fixed_match_key(service, tmp_path):
    path = service.create_database(tmp_path / "compound.duckdb")
    schema = TableSchema("items", (Column("id", "INTEGER", primary_key=True),
                                   Column("tag", "VARCHAR", primary_key=True,
                                          default_kind=DefaultKind.FIXED, default_value="main"),
                                   Column("val", "INTEGER")), UniqueKey(("id", "tag")))
    service.save_schema(path, schema)
    target = Destination(path, "items")
    upload(service, target, "SELECT 1 id, 10 val UNION ALL SELECT 2, 20")
    upload(service, replace(target, duplicate_policy=DuplicatePolicy.UPDATE), "SELECT 1 id, 11 val")
    assert rows(path) == [(1, "main", 11), (2, "main", 20)]
    with duckdb.connect(path) as db:
        assert db.execute("SELECT constraint_column_names FROM duckdb_constraints() "
                          "WHERE constraint_type='PRIMARY KEY'").fetchone()[0] == ["id", "tag"]
        with pytest.raises(duckdb.ConstraintException):
            db.execute("INSERT INTO items VALUES (1,'main',12)")
        with pytest.raises(duckdb.ConstraintException):
            db.execute("INSERT INTO items VALUES (1,NULL,12)")


def test_schema_uses_the_tab_frame_without_an_inner_border(application, window):
    page = window.page(PageId.SQL)
    page.schema_action.trigger()
    editor = page.properties
    grid = editor.grid
    def check_frame():
        application.processEvents()
        assert grid.frameWidth() == 0 and grid.showGrid()
        assert grid.width() == editor.toolbar.width()
        bounds = grid.rect()
        assert grid.verticalHeader().x() == bounds.left()
        assert grid.horizontalHeader().y() == bounds.top()
        for child in (grid.viewport(), grid.horizontalHeader(), grid.verticalHeader(),
                      grid.verticalScrollBar().parentWidget(), grid.horizontalScrollBar().parentWidget()):
            if child.isVisible():
                assert bounds.contains(child.geometry())

    window.resize(1370, 780)
    idle(application, window)
    check_frame()
    grid.load([Column(f"field_{i}", "VARCHAR") for i in range(32)])
    grid.selectRow(grid.rowCount() - 1)
    grid.scrollToBottom()
    check_frame()
    assert grid.verticalScrollBar().isVisible()
    window.resize(960, 680)
    check_frame()
    assert grid.horizontalScrollBar().isVisible()
    page.result_tabs.remove_properties(editor)


def test_schema_target_joins_header_and_aligns_with_checks(application, window):
    from qtpy.QtGui import QColor
    from cdw.domain.appearance import AppearanceSettings, ThemeMode

    window.resize(1960, 920)
    data = window.page(PageId.SQL)
    data.schema_action.trigger()
    editor = data.properties
    grid = editor.grid
    assert grid.horizontalHeaderItem(grid.REQUIRED).text() == "필수 키"
    for mode, scale in ((ThemeMode.DARK, 1), (ThemeMode.LIGHT, 1.25)):
        window.theme.set_preferences(AppearanceSettings(mode=mode, ui_scale=scale))
        for rows in (2, 30, 2):
            grid.load([Column(f"field_{i}", "VARCHAR") for i in range(rows)])
            idle(application, window)
            QTest.qWait(50)
            style = window.theme.current
            assert grid.verticalScrollBar().isVisible() == (rows == 30)
            assert editor.heading_icon.isVisible()
            box = grid.batch.all_box
            center = box.mapTo(editor, box.rect().center()).x()
            icon = editor.heading_icon
            assert abs(icon.mapTo(editor, icon.rect().center()).x() - center) <= 1
            cell = grid.visualRect(grid.model().index(0, grid.INDEX))
            edge = grid.viewport().mapTo(editor, cell.center()).x() + style.metric("check_size") // 2
            name = editor.name_edit
            assert abs(name.mapTo(editor, name.rect().topRight()).x() - edge) <= 1
            assert editor.toolbar.geometry().bottom() + 1 == grid.y()
            image = editor.grab().toImage()
            ratio = image.devicePixelRatio()
            w = image.width()
            bottom = grid.rowViewportPosition(rows - 1) + grid.rowHeight(rows - 1)
            end = grid.viewport().mapTo(editor, grid.viewport().rect().topLeft()).y()
            end += min(grid.viewport().height(), bottom)
            h = round(end * ratio)
            frame = QColor(style.colors["table_header_line"])
            right = round((grid.viewport().geometry().right() + 1) * ratio) - 1
            for x in (0, w // 2, right):
                assert image.pixelColor(x, 0) == image.pixelColor(x, h - 1) == frame
            for x in (0, w - 1):
                assert image.pixelColor(x, editor.toolbar.height() // 2) != frame
            if rows == 2:
                y = round(grid.viewport().mapTo(editor, cell.center()).y() * ratio)
                for x in (0, w - 1):
                    assert image.pixelColor(x, y) != frame
                    assert image.pixelColor(x, y) != QColor(style.colors["table_grid"])
                for x in (0, w // 2, w - 1):
                    assert image.pixelColor(x, h) == image.pixelColor(w // 2, h) != frame
                    assert image.pixelColor(x, image.height() - 1) != frame
            divider = editor.target_divider
            line = divider.x() + divider.width() // 2
            assert line == grid.viewport().x() + grid.columnViewportPosition(grid.DEFAULT) - 1
            for x in (0, w // 2, right):
                assert image.pixelColor(x, round(grid.y() * ratio)) == frame
            for y in (grid.y() - 1, grid.y() + style.metric("border")):
                assert image.pixelColor(2, round(y * image.devicePixelRatio())) == QColor(style.colors["table_header"])
    data.result_tabs.remove_properties(editor)


def test_schema_hover_preserves_editor_focus_and_selection(application, window):
    from qtpy.QtCore import QPoint

    window.resize(1740, 900)
    data = window.page(PageId.SQL)
    editor = data.open_schema()
    grid = editor.grid
    grid.load([Column("a", "VARCHAR"), Column("b", "VARCHAR")])
    idle(application, window)
    QTest.qWait(150)
    name = grid.cellWidget(0, grid.NAME)
    name.setFocus()
    grid.setCurrentCell(0, grid.NAME)
    grid.clearSelection()
    initial = grid.snapshot()
    for column in (grid.NAME, grid.TYPE, grid.DEFAULT, grid.REQUIRED, grid.PRIMARY, grid.UNIQUE, grid.INDEX):
        rect = grid.visualRect(grid.model().index(1, column))
        # Include the grid lines that belong to the index but lie outside its editor.
        for pos in (rect.center(), QPoint(rect.right() - 10, rect.center().y()),
                    QPoint(rect.right() + 1, rect.center().y()), QPoint(rect.center().x(), rect.bottom() + 1)):
            QTest.mouseMove(window.windowHandle(), grid.viewport().mapTo(window, pos))
            application.processEvents()
            assert grid.currentRow() == 0 and name.hasFocus(), (column, pos)
            assert grid.batch.selected() == () and grid.batch.all_box.checkState() == Qt.Unchecked
    assert grid.snapshot() == initial
    other = grid.cellWidget(1, grid.NAME)
    QTest.mouseClick(other, Qt.LeftButton)
    assert other.hasFocus() and grid.currentRow() == 1
    assert grid.batch.selected() == (1,)
    data.result_tabs.remove_properties(editor)


def test_schema_toolbars_and_cell_backgrounds(application, window):
    window.resize(1350, 800)
    data = window.page(PageId.SQL)
    data.schema_action.trigger()
    editor = data.properties
    grid = editor.grid
    columns = (Column("id", "BIGINT", default_kind=DefaultKind.AUTO),
               Column("tag", "VARCHAR"), Column("state", "VARCHAR"))
    grid.load(columns)
    editor.name_edit.setFocus()
    QTest.mouseMove(editor.name_edit, editor.name_edit.rect().center())
    idle(application, window)
    assert editor.toolbar.x() == grid.x()
    assert editor.toolbar.width() == grid.width()
    assert editor.actions.isVisible() and not data.database_button.isVisible()
    assert editor.actions.isAncestorOf(editor.save_button)
    assert not grid.horizontalScrollBar().isVisible()

    def check_rows():
        grid.clearSelection()
        application.processEvents()
        image = grid.viewport().grab().toImage()
        scale = image.devicePixelRatio()
        colors = []
        for row in range(2):
            y = round((grid.rowViewportPosition(row) + 5) * scale)
            samples = {image.pixelColor(round((grid.columnViewportPosition(col) + 4) * scale), y).name()
                       for col in (grid.NAME, grid.TYPE, grid.DEFAULT, grid.REQUIRED)
                       if not grid.isColumnHidden(col)}
            assert len(samples) == 1
            colors.append(samples.pop())
        assert colors[0] != colors[1]

    check_rows()
    default = grid.cellWidget(0, grid.DEFAULT)
    button = default.options
    assert button.property("cdwCell")
    assert button.height() == default.kind.height() == default.height()
    assert button.geometry().right() == default.rect().right()
    assert default.kind.geometry().right() + 1 == button.x()
    grid.setCurrentCell(1, grid.NAME)
    editor.row_actions.remove.click()
    assert grid.rowCount() == 2
    check_rows()
    grid.load(columns, locked=True)
    check_rows()
    data.result_tabs.remove_properties(editor)


def test_schema_grid_default_options_and_primary_key(application, window, tmp_path, monkeypatch):
    data = window.page(PageId.SQL)
    data.schema_action.trigger()
    editor = data.properties
    path = str(tmp_path / "grid.duckdb")
    editor.load_file(path, create=True)
    idle(application, window)
    editor.name_edit.setText("items")
    grid = editor.grid
    grid.cellWidget(0, grid.NAME).setText("id")
    default = grid.cellWidget(0, grid.DEFAULT)
    auto = default.kind.findData(DefaultKind.AUTO)
    assert not default.kind.model().item(auto).isEnabled()
    grid.cellWidget(0, grid.TYPE).setCurrentText("BIGINT")
    assert default.kind.model().item(auto).isEnabled()
    default.kind.setCurrentIndex(auto)
    assert default.options.isVisible() and grid.checked(grid.REQUIRED) == ("id",)
    assert not grid.item(0, grid.UNIQUE).flags() & Qt.ItemIsUserCheckable

    def configure(dialog):
        dialog.start.setText("10")
        dialog.increment.setText("0")
        dialog._submit()
        assert dialog.feedback.text() and not dialog.result()
        dialog.increment.setText("5")
        dialog._submit()
        return dialog.result()

    monkeypatch.setattr(SequenceDialog, "exec", configure)
    default.options.click()
    grid.item(0, grid.PRIMARY).setCheckState(Qt.Checked)
    editor.add_button.click()
    grid.cellWidget(1, grid.NAME).setText("tag")
    fixed = grid.cellWidget(1, grid.DEFAULT)
    fixed.kind.setCurrentIndex(fixed.kind.findData(DefaultKind.FIXED))
    fixed.value.setText("RUN")
    assert fixed.value.isVisible()
    editor.save_button.click()
    idle(application, window)
    assert data.editor is None
    data.open_schema(path, "items")
    idle(application, window)
    grid = data.properties.grid
    assert grid.columns() == (Column("id", "BIGINT", primary_key=True, default_kind=DefaultKind.AUTO,
                                     start=10, increment=5),
                              Column("tag", "VARCHAR", default_kind=DefaultKind.FIXED, default_value="RUN"))
    assert not grid.cellWidget(0, grid.DEFAULT).kind.isEnabled()
    assert not grid.item(0, grid.PRIMARY).flags() & Qt.ItemIsUserCheckable
    data.results.close_result_tab(data.result_tabs.currentIndex())


def test_properties_tabs_isolate_sql_history_and_stage_schema(application, window, tmp_path, monkeypatch):
    page = window.page(PageId.SQL)
    service = window.service
    query(application, window, "SELECT 42 AS id")
    pane = page.result_tabs.current_pane()
    page.results.toolbar.find_button.click()
    assert page.results.find_bar.isVisible()
    path = service.create_database(tmp_path / "properties.duckdb")
    editor = page.open_schema(path)
    idle(application, window)
    assert not page.sql_editor.toPlainText() and not page.save_sql_button.isVisible()
    assert not page.sql_editor.placeholderText()
    assert page.result_tabs.current_pane() is None and page.result_tabs.last_data() is pane
    assert page.sql_editor.catalog.ddl and page.results.find_bar.isHidden()
    assert page.results.toolbar.find_button.isHidden()
    assert "ALTER TABLE" in page.sql_editor.catalog.complete("AL", 2)[1]
    sql = "CREATE TABLE jobs (id INT PRIMARY KEY, queue VARCHAR DEFAULT 'a,b')"
    page.sql_editor.setPlainText(sql)
    page.run_query()
    assert editor.dirty and editor.grid.rowCount() == 2 and not service.schema_tables(path)
    page.undo_button.click()
    assert not editor.dirty and editor.grid.rowCount() == 1
    page.redo_button.click()
    assert editor.grid.rowCount() == 2
    page.result_tabs.setCurrentWidget(pane)
    assert page.sql_editor.toPlainText() == "SELECT 42 AS id" and page.save_sql_button.isVisible()
    assert not page.sql_editor.catalog.ddl and page.database_button.isVisible()
    assert page.results.toolbar.find_button.isVisible()
    page.result_tabs.setCurrentWidget(editor)
    assert page.sql_editor.toPlainText() == sql and not page.database_button.isVisible()
    editor.save_button.click()
    idle(application, window)
    assert not editor.dirty and service.table_schema(path, "jobs").primary_key == ("id",)
    assert page.open_schema(path, "jobs") is editor and page.result_tabs.count() == 2
    for sql in ("ALTER TABLE jobs ADD COLUMN host VARCHAR", "CREATE INDEX host_idx ON jobs(host)"):
        page.sql_editor.setPlainText(sql)
        page.run_query()
    assert editor.grid.rowCount() == 3 and len(service.table_schema(path, "jobs").columns) == 2
    monkeypatch.setattr(CdwMessageBox, "question", lambda *a: CdwMessageBox.No)
    editor.save_button.click()
    assert editor.dirty and len(service.table_schema(path, "jobs").columns) == 2
    monkeypatch.setattr(CdwMessageBox, "question", lambda *a: CdwMessageBox.Yes)
    editor.save_button.click()
    idle(application, window)
    assert service.table_schema(path, "jobs").indexes == ("host",)
    assert not editor.dirty and not editor.save_button.isEnabled()
    page._open_table(page.schema_tree.currentItem())
    idle(application, window)
    result = page.result_tabs.current_pane()
    assert result.snapshot.main_table == "jobs"
    page.results.properties_requested.emit(result.snapshot.editable_file, result.snapshot.main_table)
    assert page.properties is editor
    page.results.close_result_tab(page.result_tabs.indexOf(result))
    idle(application, window)
    assert page.properties is editor
    page.detach_database()
    idle(application, window)
    assert page.result_tabs.count() == 1 and page.result_tabs.current_pane() is pane


def test_properties_ddl_preserves_data_and_rejects_stale_edits(service, tmp_path):
    path = service.create_database(tmp_path / "changes.duckdb")
    old = service.save_schema(path, TableSchema("items", (Column("id", "INTEGER"), Column("tag", "VARCHAR"))))
    upload(service, Destination(path, "items"), "SELECT 7 AS id, 'one' AS tag")
    def stage(sql, schema=old):
        return service.stage_schema_sql(sql, "items", lambda: schema, existing=True)[0]

    for invalid in ("DROP TABLE items", "DELETE FROM items", "SELECT 1", "CREATE TABLE items (id INTEGER)",
                    "ALTER TABLE other ADD host VARCHAR", "ALTER TABLE items ADD id INTEGER",
                    "ALTER TABLE items DROP tag; DROP TABLE items", "ALTER TABLE items ADD k INTEGER PRIMARY KEY"):
        with pytest.raises(CdwError):
            stage(invalid)
    draft = stage("ALTER TABLE main.items ADD COLUMN amount INTEGER DEFAULT 5 NOT NULL")
    saved = service.save_schema(path, draft, old)
    assert rows(path) == [(7, "one", 5)]
    with pytest.raises(CdwError):
        service.save_schema(path, old, old)
    with pytest.raises(CdwError):
        service.save_schema(path, stage("ALTER TABLE items ADD bad INTEGER NOT NULL", saved), saved)
    assert service.table_schema(path, "items") == saved
    service.save_schema(path, stage("ALTER TABLE items DROP COLUMN tag", saved), saved)
    assert rows(path) == [(7, 5)]


def test_properties_rename_follows_open_data_and_warns_about_references(application, window, tmp_path, monkeypatch):
    from test_sql_presets import save

    page, service = window.page(PageId.SQL), window.service
    path = service.create_database(tmp_path / "rename.duckdb")
    original = service.save_schema(path, definition())
    upload(service, Destination(path, "items"), "SELECT 7::BIGINT id, 'one' tag, 4 val")
    source = PlanSource("src", path=path, schema="main", table="items")
    service.tasks.save_task(save_task(TaskPlan((source,), destination=Destination(path, "items"))))
    window.controller.attach_database(path)
    idle(application, window)
    table = next(t for t in page.schema_tree.tables if t.storage_key == path)
    save(service, f"SELECT * FROM {table.name}", "report")
    page._open_table(page.schema_tree.linked_items[table.name])
    idle(application, window)
    pane = page.result_tabs.current_pane()
    prop = page.open_schema(path, "items")
    idle(application, window)
    assert prop.name_edit.isVisible() and not prop.name_edit.isReadOnly()
    assert prop.path_edit.isReadOnly() and prop.create_button.isHidden()
    prop.name_edit.setText("history")
    page.undo_button.click()
    assert prop.name_edit.text() == "items" and not prop.dirty
    page.redo_button.click()
    assert prop.name_edit.text() == "history" and prop.dirty
    assert service.table_schema(path, "items") == original
    prompts = []
    monkeypatch.setattr(CdwMessageBox, "question", lambda *a: prompts.append(a[-1]) or CdwMessageBox.No)
    prop.save_button.click()
    assert all(value in prompts[0] for value in ("items", "history", "Stats", "report"))
    assert prop.dirty and service.schema_tables(path) == [("items", True)]
    monkeypatch.setattr(CdwMessageBox, "question", lambda *a: CdwMessageBox.Yes)
    prop.save_button.click()
    idle(application, window)
    saved = service.table_schema(path, "history")
    assert saved.indexes == original.indexes and saved.keys == original.keys
    assert not prop.dirty and page.open_schema(path, "history") is prop
    assert page.result_tabs.tabText(page.result_tabs.indexOf(pane)) == "history"
    assert pane.snapshot.main_table == "history" and pane.snapshot.result.rows[0][0] == 7
    assert pane.snapshot.executed_sql.endswith(".main.history;")
    assert [t.display_name for t in page.schema_tree.tables if t.storage_key == path] == ["history"]
    staged = service.run_editor_sql(None, "UPDATE history SET val=9", sheets=page.result_tabs.editor_sheets())
    assert staged.snapshot.id == pane.snapshot.id and staged.grid.cell(0, 2) == 9
    assert service.metadata.table_references(path, "items") == ()
    assert service.metadata.table_references(path, "history") == (("sql", "report"), ("task", "Stats"))


def test_schema_rename_checks_conflicts_and_rolls_back_failed_alter(service, tmp_path):
    path = service.create_database(tmp_path / "collision.duckdb")
    old = service.save_schema(path, definition())
    other = service.save_schema(path, TableSchema("taken", (Column("n", "INTEGER"),)))
    upload(service, Destination(path, "items"), "SELECT 1::BIGINT id, 'one' tag, 4 val")
    with pytest.raises(CdwError):
        service.save_schema(path, replace(old, name="taken"), old)
    assert service.table_schema(path, "taken") == other
    draft, index = service.stage_schema_sql("ALTER TABLE main.items RENAME TO archived;", "items",
                                            lambda: old, existing=True)
    assert draft.name == "archived" and not index
    bad = replace(draft, columns=(*draft.columns, Column("bad", "INTEGER", required=True)))
    with pytest.raises(CdwError):
        service.save_schema(path, bad, old)
    assert service.table_schema(path, "items") == old
    assert rows(path) == [(1, "one", 4)]
    assert service.schema_tables(path) == [("items", True), ("taken", True)]
    service.save_schema(path, draft, old)
    with pytest.raises(CdwError):
        service.save_schema(path, draft, old)
    with duckdb.connect(path, read_only=True) as db:
        assert db.execute("FROM archived").fetchall() == [(1, "one", 4)]


def test_schema_row_actions_move_selection_and_protect_keys(application, window):
    page = window.page(PageId.SQL)
    page.schema_action.trigger()
    editor = page.properties
    grid, tools = editor.grid, editor.row_actions
    try:
        columns = (Column("id", "BIGINT", primary_key=True), Column("label", "VARCHAR"))
        grid.load(columns, originals=columns)
        grid.setCurrentCell(0, grid.NAME)
        assert not tools.remove.isEnabled() and not tools.down.isEnabled()
        grid.setCurrentCell(1, grid.NAME)
        assert tools.remove.isEnabled() and not tools.up.isEnabled()
        tools.add.click()
        grid.cellWidget(2, grid.NAME).setText("a")
        assert not tools.up.isEnabled()
        tools.add.click()
        grid.cellWidget(3, grid.NAME).setText("b")
        assert tools.up.isEnabled() and not tools.down.isEnabled()
        tools.up.click()
        assert grid.currentRow() == 2 and grid.cellWidget(2, grid.NAME).text() == "b"
        assert not tools.up.isEnabled()
        tools.remove.click()
        assert grid.rowCount() == 3 and grid.cellWidget(2, grid.NAME).text() == "a"
    finally:
        page.result_tabs.remove_properties(editor)


def test_delayed_destination_cannot_override_new_selection(application, service, tmp_path, monkeypatch):
    from threading import Event, get_ident

    path = service.create_database(tmp_path / "current.duckdb")
    saved = service.save_schema(path, definition())
    started, release, finished = Event(), Event(), Event()
    original = service.schema_tables
    main = get_ident()

    def lookup(name):
        assert get_ident() != main
        if name == "slow":
            started.set()
            try:
                assert release.wait(8)
                return []
            finally:
                finished.set()
        return original(name)

    monkeypatch.setattr(service, "schema_tables", lookup)
    dialog = SaveDatabaseDialog(service)
    fields = dialog.destination
    try:
        fields.path_edit.setText("slow")
        fields.load()
        wait_for(started.is_set)
        assert not dialog.submit_button.isEnabled()
        fields.path_edit.setText(path)
        fields.load()
        release.set()
        wait_for(lambda: finished.is_set() and not fields.busy)
        application.processEvents()
        assert fields.schema == saved
        assert fields.loaded == path
        assert dialog.submit_button.isEnabled()
    finally:
        release.set()
        dialog.close()
