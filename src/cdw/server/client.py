"""Local RPC client and public facades consumed by GUI and CLI."""

from __future__ import annotations

from functools import cached_property
import threading
import time
from uuid import uuid4

from cdw.domain.contracts import CdwError, ErrorCode
from cdw.domain.execution import JobState
from cdw.domain.remote import RemoteApi
from cdw.domain.workspace import DEFAULT_EXPORT_DELIMITER
from cdw.infrastructure.server_wire import WireCodec
from cdw.i18n import tr
from cdw.server.endpoint import ServerEndpoint, WorkspaceEndpoint
from cdw.server.responses import receive_response


class ServerClient:
    ENDPOINT = ServerEndpoint
    POLL_SECONDS = 0.1
    HEALTH_TIMEOUT_SECONDS = 1
    STOP_TIMEOUT_SECONDS = 30
    HEARTBEAT_SECONDS = 30

    def __init__(self, config):
        self.config = config
        self.session = str(uuid4())
        self.endpoint = self.ENDPOINT(config)
        self.codec = WireCodec()
        self.detached = threading.Event()
        self._heartbeat_thread = None

    def call(self, method, *arguments, _cancel=None, **keywords):
        descriptor = self.endpoint.read()
        try:
            timeout = self.HEALTH_TIMEOUT_SECONDS if method in ("status", "stop", "close_session", "heartbeat") else None
            with self.endpoint.connect(descriptor, timeout=timeout) as connection:
                self.codec.send(connection, {"version": self.codec.VERSION, "token": descriptor["token"]})
                self.codec.send(connection, {"session": self.session, "method": method,
                                             "arguments": arguments, "keywords": keywords, "chunked_response": True,
                                             "row_batches": method == "job"})
                try:
                    response = receive_response(self.codec, connection, _cancel)
                except (TypeError, KeyError) as error:
                    raise CdwError(ErrorCode.INTERNAL, tr("server.incompatible_response")) from error
        except (OSError, ValueError, KeyError) as error:
            raise CdwError(ErrorCode.INTERNAL, tr("server.connection_failed").format(details=str(error))) from error
        if not response["ok"]:
            code = ErrorCode(response["error_code"])
            details = response["details"]
            if code is ErrorCode.INTERNAL and self._unsupported_mappings(details):
                details = tr("server.incompatible_mappings")
            raise CdwError(code, details)
        return response["result"]

    @staticmethod
    def _unsupported_mappings(details):
        # Earlier servers may reject either the nested class or the ParseSpec field.
        return isinstance(details, str) and (
            details.strip("'\"") in ("cdw.domain.value_mapping.ValueMapping", "cdw.domain.value_mappings.ValueMapping")
            or ("ParseSpec" in details and "unexpected keyword argument 'value_mappings'" in details)
        )

    def status(self):
        try:
            return self.call("status")
        except CdwError:
            return {"running": False, "pid": None, "started_at": None,
                    "data_directory": str(self.config.data_directory), "active_runs": 0}

    def start(self):
        self.endpoint.ensure_running(self.status)
        return self.status()

    def stop(self):
        """Wait for endpoint removal: memory and the profile lock are released."""
        status = self.status()
        if not status["running"] and status["pid"] is None:
            return status
        descriptor = self.endpoint.read()
        self.call("stop")
        deadline = time.monotonic() + self.STOP_TIMEOUT_SECONDS
        while time.monotonic() < deadline:
            try:
                current = self.endpoint.read()
            except CdwError:
                return self.status()
            if current.get("token") != descriptor.get("token"):
                return self.status()
            time.sleep(self.POLL_SECONDS)
        raise CdwError(ErrorCode.INTERNAL, tr("server.stop_timeout"))

    def run(self, operation, *arguments, cancel=None, on_progress=None, **keywords):
        if self.detached.is_set():
            raise CdwError(ErrorCode.CANCELLED, tr("server.disconnected"))
        identifier = self.call("submit", operation, arguments, keywords)
        previous = None
        received = False
        cancel_sent = False
        try:
            while not self.detached.is_set():
                if cancel is not None and cancel.is_set() and not cancel_sent:
                    cancel_sent = self.call("cancel", identifier)
                view = self.call("job", identifier, _cancel=cancel)
                if view.progress != previous:
                    previous = view.progress
                    if on_progress and previous is not None:
                        on_progress(previous)
                if view.finished:
                    received = True
                    if view.state is JobState.SUCCEEDED:
                        return view.result
                    raise CdwError(ErrorCode(view.error_code), view.error_details)
                self.detached.wait(self.POLL_SECONDS)
            raise CdwError(ErrorCode.CANCELLED, tr("server.disconnected"))
        finally:
            if not self.detached.is_set():
                try:
                    self.call("forget_job", identifier, received=received)
                except CdwError:
                    pass

    def close(self):
        self.detached.set()
        try:
            self.call("close_session")
        except CdwError:
            pass

    def retain_session(self):
        """Keep a remote client's session alive until it exits or disconnects."""
        if self._heartbeat_thread is None:
            self._heartbeat_thread = threading.Thread(target=self._heartbeat, name="cdw-client-lease", daemon=True)
            self._heartbeat_thread.start()

    def _heartbeat(self):
        while not self.detached.wait(self.HEARTBEAT_SECONDS):
            try:
                self.call("heartbeat")
            except CdwError:
                pass


class WorkspaceClient(ServerClient):
    ENDPOINT = WorkspaceEndpoint


class RemoteTaskService:
    def __init__(self, config, client):
        self.config = config
        self.client = client

    @cached_property
    def _local(self):
        from cdw.application.tasks import TaskService
        return TaskService(self.config)

    def _standalone(self):
        # Choose before dispatch. Never retry an action after a lost RPC reply.
        return not self.client.detached.is_set() and not self.client.endpoint.path.exists()

    def _call(self, method, *args):
        if self._standalone():
            return getattr(self._local, method)(*args)
        return self.client.call("tasks." + method, *args)

    def preset_choices(self):
        if self._standalone():
            return self._local.preset_choices()
        return self.client.call("service.preset_choices")

    def database_tables(self, path):
        if self._standalone():
            return self._local.database_tables(path)
        return self.client.run("database_tables", str(path))

    def list_tasks(self):
        return self._call("list_tasks")

    def preview_plan(self, plan, refresh=False, *, cancel=None, source_index=0, schema_only=False):
        if self._standalone():
            return self._local.preview_plan(plan, refresh, source_index, schema_only, cancel=cancel)
        return self.client.run("preview_plan", plan, refresh, source_index, schema_only, cancel=cancel)

    def clear_preview(self):
        if "_local" in self.__dict__:
            self._local.clear_preview()
        if not self._standalone():
            self.client.call("clear_preview")

    def result_task_choices(self):
        return self._call("result_task_choices")

    def task_choices(self):
        return self._call("task_choices")

    def get_task(self, task_id):
        return self._call("get_task", task_id)

    def save_task(self, task):
        return self._call("save_task", task)

    def delete_task(self, task_id):
        return self._call("delete_task", task_id)

    def run_task(self, task_id, result=None, cancel=None, *, context=None, progress=None):
        if self._standalone():
            return self._local.run_task(task_id, result, cancel, context=context, progress=progress)
        return self.client.run("run_task", task_id, result, cancel=cancel, context=context, on_progress=progress)


class RemoteSchedulingService:

    def __init__(self, client):
        self.client = client

    def __getattr__(self, name):
        if name not in RemoteApi.SCHEDULE_METHODS:
            raise AttributeError(name)
        return lambda *args, **kwargs: self.client.call(f"schedules.{name}", *args, **kwargs)

    def dashboard(self, limit):
        try:
            return self.client.call("schedule_dashboard", limit)
        except CdwError:
            status = self.client.status()
            if status["running"]:
                raise
            return status, None

    def server_status(self):
        return self.client.status()

    def start_server(self):
        return self.client.start()

    def stop_server(self):
        return self.client.stop()

    def run_workflow(self, workflow_id):
        return self.client.call("run_workflow", workflow_id)


class RemoteApplicationService:
    """Headless workspace client. The desktop uses DesktopService directly."""

    def __init__(self, config, *, start=True):
        self.config = config
        self.client = WorkspaceClient(config)
        self._query_lock = threading.Lock()
        self._queries = []
        self.tasks = RemoteTaskService(config, self.client)
        self.schedules = RemoteSchedulingService(ServerClient(config))
        if start:
            self.client.start()
        self.client.retain_session()

    def __getattr__(self, name):
        if name not in RemoteApi.SERVICE_METHODS:
            raise AttributeError(name)
        return lambda *args, **kwargs: self.client.call(f"service.{name}", *args, **kwargs)

    def recover(self):
        # The CLI workspace reconciles interrupted runs at startup.
        if not self.client.status()["running"]:
            raise CdwError(ErrorCode.INTERNAL, tr("cli.workspace.unavailable"))

    def collect(self, preset_id, cancel=None, on_progress=None, **options):
        return self.client.run("collect", preset_id, cancel=cancel, on_progress=on_progress, **options)

    def preview(self, preset, cancel=None):
        return self.client.run("preview", preset, cancel=cancel)

    @cached_property
    def _preview_reader(self):
        # Cached stdout already resides on the client. No second RPC or command.
        from cdw.application.preview import PreviewReader
        from cdw.infrastructure.parsers import OutputParser
        return PreviewReader(OutputParser(), self.config.query_policy.preview_rows)

    def reinterpret(self, preset, previous):
        return self._preview_reader.reinterpret(preset, previous)

    def _query(self, operation, preset_id, sql, cancel):
        token = cancel if cancel is not None else threading.Event()
        with self._query_lock:
            self._queries.append(token)
        try:
            if token.is_set():
                raise CdwError(ErrorCode.CANCELLED)
            return self.client.run(operation, preset_id, sql, cancel=token)
        finally:
            with self._query_lock:
                self._queries.remove(token)

    def query(self, preset_id, sql, cancel=None):
        return self._query("query", preset_id, sql, cancel)

    def query_workspace(self, preset_id, sql, cancel=None):
        return self._query("query_workspace", preset_id, sql, cancel)

    def pivot_result(self, snapshot_id, indices, step, cancel=None):
        return self.client.run("pivot_result", snapshot_id, indices, step, cancel=cancel)

    def clipboard(self, snapshot_id, row_indices=None):
        try:
            return self.client.run("clipboard", snapshot_id, row_indices=row_indices)
        except CdwError as error:
            if error.details != WireCodec.RESULT_LIMIT:
                raise
            # Each representation can still fit separately.
            return (self.copy_result(snapshot_id, "text", row_indices),
                    self.copy_result(snapshot_id, "html", row_indices))

    def run_result_task(self, task_id, snapshot_id, row_indices, cancel):
        return self.client.run("run_result_task", snapshot_id, task_id, row_indices, cancel=cancel)

    def copy_result(self, snapshot_id, format, row_indices=None):
        return self.client.run("copy_result", snapshot_id, format, row_indices=row_indices)

    def export_result(self, snapshot_id, path, format, delimiter=DEFAULT_EXPORT_DELIMITER, row_indices=None):
        return self.client.run("export_result", snapshot_id, path, format, delimiter=delimiter, row_indices=row_indices)

    def save_database(self, snapshot_id, path, name, mode, row_indices=None, keys=None):
        return self.client.run("save_database", snapshot_id, str(path), name, mode, row_indices, keys=keys)

    def database_tables(self, path):
        return self.client.run("database_tables", str(path))

    def run_source_task(self, task_id, *, preset_id=None, path=None, table=None, cancel=None, parameters=None):
        return self.client.run("run_source_task", task_id, preset_id, str(path) if path else None, table, cancel=cancel, parameters=parameters)

    def save_edits(self, snapshot_id, edits):
        return self.client.run("save_edits", snapshot_id, edits)

    def execute_change(self, preset_id, sql):
        return self.client.run("execute_change", preset_id, sql)

    def interrupt_query(self, cancel=None):
        # Only this client's wait loop sends cancellation for its own server job.
        with self._query_lock:
            if cancel is None and self._queries:
                self._queries[0].set()
            elif cancel in self._queries:
                cancel.set()

    def detach(self):
        self.client.detached.set()

    def close(self):
        self.client.close()
