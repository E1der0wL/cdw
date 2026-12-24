"""Present a command preview and emit column choices without running commands."""

from qtpy.QtCore import QPoint, Qt, Signal
from qtpy.QtWidgets import QTableWidgetItem

from cdw.i18n import tr
from cdw.ui.models import ResultTableModel
from cdw.ui.widgets import CdwMenu, CdwTableWidget


class PreviewTable(CdwTableWidget):
    column_type_selected = Signal(str, str)
    TYPE_LABELS = {
        "string": tr("units.string"), "integer": tr("units.integer"), "float": tr("units.float"),
        "date": tr("units.date"), "datetime": tr("units.datetime"), "time": tr("units.time"),
    }
    PREVIEW_TYPES = {"String": "string", "Int64": "integer", "Float64": "float",
                     "Date": "date", "Datetime": "datetime", "Time": "time"}

    def __init__(self, *, theme):
        super().__init__(0, 0, theme=theme)
        self.setObjectName("command_preview_table")
        self._result = None
        self._column_types = {}
        self.horizontalHeader().sectionClicked.connect(self._choose_column_type)

    @property
    def columns(self):
        return self._result.columns if self._result is not None else ()

    def reset_preview(self):
        self._result = None
        self.setRowCount(0)
        self.setColumnCount(0)

    def show_preview(self, result, column_types):
        self._result = result
        self._column_types = dict(column_types)
        self.setUpdatesEnabled(False)
        try:
            self._populate(result)
            self.fit_columns()
        finally:
            self.setUpdatesEnabled(True)

    def _populate(self, result):
        header = self.horizontalHeader()
        header.setSectionsClickable(bool(result.categories))
        header.setAccessibleDescription(tr("units.menu_hint") if result.categories else "")
        self.setColumnCount(len(result.columns))
        self.setRowCount(len(result.rows))
        self.setHorizontalHeaderLabels(result.columns)
        if result.categories:
            units = {info.column: info for info in result.units}
            for index, name in enumerate(result.columns):
                self._set_heading(result, index, name, units.get(name))
        for row, values in enumerate(result.rows):
            for column, value in enumerate(values):
                text = ResultTableModel.NULL_TEXT if value is None else str(value)
                self.setItem(row, column, QTableWidgetItem(text))

    def _set_heading(self, result, index, name, info):
        item = self.horizontalHeaderItem(index)
        dtype = result.types[index].split("(")[0]
        label = self.TYPE_LABELS.get(self.PREVIEW_TYPES.get(dtype), dtype)
        if info and info.converted and info.unit:
            label = info.unit
        item.setText(tr("units.type_header").format(column=name, type=label))
        details = []
        if name in self._column_types:
            choice = self._column_types[name]
            details.append(tr("units.manual").format(type=self.TYPE_LABELS.get(choice, choice.removeprefix("unit:"))))
        if info and info.unit:
            details.append(tr("units.details").format(category=info.category, unit=info.unit))
            if info.eligible:
                details.append(tr("units.match").format(ratio=(info.eligible - info.unmatched) / info.eligible))
        if info and info.unmatched:
            details.append(tr("units.unmatched").format(count=info.unmatched))
        item.setData(Qt.AccessibleDescriptionRole, "\n".join(details))

    def _choose_column_type(self, index):
        result = self._result
        if not result or not result.categories or not 0 <= index < len(result.columns):
            return
        name = result.columns[index]
        current = self._column_types.get(name, "auto")
        menu = CdwMenu(self, theme=self.theme)

        def option(parent, key, label):
            action = parent.addAction(label)
            action.setData(key)
            action.setCheckable(True)
            action.setChecked(key == current)

        option(menu, "auto", tr("units.auto"))
        for key, label in self.TYPE_LABELS.items():
            option(menu, key, label)
        categories = CdwMenu(tr("units.category"), menu, theme=self.theme)
        menu.addMenu(categories)
        for category, unit in result.categories:
            option(categories, "unit:" + category, tr("units.details").format(category=category, unit=unit))
        if self._column_types:
            menu.addSeparator()
            menu.addAction(tr("units.reset")).setData("reset")
        header = self.horizontalHeader()
        action = menu.exec(header.mapToGlobal(QPoint(header.sectionViewportPosition(index), header.height())))
        menu.deleteLater()
        if action and action.data() != current:
            self.column_type_selected.emit(name, action.data())
