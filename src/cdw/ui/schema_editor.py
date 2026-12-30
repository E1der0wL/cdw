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
from cdw.ui.workspace_toolbar import (Toolbar, ToolbarActionEdit, ToolbarButton, ToolbarComboBox, ToolbarFieldButton,
                                      ToolbarLineEdit, ToolDivider)
from cdw.ui.row_editor import RowActions
from cdw.ui.schema_columns import SchemaColumns
from cdw.ui.widgets import (
    CdwFileDialog, CdwHBoxLayout, CdwLabel,
    CdwMenu, CdwMessageBox, CdwSectionHeading, CdwVBoxLayout, CdwWidget,
)


@dataclass(frozen=True)
class SchemaSources:
    current_pane: Callable
    tables: Callable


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
        self._undo, self._redo = [], []
        self.body = CdwVBoxLayout(self, role=LayoutRole.FLUSH, theme=theme)
        self.toolbar = Toolbar(theme=theme, role=LayoutRole.ROW, surface="schemaBar")
        self.header = self.toolbar.row
        self.body.addWidget(self.toolbar)
        self.controller = controller
        self.service = controller.service
        self.sources = sources
        self.plan_columns = plan_columns
        self._pending = None
        self._build_target()
        self._build_grid()
        self.grid.horizontalHeader().geometriesChanged.connect(self._align_target)
        self.grid.horizontalHeader().sectionResized.connect(self._section_resized)
        self.theme.changed.connect(self._align_target)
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

    def _build_target(self):
        row = self.header
        self.heading_icon = CdwLabel(theme=self.theme)
        self.theme.changed.connect(self._refresh_icon)
        self._refresh_icon(self.theme.current)
        row.addWidget(self.heading_icon)
        self.heading = CdwSectionHeading(tr("dbfile.file"), theme=self.theme)
        row.addWidget(self.heading)
        self.create_button = ToolbarFieldButton(tr("schema.create"), icon=IconName.ADD, theme=self.theme)
        self.refresh_button = ToolbarFieldButton(tr("common.refresh"), icon=IconName.REFRESH, theme=self.theme)
        self.path_edit = ToolbarActionEdit(action_text=tr("schema.open"), action_icon=IconName.FOLDER, theme=self.theme)
        self.path_edit.setAccessibleName(tr("dbfile.file"))
        self.open_button = self.path_edit.action_button
        self.path_edit.setReadOnly(True)
        self.path_edit.setPlaceholderText(tr("schema.destination"))
        row.addWidget(self.path_edit)
        row.addWidget(self.create_button)
        row.addWidget(self.refresh_button)
        self.target_divider = ToolDivider(theme=self.theme)
        row.addWidget(self.target_divider)
        self.open_button.clicked.connect(lambda: self._browse(False))
        self.create_button.clicked.connect(lambda: self._browse(True))
        self.refresh_button.clicked.connect(lambda: self.load_file(self.path_edit.text(), self.original.name))

        self.name_edit = ToolbarLineEdit(theme=self.theme)
        self.name_edit.setAccessibleName(tr("schema.name"))
        self.name_edit.setPlaceholderText(tr("schema.name"))
        self.save_button = ToolbarButton(tr("schema.apply"), IconName.CHECK, theme=self.theme)
        self.save_button.setEnabled(False)
        row.addWidget(self.name_edit, 1)
        self.save_button.clicked.connect(self._save)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._align_target()

    def _section_resized(self, column, before, after):
        if column == self.grid.TYPE:
            self._align_target()

    def _align_target(self):
        style = self.theme.current
        border = style.metric("border")
        wide = self.width() >= style.metric("control_height") * 24
        for widget in (self.heading_icon, self.heading):
            widget.setVisible(wide)
        # Center the database icon over Select All and end the name field at the last check mark.
        check = style.metric("check_size")
        left = (self.grid.batch.box_width - (style.metric("icon") if wide else check)) // 2
        right = (self.grid.columnWidth(self.grid.INDEX) - check) // 2
        scrollbar = self.grid.verticalScrollBar()
        if scrollbar.isVisibleTo(self.grid):
            right += scrollbar.width()
        self.header.setContentsMargins(left, 0, right, 0)
        # Use the unscrolled column boundary so a horizontal pan never moves the form.
        header = self.grid.horizontalHeader()
        boundary = header.x() + header.sectionPosition(self.grid.DEFAULT) - border
        start = boundary + self.target_divider.width() // 2 + self.header.spacing()
        self.name_edit.setMaximumWidth(max(3 * style.metric("control_height"), self.grid.width() - right - start))

    def _refresh_icon(self, style):
        size = style.metric("icon")
        icon = self.theme.icons.icon(IconName.DATABASE, style.colors["muted"])
        self.heading_icon.setPixmap(icon.pixmap(size, size))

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
        self.grid = SchemaColumns(theme=self.theme)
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
        return self.sql_dirty or self._initial != self._last

    def _sync_save(self):
        unchanged = self.original and self.original.revision and self._last == self._initial
        self.save_button.setEnabled(bool(self.path_edit.text()) and not unchanged)

    @property
    def catalog(self):
        name = self.name_edit.text().strip()
        return {(name,): tuple(row[0] for row in self._last[2] if row[0])} if name else {}

    def confirm_discard(self):
        return not self.dirty or CdwMessageBox.question(
            self, CdwMessageBox.Action.DISCARD,
            tr("schema.draft_discard").format(name=self.name_edit.text() or tr("schema.new_table"))
        ) == CdwMessageBox.Yes

    def _loaded(self):
        self._initial = self._last = self._state()
        self._undo.clear()
        self._redo.clear()
        self._restoring = False
        self.pendingChanged.emit()

    def _record(self):
        if self._restoring:
            return
        state = self._state()
        if state != self._last:
            self._undo.append(self._last)
            del self._undo[:-100]
            self._last = state
            self._redo.clear()
            self.pendingChanged.emit()

    @property
    def can_undo(self):
        return bool(self._undo)

    @property
    def can_redo(self):
        return bool(self._redo)

    def history(self, redo):
        source, target = (self._redo, self._undo) if redo else (self._undo, self._redo)
        if not source:
            return
        target.append(self._last)
        self._last = source.pop()
        name, mode, rows = self._last
        self._restoring = True
        self.name_edit.setText(name)
        self.match_combo.setCurrentIndex(self.match_combo.findData(mode))
        self.grid.restore(rows, self.original.columns if self.original else ())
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
            initial = self._state() == self._initial and not self._imported_name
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
        self.open_button.setVisible(schema is None)
        self.create_button.setVisible(schema is None)
        self.refresh_button.setVisible(schema is not None)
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
        lines = [tr("schema.change_target").format(path=self.path_edit.text(), table=previous.name)]
        if previous.name != schema.name:
            lines.append(tr("schema.change_name").format(old=previous.name, new=schema.name))
            refs = self.service.metadata.table_references(self.path_edit.text(), previous.name)
            for kind, label in (("task", tr("pages.tasks.title")), ("sql", tr("sqlpreset.title"))):
                names = [name for group, name in refs if group == kind]
                if names:
                    lines.append(f"{label} · {', '.join(names)}")
            lines.append(tr("schema.rename_references"))
        old, new = [c.name for c in previous.columns], [c.name for c in schema.columns]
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
        return CdwMessageBox.question(self, action, "\n".join(lines)) == CdwMessageBox.Yes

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
