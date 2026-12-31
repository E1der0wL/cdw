"""Resolve the inputs for a SQL tool against the catalog, open sheets and the current query."""
from collections import Counter
from pathlib import Path

from qtpy.QtCore import Qt

from cdw.domain.contracts import CdwError, StorageMode
from cdw.domain.sql_names import unique_name
from cdw.i18n import tr


class WorkspaceTools:
    def __init__(self, panel, tree, tabs, controller, selected_preset_id, preview_sql, log):
        self.panel = panel
        self.tree = tree
        self.tabs = tabs
        self.controller = controller
        self.selected_preset_id = selected_preset_id
        self.preview_sql = preview_sql
        self.log = log
        self.actions = panel.menu.actions()
        panel.requested.connect(self.configure)

    def set_available(self, available):
        for control in (*self.panel.buttons.values(), *self.actions):
            control.setEnabled(available)

    def configure(self, kind):
        if not self.panel.actions.isEnabled():
            return
        sql = self.panel.editor.toPlainText()
        tables = self.tree.tables
        # The catalog already contains columns for the default table query.
        base = next((t.name for t in tables if sql == self.preview_sql.format(table=t.name)), None)
        if sql.strip() and not base:
            self.controller.query_columns(self.selected_preset_id(), sql, kind, self.tabs.editor_sheets())
        else:
            self.prepare(kind, sql, base=base)

    def prepare(self, kind, sql, *, base=None, columns=None):
        if self.panel.editor.toPlainText() != sql:
            return
        tables = self.tree.tables
        schemas = {t.name: dict(t.columns) for t in tables}
        counts = Counter(t.display_name for t in tables)
        labels = {}
        used = set()
        for table in tables:
            label = table.display_name
            if counts[label] > 1:
                group = tr("common.preset") if table.storage_mode == StorageMode.MEMORY else Path(table.storage_key).name
                label = f"{label} · {group}"
            if label in used:
                label = f"{label} · {table.name}"
            labels[table.name] = label
            used.add(label)
        pane = self.tabs.current_pane()
        for sheet in self.tabs.editor_sheets():
            if sheet.name not in schemas:
                if not sql.strip() and pane and pane.snapshot is sheet.snapshot:
                    base = sheet.name
                schemas[sheet.name] = {f.name: f.dtype for f in sheet.grid.fields}
                labels[sheet.name] = f"{sheet.name} · {tr('ui.pages.sql.text.workspace')}"
        item = self.tree.currentItem()
        selected = item.data(0, Qt.UserRole) if item else None
        draft = []
        if columns is not None:
            base = unique_name("current_sql", [*labels, *labels.values()])
            labels[base] = tr("plan.current_sql")
            schemas[base] = columns
            draft.append(dict(kind="sql", name=base, sql=sql))
        if not schemas:
            return
        if not base:
            base = selected if selected in schemas else next(iter(schemas))
        step = self.panel.prepare(kind, schemas, base, right=selected, labels=labels)
        if step is None:
            return
        try:
            self.panel.insert([*draft, step], schemas, lambda steps: self.controller.service.workspace_sql(tables, steps))
        except (CdwError, ValueError, KeyError) as error:
            self.log(str(error))
            return
        self.panel.focus_editor()
