import duckdb
import pytest
from qtpy.QtCore import Qt
from qtpy.QtTest import QTest
from qtpy.QtWidgets import QLabel, QStyle, QStyleOptionButton

from cdw.config import build_config
from cdw.desktop import DesktopService
from cdw.domain.contracts import CdwError, ErrorCode
from cdw.domain.plans import Destination, PlanSource, TaskPlan
from cdw.domain.tasks import TaskDefinition, TaskInputFormat
from cdw.ui.pages.base import PageId
from cdw.ui.preset_delete import CatalogDeleteDialog
from cdw.ui.option_form import OptionLabel
from cdw.ui.widgets import CdwCommandMenu
from test_result_workflow_ui import application, idle, modal, window
from test_sql_presets import command, run, save


def test_delete_checks_both_source_types_and_rolls_back_on_failure(tmp_path, monkeypatch):
    service = DesktopService(build_config(tmp_path))
    try:
        p = command(service, "jobs")
        service.collect(p.id)
        sql = save(service, "from jobs", "summary")
        plan = TaskPlan((PlanSource("src", preset_id=p.id),),
                        destination=Destination(str(tmp_path / "result.duckdb"), "jobs"))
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
def test_trash_combined_and_preset_only(application, window, monkeypatch, sql):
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

    def both(d):
        assert d.also.isEnabled() and not d.also.isChecked()
        assert not d.submit_button.isDefault()
        option = QStyleOptionButton()
        d.also.initStyleOption(option)
        mark = d.also.style().subElementRect(QStyle.SE_CheckBoxIndicator, option, d.also)
        heading = d.findChild(OptionLabel)
        assert d.also.mapTo(d, mark.topLeft()).x() == heading.mapTo(d, heading.rect().topLeft()).x()
        d.also.setChecked(True)
        assert d.delete_preset

    modal(application, page.drop_button.click, CatalogDeleteDialog, both)
    idle(application, window)
    tree = page.schema_tree
    assert p.id not in tree.preset_items
    assert p.qualified_table not in {t.name for t in tree.tables}
    assert not any(t.preset_id == p.id for t in tree.tables)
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
        assert d.also is None and d.delete_preset and d.table is None

    modal(application, lambda: tree._file_menu(tree.visualItemRect(item).center()), CatalogDeleteDialog, only)
    idle(application, window)
    assert p.id not in tree.preset_items
    assert service.query_workspace(None, "from source.more_jobs").result.rows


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
    dialog.deleteLater()

    def used(d):
        assert not d.also.isEnabled() and not d.delete_preset
        assert any(label.text() == "summary" for label in d.findChildren(QLabel))

    modal(application, page.drop_button.click, CatalogDeleteDialog, used)
    idle(application, window)
    assert not service.workspace_tables() and service.get_preset(p.id) == p


def test_file_delete_only_removes_selected_table(application, window, tmp_path):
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
        assert d.also is None and not d.delete_preset
        assert any(label.text() == str(path) for label in d.findChildren(QLabel))

    modal(application, page.drop_button.click, CatalogDeleteDialog, file_only)
    idle(application, window)
    assert [t.display_name for t in tree.tables] == ["other"]
