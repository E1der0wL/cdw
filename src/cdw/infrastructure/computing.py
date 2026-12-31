"""Isolated, cancellable computation for tasks and SQL preset collections."""
from contextlib import contextmanager
import threading

import duckdb

from cdw.domain.contracts import CdwError, ErrorCode
from cdw.infrastructure.duckdb_session import DuckDBSession


def check(cancel):
    if cancel.is_set():
        raise CdwError(ErrorCode.CANCELLED)


@contextmanager
def computing(cancel, database=None):
    options = dict(DuckDBSession.CONNECTION_OPTIONS, enable_external_access="false",
                   python_enable_replacements="false", threads="2")
    db = duckdb.connect(str(database) if database else ":memory:", config=options)
    done = threading.Event()

    def interrupt():
        while not done.wait(0.05):
            if cancel.is_set():
                db.interrupt()

    watcher = threading.Thread(target=interrupt, daemon=True)
    watcher.start()
    try:
        yield db
    except ValueError as exc:
        raise CdwError(ErrorCode.INVALID_QUERY, str(exc)) from exc
    except duckdb.Error as exc:
        check(cancel)
        raise CdwError(ErrorCode.QUERY_FAILED, str(exc)) from exc
    finally:
        done.set()
        watcher.join()
        db.close()
