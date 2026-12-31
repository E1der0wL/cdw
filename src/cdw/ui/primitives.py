"""Themed building blocks shared by window frames and application widgets."""

from qtpy.QtCore import QEvent, QPoint, QRect, QRectF, QSize, Qt
from qtpy.QtGui import QColor, QFontMetrics, QIcon, QPainter, QPainterPath, QPen
from qtpy.QtWidgets import (
    QCheckBox, QFormLayout, QGridLayout, QHBoxLayout, QLabel, QPushButton, QRadioButton, QSizePolicy, QStyle,
    QStyleOptionButton, QVBoxLayout, QWidget,
)

from cdw.ui.design.icons import IconName, IconVariant
from cdw.ui.design.manager import ThemeManager
from cdw.ui.design.spec import ButtonVariant, LayoutRole, TextRole, VisualState

ICON_EVENTS = frozenset((QEvent.Enter, QEvent.Leave, QEvent.EnabledChange, QEvent.FocusIn, QEvent.FocusOut))
CONTENT_HORIZONTAL_ALIGNMENT = Qt.AlignLeft
CONTENT_ALIGNMENT = CONTENT_HORIZONTAL_ALIGNMENT | Qt.AlignVCenter


class StyledWidgetMixin:
    TEXT_ROLE = TextRole.BODY
    CONTROL = False

    def _bind_theme(self, theme=None):
        self.theme = theme or ThemeManager.current_manager()
        self.setProperty("cdwManaged", True)
        self.theme.changed.connect(self.apply_style)
        self.apply_style(self.theme.current)

    def apply_style(self, style):
        self.setFont(self.theme.font(self.TEXT_ROLE, style))
        if self.CONTROL:
            self.setMinimumHeight(self.control_height(style))
        self.updateGeometry()

    def control_height(self, style):
        content = QFontMetrics(self.font()).height()
        base = style.metric("control_height")
        required = content + 2 * (style.metric("padding_y") + style.metric("border"))
        # Grow by equal amounts above and below the text. Odd font heights
        # otherwise shift neighboring toolbar fields and dividers up a pixel.
        extra = max(0, required - base)
        return base + extra + extra % 2


class CdwWidget(StyledWidgetMixin, QWidget):
    def __init__(self, *args, theme=None, surface=None, **kwargs):
        super().__init__(*args, **kwargs)
        if surface:
            self.setProperty("cdwSurface", surface)
            self.setAttribute(Qt.WA_StyledBackground, True)
        self._bind_theme(theme)


class CdwLabel(StyledWidgetMixin, QLabel):
    def __init__(self, text="", parent=None, *, role=TextRole.BODY, padding_role=None, theme=None):
        super().__init__(text, parent)
        self.TEXT_ROLE = TextRole(role)
        self._padding_role = LayoutRole(padding_role) if padding_role is not None else None
        self.setProperty("cdwTextRole", self.TEXT_ROLE.value)
        self.setTextFormat(Qt.PlainText)
        self.setAlignment(CONTENT_ALIGNMENT)
        if self.TEXT_ROLE is TextRole.CAPTION:
            self.setWordWrap(True)
        self._bind_theme(theme)

    def apply_style(self, style):
        super().apply_style(style)
        if self._padding_role is not None:
            margins, _ = style.layout(self._padding_role)
            self.setContentsMargins(*margins)


class CdwSectionHeading(CdwLabel):
    """Center the visible glyphs without changing the title's layout or hit area."""

    def __init__(self, text, *, theme):
        super().__init__(text, role=TextRole.SECTION_HEADING, theme=theme)

    def paintEvent(self, event):
        text = self.text()
        rect = self.contentsRect()
        metrics = self.fontMetrics()
        width = metrics.horizontalAdvance(text)
        if not text or "\n" in text or (self.wordWrap() and width > rect.width()):
            return super().paintEvent(event)
        ink = metrics.tightBoundingRect(text)
        baseline = rect.top() + (rect.height() - ink.height()) // 2 - ink.top()
        x = QStyle.alignedRect(self.layoutDirection(), self.alignment(), QSize(width, rect.height()), rect).x()
        painter = QPainter(self)
        painter.setPen(self.palette().color(self.foregroundRole()))
        painter.drawText(QPoint(x, baseline), text)
        painter.end()


def paint_check(painter, rect, check, style, *, enabled, hover=False, focus=False):
    """Paint the same mark on native checkbox and item-view hit targets."""
    colors = style.colors
    size = min(rect.width(), rect.height(), style.metric("check_size"))
    if size <= 0:
        return
    box = QRectF(0, 0, size, size)
    box.moveCenter(QRectF(rect).center())
    active = check != Qt.Unchecked
    edge = "accent" if focus or hover else "control_outline"
    fill = "accent_hover" if hover else "accent"
    if not enabled:
        edge, fill = "disabled_border", "disabled_bg"
    elif active:
        edge = fill
    else:
        fill = "surface"
    painter.save()
    painter.setRenderHint(QPainter.Antialiasing)
    stroke = max(1.0, size * 0.08)
    inset = stroke / 2
    radius = style.metric("check_radius")
    painter.setBrush(QColor(colors[fill]))
    painter.setPen(QPen(QColor(colors[edge]), stroke))
    painter.drawRoundedRect(box.adjusted(inset, inset, -inset, -inset), radius, radius)
    if active:
        mark = QPainterPath()
        if check == Qt.PartiallyChecked:
            mark.moveTo(4, 8)
            mark.lineTo(12, 8)
        else:
            mark.moveTo(4, 8)
            mark.lineTo(7, 11)
            mark.lineTo(12, 5)
        painter.translate(box.topLeft())
        painter.scale(size / 16, size / 16)
        color = colors["on_accent" if enabled else "disabled_text"]
        painter.setPen(QPen(QColor(color), 2, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        painter.drawPath(mark)
    painter.restore()


class CdwCheckBox(StyledWidgetMixin, QCheckBox):
    def __init__(self, text="", *, theme=None):
        super().__init__(text)
        self._bind_theme(theme)

    def paintEvent(self, event):
        super().paintEvent(event)
        option = QStyleOptionButton()
        self.initStyleOption(option)
        area = self.style().subElementRect(QStyle.SE_CheckBoxIndicator, option, self)
        painter = QPainter(self)
        paint_check(painter, area, self.checkState(), self.theme.current,
                    enabled=self.isEnabled(), hover=self.underMouse(), focus=self.hasFocus())
        painter.end()


class CdwButton(StyledWidgetMixin, QPushButton):
    CONTROL = True
    ICON_METRIC = "icon"
    _keyboard_focus = False

    def __init__(self, text="", parent=None, *, variant=ButtonVariant.SECONDARY, icon=None, icon_rotation=0, theme=None):
        super().__init__(text, parent)
        self._header_action = False
        self.variant = ButtonVariant(variant)
        self.icon_name = IconName(icon) if icon else None
        self.icon_rotation = icon_rotation
        self.setProperty("cdwVariant", self.variant.value)
        self.setCursor(Qt.PointingHandCursor)
        if self.variant is ButtonVariant.NAVIGATION:
            self.setCheckable(True)
        self._bind_theme(theme)
        self.toggled.connect(self._refresh_icon)

    @property
    def visual_state(self):
        if not self.isEnabled():
            return VisualState.DISABLED
        if self.isChecked():
            return VisualState.SELECTED_HOVER if self.underMouse() else VisualState.SELECTED
        return VisualState.HOVER if self.underMouse() else VisualState.NORMAL

    def set_header_action(self):
        self._header_action = True
        self.setProperty("cdwHeaderAction", True)
        self.apply_style(self.theme.current)
        self.style().unpolish(self)
        self.style().polish(self)

    def apply_style(self, style):
        super().apply_style(style)
        metric = "nav_icon" if self.variant is ButtonVariant.NAVIGATION else self.ICON_METRIC
        if self._header_action:
            metric = "header_icon"
            self.setMinimumHeight(max(style.metric("header_action"), self.fontMetrics().height()
                                      + 2 * style.metric("header_padding_y")))
        self.setIconSize(self.theme.icons.button_size(self.icon_name, style, metric))
        self._refresh_icon()

    def _refresh_icon(self, *_):
        if self.icon_name is None:
            return
        style = self.theme.current
        if self._header_action:
            color = style.colors["accent_text" if self.variant is ButtonVariant.PRIMARY else "text"]
            if not self.isEnabled():
                color = style.colors["header_disabled"]
        else:
            color = style.button_colors(self.variant, self.visual_state)[1]
        variant = IconVariant.SOLID if self.isChecked() else IconVariant.OUTLINE
        self.setIcon(self.theme.icons.icon(self.icon_name, color, variant, rotation=self.icon_rotation,
                                           centered=self._header_action or self.variant == ButtonVariant.TOOL))

    def set_icon(self, icon):
        if self.icon_name != icon:
            self.icon_name = IconName(icon)
            self.apply_style(self.theme.current)

    def set_icon_rotation(self, rotation):
        self.icon_rotation = rotation
        self._refresh_icon()

    def square_extent(self, style):
        return max(self.minimumHeight(), self.iconSize().height() + 2 * style.metric("border"))

    def initStyleOption(self, option):
        super().initStyleOption(option)
        # QSS uses the hover fill for :focus. Keep Qt focus for editing and
        # shortcuts, but only draw that fill for keyboard navigation.
        if not self._keyboard_focus:
            option.state &= ~QStyle.State_HasFocus

    def event(self, event):
        kind = event.type()
        if kind == QEvent.FocusIn:
            if event.reason() not in (Qt.PopupFocusReason, Qt.ActiveWindowFocusReason):
                self._keyboard_focus = event.reason() in (Qt.TabFocusReason, Qt.BacktabFocusReason,
                                                         Qt.ShortcutFocusReason)
        elif kind == QEvent.MouseButtonPress:
            # Clicking an already tab-focused button does not send another FocusIn.
            self._keyboard_focus = False
        elif kind == QEvent.KeyPress and event.key() in (Qt.Key_Space, Qt.Key_Return, Qt.Key_Enter):
            self._keyboard_focus = True
        result = super().event(event)
        if kind in ICON_EVENTS and hasattr(self, "theme"):
            self._refresh_icon()
        return result


class CdwIconButton(CdwButton):
    """An icon control with a square footprint, optionally filling a table cell."""

    def __init__(self, label="", parent=None, *, fill_cell=False, **kwargs):
        self._fill_cell = fill_cell
        super().__init__("", parent, **kwargs)
        self.setAccessibleName(label)
        self.setToolTip(label)
        self.setAutoDefault(False)
        self.setProperty("cdwCompact", True)
        if fill_cell:
            self.setProperty("cdwCell", True)
        self.style().unpolish(self)
        self.style().polish(self)

    def apply_style(self, style):
        super().apply_style(style)
        extent = self.square_extent(style)
        if self._fill_cell:
            self.setMinimumSize(extent, extent)
        else:
            self.setFixedSize(extent, extent)

    def paintEvent(self, event):
        if not (self._header_action or self.variant == ButtonVariant.TOOL) or self.icon().isNull():
            return super().paintEvent(event)
        # Preserve Qt's focus, hover and press frame, without its integer label offsets.
        option = QStyleOptionButton()
        self.initStyleOption(option)
        option.icon = QIcon()
        painter = QPainter(self)
        self.style().drawControl(QStyle.CE_PushButton, option, painter, self)
        rect = QRect(QPoint(), self.iconSize())
        painter.translate(QRectF(self.rect()).center() - QRectF(rect).center())
        self.icon().paint(painter, rect)
        painter.end()


class StyledLayoutMixin:
    def set_role(self, role):
        self.role = LayoutRole(role)
        self.apply_style(self.theme.current)

    def _bind_layout(self, role, theme=None):
        self.role = LayoutRole(role)
        self.theme = theme or ThemeManager.current_manager()
        self.theme.changed.connect(self.apply_style)
        self.apply_style(self.theme.current)

    def apply_style(self, style):
        margins, spacing = style.layout(self.role)
        self.setContentsMargins(*margins)
        self.setSpacing(spacing)
        self.invalidate()


class CdwGridLayout(StyledLayoutMixin, QGridLayout):
    def __init__(self, *args, role=LayoutRole.CONTENT, theme=None):
        super().__init__(*args)
        self._bind_layout(role, theme)


class CdwVBoxLayout(StyledLayoutMixin, QVBoxLayout):
    def __init__(self, *args, role=LayoutRole.CONTENT, theme=None):
        super().__init__(*args)
        # Keep compact content at its natural height. Expanding children and
        # explicit stretches still consume the available height through Qt.
        self.setAlignment(Qt.AlignTop)
        self._bind_layout(role, theme)


class CdwHBoxLayout(StyledLayoutMixin, QHBoxLayout):
    def __init__(self, *args, role=LayoutRole.ROW, theme=None):
        super().__init__(*args)
        # Pack ordinary controls to the left; explicit stretches still reserve
        # the remaining width for header titles and right-side actions.
        self.setAlignment(CONTENT_HORIZONTAL_ALIGNMENT)
        self._bind_layout(role, theme)


class _IndicatorLabel(CdwLabel):
    CONTROL = True


class CdwFormLayout(StyledLayoutMixin, QFormLayout):
    def __init__(self, *args, role=LayoutRole.FORM, theme=None):
        super().__init__(*args)
        self.setFormAlignment(CONTENT_HORIZONTAL_ALIGNMENT | Qt.AlignTop)
        self.setLabelAlignment(CONTENT_ALIGNMENT)
        self.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
        self.setRowWrapPolicy(QFormLayout.WrapLongRows)
        self._bind_layout(role, theme)

    def addRow(self, *args):
        field = args[1] if len(args) == 2 else None
        if isinstance(field, CdwCheckBox):
            # Only the form's value column shares the line edit's text inset.
            field.setProperty("cdwFieldCheck", True)
        indicator = isinstance(field, (QCheckBox, QRadioButton)) and not field.text()
        if indicator:
            # A textless native button otherwise keeps its tiny fixed height at the row's top.
            field.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Preferred)
        if args and isinstance(args[0], str):
            label = _IndicatorLabel if indicator else CdwLabel
            args = (label(args[0], theme=self.theme), *args[1:])
        return super().addRow(*args)
