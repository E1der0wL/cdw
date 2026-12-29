"""Enter one literal column name per row, with optional source column selection."""

from qtpy.QtCore import Qt, Signal

from cdw.domain.contracts import DuplicatePolicy
from cdw.i18n import tr
from cdw.ui.design.icons import IconName
from cdw.ui.row_editor import RowDeleteButton, RowEditor
from cdw.ui.widgets import (
    CdwActionLineEdit, CdwComboBox, CdwHBoxLayout, CdwMenu, CdwWidget,
)


class _ColumnEdit(CdwActionLineEdit):
    def keyPressEvent(self, event):
        if event.key() in (Qt.Key_Return, Qt.Key_Enter):
            self.returnPressed.emit()
            return
        super().keyPressEvent(event)


class _ColumnRow(CdwWidget):
    def __init__(self, editor, name):
        super().__init__(editor, theme=editor.theme)
        layout = CdwHBoxLayout(self, theme=self.theme)
        self.field = _ColumnEdit(name, action_text=tr("common.choose"), action_icon=IconName.TABLE, theme=self.theme)
        self.field.setPlaceholderText(tr("keys.hint"))
        self.field.setAccessibleName(tr("keys.columns"))
        self.field.action_button.clicked.connect(lambda: editor.choose(self.field))
        self.field.action_button.setEnabled(bool(editor.columns))
        self.field.returnPressed.connect(editor.add)
        self.field.textChanged.connect(editor.refresh)
        layout.addWidget(self.field, 1)
        self.remove_button = RowDeleteButton(theme=self.theme)
        self.remove_button.clicked.connect(lambda: editor.remove(self))
        layout.addWidget(self.remove_button)


class UniqueColumns(RowEditor):
    changed = Signal()

    def __init__(self, names=(), *, theme):
        super().__init__(theme=theme)
        self.columns = ()
        self.rows = []
        self.add_button.clicked.connect(self.add)
        for name in names or ("",):
            self._append(name)
        self.refresh()

    def _append(self, name):
        row = _ColumnRow(self, name)
        self.rows.append(row)
        self.entries.addWidget(row)
        return row

    def values(self):
        return tuple(row.field.text() for row in self.rows if row.field.text().strip())

    def refresh(self):
        self.add_button.setEnabled(len(self.values()) == len(self.rows))
        for row in self.rows:
            row.remove_button.setEnabled(len(self.rows) > 1 or bool(row.field.text()))
        self.changed.emit()

    def add(self):
        row = next((row for row in self.rows if not row.field.text().strip()), None)
        if row is None:
            row = self._append("")
            self.refresh()
            self.reveal_add_button()
        row.field.setFocus()

    def remove(self, row):
        if len(self.rows) == 1:
            row.field.clear()
            row.field.setFocus()
            return
        self.rows.remove(row)
        self.entries.removeWidget(row)
        row.hide()
        row.deleteLater()
        self.refresh()

    def set_columns(self, columns):
        self.columns = tuple(columns)
        for row in self.rows:
            row.field.action_button.setEnabled(bool(self.columns))

    def choose(self, field):
        used = {row.field.text().casefold() for row in self.rows if row.field is not field}
        menu = CdwMenu(self, theme=self.theme)
        for column in self.columns:
            action = menu.addAction(column.replace("&", "&&"))
            action.setData(column)
            action.setEnabled(column.casefold() not in used)
        chosen = menu.exec(field.mapToGlobal(field.rect().bottomLeft()))
        if chosen:
            field.setText(chosen.data())
        menu.deleteLater()


def duplicate_policy_combo(theme, selected=DuplicatePolicy.ERROR):
    combo = CdwComboBox(theme=theme)
    for value, label in ((DuplicatePolicy.ERROR, tr("keys.error")),
                         (DuplicatePolicy.IGNORE, tr("keys.ignore")),
                         (DuplicatePolicy.UPDATE, tr("keys.update"))):
        combo.addItem(label, value)
    combo.setCurrentIndex(combo.findData(selected))
    return combo
