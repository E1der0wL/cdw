"""Manage the lifecycle of table-property tabs in the data workspace."""
from pathlib import Path

from cdw.i18n import tr
from cdw.ui.schema_editor import SchemaEditor, SchemaSources
from cdw.ui.widgets import CdwMessageBox


class WorkspaceProperties:
    def __init__(self, page):
        self.page = page
        self.tree = page.schema_tree
        self.tabs = page.result_tabs
        self.sources = SchemaSources(self.tabs.last_data, lambda: (*self.tree.tables, *page.table_tree.tables))
        page.table_tree.schema_requested.connect(self.open_table)
        self.tree.schema_requested.connect(self.open_table)
        self.tree.new_table_requested.connect(self.open)
        page.results.schema_requested.connect(lambda: self.open(sheet=True))
        page.results.properties_requested.connect(self.open_linked)

    def open_linked(self, path, name):
        table = next((t for t in self.tree.tables if t.storage_key == path
                      and t.schema_name == "main" and t.display_name == name), None)
        if table:
            self.open_table(table)

    def open_table(self, table):
        if self.tree.can_edit_schema(table):
            self.open(table.storage_key, table.display_name)
        else:
            self.open(source=table)

    def open(self, path=None, name=None, *, source=None, sheet=False, plan_columns=(), on_finish=None, definition=None):
        if self.page.controller.busy or self.page.editor is not None:
            if self.page.editor is not None:
                CdwMessageBox.warning(self.page, tr("schema.properties"), tr("schema.close_first"))
            return
        key = (Path(path).resolve(), name.casefold()) if path and name else None
        for tab in self.tabs.properties_tabs():
            if (key and key == tab.target_key) or (source and source.name == tab.source_key):
                self.tabs.setCurrentWidget(tab)
                return tab
        editor = SchemaEditor(self.page.controller, self.sources, theme=self.page.theme, plan_columns=plan_columns)
        editor.error_requested.connect(self.page.error_requested)
        editor.activate_requested.connect(lambda: self.tabs.setCurrentWidget(editor))
        editor.renamed.connect(self.tabs.rename_table)
        editor.saved.connect(self._schema_saved)
        editor.pendingChanged.connect(self.page.tables.sync)
        editor.on_finish = on_finish
        editor.closed.connect(lambda: editor.on_finish(None) if editor.on_finish else None)
        self.page.results.toolbar.row.addWidget(editor.actions, 1)
        self.tabs.add_properties(editor)
        if definition is not None:
            editor.path_edit.setText(str(path))
            editor._show_definition(definition)
        elif name:
            editor.target_key = key
            editor.load_file(path, name)
        elif source:
            editor.source_key = source.name
            editor.import_table(source)
        else:
            editor.start_new(path, sheet=sheet)
            editor.name_edit.setFocus()
        return editor

    def _schema_saved(self, editor):
        self.page.workspace_presets.refresh()
        path, name = editor.path_edit.text(), editor.original.name
        editor.source_key = None
        self.page.log(tr("schema.applied").format(name=name))
        if editor.on_finish:
            finish, editor.on_finish = editor.on_finish, None
            self.tabs.remove_properties(editor)
            finish(editor)
            return
        self.page.tables.saved_table = (path, "main", name)
        if path in self.tree.linked_files:
            self.page.controller.context()
        else:
            self.page.controller.attach_database(path)

    def prepare_close(self, path, name=None):
        if not path:
            return True
        file = Path(path).resolve()
        tabs = [p for p in self.tabs.properties_tabs()
                if p.target_key and p.target_key[0] == file and (name is None or p.target_key[1] == name.casefold())]
        if not all(p.confirm_discard() for p in tabs):
            return False
        self.page.operations.closing_properties = tabs
        return True
