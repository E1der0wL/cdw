"""Theme Qt-owned dialog actions without replacing their signals or shortcuts."""

from qtpy.QtCore import QEvent, QObject, QSize, Qt
from qtpy.QtWidgets import (
    QDialog, QDialogButtonBox, QFileDialog, QStyle, QStyleOptionToolButton,
    QStylePainter, QTabBar, QToolButton,
)

from cdw.ui.design.icons import IconName, IconVariant
from cdw.ui.design.spec import VisualState


ROLE_ICONS = {
    QDialogButtonBox.AcceptRole: IconName.CHECK,
    QDialogButtonBox.ApplyRole: IconName.CHECK,
    QDialogButtonBox.YesRole: IconName.CHECK,
    QDialogButtonBox.NoRole: IconName.CLOSE,
    QDialogButtonBox.RejectRole: IconName.CLOSE,
    QDialogButtonBox.DestructiveRole: IconName.DELETE,
    QDialogButtonBox.HelpRole: IconName.INFO,
    QDialogButtonBox.ResetRole: IconName.RESET,
}
FILE_ACTIONS = {
    "backButton": (IconName.CHEVRON_DOWN, 90),
    "forwardButton": (IconName.CHEVRON_DOWN, -90),
    "toParentButton": (IconName.CHEVRON_DOWN, 180),
    "newFolderButton": (IconName.ADD, 0),
    "listModeButton": (IconName.TASKS, 0),
    "detailModeButton": (IconName.TABLE, 0),
}
ARROW_ROTATIONS = {Qt.LeftArrow: 90, Qt.RightArrow: -90, Qt.UpArrow: 180, Qt.DownArrow: 0}


class DialogButtonIcon(QObject):
    def __init__(self, button, theme, name, rotation=0):
        super().__init__(button)
        self.theme = theme
        self.name = name
        self.rotation = rotation
        button.installEventFilter(self)
        button.toggled.connect(self.refresh)
        theme.changed.connect(self.refresh)
        self.refresh()

    def _icon(self, button, rotation):
        style = self.theme.current
        if isinstance(button, QToolButton):
            state = (VisualState.DISABLED if not button.isEnabled() else
                     VisualState.SELECTED if button.isChecked() else
                     VisualState.HOVER if button.underMouse() else VisualState.NORMAL)
            if state == VisualState.DISABLED and isinstance(button.window(), QFileDialog):
                color = style.colors["header_disabled"]
            else:
                color = style.field_icon_color(state)
        else:
            color = style.colors["text" if button.isEnabled() else "disabled_text"]
        variant = IconVariant.SOLID if button.isChecked() else IconVariant.OUTLINE
        return self.theme.icons.icon(self.name, color, variant, rotation=rotation)

    def refresh(self, *_):
        button = self.parent()
        button.setIconSize(self.theme.icons.button_size(self.name, self.theme.current))
        button.setIcon(self._icon(button, self.rotation))

    def eventFilter(self, button, event):
        if event.type() in (QEvent.Enter, QEvent.Leave, QEvent.EnabledChange, QEvent.Show):
            self.refresh()
        elif event.type() == QEvent.Paint and isinstance(button.parentWidget(), QTabBar):
            # QTabBar restores its built-in arrow on each resize. Change the
            # paint option only, keeping Qt's layout and scroll direction.
            option = QStyleOptionToolButton()
            button.initStyleOption(option)
            option.features &= ~QStyleOptionToolButton.Arrow
            option.arrowType = Qt.NoArrow
            extent = min(option.iconSize.width(), button.width(), button.height())
            option.iconSize = QSize(extent, extent)
            rotation = ARROW_ROTATIONS.get(button.arrowType(), self.rotation)
            option.icon = self._icon(button, rotation)
            painter = QStylePainter(button)
            try:
                painter.drawComplexControl(QStyle.CC_ToolButton, option)
            finally:
                painter.end()
            return True
        return False


def install_dialog_button_icon(button):
    if button.property("cdwManaged"):
        return
    dialog = button.window()
    if not isinstance(dialog, QDialog):
        return
    # Qt can recreate Python wrappers for buttons it owns between polish
    # and show. Their QObject children persist for the button's lifetime.
    if button.findChild(DialogButtonIcon, options=Qt.FindDirectChildrenOnly) is not None:
        return
    # Qt can open a child confirmation box from its file picker.
    theme = getattr(dialog, "theme", None) or getattr(dialog.parentWidget(), "theme", None)
    if theme is None:
        return
    parent = button.parentWidget()
    if isinstance(parent, QDialogButtonBox):
        name = ROLE_ICONS.get(parent.buttonRole(button))
        if parent.standardButton(button) == QDialogButtonBox.Open:
            name = IconName.FOLDER
        if name:
            DialogButtonIcon(button, theme, name)
    elif isinstance(button, QToolButton):
        if isinstance(parent, QTabBar) and button.arrowType() in ARROW_ROTATIONS:
            DialogButtonIcon(button, theme, IconName.CHEVRON_DOWN, ARROW_ROTATIONS[button.arrowType()])
        elif isinstance(dialog, QFileDialog) and button.objectName() in FILE_ACTIONS:
            DialogButtonIcon(button, theme, *FILE_ACTIONS[button.objectName()])
