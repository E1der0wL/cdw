"""Attached toolbars for task SQL and the data workspace."""

from qtpy.QtCore import QEvent, QRect, QRectF, Qt
from qtpy.QtGui import QColor, QPainter, QPainterPath, QPen
from qtpy.QtWidgets import QSizePolicy, QSpacerItem, QStyle, QStyleOptionButton

from cdw.i18n import tr
from cdw.ui.design.icons import IconName
from cdw.ui.design.spec import ButtonVariant, LayoutRole, TextRole
from cdw.ui.widgets import (CdwActionLineEdit, CdwButton, CdwComboBox, CdwFieldButton, CdwHBoxLayout, CdwIconButton,
                            CdwLabel, CdwLineEdit, CdwSectionHeading, CdwWidget)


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


class ToolbarFieldButton(_ToolbarField, CdwFieldButton):
    def apply_style(self, style):
        super().apply_style(style)
        self.setFixedWidth(self.minimumHeight())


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


class Toolbar(CdwWidget):
    """One scaled row, with extra space only for oversized fonts or expanded controls."""

    def __init__(self, *, theme, role=LayoutRole.TOOLBAR_SPACED, surface=None):
        super().__init__(theme=theme, surface=surface)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.row = CdwHBoxLayout(self, role=role, theme=self.theme)

    def apply_style(self, style):
        super().apply_style(style)
        height = style.metric("toolbar_height")
        # Round the overall row once, so fractional scales keep every bar aligned.
        control = self.control_height(style)
        space = max(2 * style.metric("border"), height - control)
        self.setContentsMargins(0, space // 2, 0, space - space // 2)
        self.setMinimumHeight(control + space)


class AttachedToolbar(Toolbar):
    attached = True

    def __init__(self, title, *, theme, fold_button=None):
        super().__init__(theme=theme, role=LayoutRole.TOOLBAR)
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
        # Clip only where a visible editor or tab strip continues the frame.
        bottom = radius if self.attached else -width / 2
        rect = QRectF(self.rect()).adjusted(width / 2, width / 2, -width / 2, bottom)
        painter.drawRoundedRect(rect, radius, radius)
        if self.attached:
            painter.fillRect(0, self.height() - width, self.width(), width, border)
        painter.end()


class PreviewToolbar(AttachedToolbar):
    def __init__(self, title, *, theme):
        super().__init__(title, theme=theme)
        # Occupy the full height reserved by Qt when the status wraps.
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        self.controls = CdwHBoxLayout(role=LayoutRole.ROW, theme=theme)
        self.status = CdwLabel(role=TextRole.MUTED, theme=theme)
        self.status.setWordWrap(True)
        self.controls.addWidget(self.status, 1)
        self.row.addLayout(self.controls, 1)


class SearchToolbar(AttachedToolbar):
    """Keep Find on the first line and give it priority when space is limited."""

    _find = None
    _primary = None
    _outputs = None

    def __init__(self, title, *, theme):
        super().__init__(title, theme=theme)
        self.strip = self.row
        # Pin the title and its divider to the first row when Replace opens.
        title_row = CdwHBoxLayout(role=LayoutRole.FLUSH, theme=theme)
        for widget in (self.heading, self.title_divider):
            self.strip.removeWidget(widget)
            title_row.addWidget(widget)
        title_row.setAlignment(Qt.AlignTop)
        self.strip.addLayout(title_row)
        # Absorb spare width when the action group collapses, keeping the divider by the title.
        self.strip.addStretch()
        self._tools = CdwWidget(theme=theme)
        self.strip.addWidget(self._tools, 1, Qt.AlignTop)
        self.row = CdwHBoxLayout(self._tools, role=LayoutRole.FLUSH, theme=theme)

        self.properties = False
        self._launcher_height = QSpacerItem(0, 0)
        theme.changed.connect(self._size_title)
        self._size_title(theme.current)

    def _size_title(self, style):
        height = self.control_height(style)
        self.heading.setFixedHeight(height)
        self._launcher_height.changeSize(0, height, QSizePolicy.Fixed, QSizePolicy.Fixed)

    def set_find_bar(self, bar, *, before=None):
        self._find = bar
        self._primary = before
        # Find replaces the launcher at the same right edge.
        actions = self._outputs if self._outputs is not None else before
        index = self.strip.indexOf(actions) if actions is not None else self.strip.count()
        self.strip.insertWidget(index, bar, 0, Qt.AlignRight)
        self.launcher_row = CdwHBoxLayout(role=LayoutRole.FLUSH, theme=self.theme)
        self.launcher_row.setAlignment(Qt.AlignTop)
        self.launcher_row.addWidget(bar.launcher)
        bar.launcher.toggled.connect(self._sync_launcher)
        if actions is not None:
            self.find_divider = ToolDivider(theme=self.theme)
            # Keep the divider centered on the first row even with Replace expanded.
            self.launcher_row.addItem(self._launcher_height)
            self.launcher_row.addWidget(self.find_divider)
        self.strip.insertLayout(index + 1, self.launcher_row)

    def _sync_launcher(self):
        button = self._find.launcher
        button.setVisible(not self.properties and not button.isChecked())

    def minimumSizeHint(self):
        size = super().minimumSizeHint()
        if self._find is not None and not self._find.isHidden():
            # Closing Find should not move the splitter back to fit the actions.
            tools = self.heading.sizeHint().width() + self.title_divider.width() + self._tools.minimumSizeHint().width()
            if self._outputs is not None and not self.properties:
                tools += self._outputs.minimumSizeHint().width()
            minimum = max(tools + self._find.launcher.minimumWidth(), self._find.minimumSizeHint().width()) + self.launcher_row.minimumSize().width()
            if self._primary is not None:
                minimum += self._primary.minimumSizeHint().width()
            size.setWidth(minimum + self.strip.contentsMargins().left() * 2)
        return size

    def _fit_search(self):
        if self._find is None:
            return
        active = not self._find.isHidden()
        available = self.contentsRect().width() - 2 * self.strip.contentsMargins().left()
        available -= self._find.minimumSizeHint().width() + self.launcher_row.minimumSize().width()
        for group in (self._primary, self._outputs):
            if group is None:
                continue
            # Keep the right edge of Find stable before allocating space to the left tools.
            if group is self._outputs:
                fits = available >= group.minimumSizeHint().width()
                group.setVisible(not self.properties and (not active or fits))
            width = group.sizeHint().width()
            full = active and available >= width
            policy = QSizePolicy.Fixed if full else QSizePolicy.Preferred
            if group.sizePolicy().horizontalPolicy() != policy:
                group.setSizePolicy(policy, QSizePolicy.Fixed)
            available -= width if full else group.minimumSizeHint().width()
        title_width = self.heading.sizeHint().width() + self.title_divider.width()
        show_title = not active or available >= title_width
        self.heading.setVisible(show_title)
        self.title_divider.setVisible(show_title)
        remaining = available - title_width - self._tools.minimumSizeHint().width()
        self._tools.setVisible(not active or remaining >= 0)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit_search()

    def event(self, event):
        if event.type() == QEvent.LayoutRequest:
            self._fit_search()
        return super().event(event)


class _ViewSummary(CdwLabel):
    """Keep only complete counts when the search bar takes space."""
    def __init__(self, theme):
        super().__init__(role=TextRole.MUTED, theme=theme)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.parts = []
        self.hide()

    def update_counts(self, parts):
        self.parts = parts
        self.setAccessibleName(" · ".join(parts))
        self.setVisible(bool(parts))
        self._fit()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit()

    def _fit(self):
        text = ""
        for part in self.parts:
            candidate = f"{text}  ·  {part}" if text else part
            if self.fontMetrics().horizontalAdvance(candidate) > self.contentsRect().width():
                break
            text = candidate
        self.setText(text)


class WorkspaceToolbar(SearchToolbar):
    def __init__(self, *, theme):
        super().__init__(tr("ui.pages.sql.text.workspace"), theme=theme)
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
        for button in (self.undo_button, self.redo_button, self.clear_view_button, self.menu_button):
            row.addWidget(button)
        self.view_summary = _ViewSummary(theme)
        row.addWidget(self.view_summary, 1)
        self.spacer_index = row.count()
        row.addStretch(1)
        self._outputs = CdwWidget(theme=theme)
        self.strip.addWidget(self._outputs, 0, Qt.AlignTop)
        row = CdwHBoxLayout(self._outputs, role=LayoutRole.FLUSH, theme=theme)
        self.share_button = ToolbarButton(tr("ui.pages.sql.text.share"), IconName.SHARE, theme=theme, menu_arrow=True)
        self.task_button = ToolbarButton(tr("pages.tasks.title"), IconName.TASKS, theme=theme, menu_arrow=True)
        self.database_button = ToolbarButton(tr("dbfile.upload"), IconName.DATABASE, theme=theme)
        row.addWidget(self.share_button)
        self.output_divider = ToolDivider(theme=theme)
        row.addWidget(self.output_divider)
        row.addWidget(self.task_button)
        self.strip.addWidget(self.database_button, 0, Qt.AlignTop)

    def show_view(self, proxy):
        parts = []
        if proxy and proxy.filter_count:
            parts.append(tr("sheet.filter_count").format(count=proxy.filter_count))
        if proxy and proxy.sort_levels:
            parts.append(tr("sheet.sort_count").format(count=len(proxy.sort_levels)))
        if proxy and proxy.filtered:
            parts.append(tr("sheet.visible_rows").format(visible=proxy.rowCount(), total=len(proxy.result.rows)))
        self.view_summary.update_counts(parts)
        self.row.setStretch(self.spacer_index, 0 if parts or self.properties else 1)

    def show_properties(self, active):
        self.properties = active
        self.database_button.setVisible(not active)
        self._sync_launcher()
        self._fit_search()
        for widget in (self.new_button, self.clear_view_button, self.find_divider, self.menu_button):
            widget.setVisible(not active)
        self.row.setStretch(self.spacer_index, 0 if active else 1)
