"""DuckDB destination fields and input choice for a one-off table task."""

from pathlib import Path

from cdw.domain.contracts import CdwError, TABLE_NAME_PATTERN, WriteMode
from cdw.i18n import tr
from cdw.ui.design.icons import IconName
from cdw.ui.result_actions import ResultActionDialog, suggested_name
from cdw.ui.widgets import CdwActionLineEdit, CdwComboBox, CdwFileDialog, CdwLineEdit, CdwMessageBox


class DatabaseDestination:
    def __init__(self, form, parent, default="", *, table=None):
        self.form = form
        self.parent = parent
        self.path_edit = CdwActionLineEdit(str(default), action_text=tr("common.choose"),
                                          action_icon=IconName.FOLDER, theme=parent.theme)
        self.path_edit.action_button.clicked.connect(self._browse)
        self.mode_combo = CdwComboBox(theme=parent.theme)
        self.mode_combo.addItem(tr("ui.preset_dialog.write_labels"), WriteMode.REPLACE)
        self.mode_combo.addItem(tr("ui.preset_dialog.write_labels_2"), WriteMode.APPEND)
        form.addRow(tr("dbfile.file"), self.path_edit)
        if table is not None:
            self.table_edit = CdwLineEdit(table, theme=parent.theme)
            form.addRow(tr("ui.preset_dialog.labels.table"), self.table_edit)
        form.addRow(tr("ui.preset_dialog.labels.write"), self.mode_combo)

    def show_fields(self, visible):
        for widget in (self.path_edit, self.mode_combo):
            self.form.setRowVisible(widget, visible)

    def _browse(self):
        path, _ = CdwFileDialog.getSaveFileName(self.parent, tr("dbfile.save"), self.path_edit.text(),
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
        return str(path), WriteMode(self.mode_combo.currentData())


class SaveDatabaseDialog(ResultActionDialog):
    def __init__(self, title, directory, parent=None, *, theme=None):
        super().__init__(tr("dbfile.save"), parent, theme=theme)
        name = title if TABLE_NAME_PATTERN.fullmatch(title) else suggested_name(title)
        self.destination = DatabaseDestination(self.form, self, Path(directory) / (name + ".duckdb"), table=name)
        self.finish(tr("dbfile.save"), self._save)

    def _save(self):
        try:
            self.path, self.mode = self.destination.values()
            self.name = self.destination.table_edit.text().strip()
            if not TABLE_NAME_PATTERN.fullmatch(self.name):
                raise ValueError(tr("dbfile.invalid"))
            if self.mode == WriteMode.REPLACE and Path(self.path).exists():
                prompt = tr("dbfile.confirm").format(path=self.path, name=self.name)
                if CdwMessageBox.question(self, tr("dbfile.save"), prompt) != CdwMessageBox.Yes:
                    return
        except (ValueError, RuntimeError, OSError) as exc:
            self.feedback.setText(str(exc))
            return
        self.accept()


class TaskSourceDialog(ResultActionDialog):
    def __init__(self, service, parent=None, *, theme=None):
        super().__init__(tr("dbfile.input_title"), parent, theme=theme)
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
        self.form.addRow(tr("dbfile.file"), self.path_edit)
        self.form.addRow(tr("ui.preset_dialog.labels.table"), self.table_combo)
        self.path_edit.action_button.clicked.connect(self._browse)
        self.path_edit.textChanged.connect(self._reset_tables)
        self.path_edit.editingFinished.connect(self._tables)
        self.source_combo.currentIndexChanged.connect(self._toggle)
        self.finish(tr("tasks.page.run"), self._run)
        self._loaded = None
        self.source_combo.setCurrentIndex(0 if self.preset_combo.count() else 1)
        self._toggle()

    def _toggle(self):
        file = self.source_combo.currentIndex() == 1
        self.form.setRowVisible(self.preset_combo, not file)
        self.form.setRowVisible(self.path_edit, file)
        self.form.setRowVisible(self.table_combo, file)
        self.feedback.clear()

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
                self.source = {"preset_id": self.preset_combo.currentData()}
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
