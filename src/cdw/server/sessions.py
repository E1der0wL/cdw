"""Session leases and retryable disposal of DuckDB result tables."""

from collections import Counter
import threading
import time

from cdw.domain.contracts import CdwError, ErrorCode
from cdw.i18n import tr


class SessionResults:
    def __init__(self, release):
        self._release = release
        self._lock = threading.RLock()
        self._seen = {}
        self._closed = {}
        self._owners = {}
        self._users = Counter()
        self._releasing = set()
        self._pending = set()

    def touch(self, session):
        with self._lock:
            if session in self._closed:
                raise CdwError(ErrorCode.CANCELLED, tr("server.disconnected"))
            self._seen[session] = time.monotonic()

    def register(self, session, identifier):
        with self._lock:
            self._owners[identifier] = session
            if session in self._closed:
                self._pending.add(identifier)

    def acquire(self, session, identifier):
        """Keep an input alive from submission through completion, including queue time."""
        with self._lock:
            if (session in self._closed or self._owners.get(identifier) != session
                    or identifier in self._releasing or identifier in self._pending):
                raise CdwError(ErrorCode.NOT_FOUND)
            self._users[identifier] += 1

    def done(self, identifier):
        with self._lock:
            self._users[identifier] -= 1
            if self._users[identifier]:
                return
            del self._users[identifier]
            pending = identifier in self._pending
        if pending:
            self.discard(identifier)

    def release(self, session, identifier):
        self._drop(identifier, session=session, automatic=False)

    def discard(self, identifier):
        self._drop(identifier, session=None, automatic=True)

    def _drop(self, identifier, *, session, automatic):
        with self._lock:
            if identifier not in self._owners or (not automatic and self._owners[identifier] != session):
                if automatic:
                    return
                raise CdwError(ErrorCode.NOT_FOUND)
            if automatic or self._users[identifier]:
                self._pending.add(identifier)
            if self._users[identifier] or identifier in self._releasing:
                return
            self._releasing.add(identifier)
        # Never wait for the DB worker while holding a server lock.
        try:
            self._release(identifier)
        except Exception:
            if not automatic:
                raise
            # Keep failed background drops for the next cleanup pass.
        else:
            with self._lock:
                del self._owners[identifier]
                self._pending.discard(identifier)
        finally:
            with self._lock:
                self._releasing.discard(identifier)

    def close(self, session):
        with self._lock:
            self._closed[session] = time.monotonic()
            self._seen.pop(session, None)
            owned = [key for key, owner in self._owners.items() if owner == session]
        for identifier in owned:
            self.discard(identifier)

    def expired(self, now, idle, retention, active):
        with self._lock:
            pending = tuple(self._pending)
            for session, closed in tuple(self._closed.items()):
                if session not in active and now - closed > retention:
                    del self._closed[session]
            expired = [session for session, seen in self._seen.items() if now - seen > idle]
            # Invalidate each expired lease atomically with the check, before
            # waiting on cleanup. A later heartbeat cannot revive a stale lease.
            for session in expired:
                self._closed[session] = now
                del self._seen[session]
        for identifier in pending:
            self.discard(identifier)
        return expired
