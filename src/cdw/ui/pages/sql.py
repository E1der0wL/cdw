from __future__ import annotations

from collections import Counter
from pathlib import Path
import re

from cdw.i18n import tr
from qtpy.QtCore import QSignalBlocker, Qt, Signal
from qtpy.QtGui import QKeySequence, QShortcut

from cdw.domain.contracts import CdwError, StorageMode
from cdw.ui.controller import Operation
from cdw.ui.query_sections import CatalogTree, QueryResultsSection
from cdw.ui.sql_editor import SqlEditorPanel, unique_name
from cdw.ui.preset_dialog import PresetDialog
from cdw.ui.design.icons import IconName
from cdw.ui.design.spec import ButtonVariant, LayoutRole
from cdw.ui.widgets import (CdwButton, CdwComboBox, CdwFileDialog, CdwIconButton, CdwMessageBox,
                            CdwSection, CdwSectionSplitter, CdwVBoxLayout)

from cdw.ui.pages.base import BasePage, PageId, PageSpec


class SqlPage(BasePage):

    SCHEMA_SPLIT_SIZES = (360, 720)
    QUERY_SPLIT_SIZES = (220, 380)
    QUERY_SHORTCUT = "Ctrl+Return"
    PRESET_STORAGE_ICONS = {StorageMode.FILE: IconName.FOLDER, StorageMode.MEMORY: IconName.MEMORY}
    PREVIEW_SQL = "SELECT * FROM {table};"
    TABLE_ROLE = Qt.UserRole + 2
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

    def __init__(self, service, task_service, controller, parent=None, *, theme=None):
        self.service = service
        self.task_service = task_service
        self.controller = controller
        self._presets = []
        self._attached_path = None
        super().__init__(parent, theme=theme)
        self.build_content()
        self.controller.completed.connect(self._completed)
        self.controller.state_changed.connect(self._set_busy)
        self.query_shortcut = QShortcut(QKeySequence(SqlPage.QUERY_SHORTCUT), self.sql_editor)
        self.query_shortcut.setContext(Qt.WidgetWithChildrenShortcut)
        self.query_shortcut.activated.connect(self.run_query)
        self._set_busy()

    @property
    def selected_preset_id(self):
        return self.preset_combo.currentData()

    def build_content(self):
        sections = CdwVBoxLayout(role=LayoutRole.FLUSH, theme=self.theme)
        self.content.addLayout(sections, 1)
        card = CdwSection(SqlPage.TEXT["tables"])
        box = card.content
        self.preset_combo = CdwComboBox()
        self.preset_combo.setObjectName("preset_selector")
        self.preset_combo.setPlaceholderText(self.TEXT["no_tables"])
        self.preset_combo.currentIndexChanged.connect(self._source_selected)
        # A user can explicitly choose the already selected first preset.
        self.preset_combo.activated.connect(self._source_selected)
        self.attach_button = CdwButton(tr("dbfile.attach"), icon=IconName.DATABASE)
        self.attach_button.clicked.connect(self.attach_database)
        self.new_button = CdwButton(SqlPage.TEXT["new"], icon=IconName.ADD)
        self.new_button.setObjectName("new_preset")
        self.new_button.clicked.connect(self.create_preset)
        self.edit_button = CdwButton(SqlPage.TEXT["edit"], icon=IconName.EDIT)
        self.edit_button.clicked.connect(self.edit_preset)
        self.collect_button = CdwButton(SqlPage.TEXT["collect"], variant=ButtonVariant.PRIMARY, icon=IconName.PLAY)
        self.collect_button.setObjectName("collect")
        self.collect_button.clicked.connect(self.collect)
        box.addWidget(self.preset_combo)
        for button in (self.attach_button, self.new_button, self.edit_button, self.collect_button):
            card.header.addWidget(button)
        sections.addWidget(card)

        split = CdwSectionSplitter(Qt.Horizontal)
        catalog = CdwSection(SqlPage.TEXT["catalog"])
        self.detach_button = CdwIconButton(tr("dbfile.detach"), icon=IconName.CLOSE)
        self.detach_button.clicked.connect(self.detach_database)
        self.refresh_tables_button = CdwIconButton(tr("ui.pages.sql.text.refresh_catalog"), icon=IconName.REFRESH)
        self.refresh_tables_button.clicked.connect(self.refresh_tables)
        self.drop_button = CdwIconButton(tr("data.drop"), icon=IconName.DELETE)
        self.drop_button.clicked.connect(self.drop_table)
        catalog.header.addWidget(self.refresh_tables_button)
        catalog.header.addWidget(self.detach_button)
        catalog.header.addWidget(self.drop_button)
        self.schema_tree = CatalogTree(theme=self.theme)
        self.schema_tree.refresh_requested.connect(self.refresh_tables)
        self.schema_tree.detach_requested.connect(self.detach_database)
        self.schema_tree.itemDoubleClicked.connect(self._table_selected)
        self.schema_tree.itemSelectionChanged.connect(self._drop_state)
        catalog.content.addWidget(self.schema_tree)
        split.addWidget(catalog)
        self.query_split = query_split = CdwSectionSplitter(Qt.Vertical)
        query_split.setObjectName("query_split")
        self.sql_panel = SqlEditorPanel(theme=self.theme, inset=True)
        self.sql_panel.requested.connect(self._configure_helper)
        self.sql_editor = self.sql_panel.editor
        self.sql_editor.setObjectName("sql_editor")
        self.sql_editor.setAccessibleDescription(SqlPage.TEXT["sql_hint"])
        self.sql_editor.textChanged.connect(self._update_helpers)
        self.query_button = CdwButton(SqlPage.TEXT["query"], variant=ButtonVariant.TOOL,
                                      icon=IconName.PLAY, theme=self.theme)
        self.query_button.setObjectName("query")
        self.query_button.clicked.connect(self.run_query)
        self.sql_panel.toolbar.row.addWidget(self.query_button)
        query_split.addWidget(self.sql_panel)
        self.results = QueryResultsSection(self.controller, self.task_service,
                                           self.service.config.data_directory, theme=self.theme)
        self.results.log.connect(self.log)
        self.results.error.connect(self.error_requested)
        self.results.tasks_requested.connect(lambda: self.navigate_requested.emit(PageId.TASKS))
        self.result_tabs = self.results.result_tabs
        self.share_button = self.results.share_button
        self.task_button = self.results.task_button
        self.save_table_button = self.results.save_table_button
        self.undo_button = self.results.undo_button
        self.redo_button = self.results.redo_button
        self.database_button = self.results.database_button
        query_split.addWidget(self.results)
        query_split.setStretchFactor(1, 1)
        query_split.setSizes(SqlPage.QUERY_SPLIT_SIZES)
        split.addWidget(query_split)
        split.setStretchFactor(1, 1)
        split.setSizes(SqlPage.SCHEMA_SPLIT_SIZES)
        sections.addWidget(split, 1)

    def refresh_presets(self, selected_id: str | None = None) -> None:
        self._presets = self.service.preset_choices()
        self._fill_sources(selected_id)
        self.presets_changed.emit()
        self._sync_selection()
        self.controller.context()

    def _fill_sources(self, preset_id=None, table_name=None, *, select_first=True):
        combo = self.preset_combo
        if not preset_id and not table_name:
            preset_id = self.selected_preset_id
            table_name = combo.currentData(self.TABLE_ROLE)
        with QSignalBlocker(combo):
            combo.clear()
            for identifier, name, mode, table in self._presets:
                combo.add_icon_item(name, self.PRESET_STORAGE_ICONS[mode], identifier)
                combo.setItemData(combo.count() - 1, table, self.TABLE_ROLE)
            for table in self.schema_tree.tables:
                item = self.schema_tree.linked_items.get(table.name)
                if item is None:
                    continue
                combo.add_icon_item(f"{item.text(1)} · {item.parent().text(1)}", IconName.DATABASE)
                combo.setItemData(combo.count() - 1, table.name, self.TABLE_ROLE)
            index = combo.findData(preset_id) if preset_id else combo.findData(table_name, self.TABLE_ROLE)
            combo.setCurrentIndex(0 if index < 0 and select_first and combo.count() else index)

    def _preview_sql(self):
        table = self.preset_combo.currentData(self.TABLE_ROLE)
        return self.PREVIEW_SQL.format(table=table) if table else ""

    def _show_tables(self, tables, *, path=None):
        previous = self._preview_sql()
        sql = self.sql_editor.toPlainText()
        self.schema_tree.show_tables(tables, path=path)
        self.sql_editor.set_catalog({
            (t.name.split(".", 1)[0], t.schema_name, t.display_name): tuple(name for name, _ in t.columns)
            for t in self.schema_tree.tables
        })
        self.sql_panel.reset_chain()
        target = None
        if self._attached_path:
            target = next((t.name for t in self.schema_tree.tables if t.storage_key == self._attached_path), None)
            self._attached_path = None
        automatic = not sql.strip() or sql == previous
        self._fill_sources(table_name=target if automatic else None, select_first=automatic)
        if automatic and (target or sql.strip()) and self._preview_sql() != previous:
            self.sql_editor.setPlainText(self._preview_sql())
        if target and automatic:
            self.schema_tree.setCurrentItem(self.schema_tree.linked_items[target])

    def _source_selected(self) -> None:
        if self.controller.busy:
            return
        sql = self._preview_sql()
        if sql and self.sql_editor.toPlainText() != sql:
            self.sql_editor.setPlainText(sql)
        self._sync_selection()

    def _sync_selection(self) -> None:
        table = self.preset_combo.currentData(self.TABLE_ROLE)
        item = (self.schema_tree.preset_items.get(self.selected_preset_id) if self.selected_preset_id
                else self.schema_tree.linked_items.get(table))
        if item:
            item.parent().setExpanded(True)
            self.schema_tree.setCurrentItem(item)
        else:
            self.schema_tree.clearSelection()
        self._set_busy()

    def create_preset(self) -> None:
        self._open_preset_dialog()

    def edit_preset(self) -> None:
        preset_id = self.selected_preset_id
        if not preset_id or self.controller.busy:
            return
        try:
            preset = self.service.get_preset(preset_id)
        except CdwError as error:
            self.error_requested.emit(error)
            return
        self._open_preset_dialog(preset)

    def _open_preset_dialog(self, preset=None) -> None:
        if self.controller.busy:
            return
        dialog = PresetDialog(self.service, preset, self)
        if dialog.exec() and dialog.saved_preset:
            self.log(SqlPage.TEXT["saved"].format(name=dialog.saved_preset.name))
            self.refresh_presets(dialog.saved_preset.id)
        dialog.deleteLater()

    def collect(self) -> None:
        if self.selected_preset_id and self.controller.collect(self.selected_preset_id):
            self.log(SqlPage.TEXT["working"])
            self._set_busy()

    def _update_helpers(self):
        text = self.sql_editor.toPlainText()
        self.query_button.setEnabled(bool(text.strip()) and not self.controller.busy)
        available = self.service.can_transform_sql(text) if text.strip() else bool(self.schema_tree.tables)
        self.sql_panel.actions.setEnabled(available and not self.controller.busy)

    def _configure_helper(self, kind):
        if not self.sql_panel.actions.isEnabled():
            return
        sql = self.sql_editor.toPlainText()
        tables = self.schema_tree.tables
        # The catalog already contains columns for the default table query.
        base = next((t.name for t in tables if sql == self.PREVIEW_SQL.format(table=t.name)), None)
        if sql.strip() and not base:
            self.controller.query_columns(self.selected_preset_id, sql, kind)
        else:
            self._prepare_helper(kind, sql, base=base)

    def _prepare_helper(self, kind, sql, *, base=None, columns=None):
        if self.sql_editor.toPlainText() != sql:
            return
        tables = self.schema_tree.tables
        schemas = {t.name: tuple(name for name, _ in t.columns) for t in tables}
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
        if not self.sql_editor.height():
            self.query_split.setSizes(self.QUERY_SPLIT_SIZES)
        self.sql_editor.setFocus()

    def run_query(self) -> None:
        if not self.query_button.isEnabled():
            return
        sql = self.sql_editor.toPlainText()
        if re.match(r"^\s*(INSERT|UPDATE|DELETE|DROP)\b", sql, re.I):
            self._confirm_change(sql, tr("data.confirm_sql").format(sql=sql))
        elif self.controller.query(self.selected_preset_id, sql):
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
        if any(pane.dirty for pane in self.result_tabs.file_panes(path)):
            CdwMessageBox.warning(self, tr("dbfile.detach"), tr("dbfile.pending"))
            return
        self.controller.detach_database(path)

    def _drop_state(self):
        selected = self.schema_tree.selectedItems()
        path = self.schema_tree.selected_file()
        self.detach_button.setEnabled(bool(path and not self.controller.busy))
        writable = not self.schema_tree.linked_files.get(path, False)
        self.drop_button.setEnabled(bool(selected and selected[0].data(0, Qt.UserRole)
                                         and writable and not self.controller.busy))

    def drop_table(self):
        selected = self.schema_tree.selectedItems()
        if selected and self.drop_button.isEnabled() and not self.controller.busy:
            name = selected[0].data(0, Qt.UserRole)
            path = self.schema_tree.selected_file()
            message = (tr("dbfile.drop").format(table=name, path=path) if path
                       else tr("data.confirm_drop").format(table=name))
            self._confirm_change(f"DROP TABLE {name}", message)

    def _confirm_change(self, sql, message):
        if CdwMessageBox.question(self, tr("data.confirm"), message) == CdwMessageBox.Yes:
            if self.controller.execute_change(self.selected_preset_id, sql):
                self.log(SqlPage.TEXT["working"])

    def refresh_tables(self) -> None:
        path = self.schema_tree.selected_file()
        if path:
            self.controller.refresh_database(path)
        else:
            self.controller.context()

    def copy_result(self, format):
        self.results.copy_result(format)

    def export_result(self, format):
        self.results.export_result(format)

    def _set_busy(self, *_args) -> None:
        busy = self.controller.busy
        selected = bool(self.selected_preset_id)
        self.new_button.setEnabled(not busy)
        self.preset_combo.setEnabled(not busy)
        self.edit_button.setEnabled(selected and not busy)
        linked = self.preset_combo.currentData(self.TABLE_ROLE) in self.schema_tree.linked_items
        icon = IconName.CHECK if linked else IconName.PLAY
        if self.collect_button.icon_name != icon:
            self.collect_button.setText(self.TEXT["connected" if linked else "collect"])
            self.collect_button.icon_name = icon
            self.collect_button._refresh_icon()
        self.collect_button.setEnabled(selected and not busy)
        self.sql_editor.setReadOnly(busy)
        self._update_helpers()
        self.schema_tree.setEnabled(not busy)
        self.attach_button.setEnabled(not busy)
        self.refresh_tables_button.setEnabled(not busy)
        self._drop_state()

    def _table_selected(self, item, column) -> None:
        if not self.controller.busy and (table := item.data(0, Qt.UserRole)):
            preset_id = item.data(0, self.schema_tree.PRESET_ROLE)
            if preset_id or table in self.schema_tree.linked_items:
                with QSignalBlocker(self.preset_combo):
                    index = (self.preset_combo.findData(preset_id) if preset_id
                             else self.preset_combo.findData(table, self.TABLE_ROLE))
                    self.preset_combo.setCurrentIndex(index)
            self.sql_editor.setPlainText(SqlPage.PREVIEW_SQL.format(table=table))
            self._set_busy()

    def _completed(self, operation: str, value) -> None:
        if not self.controller.accepting:
            return
        if operation == Operation.BOOT:
            self.refresh_presets()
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
        elif operation == Operation.COLLECT:
            result, tables = value
            self._show_tables(tables)
            self.log(SqlPage.TEXT["collected"].format(inserted=result.inserted_rows, total=result.total_rows, seconds=result.elapsed_seconds))
            if result.stderr:
                self.log_details_requested.emit(result.stderr)
        elif operation in (Operation.CHANGE, Operation.SAVE_EDITS, Operation.TASK,
                           Operation.SCHEMA_SAVE, Operation.SAVE_DATABASE):
            if operation == Operation.CHANGE:
                self.log(tr("data.dropped") if value is None else tr("data.changed").format(count=value))
            self.controller.context()
        self._set_busy()

    def log(self, message):
        self.log_requested.emit(message)
