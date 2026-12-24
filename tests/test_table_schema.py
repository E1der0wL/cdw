"""A schema belongs to its DuckDB file, including after closing the GUI."""
from dataclasses import replace
import weakref

import duckdb
import pytest
from qtpy.QtCore import Qt

from cdw.config import build_config
from cdw.desktop import DesktopService
from cdw.domain.contracts import CdwError, DuplicatePolicy, KeyMatch, UniqueKey, WriteMode
from cdw.domain.plans import Destination, PlanSource, TaskPlan
from cdw.domain.schema import Column, TableSchema
from cdw.ui.database_dialogs import SaveDatabaseDialog
from cdw.ui.pages.base import PageId
from cdw.ui.task_dialog import TaskDialog
from cdw.ui.widgets import CdwFileDialog, CdwMessageBox
from test_result_workflow_ui import application, idle, query, window
from test_task_plans import save_task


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


def test_schema_page_create_import_reopen_update(application, window, tmp_path, monkeypatch):
    path = tmp_path / "new.duckdb"
    query(application, window, "SELECT 1 AS id, 'one' AS tag, 10 AS val")
    window.nav_buttons[PageId.SCHEMA].click()
    page = window.page(PageId.SCHEMA)
    monkeypatch.setattr(CdwFileDialog, "getSaveFileName", lambda *a, **k: (str(path), ""))
    page.create_button.click()
    idle(application, window)
    assert path.exists() and page.table_combo.count() == 1
    page.name_edit.setText("items")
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
    assert page.original.keys == definition(match=KeyMatch.ANY).keys
    assert page.original.indexes == ("val",)
    assert page.table_combo.currentData() == "items"
    page.table_combo.setCurrentIndex(0)
    assert page.grid.rowCount() == 1 and not page.grid.checked(3)
    page.table_combo.setCurrentIndex(1)
    idle(application, window)
    assert page.grid.checked(3) == ("id", "tag")
    assert not page.add_button.isVisible()
    assert not hasattr(page, "mode_combo")
    page.grid.item(2, 4).setCheckState(Qt.Unchecked)
    page.save_button.click()
    idle(application, window)
    assert window.service.table_schema(path, "items").indexes == ()


def test_unregistered_targets_cannot_be_created_by_tasks(service, tmp_path):
    path = tmp_path / "target.duckdb"
    source = service.create_database(tmp_path / "source.duckdb")
    with duckdb.connect(source) as db:
        db.execute("CREATE TABLE incoming AS SELECT 1 id")
    plan = TaskPlan((PlanSource("incoming", path=source, schema="main", table="incoming"),),
                    destination=Destination(str(path), "items"))
    task = service.tasks.save_task(save_task(plan))
    with pytest.raises(CdwError):
        service.tasks.run_task(task.id)
    assert not path.exists()
    service.create_database(path)
    with pytest.raises(CdwError):
        service.tasks.run_task(task.id)
    assert service.database_tables(path) == []


def test_task_editor_restores_policy_and_resets_when_target_changes(application, window, tmp_path):
    service = window.service
    path = service.create_database(tmp_path / "choices.duckdb")
    service.save_schema(path, definition())
    service.save_schema(path, TableSchema("plain", (Column("id", "BIGINT"),)))
    source = PlanSource("src", path=path, schema="main", table="items")
    target = Destination(path, "items", DuplicatePolicy.UPDATE, WriteMode.REPLACE)
    task = service.tasks.save_task(save_task(TaskPlan((source,), destination=target)))
    dialog = TaskDialog(service.tasks, service.tasks.get_task(task.id), parent=window.page(PageId.TASKS))
    dialog.show()
    try:
        dialog.tabs.setCurrentIndex(1)
        fields = dialog.destination
        assert fields.mode_combo.currentData() == WriteMode.REPLACE
        assert not fields.conflict_combo.isHidden()
        assert fields.conflict_combo.currentData() == DuplicatePolicy.UPDATE
        fields.table_combo.setCurrentText("plain")
        assert fields.mode_combo.currentData() == WriteMode.APPEND
        assert fields.mode_combo.isEnabled()
        assert fields.conflict_combo.isHidden()
        assert fields.values()[0].duplicate_policy == DuplicatePolicy.ERROR
        fields.table_combo.setCurrentText("items")
        assert not fields.conflict_combo.isHidden()
        assert fields.conflict_combo.currentData() == DuplicatePolicy.ERROR
        fields.conflict_combo.setCurrentIndex(fields.conflict_combo.findData(DuplicatePolicy.IGNORE))
        dialog.save_button.click()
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
    editor = TaskDialog(service.tasks, task, parent=window.page(PageId.TASKS))
    dialog = SaveDatabaseDialog(service, parent=window)
    try:
        editor.tabs.setCurrentIndex(1)
        dialog.destination.path_edit.setText(path)
        dialog.destination.load()
        for form in (editor, dialog):
            fields = form.destination
            assert fields.mode_combo.currentData() == WriteMode.APPEND
            assert fields.conflict_combo.isHidden()
            fields.mode_combo.setCurrentIndex(fields.mode_combo.findData(WriteMode.REPLACE))
            monkeypatch.setattr(CdwMessageBox, "question", lambda *_: CdwMessageBox.No)
            form._save()
            assert form.result() == 0
            if form is editor:
                assert service.tasks.get_task(task.id).plan.destination == target
            monkeypatch.setattr(CdwMessageBox, "question", lambda *_: CdwMessageBox.Yes)
            form._save()
            assert form.result() == 1, form.feedback.text()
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


def test_legacy_table_policy_cannot_override_collection(service, tmp_path):
    path = service.create_database(tmp_path / "previous.duckdb")
    service.save_schema(path, definition())
    with duckdb.connect(path) as db:
        comment = db.execute("SELECT comment FROM duckdb_tables() WHERE table_name='items'").fetchone()[0]
        assert "duplicate_policy" not in comment and '"mode"' not in comment
        legacy = comment.replace('"keys": {', '"mode": "replace", "keys": {"duplicate_policy": "update", ')
        db.execute(f"COMMENT ON TABLE items IS '{legacy}'")
    target = Destination(path, "items")
    upload(service, target, "SELECT 1 id, 'a' tag, 10 val")
    with pytest.raises(CdwError):
        upload(service, target, "SELECT 1 id, 'a' tag, 20 val")
    assert rows(path) == [(1, "a", 10)]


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
    path = tmp_path / "legacy.duckdb"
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
    legacy = plan.to_dict()
    legacy["destination"].pop("duplicate_policy")
    legacy["destination"].update(mode="replace", keys={"duplicate_policy": "ignore"})
    assert TaskPlan.from_dict(legacy).destination == replace(target, mode=WriteMode.REPLACE)
    legacy["destination"].pop("mode")
    assert TaskPlan.from_dict(legacy) == plan
    legacy["destination"].pop("keys")
    assert TaskPlan.from_dict(legacy).destination.duplicate_policy == DuplicatePolicy.ERROR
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
