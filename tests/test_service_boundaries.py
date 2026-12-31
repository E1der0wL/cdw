"""Cross-layer and query-count regression tests with isolated application data."""

import ast
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
import threading
import sys
from concurrent.futures import ThreadPoolExecutor

import polars as pl
import pytest

from cdw.application.service import ApplicationService
from cdw.config import build_config
from cdw.domain.contracts import CdwError, CommandOutput, ErrorCode, ExecutionPolicy, OutputFormat, RunState
from cdw.domain.parsing import ParseSpec
from cdw.infrastructure.metadata_database import MetadataDatabase
from cdw.infrastructure.parsers import OutputParser
from cdw.infrastructure.runner import SubprocessRunner
from cdw.server.client import RemoteApplicationService, ServerClient
from helpers import make_preset


def test_project_import_boundaries():
    root = Path(__file__).parents[1] / "src" / "cdw"
    imports = {}
    for file in root.rglob("*.py"):
        module = ".".join(file.relative_to(root).with_suffix("").parts)
        tree = ast.parse(file.read_text(encoding="utf-8"))
        dependencies = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                dependencies.add(node.module)
                dependencies.update(f"{node.module}.{alias.name}" for alias in node.names)
            if isinstance(node, ast.Import):
                dependencies.update(alias.name for alias in node.names)
        local = {name.removeprefix("cdw.") for name in dependencies if name.startswith("cdw.")}
        imports[module] = local
        if module.startswith("domain."):
            assert not any(name.startswith(("ui.", "server.", "infrastructure.", "application.")) for name in local)
            assert not {name.split(".")[0] for name in dependencies}.intersection(
                {"duckdb", "polars", "sqlite3", "qtpy", "PySide6", "pyarrow"}
            ), module
        if module.startswith("ui."):
            assert not any(name.startswith("infrastructure.") for name in local), module
            if module == "ui.controller":
                assert "desktop" not in local and "application.service" not in local
            for node in ast.walk(tree):
                if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Attribute):
                    if node.value.attr in {"service", "task_service"}:
                        assert node.attr != "metadata" and not node.attr.startswith("_"), (module, node.lineno)
        if module.startswith("application.workspace.") or module in {
            "application.sql_presets", "application.plan_preview", "application.ports", "application.collection", "application.preview", "application.scheduling",
        }:
            assert not any(name.startswith(("ui.", "server.", "infrastructure.")) for name in local), module

    done = set()

    def visit(name, path):
        if name in done:
            return
        assert name not in path, (*path, name)
        for target in imports.get(name, ()):
            visit(target, (*path, name))
        done.add(name)

    for module in imports:
        visit(module, ())


class CountingDatabase(MetadataDatabase):
    def __init__(self, path):
        self.statements = []
        super().__init__(path)

    @contextmanager
    def connect(self):
        with super().connect() as connection:
            connection.set_trace_callback(self.statements.append)
            yield connection


def test_catalog_only_requests_locations_and_latest_success_once(tmp_path):
    config = build_config(tmp_path)
    db = CountingDatabase(config.metadata_database)
    service = ApplicationService(config, database=db)
    try:
        template = make_preset(config, memory=True)
        for i in range(20):
            name = f"preset_{i}"
            preset = service.save_preset(replace(template, id=name, name=name, table_name=name))
        for index, outcome in enumerate((RunState.SUCCEEDED, RunState.SUCCEEDED, RunState.FAILED)):
            service.metadata.start_run(str(index), preset, f"2026-01-0{index + 1}")
            service.metadata.finish_run(str(index), outcome, f"2026-02-0{index + 1}", rows=1, elapsed=1)
        db.statements.clear()
        assert service.workspace_tables() == []
        assert len(db.statements) == 1
        assert "definition" not in db.statements[0].lower()
        sources = {s.id: s for s in service.metadata.workspace_sources(include_updates=True)}
        assert sources[preset.id].updated_at == "2026-02-02"
        assert sources["preset_0"].updated_at is None
    finally:
        service.close()


def test_injected_parser_shared_by_preview_reinterpret_and_collection(tmp_path):
    calls = []

    class Runner:
        def run(self, command, cancel, *, allow_nonzero=False):
            calls.append(("run", allow_nonzero))
            return CommandOutput(b"sample", b"", 0)

    def read(text, preset):
        calls.append(("read", text))
        return pl.DataFrame({"n": [123]})

    parser = OutputParser(readers={OutputFormat.JSON: read})
    service = ApplicationService(build_config(tmp_path), parser=parser, runner=Runner())
    try:
        preset = service.save_preset(make_preset(service.config, memory=True))
        initial = service.preview(preset)
        assert initial.rows == ((123,),)
        assert service.reinterpret(preset, initial).rows == initial.rows
        assert service.list_runs() == []
        service.collect(preset.id)
        assert service.query(preset.id, f"SELECT * FROM {preset.qualified_table}").rows == initial.rows
        assert calls == [("run", True), ("read", "sample"), ("read", "sample"),
                         ("run", False), ("read", "sample")]
    finally:
        service.close()


def test_remote_interrupt_only_signals_the_selected_query(tmp_path, monkeypatch):
    entered = threading.Barrier(3)

    def wait(self, operation, *args, cancel, **kwargs):
        entered.wait(timeout=5)
        return cancel.wait(timeout=5)

    monkeypatch.setattr(ServerClient, "retain_session", lambda self: None)
    monkeypatch.setattr(ServerClient, "run", wait)
    service = RemoteApplicationService(build_config(tmp_path), start=False)
    first, second = threading.Event(), threading.Event()
    with ThreadPoolExecutor(max_workers=2) as executor:
        one = executor.submit(service.query_workspace, None, "SELECT 1", first)
        two = executor.submit(service.query_workspace, None, "SELECT 2", second)
        entered.wait(timeout=5)
        service.interrupt_query(second)
        assert two.result(timeout=2) and not first.is_set()
        service.interrupt_query()
        assert one.result(timeout=2)


@pytest.mark.parametrize(("raw", "expected"), [
    ('x,y\n,""\n"α,β","a\nb"\n', [(None, None), ("α,β", "a\nb")]),
    ('x\n""\n001\n', [("",), ("001",)]),
])
def test_direct_string_frames_preserve_csv_semantics(tmp_path, raw, expected):
    preset = replace(make_preset(build_config(tmp_path)), output_format=OutputFormat.CSV,
                     parsing=ParseSpec())
    assert OutputParser().parse(raw.encode(), preset).rows() == expected


def test_process_output_limit_is_shared_by_both_streams(tmp_path):
    command = replace(make_preset(build_config(tmp_path)).command, executable=sys.executable,
                      arguments=("-c", "import sys; sys.stdout.write('x'*128); sys.stderr.write('y'*128)"),
                      execution=ExecutionPolicy(5, 256))
    runner = SubprocessRunner()
    output = runner.run(command, threading.Event())
    assert output.stdout == b"x" * 128 and output.stderr == b"y" * 128
    with pytest.raises(CdwError) as error:
        runner.run(replace(command, execution=ExecutionPolicy(5, 255)), threading.Event())
    assert error.value.code is ErrorCode.OUTPUT_LIMIT


def test_reader_without_arrow_export_supports_preview_and_collection(tmp_path):
    class Frame:
        height = 2
        columns = ["a", "b", "c"]
        dtypes = ["int64", "VARCHAR", pl.Int64]
        rows = ((None, None, None),) * 2

        def head(self, n):
            return self

        def iter_rows(self):
            yield from self.rows

    class Reader:
        def load_rules(self, preset):
            return None

        def parse_with_units(self, raw, preset, rules, *, hidden_types=None):
            return Frame(), ()

    class Runner:
        def run(self, command, cancel, *, allow_nonzero=False):
            return CommandOutput(b"42", b"", 0)

    service = ApplicationService(build_config(tmp_path), parser=Reader(), runner=Runner())
    try:
        preset = service.save_preset(make_preset(service.config, memory=True))
        preview = service.preview(preset)
        service.collect(preset.id)
        result = service.query(preset.id, f"SELECT * FROM {preset.qualified_table}")
        assert preview.rows == result.rows == Frame.rows
        assert result.types == ("BIGINT", "VARCHAR", "BIGINT")
        count, history = service.home_summary()
        assert count == 1 and "stderr" not in history[0]
        assert service.run_details(history[0]["id"]) == service.list_runs()[0]
        Frame.rows = ((1, "x", 3), (2, "y", 4))
        service.collect_definition(preset)
        sql = f"SELECT * FROM {preset.qualified_table} ORDER BY a NULLS FIRST"
        assert service.query(preset.id, sql).rows == Frame.rows
        valid = Frame.rows
        Frame.rows = ((3.6, "truncated", 3), (2, "y", 4))
        with pytest.raises(CdwError) as error:
            service.collect(preset.id)
        assert error.value.code is ErrorCode.SCHEMA_MISMATCH
        Frame.rows = valid
        assert service.query(preset.id, sql).rows == valid
        for bad in (["mystery", "VARCHAR", "BIGINT"], ["int64"], ["Int64"] * 4):
            Frame.dtypes = bad
            with pytest.raises(CdwError) as error:
                service.collect(preset.id)
            assert error.value.code is ErrorCode.SCHEMA_MISMATCH
            assert service.query(preset.id, sql).rows == Frame.rows
    finally:
        service.close()
