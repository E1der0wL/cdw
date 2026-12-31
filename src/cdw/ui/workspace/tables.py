"""Reconcile collected tables, retained grids and SQL completions on the GUI thread."""
from qtpy.QtCore import QObject


class WorkspaceTables(QObject):
    def __init__(self, page):
        super().__init__(page)
        self.page = page
        self.tree = page.schema_tree
        self.tabs = page.result_tabs
        self._refreshing = False
        self._data_catalog = {}
        self._replaced = set()
        self._partial = False
        self._reset_selection()
        self.tabs.added.connect(self.sync)
        self.tabs.pendingChanged.connect(self.sync)

    def _reset_selection(self):
        self.select_preset = None
        self.attached_path = None
        self.saved_table = None

    def expect_replacement(self, names):
        self._replaced = set(names)
        self._partial = False

    def failed(self, *, batch):
        self._reset_selection()
        self._partial = batch
        if not batch:
            self._replaced.clear()

    def refresh(self, tables, *, path=None):
        tables = tuple(tables)
        self._refreshing = True
        try:
            # Retire old grids before the tree copies their columns into the new catalog.
            self._reconcile(tables, path)
            self.tree.show_tables(tables, path=path, sheets=self.tabs.editor_sheets())
            self.tabs.catalog = self.tree.tables
            self._data_catalog = {t.parts: tuple(name for name, _ in t.columns) for t in self.tree.tables}
        finally:
            self._refreshing = False
        self.sync()
        self.page.sql_panel.reset_chain()
        self._restore_selection()
        self.page._set_busy()

    def _reconcile(self, tables, path):
        previous = {t.name: t for t in self.tree.tables}
        current = {t.name: t for t in tables}
        for pane in self.tabs.retained():
            name = pane.source
            if not name:
                continue
            old, new = previous.get(name), current.get(name)
            if path is not None and (not old or old.storage_key != path):
                continue
            if name in self._replaced:
                # A failed batch can have published only a subset of its tables.
                if self._partial and old == new:
                    continue
                if self._partial and pane.dirty:
                    self.tabs.unlink(pane)
                    continue
                self.tabs.remove_snapshot(pane.snapshot.id)
                self.page.controller.retire_result(pane.snapshot.id)
            elif not new or (old and old.table_id and new.table_id != old.table_id):
                self.tabs.unlink(pane)
        self._replaced.clear()
        self._partial = False

    def _restore_selection(self):
        tree = self.tree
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
            tree.setCurrentItem(item)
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
