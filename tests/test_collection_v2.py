"""Collection contracts exercised with real output, processes and persisted tables."""

import json
import os
import shutil
import sys
import threading
from dataclasses import replace
from datetime import date, datetime, time, timezone
from pathlib import Path
from uuid import uuid4

import polars as pl
import pytest

from cdw.application.service import ApplicationService
from cdw.config import build_config
from cdw.domain.contracts import (
    CdwError, CommandMode, CommandSpec, ErrorCode, ExecutionPolicy, OutputFormat,
    Preset, QueryPolicy, StorageMode, StorageTarget,
)
from cdw.domain.parsing import ColumnCountMode, DelimiterMode, ListSpec, ParseSpec
from cdw.domain.serialization import preset_from_dict, preset_to_dict
from cdw.domain.unit_rules import UnitRules
from cdw.domain.value_mappings import ValueMapping
from cdw.infrastructure.parsers import OutputParser
from cdw.infrastructure.runner import SubprocessRunner


def collection_preset(raw="name,count\nalpha,2\n", **changes):
    values = dict(
        id=str(uuid4()), name="Command collection", executable=sys.executable,
        arguments=("-c", f"import sys; sys.stdout.buffer.write({raw.encode('utf-8')!r})"),
        working_directory=None, environment=dict(os.environ), output_format=OutputFormat.CSV,
        encoding="utf-8", csv_delimiter=",", storage=StorageTarget(StorageMode.MEMORY, None),
        table_name="collected_data",
    )
    values.update(changes)
    return Preset(**values)


@pytest.mark.parametrize(("raw", "parsing", "delimiter", "columns", "rows"), [
    ('name,count\n"서울, 본사",2\n부산,3\n', ParseSpec(), ",", ("name", "count"), (("서울, 본사", 2), ("부산", 3))),
    ("alpha\t2\nbeta\t3\n", ParseSpec(has_header=False), "\t", ("column_1", "column_2"), (("alpha", 2), ("beta", 3))),
    ("host   cpu\n alpha\t  2\n beta 3\n", ParseSpec(delimiter_mode=DelimiterMode.WHITESPACE), ",", ("host", "cpu"), (("alpha", 2), ("beta", 3))),
    ("old,head\nalpha,2\n", ParseSpec(column_mode=ColumnCountMode.FIXED, column_count=2, column_names=("host", "count")), ",", ("host", "count"), (("alpha", 2),)),
    ("alpha,2\n", ParseSpec(has_header=False, column_mode=ColumnCountMode.FIXED, column_count=2), ",", ("column_1", "column_2"), (("alpha", 2),)),
    ('name,value\n"line\nbreak",2\n', ParseSpec(), ",", ("name", "value"), (("line\nbreak", 2),)),
])
def test_delimited_output_has_the_requested_shape(raw, parsing, delimiter, columns, rows):
    preset = collection_preset(raw, parsing=replace(parsing, default_rules=True), csv_delimiter=delimiter)
    frame = OutputParser().parse(raw.encode("utf-8"), preset)
    assert tuple(frame.columns) == columns
    assert tuple(frame.iter_rows()) == rows


def test_whitespace_header_keeps_the_rest_of_the_line_in_the_last_column():
    raw = "\r\n name   status   tags \r\n alpha ready\t  red  green blue  \r\n beta pending   yellow\n"
    policy = ParseSpec(delimiter_mode=DelimiterMode.WHITESPACE, default_rules=True)
    frame = OutputParser().parse(raw.encode(), collection_preset(raw, parsing=policy))
    assert frame.columns == ["name", "status", "tags"]
    assert frame.rows() == [("alpha", "ready", "red  green blue"), ("beta", "pending", "yellow")]
    policy = replace(policy, column_types={"tags": ListSpec(" ")})
    frame = OutputParser().parse(raw.encode(), collection_preset(raw, parsing=policy))
    assert frame["tags"].to_list() == [["red", "green", "blue"], ["yellow"]]


@pytest.mark.parametrize("raw, options", [
    ("name tags\nmissing\n", {}),
    ("name tags\nalpha a b\n", {"column_mode": ColumnCountMode.FIXED, "column_count": 2}),
    ("alpha a\nbeta a b\n", {"has_header": False}),
])
def test_whitespace_still_checks_missing_fields_and_strict_widths(raw, options):
    policy = ParseSpec(delimiter_mode=DelimiterMode.WHITESPACE, **options)
    with pytest.raises(CdwError) as failure:
        OutputParser().parse(raw.encode(), collection_preset(raw, parsing=policy))
    assert failure.value.code is ErrorCode.PARSE_FAILED


def test_string_policy_preserves_identifiers_and_date_text():
    raw = "id,amount,date\n0012,1.50,2026-11-17\n"
    preset = collection_preset(raw, parsing=ParseSpec())
    frame = OutputParser().parse(raw.encode(), preset)
    assert frame.dtypes == [pl.String, pl.String, pl.String]
    assert tuple(frame.iter_rows()) == (("0012", "1.50", "2026-11-17"),)


EXAMPLE_RULES = Path(__file__).resolve().parents[1] / "docs" / "units.example.json"


def parse_default(raw, **changes):
    preset = collection_preset(raw, parsing=ParseSpec(default_rules=True, **changes))
    return OutputParser().parse(raw.encode(), preset)


def test_default_numbers_dates_and_times_are_typed_only_for_complete_columns():
    raw = ("seq,price,code,day,clock,event,invalid,zone\n"
           "001,-1,2,2026-01-02,08:03,2026-04-05 15:04:03,2026-02-30,2026-01-02T10:00:00+09:00\n"
           "002,2.5e2,text,2026/02/10,12:31:29.500,2026-05-06T00:00:00,2026-01-01,2026-01-02T01:00:00Z\n")
    frame = parse_default(raw)
    assert frame.dtypes == [pl.Int64, pl.Float64, pl.String, pl.Date, pl.Time, pl.Datetime("us"),
                            pl.String, pl.Datetime("us", "UTC")]
    assert frame.row(0) == (1, -1., "2", date(2026, 1, 2), time(8, 3), datetime(2026, 4, 5, 15, 4, 3),
                            "2026-02-30", datetime(2026, 1, 2, 1, tzinfo=timezone.utc))
    assert frame.row(1)[1] == 250.0 and frame.row(1)[4] == time(12, 31, 29, 500000)


def test_named_month_timestamps_with_trailing_year():
    raw = "event\nDec 22 14:05:50 2026\nWed Dec  2 09:00:00 2026\n2026-01-01 12:30\n"
    for types in ({}, {"event": "datetime"}):
        values = parse_default(raw, column_types=types)["event"]
        assert values.dtype == pl.Datetime("us")
        assert values.to_list() == [datetime(2026, 12, 22, 14, 5, 50), datetime(2026, 12, 2, 9),
                                    datetime(2026, 1, 1, 12, 30)]
    for invalid in ("Dec 22 14:05:50", "Feb 30 14:05:50 2026", "Bad 22 14:05:50 2026"):
        assert parse_default(f"v\n{invalid}\n")["v"].dtype == pl.String


@pytest.mark.parametrize("manual", [False, True])
def test_bjobs_finish_estimates_and_memory(manual):
    raw = ("FINISH_TIME^MEM\n"
           "Dec 23 18:59:04 2026 L^1.5 Gbytes\n"
           "Dec  2 09:00:00 2026   E^256Mbytes\n"
           "Wed Dec 23 00:00:00 2026 X^8 Kbytes\n"
           "Dec 23 19:12:00 2026^2GB\n"
           "-^-\n")
    types = {"FINISH_TIME": "datetime", "MEM": "unit:data"} if manual else {}
    preset = collection_preset(raw, csv_delimiter="^", parsing=ParseSpec(default_rules=True, column_types=types))
    parser = OutputParser()
    frame, reports = parser.parse_with_units(raw, preset, parser.load_rules(preset))
    assert frame.dtypes == [pl.Datetime("us"), pl.Float64]
    assert frame.rows() == [
        (datetime(2026, 12, 23, 18, 59, 4), 1500000),
        (datetime(2026, 12, 2, 9), 256000),
        (datetime(2026, 12, 23), 8),
        (datetime(2026, 12, 23, 19, 12), 2000000),
        (None, 0),
    ]
    assert reports[-1].category == "data" and reports[-1].unit == "kb"


def test_finish_estimate_preserves_raw_text_and_rejects_bad_dates():
    missing = parse_default("finish_time\n-\nN/A\n")["finish_time"]
    assert missing.dtype == pl.Int64 and missing.to_list() == [0, None]
    assert parse_default("finish_time\n-\n-\n").rows() == [(0,), (0,)]
    assert parse_default("finish_time\n150\n-\n").rows() == [(150,), (0,)]
    assert parse_default("finish_time\n18:30\n-\n").rows() == [("18:30",), ("-",)]
    assert parse_default("finish_time\n2026-12-23\n-\n").rows() == [(date(2026, 12, 23),), (None,)]
    raw = "finish_time\nDec 23 18:59:04 2026 L\n-\n"
    assert parse_default(raw)["finish_time"].to_list() == [datetime(2026, 12, 23, 18, 59, 4), None]
    assert parse_default(raw, column_types={"finish_time": "string"})["finish_time"].to_list() == raw.splitlines()[1:]
    for invalid in ("Feb 30 18:59:04 2026 L", "Dec 23 18:59:04 2026 Q", "Dec 23 18:59:04 L"):
        assert parse_default(raw + invalid + "\n")["finish_time"].to_list() == raw.splitlines()[1:] + [invalid]


def test_mappings_override_numeric_date_and_text_defaults_without_chaining():
    raw = ('code,"Queue,Name",count,mem,FINISH_TIME\n'
           ' -, -, -, -, -\n'
           'RUN,-done,3,1Mbytes,Dec 23 18:59:04 2026 X\n'
           'x,x,NA,NA,NA\n')
    rules = (ValueMapping("-", None), ValueMapping("-", "0", "count"),
             ValueMapping("-", "RUN", "queue,name"), ValueMapping("RUN", "실행 중"),
             ValueMapping("NA", None), ValueMapping("NA", "-1", "MEM"))
    result = parse_default(raw, value_mappings=rules, column_types={"code": "string"})
    assert result.rows() == [(None, "RUN", 0, None, None),
                             ("실행 중", "-done", 3, 1000., datetime(2026, 12, 23, 18, 59, 4)),
                             ("x", "x", None, -1., None)]
    assert parse_default(raw, value_mappings=tuple(reversed(rules))).rows() == result.rows()
    # An explicit replacement for a dash owns the decision even for a valid finish estimate.
    dates = "finish_time\n-\nDec 23 18:59:04 2026 L\n"
    assert parse_default(dates, value_mappings=[ValueMapping("-", "0")]).rows() == [
        ("0",), ("Dec 23 18:59:04 2026 L",)]
    assert parse_default("v\n-\nN/A\n", value_mappings=[
        ValueMapping("-", "N/A"), ValueMapping("N/A", "unknown")]).rows() == [("N/A",), ("unknown",)]


def test_typed_replacements_apply_only_to_matching_columns_and_persist():
    mappings = (
        ValueMapping("?", "001", target_type="string"),
        ValueMapping("?", "0", "count", "integer"),
        ValueMapping("?", "2", "total", "float"),
        ValueMapping("?", "2026-12-23", "day", "date"),
        ValueMapping("?", "18:59:04", "clock", "time"),
        ValueMapping("?", "Dec 23 18:59:04 2026 L", "end", "datetime"),
        ValueMapping("?", "-1", "mem", "integer"),
    )
    raw = "id,count,total,day,clock,end,mem,other\n?,?,?,?,?,?,?,3\n012,1,2,2026-12-21,12:00,2026-12-21 12:00,2MB,4\n"
    preset = collection_preset(raw, parsing=ParseSpec(value_mappings=mappings))
    saved = preset_from_dict(json.loads(json.dumps(preset_to_dict(preset))))
    assert saved.parsing.value_mappings == mappings
    frame = OutputParser().parse(raw.encode(), saved)
    assert frame.dtypes == [pl.String, pl.Int64, pl.Float64, pl.Date, pl.Time, pl.Datetime, pl.Float64, pl.Int64]
    assert frame.row(0) == ("001", 0, 2., date(2026, 12, 23), time(18, 59, 4), datetime(2026, 12, 23, 18, 59, 4), -1., 3)
    assert frame.row(1)[0] == "012" and frame.row(1)[6] == 2000.


def test_mapping_type_conflicts_and_explicit_column_override():
    entries = [ValueMapping("x", "1", target_type="integer"), ValueMapping("y", "2", target_type="float")]
    raw = "v\nx\ny\n"
    assert parse_default(raw, value_mappings=entries).dtypes == [pl.Float64]
    assert parse_default("v\nx\n2.5\n", value_mappings=entries, null_on_mismatch=True).rows() == [(1.,), (2.5,)]
    assert parse_default(raw, value_mappings=entries, column_types={"v": "string"}).rows() == [("1",), ("2",)]
    entries.append(ValueMapping("z", "003", target_type="string"))
    assert parse_default(raw + "z\n", value_mappings=entries, null_on_mismatch=True).rows() == [("1",), ("2",), ("003",)]
    assert parse_default("v\nx\nunknown\n", value_mappings=entries, null_on_mismatch=True).rows() == [(1,), (None,)]
    assert parse_default("v\nx\nunknown\n", value_mappings=entries).rows() == [("1",), ("unknown",)]


def test_json_mappings_by_column_and_preset_precedence(tmp_path):
    data = json.loads(EXAMPLE_RULES.read_text(encoding="utf-8"))
    data["value_mappings"] = [{"source": "?", "target": 0},
                              {"source": "?", "target": -1, "column": "id"},
                              {"source": "?", "target": "wait", "column": "state"}]
    path = tmp_path / "units.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    policy = ParseSpec(unit_rules_path=str(path))
    raw = "id,state,mem,other\n?,?,?,?\n7,RUN,1MB,2\n"
    assert OutputParser().parse(raw.encode(), collection_preset(parsing=policy)).row(0) == (-1, "wait", 0, 0)
    policy = replace(policy, value_mappings=[ValueMapping("?", None), ValueMapping("?", "ok", "STATE")])
    preset = collection_preset(raw, parsing=policy)
    assert preset_from_dict(json.loads(json.dumps(preset_to_dict(preset)))) == preset
    assert OutputParser().parse(raw.encode(), preset).rows() == [(-1, "ok", None, None), (7, "RUN", 1000, 2)]


@pytest.mark.parametrize("entries", [
    None, {}, [1], [{"source": "x"}], [{"source": "x", "target": False}],
    [{"source": "x", "column": " ", "target": None}],
    [{"source": "x", "target": None, "col": "id"}],
    [{"source": "x", "target": "1", "target_type": "unknown"}],
    [{"source": "x", "target": "9223372036854775808", "target_type": "integer"}],
    [{"source": "x", "target": "1.5", "target_type": "integer"}],
    [{"source": "x", "target": "1e999", "target_type": "float"}],
    [{"source": "x", "target": "2026-02-30", "target_type": "date"}],
    [{"source": "x", "target": "2026-12-23", "target_type": "datetime"}],
    [{"source": "x", "target": None, "target_type": "time"}],
    [{"source": "x", "target": 0}, {"source": " x ", "target": None}],
    [{"source": "-", "target": 1, "column": "ID"}, {"source": "-", "target": 0, "column": "id"}],
])
def test_invalid_or_duplicate_value_mappings_are_rejected(entries):
    with pytest.raises(ValueError):
        ParseSpec(value_mappings=entries)
    with pytest.raises(ValueError):
        UnitRules({"value_mappings": entries, "data": [{"units": ["k"], "typical": True}]})


@pytest.mark.parametrize("manual", [False, True])
def test_multilingual_calendar_values_and_localized_clocks(manual):
    raw = ("day,event\n"
           "22 Dec 2026,Dec 22 14:05:50 2026\n"
           "2026년 12월 22일,2026년 12월 22일 오후 2시 5분 50초\n"
           "2026年12月22日,2026年12月22日 14时05分50秒\n"
           "22 בדצמבר 2026,22 בדצמבר 2026 14:05:50\n"
           "22 décembre 2026,2026-12-22T14:05:50\n"
           "22/12/2026,2026년 12월 22일 00:00:00\n"
           "N/A,NULL\n")
    types = {"day": "date", "event": "datetime"} if manual else {}
    frame = parse_default(raw, column_types=types)
    assert frame.dtypes == [pl.Date, pl.Datetime("us")]
    assert frame["day"].to_list() == [date(2026, 12, 22)] * 6 + [None]
    assert frame["event"].to_list() == [datetime(2026, 12, 22, 14, 5, 50)] * 5 + [datetime(2026, 12, 22), None]


def test_localized_dates_keep_timezone_and_mismatch_policy():
    raw = "v\n2026년 12월 22일 14:05:50 +0900\n2026-12-22T05:05:50Z\n"
    expected = datetime(2026, 12, 22, 5, 5, 50, tzinfo=timezone.utc)
    assert parse_default(raw)["v"].to_list() == [expected, expected]
    assert parse_default(raw + "22 Dec 2026 14:05:50\n")["v"].dtype == pl.String
    raw = "v\n22 Dec 2026\nmissing\n2026년 12월\n"
    assert parse_default(raw)["v"].dtype == pl.String
    result = parse_default(raw, column_types={"v": "date"}, null_on_mismatch=True)
    assert result["v"].to_list() == [date(2026, 12, 22), None, None]
    for text in ("2026-02-30", "Dec 2026", "2026/12", "24:00", "10 seconds ago", "server-2026"):
        assert parse_default(f"v\n{text}\n")["v"].dtype == pl.String


def test_temporal_cache_reuses_parses_across_columns_and_reads():
    from cdw.domain.temporal import parse_temporal

    parse_temporal.cache_clear()
    raw = "day1,day2\n" + "22 בדצמבר 2026,22 בדצמבר 2026\n" * 20
    for _ in range(2):
        assert parse_default(raw).dtypes == [pl.Date, pl.Date]
    info = parse_temporal.cache_info()
    assert info.misses == 1 and info.hits == 79 and info.maxsize is not None
    assert parse_default(raw, column_types={"day1": "string"}).dtypes == [pl.String, pl.Date]


@pytest.mark.parametrize("rules", [None, EXAMPLE_RULES])
def test_memory_byte_aliases_share_the_existing_decimal_scale(rules):
    raw = "size\n1Gbyte\n2.5 gBYTES\n3 Mbyte\n4MBYTES\n5 MB\n"
    policy = ParseSpec(default_rules=rules is None, unit_rules_path=str(rules) if rules else None)
    frame = OutputParser().parse(raw.encode(), collection_preset(raw, parsing=policy))
    assert frame["size"].to_list() == [1000000, 2500000, 3000, 4000, 5000]


@pytest.mark.parametrize("rules", [None, EXAMPLE_RULES])
def test_second_aliases_and_mixed_duration_units(rules):
    raw = "elapsed\n1 second\n2seconds\n3.5 second(s)\n4 SECONDS\n500ms\n1min\n2초\n"
    policy = ParseSpec(default_rules=rules is None, unit_rules_path=str(rules) if rules else None)
    preset = collection_preset(raw, parsing=policy)
    parser = OutputParser()
    frame, reports = parser.parse_with_units(raw, preset, parser.load_rules(preset))
    assert frame["elapsed"].to_list() == [1, 2, 3.5, 4, .5, 60, 2]
    assert reports[0].category == "time" and reports[0].unit == "s"


def test_threshold_counts_all_eligible_cells_and_respects_failure_policy():
    raw = "size\n" + "1MB\n" * 9 + "bad\nN/A\n-\n"
    assert parse_default(raw, null_on_mismatch=True)["size"].to_list() == [1000.] * 9 + [None, None, 0.]
    assert parse_default(raw)["size"].to_list() == raw.splitlines()[1:]
    assert parse_default(raw, min_match_ratio=.91, null_on_mismatch=True)["size"].dtype == pl.String
    assert parse_default("size\n1MB\n" + "bad\n" * 99, null_on_mismatch=True)["size"].dtype == pl.String
    assert parse_default(raw, min_match_ratio=1, null_on_mismatch=True,
                         column_types={"size": "unit:data"})["size"].dtype == pl.Float64


def test_builtin_categories_and_per_column_overrides():
    raw = ("tag,cpu,rate,frequency,weight,capacity,speed,power,energy,voltage,current,pressure,duration\n"
           "001,30%,8Mbps,2MHz,5g,500mL,36km/h,2kW,1kWh,50mV,7mA,3bar,1m\n")
    frame = parse_default(raw, column_types={"tag": "string", "weight": "unit:mass", "duration": "unit:time"})
    assert frame.row(0)[0] == "001"
    assert frame.row(0)[1:] == pytest.approx((30, 1, 2e6, .005, .5, 10, 2000, 1000, .05, .007, 3e5, 60))
    assert parse_default("n\n01\n02\n", column_types={"n": "float"}).dtypes == [pl.Float64]
    assert parse_default("n\n1\n2.1\n", column_types={"n": "integer"}, null_on_mismatch=True).rows() == [(1,), (None,)]


def test_threshold_and_override_validation():
    for invalid in (-.01, 1.01, True, "90%"):
        with pytest.raises(ValueError):
            ParseSpec(min_match_ratio=invalid)
        with pytest.raises(ValueError):
            UnitRules.from_json(json.dumps({"min_match_ratio": invalid, "x": [{"units":["m"], "typical": True}]}))
    with pytest.raises(ValueError):
        ParseSpec(column_types={"id": "not-a-type"})
    with pytest.raises(CdwError):
        parse_default("v\n2m\n", column_types={"v": "unit:invalid"})


def test_units_vote_per_column_and_preserve_plain_text():
    policy = ParseSpec(unit_rules_path=str(EXAMPLE_RULES))
    raw = ("id,space,elapsed,length,tie\n"
           "001,1m,1m,1m,1m\n"
           "002,10 MB,3s,2km,2m\n"
           "003,-1.5e2 Kbyte,500ms,25cm,.5m\n"
           "004,N/A,-,0,None\n")
    frame = OutputParser().parse(raw.encode(), collection_preset(parsing=policy))
    assert frame.rows() == [
        (1, 1000, 60, 1, 1000), (2, 10000, 3, 2000, 2000),
        (3, -150, .5, .25, 500), (4, None, 0, 0, None)]


@pytest.mark.parametrize("as_null", [False, True])
def test_units_mismatch_policy_and_case_sensitive_aliases(as_null, tmp_path):
    raw = "value\n2m\n1 kb\n1 KB\n10 kbyte\n3s\nN/A\n-\n"
    rules = json.loads(EXAMPLE_RULES.read_text(encoding="utf-8"))
    path = tmp_path / "units.json"
    path.write_text(json.dumps(dict(rules, min_match_ratio=0.6)), encoding="utf-8")
    policy = ParseSpec(unit_rules_path=str(path), null_on_mismatch=as_null)
    preset = collection_preset(raw, parsing=policy)
    assert preset_from_dict(preset_to_dict(preset)) == preset
    frame = OutputParser().parse(raw.encode(), preset)
    assert frame["value"].to_list() == ([2000, 1, 1, None, None, None, 0] if as_null else raw.splitlines()[1:])


def test_units_priority_beats_file_order_and_votes_count_repeated_cells(tmp_path):
    data = json.loads(EXAMPLE_RULES.read_text(encoding="utf-8"))
    data["time"]["priority"] = 100
    data["min_match_ratio"] = 0.6
    data["zero_values"].append("30s")
    path = tmp_path / "rules.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    raw = "tie,most,skip\n1m,1kb,1m\n2m,1kb,1kb\n3m,10s,30s\n"
    policy = ParseSpec(unit_rules_path=str(path), null_on_mismatch=True)
    frame = OutputParser().parse(raw.encode(), collection_preset(parsing=policy))
    assert frame.rows() == [(60, 1, 1000), (120, 1, 1), (180, None, 0)]


@pytest.mark.parametrize("document", [
    '{}', '{"data":[{"units":["k"]}]}',
    '{"data":[{"units":["k"],"typical":true},{"units":["b"],"typical":true}]}',
    '{"data":{"priority":"1","units":[]}}',
    '{"data":[{"units":["k"],"typical":true,"factor":0}]}',
    '{"data":[{"units":["k"],"typical":true},{"units":["k"],"factor":2}]}',
    '{"data":[{"units":["k"],"typical":true,"ignorecase":"true"}]}',
    '{"null_values":["-"],"zero_values":["-"],"data":[{"units":["k"],"typical":true}]}',
    '{"data":[],"data":[]}', 'not JSON',
])
def test_invalid_unit_definitions_are_rejected(document):
    with pytest.raises(ValueError):
        UnitRules.from_json(document)


def test_preview_votes_beyond_limit_and_recollection_replaces_units(tmp_path):
    service = ApplicationService(build_config(tmp_path))
    path = tmp_path / "units.json"
    path.write_bytes(EXAMPLE_RULES.read_bytes())
    policy = ParseSpec(unit_rules_path=str(path), null_on_mismatch=True)
    raw = "value\n" + "1m\n" * 500 + "2s\n"
    storage = StorageTarget(StorageMode.MEMORY, None)
    preset = collection_preset(raw, parsing=policy, storage=storage)
    try:
        preset = service.save_preset(preset)
        preview = service.preview(preset)
        assert len(preview.rows) == 500 and preview.total_rows == 501
        assert preview.units[0].category == "time" and preview.rows[0] == (60,)
        service.collect(preset.id)
        service.collect(preset.id)
        other = collection_preset("value\n2km\n", id=preset.id, storage=storage,
                                  parsing=policy)
        service.save_preset(replace(other, edit_token=preset.edit_token))
        assert service.collect(other.id).total_rows == 1
        path.write_text("{}", encoding="utf-8")
        with pytest.raises(CdwError) as err:
            service.collect(other.id)
        assert err.value.code == ErrorCode.INVALID_PRESET
        assert service.query(other.id, "SELECT count(*), max(value) FROM source.collected_data").rows == ((1, 2000),)
    finally:
        service.close()


@pytest.mark.parametrize("raw", ["name,count\nalpha\n", "name,count\nalpha,2,extra\n", "name,count\nalpha,2\nbeta\n"])
def test_ragged_rows_are_errors_instead_of_silent_truncation(raw):
    with pytest.raises(CdwError) as failure:
        OutputParser().parse(raw.encode(), collection_preset(raw))
    assert failure.value.code is ErrorCode.PARSE_FAILED
    assert failure.value.details


def test_fixed_count_validates_header_even_when_custom_names_replace_it():
    raw = "old,head,extra\nalpha,2\n"
    preset = collection_preset(raw, parsing=ParseSpec(column_mode=ColumnCountMode.FIXED,
                                                     column_count=2, column_names=("host", "count")))
    with pytest.raises(CdwError) as failure:
        OutputParser().parse(raw.encode(), preset)
    assert failure.value.code is ErrorCode.PARSE_FAILED


@pytest.mark.parametrize("raw", ["name,Name\na,b\n", "name,\na,b\n", 'name,value\n"unclosed,2\n'])
def test_ambiguous_headers_and_invalid_csv_are_rejected(raw):
    with pytest.raises(CdwError) as failure:
        OutputParser().parse(raw.encode(), collection_preset(raw))
    assert failure.value.code is ErrorCode.PARSE_FAILED


@pytest.mark.parametrize("raw", ["", " \n", "name,count\n"])
def test_empty_collection_is_not_a_destructive_empty_table(raw):
    with pytest.raises(CdwError) as failure:
        OutputParser().parse(raw.encode(), collection_preset(raw))
    assert failure.value.code is ErrorCode.EMPTY_OUTPUT


@pytest.mark.parametrize("values", [
    {"has_header": "yes"}, {"column_mode": "fixed"},
    {"column_mode": ColumnCountMode.FIXED, "column_count": 0},
    {"column_mode": ColumnCountMode.FIXED, "column_count": True},
    {"column_mode": ColumnCountMode.FIXED, "column_count": 2, "column_names": ("one",)},
    {"column_mode": ColumnCountMode.FIXED, "column_count": 2, "column_names": ("same", "SAME")},
    {"column_names": ("fixed-name-in-dynamic-mode",)},
])
def test_parsing_policy_rejects_inconsistent_public_inputs(values):
    with pytest.raises(ValueError):
        ParseSpec(**values)


def test_command_uses_exact_saved_environment_and_does_not_reintroduce_removed_keys(monkeypatch):
    monkeypatch.setenv("CDW_REMOVED_VARIABLE", "must not leak")
    program = "import json,os; print(json.dumps([os.environ.get('CDW_REMOVED_VARIABLE'), os.environ.get('CDW_SAVED_VARIABLE')]))"
    environment = {key: value for key, value in os.environ.items() if key != "CDW_REMOVED_VARIABLE"}
    environment["CDW_SAVED_VARIABLE"] = "saved value"
    command = CommandSpec(sys.executable, ("-c", program), None, environment, ExecutionPolicy(5, 4096), "utf-8")
    environment["CDW_SAVED_VARIABLE"] = "edited after registration"
    output = SubprocessRunner().run(command, threading.Event())
    assert json.loads(output.stdout) == [None, "saved value"]


def test_environment_snapshot_accepts_process_names_that_are_not_shell_identifiers():
    command = CommandSpec(sys.executable, (), None, {"BASH_FUNC_mytool%%": "() { echo hi; }"},
                          ExecutionPolicy(5, 4096), "utf-8")
    assert command.environment["BASH_FUNC_mytool%%"] == "() { echo hi; }"


@pytest.mark.parametrize("environment", [{"": "value"}, {"A=B": "value"}, {"NAME": "a\0b"}, {"A\0B": "value"}])
def test_process_environment_rejects_values_the_os_cannot_execute(environment):
    with pytest.raises(CdwError) as failure:
        CommandSpec(sys.executable, (), None, environment, ExecutionPolicy(5, 4096), "utf-8")
    assert failure.value.code is ErrorCode.INVALID_PRESET


def test_preview_can_return_nonzero_stdout_and_stderr_without_changing_collection_failure_semantics():
    command = collection_preset(arguments=("-c", "import sys; print('name,count'); sys.stderr.write('diagnostic'); sys.exit(9)")).command
    output = SubprocessRunner().run(command, threading.Event(), allow_nonzero=True)
    assert output.return_code == 9
    assert output.stdout.strip() == b"name,count"
    assert output.stderr == b"diagnostic"
    with pytest.raises(CdwError) as failure:
        SubprocessRunner().run(command, threading.Event())
    assert failure.value.code is ErrorCode.COMMAND_FAILED


@pytest.mark.skipif(os.name == "nt" or not shutil.which("bash"), reason="The explicit production shell is Linux Bash")
def test_explicit_shell_pipeline_uses_pipefail():
    command = CommandSpec(shutil.which("bash"), (), None, dict(os.environ), ExecutionPolicy(5, 4096), "utf-8",
                          mode=CommandMode.SHELL, script="false | cat")
    with pytest.raises(CdwError) as failure:
        SubprocessRunner().run(command, threading.Event())
    assert failure.value.code is ErrorCode.COMMAND_FAILED
    success = replace(command, script="printf 'host count\\nalpha 2\\n' | cat")
    assert SubprocessRunner().run(success, threading.Event()).stdout == b"host count\nalpha 2\n"


def test_document_round_trip_preserves_explicit_settings():
    preset = collection_preset(environment={"LANG": "C.UTF-8"},
                               parsing=ParseSpec(has_header=False, column_mode=ColumnCountMode.FIXED,
                                                 column_count=2, column_names=("host", "count"),
                                                 delimiter_mode=DelimiterMode.WHITESPACE))
    document = json.loads(json.dumps(preset_to_dict(preset)))
    assert document["version"] == 3
    assert preset_from_dict(document) == preset


def test_preview_and_collection_share_shape_without_preview_writes(tmp_path):
    config = replace(build_config(tmp_path), query_policy=QueryPolicy(1))
    service = ApplicationService(config)
    preset = collection_preset("host   count\nalpha 2\nbeta 3\n", parsing=ParseSpec(default_rules=True, delimiter_mode=DelimiterMode.WHITESPACE))
    try:
        preview = service.preview(preset)
        assert preview.parse_error == ""
        assert preview.columns == ("host", "count")
        assert preview.rows == (("alpha", 2),)
        assert preview.total_rows == 2
        assert service.list_presets() == []
        assert service.list_runs() == []
        assert service.workspace_tables() == []
        assert not config.default_database.exists()
        service.save_preset(preset)
        service.collect(preset.id)
        query = service.query(preset.id, f"SELECT * FROM {preset.qualified_table}")
        assert query.columns == preview.columns
        assert query.rows == preview.rows
        assert service.query(preset.id, f"SELECT COUNT(*) FROM {preset.qualified_table}").rows == ((2,),)
    finally:
        service.close()


def test_preview_returns_original_output_for_parse_failure_and_never_mutates_previous_table(tmp_path):
    service = ApplicationService(build_config(tmp_path))
    preset = collection_preset(parsing=ParseSpec(default_rules=True))
    try:
        service.save_preset(preset)
        service.collect(preset.id)
        before_runs = service.list_runs()
        invalid = replace(preset, arguments=collection_preset("name,count\nalpha,2,extra\n").arguments)
        preview = service.preview(invalid)
        assert preview.parse_error
        assert preview.stdout == "name,count\nalpha,2,extra\n"
        assert preview.rows == ()
        assert service.get_preset(preset.id) == preset
        assert service.list_runs() == before_runs
        assert service.query(preset.id, f"SELECT * FROM {preset.qualified_table}").rows == (("alpha", 2),)
    finally:
        service.close()
