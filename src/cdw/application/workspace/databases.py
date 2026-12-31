"""File operations scoped to the protected workspace paths."""
from cdw.domain.workspace import WorkspaceTable


class DatabaseService:
    def __init__(self, store, protected_path):
        self._store = store
        self.protected_path = protected_path

    def database_tables(self, path):
        return self._store.database_tables(path)

    def create_database(self, path):
        return self._store.create_database(path, (self.protected_path,))

    def upload_sheet(self, snapshot, grid, indices, upload):
        return self._store.upload_sheet(snapshot, grid, indices, upload, (self.protected_path,))

    def upload_result(self, snapshot_id, target, row_indices=None, *, revision=None):
        return self._store.upload_result(snapshot_id, target, row_indices, (self.protected_path,), revision)

    def attach_database(self, path):
        return self._store.attach_database(path, self.protected_path)

    def detach_database(self, path):
        return self._store.detach_database(path)

    def linked_tables(self, path) -> list[WorkspaceTable]:
        return self._store.linked_tables(path)

    def read_database(self, path, schema, name, cancel):
        return self._store.read_database(path, schema, name, cancel)

    def save_database(self, snapshot_id, path, name, mode, row_indices=None, keys=None):
        return self._store.save_database(snapshot_id, path, name, mode, row_indices, (self.protected_path,), keys)

    def upload_grid(self, grid, target, indices, revision):
        return self._store.upload_grid(grid, target, indices, (self.protected_path,), revision)
