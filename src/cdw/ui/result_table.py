"""A typed result table with independent Excel-style column filters and sorting."""

from __future__ import annotations

from cdw.i18n import tr

from dataclasses import dataclass, replace
from functools import partial

from qtpy.QtCore import QIdentityProxyModel, QTimer, QPoint, QRect, QSize, QAbstractTableModel, QModelIndex, Qt, Signal
from qtpy.QtGui import QFontMetrics
from qtpy.QtWidgets import QHeaderView, QSizePolicy, QStyle, QStyleOptionHeader

from cdw.domain.contracts import QueryResult
from cdw.domain.filtering import (
    ColumnFilter, ColumnKind, FilterOperator, OPERAND_FREE_OPERATORS,
    compile_filter, distinct_values, operators_for, sort_key, typed_value,
)
from cdw.ui.context_menu import Command, show_menu
from cdw.ui.design.icons import IconName
from cdw.ui.design.spec import ButtonVariant, LayoutRole, TextRole
from cdw.ui.filter_values import GroupedValues, TemporalIndex, ValueIndex, VirtualValues
from cdw.ui.models import ResultTableModel
from cdw.ui.temporal import TemporalEdit
from cdw.ui.workspace_toolbar import ToolDivider, ToolbarLineEdit
from cdw.ui.widgets import (
    CdwButton, CdwIconButton, CdwComboBox, CdwPopup, CdwCheckBox, CdwHBoxLayout,
    CdwLabel, CdwSectionHeading, CdwLineEdit, CdwTableView,
    CdwVBoxLayout, CdwWidget, StyledWidgetMixin,
)

TEXT = {
    "title": tr('ui.result_table.text.title'), "ascending": tr('ui.result_table.text.ascending'), "descending": tr('ui.result_table.text.descending'), "unsort": tr('ui.result_table.text.unsort'),
    "condition": tr('ui.result_table.text.condition'), "search": tr('ui.result_table.text.search'),
    "select": tr('ui.result_table.text.select'), "deselect": tr('ui.result_table.text.deselect'),
    "apply": tr('ui.result_table.text.apply'), "cancel": tr('common.cancel'), "reset": tr('ui.result_table.text.reset'), "empty": tr('ui.result_table.text.empty'),
    "date": "YYYY-MM-DD", "datetime": "YYYY-MM-DD HH:MM:SS", "time": "HH:MM:SS", "number": tr('ui.result_table.text.number'),
    "text": tr('ui.result_table.text.text'), "regex": tr('ui.result_table.text.regex'),
    "tip": tr('ui.result_table.text.tip'),
}


@dataclass(frozen=True)
class ViewRows:
    result: QueryResult
    filters: dict
    predicates: dict
    orders: dict
    keys: dict
    rows: range | list


@dataclass(frozen=True)
class ViewChoices:
    result: QueryResult
    column: int
    values: tuple
    index: ValueIndex | TemporalIndex | None


def column_choices(result, column):
    values = (result.cell(i, column) for i in range(len(result.rows)))
    kind = result.kinds[column]
    values = distinct_values(values, kind)
    if kind in ColumnFilterPopup.TEMPORAL_KINDS:
        index = TemporalIndex.build(values, kind)
    else:
        index = ValueIndex.build(values) if len(values) > ColumnFilterPopup.TREE_VALUE_LIMIT else None
    return ViewChoices(result, column, values, index)


def ordered_rows(result, filters, predicates, orders, cached):
    # Inputs are snapshots. Only the GUI thread installs the completed mapping.
    native = getattr(result.rows, "view_indices", None)
    if native and len(result.rows) >= 4096 and all(
            result.kinds[i] == ColumnKind.NUMBER for i in filters.keys() | orders.keys()):
        rows = native(filters, {i: direction == Qt.AscendingOrder for i, direction in orders.items()})
        if rows is not None:
            return ViewRows(result, filters, predicates, orders, {}, rows)
    cell = result.cell
    offsets = range(len(result.rows))
    if predicates:
        rows = [r for r in offsets if all(check(cell(r, c)) for c, check in predicates.items())]
    else:
        rows = list(offsets) if orders else offsets
    keys = {}
    for col, direction in reversed(orders.items()):
        if col in cached:
            values = cached[col]
        else:
            kind = result.kinds[col]
            values = tuple(sort_key(cell(i, col), kind) for i in offsets)
        keys[col] = values
        descending = direction == Qt.DescendingOrder
        rows.sort(key=values.__getitem__, reverse=descending)
        if descending and rows and values[rows[0]][0]:
            # Stable sort keeps previous levels intact, including within NULLs.
            rows.sort(key=lambda row: values[row][0])
    return ViewRows(result, filters, predicates, orders, keys, rows)


class _RowMapping(QAbstractTableModel):
    """Sort stable source offsets in bulk, without Python callbacks per Qt comparison."""

    def __init__(self, source, parent):
        super().__init__(parent)
        self.source = source
        self.rows = range(source.rowCount())
        source.modelAboutToBeReset.connect(self.beginResetModel)
        source.modelReset.connect(self._reset)
        source.dataChanged.connect(self._changed)

    def _reset(self):
        self.rows = range(self.source.rowCount())
        self.endResetModel()

    def _changed(self, first, last, roles):
        if self.rows:
            self.dataChanged.emit(self.index(0, first.column()), self.index(len(self.rows)-1, last.column()), roles)

    def install(self, rows):
        self.beginResetModel()
        self.rows = rows
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.rows)

    def columnCount(self, parent=QModelIndex()):
        return self.source.columnCount(parent)

    def mapToSource(self, index):
        if not index.isValid() or index.row() >= len(self.rows):
            return QModelIndex()
        return self.source.index(self.rows[index.row()], index.column())

    def data(self, index, role=Qt.DisplayRole):
        return self.source.data(self.mapToSource(index), role)

    def flags(self, index):
        return self.source.flags(self.mapToSource(index))

    def setData(self, index, value, role=Qt.EditRole):
        return self.source.setData(self.mapToSource(index), value, role)

    def headerData(self, section, orientation, role=Qt.DisplayRole):
        return self.source.headerData(section, orientation, role)


class ResultFilterProxyModel(QIdentityProxyModel):
    """Filter specifications are validated atomically before the view changes."""

    changed = Signal()

    def __init__(self, source: ResultTableModel, parent=None):
        super().__init__(parent)
        self._filters: dict[int, ColumnFilter] = {}
        self._predicates = {}
        self._choices = {}
        self._orders = {}
        self._keys = {}
        self.run_view = None
        self._source = source
        self._mapping = None
        self.setSourceModel(source)
        source.modelAboutToBeReset.connect(self._reset)
        source.dataChanged.connect(self._invalidate_values)

    def _invalidate_values(self, *_):
        self._keys.clear()
        self._choices.clear()

    def source_row(self, row):
        if self._mapping is None:
            return row
        return self._mapping.rows[row]

    def source_rows(self, rows):
        if self._mapping is None:
            return rows
        if isinstance(rows, range) and rows.step == 1:
            return self._mapping.rows[rows.start:rows.stop]
        return tuple(self._mapping.rows[r] for r in rows)

    def cell(self, row, column):
        return self._source.cell(row, column)

    def _activate_mapping(self):
        if self._mapping is None:
            self._mapping = _RowMapping(self._source, self)
            self.setSourceModel(self._mapping)

    @property
    def result(self) -> QueryResult:
        return self._source.result

    def kind(self, column: int) -> ColumnKind:
        return self.result.kinds[column]

    def filter_for(self, column: int) -> ColumnFilter:
        return self._filters.get(column, ColumnFilter())

    def choice_list(self, column: int):
        if column not in self._choices:
            self._choices[column] = column_choices(self.result, column)
        return self._choices[column]

    def choices(self, column: int):
        return self.choice_list(column).values

    def apply_filter(self, column: int, specification: ColumnFilter):
        if not 0 <= column < self.sourceModel().columnCount():
            raise IndexError(column)
        predicate = compile_filter(self.kind(column), specification)
        filters, predicates = self._filters.copy(), self._predicates.copy()
        if specification.active:
            filters[column] = specification
            predicates[column] = predicate
        else:
            filters.pop(column, None)
            predicates.pop(column, None)
        self._set_order(self._orders.copy(), filters, predicates)

    def clear_filter(self, column: int):
        self.apply_filter(column, ColumnFilter())

    @property
    def filter_count(self):
        return len(self._filters)

    @property
    def filtered(self):
        return bool(self._filters)

    @property
    def has_filters_or_sort(self):
        return bool(self._filters or self._orders)

    def clear_filters_and_sort(self):
        if not self.has_filters_or_sort:
            return
        self._set_order({}, {}, {})

    @property
    def sort_levels(self):
        return tuple(self._orders.items())

    def sort(self, column, order=Qt.AscendingOrder, *, extend=False):
        orders = self._orders.copy() if extend else {}
        if column != -1:
            if not 0 <= column < self.sourceModel().columnCount():
                raise IndexError(column)
            orders[column] = order
        self._set_order(orders)

    def remove_sort(self, column):
        self._set_order({key: order for key, order in self._orders.items() if key != column})

    def sortColumn(self):
        return next(iter(self._orders), -1)

    def prepare_choices(self, column):
        submit = self.run_view() if self.run_view else None
        if submit and column not in self._choices:
            submit(partial(column_choices, self.result, column), size=len(self.result.rows))
            return True
        return False

    def _set_order(self, orders, filters=None, predicates=None):
        if filters is None:
            filters, predicates = self._filters.copy(), self._predicates.copy()
        work = partial(ordered_rows, self.result, filters, predicates, orders, self._keys.copy())
        submit = self.run_view() if self.run_view else None
        if submit and (orders or filters):
            submit(work, size=len(self.result.rows))
        else:
            self.install(work())

    def install(self, outcome):
        if self.result is not outcome.result:
            return
        if isinstance(outcome, ViewChoices):
            self._choices[outcome.column] = outcome
            return
        self._filters, self._predicates = outcome.filters, outcome.predicates
        self._orders, self._keys = outcome.orders, outcome.keys
        if self.has_filters_or_sort:
            self._activate_mapping()
        if self._mapping is not None:
            self._mapping.install(outcome.rows)
        self.changed.emit()

    def selection(self) -> tuple[int, ...] | None:
        # None requests the original order. An empty tuple means zero matching rows.
        if not self.has_filters_or_sort:
            return None
        return self.row_indices()

    def row_indices(self) -> tuple[int, ...]:
        proxy = self._mapping
        if proxy is None:
            return tuple(range(self.rowCount()))
        return tuple(proxy.rows)

    def refresh_rows(self):
        self._keys.clear()
        self._choices.clear()
        self._set_order(self._orders.copy())

    def _reset(self):
        self._keys.clear()
        self._filters.clear()
        self._predicates.clear()
        self._choices.clear()
        self._orders.clear()
        self.changed.emit()


class _RowNumberHeader(QHeaderView):
    def sizeHint(self):
        # Row labels are sequential numbers. Only the final digit count matters.
        if not self.count():
            return super().sizeHint()
        return self.sectionSizeFromContents(self.count() - 1)


class CdwColumnHeader(StyledWidgetMixin, QHeaderView):
    """Shared column labels and trailing menu buttons for tables with column actions."""

    HEADER_RESIZE_GRIP = 4
    HEADER_MINIMUM_CHARACTERS = 6
    menuRequested = Signal(int)

    def __init__(self, parent=None, *, theme=None):
        super().__init__(Qt.Horizontal, parent)
        self._hover_column = -1
        self._pressed_column = -1
        self.setSectionsClickable(True)
        self.setMouseTracking(True)
        self.setDefaultAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        self._bind_theme(theme)

    def has_menu(self, column):
        return True

    def _marker(self, column):
        return ""

    def _active(self, column):
        return False

    def _label_width(self, font, text):
        return font.horizontalAdvance(text)

    def apply_style(self, style):
        super().apply_style(style)
        minimum = (QFontMetrics(self.font()).horizontalAdvance("M" * self.HEADER_MINIMUM_CHARACTERS)
                   + style.metric("filter_header_button_width") + 2 * style.metric("padding_y"))
        self.setMinimumSectionSize(minimum)
        self.setMinimumHeight(max(style.metric("control_height"), QFontMetrics(self.font()).height() + 2 * style.metric("padding_y")))
        self.viewport().update()

    def sizeHint(self):
        # The header paints a single elided line. Its height never depends on
        # column values, so Qt needn't measure every section on palette changes.
        return QSize(self.defaultSectionSize(), self.minimumHeight())

    def sectionSizeFromContents(self, logical_index):
        size = super().sectionSizeFromContents(logical_index)
        if hasattr(self, "theme"):
            font = QFontMetrics(self.font())
            text = self._column_text(logical_index)
            label_width = self._label_width(font, text)
            left, right = self._text_insets(logical_index)
            size.setWidth(max(size.width(), label_width + left + right))
        return size

    def _column_text(self, column):
        return str(self.model().headerData(column, Qt.Horizontal, Qt.DisplayRole) or "") if self.model() else ""

    def _text_insets(self, column):
        style = self.theme.current
        padding = style.metric("padding_y")
        if not self.has_menu(column):
            return padding, padding
        return padding, style.metric("filter_header_button_width") + self.HEADER_RESIZE_GRIP + padding

    def text_rect(self, column: int) -> QRect:
        left, right = self._text_insets(column)
        return QRect(self.sectionViewportPosition(column), 0, self.sectionSize(column), self.height()).adjusted(left, 0, -right, 0)

    def button_rect(self, column: int) -> QRect:
        if not self.has_menu(column):
            return QRect()
        width = self.theme.current.metric("filter_header_button_width")
        return QRect(self.sectionViewportPosition(column) + self.sectionSize(column) - width - self.HEADER_RESIZE_GRIP,
                     0, width, self.height())

    def paintSection(self, painter, rect, logical_index):
        if not rect.isValid():
            return
        painter.save()
        style = self.theme.current
        option = QStyleOptionHeader()
        self.initStyleOption(option)
        option.rect = rect
        option.section = logical_index
        option.text = ""
        self.style().drawControl(QStyle.CE_HeaderSection, option, painter, self)
        active = self._active(logical_index)
        text = self._column_text(logical_index)
        marker = self._marker(logical_index)
        text_rect = self.text_rect(logical_index)
        text_rect.setTop(rect.top())
        text_rect.setHeight(rect.height())
        painter.setFont(self.font())
        color = style.colors["table_header_active" if active or marker else "table_header_text"]
        painter.setPen(color)
        metrics = QFontMetrics(self.font())
        width = max(0, text_rect.width() - metrics.horizontalAdvance(marker))
        painter.drawText(text_rect, Qt.AlignLeft | Qt.AlignVCenter,
                         metrics.elidedText(text, Qt.ElideRight, width) + marker)
        button = self.button_rect(logical_index)
        if button.isValid():
            button.setTop(rect.top())
            button.setHeight(rect.height())
            icon_size = min(style.metric("icon"), button.width(), button.height())
            icon_rect = QRect(0, 0, icon_size, icon_size)
            icon_rect.moveCenter(button.center())
            icon = IconName.FILTER if active else IconName.CHEVRON_DOWN
            self.theme.icons.icon(icon, color).paint(painter, icon_rect)
        painter.restore()

    def mouseMoveEvent(self, event):
        column = self.logicalIndexAt(event.position().toPoint())
        hovered = column if column >= 0 and self.button_rect(column).contains(event.position().toPoint()) else -1
        if hovered != self._hover_column:
            self._hover_column = hovered
            self.setCursor(Qt.PointingHandCursor if hovered >= 0 else Qt.ArrowCursor)
        super().mouseMoveEvent(event)

    def leaveEvent(self, event):
        self._hover_column = -1
        self.unsetCursor()
        super().leaveEvent(event)

    def mousePressEvent(self, event):
        column = self.logicalIndexAt(event.position().toPoint())
        if event.button() == Qt.LeftButton and column >= 0 and self.button_rect(column).contains(event.position().toPoint()):
            self._pressed_column = column
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):
        if self._pressed_column >= 0:
            column, self._pressed_column = self._pressed_column, -1
            if event.button() == Qt.LeftButton and self.button_rect(column).contains(event.position().toPoint()):
                self.menuRequested.emit(column)
            event.accept()
            return
        super().mouseReleaseEvent(event)


class CdwFilterHeader(CdwColumnHeader):
    SORT_SUFFIXES = {Qt.AscendingOrder: " ↑", Qt.DescendingOrder: " ↓"}

    def __init__(self, proxy: ResultFilterProxyModel, parent=None, *, theme=None):
        self.proxy = proxy
        super().__init__(parent, theme=theme)
        self.setAccessibleDescription(TEXT["tip"])
        proxy.changed.connect(self.viewport().update)

    def _active(self, column):
        return self.proxy.filter_for(column).active

    def _label_width(self, font, text):
        # Keep a full heading visible when sort priorities change.
        return max(font.horizontalAdvance(text + suffix + str(self.count())) for suffix in self.SORT_SUFFIXES.values())

    def _marker(self, column):
        levels = self.proxy.sort_levels
        for priority, (index, order) in enumerate(levels, 1):
            if index == column:
                return self.SORT_SUFFIXES[order] + (str(priority) if len(levels) > 1 else "")
        return ""


class CdwResultTableView(CdwTableView):
    menuRequested = Signal(int)
    SAMPLE_CELLS = 1024
    SAMPLE_ROWS = 48
    SAMPLE_CHARACTERS = 80

    def _table_defaults(self, theme):
        self.setProperty("cdwResult", True)
        header = _RowNumberHeader(Qt.Vertical, self)
        header.setSectionsClickable(True)
        header.setHighlightSections(True)
        self.setVerticalHeader(header)
        super()._table_defaults(theme)

    def _content_width(self, column):
        # Qt's delegate otherwise measures up to 1,000 cells per column, with
        # several round trips to Python per cell. Sample the snapshot directly.
        result = self.model().result
        count = len(result.rows)
        if not count:
            return 0
        samples = min(count, self.SAMPLE_ROWS, max(1, self.SAMPLE_CELLS // len(result.columns)))
        metrics = self.fontMetrics()
        width = 0
        for i in range(samples):
            value = self.model().cell(i, column)
            if isinstance(value, bytes):
                value = value[:self.SAMPLE_CHARACTERS]
            text = ResultTableModel.display_text(value)
            width = max(width, metrics.horizontalAdvance(text[:self.SAMPLE_CHARACTERS]))
        return width + 2 * self.theme.current.metric("padding_x")

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Down and event.modifiers() == Qt.AltModifier and self.model().columnCount():
            self.menuRequested.emit(max(0, self.currentIndex().column()))
            event.accept()
            return
        super().keyPressEvent(event)


class _FilterSection(CdwButton):
    TEXT_ROLE = TextRole.SECTION_HEADING

    def __init__(self, title, body, *, theme):
        super().__init__(title, icon=IconName.CHEVRON_DOWN, variant=ButtonVariant.TOOL, theme=theme)
        self.set_header_action()
        self.setAutoDefault(False)
        self.setProperty("cdwFilterHeading", True)
        self.setCheckable(True)
        self.setChecked(True)
        self.toggled.connect(body.setVisible)
        self.toggled.connect(lambda expanded: self.set_icon_rotation(0 if expanded else -90))


class _SelectMatches(CdwCheckBox):
    def nextCheckState(self):
        self.setCheckState(Qt.Unchecked if self.checkState() == Qt.Checked else Qt.Checked)


class ColumnFilterPopup(CdwPopup):
    """Edits a pending filter; only Apply changes the result table."""

    TREE_VALUE_LIMIT = 256
    OPERATOR_LABELS = {
        FilterOperator.ANY: tr('ui.result_table.operator_labels'), FilterOperator.EQUAL: tr('ui.result_table.operator_labels_2'), FilterOperator.NOT_EQUAL: tr('ui.result_table.operator_labels_3'),
        FilterOperator.GREATER_EQUAL: tr('ui.result_table.operator_labels_4'), FilterOperator.LESS_EQUAL: tr('ui.result_table.operator_labels_5'),
        FilterOperator.GREATER: tr('ui.result_table.operator_labels_6'), FilterOperator.LESS: tr('ui.result_table.operator_labels_7'), FilterOperator.BETWEEN: tr('ui.result_table.operator_labels_8'),
        FilterOperator.CONTAINS: tr('ui.result_table.operator_labels_9'), FilterOperator.STARTS_WITH: tr('ui.result_table.operator_labels_10'), FilterOperator.ENDS_WITH: tr('ui.result_table.operator_labels_11'),
        FilterOperator.REGEX: tr('ui.result_table.operator_labels_12'), FilterOperator.IS_NULL: tr('ui.result_table.operator_labels_13'), FilterOperator.NOT_NULL: tr('ui.result_table.operator_labels_14'),
        FilterOperator.IS_EMPTY: tr('ui.result_table.operator_labels_15'),
    }
    KIND_LABELS = {
        ColumnKind.NUMBER: tr('ui.result_table.kind_labels'), ColumnKind.DATE: tr('ui.result_table.kind_labels_2'), ColumnKind.DATETIME: tr('ui.result_table.kind_labels_3'),
        ColumnKind.TIME: tr('ui.result_table.kind_labels_4'), ColumnKind.TEXT: tr('ui.result_table.kind_labels_5'), ColumnKind.BOOLEAN: tr('ui.result_table.kind_labels_6'), ColumnKind.OTHER: tr('ui.result_table.kind_labels_7'),
    }
    INPUT_LABELS = {
        ColumnKind.NUMBER: (tr('ui.result_table.kind_labels'), tr('ui.result_table.input_labels'), tr('ui.result_table.input_labels_2')),
        ColumnKind.DATE: (tr('ui.result_table.kind_labels_2'), tr('ui.result_table.input_labels_3'), tr('ui.result_table.input_labels_4')),
        ColumnKind.DATETIME: (tr('ui.result_table.kind_labels_3'), tr('ui.result_table.input_labels_5'), tr('ui.result_table.input_labels_6')),
        ColumnKind.TIME: (tr('ui.result_table.kind_labels_4'), tr('ui.pages.home.history_columns_2'), tr('ui.result_table.input_labels_7')),
        ColumnKind.TEXT: (tr('ui.result_table.kind_labels_5'), tr('ui.result_table.kind_labels_5'), tr('ui.result_table.kind_labels_5')),
        ColumnKind.BOOLEAN: (tr('ui.result_table.kind_labels_6'), tr('ui.result_table.kind_labels_6'), tr('ui.result_table.kind_labels_6')),
        ColumnKind.OTHER: (tr('ui.result_table.input_labels_8'), tr('ui.result_table.input_labels_8'), tr('ui.result_table.input_labels_8')),
    }
    TEMPORAL_OPERATOR_LABELS = {
        FilterOperator.GREATER_EQUAL: tr('ui.result_table.temporal_operator_labels'), FilterOperator.LESS_EQUAL: tr('ui.result_table.temporal_operator_labels_2'),
        FilterOperator.GREATER: tr('ui.result_table.temporal_operator_labels_3'), FilterOperator.LESS: tr('ui.result_table.temporal_operator_labels_4'),
    }
    TEMPORAL_KINDS = frozenset((ColumnKind.DATE, ColumnKind.DATETIME, ColumnKind.TIME))
    BOOLEAN_CHOICES = ((tr('ui.result_table.boolean_choices'), "true"), (tr('ui.result_table.boolean_choices_2'), "false"))
    KIND_HELP = {
        ColumnKind.NUMBER: tr('ui.result_table.kind_help'),
        ColumnKind.DATE: tr('ui.result_table.kind_help_2'),
        ColumnKind.DATETIME: tr('ui.result_table.kind_help_3'),
        ColumnKind.TIME: tr('ui.result_table.kind_help_4'),
        ColumnKind.TEXT: tr('ui.result_table.kind_help_5'),
        ColumnKind.BOOLEAN: tr('ui.result_table.kind_help_6'),
        ColumnKind.OTHER: tr('ui.result_table.kind_help_7'),
    }


    def __init__(self, proxy: ResultFilterProxyModel, column: int, parent=None, *, theme=None):
        super().__init__(parent, theme=theme)
        self.proxy = proxy
        self.column = column
        self.kind = proxy.kind(column)
        self.initial_filter = proxy.filter_for(column)
        choices = proxy.choice_list(column)
        self.values = choices.values
        self.setWindowTitle(TEXT["title"].format(name=proxy.result.columns[column], kind=ColumnFilterPopup.KIND_LABELS[self.kind]))
        outer = CdwVBoxLayout(self, role=LayoutRole.DIALOG, theme=self.theme)
        self._header(outer, parent)
        self._sorting(outer)
        self._condition(outer)
        self._selection(outer, choices)
        self._footer(outer)
        self.operator_combo.setFocus()
        self._fit_popup()

    def _header(self, outer, parent):
        row = CdwHBoxLayout(theme=self.theme)
        heading = CdwSectionHeading(self.proxy.result.columns[self.column], theme=self.theme)
        heading.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)
        heading.setMinimumWidth(0)
        row.addWidget(heading)
        self.type_label = CdwLabel(self.proxy.result.types[self.column], role=TextRole.MUTED, theme=self.theme)
        self.type_label.setAccessibleDescription(self.KIND_HELP[self.kind])
        self.type_label.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)
        self.type_label.setMinimumWidth(0)
        row.addWidget(self.type_label)
        sheet_actions = getattr(parent, "sheet_actions", None)
        if sheet_actions is not None:
            self.type_button = CdwIconButton(tr("sheet.type"), icon=IconName.EDIT, variant=ButtonVariant.TOOL, theme=self.theme)
            self.type_button.set_header_action()
            self.type_button.clicked.connect(self.reject)
            self.type_button.clicked.connect(lambda: sheet_actions.column_dialog("type", self.column))
            row.addWidget(self.type_button)
        row.addStretch(1)
        self.close_button = CdwIconButton(tr("common.close"), icon=IconName.CLOSE, variant=ButtonVariant.TOOL, theme=self.theme)
        self.close_button.set_header_action()
        self.close_button.clicked.connect(self.reject)
        row.addWidget(self.close_button)
        outer.addLayout(row)

    def _sorting(self, outer):
        bar = CdwWidget(surface="filterSort", theme=self.theme)
        order = CdwHBoxLayout(bar, role=LayoutRole.FLUSH, theme=self.theme)
        order.setAlignment(Qt.Alignment())
        options = dict(variant=ButtonVariant.TOOL, theme=self.theme)
        self.ascending_button = CdwButton(TEXT["ascending"], icon=IconName.FIND_NEXT, icon_rotation=180, **options)
        self.descending_button = CdwButton(TEXT["descending"], icon=IconName.FIND_NEXT, **options)
        self.unsort_button = CdwButton(TEXT["unsort"], **options)
        current = dict(self.proxy.sort_levels).get(self.column)
        for button, direction in ((self.ascending_button, Qt.AscendingOrder),
                                  (self.descending_button, Qt.DescendingOrder), (self.unsort_button, None)):
            button.setAutoDefault(False)
            button.set_header_action()
            button.setMinimumHeight(self.theme.current.metric("editor_action_height"))
            button.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
            if direction is not None:
                button.setCheckable(True)
                button.setChecked(current == direction)
            if order.count():
                order.addWidget(ToolDivider(theme=self.theme))
            order.addWidget(button, 1)
        self.unsort_button.setEnabled(current is not None)
        self.ascending_button.clicked.connect(lambda: self._sort(Qt.AscendingOrder))
        self.descending_button.clicked.connect(lambda: self._sort(Qt.DescendingOrder))
        self.unsort_button.clicked.connect(self._unsort)
        outer.addWidget(bar)

    def _condition(self, outer):
        body = CdwWidget(theme=self.theme)
        self.condition_button = _FilterSection(TEXT["condition"], body, theme=self.theme)
        outer.addWidget(self.condition_button, 0, Qt.AlignLeft)
        outer.addWidget(body)
        row = CdwHBoxLayout(body, theme=self.theme)
        row.setAlignment(Qt.Alignment())
        self.operator_combo = CdwComboBox(theme=self.theme)
        self.operator_combo.setMinimumContentsLength(6)
        for operator in operators_for(self.kind):
            label = (ColumnFilterPopup.TEMPORAL_OPERATOR_LABELS.get(operator, ColumnFilterPopup.OPERATOR_LABELS[operator])
                     if self.kind in ColumnFilterPopup.TEMPORAL_KINDS else ColumnFilterPopup.OPERATOR_LABELS[operator])
            self.operator_combo.addItem(label, operator.value)
        self.lower_edit = TemporalEdit(kind=self.kind, theme=self.theme)
        self.upper_edit = TemporalEdit(kind=self.kind, theme=self.theme)
        self.boolean_combo = CdwComboBox(theme=self.theme)
        self.boolean_combo.setMinimumContentsLength(4)
        for label, value in ColumnFilterPopup.BOOLEAN_CHOICES:
            self.boolean_combo.addItem(label, value)
        row.addWidget(self.operator_combo, 2, Qt.AlignTop)
        operands = CdwVBoxLayout(role=LayoutRole.ROW, theme=self.theme)
        for field in (self.lower_edit, self.upper_edit, self.boolean_combo):
            operands.addWidget(field)
        self.operand_box = CdwWidget(theme=self.theme)
        self.operand_box.setLayout(operands)
        row.addWidget(self.operand_box, 3)
        self.operator_combo.currentIndexChanged.connect(self._condition_changed)
        self.lower_edit.setText(self.initial_filter.first)
        self.upper_edit.setText(self.initial_filter.second)
        if self.kind is ColumnKind.BOOLEAN and self.initial_filter.operator not in OPERAND_FREE_OPERATORS:
            self.boolean_combo.setCurrentIndex(self.boolean_combo.findData(
                "true" if typed_value(self.initial_filter.first, self.kind) else "false"))
        self.operator_combo.setCurrentIndex(self.operator_combo.findData(self.initial_filter.operator.value))
        self._condition_changed()
        self.condition_button.toggled.connect(self._fit_popup)

    def _selection(self, outer, choices):
        body = CdwWidget(theme=self.theme)
        header = CdwHBoxLayout(theme=self.theme)
        self.selection_button = _FilterSection(tr("common.choose"), body, theme=self.theme)
        header.addWidget(self.selection_button)
        header.addStretch()
        self.summary = CdwLabel(role=TextRole.MUTED, theme=self.theme)
        header.addWidget(self.summary)
        outer.addLayout(header)
        outer.addWidget(body, 1)
        self.selection_button.toggled.connect(self._fit_popup)
        content = CdwVBoxLayout(body, role=LayoutRole.OPTION_ROWS, theme=self.theme)
        self.search_edit = ToolbarLineEdit(theme=self.theme)
        self.search_edit.setPlaceholderText(TEXT["search"])
        self.search_edit.addAction(self.theme.icons.icon(IconName.SEARCH, self.theme.current.colors["muted"]),
                                   CdwLineEdit.LeadingPosition)
        content.addWidget(self.search_edit)
        self.select_all = _SelectMatches(tr("common.select_all"), theme=self.theme)
        # Align the batch checkbox with Qt's item-view indicators.
        inset = self.style().pixelMetric(QStyle.PM_FocusFrameHMargin) + 1
        batch = CdwHBoxLayout(role=LayoutRole.FLUSH, theme=self.theme)
        batch.addSpacing(inset)
        batch.addWidget(self.select_all)
        batch.addStretch()
        content.addLayout(batch)
        selected = self.initial_filter.selected_keys
        if isinstance(choices.index, ValueIndex):
            self.values_tree = VirtualValues(self.values, selected, self.theme, choices.index)
            self.values_tree.model().dataChanged.connect(self._update_counts)
        else:
            self.values_tree = GroupedValues(self.values, selected, choices.index, self.theme)
            self.value_items = self.values_tree.value_items
            # Checking a date group can change thousands of descendants at once.
            self._sync_timer = QTimer(self, singleShot=True)
            self._sync_timer.timeout.connect(self._update_counts)
            self.values_tree.itemChanged.connect(lambda *_: self._sync_timer.start(0))
        self.values_tree.setContextMenuPolicy(Qt.CustomContextMenu)
        self.values_tree.customContextMenuRequested.connect(self._values_menu)
        self.values_tree.setMinimumHeight(self.theme.current.metric("filter_values_height"))
        content.addWidget(self.values_tree, 1)
        self.select_all.clicked.connect(self._select_visible)
        self.search_edit.textChanged.connect(self.values_tree.search)
        self.search_edit.textChanged.connect(self._update_counts)
        self._update_counts()

    def _update_counts(self):
        total, visible, checked = self.values_tree.counts()
        self.summary.setText(tr("sheet.all") if total and total == len(self.values)
                             else tr("ui.result_table.text.selected_count").format(count=total))
        self.select_all.setEnabled(bool(visible))
        self.select_all.setText(tr("common.select_all") if visible else
                                tr("ui.result_table.text.no_results") if self.values else TEXT["empty"])
        self.select_all.setCheckState(Qt.Unchecked if not checked else
                                      Qt.Checked if checked == visible else Qt.PartiallyChecked)

    def _select_visible(self, checked):
        self.values_tree.select_visible(checked)
        self._update_counts()

    def _footer(self, outer):
        self.error_label = CdwLabel(role=TextRole.ERROR, theme=self.theme)
        self.error_label.setWordWrap(True)
        self.error_label.hide()
        outer.addWidget(self.error_label)
        actions = CdwHBoxLayout(theme=self.theme)
        self.reset_button = CdwButton(TEXT["reset"], icon=IconName.RESET, variant=ButtonVariant.TOOL, theme=self.theme)
        self.cancel_button = CdwButton(TEXT["cancel"], variant=ButtonVariant.TOOL, theme=self.theme)
        self.apply_button = CdwButton(TEXT["apply"], variant=ButtonVariant.PRIMARY, icon=IconName.CHECK, theme=self.theme)
        for button in (self.reset_button, self.cancel_button):
            button.setAutoDefault(False)
        self.apply_button.setDefault(True)
        actions.addWidget(self.reset_button)
        actions.addStretch()
        actions.addWidget(self.cancel_button)
        actions.addWidget(self.apply_button)
        outer.addLayout(actions)
        self.cancel_button.clicked.connect(self.reject)
        self.apply_button.clicked.connect(self.apply)
        self.reset_button.clicked.connect(self._clear)

    def _fit_popup(self):
        style = self.theme.current
        self.layout().activate()
        height = style.metric("filter_popup_height") if self.selection_button.isChecked() else self.sizeHint().height()
        width = style.metric("filter_popup_width")
        if self.kind in self.TEMPORAL_KINDS:
            width += style.metric("field_button_width")
            if self.selection_button.isChecked():
                height += style.metric("filter_values_height")
        screen = self.screen().availableGeometry()
        self.resize(min(width, screen.width()), min(height, screen.height()))
        if self.isVisible():
            self.move(max(screen.left(), min(self.x(), screen.right() + 1 - self.width())),
                      max(screen.top(), min(self.y(), screen.bottom() + 1 - self.height())))

    def _condition_changed(self, *_):
        operator = FilterOperator(self.operator_combo.currentData())
        needs_operand = operator not in OPERAND_FREE_OPERATORS
        self.operand_box.setVisible(needs_operand)
        self.lower_edit.setVisible(needs_operand and self.kind is not ColumnKind.BOOLEAN)
        self.upper_edit.setVisible(operator is FilterOperator.BETWEEN)
        self.boolean_combo.setVisible(needs_operand and self.kind is ColumnKind.BOOLEAN)
        single, lower, upper = ColumnFilterPopup.INPUT_LABELS[self.kind]
        label = ColumnFilterPopup.OPERATOR_LABELS[operator] if operator is FilterOperator.REGEX else (
            lower if operator is FilterOperator.BETWEEN else single)
        self.lower_edit.setAccessibleName(label)
        self.upper_edit.setAccessibleName(upper)
        placeholder = TEXT["regex"] if operator is FilterOperator.REGEX else TEXT.get(self.kind.value, TEXT["text"])
        self.lower_edit.setPlaceholderText(lower if operator is FilterOperator.BETWEEN else placeholder)
        self.upper_edit.setPlaceholderText(upper)
        if hasattr(self, "error_label"):
            self.error_label.hide()
            self._fit_popup()

    def _values_menu(self, pos):
        tree = self.values_tree
        show_menu(tree, tree.viewport().mapToGlobal(pos), [
            Command(TEXT["select"], IconName.SELECT_ALL, partial(self._select_visible, True), self.select_all.isEnabled()),
            Command(TEXT["deselect"], IconName.CLEAR, partial(self._select_visible, False), self.select_all.isEnabled()),
        ])

    def selected_keys(self):
        return self.values_tree.selected_keys()

    def apply(self):
        first = self.boolean_combo.currentData() if self.kind is ColumnKind.BOOLEAN else self.lower_edit.text()
        specification = ColumnFilter(FilterOperator(self.operator_combo.currentData()), first,
                                     self.upper_edit.text(), self.selected_keys())
        try:
            self.proxy.apply_filter(self.column, specification)
        except ValueError as exc:
            self.error_label.setText(str(exc))
            self.error_label.show()
            self.condition_button.setChecked(True)
            self._fit_popup()
            return
        self.accept()

    def _clear(self):
        self.proxy.clear_filter(self.column)
        self.accept()

    def _sort(self, order):
        self.proxy.sort(self.column, order, extend=True)
        self.accept()

    def _unsort(self):
        self.proxy.remove_sort(self.column)
        self.accept()


class ResultTablePane(CdwWidget):
    """One tab's source data, filter state and view."""

    changed = Signal()
    MODEL = ResultTableModel

    def __init__(self, result: QueryResult, parent=None, *, theme=None):
        super().__init__(parent, theme=theme)
        self.source_model = self.MODEL(self, theme=self.theme)
        self.source_model.set_result(result)
        self.proxy = ResultFilterProxyModel(self.source_model, self)
        self.view = CdwResultTableView(theme=self.theme)
        self.view.setObjectName("query_results")
        self.view.setModel(self.proxy)
        self.header = CdwFilterHeader(self.proxy, self.view, theme=self.theme)
        self.view.setHorizontalHeader(self.header)
        self.header.setSectionResizeMode(QHeaderView.Interactive)
        self.header.menuRequested.connect(self.open_filter)
        self.view.menuRequested.connect(self.open_filter)
        self.filter_popup = None
        layout = CdwVBoxLayout(self, role=LayoutRole.FLUSH, theme=self.theme)
        layout.addWidget(self.view)
        self.proxy.changed.connect(self.changed)
        self.view.fit_columns()

    def row_indices(self) -> tuple[int, ...]:
        return self.proxy.row_indices()

    def current_result(self) -> QueryResult:
        indices = self.proxy.selection()
        result = self.source_model.result
        return result if indices is None else replace(result, rows=tuple(result.rows[index] for index in indices))

    def open_filter(self, column: int):
        if not 0 <= column < self.source_model.columnCount():
            return None
        if self.proxy.prepare_choices(column):
            return self.filter_popup
        if self.filter_popup is not None:
            self.filter_popup.close()
            self.filter_popup.deleteLater()
        popup = ColumnFilterPopup(self.proxy, column, self, theme=self.theme)
        self.filter_popup = popup
        origin = self.header.mapToGlobal(QPoint(self.header.button_rect(column).left(), self.header.height()))
        available = self.screen().availableGeometry()
        popup.resize(min(popup.width(), available.width()), min(popup.height(), available.height()))
        origin.setX(max(available.left(), min(origin.x(), available.right() - popup.width() + 1)))
        origin.setY(max(available.top(), min(origin.y(), available.bottom() - popup.height() + 1)))
        popup.move(origin)
        popup.show()
        return popup
