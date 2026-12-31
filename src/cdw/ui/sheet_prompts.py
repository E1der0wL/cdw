"""Gather values for sheet edits without applying a command."""
from dataclasses import replace

from cdw.i18n import tr
from cdw.domain.calculations import CalculationSchema, operation_kind
from cdw.ui.calculations import CalculationDialog
from cdw.ui.design.spec import DialogSize
from cdw.ui.result_actions import ResultActionDialog
from cdw.ui.temporal import TemporalEdit
from cdw.ui.widgets import CdwComboBox, CdwLineEdit


class SheetPrompts:
    LABELS = {
        "value": tr("sheet.value"),
        "name": tr("sheet.name"),
        "dtype": tr("sheet.dtype"),
        "expression": tr("sheet.expression"),
        "fill": tr("sheet.fill"),
        "type": tr("sheet.type"),
        "calc": tr("sheet.calc"),
        "rename": tr("sheet.rename"),
        "add_left": tr("sheet.add_left"),
        "add_right": tr("sheet.add_right"),
    }

    def __init__(self, pane, environments=None):
        self.environments = environments
        self.pane = pane
        self.theme = pane.theme

    def __call__(self, title, fields):
        if title == "calc":
            grid = self.pane.source_model.grid
            fields = grid.calculation_fields
            sample = {}
            if self.pane.proxy.rowCount():
                row = self.pane.proxy.source_row(max(0, self.pane.view.currentIndex().row()))
                source = replace(grid, fields=fields)
                sample = {field.name: source.cell(row, col) for col, field in enumerate(fields)
                          if operation_kind(field.dtype) in ("date", "datetime")}
            columns = CalculationSchema({f.name: f.dtype for f in fields}, hidden=(f.name for f in grid.helpers))
            dialog = CalculationDialog(self.pane, columns, sample=sample, environments=self.environments)
            try:
                if dialog.exec():
                    spec = dialog.spec
                    return {"name": spec.name, "dtype": spec.dtype, "calculation": spec}
                return None
            finally:
                dialog.deleteLater()
        size = DialogSize.SMALL
        dialog = ResultActionDialog(self.LABELS[title], self.pane, theme=self.theme, dialog_size=size)
        widgets = {}
        for key, default, choices in fields:
            if choices:
                widget = CdwComboBox(theme=self.theme)
                if key == "dtype":
                    widget.setEditable(True)
                    widget.setInsertPolicy(CdwComboBox.NoInsert)
                widget.addItems(choices)
                widget.setCurrentText(default)
            elif title == "fill":
                selection = self.pane.view.selectionModel().selection()
                kinds = {self.pane.proxy.kind(col) for span in selection
                         for col in range(span.left(), span.right() + 1)}
                widget = TemporalEdit(default, kind=next(iter(kinds)) if len(kinds) == 1 else None, theme=self.theme)
            else:
                widget = CdwLineEdit(theme=self.theme)
                widget.setText(default)
                widget.selectAll()
            dialog.form.addRow(self.LABELS[key], widget)
            widgets[key] = widget
        dialog.finish(tr("sheet.apply"), dialog.accept)
        accepted = dialog.exec()
        dialog.deleteLater()
        if accepted:
            return {key: w.currentText() if isinstance(w, CdwComboBox) else w.text() for key, w in widgets.items()}
