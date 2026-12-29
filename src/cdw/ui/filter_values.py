"""Checkbox selection views for result column filters."""

from dataclasses import dataclass
from datetime import date, datetime

from qtpy.QtCore import QAbstractListModel, QModelIndex, Qt
from qtpy.QtWidgets import QTreeWidgetItem

from cdw.domain.filtering import ColumnKind
from cdw.ui.table_widgets import CdwTableView, CdwTreeWidget, IndicatorDelegate


class GroupedValues(CdwTreeWidget):
    def __init__(self, values, kind, selected, labels, theme):
        super().__init__(theme=theme)
        self.setItemDelegate(IndicatorDelegate(self))
        self.setHeaderHidden(True)
        self.setUniformRowHeights(True)
        self.setSelectionMode(self.SelectionMode.NoSelection)
        self.values, self.kind, self.labels = values, kind, labels
        self.value_items = {}
        self._leaves = []
        self._all_keys = frozenset(value.key for value in values)
        self._initial_keys = self._all_keys if selected is None else selected
        self._build_values()

    def _branch(self, parent, text):
        item = QTreeWidgetItem(parent, [text])
        item.setFlags(item.flags() | Qt.ItemIsUserCheckable | Qt.ItemIsAutoTristate)
        item.setCheckState(0, Qt.Unchecked)
        return item

    def _leaf(self, parent, text, values, search):
        keys = frozenset(value.key for value in values)
        item = QTreeWidgetItem(parent, [text])
        item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
        selected = keys & self._initial_keys
        item.setCheckState(0, Qt.Checked if selected == keys else Qt.PartiallyChecked if selected else Qt.Unchecked)
        self._leaves.append((item, keys, search.casefold()))
        for key in keys:
            self.value_items[key] = item
        return item

    def _build_values(self):
        self.all_item = self._branch(self, self.labels["all"])
        years, months, days = {}, {}, {}
        for value in self.values:
            if self.kind in (ColumnKind.DATE, ColumnKind.DATETIME) and isinstance(value.value, date):
                day = value.value.date() if isinstance(value.value, datetime) else value.value
                days.setdefault(day, []).append(value)
            else:
                self._leaf(self.all_item, value.label, [value], value.label)
        for day, values in sorted(days.items()):
            if day.year not in years:
                years[day.year] = self._branch(self.all_item, self.labels["year"].format(year=day.year))
            month_key = (day.year, day.month)
            if month_key not in months:
                months[month_key] = self._branch(years[day.year], self.labels["month"].format(month=day.month))
            search = " ".join([str(day.year), self.labels["month"].format(month=day.month), *(value.label for value in values)])
            self._leaf(months[month_key], self.labels["day"].format(day=day.day), values, search)
        self.all_item.setExpanded(True)
        for year in years.values():
            year.setExpanded(True)
        for month in months.values():
            month.setExpanded(True)
        if not self.values:
            self.all_item.setText(0, self.labels["empty"])
            self.all_item.setDisabled(True)

    def search(self, text):
        needle = text.casefold()
        for item, _, search in self._leaves:
            item.setHidden(bool(needle and needle not in search))

        def update_branch(item):
            if not item.childCount():
                return not item.isHidden()
            visible = any([update_branch(item.child(index)) for index in range(item.childCount())])
            item.setHidden(not visible)
            return visible

        update_branch(self.all_item)

    def select_visible(self, selected):
        for item, _, _ in self._leaves:
            if not item.isHidden():
                item.setCheckState(0, Qt.Checked if selected else Qt.Unchecked)

    def selected_keys(self):
        keys = set()
        for item, values, _ in self._leaves:
            if item.checkState(0) == Qt.Checked:
                keys.update(values)
            elif item.checkState(0) == Qt.PartiallyChecked:
                keys.update(values & self._initial_keys)
        return None if keys == self._all_keys else frozenset(keys)


@dataclass(frozen=True)
class ValueIndex:
    search_text: tuple[str, ...]
    keys: frozenset

    @classmethod
    def build(cls, values):
        return cls(tuple(item.label.casefold() for item in values), frozenset(item.key for item in values))


class ValueListModel(QAbstractListModel):
    """Keep selection independent of search and materialize only visible cells."""

    def __init__(self, values, selected, all_label, parent, index):
        super().__init__(parent)
        self._values = self._visible = values
        self._search_text = index.search_text
        self._keys = index.keys
        self._checked = self._keys if selected is None else set(selected & self._keys)
        self._all_label = all_label

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() or not self._visible else len(self._visible) + 1

    def flags(self, index):
        return (Qt.ItemIsEnabled | Qt.ItemIsUserCheckable) if index.isValid() else Qt.NoItemFlags

    def data(self, index, role=Qt.DisplayRole):
        if not index.isValid():
            return None
        row = index.row()
        if role == Qt.DisplayRole:
            return self._visible[row - 1].label if row else self._all_label
        if role == Qt.CheckStateRole:
            if row:
                return Qt.Checked if self._visible[row - 1].key in self._checked else Qt.Unchecked
            if len(self._checked) == len(self._keys):
                return Qt.Checked
            return Qt.PartiallyChecked if self._checked else Qt.Unchecked
        return None

    def setData(self, index, value, role=Qt.EditRole):
        if role != Qt.CheckStateRole or not index.isValid():
            return False
        checked = Qt.CheckState(value) == Qt.Checked
        if not index.row():
            self._checked = self._keys if checked else set()
            self._refresh()
        else:
            key = self._visible[index.row() - 1].key
            if self._checked is self._keys:
                self._checked = set(self._keys)
            (self._checked.add if checked else self._checked.discard)(key)
            self.dataChanged.emit(index, index, [Qt.CheckStateRole])
            self.dataChanged.emit(self.index(0), self.index(0), [Qt.CheckStateRole])
        return True

    def _refresh(self):
        if self._visible:
            self.dataChanged.emit(self.index(0), self.index(len(self._visible)), [Qt.CheckStateRole])

    def search(self, text):
        needle = text.casefold()
        visible = tuple(v for v, s in zip(self._values, self._search_text) if needle in s) if needle else self._values
        self.beginResetModel()
        self._visible = visible
        self.endResetModel()

    def select_visible(self, selected):
        if self._visible is self._values:
            self._checked = self._keys if selected else set()
        else:
            if self._checked is self._keys:
                self._checked = set(self._keys)
            update = self._checked.update if selected else self._checked.difference_update
            update(value.key for value in self._visible)
        self._refresh()

    def selected_keys(self):
        return None if len(self._checked) == len(self._keys) else frozenset(self._checked)


class VirtualValues(CdwTableView):
    def __init__(self, values, selected, labels, theme, index):
        super().__init__(theme=theme)
        self.setItemDelegate(IndicatorDelegate(self))
        self.setModel(ValueListModel(values, selected, labels["all"], self, index))
        self.setSelectionMode(self.SelectionMode.NoSelection)
        self.setShowGrid(False)
        self.horizontalHeader().hide()
        self.horizontalHeader().setStretchLastSection(True)
        self.verticalHeader().hide()

    def search(self, text):
        self.model().search(text)

    def select_visible(self, selected):
        self.model().select_visible(selected)

    def selected_keys(self):
        return self.model().selected_keys()
