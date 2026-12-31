"""Own the session-local association between tables and preset definitions."""
from dataclasses import replace
from threading import RLock
from typing import Protocol

from cdw.domain.contracts import CdwError, ErrorCode, StorageMode
from cdw.domain.sql_names import SOURCE_SCHEMA
from cdw.domain.workspace import WorkspaceTable
from cdw.i18n import tr


class CatalogStore(Protocol):
    def workspace_tables(self, sources) -> list[WorkspaceTable]: ...
    def materialize_sql(self, name, sql, *, cancel): ...


class WorkspaceCatalog:
    def __init__(self, definitions, store: CatalogStore):
        self._definitions = definitions
        self._store = store
        self._owners = {}
        self._lock = RLock()

    def ensure_owner(self, name, identifier):
        with self._lock:
            if self._owners.get(name.casefold(), identifier) != identifier:
                raise CdwError(ErrorCode.PRESET_CONFLICT, tr("args.conflict"))

    def register(self, name, identifier):
        with self._lock:
            self._owners[name.casefold()] = identifier

    def forget(self, identifier):
        with self._lock:
            self._owners = {name: owner for name, owner in self._owners.items() if owner != identifier}

    def materialize(self, query, cancel):
        self.ensure_owner(query.table_name, query.id)
        self._store.materialize_sql(query.table_name, query.sql, cancel=cancel)
        self.register(query.table_name, query.id)

    def tables(self):
        with self._lock:
            owners = self._owners.copy()
        sources = self._definitions.workspace_sources()
        tables = self._store.workspace_tables(sources)
        if not owners:
            return tables
        active = {s.id for s in sources}
        present = set()
        for i, table in enumerate(tables):
            if table.storage_mode == StorageMode.MEMORY and table.schema_name == SOURCE_SCHEMA:
                key = table.display_name.casefold()
                owner = owners.get(key)
                if owner in active:
                    present.add(key)
                    tables[i] = replace(table, preset_id=owner)
        with self._lock:
            for key in owners.keys() - present:
                if self._owners.get(key) == owners[key]:
                    self._owners.pop(key)
        return tables
