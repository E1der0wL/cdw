"""Enter one literal column name per row, with optional source column selection."""

from qtpy.QtCore import Qt, Signal

from cdw.domain.contracts import DuplicatePolicy, KeyMatch, KeyPolicy, WriteMode
from cdw.i18n import tr
from cdw.ui.design.icons import IconName
from cdw.ui.design.spec import LayoutRole
from cdw.ui.widgets import (
    CdwActionLineEdit, CdwComboBox, CdwHBoxLayout, CdwIconButton, CdwMenu, CdwVBoxLayout, CdwWidget,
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
        self.remove_button = CdwIconButton(icon=IconName.DELETE, theme=self.theme)
        self.remove_button.setToolTip(tr("common.delete"))
        self.remove_button.setAccessibleName(tr("common.delete"))
        self.remove_button.clicked.connect(lambda: editor.remove(self))
        layout.addWidget(self.remove_button)


class UniqueColumns(CdwWidget):
    changed = Signal()

    def __init__(self, names=(), *, theme):
        super().__init__(theme=theme)
        self.columns = ()
        self.rows = []
        layout = CdwHBoxLayout(self, theme=self.theme)
        layout.setAlignment(Qt.AlignTop)
        self.entries = CdwVBoxLayout(role=LayoutRole.ROW, theme=self.theme)
        layout.addLayout(self.entries, 1)
        self.add_button = CdwIconButton(icon=IconName.ADD, theme=self.theme)
        self.add_button.setToolTip(tr("common.add"))
        self.add_button.setAccessibleName(tr("common.add"))
        self.add_button.clicked.connect(self.add)
        layout.addWidget(self.add_button, 0, Qt.AlignTop)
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


class WriteFields:
    """File write settings shared by manual archives and schedules."""

    def __init__(self, form, theme, policy=KeyPolicy()):
        self.form = form
        self.visible = True
        self.mode_combo = CdwComboBox(theme=theme)
        self.mode_combo.addItem(tr("ui.preset_dialog.write_labels"), WriteMode.REPLACE)
        self.mode_combo.addItem(tr("ui.preset_dialog.write_labels_2"), WriteMode.APPEND)
        self.key_editor = UniqueColumns(policy.unique_columns, theme=theme)
        self.match_combo = CdwComboBox(theme=theme)
        self.match_combo.addItem(tr("keys.all"), KeyMatch.ALL)
        self.match_combo.addItem(tr("keys.any"), KeyMatch.ANY)
        self.match_combo.setCurrentIndex(self.match_combo.findData(policy.key_match))
        self.conflict_combo = CdwComboBox(theme=theme)
        for value, label in ((DuplicatePolicy.ERROR, tr("keys.error")),
                             (DuplicatePolicy.IGNORE, tr("keys.ignore")),
                             (DuplicatePolicy.UPDATE, tr("keys.update"))):
            self.conflict_combo.addItem(label, value)
        self.conflict_combo.setCurrentIndex(self.conflict_combo.findData(policy.duplicate_policy))
        form.addRow(tr("ui.preset_dialog.labels.write"), self.mode_combo)
        form.addRow(tr("keys.columns"), self.key_editor)
        form.addRow(tr("keys.match"), self.match_combo)
        form.addRow(tr("keys.conflict"), self.conflict_combo)
        self.key_editor.changed.connect(self._refresh)
        self._refresh()

    def show_fields(self, visible):
        self.visible = visible
        self.form.setRowVisible(self.mode_combo, visible)
        self.form.setRowVisible(self.key_editor, visible)
        self._refresh()

    def _refresh(self):
        count = len(self.key_editor.values())
        self.form.setRowVisible(self.match_combo, self.visible and count > 1)
        self.form.setRowVisible(self.conflict_combo, self.visible and count > 0)

    def policy(self):
        keys = self.key_editor.values()
        match = KeyMatch(self.match_combo.currentData()) if len(keys) > 1 else KeyMatch.ALL
        conflict = DuplicatePolicy(self.conflict_combo.currentData()) if keys else DuplicatePolicy.ERROR
        return KeyPolicy(keys, match, conflict)
