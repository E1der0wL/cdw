"""Local, synthetic timings. No user data or persistent workspace is opened."""

import os
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from statistics import median
import sys
from tempfile import TemporaryDirectory
from time import perf_counter

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from qtpy.QtCore import QCoreApplication, QEvent, Qt
from qtpy.QtWidgets import QApplication

from cdw.application.service import ApplicationService
from cdw.application.tasks import TaskService
from cdw.domain.tasks import TaskDefinition, TaskInputFormat
from cdw.config import build_config
from cdw.domain.contracts import OutputFormat, Preset, QueryResult, StorageMode, StorageTarget, WriteMode
from cdw.domain.filtering import ColumnFilter, ColumnKind, FilterOperator, compile_filter, distinct_values
from cdw.domain.parsing import ParseSpec
from cdw.infrastructure.parsers import OutputParser
from cdw.infrastructure.schedule_repository import ScheduleRepository
from cdw.infrastructure.server_wire import WireCodec
from cdw.ui.models import ResultTableModel
from cdw.ui.result_table import ColumnFilterPopup, ResultFilterProxyModel


def measure(name, operation):
    operation()
    samples = []
    for _ in range(5):
        started = perf_counter()
        operation()
        samples.append((perf_counter() - started) * 1000)
    print(f"{name:30} {median(samples):8.2f} ms")


def measure_results(service):
    snapshot = service.query_workspace(None, "SELECT i, 'item-' || i AS label FROM range(100000) t(i)")
    model = ResultTableModel()
    model.set_result(snapshot.result)
    proxy = ResultFilterProxyModel(model)
    indices = proxy.row_indices()
    assert indices == tuple(range(100000)) and proxy.selection() is None
    measure("map all row ids 100000", proxy.row_indices)
    measure("unfiltered selection 100000", proxy.selection)
    explicit = lambda: service.result_snapshot(snapshot.id, indices)
    direct = lambda: service.result_snapshot(snapshot.id, proxy.selection())
    assert explicit() == direct() == snapshot.result
    measure("read via row ids 100000", explicit)
    measure("read original order 100000", direct)
    service.release_result(snapshot.id)

    snapshot = service.query_workspace(None, "SELECT i, 'item-' || i AS label FROM range(20000) t(i)")
    selected = tuple(reversed(range(20000)))
    separate = lambda: tuple(service.copy_result(snapshot.id, fmt, selected) for fmt in ("text", "html"))
    combined = lambda: service.clipboard(snapshot.id, selected)
    assert separate() == combined()
    measure("clipboard separate 20000", separate)
    measure("clipboard combined 20000", combined)
    service.release_result(snapshot.id)


class Counter:
    def sendall(self, data):
        self.size = len(data)


def measure_responses(service):
    codec, counter = WireCodec(), Counter()
    result = QueryResult(("id", "name", "val"), ("INTEGER", "VARCHAR", "DOUBLE"),
                         tuple((i, f"row-{i}", i * .25) for i in range(50000)), False, .02,
                         (ColumnKind.NUMBER, ColumnKind.TEXT, ColumnKind.NUMBER))
    measure("encode 50000 rows", lambda: codec.send(counter, result))
    tasks = TaskService(service.config, database=service.database)
    for i in range(100):
        tasks.save_task(TaskDefinition(str(i), f"task_{i:03}", sys.executable, ("-V",), None,
            {"ONLY": "z" * 4096}, TaskInputFormat.NONE, ",", service.config.execution_policy))
    for label, data in (("full", tasks.list_tasks()), ("choices", tasks.result_task_choices())):
        assert len(data) == 100
        codec.send(counter, {"ok": True, "result": data})
        print(f"tasks {label:24} {counter.size:>8} bytes")


def measure_filter_popup(unique):
    result = QueryResult(("text",), ("VARCHAR",), tuple((f"item-{i % unique:05d}",) for i in range(10000)),
                         False, .01, (ColumnKind.TEXT,))
    build, search = [], []
    for _ in range(6):
        model = ResultTableModel()
        model.set_result(result)
        proxy = ResultFilterProxyModel(model)
        start = perf_counter()
        popup = ColumnFilterPopup(proxy, 0)
        built = perf_counter()
        popup.search_edit.setText("item-000")
        search.append((perf_counter() - built) * 1000)
        build.append((built - start) * 1000)
        assert len(popup.values) == unique
        for obj in (popup, proxy, model):
            obj.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    print(f"popup {unique} values, build/search {median(build[1:]):.2f} / {median(search[1:]):.2f} ms")


def measure_history(database):
    codec, counter = WireCodec(), Counter()
    repository = ScheduleRepository(database)
    with database.connect() as connection:
        connection.executemany("""INSERT INTO workflow_runs
            (id, workflow_id, workflow_name, scheduled_at, state, stdout)
            VALUES (?, 'wf', 'job', '2026-01-01T00:00:00+00:00', 'succeeded', ?)""",
            ((str(i), "x" * 65536) for i in range(100)))
    for label, history in (("full", repository.list_runs(100)), ("summary", repository.dashboard(100)[1])):
        assert len(history) == 100
        codec.send(counter, {"ok": True, "result": history})
        print(f"history {label:22} {counter.size:>8} bytes")


def main():
    app = QApplication.instance() or QApplication([])
    with TemporaryDirectory() as tmp:
        config = build_config(Path(tmp))
        service = ApplicationService(config)
        preset = Preset(
            id="sample", name="sample", executable=sys.executable, arguments=("-V",),
            working_directory=None, environment={"SAMPLE": "x" * 1024},
            output_format=OutputFormat.CSV, encoding="utf-8", csv_delimiter=",",
            storage=StorageTarget(StorageMode.MEMORY, None), table_name="sample",
            write_mode=WriteMode.REPLACE, execution=config.execution_policy,
            parsing=ParseSpec(default_rules=True),
        )
        try:
            snapshot = service.query_workspace(None, "SELECT 42 AS n, 'abc' AS label")
            for index in range(100):
                name = f"sample_{index}"
                service.save_preset(replace(preset, id=name, name=name, table_name=name))
                service.save_result_table(snapshot.id, name)
            service.release_result(snapshot.id)
            assert len(service.workspace_tables()) == 100
            measure("catalog 100 presets + tables", service.workspace_tables)
            measure_results(service)
            measure_history(service.database)
            measure_responses(service)
            for unique in (100, 10000):
                measure_filter_popup(unique)
        finally:
            service.close()

        start = datetime(2025, 1, 1)
        raw = ("id,at,reading,size\n" + "".join(
            f"{i},{start + timedelta(seconds=i)},{i * .5},{i}MB\n" for i in range(10000)
        )).encode()
        parser = OutputParser()
        measure("parse 10000 timestamps", lambda: parser.parse(raw, preset))
        plain = replace(preset, parsing=ParseSpec(infer_types=False))
        measure("parse 10000 string rows", lambda: parser.parse(raw, plain))
        labels = tuple(f"host_{i % 100}" for i in range(100000))
        predicate = compile_filter(ColumnKind.TEXT, ColumnFilter(FilterOperator.CONTAINS, "ST_1"))
        measure("text filter 100000", lambda: sum(map(predicate, labels)))
        measure("distinct 100000 / 100", lambda: distinct_values(labels, ColumnKind.TEXT))
        rows = tuple(((i * 7919) % 5000,) for i in range(5000))
        model = ResultTableModel()
        model.set_result(QueryResult(("n",), ("INTEGER",), rows, False, 0, (ColumnKind.NUMBER,)))
        proxy = ResultFilterProxyModel(model)
        measure("Qt sort 5000 rows", lambda: proxy.sort(0, Qt.DescendingOrder
                if proxy.sortOrder() == Qt.AscendingOrder else Qt.AscendingOrder))
        assert proxy.rowCount() == len(rows)


if __name__ == "__main__":
    main()
