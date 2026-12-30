"""Column pickers for a single transformation, shared by tasks and result pivots."""
from qtpy.QtCore import Qt
from qtpy.QtGui import QPalette
from qtpy.QtWidgets import QStyle, QStyledItemDelegate, QStyleOptionViewItem

from cdw.domain.calculations import AUTO_TYPE, RUNTIME_MODES, TEMPORAL_TYPES
from cdw.domain.contracts import CdwError
from cdw.i18n import tr
from cdw.ui.calculations import CalculationFields
from cdw.ui.result_actions import ResultActionDialog
from cdw.ui.design.icons import IconName
from cdw.ui.design.spec import DialogSize
from cdw.ui.row_editor import RowDeleteButton, RowEditor
from cdw.ui.unique_columns import UniqueColumns
from cdw.ui.widgets import CdwComboBox, CdwHBoxLayout, CdwLineEdit, CdwWidget


KINDS = {"merge": tr("plan.merge"), "join": tr("plan.join"), "group": tr("plan.group"),
         "filter": tr("plan.filter"), "sort": tr("plan.sort"), "pivot": tr("plan.pivot"),
         "select": tr("plan.select"), "rename": tr("plan.rename"), "cast": tr("plan.cast"),
         "dedup": tr("plan.dedup"), "replace": tr("plan.replace"), "fill": tr("plan.fill"),
         "calculate": tr("plan.calculate"), "limit": tr("plan.limit"), "tail": tr("plan.tail"),
         "list": tr("list.title"), "split": tr("plan.split"), "date": tr("plan.date"), "unpivot": tr("plan.unpivot")}
LIST_OPERATIONS = {
    "expand": tr("list.expand"), "length": tr("list.length"), "contains": tr("list.contains"),
    "extract": tr("list.extract"), "join": tr("list.join"),
}
LIST_SUFFIX = {"length": "count", "extract": "item", "join": "text"}
AGGREGATES = {"sum": tr("plan.sum"), "avg": tr("plan.avg"), "rows": tr("plan.row_count"),
              "count": tr("plan.count"), "distinct": tr("plan.distinct"), "min": tr("plan.min"),
              "max": tr("plan.max"), "median": tr("plan.median"), "stddev": tr("plan.stddev"),
              "first": tr("plan.first"), "last": tr("plan.last"), "concat": tr("plan.concat")}
JOINS = {"LEFT": tr("plan.left"), "INNER": tr("plan.inner"), "RIGHT": tr("plan.right"),
         "FULL": tr("plan.full"), "ANTI": tr("plan.anti"), "SEMI": tr("plan.semi")}
OPS = {op: op for op in ("=", "<>", ">", "<", ">=", "<=")}
OPS.update(contains=tr("plan.contains"), starts_with=tr("plan.starts"), ends_with=tr("plan.ends"),
           empty=tr("plan.empty"), filled=tr("plan.filled"))


class _JoinDelegate(QStyledItemDelegate):
    """Keep the SQL name aligned in both the popup and the closed field."""

    def paint(self, painter, option, index):
        item = QStyleOptionViewItem(option)
        self.initStyleOption(item, index)
        style = item.widget.style()
        rect = style.subElementRect(QStyle.SE_ItemViewItemText, item, item.widget)
        key = index.data(Qt.UserRole)
        sql = f"{key} JOIN"
        gap = self.parent().theme.current.metric("gap_small")
        width = rect.width() - item.fontMetrics.horizontalAdvance(sql) - gap
        item.text = item.fontMetrics.elidedText(JOINS[key], Qt.ElideRight, max(0, width))
        style.drawControl(QStyle.CE_ItemViewItem, item, painter, item.widget)
        role = QPalette.HighlightedText if item.state & QStyle.State_Selected else QPalette.Text
        painter.save()
        painter.setFont(item.font)
        painter.setPen(item.palette.color(role))
        painter.drawText(rect, Qt.AlignRight | Qt.AlignVCenter, sql)
        painter.restore()


def combo(theme, options, value=None):
    widget = CdwComboBox(theme=theme)
    items = options.items() if isinstance(options, dict) else ((v, v) for v in options)
    for key, label in items:
        widget.addItem(label, key)
    if value is not None:
        widget.setCurrentIndex(widget.findData(value))
    return widget


def field_value(widget):
    if isinstance(widget, CdwComboBox):
        value = widget.currentData()
        if value is None:
            raise ValueError(tr("plan.blank"))
        return value
    return widget.text()


class FieldRows(RowEditor):
    """An ordered list of typed tuples, without delimiter-based parsing."""
    def __init__(self, theme, choices, values):
        super().__init__(theme=theme)
        self.choices = choices
        self.rows = []
        self.add_button.clicked.connect(self._append_empty)
        for row in values or [()]:
            self.add(row)

    def _append_empty(self):
        self.add(())
        self.rows[-1][0].setFocus()
        self.reveal_add_button()

    def add(self, values):
        row = CdwWidget(theme=self.theme)
        layout = CdwHBoxLayout(row, theme=self.theme)
        widgets = []
        for index, choices in enumerate(self.choices):
            value = values[index] if index < len(values) else None
            if isinstance(choices, str):
                field = CdwLineEdit(value or "", theme=self.theme)
                field.setPlaceholderText(choices)
            else:
                field = combo(self.theme, choices, value)
            widgets.append(field)
            layout.addWidget(field, 1)
        remove = RowDeleteButton(theme=self.theme)
        remove.clicked.connect(lambda: self.remove(row, widgets))
        layout.addWidget(remove)
        self.entries.addWidget(row)
        self.rows.append(widgets)

    def remove(self, row, widgets):
        self.rows.remove(widgets)
        self.entries.removeWidget(row)
        row.hide()
        row.deleteLater()

    def values(self):
        return [[field_value(w) for w in row] for row in self.rows]


class StepDialog(ResultActionDialog):
    def __init__(self, kind, schemas, initial, parent, *, standalone=False, preparing=False, labels=None, register=False):
        wide = kind in ("join", "merge", "group", "pivot", "calculate")
        super().__init__(KINDS[kind], parent, theme=parent.theme,
                         first_section=tr("calc.settings") if kind == "calculate" else None,
                         dialog_size=DialogSize.LARGE if wide else DialogSize.MEDIUM)
        self.kind, self.schemas, self.initial = kind, schemas, initial
        self.fields = {}
        self.step = None
        self.name_edit = None
        options = labels or schemas.keys()
        self.base = combo(self.theme, options, initial["input"])
        if not standalone and not preparing:
            self.name_edit = CdwLineEdit(initial["name"], theme=self.theme)
            self.form.addRow(tr("plan.step_name"), self.name_edit)
        if not standalone:
            self.form.addRow(tr("plan.base"), self.base)
        self.right = None
        if kind in ("join", "merge"):
            default = next((key for key in schemas if key != initial["input"]), None)
            self.right = combo(self.theme, options, initial.get("right", default))
            self.form.addRow(tr("plan.target"), self.right)
            self.right.currentIndexChanged.connect(self._rebuild)
        self.base.currentIndexChanged.connect(self._rebuild)
        self.runtime = register or not preparing
        self._fixed_rows = self.form.rowCount()
        self._rebuild()
        self.register = register
        label = tr("plan.prepare") if preparing else tr("plan.apply")
        buttons = self.finish(tr("plan.register_step") if register else label, self._submit)
        if register:
            self.sql_button = buttons.add_action(tr("plan.prepare"), buttons.ButtonRole.ActionRole, icon=IconName.ADD)
            self.sql_button.clicked.connect(self._prepare_sql)
        if kind == "calculate" and register:
            self._calculation_mode()
        if kind == "list":
            self.base.currentIndexChanged.connect(self._list_availability)
            self._list_availability()

    def _field(self, key, label, options=None, *, multi=False, rows=False):
        saved = self.initial.get(key)
        if multi:
            field = UniqueColumns(saved or (), theme=self.theme)
            field.set_columns(options)
        elif rows:
            field = FieldRows(self.theme, options, saved)
        elif options is not None:
            field = combo(self.theme, options, saved)
        else:
            field = CdwLineEdit(str(saved or ""), theme=self.theme)
        self.fields[key] = field
        self.form.addRow(label, field)
        # Newly inserted rows otherwise remain hidden until Qt's next event.
        # _submit uses row visibility to omit only intentionally hidden options.
        if self.isVisible():
            field.show()
        return field

    def _rebuild(self):
        if self.kind == "calculate" and hasattr(self, "calculation"):
            self.calculation.set_columns(self.schemas.get(self.base.currentData(), {}))
            return
        while self.form.rowCount() > self._fixed_rows:
            self.form.removeRow(self._fixed_rows)
        self.fields = {}
        kind, add = self.kind, self._field
        schema = self.schemas.get(self.base.currentData(), {})
        cols = tuple(schema)
        other = tuple(self.schemas.get(self.right.currentData(), ())) if self.right else ()
        if kind == "join":
            labels = {key: f"{label} {key} JOIN" for key, label in JOINS.items()}
            mode = add("mode", tr("plan.join"), labels)
            mode.setItemDelegate(_JoinDelegate(mode))
            mode.setLabelDrawingMode(CdwComboBox.LabelDrawingMode.UseDelegate)
            pairs = add("pairs", tr("plan.on"), [cols, other], rows=True)
            if not self.initial.get("pairs") and pairs.rows:
                common = next((key for key in cols if key in other), None)
                if common:
                    for field in pairs.rows[0]:
                        field.setCurrentText(common)
            take = add("columns", tr("plan.import_cols"), other, multi=True)
            take.rows[0].field.setPlaceholderText(tr("plan.all"))
            def columns():
                self.form.setRowVisible(take, mode.currentData() not in ("ANTI", "SEMI"))
            mode.currentIndexChanged.connect(columns)
            columns()
        elif kind in ("merge", "dedup"):
            if kind == "merge":
                mapping = add("mapping", tr("plan.on"), {"auto": tr("plan.by_name"), "manual": tr("plan.mapped")})
                pairs = add("pairs", tr("plan.mapped"), [other, cols], rows=True)
                def mapped():
                    self.form.setRowVisible(pairs, mapping.currentData() == "manual")
                mapping.currentIndexChanged.connect(mapped)
                mapped()
            conflicts = {"ignore": tr("keys.ignore"), "update": tr("plan.overwrite")}
            if kind == "merge":
                conflicts = {"append": tr("plan.append"), **conflicts}
            conflict = add("conflict", tr("keys.conflict"), conflicts)
            keys = add("keys", tr("keys.columns"), cols, multi=True)
            match = add("match", tr("keys.match"), {"all": tr("keys.all"), "any": tr("keys.any")})
            def update():
                active = conflict.currentData() != "append"
                self.form.setRowVisible(keys, active)
                self.form.setRowVisible(match, active and len(keys.values()) > 1)
            conflict.currentIndexChanged.connect(update)
            keys.changed.connect(update)
            update()
        elif kind in ("group", "pivot"):
            add("groups", tr("plan.rows") if kind == "pivot" else tr("plan.gr"), cols, multi=True)
            if kind == "pivot":
                add("axes", tr("plan.axes"), cols, multi=True)
                add("totals", tr("plan.totals"), {"none": tr("plan.none"), "grand": tr("plan.grand"),
                                                   "both": tr("plan.both")})
            add("values", tr("plan.values"), [cols, AGGREGATES, tr("plan.output")], rows=True)
        elif kind == "filter":
            add("any", tr("plan.condition"), {False: tr("plan.all_cond"), True: tr("plan.any_cond")})
            add("conditions", tr("plan.filter"), [cols, OPS, tr("plan.value")], rows=True)
        elif kind == "sort":
            add("sort", tr("plan.order_by"), [cols, {"asc": tr("plan.asc"), "desc": tr("plan.desc")}], rows=True)
        elif kind == "select":
            add("columns", KINDS[kind], cols, multi=True)
        elif kind in ("rename", "cast"):
            types = ("VARCHAR", "BIGINT", "DOUBLE", "DATE", "TIMESTAMP", "BOOLEAN")
            add("pairs", KINDS[kind], [cols, types if kind == "cast" else tr("plan.output")], rows=True)
        elif kind in ("limit", "tail"):
            add("count", tr("plan.row_count"))
        elif kind == "unpivot":
            add("columns", tr("plan.axes"), cols, multi=True)
            add("key", tr("plan.label")).setPlaceholderText("key")
            add("value", tr("plan.value")).setPlaceholderText("value")
        elif kind == "list":
            lists = tuple(name for name, dtype in schema.items() if dtype.endswith("[]"))
            column = add("column", tr("plan.axes"), lists)
            if not lists:
                column.setPlaceholderText(tr("list.no_column"))
                column.setEnabled(False)
            operation = add("operation", tr("list.method"), LIST_OPERATIONS)
            add("value", tr("plan.value"))
            add("piece", tr("plan.piece")).setPlaceholderText("1")
            add("separator", tr("list.separator")).setPlaceholderText(tr("list.join_hint"))
            add("label", tr("plan.output"))
            operation.currentIndexChanged.connect(self._list_options)
            column.currentIndexChanged.connect(self._list_options)
            self._list_options()
        elif kind in ("split", "date"):
            add("column", tr("plan.axes"), cols)
            if kind == "split":
                add("separator", tr("ui.preset_dialog.labels.delimiter"))
                add("piece", tr("plan.piece")).setPlaceholderText("1")
            else:
                add("part", tr("plan.part"), {"year": tr("plan.year"), "month": tr("plan.month"),
                                               "day": tr("plan.day"), "isodow": tr("plan.weekday"),
                                               "hour": tr("plan.hour"), "minute": tr("plan.minute")})
            add("label", tr("plan.output"))
        elif kind in ("replace", "fill"):
            add("column", tr("plan.axes"), cols)
            if kind == "replace":
                add("old", tr("plan.before"))
            add("value", tr("plan.after"))
        elif kind == "calculate":
            self.calculation = CalculationFields(self.form, schema, self.theme, self.initial.get("calculation"),
                                                 runtime=self.runtime)
            self.calculation.mode.currentIndexChanged.connect(self._calculation_mode)
            self.calculation.submode.currentIndexChanged.connect(self._calculation_mode)
            self.calculation.hidden.toggled.connect(self._calculation_mode)
            self.calculation.dtype.currentTextChanged.connect(self._calculation_mode)
            self._calculation_mode()

    def _calculation_mode(self):
        if hasattr(self, "sql_button"):
            mode = self.calculation.active_mode()
            dtype = self.calculation.selected_type().upper()
            self.sql_button.setVisible(mode not in RUNTIME_MODES and not self.calculation.hidden.isChecked()
                                       and dtype != AUTO_TYPE and (dtype not in TEMPORAL_TYPES or mode == "date"))

    def _list_availability(self):
        available = self.fields["column"].count() > 0
        self.submit_button.setEnabled(available)
        if self.register:
            self.sql_button.setEnabled(available)
        self.feedback.clear()

    def _list_options(self):
        operation = self.fields["operation"].currentData()
        for key, target in (("piece", "extract"), ("separator", "join"), ("value", "contains")):
            self.form.setRowVisible(self.fields[key], operation == target)
        label = self.fields["label"]
        self.form.setRowVisible(label, operation in LIST_SUFFIX)
        if operation in LIST_SUFFIX:
            column = self.fields["column"].currentText()
            label.setPlaceholderText(f"{column}_{LIST_SUFFIX[operation]}")

    def _prepare_sql(self):
        self._submit()
        if self.step is not None:
            self.register = False

    def _submit(self):
        try:
            name = self.name_edit.text().strip() if self.name_edit is not None else self.initial["name"]
            step = dict(kind=self.kind, name=name, input=field_value(self.base))
            if self.right:
                step["right"] = field_value(self.right)
            for key, field in self.fields.items():
                if self.form.isRowVisible(field):
                    step[key] = list(field.values()) if hasattr(field, "values") else field_value(field)
            if self.kind == "calculate":
                step["calculation"] = self.calculation.value().to_dict()
            if self.kind == "list":
                if "label" in step:
                    step["label"] = step["label"].strip() or self.fields["label"].placeholderText()
                    names = self.schemas[step["input"]]
                    if step["label"].casefold() in {name.casefold() for name in names}:
                        raise ValueError(tr("plan.duplicate"))
                if step["operation"] == "extract":
                    position = step["piece"].strip() or "1"
                    if not position.isdecimal() or not 1 <= int(position) <= 2**63 - 1:
                        raise ValueError(tr("list.position_error"))
                    step["piece"] = int(position)
                if step["operation"] == "join" and step["separator"] == r"\t":
                    step["separator"] = "\t"
            if self.kind == "unpivot":
                step["key"] = step["key"] or "key"
                step["value"] = step["value"] or "value"
            if self.kind == "split":
                step["piece"] = int(step["piece"] or 1)
            if not step["name"] or any(not value for key, value in step.items() if key not in
                                      ("any", "value", "old", "columns", "groups")
                                      and not (self.kind == "list" and key == "separator")):
                raise ValueError(tr("plan.invalid"))
            if self.kind == "pivot" and set(step["groups"]).intersection(step["axes"]):
                raise ValueError(tr("plan.axis_conflict"))
            if (self.kind == "pivot" and not step["groups"]
                    or self.kind in ("select", "unpivot") and not step["columns"]):
                raise ValueError(tr("plan.blank"))
            if self.kind in ("limit", "tail") and int(step["count"]) <= 0:
                raise ValueError(tr("plan.invalid"))
            if self.kind == "rename" and any(not name for _, name in step["pairs"]):
                raise ValueError(tr("plan.invalid"))
            self.step = step
        except (CdwError, ValueError, KeyError) as error:
            self.feedback.setText(getattr(error, "details", "") or str(error))
            self.feedback.show()
            return
        self.accept()
