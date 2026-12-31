"""Compare the editor's snapshot with the stored definition under SQLite's writer lock."""
from dataclasses import replace
from hashlib import sha256

from cdw.domain.contracts import CdwError, ErrorCode
from cdw.i18n import tr


def _token(raw: str) -> str:
    return sha256(raw.encode("utf-8")).hexdigest()


def snapshot(item, raw: str):
    # Keep the token out of persisted JSON, command exports and equality checks.
    return replace(item, edit_token=(item.id, _token(raw)))


def require_current(connection, table: str, item):
    """Call after BEGIN IMMEDIATE. A new definition cannot overwrite an existing ID."""
    if table not in {"workspace_tasks", "presets", "sql_presets", "workflows", "schedules"} or not connection.in_transaction:
        raise ValueError("Expected a definition table and an active write transaction")
    row = connection.execute(f"SELECT definition FROM {table} WHERE id=?", (item.id,)).fetchone()
    editing = item.edit_token is not None and item.edit_token[0] == item.id
    if editing and row is None:
        raise CdwError(ErrorCode.NOT_FOUND, tr("metadata.edit_conflict"))
    if row is not None and (not editing or item.edit_token[1] != _token(row[0])):
        raise CdwError(ErrorCode.EDIT_CONFLICT)
    return row[0] if row is not None else None


def check_removal(connection, table, identifier, expected):
    """When a confirmation was based on a snapshot, delete only that snapshot."""
    if expected is None:
        return
    if expected.id != identifier or not expected.edit_token or expected.edit_token[0] != identifier:
        raise CdwError(ErrorCode.EDIT_CONFLICT)
    require_current(connection, table, expected)
