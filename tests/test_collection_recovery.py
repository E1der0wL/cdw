from unittest.mock import patch

import pytest

from cdw.application.service import ApplicationService
from cdw.config import build_config
from cdw.domain.contracts import CdwError, ErrorCode, RunState
from helpers import make_preset


@pytest.fixture
def service(tmp_path):
    app = ApplicationService(build_config(tmp_path))
    try:
        yield app
    finally:
        app.close()


def test_retry_only_journal_after_commit(service):
    preset = service.save_preset(make_preset(service.config))
    finish = service.metadata.finish_run
    calls = []

    def unreliable(*args, **kwargs):
        calls.append(args)
        if len(calls) == 1:
            raise CdwError(ErrorCode.STORAGE_FAILED)
        finish(*args, **kwargs)

    with patch.object(service.metadata, "finish_run", unreliable):
        result = service.collect(preset.id)
    assert len(calls) == 2 and calls[0] == calls[1]
    assert len(service.list_runs()) == 1
    assert service.run_details(result.run_id).state is RunState.SUCCEEDED


def test_pending_commit_is_reconciled_without_rerunning(service):
    preset = service.save_preset(make_preset(service.config))
    with patch.object(service.metadata, "finish_run", side_effect=CdwError(ErrorCode.STORAGE_FAILED)):
        result = service.collect(preset.id)
    assert result.stderr
    assert service.run_details(result.run_id).state is RunState.SAVING
    assert service._store.committed(preset.storage, result.run_id) is not None
    service.recover()
    assert service._store.committed(preset.storage, result.run_id) is None
    service.recover()
    run, = service.list_runs()
    assert run.state is RunState.SUCCEEDED and run.row_count == result.inserted_rows


def test_lost_memory_session_does_not_prove_success_or_failure(service):
    preset = service.save_preset(make_preset(service.config))
    service.metadata.start_run("lost", preset, "2026-01-01T00:00:00Z")
    service.metadata.set_stage("lost", RunState.SAVING)
    service.recover()
    assert service.run_details("lost").state is RunState.UNCONFIRMED


def test_failure_after_transaction_uses_receipt(service):
    preset = service.save_preset(make_preset(service.config))
    write = service._store.write

    def late_failure(*args):
        write(*args)
        raise CdwError(ErrorCode.STORAGE_FAILED)

    with patch.object(service._store, "write", side_effect=late_failure) as writer:
        result = service.collect(preset.id)
    writer.assert_called_once()
    assert result.inserted_rows > 0
    assert service.run_details(result.run_id).state == RunState.SUCCEEDED


def test_receipt_read_failure_keeps_recovery_retryable(service):
    preset = service.save_preset(make_preset(service.config))
    with patch.object(service.metadata, "finish_run", side_effect=CdwError(ErrorCode.STORAGE_FAILED)):
        result = service.collect(preset.id)
    with patch.object(service._store, "committed", side_effect=CdwError(ErrorCode.STORAGE_FAILED)):
        service.recover()
    assert service.run_details(result.run_id).state == RunState.SAVING
    service.recover()
    assert service.run_details(result.run_id).state == RunState.SUCCEEDED


def test_write_and_receipt_errors_do_not_record_a_false_failure(service):
    preset = service.save_preset(make_preset(service.config))
    write = service._store.write

    def late_failure(*args):
        write(*args)
        raise CdwError(ErrorCode.STORAGE_FAILED)

    with (patch.object(service._store, "write", side_effect=late_failure),
          patch.object(service._store, "committed", side_effect=CdwError(ErrorCode.STORAGE_FAILED)),
          pytest.raises(CdwError) as caught):
        service.collect(preset.id)
    assert caught.value.code is ErrorCode.STORAGE_FAILED
    run, = service.list_runs()
    assert run.state is RunState.SAVING
    service.recover()
    assert service.run_details(run.id).state is RunState.SUCCEEDED


@pytest.mark.parametrize("exit_code", [0, 1])
def test_one_off_arguments_and_echoed_diagnostics_stay_out_of_history(service, exit_code):
    from dataclasses import replace

    program = ("import sys; print(sys.argv[-1], file=sys.stderr); print('[{\"ok\":1}]'); "
               f"sys.exit({exit_code})")
    preset = service.save_preset(replace(make_preset(service.config), arguments=("-c", program)))
    marker = "sample-once-8173"
    if exit_code:
        with pytest.raises(CdwError) as error:
            service.collect(preset.id, extra_arguments=(marker,))
        assert marker in error.value.details
    else:
        result = service.collect(preset.id, extra_arguments=(marker,))
        assert marker in result.stderr
    with service.database.connect() as db:
        row = db.execute("SELECT * FROM runs").fetchone()
        assert marker not in str(dict(row))
        assert row["preset_snapshot"] == "{}"


def test_history_retention_only_removes_finished_records(service):
    from cdw.infrastructure.task_history import TaskHistory

    history = TaskHistory(service.database)
    policy = service.history_retention
    assert policy.limit() == 0
    with service.database.connect() as db:
        db.executemany("""INSERT INTO runs (id,preset_id,preset_name,state,started_at,finished_at,
                       storage_key,table_name,preset_snapshot) VALUES (?, 'p', 'n', ?, 't', ?, 's', 't','{}')""",
                       [('pending', 'saving', None), ('unknown', RunState.UNCONFIRMED.value, 't')] +
                       [(str(n), 'succeeded', 't') for n in range(1001)])
        db.executemany("""INSERT INTO workflow_runs (id,workflow_id,workflow_name,scheduled_at,state,finished_at)
                       VALUES (?, 'w', 'n', 't', ?, ?)""",
                       [('active', 'running', None)] + [(str(n), 'succeeded', 't') for n in range(1001)])
        db.executemany("""INSERT INTO task_history (task_id,started,scheduled,state,seconds,error)
                       VALUES (?, 't', 0, 'ok', 1, '')""", [(str(n),) for n in range(1001)])
    with history.record('extra'):
        pass
    with service.database.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM task_history").fetchone()[0] == 1002
    policy.save(1000)
    assert policy.limit() == 1000
    with history.record('last'):
        pass
    with service.database.connect() as db:
        assert {r[0] for r in db.execute("SELECT id FROM runs")} == {'pending', 'unknown', *map(str, range(1, 1001))}
        assert {r[0] for r in db.execute("SELECT id FROM workflow_runs")} == {'active', *map(str, range(1, 1001))}
        assert {r[0] for r in db.execute("SELECT task_id FROM task_history")} == {'last', 'extra', *map(str, range(3, 1001))}


def test_receipt_cleanup_failure_does_not_repeat_a_committed_command(service):
    preset = service.save_preset(make_preset(service.config))
    with patch.object(service._store, "release_receipt", side_effect=RuntimeError("worker stopped")), \
            patch.object(service._runner, "run", wraps=service._runner.run) as execute:
        result = service.collect(preset.id)
        service.recover()
    execute.assert_called_once()
    assert service.run_details(result.run_id).state is RunState.SUCCEEDED
