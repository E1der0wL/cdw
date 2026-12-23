"""Shared command and complete-environment editors used by presets and tasks."""

import os
from pathlib import Path
from types import MappingProxyType

from qtpy.QtWidgets import QAbstractItemView, QApplication, QTableWidgetItem

from cdw.ui.preset_inputs import format_command_line, split_command_line
from cdw.i18n import tr
from cdw.ui.design.icons import IconName
from cdw.ui.design.spec import LayoutRole, TextRole
from cdw.ui.widgets import (
    CdwButton, CdwHBoxLayout, CdwLabel,
    CdwLineEdit, CdwListTable, CdwVBoxLayout, CdwWidget,
)


class CommandFields:
    """The same single direct command and working directory on both editors."""

    def __init__(self, form, theme):
        self.command_edit = CdwLineEdit(theme=theme)
        self.command_edit.setObjectName("command_line")
        self.command_edit.setPlaceholderText(tr("collection.preset.command_placeholder"))
        self.command_edit.setAccessibleDescription(tr("collection.preset.command_help"))
        self.cwd_edit = CdwLineEdit(str(Path.cwd()), theme=theme)
        self.cwd_edit.setObjectName("command_directory")
        self.cwd_edit.setPlaceholderText(tr("collection.editor.cwd_placeholder"))
        form.addRow(tr("collection.preset.command_tab"), self.command_edit)
        form.addRow(tr("collection.preset.workspace"), self.cwd_edit)

    def load(self, command):
        line = format_command_line(command.argv)
        self.command_edit.setMaxLength(max(self.command_edit.maxLength(), len(line.encode("utf-16-le")) // 2))
        self.command_edit.setText(line)
        self.command_edit.setCursorPosition(0)
        self.cwd_edit.setText(command.working_directory or "")

    def argv(self):
        return split_command_line(self.command_edit.text())


class EnvironmentEditor(CdwWidget):
    NAME_COLUMN = 0
    VALUE_COLUMN = 1
    LAUNCH_ENVIRONMENT = "_cdw_launch_environment"

    @classmethod
    def set_launch_environment(cls, application, values):
        setattr(application, cls.LAUNCH_ENVIRONMENT, MappingProxyType(dict(values)))

    def __init__(self, parent=None, *, theme=None, reserve_cdw=False):
        super().__init__(parent, theme=theme)
        self.reserve_cdw = reserve_cdw
        layout = CdwVBoxLayout(self, role=LayoutRole.SUBSECTION, theme=self.theme)
        toolbar = CdwHBoxLayout(role=LayoutRole.ROW, theme=self.theme)
        heading = CdwLabel(tr("collection.preset.environment_tab"), role=TextRole.SECTION_HEADING, theme=self.theme)
        heading.setAccessibleDescription(tr("collection.preset.environment_hint"))
        toolbar.addWidget(heading, 1)
        self.capture_button = CdwButton(tr("common.refresh"), icon=IconName.REFRESH, theme=self.theme)
        self.capture_button.setAccessibleDescription(tr("collection.environment.help"))
        self.add_button = CdwButton(tr("common.add"), icon=IconName.ADD, theme=self.theme)
        self.remove_button = CdwButton(tr("common.delete"), icon=IconName.DELETE, theme=self.theme)
        for button in (self.capture_button, self.add_button, self.remove_button):
            toolbar.addWidget(button)
        layout.addLayout(toolbar)
        self.table = CdwListTable((tr("collection.environment.name"), tr("collection.environment.value")),
                                  multiple=True, theme=self.theme)
        self.table.setObjectName("environment_variables")
        self.table.setEditTriggers(QAbstractItemView.DoubleClicked | QAbstractItemView.EditKeyPressed | QAbstractItemView.AnyKeyPressed)
        layout.addWidget(self.table, 1)
        self.capture_button.clicked.connect(self.capture_current)
        self.add_button.clicked.connect(self.add_variable)
        self.remove_button.clicked.connect(self.remove_selected)
        self.capture_current()

    def load_environment(self, values):
        # Display names alphabetically without changing the child's environment order.
        if self.reserve_cdw:
            values = {k: v for k, v in values.items() if not k.upper().startswith("CDW_")}
        self._original_order = tuple(values)
        self.table.setRowCount(0)
        for name, value in sorted(values.items()):
            row = self.table.rowCount()
            self.table.insertRow(row)
            self.table.setItem(row, self.NAME_COLUMN, QTableWidgetItem(name))
            self.table.setItem(row, self.VALUE_COLUMN, QTableWidgetItem(value))
        self.table.fit_columns(fill_column=self.VALUE_COLUMN)

    def capture_current(self):
        self.load_environment(getattr(QApplication.instance(), self.LAUNCH_ENVIRONMENT, os.environ))

    def add_variable(self):
        row = self.table.rowCount()
        self.table.insertRow(row)
        for column in (self.NAME_COLUMN, self.VALUE_COLUMN):
            self.table.setItem(row, column, QTableWidgetItem(""))
        self.table.setCurrentCell(row, self.NAME_COLUMN)
        self.table.editItem(self.table.item(row, self.NAME_COLUMN))

    def remove_selected(self):
        rows = {index.row() for index in self.table.selectionModel().selectedRows()}
        for row in sorted(rows, reverse=True):
            self.table.removeRow(row)

    def environment(self):
        result = {}
        for row in range(self.table.rowCount()):
            name = self.table.item(row, self.NAME_COLUMN).text()
            value = self.table.item(row, self.VALUE_COLUMN).text()
            if self.reserve_cdw and name.upper().startswith("CDW_"):
                raise ValueError(tr("tasks.environment.reserved"))
            if not name or name in result:
                raise ValueError(tr("collection.environment.invalid"))
            result[name] = value
        ordered = {key: result[key] for key in self._original_order if key in result}
        ordered.update(result)
        return ordered
