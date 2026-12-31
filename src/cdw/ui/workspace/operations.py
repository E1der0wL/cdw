"""Apply worker results to the workspace on the GUI thread."""
from qtpy.QtCore import QObject

from cdw.domain.sql_names import source_table_name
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
            Operation.EDIT_TABLES: page.tables.edited,
        }
        page.controller.completed.connect(self.completed)
        page.controller.failed.connect(self.failed)

    def failed(self, operation, error):
        self.page.tables._reset_selection()
        self.page.sheet_sql.submitted_from = None
        self.closing_properties = ()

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
        page.tables.refresh(value)

    def _refresh_database(self, value):
        page = self.page
        path, tables = value
        page.tables.refresh(tables, path=path)

    def _attach_database(self, value):
        page = self.page
        path, readonly = value
        page.schema_tree.linked_files[path] = readonly
        page.tables.attached_path = path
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
        page.tables.refresh(value.tables, outputs_only=True)
        page.log(tr("sqlpreset.complete").format(count=len(value.outputs)))
        for message in value.stderr:
            page.log_details_requested.emit(message)
        page.table_tree.reveal_outputs(value.outputs)

    def _collect(self, value):
        page = self.page
        result, tables = value
        page.tables.refresh(tables, outputs_only=True)
        page.log(page.TEXT["collected"].format(inserted=result.inserted_rows, total=result.total_rows, seconds=result.elapsed_seconds))
        page.table_tree.reveal_outputs((source_table_name(result.table_name),))
        if result.stderr:
            page.log_details_requested.emit(result.stderr)

    def _delete_preset(self, value):
        page = self.page
        if page.workspace_presets.editing and page.workspace_presets.editing.id == value:
            page.workspace_presets.editing = None
        page.log(tr("preset.deleted"))
        page.refresh_presets()
