"""Resolve a query's source catalog and delegate SQL parsing and execution."""
import threading

from cdw.domain.contracts import CdwError, ErrorCode, Preset, QueryResult, TableInfo
from cdw.domain.workspace import QuerySnapshot, WorkspaceTable


class QueryService:
    COLLECTION_SQL = "SELECT * FROM {table}"

    def __init__(self, store, metadata, catalog, policy, parse):
        self._store = store
        self.metadata = metadata
        self.catalog = catalog
        self.policy = policy
        self.parse = parse

    def query(self, preset_id: str, sql: str, cancel: threading.Event | None = None) -> QueryResult:
        return self._store.query(self.metadata.get_preset(preset_id).storage, sql, self.policy, cancel)

    def list_tables(self, preset_id: str) -> list[TableInfo]:
        return self._store.tables(self.metadata.get_preset(preset_id).storage)

    def query_workspace(self, preset_id: str | None, sql: str, cancel: threading.Event | None = None) -> QuerySnapshot:
        target, sources = self._workspace(preset_id)
        return self._store.query_workspace(target, sql, sources, cancel)

    def run_editor_sql(self, preset_id, sql, cancel=None, *, sheets=()):
        statement = self.parse(sql)
        target, sources = self._workspace(preset_id)
        return self._store.editor_query(target, sql, sources, cancel, sheets=sheets, statement=statement)

    def workspace_columns(self, preset_id, sql, cancel=None, *, sheets=()):
        target, sources = self._workspace(preset_id)
        return self._store.editor_query(target, sql, sources, cancel, sheets=sheets, columns=True)

    def _workspace(self, preset_id):
        sources = self.metadata.workspace_sources()
        target = next((s.storage for s in sources if s.id == preset_id), None)
        if preset_id and target is None:
            raise CdwError(ErrorCode.NOT_FOUND, preset_id)
        return target, sources

    def pivot_result(self, snapshot_id, indices, step, cancel=None):
        return self._store.pivot_result(snapshot_id, indices, step, cancel)

    def execute_change(self, preset_id, sql):
        target, sources = self._workspace(preset_id)
        count = self._store.execute_change(target, sql, sources)
        if count is None:
            self.workspace_tables()
        return count

    def collection_snapshot(self, preset: Preset, cancel: threading.Event | None = None) -> QuerySnapshot:
        """Read the exact target used by a completed collection."""
        return self._store.query_workspace(preset.storage, self.COLLECTION_SQL.format(table=preset.qualified_table), [preset], cancel)

    def workspace_tables(self) -> list[WorkspaceTable]:
        return self.catalog.tables()

    def workspace_definition(self, table: WorkspaceTable):
        return self._store.workspace_definition(table)

    def interrupt_query(self, cancel: threading.Event | None = None) -> None:
        self._store.interrupt(cancel)
