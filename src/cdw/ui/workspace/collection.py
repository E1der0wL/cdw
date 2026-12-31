"""Prepare single and multi-source collections from the same catalog selection."""
from dataclasses import replace

from qtpy.QtCore import Qt

from cdw.domain.contracts import CdwError
from cdw.domain.sql_presets import SqlSource
from cdw.ui.parameters import ParameterDialog
from cdw.ui.sql_presets import BatchDialog


class WorkspaceCollection:
    def __init__(self, page):
        self.page = page
        self.tree = page.schema_tree
        self.registry = page.service.sql_presets

    def _occupied(self):
        return tuple(p.label for p in self.page.result_tabs.retained() if not p.source)

    def collect(self, *, configure=False, table_name=None) -> None:
        page = self.page
        identifier = page.selected_preset_id
        if not self.tree.selectedItems() or page.controller.busy:
            return
        if not identifier or identifier in self.tree.sql_presets or len(self.tree.selectedItems()) > 1:
            self._batch(configure, table_name=table_name)
            return
        try:
            preset = page.service.get_preset(identifier)
        except CdwError as exc:
            page.error_requested.emit(exc)
            return
        table = table_name or preset.table_name
        options = {"table_name": table}
        if not configure and preset.parameters:
            try:
                preset.bind()
            except CdwError:
                configure = True
        if configure:
            dialog = ParameterDialog(preset, page, table=table)
            try:
                if not dialog.exec():
                    return
                preset = dialog.bound
                options = dict(parameters=dialog.parameters, extra_arguments=dialog.extra_arguments,
                               table_name=preset.table_name)
            finally:
                dialog.deleteLater()
        # Move focus before disabling both collect buttons, so Qt cannot tab to SQL fold.
        page.results.setFocus()
        if page.controller.collect(identifier, occupied=self._occupied(), **options):
            page.log(page.TEXT["working"])

    def _batch(self, configure, *, table_name=None):
        selected = self.tree.selectedItems()
        defaults = self.page.service.default_tables()
        files = {t.name: t for t in self.tree.tables}
        sources = []
        for item in selected:
            identifier = self.tree.preset_id(item)
            if identifier in defaults:
                sources.append(SqlSource(defaults[identifier], identifier))
            elif table := files.get(item.data(0, Qt.UserRole)):
                sources.append(SqlSource(table.display_name, path=table.storage_key, schema=table.schema_name,
                                         table_id=table.table_id))
            else:
                return
        try:
            plan = self.registry.plan(sources)
            if table_name:
                plan = replace(plan, result_names=(table_name,))
            reuse = {}
            if configure or len(selected) > 1 or self._needs_inputs(plan):
                dialog = BatchDialog(self.page, plan, result=len(sources) == 1 and bool(plan.queries))
                try:
                    if not dialog.exec():
                        return
                    plan, reuse = dialog.plan, dialog.reuse
                finally:
                    dialog.deleteLater()
            working = self.page.result_tabs.sql_tables() if reuse else None
            plan = replace(plan, occupied=self._occupied(), working=working)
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
