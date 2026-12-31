"""SQL assistance uses metadata only, with no calls to a live query or preset."""
import threading

import duckdb
import pytest
from qtpy.QtCore import QRect, QSize, Qt
from qtpy.QtTest import QTest

from cdw.application.sql_assist import SqlCatalog
from cdw.ui.pages.base import PageId
from cdw.ui.design.icons import IconName
from test_result_workflow_ui import application, idle, window, query
from test_task_plans import wait_for


CATALOG = SqlCatalog({
    ("memory", "source", "jobs"): ("id", "job name", "status"),
    ("db_one", "main", "user list"): ("id", "username"),
    ("db_two", "main", "user list"): ("id", "group"),
})


def suggest(text, *, manual=False):
    return CATALOG.complete(text, len(text), manual=manual)[1]


def test_completion_for_aliases_qualified_names_comments_and_quotes():
    assert suggest("SELECT * FROM jo") == ["memory.source.jobs"]
    assert suggest("SELECT * FROM source.jo") == ["memory.source.jobs"]
    assert suggest("SELECT * FROM db_one.") == ['db_one.main."user list"']
    assert suggest("SELECT * FROM main.us") == ['db_one.main."user list"', 'db_two.main."user list"']
    sql = 'SELECT * FROM "db_one".main.us'
    assert CATALOG.complete(sql, len(sql)) == ('"db_one".main.us', ['db_one.main."user list"'])
    assert not suggest("SELECT * FROM source /* keep */ .jo")
    assert suggest("SELECT * FROM source.jobs WHERE us") == ["USING"]
    assert suggest("SELECT * FROM us") == ['db_one.main."user list"', 'db_two.main."user list"']
    assert suggest('SELECT * FROM db_one.main."user list" u WHERE u.') == ["id", "username"]
    assert suggest("SELECT * FROM source.jobs AS j WHERE j.") == ["id", '"job name"', "status"]
    assert suggest("SELECT * FROM source.jobs WHERE status = 'jo", manual=True) == []
    assert suggest("SELECT -- from jo", manual=True) == []
    assert suggest("SELECT /* jo", manual=True) == []
    assert suggest("sel") == ["SELECT"]
    assert "SELECT" in suggest("", manual=True)
    sql = "SELECT j. FROM source.jobs j"
    assert CATALOG.complete(sql, sql.index(".") + 1)[1] == ["id", '"job name"', "status"]


@pytest.mark.parametrize("sql, token", [
    ("SELECT '😃한글' AS 제목,\n잘못된열 FROM source.jobs", "잘못된열"),
    ("SELECT j.missing FROM source.jobs j", "j.missing"),
    ("SELECT * FROM missing", "missing"),
    ("SELEC * FROM source.jobs", "SELEC"),
    ("WITH a AS (SELECT id FROM source.jobs) SELECT status FROM a", "status"),
])
def test_diagnostics_follow_utf8_positions_and_cte_scope(sql, token):
    issue = CATALOG.diagnose(sql)
    assert issue and sql[issue.start:issue.end] == token


def test_diagnostics_only_bind_known_selects_and_skip_inconclusive_types(tmp_path):
    assert CATALOG.diagnose("WITH j AS (SELECT id FROM source.jobs) SELECT id FROM j") is None
    assert CATALOG.diagnose("SELECT sum(id) FROM source.jobs") is None
    assert CATALOG.diagnose("SELECT id FROM source.jobs j JOIN db_one.main.\"user list\" u ON j.id=u.id")
    assert CATALOG.diagnose("SELECT error('do not execute') FROM source.jobs") is None
    assert CATALOG.diagnose("SELECT * FROM read_csv('not-a-real-file')") is None
    path = tmp_path / "must-not-exist.csv"
    assert CATALOG.diagnose(f"COPY (SELECT 1) TO '{path.as_posix()}'") is None
    assert not path.exists()
    assert CATALOG.diagnose("DELETE FROM missing") is None
    assert CATALOG.diagnose("SELECT 1; DELETE FROM missing") is None
    assert CATALOG.diagnose("UPDATE jobs SET") is not None


def test_live_editor_completes_diagnoses_and_detaches_without_querying(application, window, tmp_path):
    page = window.page(PageId.SQL)
    path = tmp_path / "workspace.duckdb"
    with duckdb.connect(str(path)) as db:
        db.execute("CREATE TABLE jobs (id INTEGER, status VARCHAR)")
    window.controller.attach_database(path)
    idle(application, window)
    editor = page.sql_editor
    assert not editor.catalog.tables
    page.collect()
    idle(application, window)
    table = page.table_tree.tables[0].name
    editor.clear()
    editor.setFocus()
    popup = editor.completer.popup()
    QTest.keyClicks(editor, "sel")
    assert popup.isVisible() and popup.currentIndex().data() == "SELECT"
    QTest.keyClick(popup, Qt.Key_Tab)
    QTest.keyClicks(editor, " * FROM jo")
    QTest.keyClick(popup, Qt.Key_Return)
    assert editor.toPlainText() == f"SELECT * FROM {table}"
    QTest.keyClicks(editor, " AS j WHERE j.")
    assert popup.isVisible() and editor.completer.completionCount() == 2
    QTest.keyClick(popup, Qt.Key_Escape)
    QTest.keyClick(editor, Qt.Key_Space, Qt.ControlModifier)
    assert popup.isVisible()
    QTest.keyClick(popup, Qt.Key_Escape)
    editor.setPlainText(f"SELECT '😃',\nj.unknown FROM {table} AS j")
    wait_for(lambda: "unknown" in page.sql_panel.diagnostic.text())
    assert editor.extraSelections()[0].cursor.selectedText() == "j.unknown"
    editor.setPlainText(f"SELECT j.id FROM {table} AS j")
    assert not page.sql_panel.diagnostic.text() and not editor.extraSelections()
    window.controller.detach_database(str(path))
    idle(application, window)
    assert editor.catalog.tables and page.result_tabs.count() == 1
    assert editor.catalog.complete("SELECT * FROM jo", 16)[1]


def test_workspace_completion_distinguishes_sheet_and_original(application, window):
    from helpers import make_preset

    page = window.page(PageId.SQL)
    preset = window.service.save_preset(make_preset(window.service.config))
    page.refresh_presets(preset.id)
    idle(application, window)
    page.collect_button.click()
    idle(application, window)
    editor = page.sql_editor
    assert ("host_inventory",) not in editor.catalog.tables
    query(application, window, "SELECT hostname FROM memory.source.host_inventory")
    editor.clear()
    editor.setFocus()
    QTest.keyClicks(editor, "SELECT * FROM host_inv")
    application.processEvents()
    popup = editor.completer.popup()
    assert popup.isVisible() and not popup.grab().isNull()
    assert set(editor._suggestions.stringList()) == {"host_inventory_2", "memory.source.host_inventory"}
    assert popup.itemDelegate().kind("host_inventory_2") == ("sheet", IconName.TABLE)
    assert popup.itemDelegate().kind("memory.source.host_inventory") == ("source", IconName.DATABASE)
    QTest.keyClick(popup, Qt.Key_Escape)


@pytest.mark.parametrize("task", [False, True])
def test_compact_popup_for_both_sql_editors(application, window, task):
    from cdw.ui.task_editor import TaskEditor

    dialog = TaskEditor(window.service.tasks, theme=window.page(PageId.TASKS).theme) if task else None
    if dialog:
        dialog.show()
    editor = dialog.data_editor.sql if task else window.page(PageId.SQL).sql_editor
    editor.clear()
    editor.setFocus()
    application.processEvents()
    names = [f"jobs_by_project_and_submission_date_{i:03}" for i in range(25)]
    editor.set_catalog({(name,) if task else ("memory", "source", name): ("id",) for name in names})
    QTest.keyClicks(editor, "SELECT * FROM jo")
    application.processEvents()
    popup = editor.completer.popup()
    assert popup.isVisible() and popup.font().pointSizeF() < editor.font().pointSizeF()
    line = editor.cursorRect()
    line.moveTopLeft(editor.viewport().mapToGlobal(line.topLeft()))
    assert popup.geometry().top() > line.bottom() or popup.geometry().bottom() < line.top()
    assert popup.width() >= 400 and editor.completer.maxVisibleItems() >= 12
    assert popup.height() >= popup.sizeHintForRow(0) * 12
    assert not popup.grab().isNull()
    QTest.keyClick(popup, Qt.Key_Down)
    QTest.keyClick(popup, Qt.Key_Return)
    expected = names[1] if task else "memory.source." + names[1]
    assert editor.toPlainText() == "SELECT * FROM " + expected
    if dialog:
        dialog.reject()


@pytest.mark.parametrize("line_y,expected_y,expected_height", [
    (20, 60, 320), (540, 220, 320), (280, 320, 280), (290, 0, 290),
])
def test_completion_keeps_line_clear_on_small_and_offset_screens(line_y, expected_y, expected_height):
    from cdw.ui.query_assist import AssistedQueryEditor

    available = QRect(-800, 0, 800, 600)
    line = QRect(-100, line_y, 1, 40)
    popup = AssistedQueryEditor._popup_rect(line, available, QSize(420, 320))
    assert popup == QRect(-420, expected_y, 420, expected_height)
    assert available.contains(popup) and not popup.intersects(line)


def test_slow_diagnostic_cannot_replace_newer_draft(application, window, monkeypatch):
    page = window.page(PageId.SQL)
    started, release = threading.Event(), threading.Event()
    original = SqlCatalog.diagnose

    def blocked(self, sql):
        started.set()
        release.wait(3)
        return original(self, sql)

    monkeypatch.setattr(SqlCatalog, "diagnose", blocked)
    editor = page.sql_editor
    editor.setPlainText("SELECT missing FROM jobs")
    wait_for(started.is_set)
    editor.setPlainText("SELECT 1")
    release.set()
    wait_for(lambda: not editor._timer.isActive() and editor._worker is None)
    assert not page.sql_panel.diagnostic.text() and not editor.extraSelections()
    assert not page.result_tabs.count()
