"""DuckDB destination fields and input choice for a one-off table task."""

from pathlib import Path
from weakref import ref

from qtpy.QtCore import QSignalBlocker

from cdw.domain.contracts import CdwError, DuplicatePolicy, KeyPolicy, WriteMode
from cdw.domain.plans import Destination
from cdw.i18n import tr
from cdw.ui.design.icons import IconName
from cdw.ui.parameters import ParameterFields
from cdw.ui.result_actions import ResultActionDialog
from cdw.ui.unique_columns import WriteFields, duplicate_policy_combo
from cdw.ui.widgets import CdwActionLineEdit, CdwComboBox, CdwFileDialog, CdwMessageBox


class DatabaseDestination:
    """Compatibility fields for direct preset schedules without a task."""

    def __init__(self, form, parent, default="", *, keys=KeyPolicy()):
        self.form = form
        self.parent = parent
        self.path_edit = CdwActionLineEdit(str(default), action_text=tr("common.choose"),
                                          action_icon=IconName.FOLDER, theme=parent.theme)
        self.path_edit.action_button.clicked.connect(self._browse)
        form.addRow(tr("dbfile.file"), self.path_edit)
        self.write = WriteFields(form, parent.theme, keys)
        self.mode_combo = self.write.mode_combo

    def show_fields(self, visible):
        self.form.setRowVisible(self.path_edit, visible)
        self.write.show_fields(visible)

    def _browse(self):
        path, _ = CdwFileDialog.getSaveFileName(self.parent, tr("dbfile.file"), self.path_edit.text(),
                                                 tr("ui.preset_dialog.file_filter"), confirm_overwrite=False)
        if path:
            self.path_edit.setText(path)

    def values(self):
        text = self.path_edit.text().strip()
        if not text or "\0" in text:
            raise ValueError(tr("ui.result_actions.text.path_required"))
        path = Path(text).expanduser()
        if not path.is_absolute() or path.is_dir():
            raise ValueError(tr("dbfile.invalid"))
        if not path.suffix:
            path = path.with_suffix(".duckdb")
        return str(path), WriteMode(self.mode_combo.currentData()), self.write.policy()


class CollectionDestination:
    """Only registered tables are selectable. Never silently retarget a missing table."""

    def __init__(self, form, parent, service, target=None):
        self._parent = ref(parent)
        self.form = form
        self.service = service
        self.loaded = None
        self.schema = None
        self.path_edit = CdwActionLineEdit(action_text=tr("common.choose"), action_icon=IconName.FOLDER,
                                          theme=parent.theme)
        self.table_combo = CdwComboBox(theme=parent.theme)
        self.table_combo.setEnabled(False)
        self.mode_combo = CdwComboBox(theme=parent.theme)
        self.mode_combo.addItem(tr("ui.preset_dialog.write_labels_2"), WriteMode.APPEND)
        self.mode_combo.addItem(tr("ui.preset_dialog.write_labels"), WriteMode.REPLACE)
        self.mode_combo.setEnabled(False)
        self.conflict_combo = duplicate_policy_combo(parent.theme)
        form.addRow(tr("dbfile.file"), self.path_edit)
        form.addRow(tr("schema.table"), self.table_combo)
        form.addRow(tr("ui.preset_dialog.labels.write"), self.mode_combo)
        form.addRow(tr("keys.conflict"), self.conflict_combo)
        form.setRowVisible(self.conflict_combo, False)
        self.table_combo.currentIndexChanged.connect(self._select_table)
        self.path_edit.action_button.clicked.connect(self._browse)
        self.path_edit.textChanged.connect(self._clear)
        self.path_edit.editingFinished.connect(self.load)
        if target:
            self.path_edit.setText(target.path)
            self.load(target.table)
            if self.schema:
                self.mode_combo.setCurrentIndex(self.mode_combo.findData(target.mode))
            if self.schema and self.schema.keys.unique_columns:
                self.conflict_combo.setCurrentIndex(self.conflict_combo.findData(target.duplicate_policy))

    def _select_table(self):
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

    def _browse(self):
        folder = self.path_edit.text() or str(self.service.config.data_directory)
        path, _ = CdwFileDialog.getOpenFileName(self._parent(), tr("dbfile.file"), folder,
                                                tr("ui.preset_dialog.file_filter"))
        if path:
            self.path_edit.setText(path)
            self.load()

    def load(self, selected=None):
        path = self.path_edit.text().strip()
        if not path or self.loaded == path:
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
        target = Destination(str(Path(self.loaded).expanduser().resolve()), name, policy,
                             WriteMode(self.mode_combo.currentData()))
        if self.service.table_schema(target.path, target.table).revision != self.schema.revision:
            raise ValueError(tr("schema.invalid"))
        return target, self.schema


class SaveDatabaseDialog(ResultActionDialog):
    def __init__(self, service, parent=None, *, theme=None):
        super().__init__(tr("dbfile.upload"), parent, theme=theme)
        self.destination = CollectionDestination(self.form, self, service)
        self.finish(tr("dbfile.upload"), self._save)

    def _save(self):
        try:
            self.target, self.schema = self.destination.values()
            if self.target.mode == WriteMode.REPLACE:
                prompt = tr("dbfile.confirm").format(path=self.target.path, name=self.target.table)
                if CdwMessageBox.question(self, tr("dbfile.upload"), prompt) != CdwMessageBox.Yes:
                    return
        except (CdwError, ValueError, RuntimeError, OSError) as exc:
            self.feedback.setText(exc.details if isinstance(exc, CdwError) and exc.details else str(exc))
            return
        self.accept()


class TaskSourceDialog(ResultActionDialog):
    def __init__(self, service, parent=None, *, theme=None):
        super().__init__(tr("dbfile.input_title"), parent, theme=theme, scrollable=True)
        self.inputs = None
        self.preset_error = ""
        self.service = service
        self.source_combo = CdwComboBox(theme=self.theme)
        self.source_combo.addItem(tr("common.preset"))
        self.source_combo.addItem(tr("storage.file"))
        self.preset_combo = CdwComboBox(theme=self.theme)
        for identifier, name, *_ in service.preset_choices():
            self.preset_combo.addItem(name, identifier)
        self.path_edit = CdwActionLineEdit(action_text=tr("common.choose"), action_icon=IconName.FOLDER, theme=self.theme)
        self.table_combo = CdwComboBox(theme=self.theme)
        self.form.addRow(tr("dbfile.source"), self.source_combo)
        self.form.addRow(tr("common.preset"), self.preset_combo)
        self.preset_combo.currentIndexChanged.connect(self._parameters)
        self.form.addRow(tr("dbfile.file"), self.path_edit)
        self.form.addRow(tr("ui.preset_dialog.labels.table"), self.table_combo)
        self.path_edit.action_button.clicked.connect(self._browse)
        self.path_edit.textChanged.connect(self._reset_tables)
        self.path_edit.editingFinished.connect(self._tables)
        self.source_combo.currentIndexChanged.connect(self._toggle)
        self.finish(tr("tasks.page.run"), self._run)
        self._loaded = None
        self.source_combo.setCurrentIndex(0 if self.preset_combo.count() else 1)
        self._parameters()
        self._toggle()

    def _parameters(self, *_args, values=None):
        if self.inputs is not None:
            self.form.removeRow(self.inputs)
            self.inputs = None
        self.preset_error = ""
        if self.preset_combo.currentData():
            try:
                preset = self.service.get_preset(self.preset_combo.currentData())
                if preset.parameters:
                    self.inputs = ParameterFields(preset, values or {}, theme=self.theme)
                    self.form.insertRow(2, self.inputs)
            except CdwError as exc:
                self.preset_error = exc.details or str(exc)
        self._toggle()

    def _toggle(self):
        file = self.source_combo.currentIndex() == 1
        self.form.setRowVisible(self.preset_combo, not file)
        if self.inputs is not None:
            self.form.setRowVisible(self.inputs, not file)
        self.form.setRowVisible(self.path_edit, file)
        self.form.setRowVisible(self.table_combo, file)
        self.feedback.setText("" if file else self.preset_error)

    def _browse(self):
        path, _ = CdwFileDialog.getOpenFileName(self, tr("dbfile.file"), self.path_edit.text(),
                                                 tr("ui.preset_dialog.file_filter"))
        if path:
            self.path_edit.setText(path)
            self._tables()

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
                        self.source["parameters"] = self.inputs.values()
                    except CdwError as exc:
                        self.feedback.setText(exc.details or str(exc))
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
