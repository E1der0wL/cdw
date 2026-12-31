"""The SQL editor stages data edits. Only an explicit upload can write them."""
from threading import Event

import duckdb
import pytest

from cdw.application.service import ApplicationService
from cdw.config import build_config
from cdw.domain.contracts import CdwError, ErrorCode
from cdw.domain.schema import Column, TableSchema
from cdw.domain.sheets import Grid
from cdw.domain.workspace import EditorSheet
from cdw.infrastructure.editor_sql import parse_editor_sql
from cdw.ui.database_dialogs import SaveDatabaseDialog
from cdw.ui.pages.base import PageId
from cdw.ui.widgets import CdwMessageBox
from test_result_workflow_ui import application, idle, modal, query, window


@pytest.mark.parametrize("sql", [
    "CREATE TABLE x AS SELECT 1", "/* hey */ ALTER TABLE jobs ADD x INT", "DROP TABLE jobs",
    "TRUNCATE TABLE jobs", "-- comment\\nTRUNCATE jobs", "ATTACH 'new.db' AS data",
    "DETACH data", "COPY jobs TO 'out.csv'", "BEGIN", "COMMIT", "ROLLBACK", "INSTALL json",
    "PRAGMA version", "SHOW TABLES", "EXPLAIN ANALYZE DELETE FROM jobs", "CALL checkpoint()",
    "SELECT 1; DROP TABLE jobs", "UPDATE jobs SET id=1; DELETE FROM jobs", "DELETE FROM jobs RETURNING *",
    "INSERT INTO jobs VALUES (nextval('seq'))", "SELECT nextval('seq')", "MERGE INTO jobs USING src ON TRUE WHEN MATCHED THEN DELETE",
])
def test_editor_rejects_non_data_statements(sql):
    with pytest.raises(CdwError) as exc:
        parse_editor_sql(sql)
    assert exc.value.code == ErrorCode.INVALID_QUERY


@pytest.fixture
def db(tmp_path):
    service = ApplicationService(build_config(tmp_path))
    service.query_workspace(None, "select 1")
    connection = service._store._session.engine
    connection.execute("CREATE TABLE jobs AS SELECT i id, 'hello' status FROM range(4) t(i)")
    try:
        yield service, connection
    finally:
        service.close()


def opened(service, name):
    snapshot = service.run_editor_sql(None, 'SELECT * FROM "' + name.replace('"', '""') + '"')
    return (EditorSheet(name, snapshot, Grid.start(snapshot.result)),)


def test_editor_only_changes_named_open_grid_and_preserves_original(db):
    service, conn = db
    part = service.run_editor_sql(None, "SELECT * FROM jobs WHERE id=0")
    partial = (EditorSheet("filtered", part, Grid.start(part.result)),)
    with pytest.raises(CdwError):
        service.run_editor_sql(None, "DELETE FROM jobs", sheets=partial)
    taken = service.run_editor_sql(None, "DELETE FROM filtered", sheets=partial)
    assert taken.count == 1 and not len(taken.grid)
    first = service.run_editor_sql(None, "/* sql */ UPDATE jobs SET id=jobs.id+10 WHERE id>1;",
                                   sheets=opened(service, "jobs"))
    assert first.snapshot.id != part.id and first.count == 2
    assert first.grid[2:] == ((12, "hello"), (13, "hello"))
    active = (EditorSheet("jobs", first.snapshot, first.grid),)
    with pytest.raises(CdwError):
        service.run_editor_sql(None, "INSERT INTO jobs VALUES ('non number', 'a')", sheets=active)
    with pytest.raises(CdwError):
        service.run_editor_sql(None, "DELETE FROM jobs WHERE absent", sheets=active)
    result = service.run_editor_sql(None, "DELETE FROM jobs WHERE id>=10", sheets=active)
    assert result.count == 2 and len(result.grid) == 2
    assert conn.execute("SELECT id FROM jobs ORDER BY id").fetchall() == [(0,), (1,), (2,), (3,)]
    assert len(service.result_snapshot(first.snapshot.id).rows) == 4
    assert not conn.execute("SELECT * FROM duckdb_tables() WHERE starts_with(table_name, '_edit_')").fetchall()


def test_quoted_table_and_cte_with_comments(db):
    service, conn = db
    conn.execute('CREATE TABLE "작업 ""내역" AS FROM jobs')
    sql = """-- 설명
        WITH vals AS (SELECT '등록; 완료' AS note)
        UPDATE /* sheet */ "작업 ""내역" AS j SET status=v.note FROM vals v
        WHERE j.id=0; -- no second statement"""
    result = service.run_editor_sql(None, sql, sheets=opened(service, '작업 "내역'))
    assert result.grid[0] == (0, "등록; 완료")
    assert result.snapshot.result.rows[0] == (0, "hello")
    assert service.run_editor_sql(None, "WITH t AS (SELECT ';DELETE' x) SELECT x FROM t").result.rows[0] == (";DELETE",)


def test_failed_edit_disposes_new_snapshot_and_cancel_preserves_grid(db):
    service, conn = db
    snapshots = service._store._snapshots._snapshots
    sheets = opened(service, "jobs")
    before = set(snapshots)
    with pytest.raises(CdwError):
        service.run_editor_sql(None, "UPDATE jobs SET id='bad'", sheets=sheets)
    assert set(snapshots) == before
    stop = Event()
    stop.set()
    with pytest.raises(CdwError) as error:
        service.run_editor_sql(None, "DELETE FROM jobs", stop)
    assert error.value.code == ErrorCode.CANCELLED
    assert set(snapshots) == before
    assert conn.execute("SELECT count(*) FROM jobs").fetchone()[0] == 4


def test_editor_combines_sheet_edits_and_dml_then_uploads_once(application, window, tmp_path, monkeypatch):
    service = window.service
    path = tmp_path / "stage.duckdb"
    service.create_database(path)
    service.save_schema(path, TableSchema("items", (Column("id", "INTEGER"), Column("label", "VARCHAR"))))
    with duckdb.connect(str(path)) as conn:
        conn.execute("INSERT INTO items VALUES (1, 'before'), (2, 'discard')")
    service.attach_database(path)
    table = service.workspace_tables()[0].name
    page = window.page(PageId.SQL)
    pane = query(application, window, f"SELECT * FROM {table} ORDER BY id")
    model = pane.source_model
    pane.sheet_actions.change(lambda g: g.fill([0], [1], "manual"))

    def execute(sql):
        page.sql_editor.setPlainText(sql)
        page.run_query()
        idle(application, window)
        assert page.result_tabs.current_pane() is pane
        assert page.result_tabs.count() == 1

    execute("UPDATE items SET label=label || '!' WHERE id=1")
    assert model.grid[0] == (1, "manual!")
    execute("DELETE FROM items WHERE id=2")
    execute("INSERT INTO items VALUES (3, 'added')")
    assert model.grid[:] == ((1, "manual!"), (3, "added"))
    page.undo_button.click()
    assert model.grid[:] == ((1, "manual!"),)
    page.undo_button.click()
    assert model.grid[1] == (2, "discard")
    page.redo_button.click()
    page.redo_button.click()
    execute(f"DROP TABLE {table}")
    assert service.read_database(path, "main", "items", Event()).rows == ((1, "before"), (2, "discard"))

    def choose(dialog):
        from test_task_plans import wait_for
        wait_for(lambda: not dialog.destination.busy)
        assert dialog.same and dialog.changes

    monkeypatch.setattr(CdwMessageBox, "question", lambda *_: CdwMessageBox.Yes)
    modal(application, page.database_button.click, SaveDatabaseDialog, choose)
    idle(application, window)
    assert not pane.dirty
    assert service.read_database(path, "main", "items", Event()).rows == ((1, "manual!"), (3, "added"))

def test_cast_and_operators_are_not_mistaken_for_statements(db):
    service, conn = db
    assert service.run_editor_sql(None, "SELECT NULL::VARCHAR, 7 // 2, 2 ** 3").result.rows[0] == (None, 3, 8)
    changed = service.run_editor_sql(None, "UPDATE jobs SET status=id::VARCHAR WHERE id=1", sheets=opened(service, "jobs"))
    assert changed.grid[1] == (1, "1")


def test_large_edits_and_full_delete_stay_local(db):
    service, conn = db
    conn.execute("CREATE TABLE big AS SELECT i, i AS v FROM range(70000) t(i)")
    first = service.run_editor_sql(None, "UPDATE big SET v=i+1", sheets=opened(service, "big"))
    assert first.count == 70000 and first.grid[-1] == (69999, 70000)
    second = service.run_editor_sql(None, "DELETE FROM big", sheets=(EditorSheet("big", first.snapshot, first.grid),))
    assert second.count == 70000 and not len(second.grid)
    assert conn.execute("SELECT max(v) FROM big").fetchone() == (69999,)


def test_staged_list_values_survive_the_next_edit(db):
    service, conn = db
    conn.execute("CREATE TABLE nodes AS SELECT 1 AS id, ['old'] AS hosts")
    first = service.run_editor_sql(None, "UPDATE nodes SET hosts=['a', NULL, 'b']", sheets=opened(service, "nodes"))
    second = service.run_editor_sql(None, "UPDATE nodes SET id=2 WHERE len(hosts)=3",
                                    sheets=(EditorSheet("nodes", first.snapshot, first.grid),))
    assert second.grid[0] == (2, ["a", None, "b"])
    assert conn.execute("SELECT * FROM nodes").fetchone() == (1, ["old"])
