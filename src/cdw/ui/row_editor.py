"""Selection-based row commands shared by tables and repeated form fields."""
from qtpy.QtCore import QEvent, QModelIndex, QSignalBlocker, Qt
from qtpy.QtWidgets import QHeaderView, QSizePolicy, QWidget

from cdw.i18n import tr
from cdw.ui.batch_rows import BatchRows
from cdw.ui.context_menu import bind_rows
from cdw.ui.design.icons import IconName
from cdw.ui.design.spec import ButtonVariant, LayoutRole, TextRole
from cdw.ui.widgets import CdwIconButton, CdwLabel, CdwListTable, CdwVBoxLayout, CdwWidget
from cdw.ui.workspace_toolbar import AttachedToolbar


class RowActions:
    """The same action order and enablement for single rows and selected blocks."""

    def __init__(self, layout, *, theme, add, remove, move, edit=None, title="", add_label=None, batch=False):
        def button(label, icon, callback, rotation=0):
            text = f"{title} {label}" if title else label
            widget = CdwIconButton(text, icon=icon, icon_rotation=rotation, variant=ButtonVariant.TOOL, theme=theme)
            widget.clicked.connect(lambda: callback())
            layout.addWidget(widget, 0, Qt.AlignVCenter)
            return widget

        self.add = button(add_label or tr("common.add"), IconName.ADD, add)
        self.edit = button(tr("common.edit"), IconName.EDIT, edit) if edit else None
        self.remove = button(tr("common.delete"), IconName.DELETE, remove)
        self.up = button(tr("plan.up"), IconName.CHEVRON_DOWN, lambda: move(-1), 180)
        self.down = button(tr("plan.down"), IconName.CHEVRON_DOWN, lambda: move(1))
        if batch:
            self.count = CdwLabel(role=TextRole.MUTED, theme=theme)
            layout.addWidget(self.count, 0, Qt.AlignVCenter)
            self.sync_batch((), 0)
        else:
            self.sync(-1, 0)

    def sync_batch(self, rows, count, *, removable=True, first=0):
        for control in (self.remove, self.up, self.down, self.count):
            control.setVisible(bool(rows))
        self.count.setText(tr("rows.selected").format(count=len(rows)) if rows else "")
        self.sync(rows[0] if rows else -1, count, removable=removable, first=first,
                  last=rows[-1] if rows else None)

    def sync(self, row, count, *, removable=True, first=0, last=None):
        selected = 0 <= row < count
        if self.edit:
            self.edit.setEnabled(selected)
        self.remove.setEnabled(selected and removable)
        self.up.setEnabled(selected and row > first)
        self.down.setEnabled(selected and row >= first and (row if last is None else last) < count - 1)


def move_row(table, row, delta):
    """Move native model rows so cell editors, item roles and persistent indexes follow."""
    root = QModelIndex()
    return table.model().moveRows(root, row, 1, root, row + delta + int(delta > 0))


def _track_inputs(owner, widget):
    for item in (widget, *widget.findChildren(QWidget)):
        if not item.isWindow() and item.window() == widget.window():
            item.installEventFilter(owner)


class EditableRows(CdwListTable):
    """An embedded input selects its owning row, including nested combo editors."""

    def setCellWidget(self, row, column, widget):
        super().setCellWidget(row, column, widget)
        _track_inputs(self, widget)

    def first_movable(self):
        return 0

    def move_current(self, delta):
        row = self.currentRow()
        target = row + delta
        first = self.first_movable()
        if row < first or not first <= target < self.rowCount():
            return
        if move_row(self, row, delta):
            self.setCurrentCell(target, self.currentColumn())
            self.scrollTo(self.currentIndex())

    def eventFilter(self, watched, event):
        if event.type() in (QEvent.FocusIn, QEvent.MouseButtonPress) and self.viewport().isAncestorOf(watched):
            index = self.indexAt(watched.mapTo(self.viewport(), watched.rect().center()))
            if index.isValid() and index.row() != self.currentRow():
                self.setCurrentIndex(index)
        return super().eventFilter(watched, event)


class _FieldTable(EditableRows):
    """Grow with short lists and scroll within the editor for longer lists."""
    VISIBLE_ROWS = 4

    def __init__(self, headers, *, theme, batch):
        super().__init__(headers, theme=theme)
        self.batch = BatchRows(self) if batch else None
        self.setProperty("cdwAttached", True)
        self.setProperty("cdwMapping", True)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.horizontalHeader().setVisible(len(headers) > 1)
        self.verticalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
        self.verticalHeader().sectionResized.connect(self.updateGeometry)
        self.verticalHeader().sectionCountChanged.connect(self.updateGeometry)

    def fit_columns(self, *, fill_column=None):
        header = self.horizontalHeader()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(QHeaderView.Stretch)

    def apply_style(self, style):
        super().apply_style(style)
        self.setMinimumHeight(0)

    def sizeHint(self):
        size = super().sizeHint()
        header = self.horizontalHeader()
        height = 0 if header.isHidden() else header.sizeHint().height()
        rows = min(self.VISIBLE_ROWS, self.rowCount())
        margins = self.contentsMargins()
        size.setHeight(height + sum(self.rowHeight(i) for i in range(rows)) + margins.top() + margins.bottom())
        return size

    def minimumSizeHint(self):
        size = super().minimumSizeHint()
        size.setHeight(self.sizeHint().height())
        return size


class RowEditor(CdwWidget):
    """Full-width toolbar and editable rows for repeated fields in a form."""

    minimum_rows = 0

    def __init__(self, *, theme, title, headers, batch=False):
        self._preceding_gap = None
        super().__init__(theme=theme)
        self.rows = []
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        layout = CdwVBoxLayout(self, role=LayoutRole.FLUSH, theme=theme)
        self.toolbar = AttachedToolbar(title, theme=theme)
        self.table = _FieldTable(headers, theme=theme, batch=batch)
        self.table.setAccessibleName(title)
        layout.addWidget(self.toolbar)
        layout.addWidget(self.table)
        self.actions = RowActions(self.toolbar.row, theme=theme, title=title, add=self.append_empty,
                                  remove=self.remove_current, move=self.move_current, batch=batch)
        self.toolbar.row.addStretch()
        self.add_button = self.actions.add
        if batch:
            self.table.itemSelectionChanged.connect(self._sync)
        else:
            self.table.currentCellChanged.connect(self._sync)
        bind_rows(self.table, self._menu)

    def add_to(self, form):
        if form.rowCount():
            self._preceding_gap = "gap_small" if form.role == LayoutRole.FORM else "option_row_gap"
            self.apply_style(self.theme.current)
        form.addRow(self)

    def apply_style(self, style):
        super().apply_style(style)
        gap = style.metric("section_gap") - style.metric(self._preceding_gap) if self._preceding_gap else 0
        self.setContentsMargins(0, gap, 0, 0)

    def _menu(self, row):
        tools = self.actions
        return [tools.add, tools.up, tools.down, None, tools.remove] if row >= 0 else [tools.add]

    @property
    def current(self):
        return self.table.currentRow()

    def append_row(self, fields, value):
        index = len(self.rows)
        self.rows.append(value)
        self.table.insertRow(index)
        for column, field in enumerate(fields):
            self.table.setCellWidget(index, column, field)
        self.select(index)
        self.table.updateGeometry()

    def can_remove(self):
        return len(self.rows) > self.minimum_rows

    def _sync(self):
        if self.table.batch:
            self.table.batch.refresh()
            self.actions.sync_batch(self.table.batch.selected(), len(self.rows))
        else:
            self.actions.sync(self.current, len(self.rows), removable=self.can_remove())
        self.table.setVisible(bool(self.rows))
        self.toolbar.attached = bool(self.rows)
        self.toolbar.update()

    def select(self, index):
        if self.table.batch:
            self.table.batch.select((index,))
        else:
            self.table.setCurrentCell(index, 0)
        self._sync()

    def remove_current(self):
        if self.table.batch:
            with QSignalBlocker(self.table):
                for i in reversed(self.table.batch.selected()):
                    self.rows.pop(i)
                    self.table.removeRow(i)
                self.table.clearSelection()
            self._sync()
            self.rows_changed()
            return
        i = self.current
        if i < 0 or not self.can_remove():
            return
        self.rows.pop(i)
        self.table.removeRow(i)
        if self.rows:
            self.select(min(i, len(self.rows) - 1))
        else:
            self._sync()
        self.rows_changed()

    def move_current(self, delta):
        if self.table.batch:
            batch = self.table.batch
            if batch.shift(batch.selected(), delta, values=self.rows):
                self._sync()
                self.rows_changed()
            return
        i, target = self.current, self.current + delta
        if i < 0 or not 0 <= target < len(self.rows):
            return
        self.table.move_current(delta)
        if self.current == target:
            self.rows.insert(target, self.rows.pop(i))
            self._sync()
            self.rows_changed()

    def rows_changed(self):
        pass

    def reveal_last_row(self):
        self.table.scrollToBottom()
