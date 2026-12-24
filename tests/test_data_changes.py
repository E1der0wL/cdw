"""Archive keys, guarded SQL changes and transactional result edits."""

from dataclasses import replace
from uuid import uuid4

import duckdb
import polars as pl
import pytest

from cdw.config import build_config
from cdw.domain.contracts import CdwError, DuplicatePolicy, KeyMatch, KeyPolicy, WriteMode
from cdw.domain.parsing import ColumnUnit
from cdw.domain.serialization import preset_from_dict, preset_to_dict
from cdw.infrastructure.duckdb_store import DuckDBStore
from helpers import make_preset


@pytest.fixture(params=[True, False], ids=["memory", "file"])
def store(request, tmp_path):
    preset = make_preset(build_config(tmp_path), memory=request.param)
    db = DuckDBStore()
    try:
        yield db, preset
    finally:
        db.close()


def write(db, preset, *rows):
    frame = pl.DataFrame(rows, schema={"a": pl.Int64, "b": pl.Int64, "v": pl.String}, orient="row")
    return db.write(preset, frame, uuid4().hex)


def query(db, preset, sql="SELECT * FROM source.host_inventory ORDER BY a, b"):
    return db.query_workspace(preset.storage, sql, [preset])


def test_legacy_preset_write_options_are_ignored(tmp_path):
    preset = make_preset(build_config(tmp_path), memory=True)
    doc = preset_to_dict(preset)
    obsolete = dict(write_mode="append", unique_columns=["user, name", "b"],
                    key_match="any", duplicate_policy="ignore")
    assert not doc.keys() & obsolete.keys()
    assert preset_from_dict(doc) == preset_from_dict(doc | obsolete) == preset


@pytest.fixture
def archive(store, tmp_path):
    db, preset = store
    path = tmp_path / "archive.duckdb"

    def save(policy, *rows, mode=WriteMode.APPEND):
        write(db, preset, *rows)
        snap = query(db, preset, "SELECT * FROM source.host_inventory")
        try:
            db.save_database(snap.id, path, "sample", mode, None, (), policy)
        finally:
            db.release_result(snap.id)

    def read():
        return tuple(sorted(db.read_database(path, "main", "sample", None).rows))

    return save, read


def test_combined_key_overwrite_ignore_and_error(archive):
    save, read = archive
    policy = KeyPolicy(("a", "b"), KeyMatch.ALL, DuplicatePolicy.UPDATE)
    save(policy, (1, 1, "a"), (1, 1, "b"), (1, 2, "c"), mode=WriteMode.REPLACE)
    ignore = replace(policy, duplicate_policy=DuplicatePolicy.IGNORE)
    save(ignore, (1, 1, "x"), (2, 2, "d"), (2, 2, "e"))
    save(policy, (1, 2, "f"), (1, 2, "g"))
    expected = ((1, 1, "b"), (1, 2, "g"), (2, 2, "d"))
    assert read() == expected
    with pytest.raises(CdwError):
        save(replace(policy, duplicate_policy=DuplicatePolicy.ERROR), (4, 4, "z"), (1, 1, "x"))
    with pytest.raises(CdwError):
        save(replace(policy, key_match=KeyMatch.ANY), (7, 8, "bad"))
    with pytest.raises(CdwError):
        save(policy, (None, 1, "bad"), mode=WriteMode.REPLACE)
    with pytest.raises(CdwError):
        save(replace(policy, unique_columns=("missing",)), (1, 1, "bad"))
    assert read() == expected
    save(policy, (3, 3, "fresh"), mode=WriteMode.REPLACE)
    save(KeyPolicy(), (3, 3, "again"))
    assert read() == ((3, 3, "again"), (3, 3, "fresh"))


def test_independent_keys_release_and_ambiguous_update(archive):
    save, read = archive
    policy = KeyPolicy(("a", "b"), KeyMatch.ANY, DuplicatePolicy.UPDATE)
    save(policy, (1, 1, "a"), (2, 2, "b"))
    with pytest.raises(CdwError):
        save(policy, (4, 4, "new"), (1, 2, "ambiguous"))
    assert read() == ((1, 1, "a"), (2, 2, "b"))
    save(policy, (1, 3, "c"), (3, 1, "d"), (5, 3, "e"))
    ignored = replace(policy, duplicate_policy=DuplicatePolicy.IGNORE)
    save(ignored, (2, 4, "x"), (4, 3, "y"), (4, 4, "z"), (6, 4, "q"))
    assert read() == ((2, 2, "b"), (3, 1, "d"), (4, 4, "z"), (5, 3, "e"))


def test_save_checks_original_values_and_rolls_back_both_tables(store):
    db, preset = store
    write(db, preset, (1, 1, "a"), (2, 2, None))
    snap = query(db, preset)
    assert snap.editable_table
    assert db.save_edits(snap.id, [(0, 2, None), (1, 2, "b"), (1, 0, "3")]) == {
        0: (1, 1, None), 1: (3, 2, "b")}
    before = db.result_snapshot(snap.id)
    assert before.rows == query(db, preset).result.rows
    for bad in ("bad number", "9223372036854775808"):
        with pytest.raises(CdwError):
            db.save_edits(snap.id, [(0, 2, "x"), (1, 0, bad)])
        assert db.result_snapshot(snap.id) == before
        assert query(db, preset).result.rows == before.rows
    assert db.execute_change(preset.storage, "UPDATE source.host_inventory SET v='new' WHERE a=3", [preset]) == 1
    with pytest.raises(CdwError):
        db.save_edits(snap.id, [(0, 2, "x"), (1, 2, "y")])
    assert db.result_snapshot(snap.id) == before
    assert query(db, preset).result.rows == ((1, 1, None), (3, 2, "new"))


def test_mutations_and_read_only_results(store):
    db, preset = store
    write(db, preset, (1, 1, "a"), (1, 2, "a"))
    snap = query(db, preset, "SELECT v FROM source.host_inventory")
    with pytest.raises(CdwError):
        db.save_edits(snap.id, [(0, 0, "ambiguous")])
    for sql in ("SELECT DISTINCT a FROM source.host_inventory", "SELECT a+1 FROM source.host_inventory",
                "SELECT * FROM source.host_inventory x JOIN source.host_inventory y USING (a)"):
        assert not query(db, preset, sql).editable_table

    def change(sql):
        return db.execute_change(preset.storage, sql, [preset])

    for sql in ("DELETE FROM source.host_inventory RETURNING a AS Count",
                "DROP TABLE cdw_internal.commits", "DROP TABLE source.host_inventory CASCADE",
                "DELETE FROM source.host_inventory; SELECT 1", "UPDATE source.host_inventory SET a='invalid'",
                "INSERT INTO source.host_inventory VALUES (1, 1, 'bad', 0)"):
        with pytest.raises(CdwError):
            change(sql)
    assert query(db, preset).result.rows == ((1, 1, "a"), (1, 2, "a"))
    assert change("INSERT INTO source.host_inventory VALUES(3, 4, 'added')") == 1
    assert change("DELETE FROM source.host_inventory WHERE a=3") == 1
    old = query(db, preset)
    assert change("DROP TABLE source.host_inventory;") is None
    assert not db.workspace_tables([preset])
    write(db, preset, (1, 1, "a"))
    with pytest.raises(CdwError):
        db.save_edits(old.id, [(0, 2, "stale")])


def test_missing_file_cannot_redirect_writes_to_memory(tmp_path):
    config = build_config(tmp_path)
    memory = make_preset(config, memory=True)
    missing = make_preset(config)
    db = DuckDBStore()
    try:
        write(db, memory, (1, 1, "old"))
        presets = [memory, missing]
        sql = "SELECT * FROM source.host_inventory"
        assert not db.query_workspace(missing.storage, sql, presets).editable_table
        with pytest.raises(CdwError):
            db.execute_change(missing.storage, "DELETE FROM source.host_inventory", presets)
        assert query(db, memory).result.rows == ((1, 1, "old"),)
        assert db.execute_change(missing.storage, "DELETE FROM memory.source.host_inventory", presets) == 1
    finally:
        db.close()


def test_linked_files_remain_distinct_and_do_not_initialize_source_schemas(tmp_path):
    db = DuckDBStore()
    paths = [tmp_path / name / "jobs.duckdb" for name in ("one", "two")]
    try:
        with pytest.raises(CdwError):
            db.attach_database(paths[0], None)
        assert not paths[0].exists()
        for i, path in enumerate(paths):
            path.parent.mkdir()
            with duckdb.connect(str(path)) as conn:
                conn.execute('CREATE TABLE "job list" AS SELECT ? AS id', [i])
            with pytest.raises(CdwError):
                db.attach_database(path, path)
            db.attach_database(path, None)
            assert db.database_tables(path) == [("main", "job list")]
            assert db.read_database(path, "main", "job list", None).rows == ((i,),)
        tables = {t.storage_key: t.name for t in db.workspace_tables([])}
        first, second = [tables[str(p.resolve())] for p in paths]
        assert first != second
        joined = db.query_workspace(None, f"SELECT a.id, b.id AS other FROM {first} a CROSS JOIN {second} b", [])
        assert joined.result.rows == ((0, 1),) and not joined.editable_table
        db.detach_database(paths[0])
        assert [t.name for t in db.workspace_tables([])] == [second]
        with duckdb.connect(str(paths[0])) as conn:
            assert not conn.execute("SELECT schema_name FROM duckdb_schemas() WHERE schema_name IN "
                                    "('source', 'cdw_internal', 'cdw_results')").fetchall()
        db.execute_change(None, f"DROP TABLE {second}", [])
        db.detach_database(paths[1])
        assert not db.workspace_tables([])
    finally:
        db.close()


def test_replacement_refreshes_unit_metadata(store):
    db, preset = store
    frame = pl.DataFrame({"a": [1], "b": [2], "v": [3.25]})
    units = (ColumnUnit("v", "data", "kb", 0, True),)
    sql = "SELECT comment FROM duckdb_columns() WHERE database_name=current_database() AND table_name='host_inventory' AND column_name='v'"
    assert db.write(preset, frame, uuid4().hex, units) == (1, 1)
    assert "kb" in query(db, preset, sql).result.rows[0][0]
    assert db.write(preset, frame, uuid4().hex) == (1, 1)
    assert query(db, preset, sql).result.rows == ((None,),)
