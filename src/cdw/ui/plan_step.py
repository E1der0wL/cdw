"""Column pickers for a single transformation, shared by tasks and result pivots."""
from cdw.i18n import tr
from cdw.ui.result_actions import ResultActionDialog
from cdw.ui.row_editor import RowDeleteButton, RowEditor
from cdw.ui.unique_columns import UniqueColumns
from cdw.ui.widgets import CdwComboBox, CdwHBoxLayout, CdwLineEdit, CdwSqlEditor, CdwWidget


KINDS = {"merge": tr("plan.merge"), "join": tr("plan.join"), "group": tr("plan.group"),
         "filter": tr("plan.filter"), "sort": tr("plan.sort"), "pivot": tr("plan.pivot"),
         "select": tr("plan.select"), "rename": tr("plan.rename"), "cast": tr("plan.cast"),
         "dedup": tr("plan.dedup"), "replace": tr("plan.replace"), "fill": tr("plan.fill"),
         "calculate": tr("plan.calculate"), "limit": tr("plan.limit"), "tail": tr("plan.tail"),
         "split": tr("plan.split"), "date": tr("plan.date"), "unpivot": tr("plan.unpivot")}
AGGREGATES = {"sum": tr("plan.sum"), "avg": tr("plan.avg"), "rows": tr("plan.row_count"),
              "count": tr("plan.count"), "distinct": tr("plan.distinct"), "min": tr("plan.min"),
              "max": tr("plan.max"), "median": tr("plan.median"), "stddev": tr("plan.stddev"),
              "first": tr("plan.first"), "last": tr("plan.last"), "concat": tr("plan.concat")}
JOINS = {"LEFT": tr("plan.left"), "INNER": tr("plan.inner"), "RIGHT": tr("plan.right"),
         "FULL": tr("plan.full"), "ANTI": tr("plan.anti"), "SEMI": tr("plan.semi")}
OPS = {op: op for op in ("=", "<>", ">", "<", ">=", "<=")}
OPS.update(contains=tr("plan.contains"), starts_with=tr("plan.starts"), ends_with=tr("plan.ends"),
           empty=tr("plan.empty"), filled=tr("plan.filled"))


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


class SqlStepDialog(ResultActionDialog):
    """Editing an applied query must not borrow the main draft editor."""

    def __init__(self, step, parent):
        super().__init__(tr("plan.sql_title"), parent, theme=parent.theme)
        self.step = step
        self.name_edit = CdwLineEdit(step["name"], theme=self.theme)
        self.sql = CdwSqlEditor(theme=self.theme)
        self.sql.setPlainText(step["sql"])
        self.form.addRow(tr("plan.step_name"), self.name_edit)
        self.form.addRow(self.sql)
        self.finish(tr("plan.apply"), self._submit)

    def _submit(self):
        name = self.name_edit.text().strip()
        text = self.sql.toPlainText()
        if not name or not text.strip():
            self.feedback.setText(tr("plan.invalid"))
            return
        self.step = dict(self.step, name=name, sql=text)
        self.accept()


class StepDialog(ResultActionDialog):
    def __init__(self, kind, schemas, initial, parent, *, standalone=False, preparing=False):
        super().__init__(KINDS[kind], parent, theme=parent.theme, scrollable=True)
        self.resize(max(self.width(), parent.width() * 3 // 4), self.height())
        self.kind, self.schemas, self.initial = kind, schemas, initial
        self.fields = {}
        self.step = None
        self.name_edit = None
        self.base = combo(self.theme, schemas.keys(), initial["input"])
        if not standalone and not preparing:
            self.name_edit = CdwLineEdit(initial["name"], theme=self.theme)
            self.form.addRow(tr("plan.step_name"), self.name_edit)
        if not standalone:
            self.form.addRow(tr("plan.base"), self.base)
        self.right = None
        if kind in ("join", "merge"):
            default = next((key for key in schemas if key != initial["input"]), None)
            self.right = combo(self.theme, schemas.keys(), initial.get("right", default))
            self.form.addRow(tr("plan.target"), self.right)
            self.right.currentIndexChanged.connect(self._rebuild)
        self.base.currentIndexChanged.connect(self._rebuild)
        self._fixed_rows = self.form.rowCount()
        self._rebuild()
        self.finish(tr("plan.prepare") if preparing else tr("plan.apply"), self._submit)
        # Allow space for one additional condition on first open.
        style = self.theme.current
        height = self.sizeHint().height() + style.metric("control_height") + style.metric("gap_small")
        maximum = min(style.metric("dialog_height"), self.screen().availableGeometry().height())
        self.resize(self.width(), min(maximum, max(self.height(), height)))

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
        while self.form.rowCount() > self._fixed_rows:
            self.form.removeRow(self._fixed_rows)
        self.fields = {}
        kind, add = self.kind, self._field
        cols = self.schemas.get(self.base.currentData(), ())
        other = self.schemas.get(self.right.currentData(), ()) if self.right else ()
        if kind == "join":
            mode = add("mode", tr("plan.join"), JOINS)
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
            add("left", tr("plan.axes"), cols)
            add("operator", tr("plan.expr"), ("+", "-", "*", "/", "||"))
            add("operand", tr("plan.axes"), cols)
            add("label", tr("plan.output"))

    def _submit(self):
        try:
            name = self.name_edit.text().strip() if self.name_edit is not None else self.initial["name"]
            step = dict(kind=self.kind, name=name, input=field_value(self.base))
            if self.right:
                step["right"] = field_value(self.right)
            for key, field in self.fields.items():
                if self.form.isRowVisible(field):
                    step[key] = list(field.values()) if hasattr(field, "values") else field_value(field)
            if self.kind == "unpivot":
                step["key"] = step["key"] or "key"
                step["value"] = step["value"] or "value"
            if self.kind == "split":
                step["piece"] = int(step["piece"] or 1)
            if not step["name"] or any(not value for key, value in step.items() if key not in
                                      ("any", "value", "old", "columns", "groups")):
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
        except (ValueError, KeyError) as error:
            self.feedback.setText(str(error))
            return
        self.accept()
