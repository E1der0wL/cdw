"""Persist completed task runs without recording arguments, data or process output."""
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import logging
import time

from cdw.infrastructure.history import HistoryRetention
from cdw.domain.contracts import CdwError, ErrorCode
from cdw.i18n import tr


@dataclass
class TaskExecution:
    rows: int | None = None
    stage: str = "prepare"


STAGE_LABELS = {
    "prepare": tr("task.stage.prepare"),
    "program": tr("task.stage.program"),
    "destination": tr("task.stage.destination"),
    "transform": tr("task.stage.transform"),
    "source": tr("task.stage.source"),
    "save": tr("task.stage.save"),
}


class TaskHistory:
    def __init__(self, database):
        self.database = database
        if database is not None:
            with database.connect() as db:
                db.execute("""CREATE TABLE IF NOT EXISTS task_history (
                    id INTEGER PRIMARY KEY, task_id TEXT NOT NULL, started TEXT NOT NULL,
                    scheduled INTEGER NOT NULL, state TEXT NOT NULL, rows INTEGER,
                    seconds REAL NOT NULL, error TEXT NOT NULL)""")
                db.execute("""CREATE INDEX IF NOT EXISTS task_history_recent
                              ON task_history(task_id, started DESC, id DESC)""")

    @contextmanager
    def record(self, task_id, *, scheduled=False):
        run = TaskExecution()
        started = datetime.now(timezone.utc).isoformat()
        clock = time.monotonic()
        state, error = "ok", ""
        try:
            yield run
        except Exception as exc:
            cancelled = isinstance(exc, CdwError) and exc.code is ErrorCode.CANCELLED
            state = "cancelled" if cancelled else "failed"
            if not cancelled:
                # Only localized, predefined labels are safe to persist. Details can contain secrets.
                reason = str(exc) if isinstance(exc, CdwError) else type(exc).__name__
                error = f"{STAGE_LABELS[run.stage]} · {reason}"
            raise
        finally:
            elapsed = time.monotonic() - clock
            if self.database is not None:
                try:
                    with self.database.connect() as db:
                        db.execute("""INSERT INTO task_history
                            (task_id,started,scheduled,state,rows,seconds,error) VALUES (?,?,?,?,?,?,?)""",
                            (task_id, started, scheduled, state, run.rows, elapsed, error))
                        HistoryRetention.trim(db, "task_history")
                except CdwError:
                    # A committed collection must never look retryable due to a logging failure.
                    logging.getLogger(__name__).exception(tr("task.history_error"))

    def latest(self):
        if self.database is None:
            return {}
        with self.database.connect() as db:
            records = db.execute("""SELECT h.* FROM workspace_tasks t JOIN task_history h ON h.id=(
                SELECT id FROM task_history WHERE task_id=t.id ORDER BY started DESC,id DESC LIMIT 1)""")
            return {row["task_id"]: dict(row) for row in records}

    def recent(self, task_id, limit=100):
        if self.database is None:
            return []
        with self.database.connect() as db:
            return [dict(row) for row in db.execute("""SELECT * FROM task_history
                WHERE task_id=? ORDER BY started DESC,id DESC LIMIT ?""", (task_id, limit))]
