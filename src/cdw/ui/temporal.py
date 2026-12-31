"""ISO date/time input with an optional trailing picker."""

from datetime import date, datetime, time

from qtpy.QtCore import QDate, QLocale, QPoint, Qt
from qtpy.QtGui import QTextCharFormat
from qtpy.QtWidgets import QCalendarWidget, QToolButton

from cdw.domain.calculations import operation_kind
from cdw.domain.temporal import TEMPORAL
from cdw.i18n import tr
from cdw.ui.formatting import TEMPORAL_LABELS
from cdw.ui.design.icons import IconName
from cdw.ui.design.spec import ButtonVariant, LayoutRole
from cdw.ui.widgets import CdwActionLineEdit, CdwButton, CdwComboBox, CdwHBoxLayout, CdwPopup, CdwVBoxLayout


PICKERS = {key: (parser, IconName.CLOCK if parser is time else IconName.SCHEDULE, TEMPORAL_LABELS[key])
           for key, parser in TEMPORAL.items()}


def configure_picker(field, kind):
    button = field.action_button
    button.setVisible(kind in PICKERS and not field.isReadOnly())
    if kind in PICKERS:
        _, icon, label = PICKERS[kind]
        button.set_icon(icon)
        button.setAccessibleName(label)
        button.setToolTip(label)
        button.setFocusPolicy(Qt.NoFocus)
    field._layout_action()


class TemporalEdit(CdwActionLineEdit):
    def __init__(self, text="", parent=None, *, kind=None, theme=None):
        super().__init__(text, parent, action_text=tr("common.choose"), action_icon=IconName.SCHEDULE, theme=theme)
        self.set_kind(kind)
        self.action_button.clicked.connect(self._open)

    def set_dtype(self, dtype):
        self.set_kind(operation_kind(dtype))

    def bind_column(self, column, schema, *, element=False):
        def update():
            dtype = schema.get(column.currentData(), "")
            self.set_dtype(dtype.removesuffix("[]") if element else dtype)

        column.currentIndexChanged.connect(update)
        update()

    def set_kind(self, kind):
        self.kind = kind
        configure_picker(self, kind)

    def _open(self):
        if self.kind in PICKERS and not self.isReadOnly():
            TemporalPicker(self, self.kind).open_at_field()


class TemporalPicker(CdwPopup):
    def __init__(self, field, kind):
        super().__init__(field, theme=field.theme)
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.field = field
        parser, _, label = PICKERS[kind]
        self.setWindowTitle(label)
        try:
            self.initial = parser.fromisoformat(field.text().strip())
        except ValueError:
            self.initial = datetime.combine(date.today(), time.min)
        layout = CdwVBoxLayout(self, role=LayoutRole.DIALOG, theme=self.theme)
        self.calendar = None
        if kind != "time":
            self.calendar = QCalendarWidget(self)
            self.calendar.setLocale(QLocale(QLocale.Korean))
            self.calendar.setVerticalHeaderFormat(QCalendarWidget.NoVerticalHeader)
            for day in (Qt.Saturday, Qt.Sunday):
                self.calendar.setWeekdayTextFormat(day, QTextCharFormat())
            for name, angle in (("qt_calendar_prevmonth", 90), ("qt_calendar_nextmonth", -90)):
                button = self.calendar.findChild(QToolButton, name)
                if button:
                    button.setIcon(self.theme.icons.icon(IconName.CHEVRON_DOWN, self.theme.current.colors["text"],
                                                         rotation=angle))
            self.calendar.setDateRange(QDate(1, 1, 1), QDate(9999, 12, 31))
            self.calendar.setSelectedDate(QDate(self.initial.year, self.initial.month, self.initial.day))
            self.calendar.activated.connect(self._apply)
            layout.addWidget(self.calendar)
        self.clock = []
        if kind != "date":
            row = CdwHBoxLayout(theme=self.theme)
            for title, maximum, number in ((tr("calc.hour"), 24, self.initial.hour),
                                           (tr("calc.minute"), 60, self.initial.minute),
                                           (tr("calc.second"), 60, self.initial.second)):
                box = CdwComboBox(theme=self.theme)
                box.setAccessibleName(title)
                box.setMinimumContentsLength(3)
                box.addItems([f"{i:02d}{title}" for i in range(maximum)])
                box.setCurrentIndex(number)
                row.addWidget(box, 1)
                self.clock.append(box)
            layout.addLayout(row)
        actions = CdwHBoxLayout(theme=self.theme)
        actions.addStretch()
        cancel = CdwButton(tr("common.cancel"), variant=ButtonVariant.TOOL, theme=self.theme)
        self.apply_button = CdwButton(tr("common.choose"), variant=ButtonVariant.PRIMARY,
                                      icon=IconName.CHECK, theme=self.theme)
        cancel.clicked.connect(self.reject)
        self.apply_button.clicked.connect(self._apply)
        self.apply_button.setDefault(True)
        actions.addWidget(cancel)
        actions.addWidget(self.apply_button)
        layout.addLayout(actions)

    def open_at_field(self):
        self.adjustSize()
        screen = self.field.screen().availableGeometry()
        anchor = self.field.mapToGlobal(QPoint(self.field.width(), self.field.height()))
        x = min(anchor.x() - self.width(), screen.right() + 1 - self.width())
        y = anchor.y()
        if y + self.height() > screen.bottom() + 1:
            y -= self.height() + self.field.height()
        self.move(max(screen.left(), x), max(screen.top(), y))
        self.show()

    def _apply(self):
        parts = []
        if self.calendar is not None:
            parts.append(self.calendar.selectedDate().toString(Qt.ISODate))
        if self.clock:
            clock = self.initial.timetz() if isinstance(self.initial, datetime) else self.initial
            hour, minute, second = (box.currentIndex() for box in self.clock)
            parts.append(clock.replace(hour=hour, minute=minute, second=second).isoformat())
        # Use native editing so changes participate in undo and table commit handling.
        self.field.selectAll()
        self.field.insert(" ".join(parts))
        self.accept()
        self.field.setFocus()
