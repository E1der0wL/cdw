"""Execute distinct argument tuples once per calculated column, preserving row order."""
from array import array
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
        pending = {}
        items = iter(unique.items())
        total = len(unique)
        # Index zero is shared by all rows with a NULL input.
        results = [None] * (total + 1)
        completed, last = 0, -1
        with ThreadPoolExecutor(max_workers=self.WORKERS, thread_name_prefix="cdw-column") as pool:
            try:
                while True:
                    self._check()
                    percent = completed * 100 // total
                    if self.report and percent != last:
                        self.report(self.spec.name, completed, total)
                        last = percent
                    while len(pending) < self.WORKERS:
                        item = next(items, None)
                        if item is None:
                            break
                        args, (index, row) = item
                        pending[pool.submit(self._run, args, row)] = index
                    if not pending:
                        return results
                    ready, _ = wait(pending, return_when=FIRST_COMPLETED)
                    for job in ready:
                        results[pending.pop(job)] = job.result()
                        completed += 1
            except BaseException:
                self.cancel.stop.set()
                for job in pending:
                    job.cancel()
                raise

    def _inputs(self, table):
        names = {name.casefold(): name for name in table.column_names}
        selected = []
        for key in self.command.columns:
            if key.casefold() not in names:
                raise ValueError(tr("command.missing").format(name=key))
            selected.append(names[key.casefold()])
        return table.select(selected).to_batches(max_chunksize=4096)

    def values(self, tables, offset=0):
        """Index distinct argv across batches without retaining the source tables."""
        rows, unique = array("q"), {}

        def register(args, row):
            if args not in unique:
                unique[args] = (len(unique) + 1, row)
            return unique[args][0]

        for table in tables:
            for batch in self._inputs(table):
                self._check()
                columns = [column.to_pylist() for column in batch.columns]
                # Frequent host/user lookups need only one bind per string per batch.
                if len(columns) == 1 and (pa.types.is_string(batch.column(0).type)
                                          or pa.types.is_large_string(batch.column(0).type)):
                    known = {None: 0}
                    for row, value in enumerate(columns[0], offset + 1):
                        if value not in known:
                            known[value] = register(self.command.bind((value,)), row)
                        rows.append(known[value])
                else:
                    for row, cells in enumerate(zip(*columns), offset + 1):
                        if any(value is None for value in cells):
                            rows.append(0)
                        else:
                            rows.append(register(self.command.bind(tuple(map(str, cells))), row))
                offset += batch.num_rows
        results = self._execute(unique) if unique else [None]
        self._check()
        return pa.array(results, type=pa.string()).take(pa.array(rows, type=pa.int64()))
