"""Present a command preview and emit column choices without running commands."""

from qtpy.QtCore import QPoint, Qt, Signal

from cdw.domain.contracts import QueryResult
from cdw.domain.filtering import ColumnKind
from cdw.domain.parsing import ListSpec
from cdw.i18n import tr
from cdw.ui.context_menu import bind_readonly
from cdw.ui.models import ResultTableModel
from cdw.ui.preset_inputs import COLUMN_TYPE_LABELS, TAB_LITERAL
from cdw.ui.result_actions import ResultActionDialog
from cdw.ui.result_table import CdwColumnHeader, CdwResultTableView
from cdw.ui.design.spec import DialogSize, LayoutRole
from cdw.ui.widgets import CdwCheckBox, CdwComboBox, CdwHBoxLayout, CdwLineEdit, CdwCommandMenu, CdwWidget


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
        self.trim.setProperty("cdwFieldCheck", True)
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


class _PreviewHeader(CdwColumnHeader):
    def has_menu(self, column):
        return column in self.model().menu_columns if self.model() else False


class _PreviewModel(ResultTableModel):
    """Use the workspace cell renderer, keeping unit labels separate from source names."""

    menu_columns = frozenset()
    _headings = ()
    _KINDS = {"String": ColumnKind.TEXT, "Date": ColumnKind.DATE, "Datetime": ColumnKind.DATETIME,
              "Time": ColumnKind.TIME, "Boolean": ColumnKind.BOOLEAN}
    _LABELS = {ColumnKind.TEXT: "string", ColumnKind.DATE: "date",
               ColumnKind.DATETIME: "datetime", ColumnKind.TIME: "time"}

    @classmethod
    def _kind(cls, dtype):
        if dtype.startswith(("Int", "UInt", "Float", "Decimal")):
            return ColumnKind.NUMBER
        return cls._KINDS.get(dtype, ColumnKind.OTHER)

    def show_preview(self, result, column_types, calculated):
        dtypes = tuple(dtype.split("(")[0] for dtype in result.types)
        kinds = tuple(self._kind(dtype) for dtype in dtypes)
        self.menu_columns = frozenset(
            i for i, name in enumerate(result.columns)
            if name in calculated or (result.categories and (
                dtypes[i] not in ("List", "Array", "Struct") or isinstance(column_types.get(name), ListSpec)))
        )
        units = {info.column: info for info in result.units}
        self._headings = tuple(
            self._heading(name, dtypes[i], kinds[i], column_types.get(name), units.get(name))
            if i in self.menu_columns else (name, result.types[i])
            for i, name in enumerate(result.columns)
        )
        self.set_result(QueryResult(result.columns, result.types, result.rows, result.total_rows > len(result.rows),
                                    result.elapsed_seconds, kinds))

    def headerData(self, section, orientation, role=Qt.DisplayRole):
        if self.result is not None and orientation == Qt.Horizontal and 0 <= section < len(self._headings):
            if role == Qt.DisplayRole:
                return self._headings[section][0]
            if role == Qt.AccessibleDescriptionRole:
                return self._headings[section][1]
        return super().headerData(section, orientation, role)

    @classmethod
    def _heading(cls, name, dtype, kind, choice, info):
        label_key = cls._LABELS.get(kind)
        if kind == ColumnKind.NUMBER:
            label_key = "integer" if dtype.startswith(("Int", "UInt")) else "float"
        label = COLUMN_TYPE_LABELS.get(label_key, dtype)
        if dtype == "List" and isinstance(choice, ListSpec):
            label = COLUMN_TYPE_LABELS[choice.element_type] + "[]"
        if info and info.converted and info.unit:
            label = info.unit
        details = []
        if choice is not None:
            display = (tr("list.title") if isinstance(choice, ListSpec)
                       else COLUMN_TYPE_LABELS.get(choice, choice.removeprefix("unit:")))
            details.append(tr("units.manual").format(type=display))
        if info and info.unit:
            details.append(tr("units.details").format(category=info.category, unit=info.unit))
            if info.eligible:
                details.append(tr("units.match").format(ratio=(info.eligible - info.unmatched) / info.eligible))
        if info and info.unmatched:
            details.append(tr("units.unmatched").format(count=info.unmatched))
        return tr("units.type_header").format(column=name, type=label), "\n".join(details)


class PreviewTable(CdwResultTableView):
    column_type_selected = Signal(str, object)
    calculation_selected = Signal(int)
    calculated = ()

    def __init__(self, *, theme):
        super().__init__(theme=theme)
        self.setObjectName("command_preview_table")
        self._result = None
        self._column_types = {}
        self.setModel(_PreviewModel(self, theme=theme))
        header = _PreviewHeader(self, theme=theme)
        self.setHorizontalHeader(header)
        header.sectionClicked.connect(self._choose_column_type)
        header.menuRequested.connect(self._choose_column_type)
        self.menuRequested.connect(self._choose_column_type)
        bind_readonly(self)
        header.setContextMenuPolicy(Qt.CustomContextMenu)
        header.customContextMenuRequested.connect(lambda pos: self._choose_column_type(header.logicalIndexAt(pos)))

    @property
    def columns(self):
        return self._result.columns if self._result is not None else ()

    def reset_preview(self):
        self._result = None
        self.model().set_result(None)

    def show_preview(self, result, column_types):
        self._result = result
        self._column_types = dict(column_types)
        self.model().show_preview(result, self._column_types, self.calculated)
        header = self.horizontalHeader()
        header.setSectionsClickable(bool(self.model().menu_columns))
        header.setAccessibleDescription(tr("units.menu_hint") if result.categories else "")
        self.fit_columns()

    def _choose_column_type(self, index):
        result = self._result
        if not result or not 0 <= index < len(result.columns):
            return
        name = result.columns[index]
        if name in self.calculated:
            self.calculation_selected.emit(self.calculated.index(name))
            return
        if index not in self.model().menu_columns:
            return
        current = self._column_types.get(name, "auto")
        menu = CdwCommandMenu(self, theme=self.theme)

        def option(parent, key, label):
            action = parent.addAction(label)
            action.setData(key)
            action.setCheckable(True)
            action.setChecked(key == current or (key == "list" and isinstance(current, ListSpec)))

        option(menu, "auto", tr("units.auto"))
        for key, label in COLUMN_TYPE_LABELS.items():
            option(menu, key, label)
        option(menu, "list", tr("list.title"))
        categories = CdwCommandMenu(menu, theme=self.theme)
        categories.setTitle(tr("units.category"))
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
