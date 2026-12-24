"""Client-visible cancellation, shutdown and lossless IPC contracts."""

from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time as clock_time, timedelta, timezone
from decimal import Decimal
import math
import socket
import time
from uuid import uuid4
import threading
from types import SimpleNamespace

import pytest

from cdw.config import build_config
from cdw.domain.contracts import CdwError, ErrorCode
from cdw.domain.execution import JobState
from cdw.domain.remote import RemoteApi
from cdw.infrastructure.server_wire import WireCodec
from cdw.server import responses
from cdw.server.runtime import Runtime
from cdw.server.__main__ import LocalServer


LONG_SQL = "SELECT sum(sqrt(i)) FROM range(1000000000000) AS t(i)"
SESSION = "runtime-test-client"
WAIT_SECONDS = 12


def wait_until(check):
    deadline = time.monotonic() + WAIT_SECONDS
    while time.monotonic() < deadline:
        result = check()
        if result:
            return result
        time.sleep(0.02)
    raise AssertionError("Execution did not reach the expected state")


@pytest.fixture
def runtime(tmp_path):
    instance = Runtime(build_config(tmp_path))
    try:
        yield instance
    finally:
        instance.close()


def view(runtime, identity):
    return runtime.dispatch("job", (identity,), {}, SESSION)


def submit(runtime, sql):
    return runtime.dispatch("submit", ("query_workspace", (None, sql), {}), {}, SESSION)


def test_queued_query_cancellation_never_interrupts_another_query(runtime):
    active = submit(runtime, LONG_SQL)
    wait_until(lambda: view(runtime, active).state is JobState.RUNNING)
    queued = submit(runtime, "SELECT 7 AS queued_value")
    assert runtime.dispatch("cancel", (queued,), {}, SESSION)
    time.sleep(0.15)
    assert not view(runtime, active).finished
    assert runtime.dispatch("cancel", (active,), {}, SESSION)
    first = wait_until(lambda: (v if (v := view(runtime, active)).finished else None))
    second = wait_until(lambda: (v if (v := view(runtime, queued)).finished else None))
    assert first.state is second.state is JobState.CANCELLED
    following = submit(runtime, "SELECT 42 AS answer")
    result = wait_until(lambda: (v if (v := view(runtime, following)).finished else None))
    assert result.state is JobState.SUCCEEDED, result.error_details
    assert result.result.result.rows == ((42,),)


def test_stop_unblocks_metadata_waiting_behind_long_query(runtime):
    active = submit(runtime, LONG_SQL)
    wait_until(lambda: view(runtime, active).state is JobState.RUNNING)
    with ThreadPoolExecutor(max_workers=1) as pool:
        listing = pool.submit(runtime.dispatch, "service.workspace_tables", (), {}, SESSION)
        try:
            time.sleep(0.1)
            runtime.request_stop()
            assert listing.result(timeout=WAIT_SECONDS) == []
            assert wait_until(lambda: view(runtime, active).finished)
        finally:
            runtime.request_stop()


def test_one_session_cannot_cancel_or_read_another_sessions_job(runtime):
    identity = submit(runtime, LONG_SQL)
    try:
        assert not runtime.dispatch("cancel", (identity,), {}, "different-session")
        with pytest.raises(CdwError) as error:
            runtime.dispatch("job", (identity,), {}, "different-session")
        assert error.value.code is ErrorCode.NOT_FOUND
    finally:
        runtime.dispatch("cancel", (identity,), {}, SESSION)


def test_wire_preset_supports_both_v2_server_formats(tmp_path):
    from helpers import make_preset
    from cdw.domain.contracts import DuplicatePolicy, KeyMatch, WriteMode
    from cdw.domain.serialization import preset_to_dict

    codec = WireCodec()
    preset = make_preset(build_config(tmp_path), memory=True)
    message = codec.encode(preset)
    data = message["fields"]
    assert codec.decode(data["write_mode"]) is WriteMode.REPLACE
    assert "write_mode" not in preset_to_dict(preset)
    data.pop("write_mode")
    assert codec.decode(message) == preset
    data.update(write_mode=codec.encode(WriteMode.APPEND), unique_columns=codec.encode(("role",)),
                key_match=codec.encode(KeyMatch.ANY), duplicate_policy=codec.encode(DuplicatePolicy.IGNORE))
    assert codec.decode(message) == preset
    data["unexpected_setting"] = 1
    with pytest.raises(TypeError):
        codec.decode(message)


def test_wire_mappings_do_not_require_the_receiving_server_to_register_a_nested_type():
    from cdw.domain.parsing import ParseSpec
    from cdw.domain.value_mappings import ValueMapping

    codec = WireCodec()
    rules = (ValueMapping("-", None), ValueMapping("?", "0", "MEM"))
    spec = ParseSpec(value_mappings=rules)
    message = codec.encode(spec)
    legacy = codec.encode(spec)
    legacy["fields"]["value_mappings"] = codec.encode(rules)
    assert codec.decode(legacy) == spec
    assert "value_mappings" not in codec.encode(ParseSpec())["fields"]
    codec._types.pop("cdw.domain.value_mappings.ValueMapping")
    assert codec.decode(message) == spec


@pytest.mark.parametrize("details", [
    "'cdw.domain.value_mappings.ValueMapping'",
    "cdw.domain.value_mapping.ValueMapping",
    "ParseSpec.__init__() got an unexpected keyword argument 'value_mappings'",
])
def test_mapping_incompatibility_detection_is_specific(details):
    from cdw.server.client import ServerClient

    assert ServerClient._unsupported_mappings(details)
    assert not ServerClient._unsupported_mappings("unrelated failure in cdw.domain.value_mappings.ValueMapping")


def test_wire_preserves_sql_values_and_literal_tag_keys():
    codec = WireCodec()
    values = (
        Decimal("123456789012345678901234.123456789"), 2**100, b"\x00\xff",
        date(2026, 11, 17), datetime(2026, 11, 17, 1, tzinfo=timezone.utc), clock_time(12, 30),
        timedelta(days=-2, seconds=1, microseconds=25), uuid4(), None,
        {"$type": "ordinary SQL STRUCT key", "$tuple": [1, 2], "$map": {"nested": 3}},
    )
    left, right = socket.socketpair()
    try:
        codec.send(left, values)
        assert codec.receive(right) == values
    finally:
        left.close()
        right.close()


@pytest.mark.parametrize("length", (0, WireCodec.MAX_MESSAGE_BYTES + 1))
def test_wire_rejects_invalid_frame_size_before_reading_payload(length):
    left, right = socket.socketpair()
    try:
        left.sendall(WireCodec.HEADER.pack(length))
        with pytest.raises(ValueError):
            WireCodec().receive(right)
    finally:
        left.close()
        right.close()


def test_wire_never_imports_a_requested_type():
    with pytest.raises(KeyError):
        WireCodec().decode({"$type": "subprocess.Popen", "fields": {"args": ["unused"]}})


def test_invalid_authentication_never_reads_or_executes_request(tmp_path):
    server = LocalServer(build_config(tmp_path))
    executed = []
    server.runtime = SimpleNamespace(dispatch=lambda *args: executed.append(args))
    client, connection = socket.socketpair()
    client.settimeout(2)
    worker = threading.Thread(target=server._handle, args=(connection,))
    worker.start()
    try:
        server.codec.send(client, {"version": server.codec.VERSION, "token": "incorrect-token"})
        assert client.recv(1) == b""
        assert executed == []
    finally:
        client.close()
        worker.join(timeout=3)
        assert not worker.is_alive()


def test_authentication_has_small_frame_limit(tmp_path):
    server = LocalServer(build_config(tmp_path))
    executed = []
    server.runtime = SimpleNamespace(dispatch=lambda *args: executed.append(args))
    client, connection = socket.socketpair()
    client.settimeout(2)
    worker = threading.Thread(target=server._handle, args=(connection,))
    worker.start()
    try:
        client.sendall(WireCodec.HEADER.pack(LocalServer.AUTH_MAX_BYTES + 1))
        response = server.codec.receive(client)
        assert response["ok"] is False
        assert executed == []
    finally:
        client.close()
        worker.join(timeout=3)
        assert not worker.is_alive()


def test_expired_result_session_releases_tabs_but_preserves_saved_tables(tmp_path, monkeypatch):
    monkeypatch.setattr(Runtime, "SESSION_IDLE_SECONDS", 0.2)
    monkeypatch.setattr(Runtime, "SESSION_CLEANUP_SECONDS", 0.01)
    monkeypatch.setattr(Runtime, "TICK_SECONDS", 0.02)
    runtime = Runtime(build_config(tmp_path))
    try:
        identity = submit(runtime, "SELECT 17 AS value")
        done = wait_until(lambda: (v if (v := view(runtime, identity)).finished else None))
        snapshot = done.result
        from helpers import make_preset
        preset = runtime.service.save_preset(make_preset(runtime.config, memory=True))
        runtime.service.collect(preset.id)
        time.sleep(0.4)
        with pytest.raises(CdwError) as error:
            runtime.service.result_snapshot(snapshot.id)
        assert error.value.code is ErrorCode.NOT_FOUND
        result = runtime.service.query_workspace(None, "SELECT count(*) FROM memory.source.host_inventory")
        assert result.result.rows == ((5,),)
        runtime.service.release_result(result.id)
    finally:
        runtime.close()


def finished_snapshot(runtime, sql="SELECT 1"):
    identity = submit(runtime, sql)
    wait_until(lambda: view(runtime, identity).finished)
    snapshot = view(runtime, identity).result
    runtime.dispatch("forget_job", (identity,), {}, SESSION)
    return snapshot


def test_query_batches_preserve_values_order_and_legacy_response(runtime, monkeypatch):
    monkeypatch.setattr(responses, "MAX_BATCH_ROWS", 2)
    identity = submit(runtime, "SELECT i, DATE '2026-12-22', NULL, 1.23 FROM range(5) t(i) ORDER BY i")
    wait_until(lambda: view(runtime, identity).finished)
    job = view(runtime, identity)
    assert job.state == JobState.SUCCEEDED
    codec = WireCodec()
    request = {"chunked_response": True}
    left, right = socket.socketpair()
    with left, right:
        right.settimeout(2)
        responses.send_response(codec, left, request, job)
        assert codec.receive(right, chunked=True) == {"ok": True, "result": job}
        request["row_batches"] = True
        responses.send_response(codec, left, request, job)
        reply = responses.receive_response(codec, right)
        assert reply["row_count"] == 5
        assert reply["result"] == job
        responses.send_response(codec, left, request, job)
        cancel = threading.Event()
        cancel.set()
        with pytest.raises(CdwError) as exc:
            responses.receive_response(codec, right, cancel)
        assert exc.value.code == ErrorCode.CANCELLED


def test_query_batches_reject_inconsistent_rows(runtime):
    identity = submit(runtime, "SELECT 1")
    wait_until(lambda: view(runtime, identity).finished)
    job = view(runtime, identity)
    codec = WireCodec()
    left, right = socket.socketpair()
    with left, right:
        right.settimeout(2)
        codec.send(left, {"ok": True, "result": responses._with_rows(job, ()), "row_count": 1})
        codec.send(left, ((1, 2),))
        with pytest.raises(CdwError) as exc:
            responses.receive_response(codec, right)
        assert exc.value.code == ErrorCode.INTERNAL


def test_release_failure_preserves_ownership_and_close_retries(runtime, monkeypatch):
    first, second, third = [finished_snapshot(runtime) for _ in range(3)]
    original = runtime.service.release_result
    failed = set()

    def transient(identifier):
        if identifier in (first.id, second.id) and identifier not in failed:
            failed.add(identifier)
            raise CdwError(ErrorCode.STORAGE_FAILED)
        original(identifier)

    monkeypatch.setattr(runtime.service, "release_result", transient)
    with pytest.raises(CdwError):
        runtime.dispatch("service.release_result", (first.id,), {}, SESSION)
    runtime.dispatch("service.release_result", (first.id,), {}, SESSION)
    runtime.close_session(SESSION)
    with pytest.raises(CdwError):
        runtime.service.result_snapshot(third.id)
    runtime.close_session(SESSION)
    for snapshot in (first, second):
        with pytest.raises(CdwError):
            runtime.service.result_snapshot(snapshot.id)


def test_oversized_response_drops_only_undelivered_snapshot(runtime):
    kept = finished_snapshot(runtime)
    server = LocalServer(runtime.config)
    server.runtime = runtime
    server.codec.MAX_MESSAGE_BYTES = 2048
    for _ in range(2):
        identity = submit(runtime, "SELECT repeat('x', 4096)")
        wait_until(lambda: view(runtime, identity).finished)
        snapshot_id = view(runtime, identity).result.id
        client, connection = socket.socketpair()
        with client:
            client.settimeout(3)
            server.codec.send(client, {"version": server.codec.VERSION, "token": server.token})
            server.codec.send(client, {"method": "job", "session": SESSION, "arguments": (identity,)})
            server._handle(connection)
            response = server.codec.receive(client)
            assert not response["ok"] and response["details"] == server.codec.RESULT_LIMIT
        runtime.dispatch("forget_job", (identity,), {}, SESSION)
        with pytest.raises(CdwError) as error:
            runtime.service.result_snapshot(snapshot_id)
        assert error.value.code is ErrorCode.NOT_FOUND
        assert runtime.service.result_snapshot(kept.id).rows == ((1,),)


def test_snapshot_job_holds_selected_rows_until_completion(runtime, monkeypatch):
    snapshot = finished_snapshot(runtime, "SELECT i FROM range(3) t(i)")
    entered, proceed = threading.Event(), threading.Event()
    observed = []
    original = runtime.service.result_snapshot

    def blocked(identifier, indices):
        entered.set()
        assert proceed.wait(5)
        return original(identifier, indices)

    def run(task, result, cancel):
        observed.append(result.rows)

    monkeypatch.setattr(runtime.service, "result_snapshot", blocked)
    monkeypatch.setattr(runtime.tasks, "get_task", lambda key: SimpleNamespace(requires_input=True))
    monkeypatch.setattr(runtime.tasks, "run_definition", run)
    args = ("run_result_task", (snapshot.id, "task", (2, 0, 2)), {})
    with pytest.raises(CdwError) as error:
        runtime.dispatch("submit", args, {}, "another-session")
    assert error.value.code is ErrorCode.NOT_FOUND
    runtime.dispatch("submit", args, {}, SESSION)
    try:
        assert entered.wait(3)
        runtime.close_session(SESSION)
        assert original(snapshot.id).rows == ((0,), (1,), (2,))
    finally:
        proceed.set()
    wait_until(lambda: observed)
    assert observed == [((2,), (0,), (2,))]

    def released():
        try:
            original(snapshot.id)
        except CdwError as exc:
            return exc.code is ErrorCode.NOT_FOUND
        return False

    wait_until(released)


def test_abandoned_job_cannot_retain_unreceived_result(runtime):
    identifier = submit(runtime, "SELECT 10")
    wait_until(lambda: view(runtime, identifier).finished)
    key = view(runtime, identifier).result.id
    runtime.dispatch("forget_job", (identifier,), {"received": False}, SESSION)
    with pytest.raises(CdwError):
        runtime.service.result_snapshot(key)


@pytest.fixture
def scheduler(tmp_path):
    server = Runtime(build_config(tmp_path), scheduler=True)
    try:
        yield server
    finally:
        server.close()


def test_dashboard_omits_command_environments_and_output_logs(scheduler):
    runtime = scheduler
    from helpers import make_preset
    from cdw.domain.schedules import WorkflowDefinition, WorkflowRunState

    preset = runtime.service.save_preset(make_preset(runtime.config, memory=True))
    runtime.schedules.save_workflow(WorkflowDefinition("flow", "test", preset.id, None))
    request = runtime.schedules.create_manual_run("flow")
    runtime.schedules.finish_run(request.id, WorkflowRunState.SUCCEEDED, stdout="x" * 65536, stderr="diagnostic")
    status, (_, history, _, presets, _) = runtime.dispatch("schedule_dashboard", (100,), {}, SESSION)
    assert status["running"] and presets == {preset.id: preset.name}
    assert len(history) == 1 and not history[0].stdout and not history[0].stderr
    assert runtime.schedules.get_run(history[0].id).stdout == "x" * 65536
    assert runtime._operations is None


def test_workspace_only_binds_interactive_operations(runtime):
    assert runtime._scheduler is None
    assert runtime.schedules is None
    assert set(runtime._operations._handlers) == RemoteApi.JOB_OPERATIONS


@pytest.mark.parametrize("saving", [False, True])
def test_cancel_and_write_have_a_single_commit_boundary(runtime, monkeypatch, saving):
    from cdw.domain.contracts import CommandOutput, RunState
    from helpers import make_preset

    service = runtime.service
    preset = service.save_preset(make_preset(runtime.config, memory=True))
    monkeypatch.setattr(service._runner, "run", lambda *args: CommandOutput(b'[{"v":42}]', b"", 0))
    entered, proceed = threading.Event(), threading.Event()
    stage, write = service.metadata.set_stage, service._store.write
    writes = []

    def pause():
        entered.set()
        assert proceed.wait(WAIT_SECONDS)

    def gated_stage(run_id, state):
        if state is RunState.SAVING and not saving:
            pause()
        stage(run_id, state)

    def gated_write(*args):
        writes.append(args)
        if saving:
            pause()
        return write(*args)

    monkeypatch.setattr(service.metadata, "set_stage", gated_stage)
    monkeypatch.setattr(service._store, "write", gated_write)
    identity = runtime.dispatch("submit", ("collect", (preset.id,), {}), {}, SESSION)
    try:
        assert entered.wait(WAIT_SECONDS)
        assert runtime.dispatch("cancel", (identity,), {}, SESSION) is (not saving)
    finally:
        proceed.set()
    wait_until(lambda: view(runtime, identity).finished)
    assert view(runtime, identity).state is (JobState.SUCCEEDED if saving else JobState.CANCELLED)
    assert service.list_runs()[0].state is (RunState.SUCCEEDED if saving else RunState.CANCELLED)
    assert len(writes) == int(saving)
    assert bool(service.list_tables(preset.id)) is saving


def test_delayed_result_retry_does_not_block_schedule_claims(tmp_path, monkeypatch):
    from cdw.domain.contracts import CommandOutput
    from cdw.domain.schedules import WorkflowDefinition, TriggerSpec, TriggerKind, ScheduleDefinition, WorkflowRunState
    from helpers import make_preset

    monkeypatch.setattr(Runtime, "SESSION_CLEANUP_SECONDS", 0.02)
    monkeypatch.setattr(Runtime, "TICK_SECONDS", 0.01)
    server = Runtime(build_config(tmp_path), scheduler=True)
    blocked, proceed = threading.Event(), threading.Event()
    try:
        preset = server.service.save_preset(make_preset(server.config, memory=True))
        server.schedules.save_workflow(WorkflowDefinition("flow", "wf", preset.id, None))
        monkeypatch.setattr(server.service._runner, "run", lambda *args: CommandOutput(b'[{"x":1}]', b"", 0))
        snapshot = server.service.query_workspace(None, "SELECT 1")
        server._results.register("scheduler", snapshot.id)
        original = server.service.release_result
        attempts = []

        def delayed(key):
            attempts.append(key)
            if len(attempts) == 1:
                raise OSError("transient")
            blocked.set()
            assert proceed.wait(WAIT_SECONDS)
            original(key)

        monkeypatch.setattr(server.service, "release_result", delayed)
        server._results.discard(snapshot.id)
        assert blocked.wait(WAIT_SECONDS)
        at = (datetime.now(timezone.utc) + timedelta(milliseconds=150)).isoformat()
        server.schedules.save_schedule(ScheduleDefinition("tick", "schedule", "flow",
            TriggerSpec(TriggerKind.ONCE, at=at), misfire_grace_seconds=3))
        wait_until(lambda: server.schedules.list_runs() and server.schedules.list_runs()[0].finished_at)
        assert server.schedules.list_runs()[0].state is WorkflowRunState.SUCCEEDED
        assert attempts == [snapshot.id, snapshot.id]
    finally:
        proceed.set()
        server.close()


def test_history_pressure_and_expiry_preserve_open_tabs(runtime, monkeypatch):
    monkeypatch.setattr(runtime._queue, "_retained", 3)
    kept = finished_snapshot(runtime)
    pending = submit(runtime, "SELECT 2")
    wait_until(lambda: not runtime.status()["active_runs"])
    for _ in range(5):
        runtime._queue.submit("workflow", lambda *_: "done", "scheduler")
        wait_until(lambda: not runtime.status()["active_runs"])
    offered = view(runtime, pending)
    assert offered.result.result.rows == ((2,),)
    unseen = submit(runtime, "SELECT 3")
    wait_until(lambda: not runtime.status()["active_runs"])
    key, = set(runtime._results._owners) - {kept.id, offered.result.id}
    runtime._queue.expire_unclaimed(time.monotonic())
    with pytest.raises(CdwError):
        view(runtime, unseen)
    with pytest.raises(CdwError):
        runtime.service.result_snapshot(key)
    assert runtime.service.result_snapshot(kept.id).rows == ((1,),)
    assert runtime.service.result_snapshot(offered.result.id).rows == ((2,),)


def test_eviction_during_failed_send_releases_only_undelivered_data(runtime, monkeypatch):
    monkeypatch.setattr(runtime._queue, "_retained", 1)
    kept = finished_snapshot(runtime)
    job = submit(runtime, "SELECT 2")
    wait_until(lambda: view(runtime, job).finished)
    offered = view(runtime, job)
    submit(runtime, "SELECT 3")
    wait_until(lambda: not runtime.status()["active_runs"])
    with pytest.raises(CdwError):
        view(runtime, job)
    runtime.delivery_failed(offered, SESSION)
    with pytest.raises(CdwError):
        runtime.service.result_snapshot(offered.result.id)
    unclaimed, = set(runtime._results._owners) - {kept.id}
    submit(runtime, "SELECT 4")
    wait_until(lambda: unclaimed not in runtime._results._owners)
    assert runtime.service.result_snapshot(kept.id).rows == ((1,),)


def test_result_task_choices_expose_only_identity_and_input_requirement(runtime):
    import sys
    from cdw.domain.tasks import TaskDefinition, TaskInputFormat

    for fmt in TaskInputFormat:
        args = ("-V",) if fmt is TaskInputFormat.NONE else ("{input}",)
        runtime.tasks.save_task(TaskDefinition(fmt.value, fmt.name, sys.executable, args, None,
            {"SECRET": "private"}, fmt, ",", runtime.config.execution_policy))
    assert runtime.dispatch("tasks.result_task_choices", (), {}, SESSION) == [
        (fmt.value, fmt.name, fmt is not TaskInputFormat.NONE) for fmt in sorted(TaskInputFormat, key=lambda f: f.name)]


def test_forgetting_before_a_single_poll_cannot_leak_a_result(runtime):
    job = submit(runtime, "SELECT 42")
    wait_until(lambda: not runtime.status()["active_runs"])
    key, = runtime._results._owners
    runtime.dispatch("forget_job", (job,), {}, SESSION)
    with pytest.raises(CdwError):
        runtime.service.result_snapshot(key)


def test_running_non_interruptible_action_rejects_cancel(runtime):
    entered, release = threading.Event(), threading.Event()

    def copy(cancel, progress):
        entered.set()
        assert release.wait(WAIT_SECONDS)
        return "done"

    job = runtime._queue.submit("copy_result", copy, SESSION)
    try:
        assert entered.wait(WAIT_SECONDS)
        assert not runtime.dispatch("cancel", (job,), {}, SESSION)
    finally:
        release.set()
    wait_until(lambda: view(runtime, job).finished)
    assert view(runtime, job).state is JobState.SUCCEEDED


def test_scalar_encoding_preserves_special_floats_and_enum_identity():
    codec = WireCodec()
    values = (1, 1.25, True, None, "x", JobState.RUNNING, math.inf, -math.inf, math.nan)
    decoded = codec.decode(codec.encode(values))
    assert decoded[:-1] == values[:-1]
    assert decoded[5] is JobState.RUNNING and math.isnan(decoded[-1])


def test_chunked_command_responses_keep_auth_and_request_bounds():
    codec = WireCodec()
    codec.MAX_MESSAGE_BYTES = 64
    output = {"stdout": "가나다" * 200, "stderr": "x" * 200}
    left, right = socket.socketpair()
    try:
        with pytest.raises(ValueError):
            codec.send(left, output)
        codec.send(left, output, chunked=True)
        assert codec.receive(right, chunked=True) == output
        left.sendall(codec.HEADER.pack(0))
        with pytest.raises(ValueError):
            codec.receive(right, chunked=True, max_bytes=32)
    finally:
        left.close()
        right.close()
