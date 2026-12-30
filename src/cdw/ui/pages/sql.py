from __future__ import annotations

from collections import Counter
from pathlib import Path

from cdw.i18n import tr
from qtpy.QtCore import Qt, Signal
from qtpy.QtGui import QKeySequence, QShortcut

from cdw.domain.contracts import CdwError, StorageMode
from cdw.ui.controller import Operation
from cdw.ui.query_sections import CatalogTree, QueryResultsSection, UploadRetry
from cdw.ui.sql_drafts import SqlBuffer, SqlDrafts
from cdw.ui.sql_editor import SqlEditorPanel, unique_name
from cdw.ui.parameters import ParameterDialog
from cdw.ui.panels import Panel, PaneIconButton
from cdw.ui.preset_editor import PresetEditor
from cdw.ui.schema_editor import SchemaEditor, SchemaSources
from cdw.ui.workspace_editor import EditablePage
from cdw.ui.workspace_presets import WorkspacePresets
from cdw.ui.workspace_session import WorkspaceSession
from cdw.ui.result_tabs import ResultTab
from cdw.ui.design.icons import IconName
from cdw.ui.design.spec import ButtonVariant, LayoutRole
from cdw.ui.workspace_toolbar import ToolbarButton
from cdw.ui.widgets import (CdwButton, CdwFileDialog, CdwHBoxLayout, CdwHeaderMenu, CdwIconButton,
                            CdwLabel, CdwMessageBox, CdwSectionSplitter)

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
        self._collecting = None
        self._attached_path = None
        self._saved_table = None
        super().__init__(parent, theme=theme)
        self.build_content()
        self._helper_actions = self.sql_panel.menu.actions()
        self.sql_panel.menu.addSeparator()
        self.create_task_action = self.sql_panel.menu.addAction(tr("plan.from_sql"))
        self.create_task_action.triggered.connect(lambda: self.workspace_presets.create_task(from_editor=True))
        self._empty_sql.activate(self)
        self.drafts = SqlDrafts(self)
        self.session = WorkspaceSession(self)
        self.controller.completed.connect(self._completed)
        self.controller.failed.connect(self._failed)
        self.controller.state_changed.connect(self._set_busy)
        self.query_shortcut = QShortcut(QKeySequence(SqlPage.QUERY_SHORTCUT), self.sql_editor)
        self.query_shortcut.setContext(Qt.WidgetWithChildrenShortcut)
        self.query_shortcut.activated.connect(self.run_query)
        self._set_busy()

    @property
    def selected_preset_id(self):
        items = self.schema_tree.selectedItems()
        return items[0].data(0, self.schema_tree.PRESET_ROLE) if items else None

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
        self.edit_button.clicked.connect(self.edit_preset)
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
        self.schema_tree.itemDoubleClicked.connect(self._open_table)
        self.schema_tree.open_requested.connect(self._open_table)
        self.schema_tree.sql_requested.connect(self._open_sql)
        self.schema_tree.new_table_requested.connect(self.open_schema)
        self.schema_tree.schema_requested.connect(self._table_schema)
        self.schema_tree.itemSelectionChanged.connect(self._set_busy)
        catalog.content.addWidget(self.schema_tree, 1)
        collect_row = CdwHBoxLayout(role=LayoutRole.FLUSH, theme=self.theme)
        collect_row.addWidget(self.collect_button, 1)
        collect_row.addWidget(self.collect_options_button)
        catalog.content.addLayout(collect_row)
        self.sql_panel = SqlEditorPanel(theme=self.theme)
        self.fold_button = self.sql_panel.fold_button
        self.sql_panel.requested.connect(self._configure_helper)
        self.sql_editor = self.sql_panel.editor
        self.sql_editor.setObjectName("sql_editor")
        self.sql_editor.setAccessibleDescription(SqlPage.TEXT["sql_hint"])
        self.workspace_presets = WorkspacePresets(self)
        self.save_sql_button = self.workspace_presets.save_button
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
        self._sql_owner = None
        self._submitted_from = None
        self._switching = False
        self._empty_sql = SqlBuffer(self, self.sql_editor)
        self._data_catalog = {}
        self.result_tabs.currentChanged.connect(self._switch_sql)
        self.result_tabs.added.connect(self._sync_catalog)
        self.result_tabs.pendingChanged.connect(self._sync_catalog)
        self.result_tabs.pendingChanged.connect(self._update_helpers)
        self.schema_sources = SchemaSources(self.result_tabs.last_data, lambda: self.schema_tree.tables)
        self.results.schema_requested.connect(lambda: self.open_schema(sheet=True))
        self.results.properties_requested.connect(self._open_properties)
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
        self.schema_tree.show_tables(tables, path=path)
        self._data_catalog = {
            (t.name.split(".", 1)[0], t.schema_name, t.display_name): tuple(name for name, _ in t.columns)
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

    def _open_properties(self, path, name):
        table = next((t for t in self.schema_tree.tables if t.storage_key == path
                      and t.schema_name == "main" and t.display_name == name), None)
        if table:
            self._table_schema(table)

    def _table_schema(self, table):
        if self.schema_tree.can_edit_schema(table):
            self.open_schema(table.storage_key, table.display_name)
        else:
            self.open_schema(source=table)

    @property
    def properties(self):
        return self.result_tabs.current_properties()

    def _switch_sql(self):
        owner = self.result_tabs.currentWidget()
        if owner is self._sql_owner:
            return
        self._switching = True
        editor, panel = self.sql_editor, self.sql_panel
        old = self._sql_owner
        previous = old.sql_buffer if old is not None else self._empty_sql
        previous.capture(self)
        if not isinstance(old, SchemaEditor):
            self.drafts.remember(editor.toPlainText())
        if owner is None and not isinstance(old, SchemaEditor):
            # Keep the last data query available even after its sheet is closed.
            self._empty_sql.restore(previous.state())
            self._empty_sql.preset, self._empty_sql.chain = previous.preset, previous.chain
        self._sql_owner = owner
        prop = self.properties
        new_tab = owner is not None and not hasattr(owner, "sql_buffer")
        if new_tab:
            sql = owner.snapshot.editor_sql if isinstance(owner, ResultTab) else ""
            owner.sql_buffer = SqlBuffer(owner, editor, sql)
            if sql and old is self._submitted_from and previous.document.toPlainText() == sql:
                owner.sql_buffer.preset, owner.sql_buffer.chain = previous.preset, previous.chain
                owner.sql_buffer.position, owner.sql_buffer.anchor = previous.position, previous.anchor
                owner.sql_buffer.vertical, owner.sql_buffer.horizontal = previous.vertical, previous.horizontal
        active = self._empty_sql if owner is None else owner.sql_buffer
        panel.actions.setVisible(not prop)
        self.save_sql_button.setVisible(not prop)
        self.sql_mode.setVisible(bool(prop))
        editor.setAccessibleDescription(tr("schema.ddl_hint") if prop else self.TEXT["sql_hint"])
        active.activate(self)
        if (new_tab and old is self._submitted_from and isinstance(old, ResultTab)
                and isinstance(owner, ResultTab) and owner.snapshot.editor_sql and not old.snapshot.sheet):
            previous.reset_query(old.snapshot.editor_sql)
        self._switching = False
        self.drafts.changed()
        self._sync_catalog()
        self._update_helpers()

    def _sync_catalog(self):
        if prop := self.properties:
            self.sql_editor.set_catalog(prop.catalog, ddl=True)
        else:
            catalog = dict(self._data_catalog)
            for sheet in self.result_tabs.editor_sheets():
                catalog[(sheet.name,)] = tuple(f.name for f in sheet.grid.fields)
            self.sql_editor.set_catalog(catalog)

    def select_data(self):
        if self.properties:
            pane = self.result_tabs.last_data() or self.result_tabs.new_sheet()
            self.result_tabs.setCurrentWidget(pane)

    def open_schema(self, path=None, name=None, *, source=None, sheet=False, plan_columns=(), on_finish=None, definition=None):
        if self.controller.busy or self.editor is not None:
            if self.editor is not None:
                CdwMessageBox.warning(self, tr("schema.properties"), tr("schema.close_first"))
            return
        key = (Path(path).resolve(), name.casefold()) if path and name else None
        for tab in self.result_tabs.properties_tabs():
            if (key and key == tab.target_key) or (source and source.name == tab.source_key):
                self.result_tabs.setCurrentWidget(tab)
                return tab
        editor = SchemaEditor(self.controller, self.schema_sources, theme=self.theme, plan_columns=plan_columns)
        editor.error_requested.connect(self.error_requested)
        editor.activate_requested.connect(lambda: self.result_tabs.setCurrentWidget(editor))
        editor.renamed.connect(self.result_tabs.rename_table)
        editor.saved.connect(self._schema_saved)
        editor.pendingChanged.connect(self._sync_catalog)
        editor.on_finish = on_finish
        editor.closed.connect(lambda: editor.on_finish(None) if editor.on_finish else None)
        self.results.toolbar.row.addWidget(editor.actions, 1)
        self.result_tabs.add_properties(editor)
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
        self.workspace_presets.refresh()
        path, name = editor.path_edit.text(), editor.original.name
        editor.source_key = None
        self.log(tr("schema.applied").format(name=name))
        if editor.on_finish:
            finish, editor.on_finish = editor.on_finish, None
            self.result_tabs.remove_properties(editor)
            finish(editor)
            return
        self._saved_table = (path, "main", name)
        if path in self.schema_tree.linked_files:
            self.controller.context()
        else:
            self.controller.attach_database(path)

    def editor_closed(self, editor, saved):
        self.schema_tree.setFocus()
        if saved:
            preset = editor.saved_preset
            self.log(SqlPage.TEXT["saved"].format(name=preset.name))
            self.refresh_presets(preset.id)

    def collect(self, *, configure=False, table_name=None) -> None:
        identifier = self.selected_preset_id
        if not identifier or self.controller.busy:
            return
        if identifier in self.schema_tree.sql_presets or len(self.schema_tree.selectedItems()) > 1:
            self.workspace_presets.collect(configure, table_name=table_name)
            return
        try:
            preset = self.service.get_preset(identifier)
        except CdwError as exc:
            self.error_requested.emit(exc)
            return
        options = {}
        if not configure and preset.parameters:
            try:
                preset.bind()
            except CdwError:
                configure = True
        if configure:
            selected = self.schema_tree.selectedItems()[0].data(0, Qt.UserRole)
            table = next((t.display_name for t in self.schema_tree.tables if t.name == selected), preset.table_name)
            dialog = ParameterDialog(preset, self, table=table_name or table)
            try:
                if not dialog.exec():
                    return
                preset = dialog.bound
                options = dict(parameters=dialog.parameters, extra_arguments=dialog.extra_arguments,
                               table_name=preset.table_name)
            finally:
                dialog.deleteLater()
        # Move focus before disabling both collect buttons, so Qt cannot tab to SQL fold.
        self.results.setFocus()
        if self.controller.collect(identifier, **options):
            self._collecting = preset.qualified_table
            self.log(SqlPage.TEXT["working"])
            self._set_busy()

    def _update_helpers(self):
        text = self.sql_editor.toPlainText()
        self.query_button.setEnabled(bool(text.strip()) and not self.controller.busy)
        if self.properties:
            self.create_task_action.setEnabled(False)
            self.make_task.setEnabled(False)
            self.send_task.setEnabled(False)
            self.sql_panel.actions.setEnabled(False)
            self.save_sql_button.setEnabled(False)
            if not self._switching:
                tab = self.properties
                dirty = bool(text.strip()) and text != getattr(tab, "staged_sql", "")
                if dirty != tab.sql_dirty:
                    tab.sql_dirty = dirty
                    tab.pendingChanged.emit()
            return
        available = (self.service.can_transform_sql(text) if text.strip()
                     else bool(self.schema_tree.tables or self.result_tabs.data_panes()))
        if not text.strip():
            self.workspace_presets.editing = None
        registry = self.workspace_presets
        inputs = registry.preview_inputs(text, from_editor=True) if available and text.strip() else None
        self.save_sql_button.setEnabled(inputs is not None)
        self.create_task_action.setEnabled(bool(inputs))
        pane = self.result_tabs.current_pane()
        self.make_task.setEnabled(bool(registry.preview_inputs(registry.task_source())))
        self.send_task.setEnabled(pane is not None and not self.controller.busy)
        self.task_button.setEnabled(self.make_task.isEnabled() or self.send_task.isEnabled())
        for control in (*self.sql_panel.buttons.values(), *self._helper_actions):
            control.setEnabled(available)
        self.sql_panel.actions.setEnabled(not self.controller.busy)

    def _configure_helper(self, kind):
        if not self.sql_panel.actions.isEnabled():
            return
        sql = self.sql_editor.toPlainText()
        tables = self.schema_tree.tables
        # The catalog already contains columns for the default table query.
        base = next((t.name for t in tables if sql == self.PREVIEW_SQL.format(table=t.name)), None)
        if sql.strip() and not base:
            self.controller.query_columns(self.selected_preset_id, sql, kind, self.result_tabs.editor_sheets())
        else:
            self._prepare_helper(kind, sql, base=base)

    def _prepare_helper(self, kind, sql, *, base=None, columns=None):
        if self.sql_editor.toPlainText() != sql:
            return
        tables = self.schema_tree.tables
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
        pane = self.result_tabs.current_pane()
        for sheet in self.result_tabs.editor_sheets():
            if sheet.name not in schemas:
                if not sql.strip() and pane and pane.snapshot is sheet.snapshot:
                    base = sheet.name
                schemas[sheet.name] = {f.name: f.dtype for f in sheet.grid.fields}
                labels[sheet.name] = f"{sheet.name} · {tr('ui.pages.sql.text.workspace')}"
        item = self.schema_tree.currentItem()
        selected = item.data(0, Qt.UserRole) if item else None
        draft = []
        if columns is not None:
            base = unique_name(tr("plan.current_sql"), [*labels, *labels.values()])
            labels[base] = base
            schemas[base] = columns
            draft.append(dict(kind="sql", name=base, sql=sql))
        if not schemas:
            return
        if not base:
            base = selected if selected in schemas else next(iter(schemas))
        step = self.sql_panel.prepare(kind, schemas, base, right=selected, labels=labels)
        if step is None:
            return
        try:
            self.sql_panel.insert([*draft, step], schemas, lambda steps: self.service.workspace_sql(tables, steps))
        except (CdwError, ValueError, KeyError) as error:
            self.log(str(error))
            return
        self.sql_panel.focus_editor()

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
        if self.controller.run_editor_sql(self.selected_preset_id, sql, self.result_tabs.editor_sheets()):
            self._submitted_from = self._sql_owner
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
        if self.prepare_properties_close(path):
            self.controller.detach_database(path)

    def prepare_properties_close(self, path, name=None):
        if not path:
            return True
        file = Path(path).resolve()
        tabs = [p for p in self.result_tabs.properties_tabs()
                if p.target_key and p.target_key[0] == file and (name is None or p.target_key[1] == name.casefold())]
        if not all(p.confirm_discard() for p in tabs):
            return False
        self._closing_properties = tabs
        return True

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
        selected = bool(items) and all(item.data(0, self.schema_tree.PRESET_ROLE) for item in items)
        if focus is not None and self.catalog.isAncestorOf(focus):
            if busy:
                self.catalog.setFocus()
            elif not selected and focus in (self.edit_button, self.collect_button, self.collect_options_button):
                self.schema_tree.setFocus()
        self.catalog.actions.setEnabled(not busy)
        self.edit_button.setEnabled(selected and len(items) == 1 and not busy)
        linked = bool(self.schema_tree.selected_file())
        icon = IconName.CHECK if linked else IconName.PLAY
        if self.collect_button.icon_name != icon:
            self.collect_button.setText(self.TEXT["connected" if linked else "collect"])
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
        if not table and item.data(0, self.schema_tree.PRESET_ROLE) in self.schema_tree.sql_presets:
            self.workspace_presets.edit()
            return
        if table and not self.controller.busy:
            self.results.setFocus()
            self.controller.query(item.data(0, self.schema_tree.PRESET_ROLE), self.PREVIEW_SQL.format(table=table))

    def _open_sql(self, item):
        table = item.data(0, Qt.UserRole)
        if table and not self.controller.busy:
            self.select_data()
            self.drafts.remember(self.sql_editor.toPlainText())
            self.workspace_presets.editing = None
            self.sql_panel.replace_query(self.PREVIEW_SQL.format(table=table))
            self.sql_panel.focus_editor()

    def _failed(self, operation, error):
        self._submitted_from = None
        self._closing_properties = ()
        if operation == Operation.BATCH and self.controller.accepting:
            self.controller.context()

    def _completed(self, operation: str, value) -> None:
        if not self.controller.accepting:
            return
        if operation in (Operation.CHANGE, Operation.DETACH_DATABASE):
            for editor in getattr(self, "_closing_properties", ()):
                self.result_tabs.remove_properties(editor)
            self._closing_properties = ()
        if operation == Operation.QUERY:
            self._submitted_from = None
        if operation == Operation.BOOT:
            self.workspace_presets.refresh()
            self.presets_changed.emit()
            if not self.session.start():
                self.controller.context()
        elif operation == Operation.RESTORE:
            self.session.finish(value)
        elif operation == Operation.QUERY_COLUMNS:
            kind, sql, columns = value
            self._prepare_helper(kind, sql, columns=columns)
        elif operation == Operation.CONTEXT:
            self._show_tables(value)
        elif operation == Operation.REFRESH_DATABASE:
            path, tables = value
            self._show_tables(tables, path=path)
        elif operation == Operation.ATTACH_DATABASE:
            path, readonly = value
            self.schema_tree.linked_files[path] = readonly
            self._attached_path = path
            self.log((tr("dbfile.readonly") if readonly else tr("dbfile.attached")).format(path=path))
            self.controller.context()
        elif operation == Operation.DETACH_DATABASE:
            self.schema_tree.linked_files.pop(value, None)
            self.result_tabs.detach_database(value)
            self.log(tr("dbfile.detached").format(path=value))
            self.controller.context()
        elif operation == Operation.BATCH:
            self.schema_tree.linked_files.update(value.files)
            self._show_tables(value.tables)
            self.log(tr("sqlpreset.complete").format(count=len(value.outputs)))
            for message in value.stderr:
                self.log_details_requested.emit(message)
            item = self.schema_tree.collected.get(value.outputs[-1]) if value.outputs else None
            if item:
                self.schema_tree.clearSelection()
                self.schema_tree.setCurrentItem(item)
                self._open_table(item)
        elif operation == Operation.COLLECT:
            result, tables = value
            self._show_tables(tables)
            self.log(SqlPage.TEXT["collected"].format(inserted=result.inserted_rows, total=result.total_rows, seconds=result.elapsed_seconds))
            item = self.schema_tree.collected.get(self._collecting)
            self._collecting = None
            if item:
                self.schema_tree.setCurrentItem(item)
                self._open_table(item)
            if result.stderr:
                self.log_details_requested.emit(result.stderr)
        elif operation == Operation.DELETE_PRESET:
            if self.workspace_presets.editing and self.workspace_presets.editing.id == value:
                self.workspace_presets.editing = None
            self.log(tr("preset.deleted"))
            self.refresh_presets()
        elif operation == Operation.SAVE_DATABASE and isinstance(value, UploadRetry):
            return
        elif operation in (Operation.CHANGE, Operation.TASK, Operation.SAVE_DATABASE):
            if operation == Operation.CHANGE:
                self.log(tr("data.dropped") if value is None else tr("data.changed").format(count=value))
            self.controller.context()
        self._set_busy()

    def log(self, message):
        self.log_requested.emit(message)
