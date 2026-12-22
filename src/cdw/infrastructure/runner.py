"""Process details terminate at this adapter; policy is supplied by CommandSpec."""

from __future__ import annotations

from cdw.i18n import tr

import os
import signal
import subprocess
import threading
import time

from cdw.domain.contracts import CdwError, CommandOutput, ErrorCode, CommandSpec


class _OutputCapture:
    """Drain both pipes concurrently, sharing one byte budget for the process."""

    READ_CHUNK_BYTES = 64 * 1024

    def __init__(self, limit: int | None):
        self.remaining = limit
        self.buffers = (bytearray(), bytearray())
        self.overflow = threading.Event()
        self.errors = []
        self._lock = threading.Lock()
        self._readers = []

    def start(self, process):
        for stream, buffer in zip((process.stdout, process.stderr), self.buffers):
            thread = threading.Thread(target=self._drain, args=(stream, buffer), daemon=True)
            thread.start()
            self._readers.append((thread, stream))

    def _drain(self, stream, buffer):
        try:
            while chunk := stream.read1(self.READ_CHUNK_BYTES):
                if self.remaining is None:
                    buffer.extend(chunk)
                    continue
                with self._lock:
                    if self.overflow.is_set():
                        return
                    buffer.extend(chunk[:self.remaining])
                    self.remaining -= len(chunk)
                    if self.remaining < 0:
                        self.overflow.set()
                        return
        except (OSError, ValueError) as exc:
            self.errors.append(exc)

    def active(self):
        return any(thread.is_alive() for thread, _ in self._readers)

    def join(self, timeout):
        for thread, stream in self._readers:
            thread.join(timeout)
            if not thread.is_alive():
                stream.close()


class SubprocessRunner:

    POLL_SECONDS = 0.03
    TERMINATE_GRACE_SECONDS = 0.5
    READER_JOIN_SECONDS = 2.0
    WINDOWS_TERMINATE_SECONDS = 5
    WINDOWS_PROCESS_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    WINDOWS_KILL_COMMAND = "taskkill"
    INVALID_DIRECTORY_MESSAGE = tr('infrastructure.runner.invalid_directory_message')
    EXIT_CODE_MESSAGE = tr('infrastructure.runner.exit_code_message')

    def run(self, command: CommandSpec, cancel: threading.Event, *, allow_nonzero: bool = False) -> CommandOutput:
        if cancel.is_set():
            raise CdwError(ErrorCode.CANCELLED)
        if command.working_directory and not os.path.isdir(command.working_directory):
            raise CdwError(ErrorCode.COMMAND_FAILED, SubprocessRunner.INVALID_DIRECTORY_MESSAGE)
        environment = dict(command.environment)
        try:
            process = subprocess.Popen(
                command.argv, cwd=command.working_directory,
                env=environment, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, shell=False, start_new_session=os.name != "nt",
                creationflags=SubprocessRunner.WINDOWS_PROCESS_FLAGS if os.name == "nt" else 0,
            )
        except (OSError, ValueError) as exc:
            raise CdwError(ErrorCode.COMMAND_FAILED, str(exc)) from exc

        policy = command.execution
        capture = _OutputCapture(policy.max_output_bytes if policy else None)
        deadline = time.monotonic() + policy.timeout_seconds if policy else None
        try:
            capture.start(process)
            failure = self._wait(process, capture, cancel, deadline)
            if failure:
                self._terminate(process)
        finally:
            if process.poll() is None:
                self._terminate(process)
            capture.join(self.READER_JOIN_SECONDS)

        stderr = bytes(capture.buffers[1])
        if failure or capture.overflow.is_set() or cancel.is_set():
            code = failure or (ErrorCode.OUTPUT_LIMIT if capture.overflow.is_set() else ErrorCode.CANCELLED)
            raise CdwError(code, stderr.decode(command.encoding, errors="replace"))
        if capture.errors:
            raise CdwError(ErrorCode.COMMAND_FAILED, str(capture.errors[0]))
        if process.returncode != 0 and not allow_nonzero:
            diagnostic = stderr.decode(command.encoding, errors="replace")
            raise CdwError(ErrorCode.COMMAND_FAILED,
                           self.EXIT_CODE_MESSAGE.format(code=process.returncode) + "\n" + diagnostic)
        return CommandOutput(bytes(capture.buffers[0]), stderr, process.returncode)

    def _wait(self, process, capture, cancel, deadline):
        while process.poll() is None or capture.active():
            if cancel.is_set():
                return ErrorCode.CANCELLED
            if capture.overflow.is_set():
                return ErrorCode.OUTPUT_LIMIT
            remaining = self.POLL_SECONDS if deadline is None else deadline - time.monotonic()
            if remaining <= 0:
                return ErrorCode.TIMEOUT
            interval = min(self.POLL_SECONDS, remaining)
            if process.returncode is None:
                try:
                    process.wait(timeout=interval)
                except subprocess.TimeoutExpired:
                    continue
            else:
                # A descendant can retain a pipe after the parent has exited.
                capture.join(interval)
        return None

    @staticmethod
    def _terminate(process: subprocess.Popen) -> None:
        if os.name == "nt":
            try:
                subprocess.run(
                    [SubprocessRunner.WINDOWS_KILL_COMMAND, "/PID", str(process.pid), "/T", "/F"],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    timeout=SubprocessRunner.WINDOWS_TERMINATE_SECONDS, creationflags=SubprocessRunner.WINDOWS_PROCESS_FLAGS,
                )
            except (OSError, subprocess.TimeoutExpired):
                process.kill()
        else:
            try:
                os.killpg(process.pid, signal.SIGTERM)
                time.sleep(SubprocessRunner.TERMINATE_GRACE_SECONDS)
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        try:
            process.wait(timeout=SubprocessRunner.READER_JOIN_SECONDS)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
