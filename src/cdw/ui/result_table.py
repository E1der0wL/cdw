"""A typed result table with independent Excel-style column filters and sorting."""

from __future__ import annotations

from cdw.i18n import tr

from dataclasses import replace

from qtpy.QtCore import QIdentityProxyModel, QPoint, QRect, QAbstractTableModel, QModelIndex, Qt, Signal
from qtpy.QtGui import QFontMetrics, QGuiApplication
from qtpy.QtWidgets import QHeaderView, QStyle, QStyleOptionHeader

from cdw.domain.contracts import QueryResult
from cdw.domain.filtering import (
    ColumnFilter, ColumnKind, FilterOperator, OPERAND_FREE_OPERATORS,
    compile_filter, distinct_values, operators_for, sort_key, typed_value,
)
from cdw.ui.design.icons import IconName
from cdw.ui.design.spec import ButtonVariant, LayoutRole, TextRole
from cdw.ui.filter_values import GroupedValues, VirtualValues
from cdw.ui.models import ResultTableModel
from cdw.ui.widgets import (
    CdwButton, CdwIconButton, CdwComboBox, CdwDialog, CdwFormLayout, CdwHBoxLayout,
    CdwLabel, CdwLineEdit, CdwScrollArea, CdwTableView,
    CdwVBoxLayout, CdwWidget, StyledWidgetMixin,
)

TEXT = {
    "title": tr('ui.result_table.text.title'), "ascending": tr('ui.result_table.text.ascending'), "descending": tr('ui.result_table.text.descending'), "unsort": tr('ui.result_table.text.unsort'),
    "type": tr('ui.result_table.text.type'),
    "condition": tr('ui.result_table.text.condition'), "first": tr('ui.result_table.text.first'), "second": tr('ui.result_table.text.second'), "search": tr('ui.result_table.text.search'),
    "all": tr('ui.result_table.text.all'), "select": tr('ui.result_table.text.select'), "deselect": tr('ui.result_table.text.deselect'),
    "apply": tr('ui.result_table.text.apply'), "cancel": tr('common.cancel'), "reset": tr('ui.result_table.text.reset'), "empty": tr('ui.result_table.text.empty'),
    "date": "YYYY-MM-DD", "datetime": "YYYY-MM-DD HH:MM:SS", "time": "HH:MM:SS", "number": tr('ui.result_table.text.number'),
    "text": tr('ui.result_table.text.text'), "regex": tr('ui.result_table.text.regex'),
    "tip": tr('ui.result_table.text.tip'),
    "year": tr('ui.result_table.text.year'), "month": tr('ui.result_table.text.month'), "day": tr('ui.result_table.text.day'),
}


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

    def rebuild(self, predicates, orders, keys):
        cell = self.source.cell
        rows = range(self.source.rowCount())
        if predicates:
            rows = [r for r in rows if all(check(cell(r, c)) for c, check in predicates.items())]
        elif orders:
            rows = list(rows)
        for col, direction in reversed(orders.items()):
            values = keys[col]
            descending = direction == Qt.DescendingOrder
            rows.sort(key=values.__getitem__, reverse=descending)
            if descending and rows and values[rows[0]][0]:
                # Stable sort keeps previous levels intact, including within NULLs.
                rows.sort(key=lambda row: values[row][0])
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

    def choices(self, column: int):
        if column not in self._choices:
            self._choices[column] = distinct_values(
                (self._source.cell(i, column) for i in range(self._source.rowCount())), self.kind(column))
        return self._choices[column]

    def apply_filter(self, column: int, specification: ColumnFilter):
        if not 0 <= column < self.sourceModel().columnCount():
            raise IndexError(column)
        predicate = compile_filter(self.kind(column), specification)
        if specification.active:
            self._filters[column] = specification
            self._predicates[column] = predicate
        else:
            self._filters.pop(column, None)
            self._predicates.pop(column, None)
        if self._predicates:
            self._activate_mapping()
        self._set_order(self._orders.copy())

    def clear_filter(self, column: int):
        self.apply_filter(column, ColumnFilter())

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

    def _set_order(self, orders):
        keys = {}
        for column in orders:
            if column in self._keys:
                keys[column] = self._keys[column]
            else:
                kind = self.kind(column)
                keys[column] = tuple(sort_key(self._source.cell(i, column), kind)
                                     for i in range(self._source.rowCount()))
        self._orders, self._keys = orders, keys
        if orders:
            self._activate_mapping()
        if self._mapping is not None:
            self._mapping.rebuild(self._predicates, orders, keys)
        self.changed.emit()

    def selection(self) -> tuple[int, ...] | None:
        # None requests the original order. An empty tuple means zero matching rows.
        if not self._filters and not self._orders:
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


class CdwFilterHeader(StyledWidgetMixin, QHeaderView):
    """A common header boundary: native sizing plus a Heroicons filter button."""

    HEADER_RESIZE_GRIP = 4
    HEADER_MINIMUM_CHARACTERS = 6
    SORT_SUFFIXES = {Qt.AscendingOrder: " ↑", Qt.DescendingOrder: " ↓"}


    filterRequested = Signal(int)

    def __init__(self, proxy: ResultFilterProxyModel, parent=None, *, theme=None):
        super().__init__(Qt.Horizontal, parent)
        self.proxy = proxy
        self._hover_column = -1
        self._pressed_column = -1
        self.setSectionsClickable(True)
        self.setMouseTracking(True)
        self.setDefaultAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        self.setAccessibleDescription(TEXT["tip"])
        self._bind_theme(theme)
        proxy.changed.connect(self.viewport().update)

    def apply_style(self, style):
        super().apply_style(style)
        minimum = (QFontMetrics(self.font()).horizontalAdvance("M" * CdwFilterHeader.HEADER_MINIMUM_CHARACTERS)
                   + style.metric("filter_header_button_width") + 2 * style.metric("padding_y"))
        self.setMinimumSectionSize(minimum)
        self.setMinimumHeight(max(style.metric("control_height"), QFontMetrics(self.font()).height() + 2 * style.metric("padding_y")))
        self.viewport().update()

    def sectionSizeFromContents(self, logical_index):
        size = super().sectionSizeFromContents(logical_index)
        if hasattr(self, "theme"):
            font = QFontMetrics(self.font())
            text = self._column_text(logical_index)
            # Reserve sort text before sorting so a full heading does not become
            # elided when the user clicks its sort/filter controls.
            label_width = max(font.horizontalAdvance(text + suffix + str(self.count())) for suffix in CdwFilterHeader.SORT_SUFFIXES.values())
            left, right = self._text_insets()
            size.setWidth(max(size.width(), label_width + left + right))
        return size

    def _column_text(self, column):
        return str(self.model().headerData(column, Qt.Horizontal, Qt.DisplayRole) or "") if self.model() else ""

    def _text_insets(self):
        style = self.theme.current
        padding = style.metric("padding_y")
        return padding, style.metric("filter_header_button_width") + CdwFilterHeader.HEADER_RESIZE_GRIP + padding

    def text_rect(self, column: int) -> QRect:
        left, right = self._text_insets()
        return QRect(self.sectionViewportPosition(column), 0, self.sectionSize(column), self.height()).adjusted(left, 0, -right, 0)

    def button_rect(self, column: int) -> QRect:
        width = self.theme.current.metric("filter_header_button_width")
        return QRect(self.sectionViewportPosition(column) + self.sectionSize(column) - width - CdwFilterHeader.HEADER_RESIZE_GRIP,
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
        button = QRect(self.button_rect(logical_index))
        button.setTop(rect.top())
        button.setHeight(rect.height())
        if self._hover_column == logical_index:
            painter.fillRect(button, style.colors["hover"])
        active = self.proxy.filter_for(logical_index).active
        text = self._column_text(logical_index)
        marker = ""
        levels = self.proxy.sort_levels
        for priority, (column, order) in enumerate(levels, 1):
            if column == logical_index:
                marker = self.SORT_SUFFIXES[order] + (str(priority) if len(levels) > 1 else "")
                break
        text_rect = self.text_rect(logical_index)
        text_rect.setTop(rect.top())
        text_rect.setHeight(rect.height())
        painter.setFont(self.font())
        painter.setPen(style.colors["accent_text" if active else "muted"])
        metrics = QFontMetrics(self.font())
        width = max(0, text_rect.width() - metrics.horizontalAdvance(marker))
        painter.drawText(text_rect, Qt.AlignLeft | Qt.AlignVCenter,
                         metrics.elidedText(text, Qt.ElideRight, width) + marker)
        icon_size = min(style.metric("icon"), button.width(), button.height())
        icon_rect = QRect(0, 0, icon_size, icon_size)
        icon_rect.moveCenter(button.center())
        self.theme.icons.icon(IconName.CHEVRON_DOWN, style.colors["accent_text" if active else "muted"]).paint(painter, icon_rect)
        painter.restore()

    def mouseMoveEvent(self, event):
        column = self.logicalIndexAt(event.position().toPoint())
        hovered = column if column >= 0 and self.button_rect(column).contains(event.position().toPoint()) else -1
        if hovered != self._hover_column:
            self._hover_column = hovered
            self.setCursor(Qt.PointingHandCursor if hovered >= 0 else Qt.ArrowCursor)
            self.viewport().update()
        super().mouseMoveEvent(event)

    def leaveEvent(self, event):
        self._hover_column = -1
        self.viewport().update()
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
                self.filterRequested.emit(column)
            event.accept()
            return
        super().mouseReleaseEvent(event)


class CdwResultTableView(CdwTableView):
    filterRequested = Signal(int)
    SAMPLE_CELLS = 1024
    SAMPLE_ROWS = 48
    SAMPLE_CHARACTERS = 80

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
            text = ResultTableModel.NULL_TEXT if value is None else str(value)
            width = max(width, metrics.horizontalAdvance(text[:self.SAMPLE_CHARACTERS]))
        return width + 2 * self.theme.current.metric("padding_x")

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Down and event.modifiers() == Qt.AltModifier and self.model().columnCount():
            self.filterRequested.emit(max(0, self.currentIndex().column()))
            event.accept()
            return
        super().keyPressEvent(event)


class ColumnFilterPopup(CdwDialog):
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
        self.setWindowFlags(Qt.Popup)
        self.proxy = proxy
        self.column = column
        self.kind = proxy.kind(column)
        self.initial_filter = proxy.filter_for(column)
        self.values = proxy.choices(column)
        self.setWindowTitle(TEXT["title"].format(name=proxy.result.columns[column], kind=ColumnFilterPopup.KIND_LABELS[self.kind]))
        outer = CdwVBoxLayout(self, role=LayoutRole.DIALOG, theme=self.theme)
        heading = CdwLabel(self.windowTitle(), role=TextRole.SECTION_HEADING, theme=self.theme)
        heading.setWordWrap(True)
        outer.addWidget(heading)
        self.type_label = CdwLabel(TEXT["type"].format(type=proxy.result.types[column]),
                                   role=TextRole.MUTED, theme=self.theme)
        self.type_label.setAccessibleDescription(self.KIND_HELP[self.kind])
        type_row = CdwHBoxLayout(theme=self.theme)
        type_row.addWidget(self.type_label)
        sheet_actions = getattr(parent, "sheet_actions", None)
        if sheet_actions is not None:
            self.type_button = CdwIconButton(tr("sheet.type"), icon=IconName.EDIT, theme=self.theme)
            self.type_button.clicked.connect(self.reject)
            self.type_button.clicked.connect(lambda: sheet_actions.column_dialog("type", column))
            type_row.addWidget(self.type_button)
        type_row.addStretch(1)
        outer.addLayout(type_row)
        order = CdwHBoxLayout(theme=self.theme)
        self.ascending_button = CdwButton(TEXT["ascending"], theme=self.theme)
        self.descending_button = CdwButton(TEXT["descending"], theme=self.theme)
        self.unsort_button = CdwButton(TEXT["unsort"], theme=self.theme)
        for button in (self.ascending_button, self.descending_button, self.unsort_button):
            order.addWidget(button)
        outer.addLayout(order)
        self.ascending_button.clicked.connect(lambda: self._sort(Qt.AscendingOrder))
        self.descending_button.clicked.connect(lambda: self._sort(Qt.DescendingOrder))
        self.unsort_button.clicked.connect(self._unsort)

        self.scroll = CdwScrollArea(theme=self.theme)
        body = CdwWidget(theme=self.theme)
        content = CdwVBoxLayout(body, role=LayoutRole.CONTENT, theme=self.theme)
        self.scroll.setWidget(body)
        outer.addWidget(self.scroll, 1)
        self.form = CdwFormLayout(role=LayoutRole.FORM, theme=self.theme)
        self.operator_combo = CdwComboBox(theme=self.theme)
        for operator in operators_for(self.kind):
            label = (ColumnFilterPopup.TEMPORAL_OPERATOR_LABELS.get(operator, ColumnFilterPopup.OPERATOR_LABELS[operator])
                     if self.kind in ColumnFilterPopup.TEMPORAL_KINDS else ColumnFilterPopup.OPERATOR_LABELS[operator])
            self.operator_combo.addItem(label, operator.value)
        self.lower_edit = CdwLineEdit(theme=self.theme)
        self.upper_edit = CdwLineEdit(theme=self.theme)
        self.boolean_combo = CdwComboBox(theme=self.theme)
        for label, value in ColumnFilterPopup.BOOLEAN_CHOICES:
            self.boolean_combo.addItem(label, value)
        self.form.addRow(TEXT["condition"], self.operator_combo)
        self.form.addRow(TEXT["first"], self.lower_edit)
        self.form.addRow(TEXT["second"], self.upper_edit)
        self.form.addRow(ColumnFilterPopup.KIND_LABELS[ColumnKind.BOOLEAN], self.boolean_combo)
        content.addLayout(self.form)
        self.search_edit = CdwLineEdit(theme=self.theme)
        self.search_edit.setPlaceholderText(TEXT["search"])
        content.addWidget(self.search_edit)
        selection = CdwHBoxLayout(theme=self.theme)
        self.select_button = CdwButton(TEXT["select"], theme=self.theme)
        self.deselect_button = CdwButton(TEXT["deselect"], theme=self.theme)
        selection.addWidget(self.select_button)
        selection.addWidget(self.deselect_button)
        content.addLayout(selection)
        selected = self.initial_filter.selected_keys
        if len(self.values) > self.TREE_VALUE_LIMIT and self.kind not in (ColumnKind.DATE, ColumnKind.DATETIME):
            self.values_tree = VirtualValues(self.values, selected, TEXT, self.theme)
        else:
            self.values_tree = GroupedValues(self.values, self.kind, selected, TEXT, self.theme)
            self.value_items = self.values_tree.value_items
            self.all_item = self.values_tree.all_item
        self.values_tree.setMinimumHeight(self.theme.current.metric("filter_values_height"))
        content.addWidget(self.values_tree, 1)
        self.error_label = CdwLabel(role=TextRole.ERROR, theme=self.theme)
        self.error_label.setWordWrap(True)
        self.error_label.hide()
        content.addWidget(self.error_label)
        actions = CdwHBoxLayout(theme=self.theme)
        self.reset_button = CdwButton(TEXT["reset"], icon=IconName.RESET, theme=self.theme)
        self.cancel_button = CdwButton(TEXT["cancel"], theme=self.theme)
        self.apply_button = CdwButton(TEXT["apply"], variant=ButtonVariant.PRIMARY, icon=IconName.CHECK, theme=self.theme)
        for button in (self.ascending_button, self.descending_button, self.unsort_button, self.select_button,
                       self.deselect_button, self.reset_button, self.cancel_button):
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
        self.select_button.clicked.connect(lambda: self.values_tree.select_visible(True))
        self.deselect_button.clicked.connect(lambda: self.values_tree.select_visible(False))
        self.search_edit.textChanged.connect(self.values_tree.search)
        self.operator_combo.currentIndexChanged.connect(self._condition_changed)
        self.lower_edit.setText(self.initial_filter.first)
        self.upper_edit.setText(self.initial_filter.second)
        if self.kind is ColumnKind.BOOLEAN and self.initial_filter.operator not in OPERAND_FREE_OPERATORS:
            self.boolean_combo.setCurrentIndex(self.boolean_combo.findData(
                "true" if typed_value(self.initial_filter.first, self.kind) else "false"))
        self.operator_combo.setCurrentIndex(self.operator_combo.findData(self.initial_filter.operator.value))
        self._condition_changed()
        self.resize(self.theme.current.metric("filter_popup_width"), self.theme.current.metric("filter_popup_height"))

    def _condition_changed(self, *_):
        operator = FilterOperator(self.operator_combo.currentData())
        needs_operand = operator not in OPERAND_FREE_OPERATORS
        self.form.setRowVisible(self.lower_edit, needs_operand and self.kind is not ColumnKind.BOOLEAN)
        self.form.setRowVisible(self.upper_edit, operator is FilterOperator.BETWEEN)
        self.form.setRowVisible(self.boolean_combo, needs_operand and self.kind is ColumnKind.BOOLEAN)
        single, lower, upper = ColumnFilterPopup.INPUT_LABELS[self.kind]
        label = ColumnFilterPopup.OPERATOR_LABELS[operator] if operator is FilterOperator.REGEX else (
            lower if operator is FilterOperator.BETWEEN else single)
        self.form.labelForField(self.lower_edit).setText(label)
        self.form.labelForField(self.upper_edit).setText(upper)
        placeholder = TEXT["regex"] if operator is FilterOperator.REGEX else TEXT.get(self.kind.value, TEXT["text"])
        self.lower_edit.setPlaceholderText(placeholder)
        self.upper_edit.setPlaceholderText(placeholder)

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
            self.scroll.ensureWidgetVisible(self.error_label)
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
        self.header.filterRequested.connect(self.open_filter)
        self.view.filterRequested.connect(self.open_filter)
        self.header.sectionClicked.connect(self._sort_header)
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

    def _sort_header(self, column):
        extend = bool(QGuiApplication.keyboardModifiers() & Qt.ShiftModifier)
        previous = dict(self.proxy.sort_levels).get(column)
        order = Qt.DescendingOrder if previous == Qt.AscendingOrder else Qt.AscendingOrder
        self.proxy.sort(column, order, extend=extend)

    def open_filter(self, column: int):
        if not 0 <= column < self.source_model.columnCount():
            return None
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
