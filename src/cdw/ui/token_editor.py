"""Explicit preset arguments on the shared command field."""
from qtpy.QtGui import QTextCursor

from cdw.ui.parameters import ParameterEdit
from cdw.ui.preset_inputs import Chip, TokenCommand
from cdw.ui.token_field import TokenField


class CommandTokenEdit(TokenField):
    def load(self, preset):
        self.clear()
        self._insert(TokenCommand.load(preset).parts)
        self.moveCursor(QTextCursor.Start)
        self.document().clearUndoRedoStacks()

    def add_parameter(self):
        names = {chip.parameter.name for _, chip in self._objects()}
        dialog = ParameterEdit(None, self, existing=names)
        if dialog.exec():
            chip = Chip(dialog.parameter, dialog.option.text())
            cursor = self.textCursor()
            start, end = cursor.selectionStart(), cursor.selectionEnd()
            before = self.document().characterAt(start - 1) if start else ""
            after = self.document().characterAt(end)
            # Preserve placement inside options such as --key= and quoted strings.
            separate = chip.option or (not cursor.hasSelection() and after.isspace() and
                                       (before.isalnum() or before in ("\ufffc", "'", '"')))
            left = " " if before and not before.isspace() and separate else ""
            right = " " if after and not after.isspace() and (chip.option or after == "\ufffc") else ""
            self._insert((left, chip, right))
        dialog.deleteLater()
        self.setFocus()

    def edit_parameter(self, position):
        objects = dict(self._objects())
        chip = objects[position]
        spec = chip.parameter
        names = {c.parameter.name for c in objects.values()}
        dialog = ParameterEdit(spec, self, option=chip.option, existing=names - {spec.name})
        if dialog.exec():
            cursor = self.textCursor()
            cursor.beginEditBlock()
            for pos, old in objects.items():
                if spec.id != old.parameter.id:
                    continue
                option = dialog.option.text() if pos == position else old.option
                cursor.setPosition(pos)
                cursor.setPosition(pos + 1, QTextCursor.KeepAnchor)
                cursor.setCharFormat(self._format(Chip(dialog.parameter, option)))
            cursor.endEditBlock()
            cursor.setPosition(position + 1)
            self.setTextCursor(cursor)
        dialog.deleteLater()
        self.setFocus()
