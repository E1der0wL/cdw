"""Shared controls for forms with a variable number of rows."""

from qtpy.QtCore import Qt, QTimer

from cdw.i18n import tr
from cdw.ui.design.icons import IconName
from cdw.ui.design.spec import LayoutRole
from cdw.ui.widgets import CdwButton, CdwIconButton, CdwScrollArea, CdwVBoxLayout, CdwWidget


class RowAddButton(CdwButton):
    def __init__(self, *, theme):
        super().__init__(tr("common.add"), icon=IconName.ADD, theme=theme)
        self.setAutoDefault(False)


class RowEditor(CdwWidget):
    """Keep the add action immediately below the last entry."""

    def __init__(self, *, theme):
        super().__init__(theme=theme)
        self._reveal_pending = False
        layout = CdwVBoxLayout(self, role=LayoutRole.ROW, theme=theme)
        self.entries = CdwVBoxLayout(role=LayoutRole.ROW, theme=theme)
        layout.addLayout(self.entries)
        self.add_button = RowAddButton(theme=theme)
        layout.addWidget(self.add_button, 0, Qt.AlignLeft)

    def reveal_add_button(self):
        self._reveal_pending = self.isVisible()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self._reveal_pending and self.height() >= self.minimumSizeHint().height():
            self._reveal_pending = False
            # The scroll range changes only after the form has grown.
            QTimer.singleShot(0, self, self._scroll_to_end)

    def _scroll_to_end(self):
        ancestor = self.parentWidget()
        while ancestor is not None and not ancestor.isWindow():
            if isinstance(ancestor, CdwScrollArea):
                ancestor.ensureWidgetVisible(self.add_button, 0, self.entries.spacing())
                break
            ancestor = ancestor.parentWidget()


class RowDeleteButton(CdwIconButton):
    def __init__(self, parent=None, *, theme, fill_cell=False):
        super().__init__(tr("common.delete"), parent, icon=IconName.DELETE, theme=theme, fill_cell=fill_cell)
