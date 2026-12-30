"""Flat, sectioned option forms using CDW's standard underlined fields."""
from qtpy.QtCore import QEvent, Qt
from qtpy.QtWidgets import QApplication, QSizePolicy

from cdw.ui.design.spec import TextRole
from cdw.ui.widgets import CdwButton, CdwDialogButtonBox, CdwFormLayout, CdwLabel, CdwSectionHeading


class OptionButtons(CdwDialogButtonBox):
    """Keep the primary action on the right on every desktop platform."""

    def __init__(self, parent, cancel, *, theme):
        super().__init__(parent, theme=theme)
        self.setProperty("cdwOptions", True)
        self.ensurePolished()
        # Qt caches the platform order before the stylesheet selector is set.
        QApplication.sendEvent(self, QEvent(QEvent.StyleChange))
        self.addButton(CdwButton(cancel, theme=theme), self.ButtonRole.RejectRole)


class OptionHeading(CdwSectionHeading):
    def __init__(self, title, *, theme, preceding_gap=None):
        self.preceding_gap = preceding_gap
        super().__init__(title, theme=theme)

    def apply_style(self, style):
        super().apply_style(style)
        # Spanning rows and separate scroll areas contribute different layout gaps.
        top = style.metric("option_section_gap") - style.metric(self.preceding_gap) if self.preceding_gap else 0
        self.setContentsMargins(0, top, 0, 0)


class OptionLabel(CdwLabel):
    CONTROL = True

    def __init__(self, title, *, theme):
        super().__init__(title, role=TextRole.MUTED, theme=theme)

    def apply_style(self, style):
        super().apply_style(style)
        self.setMinimumWidth(style.metric("option_label_width"))


class OptionValue(CdwLabel):
    """Selectable read-only text aligned with the text inside a line edit."""
    CONTROL = True

    def __init__(self, text, *, theme):
        super().__init__(text, theme=theme)
        self.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.setWordWrap(True)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)

    def apply_style(self, style):
        super().apply_style(style)
        self.setContentsMargins(style.metric("padding_x") + 2, 0, 0, 0)


class OptionForm(CdwFormLayout):
    def apply_style(self, style):
        super().apply_style(style)
        self.setVerticalSpacing(style.metric("option_row_gap"))

    def add_section(self, title):
        gap = "option_row_gap" if self.rowCount() else None
        self.addRow(OptionHeading(title, preceding_gap=gap, theme=self.theme))

    def addRow(self, *args):
        if len(args) == 2 and isinstance(args[0], str):
            title, field = args
            label = OptionLabel(title, theme=self.theme)
            label.setBuddy(field)
            args = label, field
        super().addRow(*args)
