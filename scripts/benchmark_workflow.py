"""Exercise real workspace views and task collection using isolated synthetic files."""
import argparse
import json
import os
from pathlib import Path
import platform
from tempfile import TemporaryDirectory
from threading import Event
from time import perf_counter

import duckdb
from qtpy.QtCore import Qt

from cdw.config import build_config
from cdw.desktop import DesktopService
from cdw.domain.contracts import WriteMode
from cdw.domain.filtering import ColumnFilter, FilterOperator, compile_filter
from cdw.domain.plans import Destination, PlanSource, TaskPlan
from cdw.domain.schema import Column, TableSchema
from cdw.domain.tasks import TaskDefinition, TaskInputFormat
from cdw.ui.result_table import ordered_rows


def resources():
    if platform.system() == "Linux":
        fields = dict(line.split(":", 1) for line in Path("/proc/self/status").read_text().splitlines())
        return {"rss_mib": int(fields["VmRSS"].split()[0]) // 1024,
                "peak_mib": int(fields["VmHWM"].split()[0]) // 1024,
                "fds": len(os.listdir("/proc/self/fd"))}
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        class Counters(ctypes.Structure):
            _fields_ = [("size", wintypes.DWORD), ("faults", wintypes.DWORD),
                        ("peak", ctypes.c_size_t), ("rss", ctypes.c_size_t),
                        ("other", ctypes.c_size_t * 6)]

        data = Counters()
        process = wintypes.HANDLE(-1)
        if ctypes.windll.psapi.GetProcessMemoryInfo(process, ctypes.byref(data), ctypes.sizeof(data)):
            return {"rss_mib": data.rss >> 20, "peak_mib": data.peak >> 20}
    return {}


def prepare(service, root, count):
    path = str(root / "source.duckdb")
    with duckdb.connect(path) as db:
        db.execute("CREATE TABLE jobs AS SELECT i AS id, i % 10 AS queue FROM range(?) t(i)", [count])
    dest = service.create_database(root / "target.duckdb")
    service.save_schema(dest, TableSchema("summary", (Column("queue", "BIGINT"), Column("n", "BIGINT"))))
    source = PlanSource("jobs", path=path, schema="main", table="jobs")
    step = dict(kind="sql", name="output", input="jobs",
                sql="SELECT queue, count(*) AS n FROM jobs GROUP BY queue")
    plan = TaskPlan((source,), (step,), destination=Destination(dest, "summary", mode=WriteMode.REPLACE))
    return service.tasks.save_task(TaskDefinition("bench", "benchmark", "", (), None, {},
                                                  TaskInputFormat.NONE, ",", plan=plan))


def measure(service, task, count):
    start = perf_counter()
    snapshot = service.query_workspace(None, f"SELECT i AS id, i % 10 AS queue FROM range({count}) t(i)")
    queried = perf_counter()
    try:
        data = snapshot.result
        filters = {1: ColumnFilter(FilterOperator.EQUAL, "0")}
        predicates = {i: compile_filter(data.kinds[i], spec) for i, spec in filters.items()}
        view = ordered_rows(data, filters, predicates, {0: Qt.DescendingOrder}, {})
        viewed = perf_counter()
        if len(data.rows) != count or view.rows != list(range((count - 1) // 10 * 10, -1, -10)):
            raise RuntimeError("Incorrect workspace filter or sort")
    finally:
        service.release_result(snapshot.id)
    del view, data, snapshot
    started_task = perf_counter()
    service.tasks.run_task(task.id)
    saved = perf_counter()
    result = service.read_database(task.plan.destination.path, "main", "summary", Event())
    expected = [(i, (count + 9 - i) // 10) for i in range(10)]
    if sorted(result.rows) != expected or service.tasks.history.latest()[task.id]["state"] != "ok":
        raise RuntimeError("Incorrect task output or history")
    return {"query_ms": round(1000 * (queried - start)), "view_ms": round(1000 * (viewed - queried)),
            "task_ms": round(1000 * (saved - started_task))}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rows", type=int, default=100_000)
    parser.add_argument("--seconds", type=int, default=0, help="Repeat for at least this duration")
    args = parser.parse_args()
    if args.rows < 10 or args.seconds < 0:
        parser.error("Require at least 10 rows and a non-negative duration")
    print(json.dumps(dict(os=platform.system(), python=platform.python_version(),
                          duckdb=duckdb.__version__, rows=args.rows)), flush=True)
    with TemporaryDirectory(prefix="cdw-bench-") as temp:
        root = Path(temp).resolve()
        service = DesktopService(build_config(root))
        try:
            task = prepare(service, root, args.rows)
            start = perf_counter()
            iteration = 0
            while True:
                metrics = measure(service, task, args.rows)
                iteration += 1
                elapsed = perf_counter() - start
                print(json.dumps(dict(iteration=iteration, elapsed_s=round(elapsed, 2),
                                      **metrics, **resources())), flush=True)
                if elapsed >= args.seconds:
                    break
        finally:
            service.close()


if __name__ == "__main__":
    main()
