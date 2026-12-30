"""Data page actions. SQL editing stays in the page's existing SQL editor."""
from qtpy.QtCore import Qt

from cdw.domain.contracts import CdwError, StorageMode
from cdw.domain.sql_presets import SqlSource
from cdw.i18n import tr
from cdw.ui.design.icons import IconName
from cdw.ui.design.spec import ButtonVariant
from cdw.ui.sql_presets import BatchDialog, SqlPresetDialog
from cdw.ui.widgets import CdwButton, CdwMessageBox


class WorkspacePresets:
    def __init__(self, page):
        self.page = page
        self.tree = page.schema_tree
        self.registry = page.service.sql_presets
        self.editing = None
        self.save_button = CdwButton(tr("ui.pages.sql.text.save_table"), variant=ButtonVariant.TOOL,
                                     icon=IconName.SAVE, theme=page.theme)
        self.save_button.setObjectName("save_sql_preset")
        self.save_button.clicked.connect(self.save)
        page.sql_panel.toolbar.row.addWidget(self.save_button)
        self.tree.edit_sql_requested.connect(self.edit)
        self.tree.delete_sql_requested.connect(self.remove)

    def refresh(self):
        self.tree.sql_presets = self.registry.definitions()
        self.tree.presets = [*self.page.service.preset_choices(),
                             *((p.id, p.name, StorageMode.MEMORY, p.qualified_table)
                               for p in self.tree.sql_presets.values())]

    def edit(self):
        preset = self.tree.sql_presets.get(self.page.selected_preset_id)
        if not preset or self.page.controller.busy:
            return
        current = self.page.sql_editor.toPlainText()
        if current.strip() and current != preset.sql:
            if CdwMessageBox.question(self.page, tr("sqlpreset.edit"),
                                      tr("sqlpreset.replace").format(name=preset.name)) != CdwMessageBox.Yes:
                return
        self.page.sql_panel.reset_chain()
        self.page.sql_panel.replace_query(preset.sql)
        self.editing = preset
        self.page.sql_panel.focus_editor()
        self.page.log(tr("sqlpreset.loaded").format(name=preset.name))

    def remove(self):
        preset = self.tree.sql_presets.get(self.page.selected_preset_id)
        if not preset or self.page.controller.busy:
            return
        if CdwMessageBox.question(self.page, tr("sqlpreset.delete"),
                                  tr("sqlpreset.confirm_delete").format(name=preset.name)) != CdwMessageBox.Yes:
            return
        try:
            self.registry.remove(preset.id)
            if self.editing and preset.id == self.editing.id:
                self.editing = None
            self.page.refresh_presets()
        except CdwError as exc:
            self.page.error_requested.emit(exc)

    def save(self):
        sql = self.page.sql_editor.toPlainText()
        try:
            inputs = self.registry.discover(sql, self.tree.tables, self.editing.sources if self.editing else ())
        except CdwError as exc:
            self.page.error_requested.emit(exc)
            return
        dialog = SqlPresetDialog(self.page, sql, inputs, self.editing)
        try:
            if dialog.exec():
                self.editing = dialog.saved
                self.page.log(self.page.TEXT["saved"].format(name=dialog.saved.name))
                self.page.refresh_presets(dialog.saved.id)
        finally:
            dialog.deleteLater()

    def collect(self, configure):
        selected = self.tree.selectedItems()
        defaults = {s.id: s.table_name for s in self.page.service.metadata.workspace_sources()}
        tables = {t.name: t.display_name for t in self.tree.tables}
        sources = []
        for item in selected:
            identifier = item.data(0, self.tree.PRESET_ROLE)
            if identifier not in defaults:
                return
            table = tables.get(item.data(0, Qt.UserRole), defaults[identifier])
            sources.append(SqlSource(table, identifier))
        if not sources:
            return
        try:
            plan = self.registry.plan(sources)
            reuse = set()
            if configure or len(plan.sources) > 1 or len(selected) > 1 or self._needs_inputs(plan):
                dialog = BatchDialog(self.page, plan, result=len(sources) == 1 and bool(plan.queries))
                try:
                    if not dialog.exec():
                        return
                    plan, reuse = dialog.plan, dialog.reuse
                finally:
                    dialog.deleteLater()
        except CdwError as exc:
            self.page.error_requested.emit(exc)
            return
        self.page.results.setFocus()
        if self.page.controller.collect_many(plan, reuse):
            self.page.log(self.page.TEXT["working"])

    def _needs_inputs(self, plan):
        for source in plan.sources:
            if source.path:
                continue
            preset = self.page.service.get_preset(source.preset_id)
            try:
                preset.bind(dict(source.parameters), source.table, extra_arguments=source.extra_arguments)
            except CdwError:
                return True
        return False
