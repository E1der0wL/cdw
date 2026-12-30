"""The catalog panel and collapsible task sections."""
from qtpy.QtCore import QEvent, Qt
from qtpy.QtWidgets import QSizePolicy

from cdw.i18n import tr
from cdw.ui.design.icons import IconName
from cdw.ui.design.spec import LayoutRole
from cdw.ui.widgets import (
    CdwHBoxLayout, CdwHeaderActions, CdwIconButton, CdwSectionHeading, CdwSectionSplitter, CdwVBoxLayout, CdwWidget,
)


class PaneIconButton(CdwIconButton):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.set_header_action()

    def square_extent(self, style):
        return style.metric("pane_action")


class Panel(CdwWidget):
    """Only members of a panel stack can fold."""

    def __init__(self, title, *, theme, side=False):
        super().__init__(theme=theme, surface="sidePanel" if side else None)
        self.title = title
        self.side = side
        layout = CdwVBoxLayout(self, role=LayoutRole.PANE_STACK if side else LayoutRole.FLUSH, theme=theme)
        column = CdwVBoxLayout(role=LayoutRole.SECTION_HEADER, theme=theme)
        layout.addLayout(column, 1)
        self.title_row = CdwHBoxLayout(role=LayoutRole.ROW, theme=theme)
        if not side:
            self.toggle = PaneIconButton(icon=IconName.CHEVRON_DOWN, theme=theme)
            self.toggle.clicked.connect(self._toggle)
            self.title_row.addWidget(self.toggle)
        self.heading = CdwSectionHeading(title, theme=theme)
        self.heading.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)
        if not side:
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
        if self.side:
            return
        self.body.setVisible(expanded)
        self.actions.setVisible(expanded)
        self._update_toggle()

    def _update_toggle(self):
        collapsed = self.body.isHidden()
        style = self.theme.current
        self.heading.setMinimumHeight(style.metric("header_action"))
        inset = style.metric("pane_inset_x")
        stack = self.parentWidget()
        top = stack.title_inset(self, style) if isinstance(stack, _PaneSplitter) else 0
        self.title_row.setContentsMargins(inset, top, inset, 0)
        if self.side:
            return
        self.setMaximumHeight(self.title_row.sizeHint().height() if collapsed else self.body.maximumHeight())
        text = tr("panel.expand") if collapsed else tr("panel.fold")
        label = text.format(title=self.title)
        self.toggle.setAccessibleName(label)
        self.toggle.setToolTip(label)
        self.toggle.set_icon_rotation(270 if collapsed else 0)


class _PaneSplitter(CdwSectionSplitter):
    HANDLE_METRIC = "splitter_handle"
    SHOW_GRIP = False

    def title_inset(self, panel, style):
        if self.indexOf(panel) <= 0:
            return 0
        # Match the first heading's inset, counting from the painted divider.
        margins, _ = style.layout(LayoutRole.PANE_STACK)
        below_line = style.metric(self.HANDLE_METRIC) // 2 + 1
        return max(0, margins[1] - below_line)


class PanelGroup(CdwWidget):
    def __init__(self, panels, sizes, *, theme):
        super().__init__(theme=theme, surface="sidePanel")
        layout = CdwVBoxLayout(self, role=LayoutRole.PANE_STACK, theme=theme)
        self.panes = _PaneSplitter(Qt.Vertical, panels[0], panels[1], sizes[:2], theme=theme)
        for panel in panels[2:]:
            self.panes.addWidget(panel)
        for index, panel in enumerate(panels):
            self.panes.setStretchFactor(index, 1)
            panel._update_toggle()
        self.panes.setSizes(sizes)
        layout.addWidget(self.panes, 1)
        layout.addStretch(0)
