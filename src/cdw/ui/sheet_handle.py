"""A single lightweight handle follows the current rectangular selection."""
from qtpy.QtCore import QItemSelection, QItemSelectionModel, Qt
from qtpy.QtGui import QColor, QPainter

from cdw.ui.widgets import CdwWidget


class FillHandle(CdwWidget):
    def __init__(self, view, actions):
        self.view = view
        self.actions = actions
        self.seed = None
        super().__init__(view.viewport(), theme=view.theme)
        self.setCursor(Qt.CrossCursor)
        self.setFocusPolicy(Qt.NoFocus)
        view.selectionModel().selectionChanged.connect(self.position)
        view.horizontalScrollBar().valueChanged.connect(self.position)
        view.verticalScrollBar().valueChanged.connect(self.position)
        view.horizontalHeader().sectionResized.connect(self.position)
        view.verticalHeader().sectionResized.connect(self.position)
        view.model().modelReset.connect(self.position)
        self.position()

    def apply_style(self, style):
        super().apply_style(style)
        size = max(6, style.metric("icon") // 2)
        self.setFixedSize(size, size)

    def position(self, *_):
        if self.seed:
            return
        areas = self.view.selectionModel().selection()
        if len(areas) != 1:
            self.hide()
            return
        rect = self.view.visualRect(areas[0].bottomRight())
        self.move(rect.right()-self.width()+1, rect.bottom()-self.height()+1)
        self.show()
        self.raise_()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor(self.theme.current.colors["accent"]))
        painter.end()

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            areas = self.view.selectionModel().selection()
            if len(areas) != 1:
                return
            area = areas[0]
            self.seed = area.top(), area.bottom(), area.left(), area.right()
            self.end_row = area.bottom()
            self.end_col = area.right()
            event.accept()

    def mouseMoveEvent(self, event):
        if self.seed:
            top, bottom, left, right = self.seed
            pos = self.view.viewport().mapFromGlobal(event.globalPosition().toPoint())
            if pos.y() >= self.view.viewport().height():
                bar = self.view.verticalScrollBar()
                bar.setValue(bar.value()+1)
            if pos.x() >= self.view.viewport().width():
                bar = self.view.horizontalScrollBar()
                bar.setValue(bar.value() + bar.singleStep())
            row = self.view.rowAt(min(pos.y(), self.view.viewport().height()-1))
            col = self.view.columnAt(min(pos.x(), self.view.viewport().width()-1))
            self.end_row, self.end_col = bottom, right
            if col > right and (row <= bottom or col-right > row-bottom):
                self.end_col = col
            elif pos.y() >= 0:
                self.end_row = max(bottom, row if row >= 0 else self.view.model().rowCount()-1)
            selection = QItemSelection(self.view.model().index(top, left),
                                       self.view.model().index(self.end_row, self.end_col))
            self.view.selectionModel().select(selection, QItemSelectionModel.ClearAndSelect)

    def mouseReleaseEvent(self, event):
        if self.seed:
            top, bottom, left, right = self.seed
            self.seed = None
            series = not bool(event.modifiers() & Qt.ControlModifier)
            if self.end_row > bottom:
                self.actions.extend(range(top, bottom+1), range(bottom+1, self.end_row+1), range(left, right+1), series)
            elif self.end_col > right:
                self.actions.extend_right(range(top, bottom+1), range(left, right+1), range(right+1, self.end_col+1), series)
            self.position()
