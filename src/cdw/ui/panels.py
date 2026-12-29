"""Compact, collapsible sections for the table and task sidebars."""
from qtpy.QtCore import QEvent, Qt, Signal
from qtpy.QtWidgets import QSizePolicy

from cdw.i18n import tr
from cdw.ui.design.icons import IconName
from cdw.ui.design.spec import LayoutRole
from cdw.ui.widgets import (
    CdwHBoxLayout, CdwHeaderActions, CdwIconButton, CdwListTable, CdwSectionHeading, CdwSectionSplitter, CdwVBoxLayout, CdwWidget,
)


class PanelList(CdwListTable):
    def __init__(self, labels, *, theme):
        super().__init__(labels, theme=theme)
        self.setProperty("cdwPanelList", True)
        header = self.horizontalHeader()
        header.setProperty("cdwPanelHeader", True)
        header.setHighlightSections(False)
        header.style().unpolish(header)
        header.style().polish(header)
        self.set_embedded(True)
        self.setShowGrid(False)
        self.setAlternatingRowColors(False)
        self.setMouseTracking(True)

    def apply_style(self, style):
        super().apply_style(style)
        row = max(style.metric("header_action"), self.fontMetrics().height() + style.metric("header_gap"))
        self.verticalHeader().setMinimumSectionSize(row)
        self.verticalHeader().setDefaultSectionSize(row)
        self.setMinimumHeight(row * 3)


class PaneIconButton(CdwIconButton):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.set_header_action()

    def square_extent(self, style):
        return style.metric("pane_action")


class Panel(CdwWidget):
    """A standalone side panel folds horizontally, stacked panels fold vertically."""

    sideInsetChanged = Signal(int)

    def __init__(self, title, *, theme, side=False):
        super().__init__(theme=theme)
        self.title = title
        self.side = side
        layout = CdwVBoxLayout(self, role=LayoutRole.PANE_STACK if side else LayoutRole.FLUSH, theme=theme)
        column = CdwVBoxLayout(role=LayoutRole.SECTION_HEADER, theme=theme)
        layout.addLayout(column, 1)
        self.title_row = CdwHBoxLayout(role=LayoutRole.ROW, theme=theme)
        self.toggle = PaneIconButton(icon=IconName.CHEVRON_DOWN, theme=theme)
        self.toggle.clicked.connect(self._toggle)
        self.title_row.addWidget(self.toggle)
        self.heading = CdwSectionHeading(title, theme=theme)
        self.heading.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)
        self.heading.installEventFilter(self)
        self.heading.setCursor(Qt.PointingHandCursor)
        self.title_row.addWidget(self.heading, 1)
        # Hide the entire action strip on collapse, preserving each action's own visibility.
        self.actions = CdwWidget(theme=theme)
        self.actions.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Fixed)
        self.header = CdwHeaderActions(self.actions, role=LayoutRole.SECTION_HEADER,
                                       more_type=PaneIconButton, theme=theme)
        self.title_row.addWidget(self.actions)
        column.addLayout(self.title_row)
        self.body = CdwWidget(theme=theme)
        self.content = CdwVBoxLayout(self.body, role=LayoutRole.PANE_CONTENT, theme=theme)
        column.addWidget(self.body, 1)
        self._update_toggle()
        self.theme.changed.connect(self._update_toggle)

    def eventFilter(self, watched, event):
        if event.type() == QEvent.MouseButtonRelease and event.button() == Qt.LeftButton:
            self.toggle.click()
            return True
        return super().eventFilter(watched, event)

    def _toggle(self):
        self.set_expanded(self.body.isHidden())

    def set_expanded(self, expanded):
        self.body.setVisible(expanded)
        self.actions.setVisible(expanded)
        self._update_toggle()

    def _update_toggle(self):
        collapsed = self.body.isHidden()
        self.heading.setMinimumHeight(self.theme.current.metric("header_action"))
        if self.side:
            # Share the outer page margin between both ends of the folded title.
            self.side_inset = self.theme.current.metric("page_margin") // 2 if collapsed else 0
            self.title_row.setContentsMargins(0, 0, self.side_inset, 0)
            self.sideInsetChanged.emit(self.side_inset)
            # Let the splitter reclaim space while preserving its last user-set width.
            self.title_row.invalidate()
            self.setMaximumWidth(self.title_row.sizeHint().width() if collapsed else self.body.maximumWidth())
            policy = self.sizePolicy()
            policy.setHorizontalStretch(int(collapsed))
            self.setSizePolicy(policy)
        else:
            self.setMaximumHeight(self.title_row.sizeHint().height() if collapsed else self.body.maximumHeight())
        text = tr("panel.expand") if collapsed else tr("panel.fold")
        label = text.format(title=self.title)
        self.toggle.setAccessibleName(label)
        self.toggle.setToolTip(label)
        self.toggle.set_icon_rotation(270 if collapsed else 0)


class _PaneSplitter(CdwSectionSplitter):
    HANDLE_METRIC = "splitter_handle"
    DIVIDER_PADDING_METRIC = "zero"


class PanelGroup(CdwWidget):
    def __init__(self, panels, sizes, *, theme):
        super().__init__(theme=theme)
        layout = CdwVBoxLayout(self, role=LayoutRole.PANE_STACK, theme=theme)
        self.panes = _PaneSplitter(Qt.Vertical, panels[0], panels[1], sizes[:2], theme=theme)
        for panel in panels[2:]:
            self.panes.addWidget(panel)
        for index in range(len(panels)):
            self.panes.setStretchFactor(index, 1)
        self.panes.setSizes(sizes)
        layout.addWidget(self.panes, 1)
        layout.addStretch(0)
