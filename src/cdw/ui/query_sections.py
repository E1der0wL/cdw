"""Table catalog and actions belonging to a query result tab."""

from collections import Counter
from datetime import datetime
from pathlib import Path

from qtpy.QtCore import QMimeData, QPointF, QSize, QSignalBlocker, Qt, Signal
from qtpy.QtGui import QColor, QFontMetrics, QKeySequence, QPainter, QShortcut
from qtpy.QtWidgets import QAbstractItemView, QApplication, QHeaderView, QTreeWidgetItem

from cdw.domain.sql_names import valid_name
from cdw.domain.contracts import CdwError
from cdw.domain.workspace import CopyFormat, ExportFormat, QuerySnapshot, StagedChange
from cdw.i18n import tr
from cdw.ui.context_menu import Command, show_menu
from cdw.ui.controller import Operation
from cdw.ui.workspace.upload import SheetUploader, UploadRetry
from cdw.ui.design.icons import IconName
from cdw.ui.design.spec import LayoutRole, TextRole
from cdw.ui.formatting import format_time
from cdw.ui.result_actions import ChooseTaskDialog, ExportResultDialog
from cdw.ui.result_tabs import QueryResultsTabs
from cdw.ui.sheet_actions import SheetActions
from cdw.ui.sheet_find import SheetFindBar
from cdw.ui.widgets import CdwMenu, CdwTreeWidget, CdwVBoxLayout, CdwWidget
from cdw.ui.workspace_toolbar import WorkspaceToolbar


class CatalogTree(CdwTreeWidget):
    TEXT_ROLE = TextRole.CAPTION
    open_requested = Signal(object)
    sql_requested = Signal(object)
    schema_requested = Signal(object)
    new_table_requested = Signal(str)
    refresh_requested = Signal()
    detach_requested = Signal()
    edit_preset_requested = Signal()
    copy_preset_requested = Signal()
    delete_requested = Signal()
    rename_requested = Signal(str)
    TEMP_ROLE = Qt.UserRole + 3
    TEMP_GROUP = ":temporary:"
    FILE_ROLE = Qt.UserRole + 1
    PRESET_ROLE = Qt.UserRole + 2
    CATALOG_COLUMNS = (tr('common.type'), tr('common.name'), tr('common.updated'))
    MEMORY_TYPE = tr("storage.memory")
    FILE_TYPE = tr("storage.file")
    COMMAND_TYPE = tr("collection.preset.command_tab")
    SQL_TYPE = tr("plan.sql_title")
    TABLE_TYPE = tr("ui.pages.sql.text.tables")
    CATALOG_TYPE_LABELS = (MEMORY_TYPE, FILE_TYPE, COMMAND_TYPE, SQL_TYPE, TABLE_TYPE)

    def __init__(self, *, theme):
        super().__init__(theme=theme)
        self.linked_files = {}
        self.linked_items = {}
        self.groups = {}
        self.preset_items = {}
        self.collected = {}
        self.temporary_items = {}
        self.unowned = {}
        self._working_columns = {}
        self.presets = ()
        self.sql_presets = {}
        self.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.tables = ()
        self.setHeaderLabels(self.CATALOG_COLUMNS)
        self.setRootIsDecorated(True)
        self.setExpandsOnDoubleClick(False)
        self.itemDoubleClicked.connect(self._activate)
        self.setTreePosition(1)
        self.setUniformRowHeights(True)
        self.setContextMenuPolicy(Qt.CustomContextMenu)
        self.customContextMenuRequested.connect(self._file_menu)
        self.setProperty("cdwInsetTree", True)
        self.header().setStretchLastSection(False)
        self.header().moveSection(1, 0)
        self.header().setSectionResizeMode(1, QHeaderView.Stretch)
        self.theme.changed.connect(self._style_catalog)
        self._style_catalog(self.theme.current)

    def _style_catalog(self, style):
        metrics = QFontMetrics(self.font())
        self.header().setFont(self.theme.font(TextRole.EYEBROW, style))
        self.header().setFixedHeight(self.header().fontMetrics().height() + style.metric("gap_small"))
        self.setIndentation(metrics.height())
        self._row_height = metrics.height() + style.metric("gap_small")
        for group in self.groups.values():
            group.setSizeHint(1, QSize(0, self._row_height))
        padding = 2 * style.metric("padding_y")
        type_width = max(metrics.horizontalAdvance(text) for text in self.CATALOG_TYPE_LABELS)
        time_width = metrics.horizontalAdvance(format_time(datetime.now().isoformat()))
        self.setColumnWidth(0, max(style.metric("catalog_type_width"), type_width + padding))
        self.setColumnWidth(2, max(style.metric("catalog_time_width"), time_width + padding))

    def drawBranches(self, painter, rect, index):
        super().drawBranches(painter, rect, index)
        item = self.itemFromIndex(index)
        if item.childCount() or not item.data(0, self.PRESET_ROLE):
            return
        # Use the same indentation slot as the disclosure arrow after collection.
        slot = self.indentation()
        center = QPointF(rect.x() + rect.width() - slot / 2, rect.y() + rect.height() / 2)
        radius = slot / 6
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(self.theme.current.colors["muted"]))
        painter.drawEllipse(center, radius, radius)
        painter.restore()

    def _activate(self, item, column):
        if item.data(0, Qt.UserRole):
            self.open_requested.emit(item)
        elif item.childCount():
            item.setExpanded(not item.isExpanded())

    def preset_id(self, item):
        """Only presets and their immediate result tables are collection targets."""
        if item.data(0, Qt.UserRole):
            item = item.parent()
        return item.data(0, self.PRESET_ROLE) if item is not None else None

    def reveal_outputs(self, names):
        for name in names:
            if item := self.collected.get(name):
                item.parent().setExpanded(True)
                self.groups[None].setExpanded(True)
        if names and (item := self.collected.get(names[-1])):
            self.clearSelection()
            self.setCurrentItem(item)
            self.scrollToItem(item)
            self.open_requested.emit(item)

    def selected_file(self):
        selected = self.selectedItems()
        if len(selected) != 1:
            return None
        item = selected[0]
        while item.parent() is not None:
            item = item.parent()
        return item.data(0, self.FILE_ROLE)

    def can_edit_schema(self, table):
        return (table.schema_name == "main" and self.linked_files.get(table.storage_key) is False
                and valid_name(table.display_name))

    def _file_menu(self, pos):
        item = self.itemAt(pos)
        if item is None:
            return
        preset_id = item.data(0, self.PRESET_ROLE)
        saved = preset_id in self.sql_presets
        name = item.data(0, Qt.UserRole)
        table = next((t for t in self.tables if t.name == name), None) if name else None
        path = item.data(0, self.FILE_ROLE)
        self.clearSelection()
        self.setCurrentItem(item)
        item.setSelected(True)
        commands = []
        if path:
            commands.append(Command(tr("schema.new_table"), IconName.ADD,
                                    lambda: self.new_table_requested.emit(path), not self.linked_files[path]))
        if preset_id:
            label = tr("sqlpreset.edit") if saved else tr("preset.edit")
            commands.append(Command(label, IconName.EDIT, self.edit_preset_requested.emit))
        temporary = item.data(0, self.TEMP_ROLE)
        if table or temporary:
            commands.extend([
                Command(tr("data.open_table"), IconName.TABLE, lambda: self.open_requested.emit(item)),
                Command(tr("data.open_sql"), IconName.TERMINAL, lambda: self.sql_requested.emit(item)),
                None,
            ])
            if temporary:
                commands.append(Command(tr("sheet.tab_name"), IconName.EDIT, lambda: self.rename_requested.emit(name)))
            elif self.preset_id(item) or self.can_edit_schema(table):
                commands.append(Command(tr("schema.edit"), IconName.SETTINGS, lambda: self.schema_requested.emit(table)))
            else:
                commands.append(Command(tr("schema.new"), IconName.DATABASE_ADD, lambda: self.schema_requested.emit(table)))

        if preset_id:
            commands.append(Command(tr("preset.copy"), IconName.COPY, self.copy_preset_requested.emit))
        commands.append(Command(tr("common.refresh"), IconName.REFRESH, self.refresh_requested.emit))
        if path:
            commands.extend([None, Command(tr("dbfile.detach"), IconName.CLOSE, self.detach_requested.emit)])
        elif table or preset_id or temporary:
            commands.append(None)
            if table or temporary:
                writable = bool(temporary) or not self.linked_files.get(table.storage_key, False)
                commands.append(Command(tr("data.drop"), IconName.DELETE, self.delete_requested.emit, writable))
            if preset_id:
                commands.append(Command(tr("preset.delete"), IconName.DELETE, self.delete_requested.emit))
        show_menu(self, self.viewport().mapToGlobal(pos), commands, valid=lambda: self.currentItem() is item)

    def _build_groups(self):
        self.groups.clear()
        if self.presets:
            group = QTreeWidgetItem([self.MEMORY_TYPE, tr("common.preset"), ""])
            group.setSizeHint(1, QSize(0, self._row_height))
            self.addTopLevelItem(group)
            self.groups[None] = group
            for identifier, label, *_ in self.presets:
                item = QTreeWidgetItem([self._preset_type(identifier), label, tr("data.uncollected")])
                item.setData(0, self.PRESET_ROLE, identifier)
                group.addChild(item)
                self.preset_items[identifier] = item
        names = Counter(Path(path).name.casefold() for path in self.linked_files)
        for path, readonly in self.linked_files.items():
            name = Path(path).name
            if names[name.casefold()] > 1:
                name = str(Path(*Path(path).parts[-2:]))
            if readonly:
                name = tr("dbfile.readonly_name").format(name=name)
            group = QTreeWidgetItem([self.FILE_TYPE, name, ""])
            group.setData(0, self.FILE_ROLE, path)
            group.setData(1, Qt.AccessibleDescriptionRole, path)
            group.setSizeHint(1, QSize(0, self._row_height))
            self.addTopLevelItem(group)
            self.groups[path] = group

    def _preset_type(self, identifier):
        return self.SQL_TYPE if identifier in self.sql_presets else self.COMMAND_TYPE

    def _add_table(self, table):
        linked = table.storage_key in self.linked_files
        group = self.groups.get(table.storage_key)
        name = table.display_name
        if group is not None and table.schema_name != "main":
            name = f"{table.schema_name}.{name}"
        preset = None if linked else self.preset_items.get(table.preset_id)
        if preset is not None:
            group = preset
            preset.setText(2, "")
        item = QTreeWidgetItem([self.TABLE_TYPE, name, format_time(table.updated_at)])
        item.setData(0, Qt.UserRole, table.name)
        item.setData(1, Qt.AccessibleDescriptionRole, f"{table.name}\n{table.storage_key}")
        for field, dtype in table.columns:
            item.addChild(QTreeWidgetItem([dtype, field, ""]))
        if group is None:
            group = self._temporary_group()
        group.addChild(item)
        if linked:
            self.linked_items[table.name] = item
        elif preset is not None:
            self.collected[table.name] = item
        else:
            self.unowned[table.name] = item
        return item

    def _temporary_group(self):
        if self.TEMP_GROUP not in self.groups:
            group = QTreeWidgetItem([self.MEMORY_TYPE, tr("data.temporary"), ""])
            self.addTopLevelItem(group)
            self.groups[self.TEMP_GROUP] = group
            group.setExpanded(True)
        return self.groups[self.TEMP_GROUP]

    def sync_working_tables(self, sheets):
        """Touch only changed branches. Editing a cell must not rebuild the catalog."""
        live = {s.name for s in sheets if not s.source}
        with QSignalBlocker(self):
            for name in self.temporary_items.keys() - live:
                item = self.temporary_items.pop(name)
                item.parent().removeChild(item)
                self._working_columns.pop(name, None)
            for sheet in sheets:
                name = sheet.source or sheet.name
                if sheet.source:
                    item = self.collected.get(name) or self.linked_items.get(name) or self.unowned.get(name)
                    if item is None:
                        continue
                else:
                    item = self.temporary_items.get(name)
                    if not item:
                        item = QTreeWidgetItem([self.TABLE_TYPE, name, format_time(sheet.snapshot.created_at)])
                        item.setData(0, Qt.UserRole, name)
                        item.setData(0, self.TEMP_ROLE, sheet.snapshot.id)
                        self._temporary_group().addChild(item)
                        self.temporary_items[name] = item
                fields = tuple((f.name, f.dtype) for f in sheet.grid.fields)
                if self._working_columns.get(name) == fields:
                    continue
                self._working_columns[name] = fields
                expanded = item.isExpanded()
                item.takeChildren()
                for field in sheet.grid.fields:
                    item.addChild(QTreeWidgetItem([field.dtype, field.name, ""]))
                item.setExpanded(expanded)
            group = self.groups.get(self.TEMP_GROUP)
            if group and not group.childCount():
                self.takeTopLevelItem(self.indexOfTopLevelItem(group))
                del self.groups[self.TEMP_GROUP]

    def _replace_file_tables(self, path, tables):
        group = self.groups[path]
        for item in group.takeChildren():
            self._working_columns.pop(item.data(0, Qt.UserRole), None)
            self.linked_items.pop(item.data(0, Qt.UserRole))
        # Keep this file in its original position in the table and schema pickers.
        start = next((i for i, t in enumerate(self.tables) if t.storage_key == path), len(self.tables))
        others = tuple(t for t in self.tables if t.storage_key != path)
        self.tables = others[:start] + tables + others[start:]

    def show_tables(self, tables, *, path=None, sheets=()) -> None:
        """Refresh one attached branch or the full catalog, keeping the user's place."""
        selected = self.selectedItems()
        selected_file = self.selected_file()
        current = selected[0] if selected else None
        field = None
        if current and current.parent() and current.parent().data(0, Qt.UserRole):
            field, current = current.text(1), current.parent()
        selected_id = self.preset_id(current) if current else None
        selected_table = current.data(0, Qt.UserRole) if current else None
        selected_group = current is not None and current is self.groups.get(None)
        collapsed_groups = {key for key, group in self.groups.items() if not group.isExpanded() and group.childCount()}
        collapsed_presets = {key for key, item in self.preset_items.items() if item.childCount() and not item.isExpanded()}
        expanded = {key for items in (self.linked_items, self.collected, self.temporary_items, self.unowned)
                    for key, item in items.items() if item.isExpanded()}
        tables = tuple(tables)
        with QSignalBlocker(self):
            if path is None:
                self.tables = tables
                self.linked_items.clear()
                self.preset_items.clear()
                self.collected.clear()
                self.temporary_items.clear()
                self.unowned.clear()
                self._working_columns.clear()
                self.clear()
                self._build_groups()
            else:
                self._replace_file_tables(path, tables)
            restore = self.groups.get(selected_file) if selected_file or selected_group else None
            for table in tables:
                item = self._add_table(table)
                item.setExpanded(table.name in expanded)
                if table.name == selected_table:
                    restore = item
                    if field:
                        restore = next((item.child(i) for i in range(item.childCount())
                                        if item.child(i).text(1) == field), item)
            if path is None and sheets:
                self.sync_working_tables(sheets)
                for key, item in self.temporary_items.items():
                    item.setExpanded(key in expanded)
                if selected_table in self.temporary_items:
                    restore = self.temporary_items[selected_table]
            if path is None and selected_id and restore is None:
                restore = self.preset_items.get(selected_id)
            if restore is not None:
                self.setCurrentItem(restore)
            if path is None:
                for identifier, item in self.preset_items.items():
                    if item.childCount():
                        item.setExpanded(identifier not in collapsed_presets)
            for key in self.groups if path is None else (path,):
                self.groups[key].setExpanded(key not in collapsed_groups)


class QueryResultsSection(CdwWidget):
    log = Signal(str)
    error = Signal(object)
    tasks_requested = Signal()
    schema_requested = Signal()
    properties_requested = Signal(str, str)

    SHARE_ACTIONS = ((tr('share.copy_text'), CopyFormat.TEXT), (tr('share.copy_html'), CopyFormat.HTML),
                     (tr('share.export_csv'), ExportFormat.CSV), (tr('share.export_json'), ExportFormat.JSON),
                     (tr('share.export_duckdb'), ExportFormat.DUCKDB))
    TEXT = {
        'copied': tr('ui.pages.sql.text.copied'),
        'exported': tr('ui.pages.sql.text.exported'),
        'no_tasks': tr('ui.pages.sql.text.no_tasks'),
        'query_done': tr('ui.pages.sql.text.query_done'),
        'working': tr('ui.pages.sql.text.working'),
    }

    def __init__(self, controller, task_service, directory, *, theme):
        super().__init__(theme=theme, surface="section")
        self.controller = controller
        self.task_service = task_service
        self.directory = directory
        self.content = CdwVBoxLayout(self, role=LayoutRole.FLUSH, theme=theme)
        self.toolbar = WorkspaceToolbar(theme=theme)
        self.content.addWidget(self.toolbar)
        self.heading = self.toolbar.heading
        self.share_button = self.toolbar.share_button
        self.task_button = self.toolbar.task_button
        self.database_button = self.toolbar.database_button
        self.undo_button = self.toolbar.undo_button
        self.redo_button = self.toolbar.redo_button
        self.uploader = SheetUploader(self)
        self.database_button.clicked.connect(self.uploader.choose)
        self.toolbar.clear_view_button.clicked.connect(self._clear_view)
        self.toolbar.menu_button.clicked.connect(self._edit_menu)
        self.undo_button.clicked.connect(lambda: self._history(redo=False))
        self.redo_button.clicked.connect(lambda: self._history(redo=True))
        self.share_button.clicked.connect(self.share_result)
        for keys, button in (("Ctrl+Z", self.undo_button),
                             ("Ctrl+Y", self.redo_button), ("Ctrl+Shift+Z", self.redo_button)):
            shortcut = QShortcut(QKeySequence(keys), self)
            shortcut.setContext(Qt.WidgetWithChildrenShortcut)
            shortcut.activated.connect(button.click)
        self.result_tabs = QueryResultsTabs(theme=self.theme)
        self.find_bar = SheetFindBar(self.result_tabs, self.toolbar.find_button, theme=theme)
        self.toolbar.set_find_bar(self.find_bar, before=self.toolbar.database_button)
        for keys, replace in (("Ctrl+F", False), ("Ctrl+H", True)):
            shortcut = QShortcut(QKeySequence(keys), self)
            shortcut.setContext(Qt.WidgetWithChildrenShortcut)
            shortcut.activated.connect(lambda show=replace: self.find_bar.open_find(show))
        self.toolbar.new_button.clicked.connect(lambda: self.result_tabs.new_sheet())
        self.result_tabs.added.connect(self._install_actions)
        self.result_tabs.setObjectName("query_results_tabs")
        self.result_tabs.pendingChanged.connect(self._set_busy)
        self.result_tabs.currentChanged.connect(self._set_busy)
        self.result_tabs.closeRequested.connect(self.close_result_tab)
        bar = self.result_tabs.tabBar()
        bar.setContextMenuPolicy(Qt.CustomContextMenu)
        bar.customContextMenuRequested.connect(self._tab_menu)
        self.content.addWidget(self.result_tabs, 1)
        self.controller.state_changed.connect(self._set_busy)
        self.controller.completed.connect(self._completed)
        self._set_busy()

    def _install_actions(self, pane):
        pane.sheet_actions = SheetActions(pane, self)
        pane.changed.connect(self._set_busy)

    def _set_busy(self, *_):
        pane = self.result_tabs.current_pane()
        prop = self.result_tabs.current_properties()
        self.toolbar.show_properties(prop is not None)
        for tab in self.result_tabs.properties_tabs():
            tab.actions.setVisible(tab is prop)
            tab.actions.setEnabled(not self.controller.busy)
            tab.setEnabled(not self.controller.busy)
        available = pane is not None and not self.controller.busy
        self.toolbar.new_button.setEnabled(not self.controller.busy)
        self.share_button.setEnabled(available)
        self.database_button.setEnabled(available)
        self.undo_button.setEnabled(available and (pane.editing or pane.source_model.can_undo))
        self.redo_button.setEnabled(available and not pane.editing and pane.source_model.can_redo)
        if prop:
            self.undo_button.setEnabled(not self.controller.busy and prop.can_undo)
            self.redo_button.setEnabled(not self.controller.busy and prop.can_redo)
        self.toolbar.show_view(pane.proxy if pane else None)
        self.toolbar.clear_view_button.setEnabled(available and pane.proxy.has_filters_or_sort)
        self.toolbar.menu_button.setEnabled(available)
        self.toolbar.find_button.setEnabled(available)
        self.find_bar.setEnabled(available)
        self.result_tabs.setEnabled(self.controller.state.operation not in (Operation.SHEET, Operation.QUERY))

    def _clear_view(self):
        pane = self.result_tabs.current_pane()
        if pane is None or self.controller.busy:
            return
        if pane.editing:
            pane.view.itemDelegate().commit_active()
        pane.proxy.clear_filters_and_sort()

    def _history(self, *, redo):
        if not self.controller.busy and (prop := self.result_tabs.current_properties()):
            prop.history(redo)
            return
        pane = self.result_tabs.current_pane()
        if not pane or self.controller.busy:
            return
        if pane.editing:
            pane.view.itemDelegate().commit_active()
        if redo:
            pane.source_model.redo()
        else:
            pane.source_model.undo()

    def _edit_menu(self):
        pane = self.result_tabs.current_pane()
        if not pane or self.controller.busy:
            return
        menu = CdwMenu(self, theme=self.theme)
        discard = menu.addAction(tr("data.revert")) if pane.dirty else None
        rename = menu.addAction(tr("sheet.tab_name")) if not pane.source else None
        actions = pane.sheet_actions.tools(menu)
        menu.addSeparator()
        snapshot = pane.snapshot
        properties = (menu.addAction(tr("schema.properties"))
                      if snapshot.editable_file and snapshot.main_table else None)
        schema = menu.addAction(tr("schema.new"))
        schema.setEnabled(pane.source_model.columnCount() > 0)
        button = self.toolbar.menu_button
        choice = menu.exec(button.mapToGlobal(button.rect().bottomLeft()))
        menu.deleteLater()
        if choice and choice is discard and pane.confirm_discard():
            pane.source_model.finish()
        elif rename and choice is rename:
            self.result_tabs.rename_sheet(self.result_tabs.indexOf(pane))
        elif properties and choice is properties:
            self.properties_requested.emit(snapshot.editable_file, snapshot.main_table)
        elif choice is schema:
            self.schema_requested.emit()
        elif choice in actions:
            actions[choice]()

    def _tab_menu(self, pos):
        if self.controller.busy:
            return
        tabs = self.result_tabs
        bar = tabs.tabBar()
        index = bar.tabAt(pos)
        if index < 0:
            show_menu(self, bar.mapToGlobal(pos), [self.toolbar.new_button])
            return
        tabs.setCurrentIndex(index)
        pane = tabs.currentWidget()
        commands = [self.toolbar.new_button, None]
        if tabs.current_pane():
            if not pane.source:
                commands.append(Command(tr("sheet.tab_name"), IconName.EDIT, lambda: tabs.rename_sheet(tabs.indexOf(pane))))
            commands.append(Command(tr("sheet.copy_sheet"), IconName.COPY, pane.sheet_actions.copy_sheet))
            snapshot = pane.snapshot
            if snapshot.editable_file and snapshot.main_table:
                commands.append(Command(tr("schema.properties"), IconName.SETTINGS,
                                        lambda: self.properties_requested.emit(snapshot.editable_file, snapshot.main_table)))
        elif tabs.current_properties():
            commands.append(pane.save_button)
            if not pane.refresh_button.isHidden():
                commands.append(pane.refresh_button)
        commands.extend([None, Command(tr("common.close"), IconName.CLOSE,
                                       lambda: self.close_result_tab(tabs.indexOf(pane)))])
        show_menu(self, bar.mapToGlobal(pos), commands,
                  valid=lambda: not self.controller.busy and tabs.currentWidget() is pane)

    def close_result_tab(self, index):
        if self.controller.busy or index < 0:
            return
        pane = self.result_tabs.widget(index)
        if pane in self.result_tabs.data_panes():
            self.result_tabs.hide_table(pane)
        elif pane is not None and pane.confirm_discard():
            if pane in self.result_tabs.properties_tabs():
                self.result_tabs.remove_properties(pane)
            else:
                self.result_tabs.remove_pending(pane)

    def share_result(self):
        if self.controller.busy or self.result_tabs.current_pane() is None:
            return
        menu = CdwMenu(self, theme=self.theme)
        choices = {}
        for index, (title, kind) in enumerate(self.SHARE_ACTIONS):
            if index == 2:
                menu.addSeparator()
            choices[menu.addAction(title)] = kind
        action = menu.exec(self.share_button.mapToGlobal(self.share_button.rect().bottomLeft()))
        kind = choices.get(action)
        menu.deleteLater()
        if kind in (CopyFormat.TEXT, CopyFormat.HTML):
            self.copy_result(kind)
        elif kind is not None:
            self.export_result(kind)

    def copy_result(self, format):
        pane = self.result_tabs.current_pane()
        if pane is not None and not self.controller.busy:
            grid = pane.output_grid()
            if self.controller.copy_result(pane.snapshot.id, format, pane.proxy.selection(), grid=grid):
                self.log.emit(self.TEXT["working"])

    def export_result(self, format):
        pane = self.result_tabs.current_pane()
        if pane is None or self.controller.busy:
            return
        dialog = ExportResultDialog(format, self.result_tabs.tabText(self.result_tabs.currentIndex()),
                                    self.directory, self, theme=self.theme)
        if dialog.exec():
            grid = pane.output_grid()
            if self.controller.export_result(pane.snapshot.id, dialog.path, dialog.format,
                                             dialog.delimiter, pane.proxy.selection(), grid=grid):
                self.log.emit(self.TEXT["working"])
        dialog.deleteLater()

    def run_result_task(self):
        pane = self.result_tabs.current_pane()
        if pane is None or self.controller.busy:
            return
        try:
            tasks = [task for task in self.task_service.result_task_choices() if task[2]]
        except CdwError as error:
            self.error.emit(error)
            return
        if not tasks:
            self.tasks_requested.emit()
            self.log.emit(self.TEXT["no_tasks"])
            return
        dialog = ChooseTaskDialog(tasks, self, theme=self.theme)
        if dialog.exec():
            grid = pane.output_grid()
            started = self.controller.run_result_task(dialog.task_id, pane.snapshot.id, pane.proxy.selection(),
                                                      grid=grid)
            if started:
                self.log.emit(self.TEXT["working"])
        dialog.deleteLater()

    def _completed(self, operation, value):
        if not self.controller.accepting:
            return
        if operation == Operation.QUERY and isinstance(value, StagedChange):
            pane = self.result_tabs.add_snapshot(value.snapshot)
            if pane.source_model.grid is not value.grid:
                pane.source_model.apply(value.grid)
            self.log.emit(tr("data.staged").format(count=value.count))
        elif operation == Operation.QUERY:
            pane = self.result_tabs.add_snapshot(value)
            # Only table opens hand focus to this section. Keep SQL editor focus for manual queries.
            if self.window().focusWidget() is self:
                pane.view.setFocus()
            self.log.emit(self.TEXT["query_done"])
        elif operation == Operation.SHEET:
            identifier, outcome = value
            for pane in self.result_tabs.data_panes():
                if pane.snapshot.id == identifier:
                    pane.sheet_actions.complete(outcome)
                    break
        elif operation == Operation.RELEASE_RESULT:
            self.result_tabs.remove_snapshot(value)
        elif operation == Operation.COPY:
            text, html = value
            mime = QMimeData()
            mime.setText(text)
            if html is not None:
                mime.setHtml(html)
            QApplication.clipboard().setMimeData(mime)
            self.log.emit(self.TEXT["copied"])
        elif operation == Operation.SAVE_DATABASE:
            if isinstance(value, UploadRetry):
                self.uploader.resolve(value)
                return
            if isinstance(value, QuerySnapshot):
                for pane in self.result_tabs.data_panes():
                    if pane.snapshot.id == value.id:
                        pane.snapshot = value
                        pane.source_model.set_result(value.result)
                        pane.source_model.pendingChanged.emit()
                        break
                value = value.editable_file
            self.log.emit(tr("dbfile.saved").format(path=value))
        elif operation == Operation.EXPORT:
            self.log.emit(self.TEXT["exported"].format(path=value))
