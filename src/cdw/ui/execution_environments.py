"""Shared environment selection and registration. Only settings edits shared definitions."""
from uuid import uuid4

from qtpy.QtCore import QSignalBlocker
from qtpy.QtWidgets import QSizePolicy

from cdw.domain.contracts import CdwError
from cdw.domain.environments import DEFAULT_ENVIRONMENT, EnvironmentChanges, ExecutionProfile
from cdw.i18n import tr
from cdw.ui.command_editor import EnvironmentEditor
from cdw.ui.design.icons import IconName
from cdw.ui.design.spec import DialogSize, LayoutRole
from cdw.ui.result_actions import ResultActionDialog
from cdw.ui.widgets import (
    CdwComboBox, CdwFieldButton, CdwHBoxLayout, CdwLabel, CdwLineEdit, CdwMessageBox, CdwPathEdit, CdwWidget,
)


class EnvironmentDialog(ResultActionDialog):
    def __init__(self, parent, changes, *, repository=None, profile=None, inherited=None):
        title = tr("execution.new") if repository and not profile else tr("execution.edit")
        super().__init__(title, parent, theme=parent.theme, dialog_size=DialogSize.LARGE, compact_form=True,
                         first_section=tr("execution.title"))
        self.repository, self.profile = repository, profile
        self.changes = changes
        if repository:
            self.name = CdwLineEdit(profile.name if profile else "", theme=self.theme)
            self.form.addRow(tr("common.name"), self.name)
        self.directory = CdwPathEdit(changes.directory or "", kind="directory",
                                     caption=tr("collection.preset.workspace"), theme=self.theme)
        self.directory.setPlaceholderText(tr("collection.editor.cwd_placeholder"))
        self.form.addRow(tr("collection.preset.workspace"), self.directory)
        self.editor = EnvironmentEditor(theme=self.theme)
        self.base = dict(repository.launch if repository else self.editor.launch_values())
        if inherited is not None:
            directory, self.base = inherited
            if directory:
                self.directory.setPlaceholderText(directory)
        self.initial_values = changes.apply(self.base)
        self.editor.load_environment(self.initial_values)
        self.content.addWidget(self.editor, 1)
        self.finish(tr("plan.apply") if not repository or profile else tr("ui.preset_dialog.labels.save"), self._save)

    def _save(self):
        try:
            values = self.editor.environment()
            directory = self.directory.text().strip() or None
            if values == self.initial_values:
                changes = EnvironmentChanges(directory, self.changes.variables, self.changes.removed)
            else:
                changes = EnvironmentChanges.difference(directory, values, self.base)
            if self.repository:
                if self.name.text().strip() in (tr("execution.base"), tr("execution.custom")):
                    raise ValueError(tr("execution.duplicate"))
                identifier = self.profile.id if self.profile else str(uuid4())
                profile = ExecutionProfile(identifier, self.name.text(), changes)
                self.repository.save(profile, previous=self.profile)
                self.profile = profile
            self.changes = changes
        except (ValueError, CdwError) as exc:
            self.feedback.setText(getattr(exc, "details", "") or str(exc))
            self.feedback.show()
            return
        self.accept()


class ProfileSettings(CdwWidget):
    def __init__(self, repository, *, theme):
        super().__init__(theme=theme)
        self.repository = repository
        layout = CdwHBoxLayout(self, role=LayoutRole.ROW, theme=theme)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.combo = CdwComboBox(theme=theme)
        self.combo.setObjectName("execution_profiles")
        self.combo.setPlaceholderText(tr("execution.new"))
        layout.addWidget(self.combo, 1)
        self.add = CdwFieldButton(tr("execution.new"), icon=IconName.ADD, theme=theme)
        self.edit = CdwFieldButton(tr("execution.edit"), icon=IconName.EDIT, theme=theme)
        self.remove = CdwFieldButton(tr("common.delete"), icon=IconName.DELETE, theme=theme)
        for button in (self.add, self.edit, self.remove):
            layout.addWidget(button)
        self.add.clicked.connect(lambda: self._open(None))
        self.edit.clicked.connect(lambda: self._open(self.combo.currentData()))
        self.remove.clicked.connect(self._delete)
        self.refresh()

    def refresh(self, selected=None):
        self.combo.clear()
        for profile in self.repository.list():
            self.combo.addItem(profile.name, profile)
            if profile.id == selected:
                self.combo.setCurrentIndex(self.combo.count() - 1)
        if self.combo.count() and self.combo.currentIndex() < 0:
            self.combo.setCurrentIndex(0)
        for control in (self.combo, self.edit, self.remove):
            control.setEnabled(self.combo.count() > 0)

    def _open(self, profile):
        dialog = EnvironmentDialog(self, profile.changes if profile else EnvironmentChanges(),
                                   repository=self.repository, profile=profile)
        try:
            if dialog.exec():
                self.refresh(dialog.profile.id)
        finally:
            dialog.deleteLater()

    def _delete(self):
        profile = self.combo.currentData()
        if not profile or CdwMessageBox.question(self, CdwMessageBox.Action.DELETE_ENVIRONMENT,
                                                tr("execution.delete").format(name=profile.name)) != CdwMessageBox.Yes:
            return
        try:
            self.repository.delete(profile)
        except CdwError as exc:
            CdwMessageBox.warning(self, tr("execution.title"), exc.details or str(exc))
        self.refresh()


class EnvironmentPicker(CdwWidget):
    """Inline overrides on full editors, a single optional dialog on command columns."""
    def __init__(self, repository, *, theme, inline=None):
        super().__init__(theme=theme)
        self.inline = inline
        self.inherit = None
        self.repository = repository
        self.changes = EnvironmentChanges()
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.combo = CdwComboBox(theme=theme)
        self.combo.setObjectName("execution_environment")
        layout = CdwHBoxLayout(self, role=LayoutRole.ROW, theme=theme)
        layout.addWidget(self.combo, 1)
        if inline is None:
            self.edit = CdwFieldButton(tr("execution.edit"), icon=IconName.SETTINGS, theme=theme)
            layout.addWidget(self.edit)
            self.edit.clicked.connect(self._custom)
            self.combo.activated.connect(self._activated)
        self.combo.currentIndexChanged.connect(self._sync)
        self.refresh()

    def refresh(self):
        profiles = self.repository.list() if self.repository else ()
        identifier = self.combo.currentData()
        with QSignalBlocker(self.combo):
            self.combo.clear()
            self.combo.addItem(tr("execution.base"), DEFAULT_ENVIRONMENT)
            for profile in profiles:
                self.combo.addItem(profile.name, profile.id)
            if self.inline is None:
                self.combo.addItem(tr("execution.custom"), "")
            self.select(DEFAULT_ENVIRONMENT if identifier is None else identifier)

    def showEvent(self, event):
        # The editor can stay open while another page registers or renames a profile.
        super().showEvent(event)
        if self.repository:
            self.refresh()

    @classmethod
    def attach(cls, repository, form, layout, directory, editor):
        layout.addWidget(editor, 1)
        spacer = layout.count()
        layout.addStretch()
        field = cls(repository, theme=editor.theme, inline=(form, directory, editor, layout, spacer))
        form.insertRow(1, CdwLabel(tr("execution.title"), theme=editor.theme), field)
        return field

    def _activated(self, index):
        if not self.combo.itemData(index) and self.changes == EnvironmentChanges():
            self._custom()

    def _custom(self):
        try:
            inherited = self.inherit() if self.inherit else None
        except (ValueError, CdwError) as exc:
            CdwMessageBox.warning(self, tr("execution.title"), getattr(exc, "details", "") or str(exc))
            return
        dialog = EnvironmentDialog(self, self.changes, inherited=inherited)
        try:
            if dialog.exec():
                self.changes = dialog.changes
                self.combo.setCurrentIndex(self.combo.findData(""))
            elif self.changes == EnvironmentChanges():
                self.combo.setCurrentIndex(0)
        finally:
            dialog.deleteLater()

    def _sync(self):
        direct = self.combo.currentData() in ("", DEFAULT_ENVIRONMENT)
        if self.inline:
            form, directory, editor, layout, spacer = self.inline
            layout.setStretch(spacer, 0 if direct else 1)
            form.setRowVisible(directory, direct)
            editor.setVisible(direct)
        else:
            self.edit.setVisible(direct)

    def select(self, identifier):
        index = self.combo.findData(identifier)
        if index < 0:
            self.combo.addItem(tr("execution.missing") if identifier else tr("execution.custom"), identifier)
            index = self.combo.count() - 1
        self.combo.setCurrentIndex(index)
        self._sync()

    def load(self, definition):
        self.select(definition.environment_id)
        if definition.environment_id not in ("", DEFAULT_ENVIRONMENT):
            return
        _, directory, editor, *_ = self.inline
        directory.setText(definition.working_directory or "")
        values = definition.environment
        if definition.environment_id:
            changes = EnvironmentChanges(None, tuple(values.items()), definition.removed_variables)
            values = changes.apply(editor.launch_values())
        editor.load_environment(values)

    def options(self):
        identifier = self.combo.currentData()
        if identifier not in ("", DEFAULT_ENVIRONMENT):
            return dict(environment_id=identifier, working_directory=None, environment={})
        _, directory, editor, *_ = self.inline
        cwd = directory.text().strip() or None
        values = editor.environment()
        if not identifier:
            return dict(environment_id="", working_directory=cwd, environment=values)
        changes = EnvironmentChanges.difference(cwd, values, editor.launch_values())
        return dict(environment_id=identifier, working_directory=cwd, environment=dict(changes.variables),
                    removed_variables=changes.removed)

    def effective_environment(self):
        identifier = self.combo.currentData()
        if identifier not in ("", DEFAULT_ENVIRONMENT):
            return self.repository.resolve(identifier)
        _, directory, editor, *_ = self.inline
        return directory.text().strip() or None, editor.environment()

    def column_options(self):
        identifier = self.combo.currentData()
        if identifier == DEFAULT_ENVIRONMENT:
            return {}
        if not identifier:
            return {"changes": self.changes}
        return {"environment_id": identifier}
