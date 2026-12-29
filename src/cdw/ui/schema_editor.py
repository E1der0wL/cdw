"""Create DuckDB files and define collection policies for individual tables."""
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from qtpy.QtCore import QSignalBlocker, Signal

from cdw.domain.contracts import CdwError, KeyMatch, StorageMode, UniqueKey
from cdw.domain.schema import Column, TableSchema
from cdw.i18n import tr
from cdw.ui.controller import Operation
from cdw.ui.design.icons import IconName
from cdw.ui.design.spec import ButtonVariant, LayoutRole
from cdw.ui.workspace_editor import EmbeddedEditor
from cdw.ui.workspace_toolbar import (AttachedToolbar, ToolbarActionEdit, ToolbarButton, ToolbarComboBox,
                                      ToolbarLineEdit, ToolDivider)
from cdw.ui.schema_columns import SchemaColumns
from cdw.ui.widgets import (
    CdwButton, CdwFileDialog, CdwHBoxLayout, CdwIconButton, CdwLabel,
    CdwMenu, CdwMessageBox, CdwSectionHeading, CdwVBoxLayout,
)


@dataclass(frozen=True)
class SchemaSources:
    current_pane: Callable
    tables: Callable


class SchemaEditor(EmbeddedEditor):
    error_requested = Signal(object)

    def __init__(self, controller, sources, *, theme, plan_columns=()):
        super().__init__(theme=theme, back=tr("schema.back"))
        self.toolbar.setProperty("cdwSchemaBar", True)
        self.setWindowTitle(tr("schema.title"))
        self.controller = controller
        self.service = controller.service
        self.sources = sources
        self.plan_columns = plan_columns
        self._pending = None
        self._build_target()
        self._build_grid()
        self._show_definition(None)
        controller.completed.connect(self._completed)
        controller.failed.connect(self._failed)

    def start_new(self, path=None, *, sheet=False):
        if self.plan_columns:
            self.import_plan()
        elif sheet:
            self.import_sheet()
        self._loaded()
        if path:
            self.load_file(path)

    def _build_target(self):
        row = self.header
        options = dict(variant=ButtonVariant.TOOL, theme=self.theme)
        self.back_divider = ToolDivider(theme=self.theme)
        row.addWidget(self.back_divider)
        self.heading_icon = CdwLabel(theme=self.theme)
        self.theme.changed.connect(self._refresh_icon)
        self._refresh_icon(self.theme.current)
        row.addWidget(self.heading_icon)
        self.heading = CdwSectionHeading(tr("dbfile.file"), theme=self.theme)
        row.addWidget(self.heading)
        self.create_button = CdwIconButton(tr("schema.create"), icon=IconName.ADD, **options)
        self.refresh_button = CdwIconButton(tr("common.refresh"), icon=IconName.REFRESH, **options)
        self.path_edit = ToolbarActionEdit(action_text=tr("schema.open"), action_icon=IconName.FOLDER, theme=self.theme)
        self.path_edit.setAccessibleName(tr("dbfile.file"))
        self.open_button = self.path_edit.action_button
        self.path_edit.setReadOnly(True)
        self.path_edit.setPlaceholderText(tr("schema.destination"))
        row.addWidget(self.path_edit, 4)
        row.addWidget(self.create_button)
        row.addWidget(self.refresh_button)
        row.addWidget(ToolDivider(theme=self.theme))
        self.open_button.clicked.connect(lambda: self._browse(False))
        self.create_button.clicked.connect(lambda: self._browse(True))
        self.refresh_button.clicked.connect(lambda: self.load_file(self.path_edit.text(), self.table_combo.currentData()))
        self.refresh_button.setEnabled(False)

        self.table_combo = ToolbarComboBox(theme=self.theme)
        self.table_combo.setMinimumContentsLength(4)
        self.table_combo.addItem(tr("schema.new_table"), None)
        self.table_combo.setEnabled(False)
        self.name_edit = ToolbarLineEdit(theme=self.theme)
        self.name_edit.setPlaceholderText(tr("schema.name"))
        self.save_button = CdwButton(tr("ui.pages.sql.text.save_table"), icon=IconName.CHECK,
                                     variant=ButtonVariant.PRIMARY, theme=self.theme)
        self.save_button.setEnabled(False)
        row.addWidget(self.table_combo, 2)
        row.addWidget(self.name_edit, 3)
        row.addWidget(self.save_button)
        self.save_button.clicked.connect(self._save)
        self.table_combo.currentIndexChanged.connect(self._select_table)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        # Keep the filename and table name legible when the sidebar takes more space.
        wide = event.size().width() >= self.theme.current.metric("control_height") * 24
        for widget in (self.back_divider, self.heading_icon, self.heading):
            widget.setVisible(wide)

    def _refresh_icon(self, style):
        size = style.metric("icon")
        icon = self.theme.icons.icon(IconName.DATABASE, style.colors["muted"])
        self.heading_icon.setPixmap(icon.pixmap(size, size))

    def _build_grid(self):
        layout = CdwVBoxLayout(role=LayoutRole.FLUSH, theme=self.theme)
        self.body.addLayout(layout, 1)
        self.tools = AttachedToolbar(tr("schema.columns"), theme=self.theme)
        layout.addWidget(self.tools)
        row = self.tools.row
        self.add_button = ToolbarButton(tr("schema.add_column"), IconName.ADD, theme=self.theme)
        self.import_button = ToolbarButton(tr("schema.import"), IconName.TABLE, theme=self.theme, menu_arrow=True)
        row.addWidget(self.add_button)
        row.addWidget(self.import_button)
        row.addStretch(1)
        self.match_combo = ToolbarComboBox(theme=self.theme)
        self.match_combo.setMinimumContentsLength(6)
        self.match_combo.addItem(tr("keys.all"), KeyMatch.ALL)
        self.match_combo.addItem(tr("keys.any"), KeyMatch.ANY)
        match = CdwHBoxLayout(role=LayoutRole.ROW, theme=self.theme)
        match.addWidget(CdwLabel(tr("keys.match"), theme=self.theme))
        match.addWidget(self.match_combo)
        row.addLayout(match)
        self.grid = SchemaColumns(theme=self.theme)
        layout.addWidget(self.grid, 1)
        self.grid.keys_changed.connect(self._key_state)
        self.add_button.clicked.connect(lambda: self.grid.add_column())
        self.import_button.clicked.connect(self._import_menu)

    def _state(self):
        return self.name_edit.text(), self.match_combo.currentData(), self.grid.snapshot()

    def _submit(self, operation, work):
        if self._pending is None:
            self._pending = operation
            if not self.controller.submit(operation, work):
                self._pending = None

    def _key_state(self):
        count = len(self.grid.checked(self.grid.UNIQUE))
        self.match_combo.setEnabled(count > 1)

    def _browse(self, create=False):
        folder = self.path_edit.text() or str(self.service.config.data_directory)
        file_filter = tr("ui.preset_dialog.file_filter")
        if create:
            path, _ = CdwFileDialog.getSaveFileName(self, tr("schema.create"), folder, file_filter,
                                                     confirm_overwrite=False)
            if path and not Path(path).suffix:
                path += ".duckdb"
        else:
            path, _ = CdwFileDialog.getOpenFileName(self, tr("schema.open"), folder, file_filter)
        if path:
            self.load_file(path, create=create)

    def load_file(self, path, selected=None, *, create=False):
        if self.original and not self.confirm_discard():
            self._restore_selection()
            return

        def work():
            file = self.service.create_database(path) if create else path
            tables = self.service.schema_tables(file)
            schema = None
            if selected and selected in dict(tables):
                schema = self.service.table_schema(file, selected, allow_unmanaged=True)
            return file, tables, schema
        self._submit(Operation.SCHEMA_SAVE if create else Operation.SCHEMA_LOAD, work)

    def _restore_selection(self):
        with QSignalBlocker(self.table_combo):
            self.table_combo.setCurrentIndex(self.table_combo.findData(self.original.name) if self.original else 0)

    def _select_table(self):
        name = self.table_combo.currentData()
        if not self.original and not self.confirm_discard():
            self._restore_selection()
        elif name:
            self.load_file(self.path_edit.text(), name)
        elif self.confirm_discard():
            self._show_definition(None)
        else:
            self._restore_selection()

    def _completed(self, operation, value):
        if operation != self._pending:
            return
        self._pending = None
        if operation == Operation.SCHEMA_IMPORT:
            name, (columns, keys, indexes) = value
            initial = self._state() == self._initial and not self._imported_name
            self._apply_columns(columns, name, keys, indexes)
            if initial:
                self._loaded()
            return
        path, tables, schema = value
        if operation == Operation.SCHEMA_SAVE and schema:
            self.original = schema
            self.accept()
            return
        self.path_edit.setText(path)
        self.refresh_button.setEnabled(True)
        self.save_button.setEnabled(True)
        self.table_combo.setEnabled(True)
        self.table_combo.blockSignals(True)
        self.table_combo.clear()
        self.table_combo.addItem(tr("schema.new_table"), None)
        for name, managed in tables:
            self.table_combo.addItem(name if managed else f"{name} ({tr('schema.manage')})", name)
        self.table_combo.setCurrentIndex(self.table_combo.findData(schema.name) if schema else 0)
        self.table_combo.blockSignals(False)
        # Choosing a destination for a new table must not replace the draft.
        if schema is not None or self.original is not None:
            self._show_definition(schema)

    def _failed(self, operation, _error):
        if operation == self._pending:
            self._pending = None
            self._restore_selection()

    def _show_definition(self, schema):
        self.original = schema
        self.name_edit.setVisible(schema is None)
        self.name_edit.setText(schema.name if schema else "")
        self._imported_name = ""
        self.add_button.setVisible(schema is None)
        self.import_button.setVisible(schema is None)
        if schema:
            self.grid.load(schema.columns, keys=schema.keys, indexes=schema.indexes, locked=True)
        else:
            self.grid.load(())
            self.grid.add_column()
        self.match_combo.setCurrentIndex(self.match_combo.findData(schema.keys.key_match) if schema else 0)
        self._loaded()

    def _import_menu(self):
        menu = CdwMenu(self, theme=self.theme)
        choices = {
            menu.addAction(tr("schema.from_table")): self._import_table,
            menu.addAction(tr("schema.from_result")): self.import_sheet,
        }
        if self.plan_columns:
            choices[menu.addAction(tr("schema.from_plan"))] = self.import_plan
        button = self.import_button
        action = menu.exec(button.mapToGlobal(button.rect().bottomLeft()))
        menu.deleteLater()
        if action in choices:
            choices[action]()

    def _import_table(self):
        tables = self.sources.tables()
        if not tables:
            CdwMessageBox.warning(self, self.windowTitle(), tr("schema.no_table"))
            return
        menu = CdwMenu(self, theme=self.theme)
        labels = []
        for table in tables:
            origin = (tr("storage.memory") if table.storage_mode == StorageMode.MEMORY
                      else Path(table.storage_key).name)
            labels.append(f"{table.display_name} · {origin}")
        counts = Counter(labels)
        for table, label in zip(tables, labels):
            if counts[label] > 1:
                label = f"{table.schema_name}.{table.display_name} · {table.storage_key}"
            menu.addAction(label.replace("&", "&&")).setData(table)
        button = self.import_button
        action = menu.exec(button.mapToGlobal(button.rect().bottomLeft()))
        menu.deleteLater()
        if action:
            self.import_table(action.data())

    def import_table(self, source):
        self._submit(Operation.SCHEMA_IMPORT,
                     lambda: (source.display_name, self.service.workspace_definition(source)))

    def import_plan(self):
        self._import_columns(self.plan_columns)

    def import_sheet(self):
        pane = self.sources.current_pane()
        if pane is None:
            CdwMessageBox.warning(self, self.windowTitle(), tr("schema.no_result"))
            return
        result = pane.source_model.result
        self._import_columns(zip(result.columns, result.types))

    def _import_columns(self, fields):
        try:
            columns = [Column(name, dtype) for name, dtype in fields]
        except CdwError as exc:
            self.error_requested.emit(exc)
            return
        self._apply_columns(columns)

    def _apply_columns(self, columns, name="", keys=UniqueKey(), indexes=()):
        if self.grid.rowCount() > 1 or (self.grid.rowCount() and self.grid.cellWidget(0, 0).text()):
            if CdwMessageBox.question(self, self.windowTitle(), tr("schema.replace_columns")) != CdwMessageBox.Yes:
                return
        if name and self.name_edit.text().strip() in ("", self._imported_name):
            self.name_edit.setText(name)
            self._imported_name = name
        self.grid.load(columns, keys=keys, indexes=indexes)
        self.match_combo.setCurrentIndex(self.match_combo.findData(keys.key_match))

    def _save(self):
        previous = self.original
        path = self.path_edit.text()
        try:
            names = self.grid.checked(self.grid.UNIQUE)
            keys = UniqueKey(names, KeyMatch(self.match_combo.currentData()) if len(names) > 1 else KeyMatch.ALL)
            schema = TableSchema(self.name_edit.text().strip(), self.grid.columns(), keys, self.grid.checked(self.grid.INDEX))
        except CdwError as exc:
            self.error_requested.emit(exc)
            return

        def work():
            saved = self.service.save_schema(path, schema, previous)
            return path, None, saved
        self._submit(Operation.SCHEMA_SAVE, work)
