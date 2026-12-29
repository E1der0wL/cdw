"""The child sees just its selected file, until its process exits."""
from dataclasses import replace
from pathlib import Path
import json
import os
import sys

import duckdb
import pytest

from cdw.application.tasks import TaskService
from cdw.config import build_config
from cdw.domain.contracts import CdwError
from cdw.domain.plans import PlanSource, TaskPlan
from cdw.domain.tasks import TaskDefinition, TaskInputFormat
from cdw.ui.task_dialog import TaskDialog
from test_tasks import app, table
from test_result_workflow_ui import application, window


READER = """
import json,os,pathlib
env={k:v for k,v in os.environ.items() if k.startswith('CDW_')}
p=pathlib.Path(env['CDW_FILE'])
if env['CDW_FORMAT']=='duckdb':
    import duckdb
    with duckdb.connect(str(p),read_only=True) as db:
        data=db.execute("SELECT * FROM result").fetchall()
        assert db.execute('SHOW TABLES').fetchall()==[('result',)]
else:
    data=p.read_text(encoding='utf-8')
print(json.dumps([env,data]))
"""


def task(fmt, plan=None, program=READER):
    env = {k: v for k, v in os.environ.items() if not k.startswith("CDW_")}
    env.update(CDW_DB="stale", CDW_SEP="stale", CDW_JSON="stale", CDW_ID="stale")
    return TaskDefinition("read", "한 줄", sys.executable, ("-c", program), None, env, fmt, ";", plan=plan)


@pytest.mark.parametrize("fmt,alias", [
    ("duckdb", "CDW_DB"), ("json", "CDW_JSON"), ("cdw_json", "CDW_JSON"),
    ("csv", "CDW_CSV"), ("html", "CDW_HTML"), ("txt", "CDW_TXT"),
])
def test_real_child_gets_only_its_file(tmp_path, fmt, alias):
    service = TaskService(build_config(tmp_path))
    saved = service.save_task(task(TaskInputFormat(fmt)))
    assert service.get_task(saved.id) == saved
    output = service.run_task(saved.id, table((("a<b", 1), ("한글", None))))
    env, data = json.loads(output.stdout)
    assert env["CDW_FORMAT"] == fmt and env["CDW_TASK"] == saved.name
    assert env["CDW_TABLE"] == "result" and env["CDW_ID"] != "stale"
    path = Path(env["CDW_FILE"])
    assert env[alias] == str(path) and path.is_absolute() and not path.parent.exists()
    assert set(env).intersection({"CDW_DB", "CDW_JSON", "CDW_CSV", "CDW_TXT", "CDW_HTML"}) == {alias}
    assert env.get("CDW_SEP") == {"csv": ";", "txt": "\t"}.get(fmt)
    if fmt == "duckdb":
        assert data == [["a<b", 1], ["한글", None]]
    elif fmt == "json":
        assert json.loads(data)[1] == {"name": "한글", "count": None}
    elif fmt == "cdw_json":
        payload = json.loads(data)
        assert payload["run_id"] == env["CDW_ID"] and payload["protocol"] == "cdw.table"
    elif fmt == "html":
        assert "a&lt;b" in data and "<td>한글</td>" in data
    else:
        assert data.splitlines() == [env["CDW_SEP"].join(pair) for pair in
                                     (("name", "count"), ("a<b", "1"), ("한글", ""))]


def test_previous_documents_keep_envelope_and_path_without_limits(tmp_path):
    service = TaskService(build_config(tmp_path))
    old = replace(task(TaskInputFormat.JSON), arguments=("-c",
        "import json,sys; print(json.load(open(sys.argv[1], encoding='utf8'))['protocol'])", "{input}"))
    document = dict(old.to_dict(), version=2, execution={"timeout_seconds": 1, "max_output_bytes": 2})
    restored = service.save_task(TaskDefinition.from_dict(document))
    assert restored.input_format == TaskInputFormat.CDW_JSON and restored.execution is None
    assert service.run_task(restored.id, table()).stdout.strip() == "cdw.table"
    document.update(version=3, plan=TaskPlan((PlanSource("jobs", preset_id="example"),)).to_dict())
    assert TaskDefinition.from_dict(document).input_format == TaskInputFormat.CDW_JSON


def test_plan_and_filtered_result_export_duckdb_on_server(window, tmp_path):
    source = str(tmp_path / "jobs.duckdb")
    with duckdb.connect(source) as db:
        db.execute("CREATE TABLE src AS SELECT i FROM range(900) t(i)")
    plan = TaskPlan((PlanSource("jobs", path=source, schema="main", table="src"),),
                    (dict(kind="filter", name="keep", input="jobs", conditions=[["i", ">", "100"]]),))
    service = window.service
    saved = service.tasks.save_task(task(TaskInputFormat.DUCKDB, plan))
    _, rows = json.loads(service.tasks.run_task(saved.id).stdout)
    assert len(rows) == 799 and rows[0] == [101] and rows[-1] == [899]
    service.tasks.save_task(replace(saved, plan=None))
    _, rows = json.loads(service.run_source_task(saved.id, path=source, table=("main", "src")).stdout)
    assert len(rows) == 900
    snapshot = service.query_workspace(None, "select i from range(12) t(i)")
    try:
        _, rows = json.loads(service.run_result_task(saved.id, snapshot.id, (8, 3), None).stdout)
        assert rows == [[8], [3]]
    finally:
        service.release_result(snapshot.id)


def test_one_line_action_and_reserved_names(app, tmp_path):
    service = TaskService(build_config(tmp_path))
    dialog = TaskDialog(service)
    dialog.tabs.setCurrentIndex(1)
    dialog.show()
    app.processEvents()
    try:
        assert dialog.format_combo.currentData() == "duckdb"
        assert not dialog.delimiter_edit.isVisible()
        assert all(dialog.findChild(type(dialog.command_edit), name) is None
                   for name in ("task_timeout", "task_output_limit", "executable"))
        dialog.format_combo.setCurrentIndex(dialog.format_combo.findData("csv"))
        assert dialog.delimiter_edit.isVisible()
        dialog.name_edit.setText("reader")
        dialog.command_edit.setText('python3 "path with spaces/reader.py" --flag')
        dialog.delimiter_edit.setText(r"\t")
        editor = dialog.environment_editor
        editor.load_environment({"CDW_DB": "old", "NORMAL": "kept"})
        assert editor.environment() == {"NORMAL": "kept"}
        editor.capture_button.click()
        assert not any(key.upper().startswith("CDW_") for key in editor.environment())
        editor.undo_button.click()
        assert editor.environment() == {"NORMAL": "kept"}
        editor.table.item(0, 0).setText("CDW_CUSTOM")
        with pytest.raises(ValueError):
            editor.environment()
        editor.undo_button.click()
        assert editor.environment() == {"NORMAL": "kept"} and editor.redo_button.isEnabled()
        dialog.save_button.click()
        saved = service.get_task(dialog.saved_task.id)
        assert saved.arguments == ("path with spaces/reader.py", "--flag")
        assert saved.csv_delimiter == "\t" and saved.execution is None
    finally:
        dialog.close()
        dialog.deleteLater()
