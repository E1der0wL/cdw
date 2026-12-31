import duckdb
import pytest
from qtpy.QtCore import Qt
from qtpy.QtTest import QTest
from qtpy.QtWidgets import QCheckBox, QLabel

from cdw.config import build_config
from cdw.desktop import DesktopService
from cdw.domain.contracts import CdwError, ErrorCode
from cdw.domain.plans import Destination, PlanSource, TaskPlan
from cdw.domain.schema import Column, TableSchema
from cdw.domain.tasks import TaskDefinition, TaskInputFormat
from cdw.i18n import tr
from cdw.ui.pages.base import PageId
from cdw.ui.preset_delete import CatalogDeleteDialog
from cdw.ui.widgets import CdwCommandMenu
from test_result_workflow_ui import application, idle, modal, window
from test_sql_presets import command, run, save


def test_delete_checks_both_source_types_and_rolls_back_on_failure(tmp_path, monkeypatch):
    service = DesktopService(build_config(tmp_path))
    try:
        p = command(service, "jobs")
        service.collect(p.id)
        sql = save(service, "from jobs", "summary")
        path = service.create_database(tmp_path / "result.duckdb")
        service.save_schema(path, TableSchema("jobs", (Column("id", "BIGINT"),)))
        plan = TaskPlan((PlanSource("src", preset_id=p.id),), destination=Destination(str(path), "jobs"))
        task = TaskDefinition("task", "Daily", "", (), None, {}, TaskInputFormat.NONE, ",", plan=plan)
        service.tasks.save_task(task)
        assert set(service.metadata.preset_references(p.id)) == {("task", "Daily"), ("sql", "summary")}
        with pytest.raises(CdwError) as err:
            service.delete_preset(p.id, p.qualified_table)
        assert err.value.code == ErrorCode.PRESET_CONFLICT
        service.delete_preset(sql.id)
        with pytest.raises(CdwError):
            service.delete_preset(p.id)
        service.tasks.delete_task(task.id)
        other = command(service, "other")
        with pytest.raises(CdwError):
            service.delete_preset(other.id, p.qualified_table)

        def fail(*args):
            raise CdwError(ErrorCode.QUERY_FAILED)

        with monkeypatch.context() as patch:
            patch.setattr(service._store, "execute_change", fail)
            with pytest.raises(CdwError):
                service.delete_preset(p.id, p.qualified_table)
        assert service.get_preset(p.id) == p
        assert service.query_workspace(p.id, "from source.jobs").result.rows
        service.delete_preset(p.id)
        with pytest.raises(CdwError, match=".+") as missing:
            service.tasks.save_task(task)
        assert missing.value.code == ErrorCode.NOT_FOUND
        with pytest.raises(CdwError) as missing:
            service.sql_presets.save(sql)
        assert missing.value.code == ErrorCode.NOT_FOUND
    finally:
        service.close()


@pytest.mark.parametrize("sql", [False, True])
def test_kept_table_does_not_inherit_new_preset(application, window, sql):
    service = window.service
    page = window.page(PageId.SQL)
    old = command(service, "jobs")
    service.collect(old.id)
    service.delete_preset(old.id, expected=old)
    new = save(service, "SELECT 42 AS answer", "jobs") if sql else command(service, "jobs")
    page.refresh_presets(new.id)
    idle(application, window)
    tree = page.schema_tree
    table, = tree.tables
    assert table.preset_id is None and table.name == new.qualified_table
    assert tree.preset_items[new.id].text(2) == "미수집"
    assert not tree.collected
    assert service.query_workspace(None, "FROM source.jobs").result.columns[0] == "hostname"
    with pytest.raises(CdwError):
        service.sql_presets.discover("FROM source.jobs", tree.tables)
    if sql:
        run(service, new)
    else:
        service.collect(new.id)
    collected, = service.workspace_tables()
    assert collected.preset_id == new.id
    assert collected.columns[0][0] == ("answer" if sql else "hostname")


@pytest.mark.parametrize("sql", [False, True])
def test_trash_on_preset_preserves_all_tables(application, window, monkeypatch, sql):
    service = window.service
    page = window.page(PageId.SQL)
    p = command(service, "jobs")
    if sql:
        p = save(service, "from jobs")
        run(service, p)
    else:
        service.collect(p.id)
        service.collect(p.id, table_name="another")
    page.refresh_presets(p.id)
    idle(application, window)

    def confirm(d):
        assert d.preset == p.name and d.table is None
        assert not d.submit_button.isDefault() and not d.findChildren(QCheckBox)
        assert any(label.text() == tr("preset.keep_tables") for label in d.findChildren(QLabel))

    modal(application, page.drop_button.click, CatalogDeleteDialog, confirm)
    idle(application, window)
    tree = page.schema_tree
    assert p.id not in tree.preset_items
    assert p.qualified_table in {t.name for t in tree.tables}
    assert not any(t.preset_id == p.id for t in tree.tables)
    assert service.query_workspace(None, f"FROM {p.qualified_table}").result.rows
    if not sql:
        assert service.query_workspace(None, "from source.another").result.rows
        assert not service.sql_presets.recent
    p = command(service, "more_jobs")
    service.collect(p.id)
    page.refresh_presets(p.id)
    idle(application, window)
    item = tree.preset_items[p.id]
    monkeypatch.setattr(CdwCommandMenu, "exec", lambda menu, pos: menu.actions()[-1])

    def only(d):
        assert d.preset == p.name and d.table is None and not d.findChildren(QCheckBox)

    modal(application, lambda: tree._file_menu(tree.visualItemRect(item).center()), CatalogDeleteDialog, only)
    idle(application, window)
    assert p.id not in tree.preset_items
    assert service.query_workspace(None, "from source.more_jobs").result.rows


@pytest.mark.parametrize("collected", [False, True])
def test_context_edit_command_preset(application, window, monkeypatch, collected):
    page = window.page(PageId.SQL)
    preset = command(window.service, "jobs")
    if collected:
        window.service.collect(preset.id)
    page.refresh_presets(preset.id)
    idle(application, window)
    tree = page.schema_tree
    item = tree.preset_items[preset.id]

    def choose_edit(menu, pos):
        action = next(a for a in menu.actions() if a.text() == tr("preset.edit"))
        assert not action.icon().isNull()
        return action

    monkeypatch.setattr(CdwCommandMenu, "exec", choose_edit)
    tree._file_menu(tree.visualItemRect(item).center())
    editor = page.editor
    assert editor.name_edit.text() == preset.name
    editor.tabs.setCurrentWidget(editor.parsing_page)
    application.processEvents()
    assert editor.parsing.type_row.isVisible()
    assert not editor.parsing.header_combo.isVisible()
    editor.infer_types_combo.setCurrentIndex(0)
    assert editor.edit_rules_button.isEnabled()
    editor.save_button.click()
    idle(application, window)
    assert window.service.get_preset(preset.id).parsing.default_rules
    assert len(window.service.list_presets()) == 1


@pytest.mark.parametrize("sql", [False, True])
def test_context_delete_table_keeps_preset(application, window, monkeypatch, sql):
    service = window.service
    page = window.page(PageId.SQL)
    preset = command(service, "jobs")
    if sql:
        preset = save(service, "from jobs")
        run(service, preset)
    else:
        service.collect(preset.id)
    page.refresh_presets(preset.id)
    idle(application, window)
    tree = page.schema_tree
    item = tree.collected[preset.qualified_table]
    drop, delete = tr("data.drop"), tr("preset.delete")

    def choose_table(menu, pos):
        actions = {a.text(): a for a in menu.actions()}
        assert actions[drop].isEnabled() and delete not in actions
        assert tr("preset.edit") not in actions and tr("preset.copy") not in actions
        return actions[drop]

    def confirm(dialog):
        assert dialog.table == preset.qualified_table
        assert dialog.preset is None and not dialog.findChildren(QCheckBox)

    monkeypatch.setattr(CdwCommandMenu, "exec", choose_table)
    modal(application, lambda: tree._file_menu(tree.visualItemRect(item).center()), CatalogDeleteDialog, confirm)
    idle(application, window)
    assert preset.qualified_table not in {t.name for t in service.workspace_tables()}
    remaining = tree.preset_items[preset.id]
    assert remaining.data(0, Qt.UserRole) is None
    labels = []
    monkeypatch.setattr(CdwCommandMenu, "exec", lambda menu, pos: labels.extend(a.text() for a in menu.actions()))
    tree._file_menu(tree.visualItemRect(remaining).center())
    assert delete in labels and drop not in labels


def test_used_preset_disables_definition_only_and_enter_cancels(application, window):
    service = window.service
    p = command(service, "jobs")
    service.collect(p.id)
    save(service, "from jobs", "summary")
    page = window.page(PageId.SQL)
    page.refresh_presets(p.id)
    idle(application, window)
    refs = service.metadata.preset_references(p.id)
    dialog = CatalogDeleteDialog(page, table=None, preset=p.name, path=None, references=refs, collected=True)
    dialog.show()
    application.processEvents()
    assert not dialog.submit_button.isEnabled()
    QTest.keyClick(dialog, Qt.Key_Return)
    assert not dialog.isVisible() and not dialog.result()
    assert any(label.text() == "summary" for label in dialog.findChildren(QLabel))
    dialog.deleteLater()
    page.schema_tree.setCurrentItem(page.schema_tree.collected[p.qualified_table])

    def table_only(d):
        assert d.table == p.qualified_table and d.preset is None
        assert not any(label.text() == "summary" for label in d.findChildren(QLabel))

    modal(application, page.drop_button.click, CatalogDeleteDialog, table_only)
    idle(application, window)
    assert not service.workspace_tables() and service.get_preset(p.id) == p


@pytest.mark.parametrize("context_menu", [False, True])
def test_file_delete_only_removes_selected_table(application, window, tmp_path, monkeypatch, context_menu):
    path = tmp_path / "example.duckdb"
    with duckdb.connect(str(path)) as db:
        db.execute("create table jobs(id int); create table other(id int)")
    page = window.page(PageId.SQL)
    page.controller.attach_database(str(path))
    idle(application, window)
    tree = page.schema_tree
    table = next(t for t in tree.tables if t.display_name == "jobs")
    tree.setCurrentItem(tree.linked_items[table.name])

    def file_only(d):
        assert d.preset is None and not d.findChildren(QCheckBox)
        assert any(label.text() == str(path) for label in d.findChildren(QLabel))

    def choose(menu, pos):
        actions = {a.text(): a for a in menu.actions()}
        assert tr("preset.delete") not in actions
        return actions[tr("data.drop")]

    if context_menu:
        monkeypatch.setattr(CdwCommandMenu, "exec", choose)
        pos = tree.visualItemRect(tree.currentItem()).center()
        modal(application, lambda: tree._file_menu(pos), CatalogDeleteDialog, file_only)
    else:
        modal(application, page.drop_button.click, CatalogDeleteDialog, file_only)
    idle(application, window)
    assert [t.display_name for t in tree.tables] == ["other"]
