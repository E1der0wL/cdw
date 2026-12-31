from __future__ import annotations

from cdw.i18n import tr
from qtpy.QtCore import Qt, Signal
from qtpy.QtGui import QKeySequence, QShortcut

from cdw.domain.contracts import CdwError
from cdw.domain.sql_names import quote_identifier
from cdw.ui.workspace.operations import WorkspaceOperations
from cdw.ui.query_sections import CatalogTree, QueryResultsSection
from cdw.ui.workspace.drafts import SqlDrafts
from cdw.ui.sql_editor import SqlEditorPanel
from cdw.ui.workspace.tools import WorkspaceTools
from cdw.ui.workspace.collection import WorkspaceCollection
from cdw.ui.panels import Panel, PaneIconButton
from cdw.ui.preset_editor import PresetEditor
from cdw.ui.workspace.properties import WorkspaceProperties
from cdw.ui.workspace_editor import EditablePage
from cdw.ui.workspace.presets import WorkspacePresets
from cdw.ui.workspace.readiness import SqlReadiness
from cdw.ui.workspace.session import WorkspaceSession
from cdw.ui.workspace.sheet_sql import SheetSqlSession
from cdw.ui.design.icons import IconName
from cdw.ui.design.spec import ButtonVariant, LayoutRole
from cdw.ui.workspace_toolbar import ToolbarButton
from cdw.ui.widgets import (CdwButton, CdwFileDialog, CdwHBoxLayout, CdwHeaderMenu, CdwIconButton,
                            CdwLabel, CdwSectionSplitter)

from cdw.ui.pages.base import PageId, PageSpec


class SqlPage(EditablePage):
    # The catalog, SQL editor and workspace already draw their own frames.
    FRAMED = False

    SCHEMA_SPLIT_SIZES = (360, 720)
    QUERY_SPLIT_SIZES = (220, 380)
    QUERY_SHORTCUT = "Ctrl+Return"
    PREVIEW_SQL = "SELECT * FROM {table};"
    TEXT = {
        'catalog': tr('ui.pages.sql.text.catalog'),
        'collect': tr('ui.pages.sql.text.collect'),
        'connected': tr('ui.pages.sql.text.connected'),
        'collected': tr('ui.pages.sql.text.collected'),
        'edit': tr('common.edit'),
        'new': tr('ui.pages.sql.text.new'),
        'no_tables': tr('ui.pages.sql.text.no_tables'),
        'tables': tr('ui.pages.sql.text.tables'),
        'query': tr('ui.pages.sql.text.query'),
        'saved': tr('ui.pages.sql.text.saved'),
        'sql': tr('pages.sql.title'),
        'sql_hint': tr('ui.pages.sql.text.sql_hint'),
        'sql_subtitle': tr('ui.pages.sql.text.sql_subtitle'),
        'task_done': tr('ui.pages.sql.text.task_done'),
        'working': tr('ui.pages.sql.text.working'),
    }

    SPEC = PageSpec(PageId.SQL, TEXT["sql"], TEXT["sql"], TEXT["sql_subtitle"], IconName.DATABASE)
    presets_changed = Signal()
    task_requested = Signal(object)

    def __init__(self, service, task_service, controller, parent=None, *, theme=None):
        self.service = service
        self.task_service = task_service
        self.controller = controller
        self._select_preset = None
        self._attached_path = None
        self._saved_table = None
        super().__init__(parent, theme=theme)
        self.build_content()
        self.tools = WorkspaceTools(self.sql_panel, self.schema_tree, self.result_tabs, self.controller,
                                    self.PREVIEW_SQL, self.log)
        self.sql_panel.menu.addSeparator()
        self.create_task_action = self.sql_panel.menu.addAction(tr("plan.from_sql"))
        self.create_task_action.triggered.connect(lambda: self.workspace_presets.create_task(from_editor=True))
        self.sheet_sql.empty.activate(self)
        self.drafts = SqlDrafts(self)
        self.session = WorkspaceSession(self)
        self.operations = WorkspaceOperations(self)
        self.controller.state_changed.connect(self._set_busy)
        self.query_shortcut = QShortcut(QKeySequence(SqlPage.QUERY_SHORTCUT), self.sql_editor)
        self.query_shortcut.setContext(Qt.WidgetWithChildrenShortcut)
        self.query_shortcut.activated.connect(self.run_query)
        self._set_busy()

    @property
    def selected_preset_id(self):
        items = self.schema_tree.selectedItems()
        return self.schema_tree.preset_id(items[0]) if items else None

    def build_content(self):
        self.catalog = catalog = Panel(SqlPage.TEXT["tables"], side=True, theme=self.theme)
        self.db_menu_button = PaneIconButton(theme=self.theme, label=tr("dbfile.manage"), icon=IconName.DATABASE)
        self.db_menu = CdwHeaderMenu(self.db_menu_button, theme=self.theme)
        self.db_menu_button.clicked.connect(self.db_menu.open_below)
        self.attach_action = self.db_menu.add_command(tr("dbfile.attach"), IconName.DATABASE, self.attach_database)
        self.detach_action = self.db_menu.add_command(tr("dbfile.detach"), IconName.CLOSE, self.detach_database)
        self.schema_action = self.db_menu.add_command(tr("schema.new_table"), IconName.DATABASE_ADD,
                                                      lambda: self.open_schema())
        self.new_button = PaneIconButton(theme=self.theme, label=SqlPage.TEXT["new"], icon=IconName.ADD)
        self.new_button.setObjectName("new_preset")
        self.new_button.clicked.connect(self.create_preset)
        self.edit_button = PaneIconButton(theme=self.theme, label=SqlPage.TEXT["edit"], icon=IconName.EDIT)
        self.edit_button.clicked.connect(self._edit_selected)
        self.collect_button = CdwButton(SqlPage.TEXT["collect"], variant=ButtonVariant.PRIMARY, icon=IconName.PLAY)
        self.collect_button.setObjectName("collect")
        self.collect_button.setProperty("cdwSplit", "main")
        self.collect_button.clicked.connect(self.collect)
        self.collect_options_button = CdwIconButton(tr("args.configure"), variant=ButtonVariant.PRIMARY,
                                                    icon=IconName.CHEVRON_DOWN)
        self.collect_options_button.setProperty("cdwSplit", "options")
        self.collect_options_button.clicked.connect(lambda: self.collect(configure=True))
        self.refresh_tables_button = PaneIconButton(theme=self.theme, label=tr("ui.pages.sql.text.refresh_catalog"), icon=IconName.REFRESH)
        self.refresh_tables_button.clicked.connect(self.refresh_tables)
        self.drop_button = PaneIconButton(theme=self.theme, label=tr("common.delete"), icon=IconName.DELETE)
        self.drop_button.clicked.connect(self.drop_table)
        for button in (self.new_button, self.edit_button, self.refresh_tables_button,
                       self.drop_button, self.db_menu_button):
            catalog.header.addWidget(button)
        self.schema_tree = CatalogTree(theme=self.theme)
        self.schema_tree.refresh_requested.connect(self.refresh_tables)
        self.schema_tree.detach_requested.connect(self.detach_database)
        self.schema_tree.open_requested.connect(self._open_table)
        self.schema_tree.sql_requested.connect(self._open_sql)
        self.schema_tree.rename_requested.connect(self._rename_temporary)
        self.schema_tree.itemSelectionChanged.connect(self._set_busy)
        catalog.content.addWidget(self.schema_tree, 1)
        collect_row = CdwHBoxLayout(role=LayoutRole.FLUSH, theme=self.theme)
        collect_row.addWidget(self.collect_button, 1)
        collect_row.addWidget(self.collect_options_button)
        catalog.content.addLayout(collect_row)
        self.sql_panel = SqlEditorPanel(theme=self.theme)
        self.fold_button = self.sql_panel.fold_button
        self.sql_editor = self.sql_panel.editor
        self.sql_editor.setObjectName("sql_editor")
        self.sql_editor.setAccessibleDescription(SqlPage.TEXT["sql_hint"])
        self.workspace_presets = WorkspacePresets(self)
        self.save_sql_button = self.workspace_presets.save_button
        self.readiness = SqlReadiness(self, self.service.sql_presets.analyze)
        self.readiness.changed.connect(self._update_helpers)
        self.sql_editor.textChanged.connect(self._update_helpers)
        self.query_button = ToolbarButton(SqlPage.TEXT["query"], IconName.PLAY, theme=self.theme)
        self.query_button.setObjectName("query")
        self.query_button.clicked.connect(self.run_query)
        self.sql_panel.toolbar.row.addWidget(self.query_button)
        self.results = QueryResultsSection(self.controller, self.task_service,
                                           self.service.config.data_directory, theme=self.theme)
        self.results.log.connect(self.log)
        self.results.error.connect(self.error_requested)
        self.results.tasks_requested.connect(lambda: self.navigate_requested.emit(PageId.TASKS))
        self.result_tabs = self.results.result_tabs
        self.sql_mode = CdwLabel(tr("schema.properties"), theme=self.theme)
        self.sql_panel.toolbar.row.insertWidget(4, self.sql_mode)
        self.sql_mode.hide()
        self.sheet_sql = SheetSqlSession(self)
        self._data_catalog = {}
        self._discarded_sources = set()
        self.result_tabs.currentChanged.connect(self.sheet_sql.switch)
        self.result_tabs.added.connect(self.workspace_presets.bind_sheet)
        self.result_tabs.added.connect(self._sync_catalog)
        self.result_tabs.added.connect(self._update_helpers)
        self.result_tabs.pendingChanged.connect(self._sync_catalog)
        self.result_tabs.pendingChanged.connect(self._update_helpers)
        self.schema_tabs = WorkspaceProperties(self)
        self.collection = WorkspaceCollection(self)
        self.share_button = self.results.share_button
        self.task_button = self.results.task_button
        self.task_menu = CdwHeaderMenu(self.task_button, theme=self.theme)
        self.make_task = self.task_menu.add_command(tr("plan.make_task"), IconName.ADD,
                                                     self.workspace_presets.create_task)
        self.send_task = self.task_menu.add_command(tr("plan.send_task"), IconName.PLAY,
                                                     self.results.run_result_task)
        self.task_button.clicked.connect(self.task_menu.open_below)
        self.undo_button = self.results.undo_button
        self.redo_button = self.results.redo_button
        self.database_button = self.results.database_button
        self.query_split = self.sql_panel.split_with(self.results, self.QUERY_SPLIT_SIZES, "query_split")
        self.workspace_split = CdwSectionSplitter(Qt.Horizontal, catalog, self.query_split,
                                                  self.SCHEMA_SPLIT_SIZES, theme=self.theme)
        self.content.addWidget(self.workspace_split, 1)

    def refresh_presets(self, selected_id: str | None = None) -> None:
        self.workspace_presets.refresh()
        self._select_preset = selected_id
        self.presets_changed.emit()
        self.controller.context()

    def _show_tables(self, tables, *, path=None):
        self.schema_tree.show_tables(tables, path=path, sheets=self.result_tabs.editor_sheets())
        self.result_tabs.catalog = self.schema_tree.tables
        self._reconcile_tables()
        self._data_catalog = {
            t.parts: tuple(name for name, _ in t.columns)
            for t in self.schema_tree.tables
        }
        self._sync_catalog()
        self.sql_panel.reset_chain()
        tree = self.schema_tree
        item = tree.preset_items.get(self._select_preset)
        self._select_preset = None
        if self._attached_path:
            item = next((tree.linked_items[t.name] for t in tree.tables
                         if t.storage_key == self._attached_path), None)
            self._attached_path = None
        if self._saved_table:
            item = next((tree.linked_items[t.name] for t in tree.tables
                         if (t.storage_key, t.schema_name, t.display_name) == self._saved_table), item)
            self._saved_table = None
        if not item and not tree.selectedItems():
            item = next(iter(tree.preset_items.values()), None)
        if item:
            item.parent().setExpanded(True)
            tree.setCurrentItem(item)
            tree.scrollToItem(item)
        self._set_busy()

    def create_preset(self) -> None:
        self._open_preset_editor()

    def _edit_selected(self):
        items = self.schema_tree.selectedItems()
        if len(items) != 1 or self.controller.busy:
            return
        name = items[0].data(0, Qt.UserRole)
        if name:
            table = next((t for t in self.schema_tree.tables if t.name == name), None)
            if table:
                self.schema_tabs.open_table(table)
        else:
            self.edit_preset()

    def edit_preset(self) -> None:
        preset_id = self.selected_preset_id
        if not preset_id or self.controller.busy:
            return
        if preset_id in self.schema_tree.sql_presets:
            self.workspace_presets.edit()
            return
        try:
            preset = self.service.get_preset(preset_id)
        except CdwError as error:
            self.error_requested.emit(error)
            return
        self._open_preset_editor(preset)

    def _open_preset_editor(self, preset=None) -> None:
        if not self.controller.busy and self.editor is None:
            self.open_editor(PresetEditor(self.service, preset, theme=self.theme))

    @property
    def properties(self):
        return self.result_tabs.current_properties()

    def _reconcile_tables(self):
        tables = {t.name: t for t in self.schema_tree.tables}
        for pane in self.result_tabs.retained():
            if not pane.source:
                continue
            if pane.source in self._discarded_sources:
                self.result_tabs.remove_snapshot(pane.snapshot.id)
                self.controller.retire_result(pane.snapshot.id)
            elif pane.source not in tables:
                self.result_tabs.unlink(pane)
        self._discarded_sources.clear()

    def _rename_temporary(self, name):
        if pane := self.result_tabs.table(name):
            self.result_tabs.show_table(pane)
            self.result_tabs.rename_sheet(self.result_tabs.indexOf(pane))

    def _sync_catalog(self):
        sheets = self.result_tabs.editor_sheets()
        self.schema_tree.sync_working_tables(sheets)
        if prop := self.properties:
            self.sql_editor.set_catalog(prop.catalog, ddl=True)
        else:
            catalog = dict(self._data_catalog)
            sources = {t.name: t.parts for t in self.schema_tree.tables}
            names = {parts[-1].casefold() for parts in sources.values()}
            for sheet in sheets:
                key = sources.get(sheet.source) if sheet.source else (
                    sheet.parts if sheet.name in names else (sheet.name,))
                if key:
                    catalog[key] = tuple(f.name for f in sheet.grid.fields)
            self.sql_editor.set_catalog(catalog, workspace=True)

    def select_data(self):
        if self.properties:
            pane = self.result_tabs.last_data() or self.result_tabs.new_sheet()
            self.result_tabs.setCurrentWidget(pane)

    def open_schema(self, path=None, name=None, **options):
        return self.schema_tabs.open(path, name, **options)

    def editor_closed(self, editor, saved):
        self.schema_tree.setFocus()
        if saved:
            preset = editor.saved_preset
            self.log(SqlPage.TEXT["saved"].format(name=preset.name))
            self.refresh_presets(preset.id)

    def collect(self, *, configure=False, table_name=None):
        self.collection.collect(configure=configure, table_name=table_name)

    def _update_helpers(self):
        text = self.sql_editor.toPlainText()
        self.query_button.setEnabled(bool(text.strip()) and not self.controller.busy)
        if self.properties:
            self.create_task_action.setEnabled(False)
            self.make_task.setEnabled(False)
            self.send_task.setEnabled(False)
            self.sql_panel.actions.setEnabled(False)
            self.save_sql_button.setEnabled(False)
            if not self.sheet_sql.switching:
                tab = self.properties
                dirty = bool(text.strip()) and text != getattr(tab, "staged_sql", "")
                if dirty != tab.sql_dirty:
                    tab.sql_dirty = dirty
                    tab.pendingChanged.emit()
            return
        registry = self.workspace_presets
        available, references = self.readiness.check(text if text.strip() else "")
        if not text.strip():
            registry.editing = None
            available = bool(self.schema_tree.tables or self.result_tabs.retained())
        inputs = (registry.preview_inputs(text, from_editor=True, references=references)
                  if references is not None else None)
        self.save_sql_button.setEnabled(inputs is not None)
        self.create_task_action.setEnabled(bool(inputs))
        pane = self.result_tabs.current_pane()
        self.make_task.setEnabled(bool(registry.preview_inputs(registry.task_source())))
        self.send_task.setEnabled(pane is not None and not self.controller.busy)
        self.task_button.setEnabled(self.make_task.isEnabled() or self.send_task.isEnabled())
        self.tools.set_available(available)
        self.sql_panel.actions.setEnabled(not self.controller.busy)

    def run_query(self) -> None:
        if not self.query_button.isEnabled():
            return
        sql = self.sql_editor.toPlainText()
        if self.properties:
            message = self.properties.stage_ddl(sql)
            if message:
                self.log(message)
            return
        pane = self.result_tabs.current_pane()
        if pane and pane.editing:
            pane.view.itemDelegate().commit_active()
        if self.controller.run_editor_sql(None, sql, self.result_tabs.sql_tables()):
            self.sheet_sql.submitted_from = self.sheet_sql.owner
            self.log(SqlPage.TEXT["working"])
            self._set_busy()

    def attach_database(self):
        if self.controller.busy:
            return
        path, _ = CdwFileDialog.getOpenFileName(self, tr("dbfile.attach"), str(self.service.config.data_directory),
                                                 tr("ui.preset_dialog.file_filter"))
        if path:
            self.controller.attach_database(path)

    def detach_database(self):
        path = self.schema_tree.selected_file()
        if not path or self.controller.busy:
            return
        if self.schema_tabs.prepare_close(path):
            self.controller.detach_database(path)

    def _drop_state(self):
        selected = self.schema_tree.selectedItems()
        path = self.schema_tree.selected_file()
        self.detach_action.setEnabled(bool(path and not self.controller.busy))
        writable = not self.schema_tree.linked_files.get(path, False)
        target = len(selected) == 1 and (selected[0].data(0, Qt.UserRole) or self.selected_preset_id)
        self.drop_button.setEnabled(bool(target and writable and not self.controller.busy))

    def drop_table(self):
        if self.drop_button.isEnabled():
            self.workspace_presets.remove()

    def refresh_tables(self) -> None:
        if self.controller.busy:
            return
        path = self.schema_tree.selected_file()
        if path:
            self.controller.refresh_database(path)
        else:
            self.workspace_presets.refresh()
            self.controller.context()

    def copy_result(self, format):
        self.results.copy_result(format)

    def export_result(self, format):
        self.results.export_result(format)

    def _set_busy(self, *_args) -> None:
        busy = self.controller.busy
        # Disabling a focused catalog control would advance Qt's tab chain into SQL.
        focus = self.window().focusWidget()
        items = self.schema_tree.selectedItems()
        selected = bool(items) and all(self.schema_tree.preset_id(item) for item in items)
        table = len(items) == 1 and items[0].data(0, Qt.UserRole)
        edit_label = tr("schema.edit") if selected and table else self.TEXT["edit"]
        delete_label = tr("common.delete")
        if table:
            delete_label = tr("data.drop")
        elif selected and len(items) == 1:
            delete_label = tr("preset.delete")
        for button, label in ((self.edit_button, edit_label), (self.drop_button, delete_label)):
            button.setAccessibleName(label)
            button.setToolTip(label)
        if focus is not None and self.catalog.isAncestorOf(focus):
            if busy:
                self.catalog.setFocus()
            elif not selected and focus in (self.edit_button, self.collect_button, self.collect_options_button):
                self.schema_tree.setFocus()
        self.catalog.actions.setEnabled(not busy)
        self.edit_button.setEnabled(selected and len(items) == 1 and not busy)
        linked = bool(self.schema_tree.selected_file())
        icon = IconName.CHECK if linked else IconName.PLAY
        label = self.TEXT["connected" if linked else "collect"]
        if selected and all(item.data(0, Qt.UserRole) for item in items):
            label = tr("ui.pages.sql.text.recollect")
        self.collect_button.setText(label)
        if self.collect_button.icon_name != icon:
            self.collect_button.icon_name = icon
            self.collect_button._refresh_icon()
            self.collect_options_button.setVisible(not linked)
            self.collect_button.setProperty("cdwSplit", "" if linked else "main")
            self.collect_button.style().unpolish(self.collect_button)
            self.collect_button.style().polish(self.collect_button)
        self.collect_button.setEnabled(selected and not busy)
        self.collect_options_button.setEnabled(selected and not busy)
        self.sql_editor.setReadOnly(busy)
        self._update_helpers()
        self.schema_tree.setEnabled(not busy)
        self._drop_state()
        if not busy and self.window().focusWidget() is self.catalog:
            self.schema_tree.setFocus()

    def _open_table(self, item, column=0):
        table = item.data(0, Qt.UserRole)
        if table and not self.controller.busy:
            self.results.setFocus()
            if pane := self.result_tabs.table(table):
                self.result_tabs.show_table(pane)
                pane.view.setFocus()
            else:
                self.controller.query(None, self.PREVIEW_SQL.format(table=table))

    def _open_sql(self, item):
        table = item.data(0, Qt.UserRole)
        if table and not self.controller.busy:
            self.select_data()
            self.drafts.remember(self.sql_editor.toPlainText())
            self.workspace_presets.editing = None
            if item.data(0, self.schema_tree.TEMP_ROLE):
                table = "temp.main." + quote_identifier(table)
            self.sql_panel.replace_query(self.PREVIEW_SQL.format(table=table))
            self.sql_panel.focus_editor()

    def log(self, message):
        self.log_requested.emit(message)
