"""Own the session-local association between tables and preset definitions."""
from contextlib import contextmanager
from dataclasses import replace
from threading import RLock
from typing import Protocol

from cdw.domain.contracts import CdwError, ErrorCode, StorageMode
from cdw.domain.sql_names import SOURCE_SCHEMA, unique_name
from cdw.domain.workspace import WorkspaceTable
from cdw.i18n import tr


class CatalogStore(Protocol):
    def workspace_tables(self, sources) -> list[WorkspaceTable]: ...
    def publish_tables(self, outputs, *, cancel): ...
    def edit_working(self, names, rename_to): ...


class WorkspaceCatalog:
    def __init__(self, definitions, store: CatalogStore):
        self._definitions = definitions
        self._store = store
        self._owners = {}
        self._origins = {}
        self._pending = set()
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

    @contextmanager
    def allocate(self, requested, occupied=()):
        """Reserve output names, including names picked by concurrent collections."""
        with self._lock:
            used = {t.display_name for t in self.tables() if t.storage_mode == StorageMode.MEMORY}
            used.update(occupied)
            used.update(self._pending)
            names = []
            for base in requested:
                name = unique_name(base, used)
                used.add(name)
                names.append(name)
            self._pending.update(names)
        try:
            yield names
        finally:
            with self._lock:
                self._pending.difference_update(names)

    def publish(self, outputs, cancel):
        with self._lock:
            self._store.publish_tables(outputs, cancel=cancel)
            for name, origin, _, _ in outputs:
                if origin.path:
                    self._origins[name] = replace(origin, workspace_name=name)
                else:
                    self.register(name, origin.preset_id)

    def rename_origin(self, path, previous, name):
        with self._lock:
            for key, origin in self._origins.items():
                if (origin.path == path and origin.table == previous.name and origin.schema == "main"
                        and (not origin.table_id or origin.table_id == previous.table_id)):
                    self._origins[key] = replace(origin, table=name)

    def edit(self, names, rename_to):
        with self._lock:
            if rename_to and (len(names) != 1 or rename_to in self._pending):
                raise CdwError(ErrorCode.PRESET_CONFLICT, rename_to)
            self._store.edit_working(names, rename_to)
            for name in names:
                owner = self._owners.pop(name, None)
                origin = self._origins.pop(name, None)
                if rename_to and owner:
                    self._owners[rename_to] = owner
                if rename_to and origin:
                    self._origins[rename_to] = replace(origin, workspace_name=rename_to)

    def tables(self):
        with self._lock:
            owners = self._owners.copy()
            origins = self._origins.copy()
        sources = self._definitions.workspace_sources()
        tables = self._store.workspace_tables(sources)
        if not owners and not origins:
            return tables
        active = {s.id for s in sources}
        present = set()
        for i, table in enumerate(tables):
            if table.storage_mode == StorageMode.MEMORY and table.schema_name == SOURCE_SCHEMA:
                key = table.display_name.casefold()
                owner = owners.get(key)
                if key in origins:
                    present.add(key)
                    tables[i] = replace(table, origin=origins[key])
                elif owner in active:
                    present.add(key)
                    tables[i] = replace(table, preset_id=owner)
        with self._lock:
            for key in origins.keys() - present:
                if self._origins.get(key) == origins[key]:
                    self._origins.pop(key)
            for key in owners.keys() - present:
                if self._owners.get(key) == owners[key]:
                    self._owners.pop(key)
        return tables
