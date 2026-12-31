"""Validate file bindings once per database before persisting a definition."""
from dataclasses import replace

from cdw.domain.contracts import CdwError, ErrorCode
from cdw.i18n import tr


def bind_file_sources(sources, lookup, *, unused=None):
    catalogs = {}
    bound = []
    for source in sources:
        if not source.path:
            bound.append(source)
            continue
        if source.path not in catalogs:
            catalogs[source.path] = lookup(source.path)
        # An existing external table can have no CDW ID. Missing is a separate state.
        catalog = catalogs[source.path]
        key = source.schema, source.table
        if key not in catalog:
            # An unused branch is not part of the execution graph. Once activated,
            # its previously unbound source must pass the same validation.
            if not source.table_id and unused is not None and unused(source):
                bound.append(source)
                continue
            raise CdwError(ErrorCode.NOT_FOUND, tr("sqlpreset.missing").format(name=source.table))
        current = catalog[key]
        if current is None:
            raise CdwError(ErrorCode.SCHEMA_MISMATCH, tr("schema.corrupt_comment").format(name=source.table))
        if source.table_id and current != source.table_id:
            raise CdwError(ErrorCode.SCHEMA_MISMATCH, tr("schema.replaced").format(name=source.table))
        bound.append(replace(source, table_id=current))
    return tuple(bound)
