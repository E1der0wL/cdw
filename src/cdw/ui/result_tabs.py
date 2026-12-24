"""Independent result snapshots and pending edits per tab."""

from dataclasses import replace

from cdw.i18n import tr

from qtpy.QtCore import Qt, Signal
from qtpy.QtWidgets import QAbstractItemView, QTabBar

from cdw.ui.design.icons import IconName
from cdw.ui.editable import CellEditor, EditableResultModel
from cdw.ui.design.spec import ButtonVariant
from cdw.ui.result_table import ResultTablePane
from cdw.ui.widgets import CdwButton, CdwMenu, CdwMessageBox, CdwTabWidget, TABLE_MINIMUM_ROWS


class ResultTab(ResultTablePane):
    MODEL = EditableResultModel

    def __init__(self, snapshot, parent=None, *, theme=None):
        self.snapshot = snapshot
        super().__init__(snapshot.result, parent, theme=theme)
        self.view.set_embedded(True)
        self.editing = False
        if self.source_model.editable:
            delegate = CellEditor(self.view)
            delegate.modified.connect(lambda: self._editing(True))
            delegate.closeEditor.connect(lambda *_: self._editing(False))
            self.view.setItemDelegate(delegate)
            self.view.setEditTriggers(QAbstractItemView.DoubleClicked | QAbstractItemView.EditKeyPressed)
            self.view.setContextMenuPolicy(Qt.CustomContextMenu)
            self.view.customContextMenuRequested.connect(self._cell_actions)

    @property
    def dirty(self):
        return self.editing or bool(self.source_model.pending)

    def _editing(self, active):
        if active != self.editing:
            self.editing = active
            self.source_model.pendingChanged.emit()

    def _cell_actions(self, pos):
        index = self.view.indexAt(pos)
        if not index.isValid() or not index.flags() & Qt.ItemIsEditable:
            return
        menu = CdwMenu(self, theme=self.theme)
        edit = menu.addAction(tr("common.edit"))
        clear = menu.addAction(tr("data.null"))
        choice = menu.exec(self.view.viewport().mapToGlobal(pos))
        if choice is edit:
            self.view.edit(index)
        elif choice is clear:
            self.proxy.setData(index, None, Qt.EditRole)
        menu.deleteLater()

    def apply_saved(self, updates):
        self.source_model.finish(updates)
        self.snapshot = replace(self.snapshot, result=self.source_model.result)
        self.proxy.refresh_rows()

    def confirm_discard(self):
        return not self.dirty or CdwMessageBox.question(
            self, tr("data.confirm"), tr("data.unsaved")) == CdwMessageBox.Yes


class ResultCloseButton(CdwButton):

    CLOSE_TEXT = tr('ui.result_tabs.close_text')

    def __init__(self, parent=None, *, theme=None):
        super().__init__("", parent, icon=IconName.CLOSE, variant=ButtonVariant.FIELD_ACTION, theme=theme)
        self.setToolTip(ResultCloseButton.CLOSE_TEXT)
        self.setAccessibleName(ResultCloseButton.CLOSE_TEXT)

    def apply_style(self, style):
        super().apply_style(style)
        size = style.metric("icon") + style.metric("gap_small")
        self.setFixedSize(size, size)


class QueryResultsTabs(CdwTabWidget):

    UNTITLED_RESULT = tr('ui.pages.sql.text.result_section')
    DUPLICATE_TITLE = "{title} ({number})"

    closeRequested = Signal(int)
    pendingChanged = Signal()

    def __init__(self, *args, theme=None, **kwargs):
        super().__init__(*args, theme=theme, **kwargs)
        self.setMovable(True)
        self.setUsesScrollButtons(True)

    def apply_style(self, style):
        super().apply_style(style)
        self.setMinimumHeight(style.metric("table_row") * TABLE_MINIMUM_ROWS + style.metric("control_height"))

    def _available_label(self, title):
        # Tab data follows a moved tab and excludes its unsaved-edit marker.
        bar = self.tabBar()
        used = {bar.tabData(index) for index in range(bar.count())}
        label = title
        number = 1
        while label in used:
            number += 1
            label = self.DUPLICATE_TITLE.format(title=title, number=number)
        return label

    def add_snapshot(self, snapshot):
        label = self._available_label(snapshot.title or self.UNTITLED_RESULT)
        pane = ResultTab(snapshot, theme=self.theme)
        index = self.addTab(pane, label)
        self.tabBar().setTabData(index, label)

        def modified():
            indicator = " *" if pane.dirty else ""
            self.setTabText(self.indexOf(pane), label + indicator)
            self.pendingChanged.emit()
        pane.source_model.pendingChanged.connect(modified)
        close = ResultCloseButton(theme=self.theme)
        close.clicked.connect(lambda: self.closeRequested.emit(self.indexOf(pane)))
        self.tabBar().setTabButton(index, QTabBar.RightSide, close)
        self.setCurrentIndex(index)
        return pane

    def remove_snapshot(self, snapshot_id):
        for index in range(self.count()):
            pane = self.widget(index)
            if pane.snapshot.id == snapshot_id:
                self.removeTab(index)
                pane.deleteLater()
                return

    def file_panes(self, path):
        return [self.widget(i) for i in range(self.count()) if self.widget(i).snapshot.editable_file == path]

    def detach_database(self, path):
        for pane in self.file_panes(path):
            pane.snapshot = replace(pane.snapshot, editable_file="", editable_table="")
            pane.source_model.editable = False
            pane.view.setEditTriggers(QAbstractItemView.NoEditTriggers)

    def confirm_discard(self):
        for index in range(self.count()):
            if self.widget(index).dirty:
                return self.widget(index).confirm_discard()
        return True

    def current_pane(self):
        return self.currentWidget()
