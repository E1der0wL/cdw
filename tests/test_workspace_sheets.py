"""Spreadsheet edits, snapshot isolation and file-backed transaction boundaries."""
import time

import duckdb
import pytest

from cdw.domain.contracts import CdwError
from cdw.domain.sheets import Grid, blank, copy_cells, parse_clipboard
from cdw.domain.workspace import QuerySnapshot
from cdw.infrastructure.duckdb_mutations import _target
from cdw.infrastructure.duckdb_queries import SnapshotStore
from cdw.infrastructure.duckdb_session import DuckDBSession, MEMORY_TARGET


@pytest.fixture()
def database():
    session = DuckDBSession()
    db = session.connection(MEMORY_TARGET)
    try:
        yield db, SnapshotStore(session)
    finally:
        session.close()


def test_tsv_round_trip_and_atomic_operations():
    source = 'id\tname\tdate\r\n1\t"a\tb"\t2024-02-28\r\n2\t"x\ny"\t2024-02-29\r\n'
    grid = Grid.start(blank()).paste(parse_clipboard(source), [0], [0], True)
    assert grid.result().columns == ("id", "name", "date")
    assert parse_clipboard(copy_cells(grid, range(2), range(3))) == parse_clipboard(source)[1:]
    expanded = grid.insert(2, 2).extend([0, 1], [2, 3], [0, 1, 2])
    assert expanded[3] == ("4", "x\ny", "2024-03-02")
    duplicate = expanded.insert(1, 2, [0, 1])
    assert duplicate[1] == expanded[0]
    assert duplicate.deduplicate(range(6), [0])[:] == expanded[:]
    assert grid.rename(0, "i").move(0, 2).drop([1])[0] == ("a\tb", "1")
    assert expanded.substitute([0], [1], "b", "q").cell(0, 1) == "a\tq"
    assert expanded.paste([["z"]], [1, 3], [1, 2])[3] == ("4", "z", "z")
    with pytest.raises(CdwError):
        grid.rename(0, "NAME")
    with pytest.raises(CdwError):
        grid.paste([["x"], ["y"]], range(3), [0])
    assert grid[0] == ("1", "a\tb", "2024-02-28")


def test_large_grid_reuses_untouched_blocks():
    grid = Grid.start(blank()).insert(1, 99999).add(1, "B")
    filled = grid.fill(range(100000), [0], "value")
    edited = filled.fill([1], [0], "next")
    assert edited.order is filled.order and edited.base is grid.base
    assert edited.fields[0].pages[100] is filled.fields[0].pages[100]
    assert edited.fields[1] is grid.fields[1]
    assert filled.cell(1, 0) == "value"
    assert edited.cell(1, 0) == "next"


def test_calculation_conversion_and_snapshot_replacement(database):
    db, store = database
    grid = Grid.start(blank()).paste([["1", "2"], ["3", "4"]], [0], [0])
    grid = store.transform_sheet(grid, name="A", dtype="INTEGER", col=0)
    computed = store.transform_sheet(grid, name="C", dtype="DOUBLE", expression="round([A]*B + 0.25, 1)")
    assert computed[1] == (3, "4", 12.3)
    with pytest.raises(CdwError):
        store.transform_sheet(grid, name="D", dtype="DOUBLE", expression="read_csv('file')")
    with pytest.raises(CdwError):
        store.transform_sheet(grid, name="B", dtype="DATE", col=1)
    snap = store.save_grid(QuerySnapshot("sheet", "test", grid.result(), "", sheet=True), computed)
    assert store.result_snapshot(snap.id, [1]).rows == ((3, "4", 12.3),)
    with pytest.raises(CdwError):
        store.save_grid(snap, Grid.start(snap.result).fill([0], [0], "bad"))
    assert store.result_snapshot(snap.id).rows == snap.result.rows
    store.save_grid(snap, Grid.start(snap.result).delete([0]))
    assert store.result_snapshot(snap.id).rows == ((3, "4", 12.3),)
    store.release_result(snap.id)


def test_file_batch_save_stale_and_rollback(database, tmp_path):
    db, store = database
    path = str(tmp_path/"file.duckdb").replace("'", "''")
    db.execute(f"ATTACH '{path}' AS linked")
    db.execute("CREATE TABLE linked.main.events (id INTEGER PRIMARY KEY, note VARCHAR)")
    db.execute("INSERT INTO linked.main.events VALUES (1,'a'),(2,'b'),(3,'c')")
    target = _target(db, ("linked", "main", "events"))
    snap = store.create(db.sql("FROM linked.main.events ORDER BY id"), "e", time.monotonic(), None, target)
    grid = Grid.start(snap.result).delete([0]).insert(1).paste([["4", "d"]], [1], [0])
    grid = grid.fill([0], [1], "updated")
    with pytest.raises(CdwError):
        store.save_grid(snap, grid.fill([1], [0], "3"))
    assert db.execute("FROM linked.main.events ORDER BY id").fetchall() == list(snap.result.rows)
    saved = store.save_grid(snap, grid)
    assert saved.result.rows == ((2, "updated"), (4, "d"), (3, "c"))
    assert store.result_snapshot(snap.id).rows == saved.result.rows
    db.execute("UPDATE linked.main.events SET note='other' WHERE id=4")
    with pytest.raises(CdwError):
        store.save_grid(saved, Grid.start(saved.result).delete([0, 1]))
    assert db.execute("SELECT count(*) FROM linked.main.events").fetchone() == (3,)
    db.execute("DETACH linked")
    with duckdb.connect(path) as conn:
        assert conn.execute("FROM events ORDER BY id").fetchall() == [(2, "updated"), (3, "c"), (4, "other")]


def test_ambiguous_batch_cannot_delete_more_than_selected(database):
    db, store = database
    db.execute("CREATE TABLE duplicates AS SELECT 1 AS n FROM range(2)")
    snapshot = store.create(db.sql("FROM duplicates"), "d", time.monotonic(), None, _target(db, ("duplicates",)))
    with pytest.raises(CdwError):
        store.save_grid(snapshot, Grid.start(snapshot.result).delete([0]))
    assert db.execute("FROM duplicates").fetchall() == [(1,), (1,)]


@pytest.mark.parametrize("dtype,good,bad", [
    ("TINYINT", "-128", "-129"), ("UINTEGER", "1", "-1"),
    ("INTEGER", "42", "42.7"), ("DECIMAL(5,2)", "123.40", "123.456"),
    ("DECIMAL(5,2)", "0.01", "1234"), ("FLOAT", "1.25", "1e40"),
    ("DOUBLE", "1.25e4", "NaN"), ("BOOLEAN", "false", "word"),
    ("DATE", "2024-02-29", "2026-02-29"), ("TIME", "23:59:59", "24:00:00"),
    ("TIMESTAMP", "2026-12-24 13:22:12", "2026-12-24 13:72:12"),
    ("TIMESTAMP_MS", "2026-12-24 13:22:12.123", "2026-12-24 13:22:12.1234"),
])
def test_workspace_type_change_and_entry_validate_before_apply(database, dtype, good, bad):
    _, store = database
    grid = Grid.start(blank()).paste([[good], [bad]], [0], [0])
    with pytest.raises(CdwError) as error:
        store.transform_sheet(grid, name="A", dtype=dtype, col=0)
    assert "2" in error.value.details and dtype in error.value.details
    assert grid[1] == (bad,)
    typed = store.transform_sheet(grid.delete([1]), name="A", dtype=dtype, col=0)
    with pytest.raises(CdwError):
        typed.fill([0], [0], bad)
    assert typed.fill([0], [0], None)[0] == (None,)
    identifier = store.stage_grid(typed)
    try:
        assert store.result_snapshot(identifier).rows[0][0] == typed[0][0]
    finally:
        store.release_result(identifier)
