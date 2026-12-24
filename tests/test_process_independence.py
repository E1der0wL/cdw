"""Desktop, CLI memory and scheduled runs share definitions, never live tables."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import threading

import pytest

from cdw.config import build_config
from cdw.desktop import DesktopService
from cdw.domain.contracts import CdwError, ErrorCode, OutputFormat, RunState
from cdw.domain.parsing import ParseSpec
from cdw.domain.value_mappings import ValueMapping
from cdw.server.client import RemoteApplicationService, ServerClient, WorkspaceClient
from helpers import make_preset


def test_mapping_save_and_sql_never_use_ipc(tmp_path, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Interactive operations must not call the scheduler or CLI workspace")

    monkeypatch.setattr(ServerClient, "call", forbidden)
    config = build_config(tmp_path)
    service = DesktopService(config)
    try:
        service.recover()
        initial = service.save_preset(replace(make_preset(config, memory=True), output_format=OutputFormat.CSV,
            arguments=("-c", "print('id,state\\n1,RUN\\n2,-')"), parsing=ParseSpec(default_rules=True)))
        preview = service.preview(initial)
        edited = replace(initial, parsing=replace(initial.parsing, value_mappings=(ValueMapping("-", None),)))
        assert service.reinterpret(edited, preview).rows == ((1, "RUN"), (2, None))
        service.save_preset(edited)
        service.collect(edited.id)
        assert service.query(edited.id, f"SELECT * FROM {edited.qualified_table}").rows == ((1, "RUN"), (2, None))
        service.save_appearance(service.load_appearance())
    finally:
        service.close()
    reopened = DesktopService(config)
    try:
        assert reopened.get_preset(edited.id) == edited
        assert reopened.workspace_tables() == []
    finally:
        reopened.close()
    assert not ServerClient(config).endpoint.path.exists()
    assert not WorkspaceClient(config).endpoint.path.exists()


def test_independent_processes_keep_local_snapshots_and_reject_wrong_requests(tmp_path):
    config = build_config(tmp_path)
    desktop = DesktopService(config)
    scheduler, workspace = ServerClient(config), WorkspaceClient(config)
    cli = None
    try:
        preset = desktop.save_preset(make_preset(config, memory=True))
        desktop.collect(preset.id)
        sql = f"SELECT count(*) FROM {preset.qualified_table}"
        tab = desktop.query_workspace(preset.id, sql)
        cli = RemoteApplicationService(config)
        assert not scheduler.status()["running"]
        assert cli.get_preset(preset.id) == preset
        assert cli.workspace_tables() == []
        cli.collect(preset.id)
        desktop.execute_change(preset.id, f"DELETE FROM {preset.qualified_table}")
        assert desktop.query(preset.id, sql).rows == ((0,),)
        assert cli.query(preset.id, sql).rows == ((5,),)
        assert scheduler.start()["pid"] != workspace.status()["pid"]
        for client, method in ((scheduler, "service.list_presets"), (scheduler, "submit"),
                               (workspace, "run_workflow")):
            with pytest.raises(CdwError) as error:
                client.call(method)
            assert error.value.code == ErrorCode.NOT_FOUND
        scheduler.stop()
        assert cli.query(preset.id, sql).rows == ((5,),)
        scheduler.start()
        cli.close()
        workspace.stop()
        assert scheduler.status()["running"]
        assert desktop.result_snapshot(tab.id).rows == ((5,),)
        assert desktop.query(preset.id, sql).rows == ((0,),)
        desktop.release_result(tab.id)
        desktop.close()
        assert scheduler.status()["running"]
    finally:
        desktop.close()
        if cli:
            cli.close()
        workspace.stop()
        scheduler.stop()


def test_scheduler_startup_does_not_interrupt_a_live_desktop_collection(tmp_path):
    config = build_config(tmp_path)
    desktop = DesktopService(config)
    scheduler = ServerClient(config)
    entered, release = threading.Event(), threading.Event()

    def pause(progress):
        if progress.state == RunState.RUNNING:
            entered.set()
            assert release.wait(30)

    try:
        preset = desktop.save_preset(make_preset(config, memory=True))
        with ThreadPoolExecutor(1) as pool:
            result = pool.submit(desktop.collect, preset.id, on_progress=pause)
            try:
                assert entered.wait(5)
                scheduler.start()
                assert desktop.list_runs()[0].state == RunState.RUNNING
                scheduler.stop()
            finally:
                release.set()
            assert result.result(timeout=10).total_rows == 5
        assert desktop.list_runs()[0].state == RunState.SUCCEEDED
    finally:
        scheduler.stop()
        desktop.close()
