"""Apply worker results to the workspace on the GUI thread."""
from qtpy.QtCore import QObject

from cdw.i18n import tr
from cdw.ui.controller import Operation
from cdw.ui.workspace.upload import UploadRetry


class WorkspaceOperations(QObject):
    def __init__(self, page):
        super().__init__(page)
        self.page = page
        self.closing_properties = ()
        self.handlers = {
            Operation.BOOT: self._boot,
            Operation.RESTORE: self._restore,
            Operation.QUERY_COLUMNS: self._query_columns,
            Operation.CONTEXT: self._context,
            Operation.REFRESH_DATABASE: self._refresh_database,
            Operation.ATTACH_DATABASE: self._attach_database,
            Operation.DETACH_DATABASE: self._detach_database,
            Operation.BATCH: self._batch,
            Operation.COLLECT: self._collect,
            Operation.DELETE_PRESET: self._delete_preset,
        }
        page.controller.completed.connect(self.completed)
        page.controller.failed.connect(self.failed)

    def failed(self, operation, error):
        self.page.sheet_sql.submitted_from = None
        self.closing_properties = ()
        if operation == Operation.BATCH and self.page.controller.accepting:
            self.page.controller.context()

    def completed(self, operation, value):
        page = self.page
        if not page.controller.accepting:
            return
        if operation in (Operation.CHANGE, Operation.DETACH_DATABASE):
            for editor in self.closing_properties:
                page.result_tabs.remove_properties(editor)
            self.closing_properties = ()
        if operation == Operation.QUERY:
            page.sheet_sql.submitted_from = None
        if handler := self.handlers.get(operation):
            handler(value)
        elif operation == Operation.SAVE_DATABASE and isinstance(value, UploadRetry):
            return
        elif operation in (Operation.CHANGE, Operation.TASK, Operation.SAVE_DATABASE):
            if operation == Operation.CHANGE:
                page.log(tr("data.dropped") if value is None else tr("data.changed").format(count=value))
            page.controller.context()
        page._set_busy()

    def _boot(self, value):
        page = self.page
        page.workspace_presets.refresh()
        page.presets_changed.emit()
        if not page.session.start():
            page.controller.context()

    def _restore(self, value):
        page = self.page
        page.session.finish(value)

    def _query_columns(self, value):
        page = self.page
        kind, sql, columns = value
        page.tools.prepare(kind, sql, columns=columns)

    def _context(self, value):
        page = self.page
        page._show_tables(value)

    def _refresh_database(self, value):
        page = self.page
        path, tables = value
        page._show_tables(tables, path=path)

    def _attach_database(self, value):
        page = self.page
        path, readonly = value
        page.schema_tree.linked_files[path] = readonly
        page._attached_path = path
        page.log((tr("dbfile.readonly") if readonly else tr("dbfile.attached")).format(path=path))
        page.controller.context()

    def _detach_database(self, value):
        page = self.page
        page.schema_tree.linked_files.pop(value, None)
        page.result_tabs.detach_database(value)
        page.log(tr("dbfile.detached").format(path=value))
        page.controller.context()

    def _batch(self, value):
        page = self.page
        page.schema_tree.linked_files.update(value.files)
        page._show_tables(value.tables)
        page.log(tr("sqlpreset.complete").format(count=len(value.outputs)))
        for message in value.stderr:
            page.log_details_requested.emit(message)
        item = page.schema_tree.collected.get(value.outputs[-1]) if value.outputs else None
        if item:
            page.schema_tree.clearSelection()
            page.schema_tree.setCurrentItem(item)
            page._open_table(item)

    def _collect(self, value):
        page = self.page
        result, tables = value
        page._show_tables(tables)
        page.log(page.TEXT["collected"].format(inserted=result.inserted_rows, total=result.total_rows, seconds=result.elapsed_seconds))
        item = page.schema_tree.collected.get(page.collection.pending_table)
        page.collection.pending_table = None
        if item:
            page.schema_tree.setCurrentItem(item)
            page._open_table(item)
        if result.stderr:
            page.log_details_requested.emit(result.stderr)

    def _delete_preset(self, value):
        page = self.page
        if page.workspace_presets.editing and page.workspace_presets.editing.id == value:
            page.workspace_presets.editing = None
        page.log(tr("preset.deleted"))
        page.refresh_presets()
