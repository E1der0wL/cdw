"""Checkbox selection views for result column filters."""

from dataclasses import dataclass
from datetime import date, datetime, time

from qtpy.QtCore import QAbstractListModel, QModelIndex, QSignalBlocker, Qt
from qtpy.QtWidgets import QListView, QTreeWidgetItem

from cdw.domain.filtering import ColumnKind
from cdw.i18n import tr
from cdw.ui.primitives import StyledWidgetMixin
from cdw.ui.table_widgets import CdwTreeWidget, IndicatorDelegate


@dataclass(frozen=True)
class TemporalIndex:
    """Group by displayed wall time, keeping raw keys for offsets and fractions."""

    levels: tuple[str, ...]
    paths: tuple[tuple, ...]
    search_text: tuple[str, ...]

    @classmethod
    def build(cls, values, kind):
        levels = ("year", "month", "day", "hour", "minute", "second")
        if kind == ColumnKind.DATE:
            levels = levels[:3]
        elif kind == ColumnKind.TIME:
            levels = levels[3:]
        parser = {ColumnKind.DATE: date, ColumnKind.TIME: time, ColumnKind.DATETIME: datetime}[kind]
        labels = {
            "year": tr("ui.result_table.text.year"), "month": tr("ui.result_table.text.month"),
            "day": tr("ui.result_table.text.day"), "hour": tr("ui.result_table.text.hour"),
            "minute": tr("ui.result_table.text.minute"), "second": tr("ui.result_table.text.seconds"),
        }
        cache = {}

        def label(name, n):
            if (name, n) not in cache:
                cache[name, n] = labels[name].format(**{name: n})
            return cache[name, n]

        paths, search = [], []
        for value in values:
            raw = value.value
            try:
                stamp = raw if isinstance(raw, parser) else parser.fromisoformat(str(raw))
                path = tuple(label(name, getattr(stamp, name)) for name in levels)
            except ValueError:
                path = ()
            paths.append(path)
            search.append(" ".join((value.label.casefold(), *path)))
        return cls(levels, tuple(paths), tuple(search))


class GroupedValues(CdwTreeWidget):
    """Materialize only expanded branches. Check state belongs to the original values."""

    AUTO_EXPAND_LIMIT = 256

    def __init__(self, values, selected, index, theme):
        super().__init__(theme=theme)
        self.setItemDelegate(IndicatorDelegate(self))
        self.setProperty("cdwInsetTree", True)
        self.setProperty("cdwFilterValues", True)
        self.setRootIsDecorated(index is not None)
        self.setHeaderHidden(True)
        self.setUniformRowHeights(True)
        self.setSelectionMode(self.SelectionMode.NoSelection)
        self.values, self._index = values, index
        self.value_items = {}
        self._visible = range(len(values))
        self._checked = (set(self._visible) if selected is None else
                         {i for i, v in enumerate(values) if v.key in selected})
        self.itemExpanded.connect(self._expand)
        self.itemChanged.connect(self._toggle)
        self._rebuild()

    def _rebuild(self):
        with QSignalBlocker(self):
            self.value_items.clear()
            self.clear()
            self._populate(self, self._visible, 0)

    def _populate(self, parent, rows, depth):
        groups = {}
        for i in rows:
            path = self._index.paths[i] if self._index else ()
            key = path[depth] if depth < len(path) else i
            groups.setdefault(key, []).append(i)
        for key, members in groups.items():
            raw = isinstance(key, int)
            text = self.values[key].label if raw else key
            item = QTreeWidgetItem(parent, [text])
            item.rows = members
            item.depth = depth + 1
            self._sync(item)
            if raw:
                self.value_items[self.values[key].key] = item
                continue
            level = self._index.levels[depth]
            if level == "day" and len(self._visible) <= self.AUTO_EXPAND_LIMIT:
                for i in members:
                    self.value_items[self.values[i].key] = item
            if item.depth < len(self._index.levels) or len(members) > 1:
                item.setChildIndicatorPolicy(QTreeWidgetItem.ShowIndicator)
                if len(self._visible) <= self.AUTO_EXPAND_LIMIT and level in ("year", "month", "hour"):
                    self._populate(item, members, item.depth)
                    item.setExpanded(True)

    def _expand(self, item):
        if not item.childCount():
            with QSignalBlocker(self):
                self._populate(item, item.rows, item.depth)

    def _sync(self, item):
        count = sum(i in self._checked for i in item.rows)
        item.setCheckState(0, Qt.Checked if count == len(item.rows) else
                           Qt.PartiallyChecked if count else Qt.Unchecked)

    def _sync_children(self, parent):
        for i in range(parent.childCount()):
            child = parent.child(i)
            self._sync(child)
            self._sync_children(child)

    def _toggle(self, item):
        update = self._checked.update if item.checkState(0) == Qt.Checked else self._checked.difference_update
        update(item.rows)
        with QSignalBlocker(self):
            self._sync_children(item)
            while (item := item.parent()) is not None:
                self._sync(item)

    def search(self, text):
        needle = text.strip().casefold()
        if self._index:
            self._visible = ([i for i, s in enumerate(self._index.search_text) if needle in s]
                             if needle else range(len(self.values)))
            self._rebuild()
        else:
            self._visible = []
            for i, value in enumerate(self.values):
                match = needle in value.label.casefold()
                self.value_items[value.key].setHidden(not match)
                if match:
                    self._visible.append(i)

    def select_visible(self, selected):
        update = self._checked.update if selected else self._checked.difference_update
        update(self._visible)
        with QSignalBlocker(self):
            self._sync_children(self.invisibleRootItem())

    def counts(self):
        total = len(self._checked)
        visible = len(self._visible)
        return total, visible, total if visible == len(self.values) else sum(i in self._checked for i in self._visible)

    def selected_keys(self):
        if len(self._checked) == len(self.values):
            return None
        return frozenset(self.values[i].key for i in self._checked)


@dataclass(frozen=True)
class ValueIndex:
    search_text: tuple[str, ...]
    keys: frozenset

    @classmethod
    def build(cls, values):
        return cls(tuple(item.label.casefold() for item in values), frozenset(item.key for item in values))


class ValueListModel(QAbstractListModel):
    """Keep selection independent of search and materialize only visible cells."""

    def __init__(self, values, selected, parent, index):
        super().__init__(parent)
        self._values = self._visible = values
        self._search_text = index.search_text
        self._keys = index.keys
        self._checked = self._keys if selected is None else set(selected & self._keys)
        self._checked_visible = len(self._checked)

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self._visible)

    def flags(self, index):
        return (Qt.ItemIsEnabled | Qt.ItemIsUserCheckable) if index.isValid() else Qt.NoItemFlags

    def data(self, index, role=Qt.DisplayRole):
        if not index.isValid():
            return None
        item = self._visible[index.row()]
        if role == Qt.DisplayRole:
            return item.label
        if role == Qt.CheckStateRole:
            return Qt.Checked if item.key in self._checked else Qt.Unchecked
        return None

    def setData(self, index, value, role=Qt.EditRole):
        if role != Qt.CheckStateRole or not index.isValid():
            return False
        checked = Qt.CheckState(value) == Qt.Checked
        key = self._visible[index.row()].key
        if checked == (key in self._checked):
            return True
        if self._checked is self._keys:
            self._checked = set(self._keys)
        (self._checked.add if checked else self._checked.discard)(key)
        self._checked_visible += 1 if checked else -1
        self.dataChanged.emit(index, index, [Qt.CheckStateRole])
        return True

    def counts(self):
        return len(self._checked), len(self._visible), self._checked_visible

    def search(self, text):
        needle = text.casefold()
        visible = tuple(v for v, s in zip(self._values, self._search_text) if needle in s) if needle else self._values
        self.beginResetModel()
        self._visible = visible
        self._checked_visible = (sum(v.key in self._checked for v in visible) if needle else len(self._checked))
        self.endResetModel()

    def select_visible(self, selected):
        if self._visible is self._values:
            self._checked = self._keys if selected else set()
        else:
            if self._checked is self._keys:
                self._checked = set(self._keys)
            update = self._checked.update if selected else self._checked.difference_update
            update(value.key for value in self._visible)
        self._checked_visible = len(self._visible) if selected else 0
        if self._visible:
            self.dataChanged.emit(self.index(0), self.index(len(self._visible) - 1), [Qt.CheckStateRole])

    def selected_keys(self):
        return None if len(self._checked) == len(self._keys) else frozenset(self._checked)


class VirtualValues(StyledWidgetMixin, QListView):
    def __init__(self, values, selected, theme, index):
        super().__init__()
        self.setProperty("cdwFilterValues", True)
        self._bind_theme(theme)
        self.setItemDelegate(IndicatorDelegate(self))
        self.setModel(ValueListModel(values, selected, self, index))
        self.setSelectionMode(self.SelectionMode.NoSelection)
        self.setUniformItemSizes(True)

    def counts(self):
        return self.model().counts()

    def search(self, text):
        self.model().search(text)

    def select_visible(self, selected):
        self.model().select_visible(selected)

    def selected_keys(self):
        return self.model().selected_keys()
