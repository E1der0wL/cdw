from uuid import uuid4

import duckdb
import pytest

from cdw.domain.contracts import CdwError
from cdw.domain.sql_presets import SqlPreset, SqlSource
from cdw.ui.pages.base import PageId
from cdw.ui.preset_delete import CatalogDeleteDialog
from cdw.ui.sql_presets import BatchDialog
from test_sql_presets import command, save
from test_result_workflow_ui import application, idle, modal, window


def test_repeat_collect_keeps_edited_and_hidden_tables(application, window):
    page = window.page(PageId.SQL)
    service = window.service
    preset = command(service, "jobs")
    page.refresh_presets(preset.id)
    idle(application, window)
    page.collect()
    idle(application, window)
    first = page.result_tabs.current_pane()
    assert first.label == "jobs"
    assert first.proxy.setData(first.proxy.index(0, 0), "local")
    page.result_tabs.hide_table(first)
    page.collect()
    idle(application, window)
    second = page.result_tabs.current_pane()
    assert second.label == "jobs_2"
    assert page.schema_tree.currentItem().childCount() == 0
    assert first.proxy.index(0, 0).data() == "local"
    assert second.proxy.index(0, 0).data() != "local"
    modal(application, page.delete_table_button.click, CatalogDeleteDialog, lambda d: None)
    idle(application, window)
    assert list(page.table_tree.collected) == ["memory.source.jobs"]
    assert page.result_tabs.retained() == (first,)
    page.collect()
    idle(application, window)
    assert page.result_tabs.current_pane().label == "jobs_2"
    assert first.proxy.index(0, 0).data() == "local"


def test_db_source_private_sql_and_explicit_reuse(application, window, tmp_path):
    page = window.page(PageId.SQL)
    service = window.service
    path = tmp_path / "files.duckdb"
    with duckdb.connect(str(path)) as db:
        db.execute("CREATE TABLE hosts AS SELECT 3 AS n")
    page.controller.attach_database(str(path))
    idle(application, window)
    linked, = page.schema_tree.tables
    assert page.collect_button.isEnabled()
    assert not page.result_tabs.sql_tables().available
    with pytest.raises(CdwError):
        service.run_editor_sql(None, f"FROM {linked.name}", sheets=page.result_tabs.sql_tables())
    page.collect()
    idle(application, window)
    first = page.result_tabs.current_pane()
    assert first.label == "hosts"
    assert first.proxy.setData(first.proxy.index(0, 0), "9")
    page.collect()
    idle(application, window)
    assert page.result_tabs.current_pane().label == "hosts_2"
    assert first.source_model.grid[0][0] == 9
    page.detach_database()
    idle(application, window)
    assert not page.schema_tree.tables
    assert len(page.table_tree.tables) == 2
    assert page.result_tabs.current_pane().source_model.grid[0][0] == 3
    saved = save(service, "SELECT n+1 AS n FROM hosts_2", "report")
    page.refresh_presets(saved.id)
    idle(application, window)
    page.collect()
    idle(application, window)
    assert page.result_tabs.current_pane().source_model.grid[0][0] == 4
    assert not service._store.linked_paths()

    def reuse(dialog):
        method = dialog.pages[0].method
        method.setCurrentIndex(method.findData("memory.source.hosts"))
        assert dialog.pages[0].reuse == "memory.source.hosts"

    modal(application, page.collect_options_button.click, BatchDialog, reuse)
    idle(application, window)
    assert page.result_tabs.current_pane().label == "report_2"
    assert page.result_tabs.current_pane().source_model.grid[0][0] == 10
    assert len(page.table_tree.tables) == 4
    with duckdb.connect(str(path)) as db:
        assert db.execute("FROM hosts").fetchone() == (3,)


def test_private_aliases_and_multiple_destinations(application, window, tmp_path):
    service = window.service
    registry = service.sql_presets
    selections = []
    for i in (1, 2):
        path = tmp_path / f"data{i}.duckdb"
        with duckdb.connect(str(path)) as db:
            db.execute(f"CREATE TABLE items AS SELECT {i} AS n")
        src = SqlSource("items", path=str(path), schema="main", workspace_name="items")
        name = f"report_{i}"
        saved = registry.save(SqlPreset(str(uuid4()), name, name, "FROM items", (src,)))
        selections.append(SqlSource(name, saved.id))
    result = registry.run(registry.plan(selections))
    assert [service.query_workspace(None, f"FROM {name}").result.rows[0][0] for name in result.outputs] == [1, 2]
    assert len(result.tables) == 2
    assert not service._store.linked_paths()
    page = window.page(PageId.SQL)
    page.tables.refresh(result.tables)
    page._open_table(page.table_tree.collected[result.outputs[0]])
    idle(application, window)
    pane = page.result_tabs.current_pane()
    page.tables._edit([pane.source], "renamed")
    idle(application, window)
    assert pane.source == "memory.source.renamed"
    assert page.workspace_presets.preview_inputs("FROM renamed")[0].preset_id == selections[0].preset_id
    assert tuple(service.query_workspace(None, "FROM source.renamed").result.rows) == ((1,),)
    for item in page.table_tree.collected.values():
        item.setSelected(True)
    modal(application, page.delete_table_button.click, CatalogDeleteDialog, lambda d: None)
    idle(application, window)
    assert not service.workspace_tables() and not page.result_tabs.retained()
    assert len(registry.definitions()) == 2


def test_command_and_file_with_same_name_can_be_collected_together(application, window, tmp_path):
    page = window.page(PageId.SQL)
    preset = command(window.service, "servers")
    page.refresh_presets(preset.id)
    idle(application, window)
    path = tmp_path / "inventory.duckdb"
    with duckdb.connect(str(path)) as db:
        db.execute("CREATE TABLE servers AS SELECT 42 AS id")
    page.controller.attach_database(str(path))
    idle(application, window)
    tree = page.schema_tree
    file_item, = tree.linked_items.values()
    assert tree.selectedItems() == [file_item]
    tree.preset_items[preset.id].setSelected(True)

    def accept(dialog):
        assert len(dialog.pages) == 2
        assert all(row.table_name == "servers" for row in dialog.pages)

    for count in (2, 4):
        modal(application, page.collect_button.click, BatchDialog, accept)
        idle(application, window)
        assert len(tree.selectedItems()) == 2
        tables = page.table_tree.tables
        assert len(tables) == count
        assert {t.display_name for t in tables} == {"servers", *(f"servers_{i}" for i in range(2, count + 1))}
        assert sum(t.preset_id == preset.id for t in tables) == count // 2
        assert sum(t.origin is not None for t in tables) == count // 2
