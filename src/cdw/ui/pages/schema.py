"""Create DuckDB files and define collection policies for individual tables."""
from collections import Counter
from pathlib import Path

from cdw.domain.contracts import CdwError, KeyMatch, StorageMode, UniqueKey
from cdw.domain.schema import Column, TableSchema
from cdw.i18n import tr
from cdw.ui.controller import Operation
from cdw.ui.design.icons import IconName
from cdw.ui.design.spec import ButtonVariant, LayoutRole
from cdw.ui.pages.base import BasePage, PageId, PageSpec
from cdw.ui.schema_columns import SchemaColumns
from cdw.ui.widgets import (
    CdwActionLineEdit, CdwButton, CdwComboBox, CdwFileDialog, CdwHBoxLayout, CdwLabel, CdwLineEdit,
    CdwMenu, CdwMessageBox, CdwSection,
)


class SchemaPage(BasePage):
    SPEC = PageSpec(PageId.SCHEMA, tr("pages.schema.title"), tr("pages.schema.title"), "", IconName.RESTORE)

    def __init__(self, service, controller, current_pane, workspace_tables, *, theme):
        super().__init__(theme=theme)
        self.service = service
        self.controller = controller
        self.current_pane = current_pane
        self.workspace_tables = workspace_tables
        self.original = None
        self.build_content()
        controller.completed.connect(self._completed)
        controller.failed.connect(self._failed)

    def build_content(self):
        files = CdwSection(tr("dbfile.file"), theme=self.theme)
        self.content.addWidget(files)
        self.create_button = CdwButton(tr("schema.create"), icon=IconName.ADD, theme=self.theme)
        self.refresh_button = CdwButton(tr("common.refresh"), icon=IconName.REFRESH, theme=self.theme)
        for button in (self.create_button, self.refresh_button):
            files.header.addWidget(button)
        self.path_edit = CdwActionLineEdit(action_text=tr("schema.open"), action_icon=IconName.FOLDER, theme=self.theme)
        self.open_button = self.path_edit.action_button
        self.path_edit.setReadOnly(True)
        self.path_edit.setPlaceholderText(tr("schema.destination"))
        files.content.addWidget(self.path_edit)
        self.open_button.clicked.connect(lambda: self._browse(False))
        self.create_button.clicked.connect(lambda: self._browse(True))
        self.refresh_button.clicked.connect(lambda: self.load_file(self.path_edit.text(), self.table_combo.currentData()))
        self.refresh_button.setEnabled(False)

        self.definition = CdwSection(tr("schema.table"), theme=self.theme)
        self.content.addWidget(self.definition, 1)
        self.table_combo = CdwComboBox(theme=self.theme)
        self.table_combo.addItem(tr("schema.new_table"), None)
        self.table_combo.setEnabled(False)
        self.name_edit = CdwLineEdit(theme=self.theme)
        self.name_edit.setPlaceholderText(tr("schema.name"))
        self.save_button = CdwButton(tr("ui.pages.sql.text.save_table"), icon=IconName.CHECK,
                                     variant=ButtonVariant.PRIMARY, theme=self.theme)
        self.save_button.setEnabled(False)
        self.definition.header.addWidget(self.save_button)
        target = CdwHBoxLayout(role=LayoutRole.ROW, theme=self.theme)
        self.definition.content.addLayout(target)
        target.addWidget(self.table_combo, 1)
        target.addWidget(self.name_edit, 1)
        self.match_combo = CdwComboBox(theme=self.theme)
        self.match_combo.setMinimumContentsLength(5)
        self.match_combo.addItem(tr("keys.all"), KeyMatch.ALL)
        self.match_combo.addItem(tr("keys.any"), KeyMatch.ANY)
        target.addWidget(CdwLabel(tr("keys.match"), theme=self.theme))
        target.addWidget(self.match_combo, 1)
        actions = CdwHBoxLayout(role=LayoutRole.ROW, theme=self.theme)
        self.definition.content.addLayout(actions)
        actions.addWidget(CdwLabel(tr("schema.columns"), theme=self.theme), 1)
        self.table_import_button = CdwButton(tr("schema.from_table"), icon=IconName.DATABASE, theme=self.theme)
        self.import_button = CdwButton(tr("schema.from_result"), icon=IconName.TABLE, theme=self.theme)
        self.add_button = CdwButton(tr("common.add"), icon=IconName.ADD, theme=self.theme)
        actions.addWidget(self.table_import_button)
        actions.addWidget(self.import_button)
        actions.addWidget(self.add_button)
        self.grid = SchemaColumns(theme=self.theme)
        self.definition.content.addWidget(self.grid, 1)
        self.grid.keys_changed.connect(self._key_state)
        self.add_button.clicked.connect(lambda: self.grid.add_column())
        self.import_button.clicked.connect(self._import_columns)
        self.table_import_button.clicked.connect(self._import_table)
        self.save_button.clicked.connect(self._save)
        self.table_combo.currentIndexChanged.connect(self._select_table)
        self._show_definition(None)

    def _key_state(self):
        count = len(self.grid.checked(3))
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
        def work():
            file = self.service.create_database(path) if create else path
            tables = self.service.schema_tables(file)
            schema = None
            if selected and selected in dict(tables):
                schema = self.service.table_schema(file, selected, allow_unmanaged=True)
            return file, tables, schema
        self.controller.submit(Operation.SCHEMA_SAVE if create else Operation.SCHEMA_LOAD, work)

    def _select_table(self):
        name = self.table_combo.currentData()
        if name:
            self.load_file(self.path_edit.text(), name)
        else:
            self._show_definition(None)

    def _completed(self, operation, value):
        if operation == Operation.SCHEMA_IMPORT:
            name, (columns, keys, indexes) = value
            self._apply_columns(columns, name, keys, indexes)
            return
        if operation not in (Operation.SCHEMA_LOAD, Operation.SCHEMA_SAVE):
            return
        path, tables, schema = value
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
        if operation == Operation.SCHEMA_SAVE and schema:
            self.log_requested.emit(tr("schema.saved").format(name=schema.name))

    def _failed(self, operation, _error):
        if operation == Operation.SCHEMA_LOAD:
            self.table_combo.blockSignals(True)
            self.table_combo.setCurrentIndex(self.table_combo.findData(self.original.name) if self.original else 0)
            self.table_combo.blockSignals(False)

    def _show_definition(self, schema):
        self.original = schema
        self.name_edit.setVisible(schema is None)
        self.name_edit.setText(schema.name if schema else "")
        self._imported_name = ""
        self.add_button.setVisible(schema is None)
        self.import_button.setVisible(schema is None)
        self.table_import_button.setVisible(schema is None)
        if schema:
            self.grid.load(schema.columns, keys=schema.keys, indexes=schema.indexes, locked=True)
        else:
            self.grid.load(())
            self.grid.add_column()
        self.match_combo.setCurrentIndex(self.match_combo.findData(schema.keys.key_match) if schema else 0)

    def _import_table(self):
        tables = self.workspace_tables()
        if not tables:
            CdwMessageBox.warning(self, self.SPEC.title, tr("schema.no_table"))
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
        button = self.table_import_button
        action = menu.exec(button.mapToGlobal(button.rect().bottomLeft()))
        menu.deleteLater()
        if action:
            source = action.data()
            self.controller.submit(Operation.SCHEMA_IMPORT,
                                   lambda: (source.display_name, self.service.workspace_definition(source)))

    def _import_columns(self):
        pane = self.current_pane()
        if pane is None:
            CdwMessageBox.warning(self, self.SPEC.title, tr("schema.no_result"))
            return
        result = pane.source_model.result
        try:
            columns = [Column(name, dtype) for name, dtype in zip(result.columns, result.types)]
        except CdwError as exc:
            self.error_requested.emit(exc)
            return
        self._apply_columns(columns)

    def _apply_columns(self, columns, name="", keys=UniqueKey(), indexes=()):
        if self.grid.rowCount() > 1 or (self.grid.rowCount() and self.grid.cellWidget(0, 0).text()):
            if CdwMessageBox.question(self, self.SPEC.title, tr("schema.replace_columns")) != CdwMessageBox.Yes:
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
            names = self.grid.checked(3)
            keys = UniqueKey(names, KeyMatch(self.match_combo.currentData()) if len(names) > 1 else KeyMatch.ALL)
            schema = TableSchema(self.name_edit.text().strip(), self.grid.columns(), keys, self.grid.checked(4))
        except CdwError as exc:
            self.error_requested.emit(exc)
            return

        def work():
            saved = self.service.save_schema(path, schema, previous)
            return path, self.service.schema_tables(path), saved
        self.controller.submit(Operation.SCHEMA_SAVE, work)
