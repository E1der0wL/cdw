"""Apply the same window policy to app and Qt-generated floating surfaces."""

from qtpy.QtCore import QEvent, QObject, Qt
from qtpy.QtGui import QPainter, QPalette
from qtpy.QtWidgets import QAbstractButton, QComboBox, QFrame, QGraphicsDropShadowEffect, QMenu, QWidget

from cdw.i18n import tr
from cdw.ui.design.dialog_buttons import install_dialog_button_icon
from cdw.ui.design.icons import IconName
from cdw.ui.design.scrolling import horizontal_wheel

POPUP_FILTER_ATTRIBUTE = "_cdw_popup_style_filter"


_EDIT_COMMANDS = {
    "edit-undo": (tr("data.undo"), IconName.UNDO),
    "edit-redo": (tr("data.redo"), IconName.REDO),
    "edit-cut": (tr("sheet.cut"), IconName.CUT),
    "edit-copy": (tr("sheet.copy"), IconName.COPY),
    "edit-paste": (tr("sheet.paste"), IconName.PASTE),
    "edit-delete": (tr("common.delete"), IconName.DELETE),
    "select-all": (tr("common.select_all"), IconName.SELECT_ALL),
}


def _style_edit_menu(menu, theme):
    # Keep Qt's native actions, including read-only/password restrictions and shortcuts.
    for action in menu.actions():
        if command := _EDIT_COMMANDS.get(action.objectName()):
            menu.setProperty("cdwCommandMenu", True)
            label, icon = command
            _, tab, shortcut = action.text().partition("\t")
            action.setText(label + tab + shortcut)
            color = theme.current.colors["text" if action.isEnabled() else "header_disabled"]
            action.setIcon(theme.icons.icon(icon, color))


class PopupStyleFilter(QObject):

    POPUP_WINDOW_TYPES = frozenset((Qt.Popup, Qt.ToolTip))
    POPUP_WINDOW_HINTS = Qt.FramelessWindowHint | Qt.NoDropShadowWindowHint
    POPUP_SURFACE_PROPERTY = "cdwSurface"
    POPUP_SURFACE = "popup"
    POPUP_EVENTS = frozenset((QEvent.Polish, QEvent.Paint))

    def eventFilter(self, watched, event):
        kind = event.type()
        if kind == QEvent.Wheel:
            return horizontal_wheel(watched, event)
        if kind in (QEvent.Polish, QEvent.Show) and isinstance(watched, QAbstractButton):
            install_dialog_button_icon(watched)
        if kind == QEvent.ToolTip:
            # Qt can also generate tips for elided text and built-in actions.
            if not isinstance(watched, QAbstractButton) or watched.text() or watched.icon().isNull():
                event.ignore()
                return True
        if (kind not in PopupStyleFilter.POPUP_EVENTS or not isinstance(watched, QWidget)
                or not watched.isWindow() or watched.windowType() not in PopupStyleFilter.POPUP_WINDOW_TYPES):
            return super().eventFilter(watched, event)
        # Polish runs before the first show. Changing window flags in Show can
        # hide the popup and break the opening click or keyboard focus.
        if kind == QEvent.Polish:
            if isinstance(watched, QMenu) and not watched.property("cdwCommandMenu"):
                _style_edit_menu(watched, self.theme)
            watched.setProperty(PopupStyleFilter.POPUP_SURFACE_PROPERTY, PopupStyleFilter.POPUP_SURFACE)
            watched.setAttribute(Qt.WA_StyledBackground, True)
            watched.setWindowFlags(watched.windowFlags() | PopupStyleFilter.POPUP_WINDOW_HINTS)
            if isinstance(watched, QFrame):
                watched.setFrameShape(QFrame.NoFrame)
            if isinstance(watched.graphicsEffect(), QGraphicsDropShadowEffect):
                watched.setGraphicsEffect(None)
        elif (watched.windowType() == Qt.Popup and isinstance(watched, QFrame)
              and isinstance(watched.parentWidget(), QComboBox)):
            # Qt paints PE_PanelMenu here even with NoFrame. Replace only the
            # empty container background; its child view/scrollers still paint
            # and handle selection normally.
            painter = QPainter(watched)
            painter.fillRect(event.rect(), watched.palette().color(QPalette.Window))
            painter.end()
            return True
        return super().eventFilter(watched, event)


def install_popup_style(application, theme):
    # Theme managers may be replaced; the application needs only one filter.
    policy = getattr(application, POPUP_FILTER_ATTRIBUTE, None)
    if policy is None:
        policy = PopupStyleFilter(application)
        application.installEventFilter(policy)
        setattr(application, POPUP_FILTER_ATTRIBUTE, policy)
    policy.theme = theme
