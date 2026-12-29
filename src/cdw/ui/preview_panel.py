"""Display a parsed preview with its original output and diagnostics."""

from cdw.i18n import tr
from cdw.ui.design.spec import LayoutRole, TextRole
from cdw.ui.preview_table import PreviewTable
from cdw.ui.workspace_toolbar import AttachedToolbar, ToolbarComboBox
from cdw.ui.widgets import (
    CdwHBoxLayout, CdwLabel, CdwPlainTextEdit, CdwStackedWidget, CdwVBoxLayout, CdwWidget,
)


class PreviewPanel(CdwWidget):
    def __init__(self, *, theme):
        super().__init__(theme=theme)
        panel = CdwVBoxLayout(self, role=LayoutRole.FLUSH, theme=self.theme)
        self.toolbar = AttachedToolbar(tr("collection.preset.preview_title"), theme=self.theme)
        controls = CdwHBoxLayout(role=LayoutRole.ROW, theme=self.theme)
        self.preview_status = CdwLabel(role=TextRole.MUTED, theme=self.theme)
        self.preview_status.setWordWrap(True)
        self.preview_format = ToolbarComboBox(theme=self.theme)
        self.preview_format.setMinimumContentsLength(7)
        controls.addWidget(self.preview_format)
        controls.addWidget(self.preview_status, 1)
        self.toolbar.row.addLayout(controls, 1)
        panel.addWidget(self.toolbar)
        self.preview_views = CdwStackedWidget(theme=self.theme)
        self.raw_output = CdwPlainTextEdit(code=True, theme=self.theme)
        self.raw_output.setReadOnly(True)
        self.stderr_output = CdwPlainTextEdit(code=True, theme=self.theme)
        self.stderr_output.setReadOnly(True)
        self.preview_table = PreviewTable(theme=self.theme)
        for view, label in ((self.preview_table, tr("collection.preset.parsed_output")),
                            (self.raw_output, tr("collection.preset.raw_output")),
                            (self.stderr_output, tr("collection.preset.stderr"))):
            view.setProperty("cdwAttached", True)
            self.preview_views.addWidget(view)
            self.preview_format.addItem(label)
        self.preview_format.currentIndexChanged.connect(self.preview_views.setCurrentIndex)
        panel.addWidget(self.preview_views, 1)
        self.hide()

    def begin(self, *, reinterpret: bool):
        self.preview_status.setText(tr("collection.preset.preview_running") if not reinterpret
                                    else tr("units.reinterpreting"))
        self.preview_table.reset_preview()
        if not reinterpret:
            self.raw_output.clear()
            self.stderr_output.clear()
        self.preview_format.setCurrentIndex(self.preview_views.indexOf(self.preview_table))
        self.show()

    def display(self, result, column_types, *, reinterpret: bool):
        if not reinterpret:
            self.raw_output.setPlainText(result.stdout)
            self.stderr_output.setPlainText(result.stderr)
        self.preview_table.show_preview(result, column_types)
        self.preview_status.setText(result.parse_error or tr("collection.preset.preview_done").format(
            rows=result.total_rows, columns=len(result.columns), seconds=result.elapsed_seconds))
        unmatched = sum(info.unmatched for info in result.units)
        if unmatched:
            self.preview_status.setText(self.preview_status.text() + " · " + tr("units.unmatched").format(count=unmatched))
        if result.parse_error:
            self.preview_format.setCurrentIndex(self.preview_views.indexOf(self.raw_output))
