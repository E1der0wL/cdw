"""DuckDB destination fields and input choice for a one-off table task."""

from pathlib import Path
from weakref import WeakMethod, ref

from qtpy.QtCore import QSignalBlocker

from cdw.domain.contracts import CdwError, DuplicatePolicy, WriteMode
from cdw.domain.plans import Destination, SheetUpload
from cdw.i18n import tr
from cdw.ui.background import LatestRequest
from cdw.ui.parameters import ParameterFields, add_parameter_row
from cdw.ui.preset_inputs import InvalidCommandLine
from cdw.ui.result_actions import ResultActionDialog
from cdw.ui.unique_columns import duplicate_policy_combo
from cdw.ui.design.icons import IconName
from cdw.ui.design.spec import LayoutRole, TextRole
from cdw.ui.widgets import CdwComboBox, CdwHBoxLayout, CdwFieldButton, CdwLabel, CdwMessageBox, CdwPathEdit


CHANGES_ONLY = "changes_only"


class CollectionDestination:
    """Only registered tables are selectable. Never silently retarget a missing table."""

    def __init__(self, form, parent, service, target=None, *, create_schema=None, task=False):
        self._parent = ref(parent)
        self.form = form
        self.service = service
        self.loaded = None
        self.selected = None
        self.schema = None
        self.count_rows = False
        self.rows = None
        self._restore = None
        self.request = LatestRequest(parent)
        self.request.completed.connect(self._loaded)
        self.path_edit = CdwPathEdit(caption=tr("dbfile.file"), file_filter=tr("ui.preset_dialog.file_filter"),
                                     directory=service.config.data_directory, theme=parent.theme)
        self.table_combo = CdwComboBox(theme=parent.theme)
        self.table_combo.setEnabled(False)
        self.mode_combo = CdwComboBox(theme=parent.theme)
        self.mode_combo.addItem(tr("ui.preset_dialog.write_labels_2"), WriteMode.APPEND)
        self.mode_combo.addItem(tr("ui.preset_dialog.write_labels"), WriteMode.REPLACE)
        self.mode_combo.setEnabled(False)
        self.conflict_combo = duplicate_policy_combo(parent.theme)
        form.addRow(tr("dbfile.file"), self.path_edit)
        if create_schema:
            row = CdwHBoxLayout(role=LayoutRole.ROW, theme=parent.theme)
            self.create_button = CdwFieldButton(tr("schema.new_table"), icon=IconName.ADD, theme=parent.theme)
            self.create_button.clicked.connect(create_schema)
            row.addWidget(self.table_combo, 1)
            row.addWidget(self.create_button)
            form.addRow(tr("schema.table"), row)
        else:
            form.addRow(tr("schema.table"), self.table_combo)
        form.addRow(tr("ui.preset_dialog.labels.write"), self.mode_combo)
        self.empty_combo = None
        if task:
            self.empty_combo = CdwComboBox(theme=parent.theme)
            self.empty_combo.addItem(tr("plan.keep_empty"), False)
            self.empty_combo.addItem(tr("plan.replace_empty"), True)
            form.addRow(tr("plan.empty_rows"), self.empty_combo)
            form.setRowVisible(self.empty_combo, False)
            self.mode_combo.currentIndexChanged.connect(self._mode_changed)
        form.addRow(tr("keys.conflict"), self.conflict_combo)
        form.setRowVisible(self.conflict_combo, False)
        self.table_combo.currentIndexChanged.connect(self._select_table)
        self.path_edit.path_selected.connect(self.load)
        self.path_edit.textChanged.connect(self._clear)
        self.path_edit.editingFinished.connect(self.load)
        if target:
            self.path_edit.setText(target.path)
            self.load(target.table, restore=target)

    @property
    def busy(self):
        return self.request.busy

    def _mode_changed(self):
        replacing = self.mode_combo.currentData() == WriteMode.REPLACE
        self.form.setRowVisible(self.empty_combo, replacing)
        if not replacing:
            self.empty_combo.setCurrentIndex(0)

    @property
    def replace_empty(self):
        return bool(self.empty_combo is not None and self.mode_combo.currentData() == WriteMode.REPLACE
                    and self.empty_combo.currentData())

    def _notify(self):
        callback = self.selected() if self.selected else None
        if callback:
            callback()

    def _reset(self):
        self.request.invalidate()
        self._restore = None
        self.schema = self.rows = None
        self.mode_combo.setCurrentIndex(self.mode_combo.findData(WriteMode.APPEND))
        self.mode_combo.setEnabled(False)
        self.conflict_combo.setCurrentIndex(0)
        self.form.setRowVisible(self.conflict_combo, False)
        self._notify()

    def _select_table(self):
        self._reset()
        name = self.table_combo.currentData()
        if name and self.loaded:
            self._fetch(self.loaded, name, list_tables=False)

    def _clear(self):
        self.loaded = None
        self._reset()
        with QSignalBlocker(self.table_combo):
            self.table_combo.clear()
        self.table_combo.setEnabled(False)
        self._parent().feedback.clear()

    def select_saved(self, path, name):
        previous = self.mode_combo.currentData(), self.conflict_combo.currentData(), self.replace_empty
        self.path_edit.setText(path)
        self.load(name, restore=previous)

    def load(self, selected=None, *, restore=None):
        path = self.path_edit.text().strip()
        if not path or (selected is None and (self.loaded == path or self.busy)):
            return
        self._clear()
        self._restore = restore
        self._fetch(path, selected, list_tables=True)

    def _fetch(self, path, selected, *, list_tables):
        service, count = self.service, self.count_rows

        def read():
            names = None
            name = selected
            if list_tables:
                names = [n for n, managed in service.schema_tables(path) if managed]
                if not name and len(names) == 1:
                    name = names[0]
                if name not in names:
                    name = None
            schema = service.table_schema(path, name) if name else None
            rows = service.table_count(path, name) if name and count else None
            return path, names, selected, schema, rows

        self._parent().feedback.setText(tr("schema.loading"))
        self.request.start(read)

    def _loaded(self, result, error):
        parent = self._parent()
        if parent is None:
            return
        restore, self._restore = self._restore, None
        parent.feedback.clear()
        if error:
            parent.feedback.setText(getattr(error, "details", "") or str(error))
            parent.feedback.show()
            return
        path, names, selected, schema, self.rows = result
        self.loaded = path
        if names is not None:
            with QSignalBlocker(self.table_combo):
                for name in names:
                    self.table_combo.addItem(name, name)
                self.table_combo.setCurrentIndex(self.table_combo.findData(schema.name) if schema else -1)
            self.table_combo.setEnabled(bool(names))
        if not schema:
            if selected or not names:
                parent.feedback.setText(tr("schema.missing").format(name=selected) if selected else tr("schema.empty"))
                parent.feedback.show()
            return
        if isinstance(restore, Destination):
            if restore.table_id and restore.table_id != schema.table_id:
                self.table_combo.setCurrentIndex(-1)
                parent.feedback.setText(tr("schema.replaced").format(name=selected))
                parent.feedback.show()
                return
            restore = restore.mode, restore.duplicate_policy, restore.replace_empty
        self.schema = schema
        self.mode_combo.setEnabled(True)
        self.form.setRowVisible(self.conflict_combo, bool(schema.keys.unique_columns))
        if restore:
            mode, policy, replace_empty = restore
            self.mode_combo.setCurrentIndex(self.mode_combo.findData(mode))
            if self.empty_combo is not None and mode == WriteMode.REPLACE:
                self.empty_combo.setCurrentIndex(int(replace_empty))
            if schema.keys.unique_columns:
                self.conflict_combo.setCurrentIndex(self.conflict_combo.findData(policy))
        self._notify()

    def state(self):
        # Use the saved options during the lookup so loading alone is not an edit.
        if isinstance(self._restore, Destination):
            target = self._restore
            return (target.path, target.table, target.mode, target.duplicate_policy, target.replace_empty)
        return (self.path_edit.text(), self.table_combo.currentData(), self.mode_combo.currentData(),
                self.conflict_combo.currentData(), self.replace_empty)

    def values(self):
        self.load()
        name = self.table_combo.currentData()
        if not name or not self.loaded or not self.schema:
            raise ValueError(self._parent().feedback.text() or tr("schema.pick"))
        policy = (DuplicatePolicy(self.conflict_combo.currentData()) if self.schema.keys.unique_columns
                  else DuplicatePolicy.ERROR)
        mode = self.mode_combo.currentData()
        target = Destination(str(Path(self.loaded).expanduser().resolve()), name, policy,
                             WriteMode.APPEND if mode == CHANGES_ONLY else WriteMode(mode), self.schema.table_id,
                             self.replace_empty)
        # The writer checks this revision against the target at commit time.
        return target, self.schema


class SaveDatabaseDialog(ResultActionDialog):
    def __init__(self, service, parent=None, *, theme=None, pane=None):
        super().__init__(tr("dbfile.upload"), parent, theme=theme)
        self.pane = pane
        self._stamp = LatestRequest(self)
        self._stamp.completed.connect(self._checked)
        self._expected = None
        self.existing = None
        self.same = False
        self.summary = CdwLabel(role=TextRole.MUTED, theme=self.theme)
        self.summary.setWordWrap(True)
        self.content.addWidget(self.summary)
        dest = self.destination = CollectionDestination(self.form, self, service)
        dest.count_rows = pane is not None
        dest.selected = WeakMethod(self._selected)
        dest.mode_combo.currentIndexChanged.connect(self._describe)
        self.finish(tr("dbfile.upload"), self._save)
        self.submit_button.setEnabled(False)
        if pane and pane.snapshot.editable_file and pane.snapshot.main_table:
            dest.path_edit.setText(pane.snapshot.editable_file)
            dest.load(pane.snapshot.main_table)

    def _selected(self):
        dest = self.destination
        self.existing = None
        self.same = False
        self._expected = None
        self._stamp.invalidate()
        self.summary.clear()
        self.submit_button.setEnabled(dest.schema is not None)
        mode = dest.mode_combo
        with QSignalBlocker(mode):
            if mode.findData(CHANGES_ONLY) >= 0:
                mode.removeItem(mode.findData(CHANGES_ONLY))
            if not dest.schema or self.pane is None:
                return
            self.existing = dest.rows
            snapshot = self.pane.snapshot
            self.same = (snapshot.editable_file and Path(dest.loaded).resolve() == Path(snapshot.editable_file)
                         and snapshot.main_table == dest.schema.name)
            grid = self.pane.source_model.grid
            if (self.same and grid.dirty and grid.result().columns == snapshot.result.columns
                    and grid.result().types == snapshot.result.types
                    and all(f.source == i for i, f in enumerate(grid.fields))):
                mode.insertItem(0, tr("upload.changes"), CHANGES_ONLY)
                mode.setCurrentIndex(0)
        self._describe()

    def _describe(self):
        dest = self.destination
        if self.existing is None or not dest.schema:
            return
        grid = self.pane.source_model.grid
        proxy = self.pane.proxy
        filters = tr("upload.filtered") if proxy.filtered else tr("upload.all")
        mode = dest.mode_combo.currentData()
        self.changes = mode == CHANGES_ONLY
        self.form.setRowVisible(dest.conflict_combo, not self.changes and bool(dest.schema.keys.unique_columns))
        self.excluded = tuple(c for c in dest.schema.automatic if c in grid.result().columns)
        self.issue = ""
        self.feedback.clear()
        if self.changes:
            size = len(grid.base.rows)
            changed = {key for field in grid.fields for key, _ in field.edits() if key < size}
            if grid.structural:
                added = sum(k >= size for k in grid.order) if grid.next_id > size else 0
                removed = size + added - len(grid)
                if removed and changed:
                    changed.intersection_update(grid.order)
            else:
                added = removed = 0
            if proxy.filtered and (added or removed or changed.difference(proxy.source_rows(range(proxy.rowCount())))):
                self.issue = tr("upload.hidden")
            if any(f.pages and f.name in self.excluded for f in grid.fields):
                self.issue = tr("upload.auto_locked")
            self.summary.setText(tr("upload.delta").format(old=self.existing, edited=len(changed),
                                                           added=added, removed=removed, filters=filters))
            self.confirm = bool(removed)
        else:
            lines = [tr("upload.summary").format(old=self.existing, rows=proxy.rowCount(), filters=filters)]
            if self.excluded:
                lines.append(tr("upload.excluded").format(names=", ".join(self.excluded)))
            if mode == WriteMode.REPLACE:
                lines.append(tr("upload.replaced"))
            elif self.same:
                lines.append(tr("upload.duplicate"))
            self.summary.setText("\n".join(lines))
            self.confirm = mode == WriteMode.REPLACE or self.same or bool(self.excluded)
        # A different destination has no open source snapshot to compare with.
        if mode == WriteMode.REPLACE and not self.same and self._expected is None:
            self.issue = tr("upload.checking")
            if not self._stamp.busy:
                service, path, name = dest.service, dest.loaded, dest.schema.name
                self._stamp.start(lambda: service.table_stamp(path, name))
        self.feedback.setText(self.issue)
        self.submit_button.setEnabled(not self.issue)

    def _checked(self, stamp, error):
        if error or stamp.rows != self.existing:
            if self.destination.mode_combo.currentData() == WriteMode.REPLACE:
                self.issue = (getattr(error, "details", "") or str(error)) if error else tr("upload.stale")
                self.feedback.setText(self.issue)
            return
        self._expected = stamp
        self._describe()

    def _save(self):
        try:
            self.target, self.schema = self.destination.values()
            if self.pane is not None:
                if self.existing is None:
                    raise ValueError(self.feedback.text() or tr("schema.pick"))
                if self.issue:
                    raise ValueError(self.issue)
                if not self.changes:
                    result = self.pane.source_model.result
                    self.schema.validate_input((n, t) for n, t in zip(result.columns, result.types, strict=True)
                                               if n not in self.excluded)
                self.upload = SheetUpload(self.target, self.schema.revision, self.existing,
                                          () if self.changes else self.excluded, self.changes,
                                          self._expected if self.target.mode == WriteMode.REPLACE else None)
                if self.confirm:
                    prompt = tr("upload.confirm").format(path=self.target.path, name=self.target.table,
                                                         summary=self.summary.text())
                    action = CdwMessageBox.Action.UPLOAD
                    if self.changes:
                        action = CdwMessageBox.Action.APPLY_CHANGES
                    elif self.target.mode == WriteMode.REPLACE:
                        action = CdwMessageBox.Action.REPLACE_TABLE
                    if CdwMessageBox.question(self, action, prompt) != CdwMessageBox.Yes:
                        return
            elif self.target.mode == WriteMode.REPLACE:
                prompt = tr("dbfile.confirm").format(path=self.target.path, name=self.target.table)
                if CdwMessageBox.question(self, CdwMessageBox.Action.REPLACE_TABLE, prompt) != CdwMessageBox.Yes:
                    return
        except (CdwError, ValueError, RuntimeError, OSError) as exc:
            self.feedback.setText(exc.details if isinstance(exc, CdwError) and exc.details else str(exc))
            return
        self.accept()


class TaskSourceDialog(ResultActionDialog):
    def __init__(self, service, parent=None, *, theme=None):
        super().__init__(tr("dbfile.input_title"), parent, theme=theme, compact_form=True)
        self.inputs = None
        self.preset_error = ""
        self.service = service
        self.source_combo = CdwComboBox(theme=self.theme)
        self.source_combo.addItem(tr("common.preset"))
        self.source_combo.addItem(tr("storage.file"))
        self.preset_combo = CdwComboBox(theme=self.theme)
        for identifier, name, *_ in service.preset_choices():
            self.preset_combo.addItem(name, identifier)
        self.sql_ids = set()
        for identifier, name in service.sql_choices():
            self.preset_combo.addItem(f"{name} · SQL", identifier)
            self.sql_ids.add(identifier)
        self.path_edit = CdwPathEdit(caption=tr("dbfile.file"), file_filter=tr("ui.preset_dialog.file_filter"),
                                     theme=self.theme)
        self.table_combo = CdwComboBox(theme=self.theme)
        add_parameter_row(self.form, tr("dbfile.source"), self.source_combo)
        add_parameter_row(self.form, tr("common.preset"), self.preset_combo)
        self.preset_combo.currentIndexChanged.connect(self._parameters)
        add_parameter_row(self.form, tr("dbfile.file"), self.path_edit)
        add_parameter_row(self.form, tr("ui.preset_dialog.labels.table"), self.table_combo)
        self.path_edit.path_selected.connect(self._tables)
        self.path_edit.textChanged.connect(self._reset_tables)
        self.path_edit.editingFinished.connect(self._tables)
        self.source_combo.currentIndexChanged.connect(self._toggle)
        self.finish(tr("tasks.page.run"), self._run)
        self._list_tables = service.database_tables
        self.lookup = LatestRequest(self)
        self.lookup.completed.connect(self._show_tables)
        self._loaded = None
        self.source_combo.setCurrentIndex(0 if self.preset_combo.count() else 1)
        self._parameters()
        self._toggle()

    def _parameters(self, *_args, values=None, extra_arguments=()):
        if self.inputs is not None:
            self.content.removeWidget(self.inputs)
            self.inputs.hide()
            self.inputs.deleteLater()
            self.inputs = None
        self.preset_error = ""
        if self.preset_combo.currentData() and self.preset_combo.currentData() not in self.sql_ids:
            try:
                preset = self.service.get_preset(self.preset_combo.currentData())
                self.inputs = ParameterFields(preset, values or {}, extra_arguments=extra_arguments, theme=self.theme)
                self.content.insertWidget(1, self.inputs, 1)
            except CdwError as exc:
                self.preset_error = exc.details or str(exc)
        self._toggle()

    def _toggle(self):
        file = self.source_combo.currentIndex() == 1
        self.form.setRowVisible(self.preset_combo, not file)
        if self.inputs is not None:
            self.inputs.setVisible(not file)
        self.form.setRowVisible(self.path_edit, file)
        self.form.setRowVisible(self.table_combo, file)
        self.feedback.setText("" if file else self.preset_error)
        self.submit_button.setEnabled(not file or not self.lookup.busy)

    def _reset_tables(self):
        self.lookup.invalidate()
        self.submit_button.setEnabled(True)
        self._loaded = None
        self.table_combo.clear()
        self.feedback.clear()

    def _tables(self, *, selected=None, table_id=""):
        path = self.path_edit.text().strip()
        if not path or self._loaded == path or self.lookup.busy:
            return
        self._reset_tables()
        lookup = self._list_tables
        self.feedback.setText(tr("schema.loading"))
        self.submit_button.setEnabled(False)
        self.lookup.start(lambda: (path, lookup(path), selected, table_id))

    def _show_tables(self, result, error):
        self._toggle()
        if error:
            if self.source_combo.currentIndex() == 1:
                self.feedback.setText(getattr(error, "details", "") or str(error))
            return
        self._loaded, tables, selected, table_id = result
        self.table_ids = tables if isinstance(tables, dict) else {}
        for schema, name in tables:
            self.table_combo.addItem(f"{schema}.{name}", (schema, name))
        if selected:
            index = next((i for i, pair in enumerate(tables) if tuple(pair) == selected), -1)
            if index >= 0 and table_id and self.table_ids.get(selected) != table_id:
                index = -1
                if self.source_combo.currentIndex() == 1:
                    self.feedback.setText(tr("schema.replaced").format(name=selected[1]))
            self.table_combo.setCurrentIndex(index)
        if not tables and self.source_combo.currentIndex() == 1:
            self.feedback.setText(tr("dbfile.empty"))

    def _run(self):
        if self.source_combo.currentIndex() == 0:
            if self.preset_combo.currentData():
                if self.preset_error:
                    return
                self.source = {"preset_id": self.preset_combo.currentData()}
                if self.inputs is not None:
                    try:
                        values, extra, _ = self.inputs.bind()
                        self.source.update(parameters=values, extra_arguments=extra)
                    except (CdwError, InvalidCommandLine) as exc:
                        self.feedback.setText(getattr(exc, "details", "") or str(exc))
                        return
                self.accept()
                return
        else:
            self._tables()
            if self.table_combo.currentData():
                self.source = {"path": self._loaded, "table": self.table_combo.currentData()}
                self.accept()
                return
        if not self.feedback.text():
            self.feedback.setText(tr("dbfile.input"))
