"""Result lifetime, transformations and exports."""
from pathlib import Path

from cdw.domain.contracts import QueryResult, StorageMode
from cdw.domain.workspace import DEFAULT_EXPORT_DELIMITER


class ResultService:
    def __init__(self, store, metadata, protected_path):
        self._store = store
        self.metadata = metadata
        self.protected_path = protected_path

    def stage_grid(self, grid, indices=None):
        return self._store.stage_grid(grid, indices)

    def save_grid(self, snapshot, grid):
        return self._store.save_grid(snapshot, grid)

    def transform_sheet(self, grid, **options):
        return self._store.transform_sheet(grid, **options)

    def save_edits(self, snapshot_id, edits):
        return self._store.save_edits(snapshot_id, edits)

    def result_count(self, snapshot_id):
        return self._store.result_count(snapshot_id)

    def result_snapshot(self, snapshot_id: str, row_indices: tuple[int, ...] | None = None) -> QueryResult:
        return self._store.result_snapshot(snapshot_id, row_indices)

    def export_result(self, snapshot_id: str, path: str | Path, format: str,
                      delimiter: str = DEFAULT_EXPORT_DELIMITER, row_indices: tuple[int, ...] | None = None) -> str:
        protected = (self.protected_path, *(preset.storage.key for preset in self.metadata.workspace_sources() if preset.storage.mode is StorageMode.FILE))
        return self._store.export_result(snapshot_id, path, format, delimiter, row_indices, protected)

    def clipboard(self, snapshot_id: str, row_indices: tuple[int, ...] | None = None) -> tuple[str, str]:
        return self._store.clipboard(snapshot_id, row_indices)

    def copy_result(self, snapshot_id: str, format: str, row_indices: tuple[int, ...] | None = None) -> str:
        return self._store.copy_result(snapshot_id, format, row_indices)

    def release_result(self, snapshot_id: str) -> None:
        self._store.release_result(snapshot_id)
