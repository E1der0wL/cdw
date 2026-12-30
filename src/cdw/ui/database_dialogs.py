"""DuckDB destination fields and input choice for a one-off table task."""

from pathlib import Path
from weakref import WeakMethod, ref

from qtpy.QtCore import QSignalBlocker, QThreadPool, Qt, Slot

from cdw.domain.contracts import CdwError, DuplicatePolicy, WriteMode
from cdw.domain.plans import Destination, SheetUpload
from cdw.i18n import tr
from cdw.ui.background import ServerAction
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
            self.load(target.table)
            if self.schema and target.table_id and target.table_id != self.schema.table_id:
                self.table_combo.setCurrentIndex(-1)
                parent.feedback.setText(tr("schema.replaced").format(name=target.table))
            if self.schema:
                self.mode_combo.setCurrentIndex(self.mode_combo.findData(target.mode))
                if self.empty_combo is not None and target.mode == WriteMode.REPLACE:
                    self.empty_combo.setCurrentIndex(int(target.replace_empty))
            if self.schema and self.schema.keys.unique_columns:
                self.conflict_combo.setCurrentIndex(self.conflict_combo.findData(target.duplicate_policy))

    def _mode_changed(self):
        replacing = self.mode_combo.currentData() == WriteMode.REPLACE
        self.form.setRowVisible(self.empty_combo, replacing)
        if not replacing:
            self.empty_combo.setCurrentIndex(0)

    @property
    def replace_empty(self):
        return bool(self.empty_combo is not None and self.mode_combo.currentData() == WriteMode.REPLACE
                    and self.empty_combo.currentData())

    def _select_table(self):
        self._read_schema()
        callback = self.selected() if self.selected else None
        if callback:
            callback()

    def _read_schema(self):
        self.schema = None
        self.mode_combo.setCurrentIndex(self.mode_combo.findData(WriteMode.APPEND))
        self.mode_combo.setEnabled(False)
        self.conflict_combo.setCurrentIndex(0)
        self.form.setRowVisible(self.conflict_combo, False)
        name = self.table_combo.currentData()
        if not name or not self.loaded:
            return
        self._parent().feedback.clear()
        try:
            self.schema = self.service.table_schema(self.loaded, name)
        except CdwError as exc:
            self._parent().feedback.setText(exc.details or str(exc))
            return
        self.mode_combo.setEnabled(True)
        self.form.setRowVisible(self.conflict_combo, bool(self.schema.keys.unique_columns))

    def _clear(self):
        self.loaded = None
        self.table_combo.clear()
        self.table_combo.setEnabled(False)
        self._parent().feedback.clear()

    def select_saved(self, path, name):
        mode = self.mode_combo.currentData()
        conflict = self.conflict_combo.currentData()
        self.path_edit.setText(path)
        self.load(name)
        if self.schema:
            self.mode_combo.setCurrentIndex(self.mode_combo.findData(mode))
            if self.schema.keys.unique_columns:
                self.conflict_combo.setCurrentIndex(self.conflict_combo.findData(conflict))

    def load(self, selected=None):
        path = self.path_edit.text().strip()
        if not path or (self.loaded == path and selected is None):
            return
        self._clear()
        try:
            tables = self.service.schema_tables(path)
        except CdwError as exc:
            self._parent().feedback.setText(exc.details or str(exc))
            return
        self.loaded = path
        with QSignalBlocker(self.table_combo):
            for name, managed in tables:
                if managed:
                    self.table_combo.addItem(name, name)
            if selected:
                self.table_combo.setCurrentIndex(self.table_combo.findData(selected))
            elif self.table_combo.count() > 1:
                self.table_combo.setCurrentIndex(-1)
        self.table_combo.setEnabled(bool(self.table_combo.count()))
        self._select_table()
        if selected and self.table_combo.currentIndex() < 0:
            self._parent().feedback.setText(tr("schema.missing").format(name=selected))
        elif not self.table_combo.count():
            self._parent().feedback.setText(tr("schema.empty"))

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
        if self.service.table_schema(target.path, target.table).revision != self.schema.revision:
            raise ValueError(tr("schema.invalid"))
        return target, self.schema


class SaveDatabaseDialog(ResultActionDialog):
    def __init__(self, service, parent=None, *, theme=None, pane=None):
        super().__init__(tr("dbfile.upload"), parent, theme=theme)
        self.pane = pane
        self._stamp_worker = None
        self._expected = None
        self.existing = None
        self.same = False
        self.summary = CdwLabel(role=TextRole.MUTED, theme=self.theme)
        self.summary.setWordWrap(True)
        self.content.addWidget(self.summary)
        dest = self.destination = CollectionDestination(self.form, self, service)
        dest.selected = WeakMethod(self._selected)
        dest.mode_combo.currentIndexChanged.connect(self._describe)
        self.finish(tr("dbfile.upload"), self._save)
        if pane and pane.snapshot.editable_file and pane.snapshot.main_table:
            dest.path_edit.setText(pane.snapshot.editable_file)
            dest.load(pane.snapshot.main_table)

    def _selected(self):
        dest = self.destination
        self.existing = None
        self.same = False
        self._expected = None
        self._stamp_worker = None
        self.summary.clear()
        self.submit_button.setEnabled(True)
        mode = dest.mode_combo
        with QSignalBlocker(mode):
            if mode.findData(CHANGES_ONLY) >= 0:
                mode.removeItem(mode.findData(CHANGES_ONLY))
            if not dest.schema or self.pane is None:
                return
            try:
                self.existing = dest.service.table_count(dest.loaded, dest.schema.name)
            except CdwError as exc:
                self.feedback.setText(exc.details or str(exc))
                return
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
            if self._stamp_worker is None:
                service, path, name = dest.service, dest.loaded, dest.schema.name
                self._stamp_worker = ServerAction(lambda: service.table_stamp(path, name))
                self._stamp_worker.signals.completed.connect(self._checked, Qt.QueuedConnection)
                QThreadPool.globalInstance().start(self._stamp_worker)
        self.feedback.setText(self.issue)
        self.submit_button.setEnabled(not self.issue)

    @Slot(object, object)
    def _checked(self, stamp, error):
        if not self._stamp_worker or self.sender() != self._stamp_worker.signals:
            return
        self._stamp_worker = None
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

    def _reset_tables(self):
        self._loaded = None
        self.table_combo.clear()
        self.feedback.clear()

    def _tables(self):
        path = self.path_edit.text().strip()
        if not path or self._loaded == path:
            return
        self._reset_tables()
        try:
            for schema, name in self.service.database_tables(path):
                self.table_combo.addItem(f"{schema}.{name}", (schema, name))
            if not self.table_combo.count():
                self.feedback.setText(tr("dbfile.empty"))
            self._loaded = path
        except CdwError as exc:
            self.feedback.setText(exc.details or str(exc))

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
