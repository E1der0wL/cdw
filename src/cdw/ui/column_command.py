"""Column tokens share the preset editor's quoting, clipboard and undo behavior."""
from qtpy.QtGui import QTextCursor

from cdw.domain.column_command import ColumnCommand, ColumnSlot
from cdw.i18n import tr
from cdw.ui.design.spec import DialogSize
from cdw.ui.preset_inputs import Chip, ColumnReference, TokenCommand
from cdw.ui.result_actions import ResultActionDialog
from cdw.ui.token_field import TokenField
from cdw.ui.widgets import CdwComboBox


class ColumnCommandEdit(TokenField):
    def __init__(self, columns, *, theme):
        super().__init__(theme=theme)
        self.columns = columns
        self.setObjectName("column_command")
        self.setPlaceholderText(tr("collection.preset.command_placeholder"))
        self.setAccessibleDescription(tr("command.need_column"))
        self.action_button.setAccessibleName(tr("command.insert"))
        self.action_button.setToolTip(tr("command.insert"))

    def load_command(self, command):
        self.clear()
        template = TokenCommand.compose((command.executable, *command.arguments), command.slots,
                                        lambda slot: Chip(ColumnReference(slot.column)))
        self._insert(template.parts)
        self.moveCursor(QTextCursor.Start)
        self.document().clearUndoRedoStacks()

    def value(self, picker):
        argv, parts = self.command().split()
        slots = tuple(ColumnSlot(index, offset, chip.label) for index, offset, chip in parts)
        command = ColumnCommand(argv[0], argv[1:], slots, **picker.column_options())
        # Without a preview, suggestions may contain only earlier calculated columns.
        known = {name.casefold() for name in self.columns} if all(self.columns.values()) else set()
        for name in command.columns:
            if known and name.casefold() not in known:
                raise ValueError(tr("command.missing").format(name=name))
        return command

    def add_parameter(self):
        self._choose(None)

    def edit_parameter(self, position):
        self._choose(position)

    def _choose(self, position):
        dialog = ResultActionDialog(tr("command.insert"), self, theme=self.theme, dialog_size=DialogSize.SMALL)
        combo = CdwComboBox(theme=self.theme)
        combo.setEditable(True)
        combo.setInsertPolicy(CdwComboBox.NoInsert)
        combo.addItems(list(self.columns))
        if position is not None:
            combo.setCurrentText(dict(self._objects())[position].label)
        dialog.form.addRow(tr("calc.field"), combo)
        dialog.finish(tr("plan.apply"), dialog.accept)
        try:
            if dialog.exec() and combo.currentText().strip():
                self.insert_column(combo.currentText(), position)
        finally:
            dialog.deleteLater()
            self.setFocus()

    def insert_column(self, column, position=None):
        cursor = self.textCursor()
        if position is not None:
            cursor.setPosition(position)
            cursor.setPosition(position + 1, QTextCursor.KeepAnchor)
            self.setTextCursor(cursor)
        before = self.document().characterAt(cursor.selectionStart() - 1) if cursor.selectionStart() else ""
        separate = position is None and not cursor.hasSelection() and before and not before.isspace()
        left = " " if separate and before not in "=/'\":" else ""
        self._insert((left, Chip(ColumnReference(column))))
