"""Present a command preview and emit column choices without running commands."""

from qtpy.QtCore import QPoint, Qt, Signal
from qtpy.QtWidgets import QTableWidgetItem

from cdw.domain.parsing import ListSpec
from cdw.i18n import tr
from cdw.ui.models import ResultTableModel
from cdw.ui.preset_inputs import COLUMN_TYPE_LABELS, TAB_LITERAL
from cdw.ui.result_actions import ResultActionDialog
from cdw.ui.design.spec import DialogSize, LayoutRole
from cdw.ui.widgets import CdwCheckBox, CdwComboBox, CdwHBoxLayout, CdwLineEdit, CdwMenu, CdwTableWidget, CdwWidget


class ListOptionsDialog(ResultActionDialog):
    DIALOG_SIZE = DialogSize.SMALL

    def __init__(self, parent, spec: ListSpec | None = None):
        super().__init__(tr("list.title"), parent, theme=parent.theme)
        self.spec = spec
        separator = spec.separator if spec else ""
        self.separator = CdwLineEdit(TAB_LITERAL if separator == "\t" else separator, theme=self.theme)
        self.separator.setPlaceholderText(tr("list.separator_hint"))
        self.form.addRow(tr("list.separator"), self.separator)
        self.element = CdwComboBox(theme=self.theme)
        for key, label in COLUMN_TYPE_LABELS.items():
            self.element.addItem(label, key)
        self.element.setCurrentIndex(self.element.findData(spec.element_type if spec else ListSpec.element_type))
        self.form.addRow(tr("list.element_type"), self.element)
        options = CdwWidget(theme=self.theme)
        row = CdwHBoxLayout(options, role=LayoutRole.ROW, theme=self.theme)
        self.trim = CdwCheckBox(tr("list.trim"), theme=self.theme)
        self.trim.setChecked(spec.trim if spec else ListSpec.trim)
        self.drop_empty = CdwCheckBox(tr("list.drop_empty"), theme=self.theme)
        self.drop_empty.setChecked(spec.drop_empty if spec else ListSpec.drop_empty)
        row.addWidget(self.trim)
        row.addWidget(self.drop_empty)
        row.addStretch()
        self.form.addRow(None, options)
        self.finish(tr("plan.apply"), self._submit)
        self.separator.setFocus()

    def _submit(self):
        separator = self.separator.text()
        try:
            self.spec = ListSpec("\t" if separator == TAB_LITERAL else separator, self.element.currentData(),
                                 self.trim.isChecked(), self.drop_empty.isChecked())
        except ValueError as exc:
            self.feedback.setText(str(exc))
            return
        self.accept()


class PreviewTable(CdwTableWidget):
    column_type_selected = Signal(str, object)
    calculation_selected = Signal(int)
    calculated = ()
    TYPE_LABELS = COLUMN_TYPE_LABELS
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
        header.setSectionsClickable(bool(result.categories or self.calculated))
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
                text = ResultTableModel.display_text(value)
                self.setItem(row, column, QTableWidgetItem(text))

    def _set_heading(self, result, index, name, info):
        item = self.horizontalHeaderItem(index)
        dtype = result.types[index].split("(")[0]
        label = self.TYPE_LABELS.get(self.PREVIEW_TYPES.get(dtype), dtype)
        choice = self._column_types.get(name)
        if dtype == "List" and isinstance(choice, ListSpec):
            label = COLUMN_TYPE_LABELS[choice.element_type] + "[]"
        if info and info.converted and info.unit:
            label = info.unit
        item.setText(tr("units.type_header").format(column=name, type=label))
        details = []
        if choice is not None:
            display = (tr("list.title") if isinstance(choice, ListSpec)
                       else self.TYPE_LABELS.get(choice, choice.removeprefix("unit:")))
            details.append(tr("units.manual").format(type=display))
        if info and info.unit:
            details.append(tr("units.details").format(category=info.category, unit=info.unit))
            if info.eligible:
                details.append(tr("units.match").format(ratio=(info.eligible - info.unmatched) / info.eligible))
        if info and info.unmatched:
            details.append(tr("units.unmatched").format(count=info.unmatched))
        item.setData(Qt.AccessibleDescriptionRole, "\n".join(details))

    def _choose_column_type(self, index):
        result = self._result
        if not result or not 0 <= index < len(result.columns):
            return
        name = result.columns[index]
        if name in self.calculated:
            self.calculation_selected.emit(self.calculated.index(name))
            return
        if not result.categories:
            return
        current = self._column_types.get(name, "auto")
        menu = CdwMenu(self, theme=self.theme)

        def option(parent, key, label):
            action = parent.addAction(label)
            action.setData(key)
            action.setCheckable(True)
            action.setChecked(key == current or (key == "list" and isinstance(current, ListSpec)))

        option(menu, "auto", tr("units.auto"))
        for key, label in self.TYPE_LABELS.items():
            option(menu, key, label)
        option(menu, "list", tr("list.title"))
        categories = CdwMenu(tr("units.category"), menu, theme=self.theme)
        menu.addMenu(categories)
        for category, unit in result.categories:
            option(categories, "unit:" + category, tr("units.details").format(category=category, unit=unit))
        if self._column_types:
            menu.addSeparator()
            menu.addAction(tr("units.reset")).setData("reset")
        header = self.horizontalHeader()
        action = menu.exec(header.mapToGlobal(QPoint(header.sectionViewportPosition(index), header.height())))
        key = action.data() if action else None
        menu.deleteLater()
        if key == "list":
            dialog = ListOptionsDialog(self, current if isinstance(current, ListSpec) else None)
            try:
                if not dialog.exec():
                    return
                key = dialog.spec
            finally:
                dialog.deleteLater()
        if key is not None and key != current:
            self.column_type_selected.emit(name, key)
