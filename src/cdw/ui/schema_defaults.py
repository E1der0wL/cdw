"""Typed defaults for the schema grid. Literal input is never parsed as SQL."""
from qtpy.QtCore import Signal
from qtpy.QtWidgets import QSizePolicy

from cdw.domain.schema import AUTO_TYPES, TIME_TYPES, MAX_SEQUENCE, DefaultKind
from cdw.i18n import tr
from cdw.ui.design.icons import IconName
from cdw.ui.design.spec import ButtonVariant, DialogSize, LayoutRole
from cdw.ui.formatting import TEMPORAL_LABELS
from cdw.ui.result_actions import ResultActionDialog
from cdw.ui.temporal import TemporalEdit
from cdw.ui.widgets import CdwComboBox, CdwHBoxLayout, CdwIconButton, CdwLineEdit, CdwWidget


class SequenceDialog(ResultActionDialog):
    def __init__(self, parent, start, increment, *, locked):
        super().__init__(tr("schema.auto_options"), parent, theme=parent.theme, dialog_size=DialogSize.SMALL)
        self.start = CdwLineEdit(str(start), theme=self.theme)
        self.increment = CdwLineEdit(str(increment), theme=self.theme)
        self.form.addRow(tr("schema.start"), self.start)
        self.form.addRow(tr("schema.increment"), self.increment)
        for field in (self.start, self.increment):
            field.setMaxLength(len(str(MAX_SEQUENCE)))
            field.setReadOnly(locked)
        self.finish(tr("common.ok"), self._submit)

    def _submit(self):
        values = (self.start.text().strip(), self.increment.text().strip())
        if not all(v.isdecimal() and 1 <= int(v) <= MAX_SEQUENCE for v in values):
            self.feedback.setText(tr("schema.bad_sequence"))
            return
        self.values = tuple(map(int, values))
        self.accept()


class DefaultCell(CdwWidget):
    changed = Signal()

    def __init__(self, parent, dtype, column, *, locked, theme):
        super().__init__(parent, theme=theme)
        self.locked = locked
        self.allow_auto = True
        row = CdwHBoxLayout(self, role=LayoutRole.FLUSH, theme=theme)
        self.kind = CdwComboBox(self, theme=theme)
        self.kind.setMinimumContentsLength(0)
        self.kind.setAccessibleName(tr("schema.default"))
        for kind, label in ((DefaultKind.NONE, tr("schema.none")), (DefaultKind.FIXED, tr("schema.fixed")),
                            (DefaultKind.CURRENT_TIME, tr("schema.current_time")), (DefaultKind.AUTO, tr("schema.auto"))):
            self.kind.addItem(label, kind)
        self.value = TemporalEdit(parent=self, theme=theme)
        self.value.setAccessibleName(tr("schema.fixed"))
        self.value.setPlaceholderText(tr("schema.default"))
        self.options = CdwIconButton(tr("schema.auto_options"), self, icon=IconName.MORE,
                                     variant=ButtonVariant.TOOL, fill_cell=True, theme=theme)
        self.options.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Expanding)
        self.kind.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.value.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.options.clicked.connect(self._configure)
        row.addWidget(self.kind, 1)
        row.addWidget(self.value, 1)
        row.addWidget(self.options)
        self.sequence = (1, 1)
        if column:
            self.kind.setCurrentIndex(self.kind.findData(column.default_kind))
            self.value.setText(column.default_value)
            self.sequence = column.start, column.increment
        self.kind.setDisabled(locked)
        self.value.setReadOnly(locked)
        self.kind.currentIndexChanged.connect(self._sync)
        dtype.currentTextChanged.connect(self._types)
        self._types(dtype.currentText())
        self._sync()

    def _types(self, text):
        dtype = text.strip().upper()
        self.value.set_dtype(dtype)
        current = self.kind.model().item(self.kind.findData(DefaultKind.CURRENT_TIME))
        current.setEnabled(dtype in TIME_TYPES)
        label = TEMPORAL_LABELS.get(self.value.kind)
        current.setText(tr("schema.current_value").format(label=label) if label else tr("schema.current_time"))
        self._integer = dtype in AUTO_TYPES
        self.set_unique(getattr(self, "_unique", False))

    def set_unique(self, unique):
        self._unique = unique
        self.kind.model().item(self.kind.findData(DefaultKind.AUTO)).setEnabled(self.allow_auto and self._integer and not unique)

    def _sync(self):
        self.value.setVisible(self.kind.currentData() == DefaultKind.FIXED)
        self.options.setVisible(self.kind.currentData() == DefaultKind.AUTO)
        self.changed.emit()

    def _configure(self):
        dialog = SequenceDialog(self, *self.sequence, locked=self.locked)
        if dialog.exec():
            self.sequence = dialog.values
            self.changed.emit()
        dialog.deleteLater()

    def values(self):
        kind = DefaultKind(self.kind.currentData())
        start, increment = self.sequence if kind == DefaultKind.AUTO else (1, 1)
        return dict(default_kind=kind, default_value=self.value.text() if kind == DefaultKind.FIXED else "",
                    start=start, increment=increment)
