"""Column pickers for a single transformation, shared by tasks and result pivots."""
from types import MappingProxyType

from qtpy.QtCore import QSignalBlocker, Qt, Signal
from qtpy.QtGui import QPalette
from qtpy.QtWidgets import QStyle, QStyledItemDelegate, QStyleOptionViewItem

from cdw.domain.calculations import operation_kind
from cdw.domain.join_keys import JoinKeys, default_key, key_options
from cdw.domain.steps import CAST_TYPES
from cdw.domain.sql_names import valid_name
from cdw.domain.temporal import DATE_PARTS, TIME_PARTS
from cdw.i18n import tr
from cdw.ui.calculations import CalculationFields
from cdw.ui.option_form import OptionForm
from cdw.ui.row_editor import RowEditor
from cdw.ui.temporal import TemporalEdit
from cdw.ui.unique_columns import UniqueColumns
from cdw.ui.widgets import CdwComboBox, CdwLineEdit, CdwWidget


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
    def __init__(self, theme, choices, values, *, title, headers, batch=False, value_schema=None):
        super().__init__(theme=theme, title=title, headers=headers, batch=batch)
        self.value_schema = value_schema
        self.choices = choices
        for row in values or [()]:
            self.add(row)

    def append_empty(self):
        self.add(())
        self.rows[-1][0].setFocus()
        self.reveal_last_row()

    def add(self, values):
        widgets = []
        for index, choices in enumerate(self.choices):
            value = values[index] if index < len(values) else None
            if isinstance(choices, str):
                if self.value_schema is not None:
                    field = TemporalEdit(value or "", theme=self.theme)
                    field.bind_column(widgets[0], self.value_schema)
                else:
                    field = CdwLineEdit(value or "", theme=self.theme)
                field.setPlaceholderText(choices)
            else:
                field = combo(self.theme, choices, value)
            widgets.append(field)
            field.setAccessibleName(self.table.horizontalHeaderItem(index).text())
        self.append_row(widgets, widgets)

    def values(self):
        return [[field_value(w) for w in row] for row in self.rows]


class JoinRows(FieldRows):
    """Each pair owns its output policy, independent of the right-hand payload."""
    minimum_rows = 1
    changed = Signal()
    LABELS = {"left": tr("tools.keep_left"), "right": tr("tools.keep_right"),
              "both": tr("tools.both"), "combine": tr("tools.combine"), "omit": tr("tools.omit")}

    def __init__(self, theme, left, right, mode, pairs, outputs):
        self.mode = mode
        values = [(a, b, outputs[i] if outputs else None) for i, (a, b) in enumerate(pairs or ())]
        super().__init__(theme, (left, right, self.LABELS), values, title=tr("plan.on"),
                         headers=(tr("tools.left"), tr("tools.right"), tr("tools.output")))
        mode.currentIndexChanged.connect(self._mode_changed)

    def add(self, values):
        super().add(values)
        left, right, output = self.rows[-1]
        for field in (left, right, output):
            field.setMinimumContentsLength(5)
        if not values:
            used = {a.currentData() for a, _, _ in self.rows[:-1]}
            for key in self.choices[0]:
                if key not in used and key in self.choices[1]:
                    left.setCurrentIndex(left.findData(key))
                    right.setCurrentIndex(right.findData(key))
                    break
        output.setProperty("chosenKey", values[2] if values else None)
        self._options(output)
        output.currentIndexChanged.connect(lambda: output.setProperty("chosenKey", output.currentData()))
        right.currentIndexChanged.connect(self.changed)
        self.changed.emit()

    def _options(self, output):
        mode = self.mode.currentData()
        selected = output.property("chosenKey")
        with QSignalBlocker(output):
            output.clear()
            for key in key_options(mode):
                output.addItem(self.LABELS[key], key)
            output.setCurrentIndex(output.findData(selected if selected in key_options(mode) else default_key(mode)))

    def _mode_changed(self):
        for _, _, output in self.rows:
            self._options(output)
        self.changed.emit()

    def rows_changed(self):
        self.changed.emit()


class StepForm(CdwWidget):
    def __init__(self, kind, schemas, initial, *, theme, standalone, preparing, labels, register, environments=None):
        self.environments = environments
        super().__init__(theme=theme)
        self.form = OptionForm(theme=theme)
        self.setLayout(self.form)
        if kind == "calculate":
            self.form.add_section(tr("calc.settings"))
        elif preparing:
            self.form.add_section(tr("tools.input"))
        self.kind, self.schemas, self.initial = kind, schemas, initial
        self.fields = {}
        self.name_edit = None
        options = labels or schemas.keys()
        self.base = combo(self.theme, options, initial["input"])
        if not standalone and not preparing:
            self.name_edit = CdwLineEdit(initial["name"], theme=self.theme)
            self.form.addRow(tr("plan.step_name"), self.name_edit)
        self.base.setAccessibleName(tr("plan.base"))
        self.right = None
        if kind in ("join", "merge"):
            default = next((key for key in schemas if key != initial["input"]), None)
            self.right = combo(self.theme, options, initial.get("right", default))
            self.right.setAccessibleName(tr("plan.target"))
            self.right.currentIndexChanged.connect(self._rebuild)
        if not standalone:
            self.form.addRow(tr("plan.base"), self.base)
        if self.right:
            self.form.addRow(tr("plan.target"), self.right)
        self.base.currentIndexChanged.connect(self._rebuild)
        self.runtime = register or not preparing
        self._fixed_rows = self.form.rowCount()
        self._rebuild()

    def _field(self, key, label, options=None, *, multi=False, headers=(), value_schema=None):
        saved = self.initial.get(key)
        if not hasattr(value_schema, "get"):
            value_schema = None
        if multi:
            field = UniqueColumns(saved or (), theme=self.theme, title=label, all_when_empty=self.kind == "join")
            field.set_columns(options)
        elif headers:
            field = FieldRows(self.theme, options, saved, title=label, headers=headers, value_schema=value_schema)
        elif options is not None:
            field = combo(self.theme, options, saved)
        elif value_schema is not None:
            field = TemporalEdit(str(saved or ""), theme=self.theme)
            field.bind_column(self.fields["column"], value_schema, element=self.kind == "list")
        else:
            field = CdwLineEdit(str(saved or ""), theme=self.theme)
        self.fields[key] = field
        if multi:
            self.form.addRow(field)
        elif isinstance(field, RowEditor):
            field.add_to(self.form)
        else:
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
        schema = self.schemas.get(self.base.currentData(), {})
        self.BUILDERS[self.kind](self, schema)

    def _build_join(self, schema):
        cols = tuple(schema)
        other = tuple(self.schemas.get(self.right.currentData(), ())) if self.right else ()
        labels = {key: f"{label} {key} JOIN" for key, label in JOINS.items()}
        self.form.add_section(tr("tools.join_settings"))
        mode = self._field("mode", tr("tools.join_method"), labels)
        mode.setItemDelegate(_JoinDelegate(mode))
        mode.setLabelDrawingMode(CdwComboBox.LabelDrawingMode.UseDelegate)
        pairs = JoinRows(self.theme, cols, other, mode, self.initial.get("pairs"), self.initial.get("key_outputs"))
        self.fields["pairs"] = pairs
        pairs.add_to(self.form)
        if self.isVisible():
            pairs.show()
        take = self._field("columns", tr("plan.import_cols"), other, multi=True)

        def columns():
            keys = {field.currentData() for _, field, _ in pairs.rows}
            take.set_columns([name for name in other if name not in keys])
            self.form.setRowVisible(take, mode.currentData() not in ("ANTI", "SEMI") and bool(take.columns))

        pairs.changed.connect(columns)
        columns()

    def _build_merge(self, schema):
        cols = tuple(schema)
        other = tuple(self.schemas.get(self.right.currentData(), ())) if self.right else ()
        if self.kind == "merge":
            mapping = self._field("mapping", tr("plan.on"), {"auto": tr("plan.by_name"), "manual": tr("plan.mapped")})
            pairs = self._field("pairs", tr("plan.mapped"), [other, cols],
                        headers=(tr("tools.right"), tr("tools.left")))
            def mapped():
                self.form.setRowVisible(pairs, mapping.currentData() == "manual")
            mapping.currentIndexChanged.connect(mapped)
            mapped()
        conflicts = {"ignore": tr("keys.ignore"), "update": tr("plan.overwrite")}
        if self.kind == "merge":
            conflicts = {"append": tr("plan.append"), **conflicts}
        conflict = self._field("conflict", tr("keys.conflict"), conflicts)
        keys = self._field("keys", tr("keys.columns"), cols, multi=True)
        match = self._field("match", tr("keys.match"), {"all": tr("keys.all"), "any": tr("keys.any")})
        def update():
            active = conflict.currentData() != "append"
            self.form.setRowVisible(keys, active)
            self.form.setRowVisible(match, active and len(keys.values()) > 1)
        conflict.currentIndexChanged.connect(update)
        keys.changed.connect(update)
        update()

    def _build_group(self, schema):
        cols = tuple(schema)
        self._field("groups", tr("plan.rows") if self.kind == "pivot" else tr("plan.gr"), cols, multi=True)
        if self.kind == "pivot":
            self._field("axes", tr("plan.axes"), cols, multi=True)
            self._field("totals", tr("plan.totals"), {"none": tr("plan.none"), "grand": tr("plan.grand"),
                                               "both": tr("plan.both")})
        self._field("values", tr("plan.values"), [cols, AGGREGATES, tr("plan.output")],
            headers=(tr("calc.field"), tr("calc.operator"), tr("plan.output")))

    def _build_filter(self, schema):
        cols = tuple(schema)
        self._field("any", tr("plan.condition"), {False: tr("plan.all_cond"), True: tr("plan.any_cond")})
        self._field("conditions", tr("plan.filter"), [cols, OPS, tr("plan.value")], value_schema=schema,
            headers=(tr("sheet.name"), tr("plan.condition"), tr("plan.value")))

    def _build_sort(self, schema):
        cols = tuple(schema)
        self._field("sort", tr("plan.order_by"), [cols, {"asc": tr("plan.asc"), "desc": tr("plan.desc")}],
            headers=(tr("sheet.name"), tr("plan.sort")))

    def _build_select(self, schema):
        cols = tuple(schema)
        self._field("columns", KINDS[self.kind], cols, multi=True)

    def _build_rename(self, schema):
        cols = tuple(schema)
        self._field("pairs", KINDS[self.kind], [cols, CAST_TYPES if self.kind == "cast" else tr("plan.output")],
            headers=(tr("calc.field"), tr("sheet.dtype") if self.kind == "cast" else tr("plan.output")))

    def _build_limit(self, schema):
        self._field("count", tr("plan.row_count"))

    def _build_unpivot(self, schema):
        cols = tuple(schema)
        self._field("columns", tr("plan.axes"), cols, multi=True)
        self._field("key", tr("plan.label")).setPlaceholderText("key")
        self._field("value", tr("plan.value")).setPlaceholderText("value")

    def _build_list(self, schema):
        lists = tuple(name for name, dtype in schema.items() if dtype.endswith("[]"))
        column = self._field("column", tr("plan.axes"), lists)
        if not lists:
            column.setPlaceholderText(tr("list.no_column"))
            column.setEnabled(False)
        operation = self._field("operation", tr("list.method"), LIST_OPERATIONS)
        self._field("value", tr("plan.value"), value_schema=schema)
        self._field("piece", tr("plan.piece")).setPlaceholderText("1")
        self._field("separator", tr("list.separator")).setPlaceholderText(tr("list.join_hint"))
        self._field("label", tr("plan.output"))
        operation.currentIndexChanged.connect(self._list_options)
        column.currentIndexChanged.connect(self._list_options)
        self._list_options()

    def _build_split(self, schema):
        cols = tuple(schema)
        column = self._field("column", tr("plan.axes"), cols)
        if self.kind == "split":
            self._field("separator", tr("ui.preset_dialog.labels.delimiter"))
            self._field("piece", tr("plan.piece")).setPlaceholderText("1")
        else:
            parts = {"year": tr("plan.year"), "month": tr("plan.month"), "day": tr("plan.day"),
                     "isodow": tr("plan.weekday"), "hour": tr("plan.hour"), "minute": tr("plan.minute"),
                     "second": tr("calc.second")}
            part = self._field("part", tr("plan.part"), parts)

            def update_parts():
                dtype = schema.get(column.currentData(), "") if hasattr(schema, "get") else ""
                kind = operation_kind(dtype)
                allowed = {"date": (*DATE_PARTS, "isodow"), "time": TIME_PARTS}.get(kind, parts)
                selected = part.currentData()
                with QSignalBlocker(part):
                    part.clear()
                    for key in allowed:
                        part.addItem(parts[key], key)
                    if selected in allowed:
                        part.setCurrentIndex(part.findData(selected))

            column.currentIndexChanged.connect(update_parts)
            update_parts()
        self._field("label", tr("plan.output"))

    def _build_replace(self, schema):
        cols = tuple(schema)
        self._field("column", tr("plan.axes"), cols)
        if self.kind == "replace":
            self._field("old", tr("plan.before"), value_schema=schema)
        self._field("value", tr("plan.after"), value_schema=schema)

    def _build_calculate(self, schema):
        self.calculation = CalculationFields(self.form, schema, self.theme, self.initial.get("calculation"),
                                             runtime=self.runtime, environments=self.environments)

    BUILDERS = MappingProxyType({
        "join": _build_join,
        "merge": _build_merge,
        "dedup": _build_merge,
        "group": _build_group,
        "pivot": _build_group,
        "filter": _build_filter,
        "sort": _build_sort,
        "select": _build_select,
        "rename": _build_rename,
        "cast": _build_rename,
        "limit": _build_limit,
        "tail": _build_limit,
        "unpivot": _build_unpivot,
        "list": _build_list,
        "split": _build_split,
        "date": _build_split,
        "replace": _build_replace,
        "fill": _build_replace,
        "calculate": _build_calculate,
    })

    def _list_options(self):
        operation = self.fields["operation"].currentData()
        for key, target in (("piece", "extract"), ("separator", "join"), ("value", "contains")):
            self.form.setRowVisible(self.fields[key], operation == target)
        label = self.fields["label"]
        self.form.setRowVisible(label, operation in LIST_SUFFIX)
        if operation in LIST_SUFFIX:
            column = self.fields["column"].currentText()
            label.setPlaceholderText(f"{column}_{LIST_SUFFIX[operation]}")

    def value(self):
        name = self.name_edit.text().strip() if self.name_edit is not None else self.initial["name"]
        if self.name_edit is not None and not valid_name(name):
            raise ValueError(tr("sql.invalid_name"))
        step = dict(kind=self.kind, name=name, input=field_value(self.base))
        if self.right:
            step["right"] = field_value(self.right)
        for key, field in self.fields.items():
            if self.form.isRowVisible(field):
                step[key] = list(field.values()) if hasattr(field, "values") else field_value(field)
        if self.kind == "join":
            rows = step["pairs"]
            step["pairs"] = [row[:2] for row in rows]
            step["key_outputs"] = [row[2] for row in rows]
            keys = JoinKeys.read(step)
            selected = step.setdefault("columns", [])
            reserved = {name.casefold() for name in (*keys.right_keep, *keys.right_drop)}
            if any(c.casefold() in reserved for c in selected):
                raise ValueError(tr("tools.key_conflict"))
            if (len(keys.left_drop) == len(self.schemas[step["input"]]) and
                    (step["mode"] in ("SEMI", "ANTI") or not keys.right_columns(selected, self.schemas[step["right"]]))):
                raise ValueError(tr("tools.no_columns"))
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
            try:
                step["piece"] = int(step["piece"] or 1)
            except ValueError as exc:
                raise ValueError(tr("plan.invalid")) from exc
        if not step["name"] or any(not value for key, value in step.items() if key not in
                                  ("any", "value", "old", "columns", "groups")
                                  and not (self.kind == "list" and key == "separator")):
            raise ValueError(tr("plan.invalid"))
        if self.kind == "pivot" and set(step["groups"]).intersection(step["axes"]):
            raise ValueError(tr("plan.axis_conflict"))
        if (self.kind == "pivot" and not step["groups"]
                or self.kind in ("select", "unpivot") and not step["columns"]):
            raise ValueError(tr("plan.blank"))
        if self.kind in ("limit", "tail"):
            if not step["count"].isdecimal() or not 1 <= int(step["count"]) <= 2**63 - 1:
                raise ValueError(tr("plan.invalid"))
        if self.kind == "rename" and any(not name for _, name in step["pairs"]):
            raise ValueError(tr("plan.invalid"))
        return step
