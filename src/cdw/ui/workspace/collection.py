"""Prepare single and multi-source collections from the same catalog selection."""
from qtpy.QtCore import Qt

from cdw.domain.contracts import CdwError
from cdw.domain.sql_names import source_table_name
from cdw.domain.sql_presets import SqlSource
from cdw.ui.parameters import ParameterDialog
from cdw.ui.sql_presets import BatchDialog


class WorkspaceCollection:
    def __init__(self, page):
        self.page = page
        self.tree = page.schema_tree
        self.registry = page.service.sql_presets
        self.pending_table = None

    def collect(self, *, configure=False, table_name=None) -> None:
        page = self.page
        identifier = page.selected_preset_id
        if not identifier or page.controller.busy:
            return
        if identifier in self.tree.sql_presets or len(self.tree.selectedItems()) > 1:
            self._batch(configure, table_name=table_name)
            return
        try:
            preset = page.service.get_preset(identifier)
        except CdwError as exc:
            page.error_requested.emit(exc)
            return
        selected = self.tree.selectedItems()[0].data(0, Qt.UserRole)
        table = table_name or next((t.display_name for t in self.tree.tables if t.name == selected), preset.table_name)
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
        name = source_table_name(options["table_name"])
        if not self._confirm_replacement({name}):
            return
        # Move focus before disabling both collect buttons, so Qt cannot tab to SQL fold.
        page.results.setFocus()
        if page.controller.collect(identifier, **options):
            self.pending_table = name
            page.tables.expect_replacement((name,))
            page.log(page.TEXT["working"])

    def _batch(self, configure, *, table_name=None):
        selected = self.tree.selectedItems()
        defaults = self.page.service.default_tables()
        tables = {t.name: t.display_name for t in self.tree.tables}
        sources = []
        for item in selected:
            identifier = self.tree.preset_id(item)
            if identifier not in defaults:
                return
            table = table_name or tables.get(item.data(0, Qt.UserRole), defaults[identifier])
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
        replaced = {s.qualified for s in plan.sources if not s.path and s.qualified not in reuse}
        replaced.update(q.qualified_table for q in plan.queries)
        if not self._confirm_replacement(replaced):
            return
        self.page.results.setFocus()
        if self.page.controller.collect_many(plan, reuse):
            self.page.tables.expect_replacement(replaced)
            self.page.log(self.page.TEXT["working"])

    def _confirm_replacement(self, names):
        return all(pane.confirm_discard() for pane in self.page.result_tabs.retained() if pane.source in names)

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
