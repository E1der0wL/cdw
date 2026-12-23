"""Bound JSON decoding work per frame for large query results."""

from dataclasses import replace

from cdw.domain.contracts import CdwError, ErrorCode
from cdw.domain.execution import JobView
from cdw.domain.workspace import QuerySnapshot
from cdw.i18n import tr


MAX_BATCH_ROWS = 4096
MAX_BATCH_CELLS = 32768


def _with_rows(job, rows):
    snapshot = job.result
    return replace(job, result=replace(snapshot, result=replace(snapshot.result, rows=rows)))


def send_response(codec, connection, request, result):
    chunked = request.get("chunked_response") is True
    # An older client expects one JSON document even when byte chunking is enabled.
    if (chunked and request.get("row_batches") is True and isinstance(result, JobView)
            and isinstance(result.result, QuerySnapshot)):
        table = result.result.result
        size = min(MAX_BATCH_ROWS, max(1, MAX_BATCH_CELLS // max(1, len(table.columns))))
        if len(table.rows) > size:
            header = {"ok": True, "result": _with_rows(result, ()), "row_count": len(table.rows)}
            codec.send(connection, header, chunked=True)
            for start in range(0, len(table.rows), size):
                codec.send(connection, table.rows[start:start + size], chunked=True)
            return
    codec.send(connection, {"ok": True, "result": result}, chunked=chunked)


def receive_response(codec, connection, cancel=None):
    response = codec.receive(connection, chunked=True)
    if "row_count" not in response:
        return response
    job = response["result"]
    count = response["row_count"]
    if (not isinstance(job, JobView) or not isinstance(job.result, QuerySnapshot)
            or type(count) is not int or count <= 0 or job.result.result.rows):
        raise CdwError(ErrorCode.INTERNAL, tr("server.incompatible_response"))
    width = len(job.result.result.columns)
    rows = []
    while len(rows) < count:
        if cancel is not None and cancel.is_set():
            # Closing the connection and forgetting the unclaimed job releases its snapshot.
            raise CdwError(ErrorCode.CANCELLED)
        batch = codec.receive(connection, chunked=True)
        if (not isinstance(batch, tuple) or not batch or len(rows) + len(batch) > count
                or any(not isinstance(row, tuple) or len(row) != width for row in batch)):
            raise CdwError(ErrorCode.INTERNAL, tr("server.incompatible_response"))
        rows.extend(batch)
    if cancel is not None and cancel.is_set():
        raise CdwError(ErrorCode.CANCELLED)
    response["result"] = _with_rows(job, tuple(rows))
    return response
