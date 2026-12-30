"""Independent result snapshots and pending edits per tab."""

from dataclasses import replace
from uuid import uuid4

from qtpy.QtCore import QPoint, QRect, Qt, Signal
from qtpy.QtGui import QColor, QPainter
from qtpy.QtWidgets import QAbstractItemView, QStyle, QStyleOptionTab, QTabBar

from cdw.domain.contracts import CdwError, ErrorCode
from cdw.domain.sheets import blank
from cdw.domain.workspace import EditorSheet, QuerySnapshot
from cdw.i18n import tr
from cdw.ui.design.icons import IconName
from cdw.ui.design.spec import ButtonVariant
from cdw.ui.editable import CellEditor, EditableResultModel
from cdw.ui.result_table import ResultTablePane
from cdw.ui.result_actions import ResultActionDialog
from cdw.ui.widgets import CdwButton, CdwWidget, CdwLineEdit, CdwMessageBox, CdwTabWidget, TABLE_MINIMUM_ROWS


class PendingTab(CdwWidget):
    """A saved query without cached rows. Never expose it as a real table."""

    def confirm_discard(self):
        return True


class ResultTab(ResultTablePane):
    MODEL = EditableResultModel

    def __init__(self, snapshot, parent=None, *, theme=None):
        self.snapshot = snapshot
        self.sheet_key = snapshot.id
        super().__init__(snapshot.result, parent, theme=theme)
        self.view.set_embedded(True)
        self.editing = False
        self.view.setSelectionBehavior(QAbstractItemView.SelectItems)
        self.view.setSelectionMode(QAbstractItemView.ExtendedSelection)
        if self.source_model.editable:
            delegate = CellEditor(self.view)
            delegate.modified.connect(lambda: self._editing(True))
            delegate.closeEditor.connect(lambda *_: self._editing(False))
            self.view.setItemDelegate(delegate)
            self.view.setEditTriggers(QAbstractItemView.DoubleClicked | QAbstractItemView.EditKeyPressed
                                      | QAbstractItemView.AnyKeyPressed)

    @property
    def dirty(self):
        return self.editing or self.source_model.dirty

    def _editing(self, active):
        if active != self.editing:
            self.editing = active
            self.source_model.pendingChanged.emit()

    def output_grid(self):
        if self.editing:
            self.view.itemDelegate().commit_active()
        if self.source_model.dirty or (self.snapshot.sheet and not self.snapshot.created_at):
            return self.source_model.grid
        return None

    def confirm_discard(self):
        return not self.dirty or CdwMessageBox.question(
            self, CdwMessageBox.Action.DISCARD, tr("data.unsaved")) == CdwMessageBox.Yes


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


class _ResultTabBar(QTabBar):
    """Keep native tab sizing and hit targets, aligning the visible label with the icon."""

    def paintEvent(self, event):
        style = self.parentWidget().theme.current
        with QPainter(self) as painter:
            for index in range(self.count()):
                if not self.tabRect(index).intersects(event.rect()):
                    continue
                option = QStyleOptionTab()
                self.initStyleOption(option, index)
                rect = option.rect
                area = self.style().subElementRect(QStyle.SE_TabBarTabText, option, self)
                size = option.iconSize
                x = rect.left() + style.metric("padding_x") + style.metric("border")
                icon = QRect(QPoint(x, rect.y() + (rect.height() - size.height()) // 2), size)
                option.icon.paint(painter, icon)
                text = option.text.replace("&&", "&")
                metrics = option.fontMetrics
                ink = metrics.tightBoundingRect(text)
                baseline = rect.y() + (rect.height() - ink.height()) // 2 - ink.top()
                color = "accent_text" if index == self.currentIndex() else "muted"
                if option.state & QStyle.State_MouseOver:
                    color = "text"
                if not self.isTabEnabled(index):
                    color = "disabled_text"
                painter.setPen(QColor(style.colors[color]))
                painter.drawText(QPoint(area.x() + (area.width() - metrics.horizontalAdvance(text)) // 2,
                                        baseline), text)


class QueryResultsTabs(CdwTabWidget):

    TAB_BAR = _ResultTabBar
    ATTACHED_TOP = True
    UNTITLED_RESULT = tr('ui.pages.sql.text.result_section')
    DUPLICATE_TITLE = "{title} ({number})"

    closeRequested = Signal(int)
    pendingChanged = Signal()
    added = Signal(object)

    def new_sheet(self, result=None, title=""):
        name = tr("sheet.title") + (" · " + title if title else "")
        pane = self.add_snapshot(QuerySnapshot(uuid4().hex, name, result or blank(), "", sheet=True))
        pane.view.setCurrentIndex(pane.proxy.index(0, 0))
        pane.view.setFocus()
        return pane

    def __init__(self, *args, theme=None, **kwargs):
        super().__init__(*args, theme=theme, **kwargs)
        self._last_data = None
        self.currentChanged.connect(self._remember_data)
        self.tabBarDoubleClicked.connect(self.rename_sheet)
        self.setMovable(True)
        self.setUsesScrollButtons(True)

    def apply_style(self, style):
        super().apply_style(style)
        self.setMinimumHeight(style.metric("table_row") * TABLE_MINIMUM_ROWS + style.metric("control_height"))
        for index in range(self.count()):
            self.setTabIcon(index, self._tab_icon(self.widget(index), style))

    def _tab_icon(self, pane, style):
        name = IconName.TABLE if isinstance(pane, (ResultTab, PendingTab)) else IconName.SETTINGS
        return self.theme.icons.icon(name, style.colors["muted"], centered=True)

    def _paint_tab_header(self, painter, style, rect, radius, geometry):
        line, active = geometry
        width = style.metric("border")
        painter.fillRect(QRect(0, 0, self.width(), line.bottom() + 1), QColor(style.colors["secondary_surface"]))
        if active.isValid():
            painter.fillRect(active, QColor(style.colors["surface"]))
            painter.fillRect(active.left(), 0, active.width(), 2 * width, QColor(style.colors["accent"]))
            for edge in (active.left(), active.right() - width + 1):
                painter.fillRect(edge, 0, width, line.bottom() + 1, QColor(style.colors["border"]))

    def rename_sheet(self, index):
        pane = self.widget(index)
        if not isinstance(pane, ResultTab):
            return
        dialog = ResultActionDialog(tr("sheet.tab_name"), self, theme=self.theme, compact_form=True)
        edit = CdwLineEdit(self.tabBar().tabData(index), theme=self.theme)
        edit.selectAll()
        dialog.form.addRow(tr("sheet.name"), edit)

        def apply():
            name = edit.text().strip()
            used = {self.tabBar().tabData(i).casefold() for i in range(self.count())
                    if i != self.indexOf(pane) and self.tabBar().tabData(i)}
            if not name or name.casefold() in used or "\0" in name:
                dialog.feedback.setText(tr("sheet.tab_used"))
                return
            self.tabBar().setTabData(index, name)
            self.setTabText(index, name.replace("&", "&&") + (" *" if pane.dirty else ""))
            self.pendingChanged.emit()
            dialog.accept()

        dialog.finish(tr("plan.apply"), apply)
        edit.setFocus()
        dialog.exec()
        dialog.deleteLater()

    def _available_label(self, title):
        # Tab data follows a moved tab and excludes its unsaved-edit marker.
        bar = self.tabBar()
        used = {bar.tabData(index) for index in range(bar.count())}
        label = title
        number = 1
        used = {s.casefold() for s in used if s}
        while label.casefold() in used:
            number += 1
            label = self.DUPLICATE_TITLE.format(title=title, number=number)
        return label

    def _remember_data(self):
        if pane := self.current_pane():
            self._last_data = pane

    def data_panes(self):
        return [self.widget(i) for i in range(self.count()) if isinstance(self.widget(i), ResultTab)]

    def editor_sheets(self, bindings=None):
        sheets = tuple(EditorSheet(self.tabBar().tabData(self.indexOf(p)), p.snapshot, p.source_model.grid,
                                   p.sheet_key)
                       for p in self.data_panes() if self.tabBar().tabData(self.indexOf(p)))
        if bindings is None:
            return sheets
        # Never substitute an unrelated tab that has reused a closed sheet's name.
        available = {(s.name.casefold(), s.key): s for s in sheets}
        try:
            return tuple(available[name, key] for name, key in bindings)
        except KeyError as exc:
            raise CdwError(ErrorCode.INVALID_QUERY, tr("session.inputs")) from exc

    def properties_tabs(self):
        return [self.widget(i) for i in range(self.count()) if not isinstance(self.widget(i), (ResultTab, PendingTab))]

    def current_properties(self):
        pane = self.currentWidget()
        return None if isinstance(pane, (ResultTab, PendingTab)) else pane

    def add_pending(self, pane, title):
        label = self._available_label(title)
        index = self.addTab(pane, self._tab_icon(pane, self.theme.current), label.replace("&", "&&"))
        self.tabBar().setTabData(index, label)
        self._add_close(index, pane)

    def remove_pending(self, pane):
        self.removeTab(self.indexOf(pane))
        pane.deleteLater()

    def last_data(self):
        return self._last_data or next(iter(self.data_panes()), None)

    def add_properties(self, editor):
        index = self.addTab(editor, self._tab_icon(editor, self.theme.current), editor.title)

        def modified():
            i = self.indexOf(editor)
            if i >= 0:
                self.setTabText(i, editor.title.replace("&", "&&") + (" *" if editor.dirty else ""))
                self.setTabToolTip(i, editor.path_edit.text())
                self.pendingChanged.emit()
        editor.pendingChanged.connect(modified)
        self._add_close(index, editor)
        modified()

    def remove_properties(self, editor):
        self.removeTab(self.indexOf(editor))
        editor.actions.hide()
        editor.actions.deleteLater()
        editor.closed.emit()
        editor.deleteLater()

    def _add_close(self, index, pane):
        close = ResultCloseButton(theme=self.theme)
        close.clicked.connect(lambda: self.closeRequested.emit(self.indexOf(pane)))
        self.tabBar().setTabButton(index, QTabBar.RightSide, close)
        self.setCurrentIndex(index)

    def add_snapshot(self, snapshot):
        label = self._available_label(snapshot.title or self.UNTITLED_RESULT)
        pane = ResultTab(snapshot, theme=self.theme)
        index = self.addTab(pane, self._tab_icon(pane, self.theme.current), label.replace("&", "&&"))
        self.tabBar().setTabData(index, label)

        def modified():
            indicator = " *" if pane.dirty else ""
            index = self.indexOf(pane)
            if index >= 0:
                self.setTabText(index, self.tabBar().tabData(index).replace("&", "&&") + indicator)
            self.pendingChanged.emit()
        pane.source_model.pendingChanged.connect(modified)
        self._add_close(index, pane)
        self.added.emit(pane)
        return pane

    def remove_snapshot(self, snapshot_id):
        for index in range(self.count()):
            pane = self.widget(index)
            if isinstance(pane, ResultTab) and pane.snapshot.id == snapshot_id:
                if self._last_data is pane:
                    self._last_data = None
                self.removeTab(index)
                self.pendingChanged.emit()
                if hasattr(pane, "sheet_actions"):
                    pane.sheet_actions.handle.actions = None
                    pane.sheet_actions = None
                pane.deleteLater()
                return

    def file_panes(self, path):
        return [p for p in self.data_panes() if p.snapshot.editable_file == path]

    def rename_table(self, path, previous, name):
        for pane in self.file_panes(path):
            if pane.snapshot.main_table != previous:
                continue
            original = pane.snapshot
            pane.snapshot = original.renamed(name)
            if (pane.snapshot.editor_sql and hasattr(pane, "sql_buffer")
                    and pane.sql_buffer.document.toPlainText() == original.editor_sql):
                pane.sql_buffer.reset_query(pane.snapshot.editor_sql)
            index = self.indexOf(pane)
            if self.tabBar().tabData(index) != previous:
                continue
            label = self._available_label(name)
            self.tabBar().setTabData(index, label)
            self.setTabText(index, label + (" *" if pane.dirty else ""))

        self.pendingChanged.emit()

    def detach_database(self, path):
        for pane in self.file_panes(path):
            pane.snapshot = replace(pane.snapshot, editable_file="", editable_table="", executed_sql="")

    def confirm_discard(self):
        return all(self.widget(i).confirm_discard() for i in range(self.count()))

    def current_pane(self):
        pane = self.currentWidget()
        return pane if isinstance(pane, ResultTab) else None
