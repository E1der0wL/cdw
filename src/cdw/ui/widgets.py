"""CDW's Qt subclasses. New app widgets/layouts inherit their global rules here.

Pages choose semantic roles, not colors, padding or radii. Qt-generated internal
children (scrollbars, popup views, etc.) receive the same application QSS/palette.
"""

from cdw.i18n import tr

from qtpy.QtCore import QAbstractAnimation, QEvent, QFileInfo, QRect, QRectF, QSize, Qt, Signal, QVariantAnimation
from qtpy.QtGui import QColor, QFontMetrics, QPainter, QPainterPath, QPen, QRegion, QTransform
from qtpy.QtWidgets import (
    QApplication, QColorDialog, QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox,
    QFileDialog, QFrame, QHeaderView, QLineEdit, QMainWindow, QTreeView,
    QMenu, QMessageBox, QPlainTextEdit, QScrollArea, QSizePolicy, QSplitter, QSplitterHandle,
    QStackedWidget, QStatusBar, QTabWidget,
    QStyle, QStyledItemDelegate, QStyleOptionButton, QStyleOptionComboBox,
)

from cdw.ui.design.icons import IconName
from cdw.ui.design.dialog_buttons import ROLE_ICONS
from cdw.ui.design.dialog_size import DialogSizer
from cdw.ui.design.message_actions import Confirmation, MessageAction
from cdw.ui.design.motion import ContentTransition, QtMotion
from cdw.ui.design.spec import ButtonVariant, DialogSize, LayoutRole, MotionRole, TextRole, VisualState

from cdw.ui.primitives import (
    CONTENT_ALIGNMENT, CONTENT_HORIZONTAL_ALIGNMENT, ICON_EVENTS, CdwButton, CdwCheckBox, CdwFormLayout, CdwGridLayout,
    CdwHBoxLayout, CdwIconButton, CdwLabel, CdwSectionHeading, CdwVBoxLayout, CdwWidget, StyledLayoutMixin, StyledWidgetMixin,
)
from cdw.ui.table_widgets import (
    TABLE_MINIMUM_ROWS, CdwListTable, CdwTableView, CdwTableWidget, CdwTreeWidget, TableStyleMixin,
)
from cdw.ui.window_chrome import install_window_chrome


def _paint_field_icon(painter, widget, area, state, *, metric="icon", rotation=0):
    style = widget.theme.current
    size = min(style.metric(metric), area.width(), area.height())
    rect = QRect(0, 0, size, size)
    rect.moveCenter(area.center())
    widget.theme.icons.icon(IconName.CHEVRON_DOWN, style.field_icon_color(state), rotation=rotation).paint(painter, rect)


def _paint_divider(painter, rect, orientation, style, *, padding_metric="section_padding", active=False):
    thickness = style.metric("border")
    padding = style.metric(padding_metric)
    if orientation == Qt.Horizontal:
        line = QRect(rect.left() + padding, rect.center().y(), max(0, rect.width() - 2 * padding), thickness)
    else:
        line = QRect(rect.center().x(), rect.top() + padding, thickness, max(0, rect.height() - 2 * padding))
    painter.fillRect(line, style.colors["accent" if active else "border"])


class CdwMainWindow(StyledWidgetMixin, QMainWindow):
    def __init__(self, *args, theme=None, **kwargs):
        super().__init__(*args, **kwargs)
        self._bind_theme(theme)
        style = self.theme.current
        self.resize(style.metric("window_width"), style.metric("window_height"))
        self.setMinimumSize(style.metric("minimum_width"), style.metric("minimum_height"))
        self.setStatusBar(CdwStatusBar(self, theme=self.theme))
        self.window_chrome = install_window_chrome(self, self.theme)


class CdwPopup(StyledWidgetMixin, QDialog):
    """An anchored surface with dialog keyboard handling and no window chrome."""

    def __init__(self, parent=None, *, theme=None):
        super().__init__(parent, Qt.Popup | Qt.FramelessWindowHint)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self._bind_theme(theme)

    def paintEvent(self, event):
        style = self.theme.current
        width = style.metric("border")
        radius = style.metric("radius")
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setPen(QPen(QColor(style.colors["border"]), width))
        painter.setBrush(QColor(style.colors["surface"]))
        inset = width / 2
        painter.drawRoundedRect(QRectF(self.rect()).adjusted(inset, inset, -inset, -inset), radius, radius)
        painter.end()


class CdwDialog(StyledWidgetMixin, QDialog):
    DIALOG_SIZE = DialogSize.MEDIUM

    def __init__(self, *args, theme=None, dialog_size=None, alert=False, **kwargs):
        super().__init__(*args, **kwargs)
        if alert:
            self.setProperty("cdwAlert", True)
        self._bind_theme(theme)
        self.window_chrome = install_window_chrome(self, self.theme, dialog=True)
        role = dialog_size or self.DIALOG_SIZE
        self.dialog_sizer = DialogSizer(self, role) if role else None


class CdwNavigationButton(CdwButton):
    MAXIMUM_WIDGET_SIZE = 16777215

    def __init__(self, text, parent=None, *, icon, theme=None):
        self.label_text = text
        self._compact = False
        super().__init__(text, parent, variant=ButtonVariant.NAVIGATION, icon=icon, theme=theme)
        self.setAccessibleName(text)

    def set_compact(self, compact):
        self._compact = bool(compact)
        self.setText("" if compact else self.label_text)
        self.setToolTip(self.label_text if compact else "")
        self.setProperty("cdwCompact", compact)
        self.style().unpolish(self)
        self.style().polish(self)
        self.apply_style(self.theme.current)

    def apply_style(self, style):
        self.setMaximumSize(self.MAXIMUM_WIDGET_SIZE, self.MAXIMUM_WIDGET_SIZE)
        self.setMinimumWidth(0)
        super().apply_style(style)
        extent = self.square_extent(style)
        self.setFixedHeight(extent)
        if self._compact:
            self.setFixedWidth(extent)

    def _label_offset(self, style):
        return self.square_extent(style) + style.metric("gap_small")

    def expanded_size_hint(self):
        style = self.theme.current
        width = self._label_offset(style) + self.fontMetrics().horizontalAdvance(self.label_text) + style.metric("padding_x")
        return QSize(width, self.square_extent(style))

    def sizeHint(self):
        if not hasattr(self, "theme"):
            return super().sizeHint()
        hint = self.expanded_size_hint()
        return QSize(hint.height(), hint.height()) if self._compact else hint

    def paintEvent(self, event):
        # Native label placement changes when text disappears. Own one leading
        # icon column while leaving the common QSS in charge of the surface.
        option = QStyleOptionButton()
        self.initStyleOption(option)
        option.text = ""
        option.icon = type(option.icon)()
        painter = QPainter(self)
        self.style().drawControl(QStyle.CE_PushButton, option, painter, self)
        extent = self.square_extent(self.theme.current)
        icon_rect = QRect(0, 0, self.iconSize().width(), self.iconSize().height())
        icon_rect.moveCenter(QRect(0, 0, extent, self.height()).center())
        self.icon().paint(painter, icon_rect)
        if not self._compact:
            style = self.theme.current
            start = self._label_offset(style)
            area = self.rect().adjusted(start, 0, -style.metric("padding_x"), 0)
            painter.setPen(QColor(style.button_colors(self.variant, self.visual_state)[1]))
            label = self.fontMetrics().elidedText(self.label_text, Qt.ElideRight, max(0, area.width()))
            painter.drawText(area, CONTENT_ALIGNMENT, label)
        painter.end()


class CdwFieldButton(CdwIconButton):
    """Borderless square beside an input. Keyboard focus uses the hover fill."""
    def __init__(self, label, *, icon, theme):
        super().__init__(label, icon=icon, variant=ButtonVariant.TOOL, theme=theme)
        self.setProperty("cdwBesideField", True)


class CdwFieldActionButton(CdwButton):
    CONTROL = False

    def __init__(self, label, parent=None, *, icon, theme=None):
        super().__init__("", parent, variant=ButtonVariant.FIELD_ACTION, icon=icon, theme=theme)
        self.setAccessibleName(label)
        self.setToolTip(label)
        self.setAutoDefault(False)


class CdwLineEdit(StyledWidgetMixin, QLineEdit):
    CONTROL = True

    def __init__(self, *args, theme=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.setAlignment(CONTENT_ALIGNMENT)
        self._bind_theme(theme)


class CdwActionLineEdit(CdwLineEdit):
    """A text field and its action share one outer border and focus surface."""

    def __init__(self, text="", parent=None, *, action_text, action_icon, theme=None):
        super().__init__(text, parent, theme=theme)
        self.action_button = CdwFieldActionButton(action_text, self, icon=action_icon, theme=self.theme)
        self.theme.changed.connect(self._layout_action)
        self._layout_action()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, "action_button"):
            self._layout_action()

    def _layout_action(self, *_):
        style = self.theme.current
        width = 0 if self.action_button.isHidden() else style.metric("field_button_width")
        inset = style.metric("border") if self.property("cdwOutlined") else 0
        self.action_button.setGeometry(self.width() - width - inset, inset, width,
                                       max(0, self.height() - style.metric("border") - inset))
        self.setTextMargins(0, 0, width, 0)


class CdwPathEdit(CdwActionLineEdit):
    """An editable path with a trailing picker. None restores plain text entry."""

    path_selected = Signal()

    def __init__(self, text="", *, kind="file", caption="", file_filter="", directory="", action_text=None, theme=None):
        super().__init__(text, action_text=action_text or tr("common.choose"), action_icon=IconName.FOLDER, theme=theme)
        self.caption = caption
        self.file_filter = file_filter
        self.directory = str(directory)
        self.set_path_kind(kind)
        self.action_button.clicked.connect(self._browse)

    def set_path_kind(self, kind):
        self.kind = kind
        self.action_button.setVisible(kind is not None)
        self._layout_action()

    def _browse(self):
        start = self.text().strip() or self.directory
        parent = self.window()
        if self.kind == "directory":
            path = CdwFileDialog.getExistingDirectory(parent, self.caption, start)
        elif self.kind == "file":
            path, _ = CdwFileDialog.getOpenFileName(parent, self.caption, start, self.file_filter)
        elif self.kind == "save":
            # The export form confirms the final path after extension handling.
            path, _ = CdwFileDialog.getSaveFileName(parent, self.caption, start, self.file_filter,
                                                    confirm_overwrite=False)
        else:
            return
        if path:
            self.setText(path)
            self.path_selected.emit()


class CdwColorEdit(CdwActionLineEdit):
    """An optional HEX override with an integrated, themed color picker."""

    COLOR_PICKER_ACTION = tr('common.choose')


    colorCommitted = Signal(str)

    def __init__(self, title, parent=None, *, theme=None):
        super().__init__(parent=parent, action_text=CdwColorEdit.COLOR_PICKER_ACTION, action_icon=IconName.EDIT, theme=theme)
        self._title = title
        self.setAccessibleName(title)
        self.action_button.setAccessibleName(f"{title} {CdwColorEdit.COLOR_PICKER_ACTION}")
        self.editingFinished.connect(lambda: self.colorCommitted.emit(self.text()))
        self.action_button.clicked.connect(self._choose_color)

    def _choose_color(self):
        initial = QColor(self.text())
        if not initial.isValid():
            initial = QColor(self.placeholderText())
        dialog = CdwColorDialog(initial, self, theme=self.theme)
        dialog.setWindowTitle(self._title)
        if dialog.exec() == QDialog.Accepted:
            self.setText(dialog.selectedColor().name(QColor.HexRgb))
            self.colorCommitted.emit(self.text())
        dialog.deleteLater()


class CdwComboBox(StyledWidgetMixin, QComboBox):

    COMBO_MINIMUM_CHARACTERS = 12
    POPUP_ROWS = 10
    COMBO_ICON_ROLE = Qt.UserRole + 1

    CONTROL = True

    def __init__(self, *args, theme=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.setMinimumContentsLength(CdwComboBox.COMBO_MINIMUM_CHARACTERS)
        self.setMaxVisibleItems(self.POPUP_ROWS)
        self.view().setTextElideMode(Qt.ElideMiddle)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.setItemDelegate(QStyledItemDelegate(self))
        self._bind_theme(theme)

    def add_icon_item(self, text, icon, user_data=None):
        name = IconName(icon)
        index = self.count()
        self.addItem(text, user_data)
        self.setItemData(index, name.value, CdwComboBox.COMBO_ICON_ROLE)
        self._refresh_item_icon(index, self.theme.current)

    def _refresh_item_icon(self, index, style):
        name = self.itemData(index, CdwComboBox.COMBO_ICON_ROLE)
        if name is not None:
            color = style.colors["text" if self.isEnabled() else "disabled_text"]
            self.setItemIcon(index, self.theme.icons.icon(name, color))

    def apply_style(self, style):
        super().apply_style(style)
        size = QSize(style.metric("icon"), style.metric("icon"))
        self.setIconSize(size)
        self.view().setIconSize(size)
        self.view().setFont(self.font())
        for index in range(self.count()):
            self._refresh_item_icon(index, style)
        if self.lineEdit() is not None:
            self.lineEdit().setFont(self.font())

    def paintEvent(self, event):
        super().paintEvent(event)
        option = QStyleOptionComboBox()
        self.initStyleOption(option)
        area = self.style().subControlRect(QStyle.CC_ComboBox, option, QStyle.SC_ComboBoxArrow, self)
        if not self.isEnabled():
            state = VisualState.DISABLED
        elif self.hasFocus() or self.view().isVisible():
            state = VisualState.SELECTED
        else:
            state = VisualState.HOVER if self.underMouse() and not self.property("cdwTableField") else VisualState.NORMAL
        painter = QPainter(self)
        _paint_field_icon(painter, self, area, state)
        painter.end()

    def event(self, event):
        result = super().event(event)
        if event.type() == QEvent.EnabledChange and hasattr(self, "theme"):
            for index in range(self.count()):
                self._refresh_item_icon(index, self.theme.current)
        if event.type() in ICON_EVENTS:
            self.update()
        return result


class CdwDoubleSpinBox(StyledWidgetMixin, QDoubleSpinBox):
    CONTROL = True

    def __init__(self, *args, theme=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.setKeyboardTracking(False)
        self.setAlignment(CONTENT_ALIGNMENT)
        self._bind_theme(theme)
        from cdw.ui.design.spin_controls import install_spin_control_style

        install_spin_control_style(self, self.theme)

    def apply_style(self, style):
        super().apply_style(style)
        self.lineEdit().setFont(self.font())


class CdwPlainTextEdit(StyledWidgetMixin, QPlainTextEdit):

    EDITOR_MINIMUM_LINES = 4

    def __init__(self, *args, theme=None, code=False, compact=False, role=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.TEXT_ROLE = TextRole(role) if role is not None else TextRole.CODE if code else TextRole.BODY
        self._compact = compact
        self._height_metric = "compact_editor_height" if compact else "editor_height"
        self._bind_theme(theme)

    def apply_style(self, style):
        super().apply_style(style)
        height = max(style.metric(self._height_metric), QFontMetrics(self.font()).lineSpacing() * CdwPlainTextEdit.EDITOR_MINIMUM_LINES)
        if self._compact:
            self.setFixedHeight(height)
        else:
            self.setMinimumHeight(height)


class CdwSqlEditor(CdwPlainTextEdit):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, role=TextRole.SQL_CODE, **kwargs)


class CdwQueryEditor(CdwSqlEditor):
    """Let the results take the editor's full height while the section header stays visible."""

    foldedChanged = Signal(bool)

    def __init__(self, *, theme=None):
        super().__init__(theme=theme)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Ignored)

    def apply_style(self, style):
        super().apply_style(style)
        self.setMinimumHeight(0)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        # A zero-height text field must not accept invisible edits or Tab focus.
        self.setEnabled(event.size().height() > 0)
        folded = event.size().height() == 0
        if folded != (event.oldSize().height() == 0):
            self.foldedChanged.emit(folded)


class CdwCard(StyledWidgetMixin, QFrame):
    def __init__(self, *args, theme=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.setProperty("cdwSurface", "card")
        self._bind_theme(theme)


class CdwSidebar(CdwWidget):

    SIDEBAR_TEXT = {True: tr('sidebar.expand'), False: tr('sidebar.collapse')}
    SIDEBAR_ICON_ROTATIONS = {True: -90, False: 90}

    collapsedChanged = Signal(bool)

    def __init__(self, *args, **kwargs):
        self._collapsed = False
        self._expanded_width = None
        self._navigation = []
        self._expanded_widgets = []
        self._transitioning = False
        self._canvas_width = None
        self._navigation_layout = None
        super().__init__(*args, surface="panel", **kwargs)
        self.content_widget = CdwWidget(self, surface="panel", theme=self.theme)
        self._layout_content()
        self.toggle_button = CdwIconButton("", self, variant=ButtonVariant.NAVIGATION,
                                       icon=IconName.CHEVRON_DOWN, theme=self.theme)
        self.toggle_button.setObjectName("sidebar_toggle")
        self.toggle_button.setCheckable(False)
        self.toggle_button.clicked.connect(lambda: self.set_collapsed(not self.collapsed))
        self._update_toggle()

    @property
    def collapsed(self):
        return self._collapsed

    def register_navigation(self, button):
        self._navigation.append(button)
        button.set_compact(self.collapsed)
        self._align_navigation()

    def register_title(self, title):
        self.register_expanded_widget(title.heading)
        self.register_expanded_widget(title.description)
        self._apply_presentation()

    def register_navigation_layout(self, layout):
        self._navigation_layout = layout
        self._apply_presentation()

    def register_expanded_widget(self, widget):
        self._expanded_widgets.append(widget)
        policy = widget.sizePolicy()
        policy.setRetainSizeWhenHidden(True)
        widget.setSizePolicy(policy)
        widget.setVisible(not self.collapsed)

    def set_collapsed(self, collapsed):
        if self._collapsed == bool(collapsed):
            return
        self._collapsed = bool(collapsed)
        self._transitioning = self.isVisible()
        self._apply_presentation()
        self._update_toggle()
        self._apply_width_limits(self.theme.current)
        self.collapsedChanged.emit(self.collapsed)

    def finish_transition(self):
        self._transitioning = False
        self._apply_presentation()
        self._apply_width_limits(self.theme.current)

    def _apply_presentation(self):
        compact = self.collapsed or self._transitioning
        for button in self._navigation:
            button.set_compact(compact)
        for widget in self._expanded_widgets:
            widget.setVisible(not compact)
        self._align_navigation()

    def _align_navigation(self):
        if self._navigation_layout is not None:
            alignment = Qt.AlignLeft if self.collapsed or self._transitioning else Qt.Alignment()
            for button in self._navigation:
                self._navigation_layout.setAlignment(button, alignment)

    def _update_toggle(self):
        self.toggle_button.setToolTip(CdwSidebar.SIDEBAR_TEXT[self.collapsed])
        self.toggle_button.setAccessibleName(CdwSidebar.SIDEBAR_TEXT[self.collapsed])
        self.toggle_button.set_icon_rotation(CdwSidebar.SIDEBAR_ICON_ROTATIONS[self.collapsed])

    def remember_expanded_width(self, width):
        if not self.collapsed and not self._transitioning:
            self._expanded_width = width / self.theme.preferences.ui_scale

    def preferred_width(self):
        style = self.theme.current
        if self.collapsed:
            return self._collapsed_width(style)
        return self._preferred_expanded_width(style)

    def _preferred_expanded_width(self, style):
        width = style.metric("sidebar_width") if self._expanded_width is None else round(self._expanded_width * style.preferences.ui_scale)
        minimum, maximum = self._expanded_limits(style)
        return max(minimum, min(maximum, width))

    def _collapsed_width(self, style):
        controls = [*self._navigation]
        if hasattr(self, "toggle_button"):
            controls.append(self.toggle_button)
        extent = max((button.minimumHeight() for button in controls), default=style.metric("control_height"))
        margins, _ = style.layout(LayoutRole.SIDEBAR)
        return extent + margins[0] + margins[2]

    def apply_style(self, style):
        super().apply_style(style)
        self._transitioning = False
        self._apply_presentation()
        self._apply_width_limits(style)
        self._canvas_width = self._preferred_expanded_width(style)
        self._layout_content()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if not self.collapsed and not self._transitioning:
            self._canvas_width = self.width()
        self._layout_content()

    def _layout_content(self):
        if hasattr(self, "content_widget"):
            width = self._canvas_width or self._preferred_expanded_width(self.theme.current)
            self.content_widget.setGeometry(0, 0, width, self.height())

    def _apply_width_limits(self, style):
        minimum, maximum = self._expanded_limits(style)
        compact_width = self._collapsed_width(style)
        if self._transitioning:
            self.setMinimumWidth(compact_width)
            self.setMaximumWidth(max(maximum, compact_width))
        elif self.collapsed:
            self.setFixedWidth(compact_width)
        else:
            self.setMinimumWidth(minimum)
            self.setMaximumWidth(maximum)

    def _expanded_limits(self, style):
        # Font changes can require more width than geometric scaling alone.
        longest = max((button.expanded_size_hint().width() for button in self._navigation), default=0)
        margins, _ = style.layout(LayoutRole.SIDEBAR)
        content_width = longest + margins[0] + margins[2]
        minimum = max(style.metric("sidebar_min_width"), content_width)
        return minimum, max(minimum, style.metric("sidebar_max_width"))


class CdwScrollArea(StyledWidgetMixin, QScrollArea):
    def __init__(self, *args, theme=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.setWidgetResizable(True)
        self.setFrameShape(QFrame.NoFrame)
        self._bind_theme(theme)


class CdwDialogScrollArea(CdwScrollArea):
    """Report the form's full height even when its viewport currently clips it."""

    def __init__(self, *, theme, wrap=True):
        super().__init__(theme=theme)
        policy = self.sizePolicy()
        policy.setHeightForWidth(wrap)
        self.setSizePolicy(policy)

    def minimumSizeHint(self):
        hint = super().minimumSizeHint()
        hint.setHeight(min(hint.height(), self.sizeHint().height()))
        return hint

    def heightForWidth(self, width):
        body = self.widget()
        if body and body.hasHeightForWidth():
            return body.heightForWidth(max(width, body.minimumSizeHint().width()))
        return self.sizeHint().height()

    def sizeHint(self):
        hint = super().sizeHint()
        body = self.widget()
        if body:
            hint.setHeight(body.sizeHint().height())
        return hint

    def eventFilter(self, watched, event):
        result = super().eventFilter(watched, event)
        if event.type() == QEvent.LayoutRequest and watched is self.widget():
            self.updateGeometry()
        return result


class CdwStackedWidget(StyledWidgetMixin, QStackedWidget):
    def __init__(self, *args, theme=None, **kwargs):
        super().__init__(*args, **kwargs)
        self._bind_theme(theme)
        self.transition = ContentTransition(self, self.theme, MotionRole.PAGE)


class CdwTabWidget(StyledWidgetMixin, QTabWidget):
    """Framed tabs or a flat tab strip inside a workspace editor."""

    ATTACHED_TOP = False
    TAB_BAR = None
    TAB_BAR_GEOMETRY_EVENTS = frozenset((QEvent.Paint, QEvent.Resize, QEvent.Move,
                                        QEvent.LayoutRequest, QEvent.Show, QEvent.Hide))


    def __init__(self, *args, theme=None, underlined=False, **kwargs):
        super().__init__(*args, **kwargs)
        if self.TAB_BAR is not None:
            self.setTabBar(self.TAB_BAR(self))
        self._underlined = underlined
        if underlined:
            self.tabBar().setProperty("cdwUnderlined", True)
        self._separator_geometry = None
        self.tabBar().setDrawBase(False)
        self._bind_theme(theme)
        self.tabBar().installEventFilter(self)
        stack = self.findChild(QStackedWidget, options=Qt.FindDirectChildrenOnly)
        self.transition = ContentTransition(stack, self.theme, MotionRole.TAB)

    def apply_style(self, style):
        super().apply_style(style)
        self.tabBar().setFont(self.font())
        # Qt lays out the bar independently of QWidget.contentsMargins(). The
        # stack owns page insets so its children never cover the frame corners.
        stack = self.findChild(QStackedWidget, options=Qt.FindDirectChildrenOnly)
        if stack is not None:
            stack.setContentsMargins(*self.page_margins(style))
        self.update()

    def page_margins(self, style):
        if self._underlined:
            # Editor pages own their inset inside the scroll area.
            return (0,) * 4
        return (style.metric("radius") + style.metric("border"),) * 4

    def _tab_separator_geometry(self):
        bar = self.tabBar()
        if not bar.isVisible() or not bar.count():
            return None
        width = self.theme.current.metric("border")
        position = self.tabPosition()
        horizontal = position in (QTabWidget.North, QTabWidget.South)
        if horizontal:
            y = bar.geometry().bottom() - width + 1 if position == QTabWidget.North else bar.y()
            line = QRect(width, y, max(0, self.width() - 2 * width), width)
        else:
            x = bar.geometry().right() - width + 1 if position == QTabWidget.West else bar.x()
            line = QRect(x, width, width, max(0, self.height() - 2 * width))
        active = QRect()
        if bar.currentIndex() >= 0:
            # Keep the untrimmed rect: scrolling must clip a corner, not create
            # a new rounded corner at the viewport edge.
            active = bar.tabRect(bar.currentIndex()).translated(bar.pos())
        return line, active

    def eventFilter(self, watched, event):
        if watched is self.tabBar() and event.type() in CdwTabWidget.TAB_BAR_GEOMETRY_EVENTS:
            # Scrolling and dragging can move tabs without moving the bar. Only
            # repaint when geometry changes, avoiding a parent/child paint loop.
            if self._tab_separator_geometry() != self._separator_geometry:
                self.update()
        return super().eventFilter(watched, event)

    def _paint_tab_header(self, painter, style, rect, radius, geometry):
        line, active = geometry
        position = self.tabPosition()
        header = QRectF(rect)
        if position == QTabWidget.North:
            header.setBottom(line.bottom() + 1)
        elif position == QTabWidget.South:
            header.setTop(line.top())
        elif position == QTabWidget.West:
            header.setRight(line.right() + 1)
        else:
            header.setLeft(line.left())
        painter.fillRect(header, QColor(style.colors["secondary_surface"]))
        if not active.isValid():
            return

        # Work in top-tab coordinates, then rotate for other native positions.
        transform = QTransform()
        if position == QTabWidget.North:
            transform.translate(active.left(), active.top())
        elif position == QTabWidget.South:
            transform.translate(active.right() + 1, active.bottom() + 1).rotate(180)
        elif position == QTabWidget.West:
            transform.translate(active.left(), active.bottom() + 1).rotate(-90)
        else:
            transform.translate(active.right() + 1, active.top()).rotate(90)
        horizontal = position in (QTabWidget.North, QTabWidget.South)
        length, depth = (active.width(), active.height()) if horizontal else (active.height(), active.width())
        width = style.metric("border")
        left, top, right, bottom = width / 2, width / 2, length - width / 2, depth
        curve = min(radius, (right - left) / 2, bottom - top)
        left_side = QPainterPath()
        left_side.moveTo(left, bottom)
        left_side.lineTo(left, top + curve)
        left_side.arcTo(QRectF(left, top, 2 * curve, 2 * curve), 180, -90)
        right_side = QPainterPath()
        right_side.moveTo(right - curve, top)
        right_side.arcTo(QRectF(right - 2 * curve, top, 2 * curve, 2 * curve), 90, -90)
        right_side.lineTo(right, bottom)
        fill = QPainterPath(left_side)
        fill.connectPath(right_side)
        fill.closeSubpath()
        painter.fillPath(transform.map(fill), QColor(style.colors["surface"]))

        # The outer frame owns the shared top and any coincident side. Draw
        # only the remaining tab sides so no edge receives a second stroke.
        local_outer = transform.inverted()[0].mapRect(rect)
        if left > local_outer.left():
            painter.drawPath(transform.map(left_side))
        if right < local_outer.right():
            painter.drawPath(transform.map(right_side))

    def _paint_underline(self, style):
        self._separator_geometry = self._tab_separator_geometry()
        if self._separator_geometry is None:
            return
        line, active = self._separator_geometry
        painter = QPainter(self)
        painter.fillRect(line, style.colors["border"])
        if active.isValid():
            inset = style.metric("tool_padding")
            left = inset
            if self.currentIndex() == 0:
                left = 0 if self.tabBar().property("cdwOptionTabs") else style.metric("padding_x") + inset
            indicator = active.adjusted(left, 0, -inset, 0)
            indicator.setTop(line.bottom() + 1 - style.metric("tab_underline"))
            painter.fillRect(indicator, style.colors["accent"])
        painter.end()

    def paintEvent(self, event):
        super().paintEvent(event)
        style = self.theme.current
        if self._underlined:
            self._paint_underline(style)
            return
        width = style.metric("border")
        offset = width / 2
        rect = QRectF(self.rect()).adjusted(offset, offset, -offset, -offset)
        radius = max(0, style.metric("radius") - offset)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        pen = QPen(QColor(style.colors["border"]), width)
        pen.setCapStyle(Qt.FlatCap)
        painter.setPen(pen)
        painter.setBrush(Qt.NoBrush)
        outline = QPainterPath()
        frame = rect.adjusted(0, -radius - width, 0, 0) if self.ATTACHED_TOP else rect
        outline.addRoundedRect(frame, radius, radius)
        painter.fillPath(outline, QColor(style.colors["surface"]))
        self._separator_geometry = self._tab_separator_geometry()
        if self._separator_geometry is not None:
            painter.save()
            painter.setClipPath(outline, Qt.IntersectClip)
            self._paint_tab_header(painter, style, rect, radius, self._separator_geometry)
            line, active = self._separator_geometry
            painter.setClipRegion(QRegion(line).subtracted(QRegion(active)), Qt.IntersectClip)
            painter.fillRect(line, QColor(style.colors["border"]))
            painter.restore()
        painter.drawPath(outline)
        painter.end()


class CdwSplitter(StyledWidgetMixin, QSplitter):
    HANDLE_METRIC = "splitter_handle"

    def __init__(self, *args, theme=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.setChildrenCollapsible(False)
        self._bind_theme(theme)

    def apply_style(self, style):
        super().apply_style(style)
        self.setHandleWidth(style.metric(self.HANDLE_METRIC))


class CdwSectionSplitterHandle(StyledWidgetMixin, QSplitterHandle):
    """The resize hit area stays wide; only its central divider is visible."""

    def __init__(self, orientation, parent, *, theme=None):
        super().__init__(orientation, parent)
        self._bind_theme(theme)

    def paintEvent(self, event):
        painter = QPainter(self)
        style = self.theme.current
        active = self.underMouse() or self.mouseGrabber() is self
        vertical = self.orientation() == Qt.Horizontal
        if not self.splitter().SHOW_GRIP:
            _paint_divider(painter, self.rect(), Qt.Vertical if vertical else Qt.Horizontal,
                           style, padding_metric="zero", active=active)
        else:
            # Draw in the same coordinate system for both orientations.
            if not vertical:
                painter.translate(self.width(), 0)
                painter.rotate(90)
            width, length = (self.width(), self.height()) if vertical else (self.height(), self.width())
            size = max(2 * style.metric("border"), width // 4)
            x = (width - size) // 2
            if active:
                painter.fillRect(x, 0, size, length, QColor(style.colors["accent"]))
            else:
                painter.setRenderHint(QPainter.Antialiasing)
                painter.setBrush(QColor(style.colors["muted"]))
                painter.setPen(Qt.NoPen)
                for offset in (-2, 0, 2):
                    y = (length - size) // 2 + offset * size
                    painter.drawEllipse(QRectF(x, y, size, size))
        painter.end()

    def event(self, event):
        result = super().event(event)
        if event.type() in ICON_EVENTS:
            self.update()
        return result


class CdwSectionSplitter(CdwSplitter):
    """Resizable workspace sections with matching horizontal and vertical grips."""

    HANDLE_METRIC = "gap_small"
    SHOW_GRIP = True

    def __init__(self, orientation, first, second, sizes, *, theme):
        super().__init__(orientation, theme=theme)
        self.setProperty("cdwSectionSplit", True)
        self.addWidget(first)
        self.addWidget(second)
        self.setStretchFactor(1, 1)
        self.setSizes(sizes)

    def createHandle(self):
        return CdwSectionSplitterHandle(self.orientation(), self, theme=self.theme)

    def sizeHint(self):
        # Wrapped page headings make QScrollArea consult height-for-width.
        # Prefer the usable minimum here so editors/tables can share the actual
        # remaining height instead of forcing the page to their preferred size.
        hint = super().sizeHint()
        hint.setHeight(self.minimumSizeHint().height())
        return hint


class CdwSidebarSplitterHandle(CdwSectionSplitterHandle):
    def paintEvent(self, event):
        painter = QPainter(self)
        style = self.theme.current
        middle = self.rect().center().x()
        painter.fillRect(self.rect(), style.colors["page_background"])
        painter.fillRect(QRect(0, 0, middle, self.height()), style.colors["sidebar"])
        _paint_divider(painter, self.rect(), Qt.Vertical, style, padding_metric="zero", active=self.isEnabled() and self.underMouse())
        painter.end()


class CdwSidebarSplitter(CdwSplitter):
    """Resizable navigation with a remembered expanded width, independent of page layout."""

    HANDLE_METRIC = "sidebar_resize_handle"

    def __init__(self, sidebar, pages, parent=None, *, theme=None):
        self.sidebar = sidebar
        self._restoring = False
        self._width_animation = None
        super().__init__(Qt.Horizontal, parent, theme=theme)
        self.addWidget(sidebar)
        self.addWidget(pages)
        self.setStretchFactor(0, 0)
        self.setStretchFactor(1, 1)
        self._width_animation = QVariantAnimation(self)
        self._width_animation.valueChanged.connect(self._apply_animated_width)
        self._width_animation.finished.connect(self.restore_sidebar_width)
        self.splitterMoved.connect(self._remember_width)
        sidebar.collapsedChanged.connect(self._animate_sidebar)
        self.theme.changed.connect(self.restore_sidebar_width)
        self.restore_sidebar_width()

    def createHandle(self):
        return CdwSidebarSplitterHandle(self.orientation(), self, theme=getattr(self, "theme", None))

    def _remember_width(self, *_):
        if not self._restoring and not self.motion_running:
            self.sidebar.remember_expanded_width(self.sizes()[0])

    @property
    def motion_running(self):
        return self._width_animation is not None and self._width_animation.state() == QAbstractAnimation.Running

    def _animate_sidebar(self, *_):
        self._width_animation.stop()
        rule = self.theme.current.motion(MotionRole.SIDEBAR)
        start = self.sizes()[0]
        target = self.sidebar.preferred_width()
        if not self.isVisible() or rule.duration_ms <= 0 or start == target:
            self.restore_sidebar_width()
            return
        self.handle(1).setEnabled(False)
        self.handle(1).setCursor(Qt.ArrowCursor)
        self._width_animation.setDuration(rule.duration_ms)
        self._width_animation.setEasingCurve(QtMotion.easing_curve(rule.easing))
        self._width_animation.setStartValue(float(start))
        self._width_animation.setEndValue(float(target))
        self._width_animation.start()

    def _apply_animated_width(self, value):
        if self._restoring:
            return
        self._restoring = True
        try:
            width = round(value)
            self.setSizes([width, max(0, self.width() - self.handleWidth() - width)])
        finally:
            self._restoring = False

    def restore_sidebar_width(self, *_):
        if self.count() < 2 or self._restoring:
            return
        self._restoring = True
        try:
            if self._width_animation is not None:
                self._width_animation.stop()
            self.sidebar.finish_transition()
            width = self.sidebar.preferred_width()
            self.setSizes([width, max(0, self.width() - self.handleWidth() - width)])
            self.handle(1).setEnabled(not self.sidebar.collapsed)
            self.handle(1).setCursor(Qt.ArrowCursor if self.sidebar.collapsed else Qt.SplitHCursor)
        finally:
            self._restoring = False

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.restore_sidebar_width()

    def hideEvent(self, event):
        self.restore_sidebar_width()
        super().hideEvent(event)


class CdwStatusBar(StyledWidgetMixin, QStatusBar):
    def __init__(self, *args, theme=None, **kwargs):
        super().__init__(*args, **kwargs)
        self._bind_theme(theme)


class CdwLogBar(CdwStatusBar):
    """A one-line status surface activated anywhere by mouse or keyboard."""

    activated = Signal()
    ACTIVATION_KEYS = frozenset((Qt.Key_Return, Qt.Key_Enter, Qt.Key_Space))

    def __init__(self, text="", parent=None, *, theme=None):
        super().__init__(parent, theme=theme)
        self._pressed = False
        self.setProperty("cdwClickable", True)
        self.setCursor(Qt.PointingHandCursor)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setSizeGripEnabled(False)
        self.message_label = CdwLabel(text, self, theme=self.theme)
        self.message_label.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.message_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.addWidget(self.message_label, 1)

    def apply_style(self, style):
        super().apply_style(style)
        self.setFixedHeight(QFontMetrics(self.font()).height() + 2 * style.metric("log_padding_y") + style.metric("border"))
        self.layout().setContentsMargins(style.metric("padding_x"), 0, style.metric("padding_x"), 0)

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self._pressed = True
            self.setFocus(Qt.MouseFocusReason)
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.LeftButton:
            activate = self._pressed and self.rect().contains(event.position().toPoint())
            self._pressed = False
            event.accept()
            if activate:
                self.activated.emit()
            return
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event):
        if event.key() in self.ACTIVATION_KEYS:
            if not event.isAutoRepeat():
                self.activated.emit()
            event.accept()
            return
        super().keyPressEvent(event)


class CdwDivider(CdwWidget):
    """A static separator using the same gutter and line as section splitters."""

    def __init__(self, orientation=Qt.Horizontal, parent=None, *, theme=None, inset=True):
        self.orientation = orientation
        self._padding_metric = "section_padding" if inset else "zero"
        super().__init__(parent, theme=theme)

    def apply_style(self, style):
        super().apply_style(style)
        if self.orientation == Qt.Horizontal:
            self.setFixedHeight(style.metric("section_gap"))
        else:
            self.setFixedWidth(style.metric("section_gap"))
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        _paint_divider(painter, self.rect(), self.orientation, self.theme.current, padding_metric=self._padding_metric)
        painter.end()


class CdwSectionGroup(CdwWidget):
    """Arrange regions and insert a divider only between neighboring regions."""

    def __init__(self, orientation=Qt.Vertical, parent=None, *, theme=None, inset=False):
        super().__init__(parent, theme=theme)
        self.orientation = orientation
        self.inset = inset
        layout_type = CdwVBoxLayout if orientation == Qt.Vertical else CdwHBoxLayout
        # Vertical sections already get their full gap from the divider.
        role = LayoutRole.FLUSH if inset or orientation == Qt.Vertical else LayoutRole.ROW
        self.content = layout_type(self, role=role, theme=self.theme)

    def add_section(self, widget, stretch=0):
        if self.content.count():
            orientation = Qt.Horizontal if self.orientation == Qt.Vertical else Qt.Vertical
            self.content.addWidget(CdwDivider(orientation, theme=self.theme, inset=self.inset))
        self.content.addWidget(widget, stretch)


class CdwHeaderActions(CdwHBoxLayout):
    """Keep five action slots. Only replace the fifth when a sixth is added."""

    MAX_BUTTONS = 5

    def __init__(self, *args, more_type=CdwIconButton, **kwargs):
        super().__init__(*args, **kwargs)
        self._more_type = more_type
        self._buttons = []
        self.more_button = None
        self.menu = None

    def addWidget(self, widget, *args, **kwargs):
        if not isinstance(widget, CdwButton):
            return super().addWidget(widget, *args, **kwargs)
        self._buttons.append(widget)
        if len(self._buttons) <= self.MAX_BUTTONS:
            return super().addWidget(widget, *args, **kwargs)
        if self.more_button is None:
            previous = self._buttons[self.MAX_BUTTONS - 1]
            self.removeWidget(previous)
            previous.hide()
            self.more_button = self._more_type(tr("common.more"), icon=IconName.MORE,
                                               variant=ButtonVariant.TOOL, theme=self.theme)
            super().addWidget(self.more_button)
            self.menu = CdwHeaderMenu(self.more_button, theme=self.theme)
            self.more_button.clicked.connect(self._open_menu)
        widget.setParent(self.parentWidget())
        widget.hide()

    def _open_menu(self):
        # Selection and theme can change between openings. Reuse each original
        # button's click path, including confirmations and disabled states.
        self.menu.clear()
        for button in self._buttons[self.MAX_BUTTONS - 1:]:
            label = button.text() or button.accessibleName() or button.toolTip()
            action = self.menu.addAction(button.icon(), label)
            action.setEnabled(button.isEnabled())
            action.triggered.connect(button.click)
        self.menu.open_below()


class CdwSectionHeader(CdwHeaderActions):
    """Main content headings preserve the standard appearance of their actions."""

    def __init__(self, title, *, theme):
        super().__init__(role=LayoutRole.ROW, theme=theme)
        self.heading = CdwSectionHeading(title, theme=theme)
        self.heading.setWordWrap(True)
        self.addWidget(self.heading, 1)


class CdwSection(CdwWidget):
    """Pages already provide their outer margin. Standalone sections can request an inset."""

    def __init__(self, title, parent=None, *, theme=None, inset=False):
        super().__init__(parent, theme=theme, surface="section")
        role = LayoutRole.SECTION if inset else LayoutRole.ROW
        self.content = CdwVBoxLayout(self, role=role, theme=self.theme)
        self.header = CdwSectionHeader(title, theme=self.theme)
        self.heading = self.header.heading
        self.content.addLayout(self.header)


class CdwTitleArea(CdwWidget):
    """A page or panel title, description and optional right-side actions."""

    def __init__(self, title, subtitle="", parent=None, *, eyebrow=None,
                 title_role=TextRole.HEADING, subtitle_role=TextRole.MUTED, theme=None):
        super().__init__(parent, theme=theme, surface="section")
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Maximum)
        self.content = CdwVBoxLayout(self, role=LayoutRole.TITLE, theme=self.theme)
        if eyebrow:
            self.content.addWidget(CdwLabel(eyebrow, role=TextRole.EYEBROW, theme=self.theme))
        self.header = CdwHeaderActions(theme=self.theme)
        self.heading = CdwLabel(title, role=title_role, theme=self.theme)
        self.heading.setWordWrap(True)
        self.header.addWidget(self.heading, 1)
        self.content.addLayout(self.header)
        self.description = CdwLabel(subtitle, role=subtitle_role, theme=self.theme)
        self.description.setWordWrap(True)
        if not subtitle:
            self.description.hide()
        self.content.addWidget(self.description)


class CdwDialogButtonBox(StyledWidgetMixin, QDialogButtonBox):
    def __init__(self, parent=None, *, theme=None):
        super().__init__(parent)
        self._bind_theme(theme)

    def apply_style(self, style):
        super().apply_style(style)
        # Qt owns the button-box layout, while CDW owns its action-row gap.
        self.layout().setSpacing(style.layout(LayoutRole.ROW)[1])

    def add_action(self, text, role, *, icon=None, primary=False):
        if icon is None:
            icon = ROLE_ICONS.get(role)
        button = CdwButton(text, icon=icon, variant=ButtonVariant.PRIMARY if primary else ButtonVariant.SECONDARY, theme=self.theme)
        self.addButton(button, role)
        return button


class DialogActionGap(CdwWidget):
    """Reserve the section gutter above dialog actions without painting a divider."""

    def apply_style(self, style):
        super().apply_style(style)
        self.setFixedHeight(style.metric("section_gap"))


class OptionButtons(CdwDialogButtonBox):
    """Keep the primary action on the right on every desktop platform."""

    def __init__(self, parent, cancel, *, theme):
        super().__init__(parent, theme=theme)
        self.setProperty("cdwOptions", True)
        self.ensurePolished()
        # Qt caches the platform order before the stylesheet selector is set.
        QApplication.sendEvent(self, QEvent(QEvent.StyleChange))
        self.cancel_button = CdwButton(cancel, theme=theme)
        self.addButton(self.cancel_button, self.ButtonRole.RejectRole)


class _AlertScrollArea(CdwDialogScrollArea):
    def heightForWidth(self, width):
        height = super().heightForWidth(width)
        # A single long path or SQL literal needs room for the horizontal bar.
        if self.widget() and self.widget().minimumSizeHint().width() > width:
            height += self.horizontalScrollBar().sizeHint().height()
        return height

    def minimumSizeHint(self):
        hint = super().minimumSizeHint()
        if self.widget():
            hint.setHeight(min(hint.height(), self.widget().minimumSizeHint().height()))
        return hint


class CdwAlertDialog(CdwDialog):
    """Compact header, scrollable body and pinned, explicitly ordered actions."""

    DIALOG_SIZE = DialogSize.ALERT

    def __init__(self, parent=None, *, theme=None, action: Confirmation | None = None, warning=False):
        super().__init__(parent, theme=theme, alert=True)
        self._warning = warning or action is not None
        layout = CdwVBoxLayout(self, role=LayoutRole.ALERT, theme=self.theme)
        self.alert_header = CdwWidget(theme=self.theme)
        row = CdwHBoxLayout(self.alert_header, role=LayoutRole.ROW, theme=self.theme)
        self.icon_label = CdwLabel(theme=self.theme)
        row.addWidget(self.icon_label, 0, Qt.AlignVCenter)
        self.heading = CdwLabel(role=TextRole.EDITOR_TITLE, theme=self.theme)
        self.heading.setWordWrap(True)
        row.addWidget(self.heading, 1)
        layout.addWidget(self.alert_header)
        self.windowTitleChanged.connect(self._set_heading)
        self._set_heading(self.windowTitle())
        self._set_symbol(self.theme.current)
        self.theme.changed.connect(self._set_symbol)
        self.form_scroll = _AlertScrollArea(theme=self.theme)
        layout.addWidget(self.form_scroll, 1)
        layout.addWidget(DialogActionGap(theme=self.theme))

        variant = ButtonVariant.PRIMARY
        if action:
            self.setWindowTitle(action.title)
            self.buttons = OptionButtons(self, action.cancel, theme=self.theme)
            self.buttons.rejected.connect(self.reject)
            caption, icon = action.label, action.icon
            if action.destructive:
                variant = ButtonVariant.DANGER
        else:
            self.buttons = CdwDialogButtonBox(self, theme=self.theme)
            caption = tr("common.ok") if warning else tr("common.close")
            icon = IconName.CHECK if warning else IconName.CLOSE
        self.submit_button = CdwButton(caption, icon=icon, variant=variant, theme=self.theme)
        self.submit_button.setAutoDefault(False)
        self.buttons.addButton(self.submit_button, self.buttons.ButtonRole.AcceptRole)
        self.buttons.accepted.connect(self.accept)
        layout.addWidget(self.buttons)
        default = self.buttons.cancel_button if action else self.submit_button
        default.setDefault(True)
        default.setFocus()

    def paintEvent(self, event):
        style = self.theme.current
        stroke = style.metric("border")
        radius = style.metric("radius")
        inset = stroke / 2
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setBrush(QColor(style.colors["surface"]))
        painter.setPen(QPen(QColor(style.colors["border"]), stroke))
        painter.drawRoundedRect(QRectF(self.rect()).adjusted(inset, inset, -inset, -inset), radius, radius)
        painter.end()

    def _set_heading(self, title):
        self.heading.setText(title)
        self.alert_header.setVisible(bool(title))

    def _set_symbol(self, style):
        icon, color = (IconName.WARNING, "error") if self._warning else (IconName.INFO, "accent")
        size = style.metric("nav_icon")
        self.icon_label.setPixmap(self.theme.icons.icon(icon, style.colors[color]).pixmap(size, size))


class CdwMessageBox(CdwAlertDialog):
    Yes, No = QMessageBox.Yes, QMessageBox.No
    Action = MessageAction

    def __init__(self, parent=None, *, theme=None, action=None, warning=False):
        super().__init__(parent, theme=theme, action=action, warning=warning)
        self.message = CdwLabel(role=TextRole.MUTED, theme=self.theme)
        self.message.setWordWrap(True)
        self.message.setAlignment(Qt.AlignLeft | Qt.AlignTop)
        self.message.setTextInteractionFlags(Qt.TextSelectableByMouse | Qt.TextSelectableByKeyboard)
        self.form_scroll.setWidget(self.message)

    def setText(self, text):
        self.message.setText(text)
        self.layout().invalidate()

    @classmethod
    def warning(cls, parent, title, text):
        box = cls(parent, warning=True)
        box.setWindowTitle(title)
        box.setText(text)
        box.exec()
        box.deleteLater()

    @classmethod
    def confirm_overwrite(cls, parent, path):
        prompt = tr("alert.overwrite_body").format(path=path)
        return cls.question(parent, MessageAction.OVERWRITE, prompt) == cls.Yes

    @classmethod
    def question(cls, parent, action: Confirmation, text):
        box = cls(parent, action=action)
        box.setText(text)
        result = box.exec()
        box.deleteLater()
        return cls.Yes if result == QDialog.Accepted else cls.No


class CdwMenu(StyledWidgetMixin, QMenu):
    def __init__(self, *args, theme=None, **kwargs):
        super().__init__(*args, **kwargs)
        self._bind_theme(theme)


class CdwCommandMenu(CdwMenu):
    """Framed menu with theme-aware icons for each command."""

    def __init__(self, parent, *, theme):
        super().__init__(parent, theme=theme)
        self.setProperty("cdwCommandMenu", True)
        self._icons = {}
        self.theme.changed.connect(self._refresh_icons)

    def add_command(self, label, icon, callback=None, *, rotation=0):
        action = self.addAction(label)
        if callback is not None:
            action.triggered.connect(callback)
        self._icons[action] = (icon, rotation)
        action.enabledChanged.connect(self._command_changed)
        self._refresh_command(action)
        return action

    def _command_changed(self, *_):
        self._refresh_command(self.sender())

    def _refresh_command(self, action):
        icon, rotation = self._icons[action]
        color = self.theme.current.colors["text" if action.isEnabled() else "header_disabled"]
        action.setIcon(self.theme.icons.icon(icon, color, rotation=rotation))

    def _refresh_icons(self, *_):
        for action in self._icons:
            self._refresh_command(action)


class CdwHeaderMenu(CdwCommandMenu):
    """Right-align grouped commands and overflow menus with their header button."""

    def open_below(self):
        button = self.parentWidget()
        anchor = button.rect().bottomRight()
        anchor.setX(anchor.x() + 1 - self.sizeHint().width())
        anchor.setY(button.height() + self.theme.current.metric("header_gap"))
        self.popup(button.mapToGlobal(anchor))


class CdwColorDialog(StyledWidgetMixin, QColorDialog):
    def __init__(self, color, parent=None, *, theme=None):
        super().__init__(color, parent)
        self.setOption(QColorDialog.DontUseNativeDialog, True)
        self._bind_theme(theme)
        self.window_chrome = install_window_chrome(self, self.theme, dialog=True)
        self.dialog_sizer = DialogSizer(self, DialogSize.LARGE)
        from cdw.ui.design.spin_controls import install_native_spin_controls

        install_native_spin_controls(self, self.theme)


class CdwFileDialog(StyledWidgetMixin, QFileDialog):
    def __init__(self, *args, theme=None, **kwargs):
        super().__init__(*args, **kwargs)
        self._confirm_overwrite = False
        self.setOption(QFileDialog.DontUseNativeDialog, True)
        self._details = self.findChild(QTreeView, "treeView")
        if self._details is not None:
            header = self._details.header()
            header.setStretchLastSection(False)
            header.setSectionResizeMode(0, QHeaderView.Stretch)
        self._bind_theme(theme)
        self.window_chrome = install_window_chrome(self, self.theme, dialog=True)
        self.dialog_sizer = DialogSizer(self, DialogSize.LARGE)

    def apply_style(self, style):
        super().apply_style(style)
        margin = style.metric("padding_x")
        self.layout().setContentsMargins(margin, margin, margin, margin)
        self.layout().setSpacing(style.metric("gap_small"))
        if self._details is None:
            return
        header = self._details.header()
        metrics = self.fontMetrics()
        # Leave the size, type and date columns resizable. Let the filename
        # consume the remaining space, including when the directory is empty.
        for index, chars in ((1, 10), (2, 16), (3, 19)):
            minimum = metrics.horizontalAdvance("0" * chars) + margin
            if header.sectionSize(index) < minimum and not header.isSectionHidden(index):
                header.resizeSection(index, minimum)

    @classmethod
    def getExistingDirectory(cls, parent=None, caption="", directory=""):
        dialog = cls(parent, caption, directory)
        dialog.setFileMode(QFileDialog.Directory)
        dialog.setOption(QFileDialog.ShowDirsOnly, True)
        try:
            return dialog.selectedFiles()[0] if dialog.exec() == QDialog.Accepted else ""
        finally:
            dialog.deleteLater()

    @classmethod
    def getOpenFileName(cls, parent=None, caption="", directory="", filter=""):
        dialog = cls(parent, caption, directory, filter)
        dialog.setFileMode(QFileDialog.ExistingFile)
        return dialog._pick_file()

    @classmethod
    def getSaveFileName(cls, parent=None, caption="", directory="", filter="", *, confirm_overwrite=True):
        dialog = cls(parent, caption, directory, filter)
        dialog.setAcceptMode(QFileDialog.AcceptSave)
        dialog.setOption(QFileDialog.DontConfirmOverwrite, True)
        dialog._confirm_overwrite = confirm_overwrite
        return dialog._pick_file()

    def accept(self):
        if self._confirm_overwrite:
            paths = self.selectedFiles()
            if paths and QFileInfo(paths[0]).isFile() and not CdwMessageBox.confirm_overwrite(self, paths[0]):
                return
        super().accept()

    def _pick_file(self):
        try:
            if self.exec() == QDialog.Accepted:
                return self.selectedFiles()[0], self.selectedNameFilter()
            return "", ""
        finally:
            self.deleteLater()
