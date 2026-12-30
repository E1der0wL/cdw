"""Attached toolbars for task SQL and the data workspace."""

from qtpy.QtCore import QRect, QRectF, Qt
from qtpy.QtGui import QColor, QPainter, QPainterPath, QPen
from qtpy.QtWidgets import QSizePolicy, QStyle, QStyleOptionButton

from cdw.i18n import tr
from cdw.ui.design.icons import IconName
from cdw.ui.design.spec import ButtonVariant, LayoutRole, TextRole
from cdw.ui.widgets import (CdwActionLineEdit, CdwButton, CdwComboBox, CdwHBoxLayout, CdwIconButton,
                            CdwLineEdit, CdwSectionHeading, CdwVBoxLayout, CdwWidget)


class _ToolbarField:
    CONTROL = False
    TEXT_ROLE = TextRole.CAPTION

    def _bind_theme(self, theme=None):
        self.setProperty("cdwOutlined", True)
        super()._bind_theme(theme)

    def apply_style(self, style):
        super().apply_style(style)
        self.setFixedHeight(max(style.metric("header_action"), self.fontMetrics().height())
                            + 4 * style.metric("border"))


class ToolbarLineEdit(_ToolbarField, CdwLineEdit):
    pass


class ToolbarActionEdit(_ToolbarField, CdwActionLineEdit):
    pass


class ToolbarComboBox(_ToolbarField, CdwComboBox):
    pass


class ToolDivider(CdwWidget):
    def __init__(self, *, theme, title_end=None):
        self._title_end = title_end
        super().__init__(theme=theme)

    def _trailing_space(self):
        end = self._title_end
        if isinstance(end, CdwIconButton):
            # The visible chevron spans two thirds of the square SVG viewport.
            chevron = round(end.iconSize().width() * 2 / 3)
            return (end.width() - chevron) // 2
        # Count the font's side bearing as padding. Ignore antialiased edges
        # covering less than a quarter pixel at the end of the title.
        path = QPainterPath()
        path.addText(0, 0, end.font(), end.text())
        return max(0, end.fontMetrics().horizontalAdvance(end.text()) - int(path.boundingRect().right() + 0.75))

    def apply_style(self, style):
        super().apply_style(style)
        gap = style.metric("gap_small")
        self._line_x = gap
        if self._title_end is not None:
            self._line_x = max(0, style.metric("padding_x") - self._trailing_space())
        self.setFixedSize(self._line_x + gap, style.metric("icon"))

    def paintEvent(self, event):
        painter = QPainter(self)
        style = self.theme.current
        painter.fillRect(self._line_x, 0, style.metric("border"), self.height(), QColor(style.colors["border"]))
        painter.end()


class ToolbarButton(CdwButton):
    """Let the label collapse before the workspace forces a wider window."""

    def __init__(self, label, icon, *, theme, menu_arrow=False):
        self.menu_arrow = menu_arrow
        super().__init__(label, icon=icon, variant=ButtonVariant.TOOL, theme=theme)
        self.setAccessibleName(label)
        self.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)

    def minimumSizeHint(self):
        size = super().minimumSizeHint()
        size.setWidth(self.square_extent(self.theme.current))
        return size

    def sizeHint(self):
        size = super().sizeHint()
        if self.menu_arrow:
            size.setWidth(size.width() + self.theme.current.metric("spin_icon"))
        return size

    def paintEvent(self, event):
        option = QStyleOptionButton()
        self.initStyleOption(option)
        painter = QPainter(self)
        self.style().drawControl(QStyle.CE_PushButtonBevel, option, painter, self)
        compact = self.width() < self.sizeHint().width()
        if compact:
            option.text = ""
        elif self.menu_arrow:
            style = self.theme.current
            size = style.metric("spin_icon")
            option.rect.adjust(0, 0, -size, 0)
            rect = QRect(self.width() - size - style.metric("tool_padding"), (self.height() - size) // 2, size, size)
            color = style.button_colors(self.variant, self.visual_state)[1]
            self.theme.icons.icon(IconName.CHEVRON_DOWN, color).paint(painter, rect)
        self.style().drawControl(QStyle.CE_PushButtonLabel, option, painter, self)
        painter.end()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.setToolTip(self.text() if self.width() < self.sizeHint().width() else "")


class AttachedToolbar(CdwWidget):
    def __init__(self, title, *, theme, fold_button=None, stacked=False):
        super().__init__(theme=theme)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        if stacked:
            self.stack = CdwVBoxLayout(self, role=LayoutRole.TOOLBAR_SPACED, theme=theme)
            self.row = CdwHBoxLayout(role=LayoutRole.FLUSH, theme=theme)
            self.stack.addLayout(self.row)
        else:
            self.row = CdwHBoxLayout(self, role=LayoutRole.TOOLBAR, theme=theme)
        self.heading = CdwSectionHeading(title, theme=theme)
        self.row.addWidget(self.heading)
        if fold_button is not None:
            self.row.addWidget(fold_button)
        self.title_divider = ToolDivider(theme=theme, title_end=fold_button or self.heading)
        self.row.addWidget(self.title_divider)

    def add_divider(self):
        self.row.addWidget(ToolDivider(theme=self.theme))

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        style = self.theme.current
        width = style.metric("border")
        radius = style.metric("radius")
        border = QColor(style.colors["border"])
        painter.setPen(QPen(border, width))
        painter.setBrush(QColor(style.colors["subtle"]))
        # Clip the bottom corners where the editor or tab strip continues the frame.
        rect = QRectF(self.rect()).adjusted(width / 2, width / 2, -width / 2, radius)
        painter.drawRoundedRect(rect, radius, radius)
        painter.fillRect(0, self.height() - width, self.width(), width, border)
        painter.end()


class WorkspaceToolbar(AttachedToolbar):
    def __init__(self, *, theme):
        super().__init__(tr("ui.pages.sql.text.workspace"), theme=theme, stacked=True)
        row = self.row
        options = dict(variant=ButtonVariant.TOOL, theme=theme)
        self.new_button = CdwIconButton(tr("sheet.new"), icon=IconName.ADD, **options)
        row.addWidget(self.new_button)
        self.undo_button = CdwIconButton(tr("data.undo"), icon=IconName.UNDO, **options)
        self.redo_button = CdwIconButton(tr("data.redo"), icon=IconName.REDO, **options)
        self.clear_view_button = CdwIconButton(tr("data.clear_filters_sort"), icon=IconName.CLEAR_FILTERS, **options)
        self.find_button = CdwIconButton(tr("sheet.search"), icon=IconName.SEARCH, **options)
        self.find_button.setCheckable(True)
        self.menu_button = CdwIconButton(tr("data.edit_menu"), icon=IconName.MORE, **options)
        for button in (self.undo_button, self.redo_button, self.clear_view_button, self.find_button, self.menu_button):
            row.addWidget(button)
        self.spacer_index = row.count()
        row.addStretch(1)
        self.share_button = ToolbarButton(tr("ui.pages.sql.text.share"), IconName.SHARE, theme=theme, menu_arrow=True)
        self.task_button = ToolbarButton(tr("pages.tasks.title"), IconName.TASKS, theme=theme)
        self.database_button = ToolbarButton(tr("dbfile.upload"), IconName.DATABASE, theme=theme)
        row.addWidget(self.share_button)
        self.output_divider = ToolDivider(theme=theme)
        row.addWidget(self.output_divider)
        row.addWidget(self.task_button)
        row.addWidget(self.database_button)

    def show_properties(self, active):
        for widget in (self.new_button, self.clear_view_button, self.find_button, self.menu_button,
                       self.share_button, self.output_divider, self.task_button, self.database_button):
            widget.setVisible(not active)
        self.row.setStretch(self.spacer_index, 0 if active else 1)
