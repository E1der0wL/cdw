"""Common presentation and sizing for item-based tables, models and trees."""

from qtpy.QtGui import QFontMetrics
from qtpy.QtWidgets import QAbstractItemView, QTableView, QTableWidget, QTreeWidget

from cdw.ui.design.spec import TextRole
from cdw.ui.primitives import CONTENT_ALIGNMENT, StyledWidgetMixin

TABLE_MINIMUM_ROWS = 4


class TableStyleMixin(StyledWidgetMixin):
    _column_widths = ()
    _fill_column = None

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
        self.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.horizontalHeader().setDefaultAlignment(CONTENT_ALIGNMENT)
        self._bind_theme(theme)


class CdwTableView(TableStyleMixin, QTableView):
    def __init__(self, *args, theme=None, **kwargs):
        super().__init__(*args, **kwargs)
        self._table_defaults(theme)


class CdwTableWidget(TableStyleMixin, QTableWidget):
    def __init__(self, *args, theme=None, **kwargs):
        super().__init__(*args, **kwargs)
        self._table_defaults(theme)


class CdwListTable(CdwTableWidget):
    """Row-oriented lists shared by history, configuration and editors."""

    def __init__(self, headers, parent=None, *, multiple=False, theme=None):
        super().__init__(0, len(headers), parent, theme=theme)
        self.setHorizontalHeaderLabels(headers)
        self.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.setSelectionMode(QAbstractItemView.ExtendedSelection if multiple else QAbstractItemView.SingleSelection)
        self.verticalHeader().hide()
        self.fit_columns()


class CdwTreeWidget(StyledWidgetMixin, QTreeWidget):
    def __init__(self, *args, theme=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.header().setDefaultAlignment(CONTENT_ALIGNMENT)
        self._bind_theme(theme)

    def apply_style(self, style):
        super().apply_style(style)
        self.header().setFont(self.theme.font(TextRole.SECTION_HEADING, style))
