"""Real command columns, shared profile lifetime and editor round trips."""
from dataclasses import replace
from threading import Event, Timer
from uuid import uuid4
import json
import os
import sys

import pyarrow as pa
import pytest

from cdw.application.tasks import TaskService
from cdw.domain.calculations import Calculation
from cdw.domain.column_command import ColumnCommand, ColumnSlot
from cdw.domain.contracts import CdwError, CommandOutput, ErrorCode
from cdw.domain.environments import EnvironmentChanges, ExecutionProfile
from cdw.domain.parsing import ParseSpec
from cdw.domain.plans import PlanSource, TaskPlan
from cdw.domain.serialization import preset_to_dict
from cdw.domain.sheets import Grid
from cdw.domain.tasks import TaskDefinition, TaskInputFormat
from cdw.infrastructure.calculations import CalculationContext, calculate_table, private_engine
from cdw.infrastructure.server_wire import WireCodec
from cdw.ui.calculations import CalculationDialog
from cdw.ui.execution_environments import EnvironmentDialog
from cdw.ui.pages.settings import SettingsPage
from cdw.ui.preset_editor import PresetEditor
from cdw.ui.sql_tools.dialog import StepDialog
from cdw.ui.task_editor import TaskEditor
from test_collection_v2 import collection_preset
from test_result_workflow_ui import application
from test_table_schema import service


def command(script, *columns, **options):
    slots = tuple(ColumnSlot(i + 2, 0, name) for i, name in enumerate(columns))
    return ColumnCommand(sys.executable, ("-c", script, *("" for _ in columns)), slots, **options)


def profile(service, tmp_path):
    saved = ExecutionProfile(str(uuid4()), "cluster", EnvironmentChanges(str(tmp_path), (("CDW_TEST_SITE", "a"),)))
    service.environments.save(saved)
    return saved


def test_profile_is_shared_live_across_preset_column_and_task(service, tmp_path):
    saved = profile(service, tmp_path)
    cmd = command("import os,sys;print(os.environ['CDW_TEST_SITE']+'-'+sys.argv[1])", "host")
    spec = Calculation("derived", "VARCHAR", "command", cmd)
    source = collection_preset(environment_id=saved.id, environment={}, parsing=ParseSpec(calculations=(spec,)),
        arguments=("-c", "import os;print('host');print(os.environ['CDW_TEST_SITE'])"))
    source = service.save_preset(source)
    assert not source.environment
    assert service.preview(source).rows == (("a", "a-a"),)
    assert WireCodec().decode(WireCodec().encode(source)) == source
    separate = TaskService(service.config)
    task = TaskDefinition("program", "external", sys.executable,
        ("-c", "import os;print(os.environ['CDW_TEST_SITE']);open('result','w').write('ok')"),
        None, {}, TaskInputFormat.NONE, ",", environment_id=saved.id)
    separate.save_task(task)
    edited = replace(saved, name="production", changes=replace(saved.changes, variables=(("CDW_TEST_SITE", "b"),)))
    service.environments.save(edited, previous=saved)
    assert separate.run_task(task.id).stdout.strip() == "b"
    assert (tmp_path / "result").read_text() == "ok"
    service.collect(source.id)
    assert service.query(source.id, "FROM " + source.qualified_table).rows == (("b", "b-b"),)
    with pytest.raises(CdwError):
        service.environments.delete(edited)
    with pytest.raises(CdwError):
        service.environments.save(replace(edited, id=str(uuid4()), name="PRODUCTION"))
    with pytest.raises(CdwError):
        service.environments.save(saved, previous=saved)


def test_per_run_dedup_and_argument_boundaries(service, tmp_path, monkeypatch):
    import cdw.infrastructure.sheet_store as store
    monkeypatch.setattr(store, "BATCH", 2)
    saved = profile(service, tmp_path)
    # Concurrent child processes can overwrite the same append position on Windows.
    script = ("import sys,os;from pathlib import Path;from uuid import uuid4;assert len(sys.argv)==3;"
              "Path('counter_'+uuid4().hex).write_text(sys.argv[2]);"
              "print(os.environ['CDW_TEST_SITE']+sys.argv[1]+sys.argv[2])")

    def calls():
        return sorted(path.read_text() for path in tmp_path.glob("counter_*"))

    cmd = ColumnCommand(sys.executable, ("-c", script, "--key=", ""),
                        (ColumnSlot(2, 6, "host"), ColumnSlot(3, 0, "region")), saved.id)
    spec = Calculation("derived", "VARCHAR", "command", cmd, position="first")
    data = "host,region\nfoo bar,a\n[]{};$,b\nfoo bar,a\n"
    base = service.save_preset(collection_preset(data))
    service.collect(base.id)
    grid = Grid.start(service.query(base.id, "FROM " + base.qualified_table))
    events = []
    output = service.transform_sheet(grid, name=spec.name, dtype=spec.dtype, calculation=spec,
                                     command_progress=lambda *args: events.append(args))
    assert [output[i][0] for i in range(3)] == ["a--key=foo bara", "a--key=[]{};$b", "a--key=foo bara"]
    assert events[0] == ("derived", 0, 2) and events[-1] == ("derived", 2, 2)
    assert calls() == ["a", "b"]
    modified = replace(base, parsing=ParseSpec(calculations=(spec,)))
    assert service.preview(modified).rows[0] == output[0]
    assert calls() == ["a", "a", "b", "b"]
    service.save_preset(modified)
    with pytest.raises(CdwError):
        service.environments.delete(saved)


def test_task_step_profile_binding_and_deletion_guard(service, tmp_path):
    saved = profile(service, tmp_path)
    base = service.save_preset(collection_preset())
    cmd = command("import os,sys;print(os.environ['CDW_TEST_SITE']+sys.argv[1])", "name", environment_id=saved.id)
    spec = Calculation("tag", "VARCHAR", "command", cmd)
    plan = TaskPlan((PlanSource("src", preset_id=base.id),), (
        dict(kind="calculate", input="src", name="labeled", calculation=spec.to_dict()),))
    task = TaskDefinition("program", "external", sys.executable,
        ("-c", "import os;print(open(os.environ['CDW_CSV']).read())"), None, dict(service.environments.launch),
        TaskInputFormat.CSV, ",", plan=plan)
    task = service.tasks.save_task(task)
    assert task == TaskDefinition.from_dict(json.loads(json.dumps(task.to_dict())))
    assert service.tasks.preview_plan(task.plan)[0].rows[0][-1] == "aalpha"
    assert "aalpha" in service.tasks.run_task(task.id).stdout
    with pytest.raises(CdwError):
        service.environments.delete(saved)
    service.tasks.delete_task(task.id)
    service.environments.delete(saved)
    with pytest.raises(CdwError):
        service.tasks.save_task(replace(task, id="new", edit_token=None))


def test_nulls_failure_policy_hidden_helper_and_auto(service):
    cmd = command("import sys;print('42');sys.exit(1 if sys.argv[1]=='bad' else 0)", "x")
    spec = Calculation("val", "AUTO", "command", cmd, null_on_error=True)
    with private_engine() as db:
        table = pa.table({"x": ["ok", None, "bad", "ok"]})
        out = calculate_table(db, table, spec, CalculationContext("sample"))
        assert out.column("val").to_pylist() == [42, None, None, 42]
        with pytest.raises(CdwError) as error:
            calculate_table(db, table, replace(spec, null_on_error=False), CalculationContext("sample"))
        assert error.value.code == ErrorCode.COMMAND_FAILED
    preset = collection_preset("x\nok\nbad\n", parsing=ParseSpec(calculations=(
        replace(spec, hidden=True), Calculation("result", "INTEGER", "sql", "val + 2"))))
    assert service.preview(preset).rows == (("ok", 44), ("bad", None))


def test_running_command_can_be_cancelled_even_in_null_mode():
    cancel = Event()
    timer = Timer(0.3, cancel.set)
    cmd = command("import time; time.sleep(15)", "x")
    spec = Calculation("result", "VARCHAR", "command", cmd, null_on_error=True)
    with private_engine() as db, pytest.raises(CdwError) as error:
        timer.start()
        try:
            calculate_table(db, pa.table({"x": [1, 2, 3, 4, 5]}), spec, CalculationContext("x", cancel=cancel))
        finally:
            timer.cancel()
    assert error.value.code == ErrorCode.CANCELLED


def test_command_column_reuses_distinct_inputs_across_arrow_chunks():
    calls = []

    class Lookup:
        def run(self, process, cancel):
            value = process.arguments[-1]
            calls.append(value)
            return CommandOutput(value.encode(), b"", 0)

    spec = Calculation("mapped", "INTEGER", "command", command("unused", "ID"))
    context = CalculationContext("sample", runner=Lookup())
    part = pa.array(["2", "1", None] * 2300, type=pa.large_string())
    data = pa.table({"id": pa.chunked_array([part, part])})
    with private_engine() as db:
        result = calculate_table(db, data, spec, context)
        assert result.column("mapped").to_pylist() == [2, 1, None] * 4600
        assert sorted(calls) == ["1", "2"]
        for items in ([], [None, None]):
            empty = pa.table({"id": pa.array(items, type=pa.string())})
            assert calculate_table(db, empty, spec, context).column("mapped").to_pylist() == items
        assert len(calls) == 2


def test_sheet_commands_keep_temporal_inference_and_errors_across_batches(service, monkeypatch):
    import cdw.infrastructure.sheet_store as store
    monkeypatch.setattr(store, "BATCH", 2)
    source = service.save_preset(collection_preset("id\na\nb\nc\na\n"))
    service.collect(source.id)
    grid = Grid.start(service.query(source.id, "FROM " + source.qualified_table))
    cmd = command("import sys;print('Dec 23 18:59:04 2026 L');sys.exit(sys.argv[1]=='c')", "id")
    spec = Calculation("finished", "TIMESTAMP", "command", cmd, null_on_error=True)
    result = service.transform_sheet(grid, name=spec.name, dtype=spec.dtype, calculation=spec)
    assert str(result[0][-1]) == "2026-12-23 18:59:04"
    assert result[0][-1] == result[3][-1] and result[2][-1] is None
    with pytest.raises(CdwError) as exc:
        service.transform_sheet(grid, name=spec.name, dtype=spec.dtype, calculation=replace(spec, null_on_error=False))
    assert exc.value.code == ErrorCode.COMMAND_FAILED and "3행" in exc.value.details


def test_changed_only_and_redaction(service, tmp_path):
    changes = EnvironmentChanges.difference(None, {"A": "same", "B": "confidential"}, {"A": "same", "C": "1"})
    assert changes.variables == (("B", "confidential"),) and changes.removed == ("C",)
    assert changes.apply({"A": "new", "C": "2"}) == {"A": "new", "B": "confidential"}
    cmd = command("import os;print(os.environ['B'])", "name", changes=changes)
    preset = collection_preset(parsing=ParseSpec(calculations=(Calculation("out", "VARCHAR", "command", cmd),)))
    assert "confidential" not in json.dumps(preset_to_dict(preset, include_environment=False))
    assert service.preview(preset).rows[0][-1] == "confidential"


def test_editing_another_key_preserves_overrides_on_different_hosts():
    previous = EnvironmentChanges(variables=(("SITE", "east"),), removed=("UNWANTED",))
    base = {"SITE": "east", "CHANNEL": "old", "MACHINE": "desktop"}
    changes = EnvironmentChanges.difference(None, dict(base, CHANNEL="new"), base, previous=previous)
    other = {"SITE": "west", "UNWANTED": "1", "MACHINE": "scheduler"}
    assert changes.apply(other) == {"SITE": "east", "CHANNEL": "new", "MACHINE": "scheduler"}
    reset = EnvironmentChanges.difference(None, base, other, previous=changes)
    assert dict(reset.variables)["SITE"] == "east"
    assert EnvironmentChanges.difference(None, other, other, previous=changes) == EnvironmentChanges()


def test_environment_keys_follow_platform_case_rules():
    changes = EnvironmentChanges(variables=(("Path", "custom"),), removed=("debug",))
    base = {"PATH": "original", "DEBUG": "1"}
    if os.name == "nt":
        assert changes.apply(base) == {"PATH": "custom"}
        with pytest.raises(ValueError):
            EnvironmentChanges.difference(None, dict(base, Path="duplicate"), base)
    else:
        assert changes.apply(base) == dict(base, Path="custom")


def test_command_environment_refresh_uses_inherited_values(application, service):
    preset = PresetEditor(service)
    original = EnvironmentChanges(variables=(("SITE", "custom"),), removed=("UNWANTED",))
    base = {"SITE": "preset", "RELEASE": "1"}
    dialog = EnvironmentDialog(preset, original, inherited=(None, base))
    try:
        assert dialog.editor.environment() == dict(base, SITE="custom")
        dialog.editor.capture_button.click()
        assert dialog.editor.environment() == base
        dialog.editor.undo_button.click()
        dialog.editor.load_environment(dict(base, SITE="custom", RELEASE="2"))
        dialog._save()
        assert dialog.changes.apply({"UNWANTED": "1"}) == {"SITE": "custom", "RELEASE": "2"}
    finally:
        dialog.deleteLater()
        preset.deleteLater()


def test_shared_profile_and_token_ui(application, service, tmp_path):
    saved = profile(service, tmp_path)
    preset = PresetEditor(service)
    task = TaskEditor(service.tasks, theme=preset.theme)
    settings = SettingsPage(theme=preset.theme, environments=service.environments)
    dialog = CalculationDialog(preset, {"host name": "VARCHAR"}, environments=service.environments)
    try:
        assert settings.profiles.combo.currentData() == saved
        for owner in (task, preset):
            picker = owner.environment_picker
            picker.select(saved.id)
            assert owner.environment_editor.isHidden()
            assert picker.options() == dict(working_directory=None, environment={}, environment_id=saved.id)
        fields = dialog.fields
        fields.name.setText("derived")
        fields.mode.setCurrentIndex(fields.mode.findData("advanced"))
        fields.submode.setCurrentIndex(fields.submode.findData("command"))
        fields.command.setText("lookup --literal={}[]")
        fields.command.insert_column("host name")
        fields.environment_picker.select(saved.id)
        spec = fields.value()
        assert spec.expression.bind(["hello world"]) == ("--literal={}[]", "hello world")
        initial = dict(kind="calculate", name="step", input="src", calculation=spec.to_dict())
        step = StepDialog("calculate", {"src": {"host name": "VARCHAR"}}, initial, task,
                          environments=service.environments)
        assert step.calculation.value() == spec
        step.deleteLater()
        edit = EnvironmentDialog(settings, saved.changes, repository=service.environments, profile=saved)
        edit.name.setText("renamed")
        edit._save()
        assert service.environments.get(saved.id).name == "renamed"
        preset.environment_picker.refresh()
        assert preset.environment_picker.combo.currentText() == "renamed"
        assert preset.environment_picker.options()["environment_id"] == saved.id
        fields.set_columns({"previous": ""})
        assert fields.value() == spec
        fields.set_columns({"previous": "VARCHAR"})
        with pytest.raises(ValueError):
            fields.value()
        edit.deleteLater()
    finally:
        for widget in (dialog, task, preset, settings):
            widget.deleteLater()


def test_batch_spinner_uses_completed_work_and_clears_afterwards(application, service):
    from qtpy.QtCore import QEventLoop, QTimer
    from cdw.ui.busy_overlay import ExecutionOverlay
    from cdw.ui.controller import Controller
    from cdw.ui.design.manager import ThemeManager
    from cdw.ui.widgets import CdwWidget
    from test_sql_presets import command as source, save

    source(service, "alpha")
    source(service, "beta")
    source(service, "gamma")
    summary = save(service, "from alpha union all from beta union all from gamma")
    from cdw.domain.sql_presets import SqlSource
    plan = service.sql_presets.plan((SqlSource(summary.table_name, summary.id),))
    host = CdwWidget(theme=ThemeManager.for_service(service))
    controller = Controller(service, service.tasks)
    overlay = ExecutionOverlay(host, controller)
    busy = []
    controller.busy_changed.connect(busy.append)
    percentages = []
    errors = []
    controller.failed.connect(lambda _, err: errors.append(err))
    controller.state_changed.connect(lambda state: percentages.append(overlay.spinner.percent) if state.busy else None)
    # Let the worker run during the wait, as it does in the application event loop.
    loop = QEventLoop()
    timeout = QTimer(loop, singleShot=True, interval=10000)
    timeout.timeout.connect(loop.quit)
    controller.completed.connect(loop.quit)
    controller.failed.connect(loop.quit)
    try:
        host.show()
        assert controller.collect_many(plan, ())
        timeout.start()
        if controller.busy:
            loop.exec()
        assert not controller.busy and not errors
        assert list(dict.fromkeys(percentages)) == [0, 25, 50, 75, 100]
        assert busy == [True, False]
        assert not overlay.isVisible() and controller.state.percent is None
    finally:
        controller.cancel()
        controller.shutdown()
        host.close()
        host.deleteLater()
