"""Reconcile collected tables, retained grids and SQL completions on the GUI thread."""
from dataclasses import replace

from qtpy.QtCore import QObject, Qt

from cdw.domain.contracts import StorageMode
from cdw.domain.sql_names import source_table_name
from cdw.i18n import tr
from cdw.ui.controller import Operation
from cdw.ui.preset_delete import CatalogDeleteDialog


class WorkspaceTables(QObject):
    def __init__(self, page):
        super().__init__(page)
        self.page = page
        self.tree = page.table_tree
        self.sources = page.schema_tree
        self.tabs = page.result_tabs
        self._refreshing = False
        self._data_catalog = {}
        self._reset_selection()
        self.tree.delete_requested.connect(self.remove)
        self.tree.rename_requested.connect(self.rename)
        self.tabs.renameRequested.connect(self.rename)
        page.delete_table_button.clicked.connect(self.remove)
        page.rename_button.clicked.connect(self.rename_selected)
        self.tabs.added.connect(self.sync)
        self.tabs.pendingChanged.connect(self.sync)

    def _reset_selection(self):
        self.select_preset = None
        self.attached_path = None
        self.saved_table = None

    def selection(self):
        names = [item.data(0, Qt.UserRole) for item in self.tree.selectedItems()]
        return names if all(names) else []

    def rename_selected(self):
        selected = self.selection()
        if len(selected) == 1:
            self.rename(selected[0])

    def rename(self, name):
        if self.page.controller.busy:
            return
        if name in self.tree.collected:
            label = self.tree.collected[name].text(1)
            self.tabs.request_name(label, lambda target: self._edit([name], target))
        elif pane := self.tabs.table(name):
            self.tabs.request_name(pane.label, lambda target: self.tabs.set_label(pane, target))

    def remove(self):
        names = self.selection()
        if not names or self.page.controller.busy:
            return
        labels = [item.text(1) for item in self.tree.selectedItems()]
        dialog = CatalogDeleteDialog(self.page, table="\n".join(labels))
        try:
            if dialog.exec():
                self._edit(names)
        finally:
            dialog.deleteLater()

    def _edit(self, names, rename_to=""):
        physical = tuple(t.display_name for t in self.tree.tables if t.name in names)
        service = self.page.service
        if not physical and len(names) == 1:
            self.page.controller.release_result(self.tabs.table(names[0]).snapshot.id)
            return

        def work():
            if physical:
                service.edit_working(physical, rename_to)
            return names, rename_to

        self.page.controller.submit(Operation.EDIT_TABLES, work)

    def edited(self, result):
        names, rename_to = result
        for name in names:
            pane = self.tabs.table(name)
            if not pane:
                continue
            if rename_to:
                previous = pane.label
                pane.source = source_table_name(rename_to)
                pane.source_alias = rename_to
                pane.preset_inputs = tuple((rename_to if alias == previous else alias, identifier)
                                           for alias, identifier in pane.preset_inputs)
                before = pane.snapshot.editor_sql
                pane.snapshot = replace(pane.snapshot, source_name=pane.source, title=rename_to,
                                        editable_table=pane.source, executed_sql=self.page.PREVIEW_SQL.format(table=pane.source))
                if before and pane.sql_buffer.document.toPlainText() == before:
                    pane.sql_buffer.reset_query(pane.snapshot.editor_sql)
                self.tabs.set_label(pane, rename_to)
            else:
                self.tabs.remove_snapshot(pane.snapshot.id)
                self.page.controller.retire_result(pane.snapshot.id)
        if not rename_to:
            self.page.log(tr("data.dropped"))
        self.page.controller.context()

    def refresh(self, tables, *, path=None, outputs_only=False):
        tables = tuple(tables)
        self._refreshing = True
        try:
            if not outputs_only:
                self.sources.show_tables((t for t in tables if t.storage_mode == StorageMode.FILE), path=path)
            if path is None:
                self.tree.show_tables(t for t in tables if t.storage_mode == StorageMode.MEMORY)
            self.tabs.catalog = self.tree.tables
            origins = {t.name: t.origin for t in self.tree.tables if t.origin}
            for pane in self.tabs.retained():
                if (origin := origins.get(pane.source)) and pane.snapshot.origin != origin:
                    pane.snapshot = replace(pane.snapshot, origin=origin)
            self._data_catalog = {t.parts: tuple(name for name, _ in t.columns) for t in self.tree.tables}
        finally:
            self._refreshing = False
        self.sync()
        self.page.sql_panel.reset_chain()
        if not outputs_only:
            self._restore_selection()
        self.page._set_busy()

    def _restore_selection(self):
        tree = self.sources
        item = tree.preset_items.get(self.select_preset)
        self.select_preset = None
        if self.attached_path:
            item = next((tree.linked_items[t.name] for t in tree.tables
                         if t.storage_key == self.attached_path), None)
            self.attached_path = None
        if self.saved_table:
            item = next((tree.linked_items[t.name] for t in tree.tables
                         if (t.storage_key, t.schema_name, t.display_name) == self.saved_table), item)
            self.saved_table = None
        if not item and not tree.selectedItems():
            item = next(iter(tree.preset_items.values()), None)
        if item:
            item.parent().setExpanded(True)
            tree.select_only(item)
            tree.scrollToItem(item)

    def sync(self):
        if self._refreshing:
            return
        sheets = self.tabs.editor_sheets()
        self.tree.sync_working_tables(sheets)
        if prop := self.page.properties:
            self.page.sql_editor.set_catalog(prop.catalog, ddl=True)
        else:
            catalog = dict(self._data_catalog)
            sources = {t.name: t.parts for t in self.tree.tables}
            names = {parts[-1].casefold() for parts in sources.values()}
            for sheet in sheets:
                key = sources.get(sheet.source) if sheet.source else (
                    sheet.parts if sheet.name in names else (sheet.name,))
                if key:
                    catalog[key] = tuple(f.name for f in sheet.grid.fields)
            self.page.sql_editor.set_catalog(catalog, workspace=True)
