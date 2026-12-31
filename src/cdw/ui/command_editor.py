"""Shared command and complete-environment editors used by presets and tasks."""

import os
from pathlib import Path
from types import MappingProxyType

from qtpy.QtCore import Qt
from qtpy.QtGui import QKeySequence, QShortcut
from qtpy.QtWidgets import QApplication

from cdw.ui.context_menu import Command, bind_rows, selection_commands
from cdw.ui.preset_inputs import format_command_line, split_command_line
from cdw.i18n import tr
from cdw.ui.design.icons import IconName
from cdw.ui.design.spec import ButtonVariant, LayoutRole
from cdw.ui.environment_find import EnvironmentFindBar
from cdw.ui.environment_table import EnvironmentTable
from cdw.ui.row_editor import RowActions
from cdw.ui.widgets import CdwIconButton, CdwLineEdit, CdwPathEdit, CdwVBoxLayout, CdwWidget
from cdw.ui.workspace_toolbar import SearchToolbar


class CommandFields:
    """The same single direct command and working directory on both editors."""

    def __init__(self, form, theme, *, editor=None):
        self.command_edit = editor if editor is not None else CdwLineEdit(theme=theme)
        self.command_edit.setObjectName("command_line")
        self.command_edit.setPlaceholderText(tr("collection.preset.command_placeholder"))
        if editor is None:
            self.command_edit.setAccessibleDescription(tr("collection.preset.command_help"))
        self.cwd_edit = CdwPathEdit(str(Path.cwd()), kind="directory", caption=tr("collection.preset.workspace"),
                                    theme=theme)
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
    NAME_COLUMN = EnvironmentTable.NAME_COLUMN
    VALUE_COLUMN = EnvironmentTable.VALUE_COLUMN
    LAUNCH_ENVIRONMENT = "_cdw_launch_environment"

    @classmethod
    def set_launch_environment(cls, application, values):
        setattr(application, cls.LAUNCH_ENVIRONMENT, MappingProxyType(dict(values)))

    def __init__(self, parent=None, *, theme=None, reserve_cdw=False, base=None):
        super().__init__(parent, theme=theme)
        self.reserve_cdw = reserve_cdw
        self._base = base
        layout = CdwVBoxLayout(self, role=LayoutRole.FLUSH, theme=self.theme)
        content = CdwVBoxLayout(role=LayoutRole.FLUSH, theme=self.theme)
        layout.addLayout(content, 1)
        self.toolbar = SearchToolbar(tr("collection.preset.environment_tab"), theme=self.theme)
        self.toolbar.heading.setAccessibleDescription(tr("collection.preset.environment_hint"))
        style = dict(variant=ButtonVariant.TOOL, theme=self.theme)
        self.capture_button = CdwIconButton(tr("common.refresh"), icon=IconName.REFRESH, **style)
        self.capture_button.setAccessibleDescription(tr("collection.environment.help"))
        self.toolbar.row.addWidget(self.capture_button)
        self.table = EnvironmentTable(theme=self.theme)
        self.row_actions = RowActions(self.toolbar.row, theme=self.theme, add=self.add_variable,
                                      remove=self.remove_selected, move=self.table.move_selected, batch=True)
        self.add_button = self.row_actions.add
        self.remove_button = self.row_actions.remove
        self.undo_button = CdwIconButton(tr("data.undo"), icon=IconName.UNDO, **style)
        self.redo_button = CdwIconButton(tr("data.redo"), icon=IconName.REDO, **style)
        self.toolbar.add_divider()
        self.toolbar.row.addWidget(self.undo_button)
        self.toolbar.row.addWidget(self.redo_button)
        self.find_button = CdwIconButton(tr("sheet.find"), icon=IconName.SEARCH, **style)
        self.find_button.setCheckable(True)
        self.toolbar.row.addStretch()
        content.addWidget(self.toolbar)
        content.addWidget(self.table, 1)
        self.find_bar = EnvironmentFindBar(self.table, self.find_button, theme=self.theme)
        self.toolbar.set_find_bar(self.find_bar)
        find = QShortcut(QKeySequence.Find, self)
        find.activated.connect(self.find_bar.open_find)
        replace = QShortcut(QKeySequence("Ctrl+H"), self)
        replace.activated.connect(lambda: self.find_bar.open_find(replace=True))
        self.capture_button.clicked.connect(self.capture_current)
        self.undo_button.clicked.connect(self.table.history.undo)
        self.redo_button.clicked.connect(self.table.history.redo)
        bind_rows(self.table, self._row_menu)
        self.table.history.indexChanged.connect(self._update_actions)
        self.table.selectionModel().selectionChanged.connect(self._update_actions)
        self.table.itemDelegate().modified.connect(self._editing)
        self.table.itemDelegate().closeEditor.connect(self._update_actions)
        for keys, button in (("Ctrl+Z", self.undo_button), ("Ctrl+Y", self.redo_button),
                             ("Ctrl+Shift+Z", self.redo_button)):
            shortcut = QShortcut(QKeySequence(keys), self)
            shortcut.setContext(Qt.WidgetWithChildrenShortcut)
            shortcut.activated.connect(button.click)
        self.load_environment(self._launch_values())

    def _row_menu(self, row):
        items = [self.add_button, self.capture_button, None, self.undo_button, self.redo_button]
        if row < 0:
            return items
        find = Command(tr("sheet.find"), IconName.SEARCH, self.find_bar.open_find)
        return [*selection_commands(self.table), find, None, *items, self.row_actions.up, self.row_actions.down,
                None, self.remove_button]

    def _editing(self):
        self.undo_button.setEnabled(True)
        self.redo_button.setEnabled(False)

    def _update_actions(self):
        rows = self.table.selected_rows()
        self.row_actions.sync_batch(rows, self.table.rowCount())
        self.undo_button.setEnabled(self.table.history.canUndo())
        self.redo_button.setEnabled(self.table.history.canRedo())

    def launch_values(self):
        values = self._launch_values()
        return {k: v for k, v in values.items() if not self.reserve_cdw or not k.upper().startswith("CDW_")}

    def _launch_values(self):
        if self._base is not None:
            return self._base
        return getattr(QApplication.instance(), self.LAUNCH_ENVIRONMENT, os.environ)

    def load_environment(self, values, *, refresh=False):
        if self.reserve_cdw:
            values = {k: v for k, v in values.items() if not k.upper().startswith("CDW_")}
        self.table.load(values, refresh=refresh)
        if not refresh:
            self.find_bar.refresh()
        self._update_actions()

    def capture_current(self):
        self.load_environment(self._launch_values(), refresh=True)

    def add_variable(self):
        if not self.find_bar.isHidden():
            self.find_bar.close_find()
        self.table.add_variable()

    def remove_selected(self):
        self.table.remove_selected()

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
        ordered = {key: result[key] for key in self.table.original_order if key in result}
        ordered.update(result)
        return ordered
