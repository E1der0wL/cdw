"""Execute distinct argument tuples once per calculated column, preserving row order."""
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from threading import Event

import pyarrow as pa

from cdw.domain.contracts import CdwError, CommandSpec, ErrorCode
from cdw.i18n import tr
from cdw.infrastructure.runner import SubprocessRunner


class _Cancellation:
    """Stop sibling processes after a failed row without cancelling the owner."""
    def __init__(self, parent):
        self.parent = parent
        self.stop = Event()

    def is_set(self):
        return self.stop.is_set() or (self.parent is not None and self.parent.is_set())


class ColumnCommands:
    WORKERS = 4

    def __init__(self, spec, context):
        self.spec = spec
        self.command = command = spec.expression
        self.runner = context.runner or SubprocessRunner()
        self.cancel = _Cancellation(context.cancel)
        self.report = context.command_progress
        self.encoding = context.encoding
        if command.environment_id:
            if context.environments is None:
                raise CdwError(ErrorCode.NOT_FOUND, tr("execution.missing"))
            directory, base = context.environments.resolve(command.environment_id)
        else:
            directory, base = context.directory, context.environment
        self.directory = command.changes.directory or directory
        self.environment = command.changes.apply(base)

    def _check(self):
        if self.cancel.is_set():
            raise CdwError(ErrorCode.CANCELLED)

    def _run(self, args, row):
        self._check()
        try:
            process = CommandSpec(self.command.executable, args, self.directory, self.environment, None, self.encoding)
            output = self.runner.run(process, self.cancel)
            return output.stdout.decode(self.encoding).rstrip("\r\n")
        except (CdwError, UnicodeError) as exc:
            self._check()
            if isinstance(exc, CdwError) and exc.code == ErrorCode.CANCELLED:
                raise
            if self.spec.null_on_error:
                return None
            details = getattr(exc, "details", "") or str(exc)
            raise CdwError(ErrorCode.COMMAND_FAILED, tr("command.failed").format(
                name=self.spec.name, row=row, error=details)) from exc

    def _execute(self, unique):
        pending, results = {}, {}
        items = iter(unique.items())
        total = len(unique)
        last = -1
        with ThreadPoolExecutor(max_workers=self.WORKERS, thread_name_prefix="cdw-column") as pool:
            try:
                while True:
                    self._check()
                    percent = len(results) * 100 // total
                    if self.report and percent != last:
                        self.report(self.spec.name, len(results), total)
                        last = percent
                    while len(pending) < self.WORKERS:
                        item = next(items, None)
                        if item is None:
                            break
                        pending[pool.submit(self._run, *item)] = item[1]
                    if not pending:
                        return results
                    ready, _ = wait(pending, return_when=FIRST_COMPLETED)
                    for job in ready:
                        results[pending.pop(job)] = job.result()
            except BaseException:
                self.cancel.stop.set()
                for job in pending:
                    job.cancel()
                raise

    def values(self, table, offset):
        names = {name.casefold(): name for name in table.column_names}
        columns = []
        for key in self.command.columns:
            if key.casefold() not in names:
                raise ValueError(tr("command.missing").format(name=key))
            columns.append(table.column(names[key.casefold()]))
        # Retain one argv per distinct input, plus an integer lookup for each row.
        rows, unique = [], {}
        for index, cells in enumerate(zip(*columns)):
            if index % 1024 == 0:
                self._check()
            if not all(cell.is_valid for cell in cells):
                rows.append(None)
                continue
            args = self.command.bind(tuple(str(cell.as_py()) for cell in cells))
            rows.append(unique.setdefault(args, offset + index + 1))
        values = self._execute(unique) if unique else {}
        self._check()
        return pa.array((values.get(key) for key in rows), type=pa.string())
