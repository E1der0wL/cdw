"""CLI acceptance checks across independent clients of the persistent server."""

import json
import subprocess
import sys

import pytest

from cdw.config import build_config
from cdw.domain.serialization import preset_to_dict
from helpers import make_preset, stop_server
from cdw.server.client import WorkspaceClient


def invoke(directory, *arguments):
    return subprocess.run(
        [sys.executable, "-m", "cdw.cli", "--data-dir", str(directory), *arguments],
        capture_output=True, encoding="utf-8", timeout=45,
    )


@pytest.fixture
def workspace(tmp_path):
    yield tmp_path
    WorkspaceClient(build_config(tmp_path)).stop()
    stop_server(build_config(tmp_path))


def register(directory, *, memory=True):
    preset = make_preset(build_config(directory), memory=memory)
    preset_file = directory / "preset.json"
    definition = preset_to_dict(preset)
    del definition["table_name"]
    preset_file.write_text(json.dumps(definition), encoding="utf-8")
    outcome = invoke(directory, "register", str(preset_file))
    assert outcome.returncode == 0, outcome.stderr
    document = json.loads(outcome.stdout)
    assert document["id"] == preset.id
    assert document["table_name"] == preset.name
    assert document["version"] == 3
    assert document["environment"] == {}
    return preset


def test_cli_registration_collection_query_and_error(workspace):
    preset = register(workspace)
    result = invoke(workspace, "collect", preset.id)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["inserted_rows"] == 5
    query = invoke(workspace, "query", preset.id, "--sql", "SELECT count(*) FROM source.host_inventory")
    assert query.returncode == 0, query.stderr
    assert json.loads(query.stdout)["rows"] == [[5]]
    assert set(json.loads(query.stdout)) == {"columns", "types", "rows", "truncated", "elapsed_seconds"}
    bad = invoke(workspace, "query", preset.id, "--sql", "DROP TABLE source.host_inventory")
    assert bad.returncode == 1
    assert json.loads(bad.stderr)["error"] == "invalid_query"
    history = invoke(workspace, "history")
    assert json.loads(history.stdout)[0]["state"] == "succeeded"


def test_cli_server_lifecycle_and_memory_lifetime(workspace):
    status = invoke(workspace, "server", "status")
    assert status.returncode == 0, status.stderr
    assert json.loads(status.stdout)["running"] is False
    start = invoke(workspace, "server", "start")
    assert start.returncode == 0, start.stderr
    started = json.loads(start.stdout)
    assert started["running"] is True and isinstance(started["pid"], int)
    assert set(started) == {"running", "pid", "started_at", "data_directory", "active_runs"}
    assert json.loads(invoke(workspace, "server", "start").stdout)["pid"] == started["pid"]
    preset = register(workspace, memory=True)
    assert invoke(workspace, "collect", preset.id).returncode == 0
    stopped = invoke(workspace, "server", "stop")
    assert stopped.returncode == 0, stopped.stderr
    assert json.loads(stopped.stdout)["running"] is False
    assert json.loads(invoke(workspace, "server", "stop").stdout)["running"] is False
    # Scheduler and CLI workspace have separate lifetimes.
    query = invoke(workspace, "query", preset.id, "--sql", "SELECT count(*) FROM source.host_inventory")
    assert json.loads(query.stdout)["rows"] == [[5]]
    assert not json.loads(invoke(workspace, "server", "status").stdout)["running"]
    assert json.loads(invoke(workspace, "workspace", "status").stdout)["running"]
    assert not json.loads(invoke(workspace, "workspace", "stop").stdout)["running"]
    presets = invoke(workspace, "presets")
    assert json.loads(presets.stdout)[0]["id"] == preset.id
    query = invoke(workspace, "query", preset.id, "--sql", "SELECT * FROM source.host_inventory")
    assert query.returncode == 1
    assert json.loads(query.stderr)["error"] == "query_failed"


def test_cli_has_no_demo_command_and_error_does_not_start_server(tmp_path):
    outcome = invoke(tmp_path, "demo")
    assert outcome.returncode == 2
    assert not (tmp_path / ".runtime" / "server.json").exists()


def test_cli_arguments_and_table(workspace):
    from dataclasses import replace
    from cdw.domain.parameters import ArgumentToken, Parameter
    script = "import sys,json;print(json.dumps([dict(who=sys.argv[1])]))"
    user = Parameter("user", required=True)
    preset = replace(make_preset(build_config(workspace), memory=True),
                     arguments=("-c", script, ""), parameters=(user,), tokens=(ArgumentToken(2, 0, user.id),))
    path = workspace / "template.json"
    path.write_text(json.dumps(preset_to_dict(preset)), encoding="utf-8")
    assert invoke(workspace, "register", str(path)).returncode == 0
    assert invoke(workspace, "collect", preset.id).returncode == 1
    run = invoke(workspace, "collect", preset.id, "--arg", "user=Lee Kim", "--table", "custom")
    assert run.returncode == 0, run.stderr
    result = invoke(workspace, "query", preset.id, "--sql", "select who from source.custom")
    assert json.loads(result.stdout)["rows"] == [["Lee Kim"]]
