"""Attached toolbars for task SQL and the data workspace."""

from qtpy.QtCore import QRect, QRectF, Qt
from qtpy.QtGui import QColor, QPainter, QPen
from qtpy.QtWidgets import QSizePolicy, QStyle, QStyleOptionButton

from cdw.i18n import tr
from cdw.ui.design.icons import IconName
from cdw.ui.design.spec import ButtonVariant, LayoutRole, TextRole
from cdw.ui.widgets import CdwButton, CdwHBoxLayout, CdwIconButton, CdwLabel, CdwWidget


class AccentToolButton(CdwIconButton):
    def _refresh_icon(self, *_):
        if self.isEnabled():
            self.setIcon(self.theme.icons.icon(self.icon_name, self.theme.current.colors["accent"]))
        else:
            super()._refresh_icon()


class _ToolDivider(CdwWidget):
    def apply_style(self, style):
        super().apply_style(style)
        self.setFixedSize(style.metric("gap_small") * 2, style.metric("icon"))

    def paintEvent(self, event):
        painter = QPainter(self)
        style = self.theme.current
        painter.fillRect(self.width() // 2, 0, style.metric("border"), self.height(), QColor(style.colors["border"]))
        painter.end()


class _OutputButton(CdwButton):
    """Let the label collapse before the workspace forces a wider window."""

    def __init__(self, label, icon, *, theme):
        self.menu_arrow = icon == IconName.SHARE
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
    def __init__(self, title, *, theme):
        super().__init__(theme=theme)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.row = CdwHBoxLayout(self, role=LayoutRole.TOOLBAR, theme=theme)
        self.heading = CdwLabel(title, role=TextRole.SECTION_HEADING, theme=theme)
        self.row.addWidget(self.heading)
        self.add_divider()

    def add_divider(self):
        self.row.addWidget(_ToolDivider(theme=self.theme))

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
        super().__init__(tr("ui.pages.sql.text.workspace"), theme=theme)
        row = self.row
        options = dict(variant=ButtonVariant.TOOL, theme=theme)
        self.new_button = CdwIconButton(tr("sheet.new"), icon=IconName.ADD, **options)
        row.addWidget(self.new_button)
        self.save_button = AccentToolButton(tr("ui.pages.sql.text.save_table"), icon=IconName.SAVE, **options)
        self.undo_button = CdwIconButton(tr("data.undo"), icon=IconName.UNDO, **options)
        self.redo_button = CdwIconButton(tr("data.redo"), icon=IconName.REDO, **options)
        self.menu_button = CdwIconButton(tr("data.edit_menu"), icon=IconName.CHEVRON_DOWN, **options)
        for button in (self.save_button, self.undo_button, self.redo_button, self.menu_button):
            row.addWidget(button)
        row.addStretch(1)
        self.share_button = _OutputButton(tr("ui.pages.sql.text.share"), IconName.SHARE, theme=theme)
        self.task_button = _OutputButton(tr("pages.tasks.title"), IconName.TASKS, theme=theme)
        self.database_button = _OutputButton(tr("dbfile.upload"), IconName.DATABASE, theme=theme)
        row.addWidget(self.share_button)
        self.add_divider()
        row.addWidget(self.task_button)
        row.addWidget(self.database_button)
