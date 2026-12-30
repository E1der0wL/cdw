"""Checkbox row headers for batch editing without adding a data column."""
from qtpy.QtCore import QItemSelection, QItemSelectionModel, QModelIndex, QPersistentModelIndex, QSignalBlocker, Qt
from qtpy.QtGui import QColor, QPainter
from qtpy.QtWidgets import QAbstractButton, QAbstractItemView, QHeaderView, QSizePolicy

from cdw.i18n import tr
from cdw.ui.primitives import paint_check
from cdw.ui.widgets import CdwCheckBox


class _SelectAll(CdwCheckBox):
    def hitButton(self, pos):
        return self.rect().contains(pos)

    def paintEvent(self, event):
        with QPainter(self) as painter:
            paint_check(painter, self.rect(), self.checkState(), self.theme.current,
                        enabled=self.isEnabled(), focus=self.hasFocus())

    def nextCheckState(self):
        self.setCheckState(Qt.Unchecked if self.checkState() == Qt.Checked else Qt.Checked)


class BatchRows(QHeaderView):
    """Use the table selection for both checkmarks and keyboard/range selection."""

    def __init__(self, table, *, numbered=False):
        super().__init__(Qt.Vertical, table)
        self.table = table
        self.numbered = numbered
        self.anchor = QPersistentModelIndex()
        self.setDefaultAlignment(Qt.AlignCenter)
        self.setHighlightSections(False)
        self.setSectionsClickable(False)
        old = table.verticalHeader()
        self.setMinimumSectionSize(old.minimumSectionSize())
        self.setDefaultSectionSize(old.defaultSectionSize())
        table.setVerticalHeader(self)
        table.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.show()
        corner = table.findChild(QAbstractButton, options=Qt.FindDirectChildrenOnly)
        layout = corner.layout()
        marker = layout.itemAt(0).widget()
        if not numbered:
            marker.hide()
        self.all_box = _SelectAll(theme=table.theme)
        self.all_box.setAccessibleName(tr("common.select_all"))
        self.all_box.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Expanding)
        layout.insertWidget(0, self.all_box)
        self.all_box.clicked.connect(self._toggle_all)
        table.itemSelectionChanged.connect(self.refresh)
        table.model().rowsInserted.connect(self._resize)
        table.model().rowsRemoved.connect(self._resize)
        table.theme.changed.connect(self._resize)
        self._resize()

    def _resize(self):
        style = self.table.theme.current
        self.box_width = style.metric("table_row")
        digits = str(max(self.table.rowCount(), 99))
        width = max(self.box_width, self.fontMetrics().horizontalAdvance(digits) + style.metric("gap_small"))
        self.setFixedWidth(self.box_width + (width if self.numbered else 0))
        self.all_box.setFixedWidth(self.box_width)
        self.all_box.setEnabled(self.table.rowCount() > 0)
        self.viewport().update()

    def paintSection(self, painter, rect, row):
        if not rect.isValid():
            return
        style = self.table.theme.current
        colors = style.colors
        selected = self.table.selectionModel().isRowSelected(row)
        painter.save()
        painter.fillRect(rect, QColor(colors["selection" if selected else "table_header"]))
        painter.setPen(QColor(colors["table_header_line"]))
        painter.drawLine(rect.bottomLeft(), rect.bottomRight())
        painter.drawLine(rect.topRight(), rect.bottomRight())
        area = rect.adjusted(0, 0, self.box_width - rect.width(), 0)
        paint_check(painter, area, Qt.Checked if selected else Qt.Unchecked, style, enabled=self.isEnabled())
        if self.numbered:
            painter.setPen(QColor(colors["table_header_text"]))
            painter.drawText(rect.adjusted(self.box_width, 0, 0, 0), Qt.AlignCenter, str(row + 1))
        painter.restore()

    def mousePressEvent(self, event):
        row = self.logicalIndexAt(event.position().toPoint())
        if row < 0 or event.button() != Qt.LeftButton:
            return super().mousePressEvent(event)
        table = self.table
        index = table.model().index(row, 0)
        selection = table.selectionModel()
        self.setFocus(Qt.MouseFocusReason)
        if event.modifiers() & Qt.ShiftModifier and self.anchor.isValid():
            first, last = sorted((self.anchor.row(), row))
            selection.select(QItemSelection(table.model().index(first, 0), table.model().index(last, 0)),
                             QItemSelectionModel.Select | QItemSelectionModel.Rows)
        else:
            self.anchor = QPersistentModelIndex(index)
            selection.select(index, QItemSelectionModel.Toggle | QItemSelectionModel.Rows)
        event.accept()

    def _toggle_all(self, checked):
        if checked:
            self.table.selectAll()
        else:
            self.table.clearSelection()

    def selected(self):
        return tuple(sorted(index.row() for index in self.table.selectionModel().selectedRows()))

    def refresh(self):
        n = len(self.selected())
        state = Qt.Unchecked if not n else Qt.Checked if n == self.table.rowCount() else Qt.PartiallyChecked
        self.all_box.setCheckState(state)
        self.viewport().update()

    def select(self, rows):
        selection = QItemSelection()
        model = self.table.model()
        for row in rows:
            selection.select(model.index(row, 0), model.index(row, self.table.columnCount() - 1))
        if rows:
            self.table.setCurrentCell(rows[0], 0, QItemSelectionModel.NoUpdate)
        self.table.selectionModel().select(selection, QItemSelectionModel.ClearAndSelect)
        self.refresh()

    def shift(self, rows, delta, *, first=0, values=None):
        """Move contiguous blocks once, preserving their order and persistent editors."""
        if not rows or delta not in (-1, 1) or rows[0] < first or rows[0] + delta < first or rows[-1] + delta >= self.table.rowCount():
            return False
        blocks = []
        for row in rows:
            if blocks and blocks[-1][1] == row:
                blocks[-1][1] += 1
            else:
                blocks.append([row, row + 1])
        root = QModelIndex()
        with QSignalBlocker(self.table):
            for start, end in blocks if delta < 0 else reversed(blocks):
                destination = start - 1 if delta < 0 else end + 1
                if not self.table.model().moveRows(root, start, end - start, root, destination):
                    raise RuntimeError(tr("plan.invalid"))
                if values is not None:
                    neighbor = start - 1 if delta < 0 else end
                    values.insert(end - 1 if delta < 0 else start, values.pop(neighbor))
        self.select(tuple(r + delta for r in rows))
        edge = rows[0] if delta < 0 else rows[-1]
        self.table.scrollTo(self.table.model().index(edge + delta, 0))
        return True
