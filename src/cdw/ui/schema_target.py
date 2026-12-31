"""Database and table fields aligned with the schema grid."""
from qtpy.QtCore import Signal

from cdw.i18n import tr
from cdw.ui.design.icons import IconName
from cdw.ui.design.spec import LayoutRole
from cdw.ui.widgets import CdwLabel, CdwSectionHeading
from cdw.ui.workspace_toolbar import Toolbar, ToolbarActionEdit, ToolbarFieldButton, ToolbarLineEdit, ToolDivider


class SchemaTargetBar(Toolbar):
    browse_requested = Signal(bool)
    refresh_requested = Signal()

    def __init__(self, grid, *, theme):
        super().__init__(theme=theme, role=LayoutRole.ROW, surface="schemaBar")
        self.grid = grid
        row = self.row
        self.heading_icon = CdwLabel(theme=self.theme)
        self.theme.changed.connect(self._refresh_icon)
        self._refresh_icon(self.theme.current)
        row.addWidget(self.heading_icon)
        self.heading = CdwSectionHeading(tr("dbfile.file"), theme=self.theme)
        row.addWidget(self.heading)
        self.create_button = ToolbarFieldButton(tr("schema.create"), icon=IconName.ADD, theme=self.theme)
        self.refresh_button = ToolbarFieldButton(tr("common.refresh"), icon=IconName.REFRESH, theme=self.theme)
        self.path_edit = ToolbarActionEdit(action_text=tr("schema.open"), action_icon=IconName.FOLDER, theme=self.theme)
        self.path_edit.setAccessibleName(tr("dbfile.file"))
        self.open_button = self.path_edit.action_button
        self.path_edit.setReadOnly(True)
        self.path_edit.setPlaceholderText(tr("schema.destination"))
        row.addWidget(self.path_edit)
        row.addWidget(self.create_button)
        row.addWidget(self.refresh_button)
        self.target_divider = ToolDivider(theme=self.theme)
        row.addWidget(self.target_divider)
        self.open_button.clicked.connect(lambda: self.browse_requested.emit(False))
        self.create_button.clicked.connect(lambda: self.browse_requested.emit(True))
        self.refresh_button.clicked.connect(lambda: self.refresh_requested.emit())

        self.name_edit = ToolbarLineEdit(theme=self.theme)
        self.name_edit.setAccessibleName(tr("schema.name"))
        self.name_edit.setPlaceholderText(tr("schema.name"))
        row.addWidget(self.name_edit, 1)
        grid.horizontalHeader().geometriesChanged.connect(self._align_target)
        grid.horizontalHeader().sectionResized.connect(self._section_resized)
        theme.changed.connect(self._align_target)

    def set_existing(self, existing):
        self.open_button.setVisible(not existing)
        self.create_button.setVisible(not existing)
        self.refresh_button.setVisible(existing)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._align_target()

    def _section_resized(self, column, before, after):
        if column == self.grid.TYPE:
            self._align_target()

    def _align_target(self):
        style = self.theme.current
        border = style.metric("border")
        wide = self.width() >= style.metric("control_height") * 24
        for widget in (self.heading_icon, self.heading):
            widget.setVisible(wide)
        # Center the database icon over Select All and end the name field at the last check mark.
        check = style.metric("check_size")
        left = (self.grid.batch.box_width - (style.metric("icon") if wide else check)) // 2
        right = (self.grid.columnWidth(self.grid.INDEX) - check) // 2
        scrollbar = self.grid.verticalScrollBar()
        if scrollbar.isVisibleTo(self.grid):
            right += scrollbar.width()
        self.row.setContentsMargins(left, 0, right, 0)
        # Use the unscrolled column boundary so a horizontal pan never moves the form.
        header = self.grid.horizontalHeader()
        boundary = header.x() + header.sectionPosition(self.grid.DEFAULT) - border
        start = boundary + self.target_divider.width() // 2 + self.row.spacing()
        self.name_edit.setMaximumWidth(max(3 * style.metric("control_height"), self.grid.width() - right - start))

    def _refresh_icon(self, style):
        size = style.metric("icon")
        icon = self.theme.icons.icon(IconName.DATABASE, style.colors["muted"])
        self.heading_icon.setPixmap(icon.pixmap(size, size))
