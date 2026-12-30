"""Ordered column tags and a check list shared by the SQL tools."""
from qtpy.QtCore import QAbstractListModel, QModelIndex, QRect, QSize, Qt, Signal
from qtpy.QtGui import QColor
from qtpy.QtWidgets import QAbstractItemView, QListView, QSizePolicy, QStyle, QStyledItemDelegate

from cdw.domain.contracts import DuplicatePolicy
from cdw.i18n import tr
from cdw.ui.design.icons import IconName
from cdw.ui.design.spec import LayoutRole, TextRole
from cdw.ui.primitives import StyledWidgetMixin, paint_check
from cdw.ui.widgets import CdwComboBox, CdwLabel, CdwVBoxLayout, CdwWidget
from cdw.ui.workspace_toolbar import AttachedToolbar


class _Names(QAbstractListModel):
    def __init__(self, owner, tags):
        super().__init__(owner)
        self.owner = owner
        self.tags = tags
        self.names = ()

    def reset_names(self, names):
        self.beginResetModel()
        self.names = tuple(names)
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.names)

    def data(self, index, role=Qt.DisplayRole):
        if not index.isValid():
            return None
        name = self.names[index.row()]
        if role in (Qt.DisplayRole, Qt.AccessibleTextRole):
            return tr("columns.exclude").format(name=name) if self.tags and role == Qt.AccessibleTextRole else name
        if role == Qt.CheckStateRole and not self.tags:
            return Qt.Checked if name in self.owner.chosen else Qt.Unchecked
        return None


class _NameDelegate(QStyledItemDelegate):
    def __init__(self, view):
        super().__init__(view)
        self.view = view

    def sizeHint(self, option, index):
        view = self.view
        if not view.tags:
            return view.gridSize()
        return QSize(min(view.tag_width(index.data()), max(1, view.viewport().width())), view.row_height)

    def paint(self, painter, option, index):
        view = self.view
        style = view.theme.current
        colors = style.colors
        gap = style.metric("gap_small")
        space = style.metric("header_gap")
        icon = style.metric("header_icon")
        area = option.rect.adjusted(0, space // 2, -space, -space // 2)
        focus = option.state & QStyle.State_HasFocus
        painter.save()
        if focus and not view.tags:
            painter.fillRect(area, QColor(colors["hover"]))
        if view.tags:
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor(colors["selection"]))
            radius = style.metric("header_radius")
            painter.drawRoundedRect(area, radius, radius)
            close = QRect(area.right() - gap - icon, 0, icon, icon)
            close.moveTop(area.top() + (area.height() - icon) // 2)
            view.theme.icons.icon(IconName.CLOSE, colors["selection_text"]).paint(painter, close)
            text = area.adjusted(gap, 0, -icon - gap * 2, 0)
        else:
            size = style.metric("check_size")
            paint_check(painter, QRect(area.left(), area.top(), size, area.height()),
                        index.data(Qt.CheckStateRole), style, enabled=view.isEnabled())
            text = area.adjusted(size + gap, 0, 0, 0)
        painter.setPen(QColor(colors["selection_text" if view.tags else "text"]))
        painter.drawText(text, Qt.AlignVCenter | Qt.AlignLeft,
                         option.fontMetrics.elidedText(index.data(), Qt.ElideMiddle, text.width()))
        if focus and view.tags:
            painter.setPen(QColor(colors["accent"]))
            painter.drawLine(text.bottomLeft(), text.bottomRight())
        painter.restore()


class _ColumnList(StyledWidgetMixin, QListView):
    """Lay out visible names without allocating an input widget per column."""

    def __init__(self, owner, *, tags):
        super().__init__(owner)
        self.tags = tags
        self.names = _Names(owner, tags)
        self.setModel(self.names)
        self.setAccessibleName(tr("columns.choose"))
        self.setItemDelegate(_NameDelegate(self))
        self.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.setSelectionMode(QAbstractItemView.NoSelection)
        self.setViewMode(QListView.IconMode)
        self.setMovement(QListView.Static)
        self.setFlow(QListView.LeftToRight)
        self.setWrapping(True)
        self.setResizeMode(QListView.Adjust)
        self.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setUniformItemSizes(not tags)
        self.setProperty("cdwColumns", True)
        self.clicked.connect(lambda index: owner.toggle(index.data()))
        self._bind_theme(owner.theme)
        self.names.modelReset.connect(self._fit)

    def apply_style(self, style):
        super().apply_style(style)
        self._fit()
        self.viewport().update()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if event.oldSize().width() != event.size().width():
            self._fit()

    def tag_width(self, name):
        style = self.theme.current
        return (self.fontMetrics().horizontalAdvance(name) + style.metric("header_icon")
                + 3 * style.metric("gap_small") + style.metric("header_gap") + 2 * style.metric("border"))

    def _fit(self):
        style = self.theme.current
        height = self.row_height = max(style.metric("control_height"), self.fontMetrics().height() + style.metric("gap_small"))
        width = max(1, self.width() - self.verticalScrollBar().sizeHint().width())
        if self.tags:
            rows = 1
            used = 0
            for name in self.names.names:
                used += self.tag_width(name)
                if used > width:
                    rows = 2
                    break
        else:
            columns = 2 if width >= self.fontMetrics().horizontalAdvance("M" * 22) else 1
            self.setGridSize(QSize(max(1, width // columns - style.metric("border")), height))
            rows = min(4, (len(self.names.names) + columns - 1) // columns)
        self.setFixedHeight(height * rows)

    def keyPressEvent(self, event):
        if self.currentIndex().isValid() and (event.key() in (Qt.Key_Space, Qt.Key_Return, Qt.Key_Enter)
                or self.tags and event.key() in (Qt.Key_Delete, Qt.Key_Backspace)):
            self.clicked.emit(self.currentIndex())
            return
        super().keyPressEvent(event)


class UniqueColumns(CdwWidget):
    changed = Signal()

    def __init__(self, names=(), *, theme, title, all_when_empty=False):
        super().__init__(theme=theme)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.chosen = dict.fromkeys(names)
        self.columns = ()
        self.positions = {}
        layout = CdwVBoxLayout(self, role=LayoutRole.FLUSH, theme=theme)
        self.toolbar = AttachedToolbar(title, theme=theme)
        self.toolbar.title_divider.hide()
        self.toolbar.row.addStretch()
        self.count = CdwLabel(role=TextRole.MUTED, theme=theme)
        self.toolbar.row.addWidget(self.count)
        layout.addWidget(self.toolbar)
        self.panel = CdwWidget(theme=theme, surface="columnPicker")
        body = CdwVBoxLayout(self.panel, role=LayoutRole.COLUMN_PICKER, theme=theme)
        self.tags = _ColumnList(self, tags=True)
        self.choices = _ColumnList(self, tags=False)
        self.empty = CdwLabel(tr("plan.all") if all_when_empty else tr("columns.empty"),
                              role=TextRole.MUTED, theme=theme)
        body.addWidget(self.empty)
        body.addWidget(self.tags)
        body.addWidget(self.choices)
        layout.addWidget(self.panel)

    def apply_style(self, style):
        super().apply_style(style)
        self.setContentsMargins(0, style.metric("section_gap") - style.metric("option_row_gap"), 0, 0)

    def set_columns(self, columns):
        columns = tuple(dict.fromkeys(columns))
        if columns and columns == self.columns:
            return
        self.columns = columns
        self.positions = {name: i for i, name in enumerate(self.columns)}
        self.chosen = {name: None for name in self.chosen if name in self.positions}
        self.choices.names.reset_names(self.columns)
        self._sync()

    def toggle(self, name):
        if name not in self.positions:
            return
        adding = name not in self.chosen
        if adding:
            self.chosen[name] = None
        else:
            del self.chosen[name]
        index = self.choices.names.index(self.positions[name])
        self.choices.names.dataChanged.emit(index, index, [Qt.CheckStateRole])
        self._sync()
        if adding:
            self.tags.scrollToBottom()

    def _sync(self):
        self.tags.names.reset_names(self.chosen)
        self.tags.setVisible(bool(self.chosen))
        self.empty.setVisible(not self.chosen)
        self.count.setText(tr("rows.selected").format(count=len(self.chosen)) if self.chosen else "")
        self.changed.emit()

    def values(self):
        return tuple(self.chosen)


def duplicate_policy_combo(theme, selected=DuplicatePolicy.ERROR):
    combo = CdwComboBox(theme=theme)
    for value, label in ((DuplicatePolicy.ERROR, tr("keys.error")),
                         (DuplicatePolicy.IGNORE, tr("keys.ignore")),
                         (DuplicatePolicy.UPDATE, tr("keys.update"))):
        combo.addItem(label, value)
    combo.setCurrentIndex(combo.findData(selected))
    return combo
