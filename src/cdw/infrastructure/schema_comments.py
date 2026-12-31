"""Decode CDW's table metadata without depending on a live database session."""
import json
import re

from cdw.domain.contracts import CdwError, ErrorCode, KeyMatch, UniqueKey
from cdw.domain.schema import Column, DefaultKind, TableSchema
from cdw.i18n import tr


MARKER = "cdw.schema.v1:"
REQUIRED_FIELDS = {"name", "columns", "keys", "indexes", "revision", "index_id", "table_id"}


def _invalid():
    return CdwError(ErrorCode.SCHEMA_MISMATCH, tr("schema.invalid"))


def _metadata(comment):
    try:
        data = json.loads(comment.rsplit("\n", 1)[-1].removeprefix(MARKER))
        if (not isinstance(data, dict) or data.keys() - {"sequence_id"} != REQUIRED_FIELDS
                or not re.fullmatch("[0-9a-f]{32}", data["table_id"])
                or not isinstance(data["columns"], list) or not data["columns"]
                or not isinstance(data["keys"], dict) or not isinstance(data["indexes"], list)):
            raise _invalid()
        return data
    except (KeyError, ValueError, TypeError, RecursionError) as exc:
        raise _invalid() from exc


def decode_schema(comment):
    data = _metadata(comment)
    try:
        policy = data["keys"]
        sequence_id = data.pop("sequence_id", "")
        table_id = data.pop("table_id")
        if set(policy) != {"unique_columns", "key_match"}:
            raise _invalid()
        keys = UniqueKey(tuple(policy["unique_columns"]), KeyMatch(policy["key_match"]))
        columns = []
        for fields in data["columns"]:
            if "default_kind" in fields:
                fields["default_kind"] = DefaultKind(fields["default_kind"])
            columns.append(Column(**fields))
        return TableSchema(data["name"], tuple(columns), keys, tuple(data["indexes"]),
                           data["revision"], data["index_id"], sequence_id, table_id)
    except (KeyError, ValueError, TypeError, CdwError) as exc:
        raise _invalid() from exc


def is_managed(comment):
    return (comment or "").rsplit("\n", 1)[-1].startswith(MARKER)


def comment_id(comment):
    # Catalog refresh only needs the stable ID, not a Column object for every field.
    return _metadata(comment)["table_id"] if is_managed(comment) else ""


def catalog_id(comment) -> str | None:
    """Keep a corrupt managed table distinct from an unmanaged table (empty ID)."""
    try:
        return comment_id(comment)
    except CdwError as exc:
        if exc.code != ErrorCode.SCHEMA_MISMATCH:
            raise
        return None
