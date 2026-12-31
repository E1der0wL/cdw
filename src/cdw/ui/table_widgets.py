"""Common presentation and sizing for item-based tables, models and trees."""

from qtpy.QtCore import QEvent, QRect, Qt
from qtpy.QtGui import QFontMetrics, QPainter
from qtpy.QtWidgets import (
    QAbstractButton, QAbstractItemView, QButtonGroup, QCheckBox, QComboBox, QRadioButton, QStyle, QStyledItemDelegate,
    QStyleOptionViewItem, QTableView, QTableWidget, QTreeWidget,
)

from cdw.ui.design.icons import IconName
from cdw.ui.design.spec import LayoutRole, TextRole
from cdw.ui.primitives import CONTENT_ALIGNMENT, CdwHBoxLayout, CdwWidget, StyledWidgetMixin, paint_check

TABLE_MINIMUM_ROWS = 4


class IndicatorDelegate(QStyledItemDelegate):
    """Share check marks with forms and center standalone mouse targets."""

    def __init__(self, view):
        super().__init__(view)
        view.setProperty("cdwChecks", True)

    def updateEditorGeometry(self, editor, option, index):
        # Embedded fields supply their own padding and must fill the entire cell.
        if isinstance(self.parent(), QTableWidget) and self.parent().indexWidget(index) is editor:
            editor.setGeometry(option.rect)
        else:
            super().updateEditorGeometry(editor, option, index)

    def _indicator(self, option, index):
        if index.data(Qt.CheckStateRole) is None:
            return None
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        style = opt.widget.style()
        rect = style.subElementRect(QStyle.SE_ItemViewItemCheckIndicator, opt, opt.widget)
        return opt, style, rect

    def paint(self, painter, option, index):
        indicator = self._indicator(option, index)
        if not indicator:
            return super().paint(painter, option, index)
        opt, style, rect = indicator
        if not opt.text:
            opt.features &= ~QStyleOptionViewItem.HasCheckIndicator
            rect.moveCenter(opt.rect.center())
        style.drawControl(QStyle.CE_ItemViewItem, opt, painter, opt.widget)
        paint_check(painter, rect, opt.checkState, opt.widget.theme.current,
                    enabled=bool(opt.state & QStyle.State_Enabled))

    def editorEvent(self, event, model, option, index):
        if event.type() in (QEvent.MouseButtonPress, QEvent.MouseButtonRelease, QEvent.MouseButtonDblClick):
            indicator = self._indicator(option, index)
            if indicator and not indicator[0].text:
                option, _, rect = indicator
                option.rect = option.rect.translated(option.rect.center() - rect.center())
        return super().editorEvent(event, model, option, index)


class _SelectAllMarker(CdwWidget):
    """Show the row number icon without intercepting the native corner button's clicks."""

    def __init__(self, *, theme):
        super().__init__(theme=theme)
        self.setAttribute(Qt.WA_TransparentForMouseEvents)

    def paintEvent(self, event):
        style = self.theme.current
        size = min(self.width(), self.height(), style.metric("row_number_icon"))
        # Match the row labels' center inside the right separator.
        border = style.metric("border")
        rect = QRect((self.width() - border - size) // 2, (self.height() - size) // 2, size, size)
        painter = QPainter(self)
        self.theme.icons.icon(IconName.HASH, style.colors["table_header_text"]).paint(painter, rect)
        painter.end()


class _QuietRows:
    """Keep pointer motion available to selection and drag handlers without highlighting rows."""

    def viewportEvent(self, event):
        if event.type() in (QEvent.HoverEnter, QEvent.HoverMove):
            return True
        return super().viewportEvent(event)


class TableStyleMixin(_QuietRows, StyledWidgetMixin):
    _column_widths = ()
    _fill_column = None
    _radio_group = None

    def mouseMoveEvent(self, event):
        # Qt can focus a persistent editor on mouse move. Hit-test the same
        # index as the view, including grid lines outside the editor widget.
        if not event.buttons() and self.indexWidget(self.indexAt(event.position().toPoint())) is not None:
            event.accept()
            return
        super().mouseMoveEvent(event)

    def updateGeometries(self):
        super().updateGeometries()
        if not hasattr(self, "_bottom_rule"):
            return
        viewport = self.viewport()
        bottom = viewport.y() + min(viewport.height(), self.verticalHeader().length())
        if not self.horizontalHeader().count():
            bottom = 0
        border = self.theme.current.metric("border")
        # Keep the table rules inside the inset of a framed toolbar editor.
        content = self.contentsRect()
        width = viewport.geometry().right() + 1 - content.left()
        for rule, y, visible in ((self._top_rule, content.top(), bottom > 0),
                                 (self._bottom_rule, bottom - border, bottom > border)):
            rule.setVisible(visible)
            bounds = QRect(content.left(), y, width, border)
            if visible and rule.geometry() != bounds:
                rule.setGeometry(bounds)
                rule.raise_()
        # Qt draws a closing grid stroke on the final column. Clip just that
        # pixel at the outer edge, preserving all internal column dividers.
        for area in (viewport, self.horizontalHeader().viewport()):
            if self.showGrid() and area.width() > border:
                area.setMask(area.rect().adjusted(0, 0, -border, 0))
            elif not area.mask().isEmpty():
                area.clearMask()

    def _cell_widget(self, widget):
        if not isinstance(widget, (QCheckBox, QRadioButton)) or widget.text():
            return widget
        if isinstance(widget, QRadioButton) and widget.autoExclusive() and widget.group() is None:
            if self._radio_group is None:
                self._radio_group = QButtonGroup(self)
            self._radio_group.addButton(widget)
        cell = CdwWidget(theme=self.theme)
        layout = CdwHBoxLayout(cell, role=LayoutRole.FLUSH, theme=self.theme)
        layout.setAlignment(Qt.AlignCenter)
        layout.addWidget(widget, 0, Qt.AlignCenter)
        return cell

    def setIndexWidget(self, index, widget):
        super().setIndexWidget(index, self._cell_widget(widget))
        if widget is None:
            return
        combos = (widget,) if isinstance(widget, QComboBox) else widget.findChildren(QComboBox)
        for combo in combos:
            combo.setProperty("cdwTableField", True)
            # Editable combos may have measured their line edit before joining the table.
            if combo.isEditable():
                combo.style().unpolish(combo)
                combo.style().polish(combo)

    def fit_columns(self, *, fill_column=None):
        """Measure once per data change. Only distribute spare space on resize."""
        header = self.horizontalHeader()
        # Keep the right edge filled even when a user narrows a column by hand.
        header.setStretchLastSection(True)
        self._fill_column = fill_column
        self._column_widths = tuple(
            max(header.minimumSectionSize(), header.sectionSizeHint(i),
                self._content_width(i) if i != fill_column else 0)
            for i in range(header.count())
        )
        self._spread_columns()

    def _content_width(self, column):
        return self.sizeHintForColumn(column)

    def _spread_columns(self):
        widths = self._column_widths
        if not widths or len(widths) != self.horizontalHeader().count():
            return
        extra = max(0, self.viewport().width() - sum(widths))
        share, remainder = divmod(extra, len(widths))
        for column, width in enumerate(widths):
            if self._fill_column is None:
                width += share + int(column < remainder)
            elif column == self._fill_column:
                width += extra
            if self.columnWidth(column) != width:
                self.setColumnWidth(column, width)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if event.size().width() != event.oldSize().width():
            self._spread_columns()

    def set_embedded(self, embedded: bool):
        """Let an enclosing container own this table's frame and outer inset."""
        self.setProperty("cdwEmbedded", embedded)
        self.style().unpolish(self)
        self.style().polish(self)
        self.updateGeometry()
        self.viewport().update()

    def apply_style(self, style):
        # Theme colors are read at paint time. Only geometry changes require
        # measuring data, and recoloring must preserve manually resized columns.
        geometry = (self.theme.font(self.TEXT_ROLE, style), style.metrics)
        if getattr(self, "_table_geometry", None) == geometry:
            self.viewport().update()
            return
        self._table_geometry = geometry
        super().apply_style(style)
        self.horizontalHeader().setFont(self.font())
        self.verticalHeader().setFont(self.font())
        row_height = max(style.metric("table_row"), QFontMetrics(self.font()).height() + 2 * style.metric("padding_y"))
        self.verticalHeader().setMinimumSectionSize(row_height)
        self.verticalHeader().setDefaultSectionSize(row_height)
        self.setMinimumHeight(row_height * TABLE_MINIMUM_ROWS)
        if self._column_widths:
            self.fit_columns(fill_column=self._fill_column)

    def _table_defaults(self, theme):
        self.setAlternatingRowColors(True)
        self.setHorizontalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.horizontalHeader().setDefaultAlignment(CONTENT_ALIGNMENT)
        self.verticalHeader().setDefaultAlignment(Qt.AlignCenter)
        self._bind_theme(theme)
        self._top_rule = CdwWidget(self, theme=self.theme, surface="tableRule")
        self._bottom_rule = CdwWidget(self, theme=self.theme, surface="tableRule")
        for rule in (self._top_rule, self._bottom_rule):
            rule.setAttribute(Qt.WA_TransparentForMouseEvents)
        # Qt shows the select-all corner only when both headers are visible.
        corner = self.findChild(QAbstractButton, options=Qt.FindDirectChildrenOnly)
        if corner is not None:
            layout = CdwHBoxLayout(corner, role=LayoutRole.FLUSH, theme=self.theme)
            layout.addWidget(_SelectAllMarker(theme=self.theme), 1)


class CdwTableView(TableStyleMixin, QTableView):
    def __init__(self, *args, theme=None, **kwargs):
        super().__init__(*args, **kwargs)
        self._table_defaults(theme)


class CdwTableWidget(TableStyleMixin, QTableWidget):
    def __init__(self, *args, theme=None, **kwargs):
        super().__init__(*args, **kwargs)
        self._table_defaults(theme)
        self.setItemDelegate(IndicatorDelegate(self))

    def setCellWidget(self, row, column, widget):
        self.setIndexWidget(self.model().index(row, column), widget)


class CdwListTable(CdwTableWidget):
    """Row-oriented lists shared by history, configuration and editors."""

    def __init__(self, headers, parent=None, *, multiple=False, theme=None):
        super().__init__(0, len(headers), parent, theme=theme)
        self.setHorizontalHeaderLabels(headers)
        self.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.setSelectionMode(QAbstractItemView.ExtendedSelection if multiple else QAbstractItemView.SingleSelection)
        self.verticalHeader().hide()
        self.fit_columns()


class CdwTreeWidget(_QuietRows, StyledWidgetMixin, QTreeWidget):
    def __init__(self, *args, theme=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.setHorizontalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.header().setDefaultAlignment(CONTENT_ALIGNMENT)
        self._bind_theme(theme)

    def apply_style(self, style):
        super().apply_style(style)
        self.header().setFont(self.theme.font(TextRole.SECTION_HEADING, style))
