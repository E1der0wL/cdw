"""Retention is shared by desktop, CLI and scheduler, and opt-in per profile."""

from cdw.domain.contracts import RunState


class HistoryRetention:
    KEY = "history.retention"
    # Only fixed table names and predicates are used in these statements.
    COMPLETED = {
        "runs": "finished_at IS NOT NULL AND state != ?",
        "task_history": "1",
        "workflow_runs": "finished_at IS NOT NULL",
    }

    def __init__(self, database):
        self.database = database

    @classmethod
    def _limit(cls, db):
        row = db.execute("SELECT definition FROM app_settings WHERE key=?", (cls.KEY,)).fetchone()
        if row and row[0] in ("1000", "10000"):
            return int(row[0])
        return 0

    def limit(self):
        with self.database.connect() as db:
            return self._limit(db)

    def save(self, limit):
        if type(limit) is not int or limit not in (0, 1000, 10000):
            raise ValueError(limit)
        with self.database.connect() as db:
            db.execute("INSERT OR REPLACE INTO app_settings VALUES (?, ?)", (self.KEY, str(limit)))
            if limit:
                for table in self.COMPLETED:
                    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
                        self.trim(db, table)

    @classmethod
    def trim(cls, db, table):
        limit = cls._limit(db)
        if not limit:
            return
        condition = cls.COMPLETED[table]
        args = (RunState.UNCONFIRMED.value,) if table == "runs" else ()
        # The insertion order is stable even when several runs start in the same second.
        db.execute(f"""DELETE FROM {table} WHERE {condition} AND rowid < (
                    SELECT rowid FROM {table} WHERE {condition} ORDER BY rowid DESC LIMIT 1 OFFSET ?
                    )""", (*args, *args, limit - 1))
