"""Data page actions. SQL editing stays in the page's existing SQL editor."""

from qtpy.QtCore import Qt

from cdw.domain.contracts import CdwError, ErrorCode, StorageMode
from cdw.i18n import tr
from cdw.ui.design.icons import IconName
from cdw.ui.design.spec import ButtonVariant
from cdw.ui.preset_delete import CatalogDeleteDialog
from cdw.ui.sql_presets import CopyPresetDialog, SqlPresetDialog, TaskInputsDialog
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
        self.tree.edit_preset_requested.connect(page.edit_preset)
        self.tree.copy_preset_requested.connect(self.copy_preset)
        self.tree.delete_requested.connect(self.remove)

    def refresh(self):
        self.tree.sql_presets = self.registry.definitions()
        self.tree.presets = [*self.page.service.preset_choices(),
                             *((p.id, p.name, StorageMode.MEMORY, p.qualified_table)
                               for p in self.tree.sql_presets.values())]

    def copy_preset(self):
        identifier = self.page.selected_preset_id
        if not identifier or self.page.controller.busy:
            return
        try:
            original = self.tree.sql_presets.get(identifier) or self.page.service.get_preset(identifier)
        except CdwError as exc:
            self.page.error_requested.emit(exc)
            return
        dialog = CopyPresetDialog(self.page, original)
        try:
            if dialog.exec():
                self.page.refresh_presets(dialog.saved.id)
                self.page.log(self.page.TEXT["saved"].format(name=dialog.saved.name))
        finally:
            dialog.deleteLater()

    def edit(self):
        preset = self.tree.sql_presets.get(self.page.selected_preset_id)
        if not preset or self.page.controller.busy:
            return
        self.page.select_data()
        current = self.page.sql_editor.toPlainText()
        if current.strip() and current != preset.sql:
            if CdwMessageBox.question(self.page, CdwMessageBox.Action.LOAD_SQL,
                                      tr("sqlpreset.replace").format(name=preset.name)) != CdwMessageBox.Yes:
                return
        self.page.drafts.remember(current)
        self.page.sql_panel.reset_chain()
        self.page.sql_panel.replace_query(preset.sql)
        self.editing = preset
        self.page._update_helpers()
        self.page.sql_panel.focus_editor()
        self.page.log(tr("sqlpreset.loaded").format(name=preset.name))

    def remove(self):
        """The toolbar and context menu both act on the selected node only."""
        selected = self.tree.selectedItems()
        if len(selected) != 1 or self.page.controller.busy:
            return
        item = selected[0]
        identifier = item.data(0, self.tree.PRESET_ROLE)
        table = item.data(0, Qt.UserRole)
        path = self.tree.selected_file()
        if (not identifier and not table) or self.tree.linked_files.get(path, False):
            return
        name = item.text(1) if identifier else None
        try:
            expected = None
            if identifier:
                expected = self.tree.sql_presets.get(identifier) or self.page.service.get_preset(identifier)
                if expected.name != name:
                    raise CdwError(ErrorCode.EDIT_CONFLICT)
            refs = self.page.service.preset_references(identifier) if identifier else ()
        except CdwError as exc:
            self.page.error_requested.emit(exc)
            return
        dialog = CatalogDeleteDialog(self.page, table=table, preset=name, path=path, references=refs,
                                     collected=bool(identifier and item.childCount()))
        try:
            if not dialog.exec():
                return
            if identifier:
                self.page.controller.delete_preset(identifier, expected=expected)
            elif temporary := item.data(0, self.tree.TEMP_ROLE):
                self.page.controller.release_result(temporary)
            elif table:
                source = next((t for t in self.tree.tables if t.name == table), None)
                if source and path and not self.page.schema_tabs.prepare_close(path, source.display_name):
                    return
                if self.page.controller.execute_change(None, f"DROP TABLE {table}"):
                    self.page.tables.expect_replacement((table,))
        finally:
            dialog.deleteLater()

    def bind_sheet(self, pane):
        sql = pane.snapshot.executed_sql
        if not sql:
            return
        try:
            inputs = self.registry.preview_inputs(sql, self.tree.tables)
        except CdwError:
            # A transient result must not acquire an owner from a later registration.
            return
        pane.preset_inputs = self.registry.preset_bindings(inputs)

    def _check_origin(self, sql, inputs, from_editor):
        pane = self.page.result_tabs.current_pane()
        if pane and sql == pane.snapshot.executed_sql and not (from_editor and self.editing):
            if pane.preset_inputs != self.registry.preset_bindings(inputs):
                raise CdwError(ErrorCode.INVALID_QUERY, tr("session.source_changed"))
        return inputs

    def _persistent_inputs(self, sql, from_editor):
        inputs = self.registry.preview_inputs(sql, *self._context(from_editor))
        return self._check_origin(sql, inputs, from_editor)

    def task_source(self):
        pane = self.page.result_tabs.current_pane()
        if pane:
            return pane.snapshot.executed_sql
        if self.page.result_tabs.currentWidget() is not None:
            return None
        items = self.tree.selectedItems()
        name = items[0].data(0, Qt.UserRole) if len(items) == 1 else None
        return self.page.PREVIEW_SQL.format(table=name) if name else None

    def _context(self, from_editor):
        pane = self.page.result_tabs.current_pane()
        bindings = pane.snapshot.sheet_inputs if pane else ()
        if not from_editor and bindings:
            self.page.result_tabs.editor_sheets(bindings)
        sheets = self.page.result_tabs.editor_sheets()
        previous = self.editing.sources if from_editor and self.editing else ()
        return self.tree.tables, sheets, previous

    def preview_inputs(self, sql, *, from_editor=False, references=None):
        # None means unresolved. An empty tuple is a valid source-free SQL preset.
        if not sql or self.page.controller.busy:
            return None
        try:
            inputs = self.registry.preview_inputs(sql, *self._context(from_editor),
                                                  references=references)
            return self._check_origin(sql, inputs, from_editor)
        except CdwError:
            return None

    def create_task(self, *, from_editor=False):
        if self.page.controller.busy or self.page.properties:
            return
        sql = self.page.sql_editor.toPlainText() if from_editor else self.task_source()
        if not sql or not sql.strip():
            return
        pane = self.page.result_tabs.current_pane()
        try:
            inputs = self._persistent_inputs(sql, from_editor)
            configurable = []
            for src in inputs:
                if src.path or src.preset_id in self.tree.sql_presets:
                    continue
                recent = self.registry.recent.get(src.parts)
                if (src.parameters or src.extra_arguments or
                        (recent and recent.preset_id == src.preset_id and recent.extra_arguments) or
                        self.page.service.get_preset(src.preset_id).parameters):
                    configurable.append(src)
            if configurable:
                dialog = TaskInputsDialog(self.page, inputs, configurable)
                try:
                    if not dialog.exec():
                        return
                    inputs = dialog.bound
                finally:
                    dialog.deleteLater()
            plan = self.registry.plan_from_inputs(sql, inputs)
        except CdwError as exc:
            self.page.error_requested.emit(exc)
            return
        if not from_editor and pane and (pane.dirty or pane.proxy.has_filters_or_sort):
            if CdwMessageBox.question(self.page, CdwMessageBox.Action.MAKE_TASK,
                                      tr("plan.recollect")) != CdwMessageBox.Yes:
                return
        self.page.task_requested.emit(plan)

    def save(self):
        sql = self.page.sql_editor.toPlainText()
        try:
            inputs = self._persistent_inputs(sql, True)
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
