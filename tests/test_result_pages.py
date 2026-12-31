"""Large interactive results preserve indexing and immutable snapshot semantics."""
from datetime import date, datetime
from decimal import Decimal
import threading
import time
from uuid import uuid4

import duckdb
import polars as pl
import pytest

from cdw.config import build_config
from cdw.domain.contracts import CdwError, ErrorCode
from cdw.domain.sheets import Grid
from cdw.infrastructure.duckdb_queries import fetch_result
from cdw.infrastructure.duckdb_store import DuckDBStore
from cdw.infrastructure.plan_references import rename_relation
from cdw.infrastructure.result_pages import PagedRows
from helpers import make_preset


def test_column_pages_survive_connection_close_and_cache_only_read_values():
    with duckdb.connect() as db:
        cursor = db.execute("""
            SELECT i, CASE WHEN i>0 THEN '행' || i END, '2026-12-23'::DATE,
                   '2026-12-23 18:59:04'::TIMESTAMP, 1.23::DECIMAL(5,2)
            FROM range(100001) t(i)
        """)
        result = fetch_result(cursor, time.monotonic(), None, paged=True)
    rows = result.rows
    assert isinstance(rows, PagedRows) and len(rows) == 100001
    assert not rows._read.cache_info().currsize
    assert result.cell(0, 1) is None and result.cell(1, 1) == "행1"
    assert rows._read.cache_info().currsize == 1
    assert rows[-1] == (100000, "행100000", date(2026, 12, 23), datetime(2026, 12, 23, 18, 59, 4), Decimal("1.23"))
    assert rows[255:258] == (rows[255], rows[256], rows[257])
    assert rows[16385:16382:-1] == (rows[16385], rows[16384], rows[16383])
    for i in range(0, len(rows), rows.PAGE):
        assert result.cell(i, 0) == i
    assert rows._read.cache_info().currsize <= rows.CACHE_COLUMNS
    with pytest.raises(IndexError):
        _ = rows[len(rows)]


def test_large_edit_preserves_old_tab_without_decoding_all_rows(tmp_path):
    db = DuckDBStore()
    try:
        preset = make_preset(build_config(tmp_path), memory=True)
        db.write(preset, pl.DataFrame({"n": range(40000)}), uuid4().hex)
        snap = db.query_workspace(preset.storage, "SELECT * FROM source.host_inventory ORDER BY n", [preset])
        grid = Grid.start(snap.result).write([39999], [0], [["123"]])
        saved = db.save_grid(snap, grid)
        assert isinstance(saved.result.rows, PagedRows)
        assert saved.result.rows._table is snap.result.rows._table
        assert snap.result.rows[-1] == (39999,) and saved.result.rows[-1] == (123,)
        assert db.result_snapshot(snap.id, (39999, 0)).rows == ((123,), (0,))
        assert saved.result.rows[-2:] == ((39998,), (123,))
        db.release_result(snap.id)
    finally:
        db.close()


def test_cancelled_result_and_native_values():
    with duckdb.connect() as db:
        cancel = threading.Event()
        cancel.set()
        with pytest.raises(CdwError) as error:
            fetch_result(db.execute("FROM range(50000)"), time.monotonic(), cancel, paged=True)
        assert error.value.code == ErrorCode.CANCELLED
        result = fetch_result(db.execute("SELECT [1, 2], 1::HUGEINT"), time.monotonic(), None, paged=True)
        assert result.rows == (([1, 2], 1),)


def test_rename_respects_qualified_tables_ctes_comments_and_utf8():
    sql = """SELECT '행' FROM "옛 이름" a JOIN main."옛 이름" b USING (id) -- 옛 이름"""
    assert rename_relation(sql, "옛 이름", 'new"table') == sql.replace('FROM "옛 이름"', 'FROM "new""table"')
    query = "WITH jobs AS (SELECT 1) SELECT * FROM jobs"
    assert rename_relation(query, "jobs", "new") == query
    with pytest.raises(ValueError):
        rename_relation("WITH new AS (SELECT 1) SELECT * FROM jobs", "jobs", "new")


def test_out_of_range_dates_keep_native_duckdb_values():
    sql = """SELECT '12000-01-01'::DATE, '-infinity'::DATE,
                    '0001-01-01 (BC)'::TIMESTAMP, 'infinity'::TIMESTAMP"""
    with duckdb.connect() as db:
        expected = db.execute(sql).fetchone()
        assert fetch_result(db.execute(sql), time.monotonic(), None, paged=True).rows == (expected,)


def test_time_pages_preserve_end_of_day_and_fractional_seconds():
    sql = """SELECT i, t, [t, NULL, TIME '00:00:00'] AS times FROM (
                 SELECT i, CASE WHEN i % 7 = 0 THEN TIME '24:00:00'
                                WHEN i % 7 = 1 THEN NULL ELSE TIME '12:34:56.123456' END AS t
                 FROM range(1025) r(i))"""
    with duckdb.connect() as db:
        expected = db.execute(sql).fetchall()
        result = fetch_result(db.execute(sql), time.monotonic(), None, paged=True)
    assert isinstance(result.rows, PagedRows)
    assert result.rows[0] == expected[0] and result.rows[0][1] == "24:00:00"
    assert result.rows.cell(257, 1) == expected[257][1]
    assert list(result.rows) == expected


def test_raw_preview_shares_arrow_input(tmp_path):
    from cdw.domain.plans import PlanSource, TaskPlan
    from cdw.infrastructure.plan_engine import PlanEngine
    with duckdb.connect() as db:
        table = db.execute("SELECT i AS id FROM range(50000) t(i)").fetch_arrow_table()
    engine = PlanEngine(None, build_config(tmp_path), runner=None, parser=None)
    plan = TaskPlan((PlanSource("jobs", preset_id="jobs"),))
    result, *_ = engine.evaluate(plan, {"jobs": table}, threading.Event(), preview=True)
    assert result.rows._table is table and result.rows[-1] == (49999,)


def test_native_integer_view_matches_typed_filtering_and_stable_sort():
    from cdw.domain.filtering import ColumnFilter, FilterOperator as Op, compile_filter

    with duckdb.connect() as db:
        data = fetch_result(db.execute("""
            SELECT nullif(i % 13, 7)::TINYINT, nullif(i % 3, 1), (i % 5)::UBIGINT
            FROM range(20000) t(i)
        """), time.monotonic(), None, paged=True)
    rows = data.rows
    for spec in (ColumnFilter(Op.BETWEEN, "1", "8"), ColumnFilter(Op.IS_NULL),
                 ColumnFilter(Op.NOT_NULL), ColumnFilter(Op.NOT_EQUAL, "4"), ColumnFilter(Op.EQUAL, "33")):
        filters = {0: spec, 2: ColumnFilter(Op.GREATER_EQUAL, "2")}
        predicates = {i: compile_filter(data.kinds[i], s) for i, s in filters.items()}
        expected = [i for i in range(len(rows)) if all(p(rows.cell(i, j)) for j, p in predicates.items())]
        assert rows.view_indices(filters, {}) == expected
        expected.sort(key=lambda i: (rows.cell(i, 1) is None, -(rows.cell(i, 1) or 0), rows.cell(i, 2)))
        assert rows.view_indices(filters, {1: False, 2: True}) == expected
    for text in ("1.5", "256", "1e5000"):
        assert rows.view_indices({0: ColumnFilter(Op.GREATER, text)}, {}) is None
    assert rows.updated({0: (1, 1, 1)}).view_indices({}, {0: True}) is None
