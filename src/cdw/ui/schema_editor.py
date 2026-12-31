"""Create DuckDB files and define collection policies for individual tables."""
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from qtpy.QtCore import Signal

from cdw.domain.contracts import CdwError, KeyMatch, StorageMode, UniqueKey
from cdw.domain.schema import Column, TableSchema
from cdw.i18n import tr
from cdw.ui.context_menu import bind_rows
from cdw.ui.controller import Operation
from cdw.ui.design.icons import IconName
from cdw.ui.design.spec import LayoutRole
from cdw.ui.schema_target import SchemaTargetBar
from cdw.ui.workspace_toolbar import ToolbarButton, ToolbarComboBox
from cdw.ui.draft_history import DraftHistory
from cdw.ui.row_editor import RowActions
from cdw.ui.schema_columns import SchemaColumns
from cdw.ui.widgets import (
    CdwFileDialog, CdwHBoxLayout, CdwLabel,
    CdwMenu, CdwMessageBox, CdwVBoxLayout, CdwWidget,
)


@dataclass(frozen=True)
class SchemaSources:
    current_pane: Callable
    tables: Callable


def describe_changes(path, previous, schema, references):
    lines = [tr("schema.change_target").format(path=path, table=previous.name)]
    if previous.name != schema.name:
        lines.append(tr("schema.change_name").format(old=previous.name, new=schema.name))
        for kind, label in (("task", tr("pages.tasks.title")), ("sql", tr("sqlpreset.title"))):
            names = [name for group, name in references if group == kind]
            if names:
                lines.append(f"{label} · {', '.join(names)}")
        lines.append(tr("schema.rename_references"))
    old = dict.fromkeys(c.name for c in previous.columns)
    new = dict.fromkeys(c.name for c in schema.columns)
    added, dropped = [n for n in new if n not in old], [n for n in old if n not in new]
    if added:
        lines.append(tr("schema.change_add").format(names=", ".join(added)))
    if dropped:
        lines.append(tr("schema.change_drop").format(names=", ".join(dropped)))
    if previous.keys.unique_columns != schema.keys.unique_columns:
        lines.append(tr("schema.change_keys").format(names=", ".join(schema.keys.unique_columns) or tr("schema.none")))
    if previous.keys.key_match != schema.keys.key_match:
        mode = tr("keys.all") if schema.keys.key_match == KeyMatch.ALL else tr("keys.any")
        lines.append(tr("schema.change_match").format(mode=mode))
    if previous.indexes != schema.indexes:
        lines.append(tr("schema.change_indexes").format(names=", ".join(schema.indexes) or tr("schema.none")))
    action = CdwMessageBox.Action.DROP_COLUMNS if dropped else CdwMessageBox.Action.APPLY_SCHEMA
    return action, "\n".join(lines)


class SchemaEditor(CdwWidget):
    error_requested = Signal(object)
    pendingChanged = Signal()
    saved = Signal(object)
    renamed = Signal(str, str, str)
    activate_requested = Signal()
    closed = Signal()
    target_key = None
    source_key = None
    on_finish = None
    sql_dirty = False

    def __init__(self, controller, sources, *, theme, plan_columns=()):
        super().__init__(theme=theme)
        self._restoring = True
        self.body = CdwVBoxLayout(self, role=LayoutRole.FLUSH, theme=theme)
        self.grid = SchemaColumns(theme=theme)
        self.toolbar = SchemaTargetBar(self.grid, theme=theme)
        self.path_edit = self.toolbar.path_edit
        self.name_edit = self.toolbar.name_edit
        self.open_button = self.toolbar.open_button
        self.create_button = self.toolbar.create_button
        self.refresh_button = self.toolbar.refresh_button
        self.heading_icon = self.toolbar.heading_icon
        self.target_divider = self.toolbar.target_divider
        self.toolbar.browse_requested.connect(self._browse)
        self.toolbar.refresh_requested.connect(lambda: self.load_file(self.path_edit.text(), self.original.name))
        self.body.addWidget(self.toolbar)
        self.controller = controller
        self.service = controller.service
        self.sources = sources
        self.plan_columns = plan_columns
        self._pending = None
        self._build_grid()
        self.name_edit.textChanged.connect(self._record)
        self.match_combo.currentIndexChanged.connect(self._record)
        self.grid.draft_changed.connect(self._record)
        self.pendingChanged.connect(self._sync_save)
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

    def _column_menu(self, row):
        tools = self.row_actions
        return [tools.add, tools.up, tools.down, None, tools.remove] if row >= 0 else [tools.add]

    def _sync_rows(self):
        self.grid.batch.refresh()
        rows = self.grid.batch.selected()
        self.row_actions.sync_batch(rows, self.grid.rowCount(), removable=self.grid.can_remove(rows),
                                    first=self.grid.first_movable())

    def _build_grid(self):
        self.actions = CdwWidget(theme=self.theme)
        row = CdwHBoxLayout(self.actions, role=LayoutRole.SECTION_HEADER, theme=self.theme)
        self.row_actions = RowActions(row, theme=self.theme, add=self.grid.add_column,
                                      remove=self.grid.remove_selected, move=self.grid.move_selected, batch=True,
                                      add_label=tr("schema.add_column"))
        self.add_button = self.row_actions.add
        self.grid.itemSelectionChanged.connect(self._sync_rows)
        self.grid.keys_changed.connect(self._sync_rows)
        self.import_button = ToolbarButton(tr("schema.import"), IconName.TABLE, theme=self.theme, menu_arrow=True)
        row.addStretch(1)
        self.match_combo = ToolbarComboBox(theme=self.theme)
        self.match_combo.setMinimumContentsLength(6)
        self.match_combo.addItem(tr("keys.all"), KeyMatch.ALL)
        self.match_combo.addItem(tr("keys.any"), KeyMatch.ANY)
        match = CdwHBoxLayout(role=LayoutRole.ROW, theme=self.theme)
        self.match_label = CdwLabel(tr("keys.match"), theme=self.theme)
        match.addWidget(self.match_label)
        match.addWidget(self.match_combo)
        row.addLayout(match)
        bind_rows(self.grid, self._column_menu)
        row.addWidget(self.import_button)
        self.save_button = ToolbarButton(tr("schema.apply"), IconName.CHECK, theme=self.theme)
        self.save_button.setEnabled(False)
        self.save_button.clicked.connect(self._save)
        row.addWidget(self.save_button)
        self.body.addWidget(self.grid, 1)
        self.grid.keys_changed.connect(self._key_state)
        self.import_button.clicked.connect(self._import_menu)

    def _state(self):
        return self.name_edit.text(), self.match_combo.currentData(), self.grid.snapshot()

    @property
    def title(self):
        name = self.name_edit.text().strip()
        return tr("schema.tab").format(name=name) if name else tr("schema.tab_new")

    @property
    def dirty(self):
        return self.sql_dirty or self._changes.dirty

    def _sync_save(self):
        unchanged = self.original and self.original.revision and not self._changes.dirty
        self.save_button.setEnabled(bool(self.path_edit.text()) and not unchanged)

    @property
    def catalog(self):
        name = self.name_edit.text().strip()
        return {(name,): tuple(row[0] for row in self._changes.current[2] if row[0])} if name else {}

    def confirm_discard(self):
        return not self.dirty or CdwMessageBox.question(
            self, CdwMessageBox.Action.DISCARD,
            tr("schema.draft_discard").format(name=self.name_edit.text() or tr("schema.new_table"))
        ) == CdwMessageBox.Yes

    def _loaded(self):
        self._changes = DraftHistory(self._state())
        self._restoring = False
        self.pendingChanged.emit()

    def _record(self):
        if not self._restoring and self._changes.record(self._state()):
            self.pendingChanged.emit()

    @property
    def can_undo(self):
        return self._changes.can_undo

    @property
    def can_redo(self):
        return self._changes.can_redo

    def history(self, redo):
        if not self._changes.move(redo):
            return
        name, mode, rows = self._changes.current
        self._restoring = True
        try:
            self.name_edit.setText(name)
            self.match_combo.setCurrentIndex(self.match_combo.findData(mode))
            self.grid.restore(rows, self.original.columns if self.original else ())
        finally:
            self._restoring = False
        self.pendingChanged.emit()

    def _submit(self, operation, work):
        if self._pending is None:
            self._pending = operation
            if not self.controller.submit(operation, work):
                self._pending = None

    def _key_state(self):
        count = len(self.grid.checked(self.grid.UNIQUE))
        self.match_combo.setEnabled(count > 1)
        self.match_label.setVisible(count > 1)
        self.match_combo.setVisible(count > 1)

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
            return

        def work():
            if selected:
                return path, self.service.table_schema(path, selected, allow_unmanaged=True)
            destination = self.service.create_database(path) if create else self.service.schema_destination(path)
            return destination, None
        self._submit(Operation.SCHEMA_SAVE if create else Operation.SCHEMA_LOAD, work)

    def _completed(self, operation, value):
        if operation != self._pending:
            return
        self._pending = None
        if operation == Operation.SCHEMA_IMPORT:
            name, (columns, keys, indexes) = value
            initial = self._state() == self._changes.initial and not self._imported_name
            self._apply_columns(columns, name, keys, indexes)
            if initial:
                self._loaded()
            return
        path, schema = value
        self.path_edit.setText(str(path))
        if schema is None:
            # Choosing a destination for a new table must not replace the draft.
            self.pendingChanged.emit()
            return
        previous = self.original
        self._show_definition(schema)
        if operation == Operation.SCHEMA_SAVE:
            if previous and previous.name != schema.name:
                self.renamed.emit(str(path), previous.name, schema.name)
            self.saved.emit(self)

    def _failed(self, operation, _error):
        if operation == self._pending:
            self._pending = None
            if self.original is None:
                self.target_key = None

    def _show_definition(self, schema):
        self._restoring = True
        self.original = schema
        self.target_key = (Path(self.path_edit.text()).resolve(), schema.name.casefold()) if schema else None
        self.toolbar.set_existing(schema is not None)
        self.name_edit.setText(schema.name if schema else "")
        self._imported_name = ""
        self.import_button.setVisible(schema is None)
        if schema:
            self.grid.load(schema.columns, keys=schema.keys, indexes=schema.indexes, originals=schema.columns)
        else:
            self.grid.load(())
            self.grid.add_column()
            self.grid.clearSelection()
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
            CdwMessageBox.warning(self, tr("alert.import_failed"), tr("schema.no_table"))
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
            CdwMessageBox.warning(self, tr("alert.import_failed"), tr("schema.no_result"))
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
            if CdwMessageBox.question(self, CdwMessageBox.Action.REPLACE_COLUMNS, tr("schema.replace_columns")) != CdwMessageBox.Yes:
                return
        self._restoring = True
        if name and self.name_edit.text().strip() in ("", self._imported_name):
            self.name_edit.setText(name)
            self._imported_name = name
        self.grid.load(columns, keys=keys, indexes=indexes)
        self.match_combo.setCurrentIndex(self.match_combo.findData(keys.key_match))

        self._restoring = False
        self._record()

    def _definition(self):
        names = self.grid.checked(self.grid.UNIQUE)
        keys = UniqueKey(names, KeyMatch(self.match_combo.currentData()) if len(names) > 1 else KeyMatch.ALL)
        return TableSchema(self.name_edit.text().strip(), self.grid.columns(), keys, self.grid.checked(self.grid.INDEX))

    def stage_ddl(self, sql):
        try:
            schema, index = self.service.stage_schema_sql(
                sql, self.name_edit.text().strip(), self._definition, existing=self.original is not None)
        except CdwError as exc:
            self.error_requested.emit(exc)
            return
        if sql.strip().upper().startswith("CREATE") and not index and any(r[0] for r in self.grid.snapshot()):
            if CdwMessageBox.question(self, CdwMessageBox.Action.REPLACE_COLUMNS,
                                      tr("schema.replace_columns")) != CdwMessageBox.Yes:
                return
        self._restoring = True
        self.name_edit.setText(schema.name)
        self.grid.load(schema.columns, keys=schema.keys, indexes=schema.indexes,
                       originals=self.original.columns if self.original else ())
        self.match_combo.setCurrentIndex(self.match_combo.findData(schema.keys.key_match))
        self._restoring = False
        self.staged_sql = sql
        self.sql_dirty = False
        self._record()
        self.pendingChanged.emit()
        return tr("schema.ddl_index") if index else tr("schema.ddl_draft")

    def _confirm_changes(self, schema):
        previous = self.original
        path = self.path_edit.text()
        refs = self.service.table_references(path, previous.name) if previous.name != schema.name else ()
        action, message = describe_changes(path, previous, schema, refs)
        return CdwMessageBox.question(self, action, message) == CdwMessageBox.Yes

    def _save(self):
        if self.controller.busy:
            return
        if self.sql_dirty:
            CdwMessageBox.warning(self, tr("schema.properties"), tr("schema.ddl_pending"))
            return
        previous = self.original
        path = self.path_edit.text()
        try:
            schema = self._definition()
            if previous and not self._confirm_changes(schema):
                return
        except CdwError as exc:
            self.error_requested.emit(exc)
            return

        def work():
            saved = self.service.save_schema(path, schema, previous)
            return path, saved
        self._submit(Operation.SCHEMA_SAVE, work)
