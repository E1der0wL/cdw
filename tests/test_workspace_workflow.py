from contextlib import contextmanager
from dataclasses import replace

from qtpy.QtCore import Qt
from qtpy.QtGui import QTextCursor

from cdw.domain.contracts import WriteMode
from cdw.domain.filtering import ColumnFilter, FilterOperator
from cdw.domain.plans import Destination
from cdw.domain.schema import Column, TableSchema
from cdw.ui.result_tabs import PendingTab
from cdw.ui.sql_presets import CopyPresetDialog, TaskInputsDialog
from test_parameters import template
from test_result_workflow_ui import PageId, application, idle, modal, query, window
from test_sql_presets import command, run, save
from test_table_schema import upload
from test_task_plans import sources, save_task, sql_plan, wait_for


def test_copy_command_and_sql_presets(application, window):
    page, service = window.page(PageId.SQL), window.service
    cmd = service.save_preset(template(service))
    sql = save(service, "SELECT * FROM " + cmd.qualified_table)
    for original in (cmd, sql):
        page.refresh_presets(original.id)
        idle(application, window)
        modal(application, page.schema_tree.copy_preset_requested.emit, CopyPresetDialog,
              lambda dialog: None)
        idle(application, window)
        assert page.selected_preset_id != original.id
        definitions = service.sql_presets.definitions()
        get = service.get_preset if original is cmd else definitions.__getitem__
        copied = get(page.selected_preset_id)
        assert copied == replace(original, id=copied.id, table_name=original.table_name + "_copy",
                                 name=original.name + "_copy")
        assert get(original.id) == original
    assert not service.list_runs()


def test_old_sheet_never_makes_task_from_reused_preset_name(application, window):
    page, service = window.page(PageId.SQL), window.service
    original = command(service, "jobs")
    service.collect(original.id)
    page.refresh_presets(original.id)
    idle(application, window)
    page._open_table(page.table_tree.collected[original.qualified_table])
    idle(application, window)
    direct = page.result_tabs.current_pane()
    derived = query(application, window, "SELECT hostname FROM memory.source.jobs")
    assert page.make_task.isEnabled()
    page.controller.delete_preset(original.id, expected=original)
    idle(application, window)
    replacement = save(service, "SELECT 42 AS unrelated", "jobs")
    for collected in (False, True):
        if collected:
            run(service, replacement)
        page.refresh_presets(replacement.id)
        idle(application, window)
        for pane in (direct, derived):
            page.result_tabs.setCurrentWidget(pane)
            assert not page.make_task.isEnabled() and page.send_task.isEnabled()
            assert page.workspace_presets.preview_inputs(pane.snapshot.executed_sql) is None
            page.sql_editor.setPlainText(pane.snapshot.executed_sql)
            assert not page.save_sql_button.isEnabled() and not page.create_task_action.isEnabled()
        page.sql_editor.setPlainText("SELECT * FROM jobs")
        assert not page.create_task_action.isEnabled()
    page._open_table(page.table_tree.collected["memory.source.jobs_2"])
    idle(application, window)
    assert page.make_task.isEnabled()
    assert page.result_tabs.current_pane().snapshot.result.columns == ("unrelated",)


def test_task_source_arguments_per_alias(application, window):
    page, service = window.page(PageId.SQL), window.service
    original = template(service)
    preset = service.save_preset(replace(original, parameters=(
        replace(original.parameters[0], default="default_user"), *original.parameters[1:])))
    for table, user in (("active", "alpha"), ("pending", "beta")):
        service.collect(preset.id, parameters={"user": user}, table_name=table, extra_arguments=("-r",))
    page.refresh_presets(preset.id)
    idle(application, window)
    query(application, window, "select * from source.active union all select * from source.pending")

    def select(dialog):
        assert len(dialog.remember) == 2
        for source, box in dialog.remember.items():
            assert not box.isChecked()
            box.setChecked(source.table == "pending")

    modal(application, page.make_task.trigger, TaskInputsDialog, select)
    task = window.page(PageId.TASKS).editor
    ed = task.data_editor
    wait_for(lambda: not ed.preview_busy)
    assert ed.validated
    assert {row[0] for row in ed.preview.model().result.rows} == {"default_user", "beta"}
    assert not ed.sources[0].parameters and not ed.sources[0].extra_arguments
    assert ed.sources[1].extra_arguments == ("-r",)
    task.reject()


def test_replace_empty_is_opt_in(application, window, tmp_path, sources):
    service = window.service
    path = service.create_database(tmp_path / "dest.duckdb")
    schema = service.save_schema(path, TableSchema("jobs", (Column("id", "INTEGER"),)))
    target = Destination(path, "jobs", table_id=schema.table_id)
    upload(service, target, "SELECT 42::INTEGER as id")
    service.attach_database(path)
    table = next(t for t in service.workspace_tables() if t.display_name == "jobs")
    plan = sql_plan(sources[:1], "select id from jobs where cpu > 1000")
    task = save_task(replace(plan, destination=target))
    for clear in (False, True):
        dest = replace(target, mode=WriteMode.REPLACE, replace_empty=clear)
        task = service.tasks.save_task(replace(task, plan=replace(task.plan, destination=dest)))
        assert service.tasks.get_task(task.id).plan.destination == dest
        service.tasks.run_task(task.id)
        assert tuple(service.query_workspace(None, "FROM " + table.name).result.rows) == (() if clear else ((42,),))


def test_sheet_sql_cursor_undo_and_scroll(application, window):
    page = window.page(PageId.SQL)
    tabs, editor = page.result_tabs, page.sql_editor
    first = tabs.new_sheet()
    editor.insertPlainText("SELECT 1\n" * 100)
    cursor = editor.textCursor()
    cursor.setPosition(410)
    cursor.setPosition(414, QTextCursor.KeepAnchor)
    editor.setTextCursor(cursor)
    editor.verticalScrollBar().setValue(40)
    y = editor.verticalScrollBar().value()
    second = tabs.new_sheet()
    assert not editor.toPlainText()
    editor.insertPlainText("SELECT 2")
    tabs.setCurrentWidget(first)
    assert editor.textCursor().position() == 414 and editor.textCursor().anchor() == 410
    assert editor.verticalScrollBar().value() == y > 0
    editor.undo()
    assert not editor.toPlainText()
    tabs.setCurrentWidget(second)
    assert editor.toPlainText() == "SELECT 2"
    tabs.setCurrentWidget(first)
    editor.redo()
    assert editor.toPlainText() == "SELECT 1\n" * 100


def test_session_opt_in_safe_restore_and_clear(application, tmp_path, sources):
    open_window = contextmanager(window.__wrapped__)
    with open_window(application, tmp_path) as w:
        p = w.page(PageId.SQL)
        assert not p.session.enabled
        w.page(PageId.SETTINGS).restore_workspace.setChecked(True)
        tables = _attach_sources(application, w, sources)
        tab = query(application, w, "SELECT * FROM " + tables["jobs"])
        tab.proxy.sort(2, Qt.DescendingOrder)
        idle(application, w)
        tab.proxy.apply_filter(2, ColumnFilter(FilterOperator.GREATER, "10"))
        idle(application, w)
        query(application, w, "select concat('private ', 'result') as foo")
        p.sql_editor.setPlainText("select 23 as foo")
        p.result_tabs.new_sheet()
        p.sql_editor.setPlainText("select 3")
        p.result_tabs.setCurrentIndex(0)
        p.sql_editor.setPlainText("select 1")
        p.session.save()
        assert "private result" not in p.session.settings.value("workspace/state")
    with open_window(application, tmp_path) as w:
        p = w.page(PageId.SQL)
        tabs = p.result_tabs
        assert tabs.count() == 3 and tabs.currentIndex() == 0
        assert p.sql_editor.toPlainText() == "select 1"
        assert tabs.current_pane().proxy.row_indices() == (1, 2)
        assert isinstance(tabs.widget(1), PendingTab)
        tabs.setCurrentIndex(2)
        assert p.sql_editor.toPlainText() == "select 3"
        tabs.setCurrentIndex(1)
        assert p.sql_editor.toPlainText() == "select 23 as foo"
        p.run_query()
        idle(application, w)
        assert tabs.count() == 4 and tabs.currentIndex() == 3
        assert isinstance(tabs.widget(1), PendingTab)
        assert tuple(tabs.current_pane().snapshot.result.rows) == ((23,),)
        w.page(PageId.SETTINGS).restore_workspace.setChecked(False)
        assert not p.session.settings.contains("workspace/state")


def test_restore_preset_requires_user_action_and_does_not_save_arguments(application, tmp_path):
    from cdw.ui.parameters import ParameterDialog
    from cdw.ui.widgets import CdwButton

    open_window = contextmanager(window.__wrapped__)
    with open_window(application, tmp_path) as w:
        page = w.page(PageId.SQL)
        preset = w.service.save_preset(template(w.service))
        w.service.collect(preset.id, table_name="my_alias", parameters={"user": "PRIVATE_USER"})
        page.refresh_presets(preset.id)
        idle(application, w)
        page._open_table(page.table_tree.collected["memory.source.my_alias"])
        idle(application, w)
        page.session.toggle(True)
        page.session.save()
        assert "PRIVATE_USER" not in page.session.settings.value("workspace/state")
    with open_window(application, tmp_path) as w:
        page = w.page(PageId.SQL)
        assert not w.service.workspace_tables()
        pending = page.result_tabs.currentWidget()
        assert isinstance(pending, PendingTab)
        assert pending.record["preset"] == preset.id

        def configure(dialog):
            assert dialog.table.text() == "my_alias"
            assert not dialog.inputs.fields["user"].text()
            dialog.inputs.fields["user"].setText("other_user")

        modal(application, pending.findChild(CdwButton).click, ParameterDialog, configure)
        idle(application, w)
        assert page.result_tabs.count() == 1
        assert page.result_tabs.current_pane().snapshot.result.rows[0][0] == "other_user"


def _attach_sources(application, w, sources):
    w.controller.attach_database(sources[0].path)
    idle(application, w)
    page = w.page(PageId.SQL)
    from cdw.domain.sql_presets import SqlSource
    registry = w.service.sql_presets
    plan = registry.plan(SqlSource(t.display_name, path=t.storage_key, schema=t.schema_name, table_id=t.table_id)
                         for t in page.schema_tree.tables)
    page.tables.refresh(registry.run(plan).tables)
    return {t.display_name: t.name for t in page.table_tree.tables}


def _task_preview(application, w, action, table, rows):
    action.trigger()
    editor = w.page(PageId.TASKS).editor
    assert editor
    try:
        data = editor.data_editor
        wait_for(lambda: not data.preview_busy)
        assert [s.table for s in data.sources] == [table]
        assert list(data.preview.model().result.rows) == rows
    finally:
        editor.reject()
        w.show_page(PageId.SQL)


def test_executed_sql_and_current_draft_create_distinct_tasks(application, window, sources):
    p = window.page(PageId.SQL)
    tables = _attach_sources(application, window, sources)
    jobs = f"SELECT id, cpu FROM {tables['jobs']} WHERE cpu > 15 ORDER BY cpu"
    people = f"SELECT * FROM {tables['people']} ORDER BY id"
    a = query(application, window, jobs)
    b = query(application, window, people)
    p.result_tabs.setCurrentWidget(a)
    assert p.sql_editor.toPlainText() == jobs
    p.sql_editor.setPlainText(people)
    p.result_tabs.setCurrentWidget(b)
    p.result_tabs.setCurrentWidget(a)
    assert p.sql_editor.toPlainText() == people
    _task_preview(application, window, p.make_task, "jobs", [(1, 18), (2, 22)])
    _task_preview(application, window, p.create_task_action, "people", [(1, "kim"), (2, "lee")])
    p.sql_editor.setPlainText("SELECT * FROM")
    assert not p.create_task_action.isEnabled() and p.make_task.isEnabled()
    _task_preview(application, window, p.make_task, "jobs", [(1, 18), (2, 22)])


def test_catalog_open_after_query_keeps_own_task_source(application, window, sources):
    p = window.page(PageId.SQL)
    tables = _attach_sources(application, window, sources)
    jobs = f"SELECT * FROM {tables['jobs']}"
    a = query(application, window, jobs)
    p._open_table(p.table_tree.collected[tables["people"]])
    idle(application, window)
    assert not p.sql_editor.toPlainText()
    _task_preview(application, window, p.make_task, "people", [(1, "kim"), (2, "lee")])
    p.result_tabs.setCurrentWidget(a)
    assert p.sql_editor.toPlainText() == jobs


def test_session_reload_uses_result_query_and_preserves_separate_draft(application, tmp_path, sources):
    from cdw.ui.widgets import CdwButton
    open_window = contextmanager(window.__wrapped__)
    with open_window(application, tmp_path) as w:
        p = w.page(PageId.SQL)
        tables = _attach_sources(application, w, sources)
        jobs = f"SELECT id, cpu FROM {tables['jobs']} WHERE cpu > 15"
        people = f"SELECT * FROM {tables['people']}"
        a = query(application, w, jobs)
        a.proxy.sort(1, Qt.AscendingOrder)
        idle(application, w)
        query(application, w, people)
        p.result_tabs.setCurrentWidget(a)
        p.sql_editor.setPlainText("SELECT 123 AS draft")
        p.session.toggle(True)
    with open_window(application, tmp_path) as w:
        p = w.page(PageId.SQL)
        tabs = p.result_tabs
        assert p.sql_editor.toPlainText() == "SELECT 123 AS draft"
        pending = tabs.currentWidget()
        assert isinstance(pending, PendingTab)
        pending.findChild(CdwButton).click()
        idle(application, w)
        assert tabs.count() == 2 and tabs.currentIndex() == 0
        assert tabs.tabText(0) == "jobs_2"
        pane = tabs.current_pane()
        assert pane.snapshot.result.columns == ("id", "cpu")
        assert pane.proxy.index(0, 1).data() == "18"
        assert p.sql_editor.toPlainText() == "SELECT 123 AS draft"
        pane.proxy.clear_filters_and_sort()
        idle(application, w)
        _task_preview(application, w, p.make_task, "jobs", [(2, 22), (1, 18)])


def test_session_sheet_dependency_never_rebinds_by_name(application, tmp_path, sources):
    from cdw.ui.widgets import CdwButton
    from cdw.i18n import tr
    open_window = contextmanager(window.__wrapped__)
    with open_window(application, tmp_path) as w:
        p = w.page(PageId.SQL)
        tables = _attach_sources(application, w, sources)
        base = query(application, w, f"SELECT cpu FROM {tables['jobs']}")
        derived = query(application, w, "SELECT max(cpu) AS peak FROM jobs_2")
        assert derived.snapshot.sheet_inputs == (("jobs_2", base.sheet_key),)
        p.session.toggle(True)
    with open_window(application, tmp_path) as w:
        p = w.page(PageId.SQL)
        tabs = p.result_tabs
        pending = tabs.currentWidget()
        assert isinstance(pending, PendingTab)
        inputs = pending.record["inputs"]
        assert inputs[0][0] == "jobs_2" and isinstance(tabs.widget(0), PendingTab)
        p.results.close_result_tab(0)
        idle(application, w)
        query(application, w, "WITH jobs AS (SELECT 500 AS cpu) FROM jobs")
        assert tabs.tabBar().tabData(1) == "jobs_2"
        tabs.setCurrentWidget(pending)
        pending.findChild(CdwButton).click()
        idle(application, w)
        assert tabs.currentWidget() is pending
        assert tr("session.inputs") in w.log_dialog.log_view.toPlainText()


def test_unrelated_dml_never_replaces_select_or_other_sheet_draft(application, window, sources):
    p = window.page(PageId.SQL)
    tables = _attach_sources(application, window, sources)
    jobs_sql = f"SELECT * FROM {tables['jobs']}"
    jobs = query(application, window, jobs_sql)
    people = query(application, window, f"SELECT * FROM {tables['people']}")
    draft = "UPDATE jobs SET cpu=500 WHERE id=2"
    p.sql_editor.setPlainText(draft)
    p.run_query()
    idle(application, window)
    assert p.result_tabs.current_pane() is jobs and jobs.dirty
    assert jobs.snapshot.executed_sql == p.sql_editor.toPlainText() == jobs_sql
    p.undo_button.click()
    p.result_tabs.setCurrentWidget(people)
    assert p.sql_editor.toPlainText() == draft
    assert people.snapshot.executed_sql == f"SELECT * FROM {tables['people']}"


def test_pending_sql_preset_collection_keeps_alias_and_draft(application, tmp_path):
    from cdw.ui.sql_presets import BatchDialog
    from cdw.ui.widgets import CdwButton
    open_window = contextmanager(window.__wrapped__)
    with open_window(application, tmp_path) as w:
        page = w.page(PageId.SQL)
        preset = save(w.service, "SELECT 42 AS id", "original")
        page.refresh_presets(preset.id)
        idle(application, w)
        modal(application, page.collect_options_button.click, BatchDialog,
              lambda dialog: dialog.table.setText("alternate"))
        idle(application, w)
        assert page.result_tabs.current_pane().snapshot.title == "alternate"
        page.sql_editor.setPlainText("SELECT 77 AS draft")
        page.session.toggle(True)
    with open_window(application, tmp_path) as w:
        page = w.page(PageId.SQL)
        tabs = page.result_tabs
        pending = tabs.currentWidget()
        assert isinstance(pending, PendingTab)

        def collect(dialog):
            assert dialog.table.text() == "alternate"

        modal(application, pending.findChild(CdwButton).click, BatchDialog, collect)
        idle(application, w)
        assert tabs.count() == 1
        assert tabs.current_pane().snapshot.title == "alternate"
        assert tabs.current_pane().snapshot.result.rows[0][0] == 42
        assert page.sql_editor.toPlainText() == "SELECT 77 AS draft"
