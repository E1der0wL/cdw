"""Independent result snapshots and pending edits per tab."""

from dataclasses import replace
from uuid import uuid4

from qtpy.QtCore import QPoint, QRect, Qt, Signal
from qtpy.QtGui import QColor, QPainter
from qtpy.QtWidgets import QAbstractItemView, QStyle, QStyleOptionTab, QTabBar

from cdw.domain.contracts import CdwError, ErrorCode
from cdw.domain.sheets import blank
from cdw.domain.sql_names import unique_name, valid_name
from cdw.domain.workspace import EditorSheet, EditorTables, QuerySnapshot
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
        self.source = ""
        self.label = ""
        self.sheet_key = snapshot.id
        self.preset_inputs = ()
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
            self, CdwMessageBox.Action.DISCARD, tr("data.unsaved").format(name=self.label)) == CdwMessageBox.Yes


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
    UNTITLED_RESULT = "query_result"

    closeRequested = Signal(int)
    pendingChanged = Signal()
    added = Signal(object)
    renameRequested = Signal(str)

    def new_sheet(self, result=None, title=""):
        name = f"sheet_{title}" if title else "sheet"
        pane = self.add_snapshot(QuerySnapshot(uuid4().hex, name, result or blank(), "", sheet=True))
        pane.view.setCurrentIndex(pane.proxy.index(0, 0))
        pane.view.setFocus()
        return pane

    def __init__(self, *args, theme=None, **kwargs):
        super().__init__(*args, theme=theme, **kwargs)
        self._last_data = None
        self._tables = {}
        self.catalog = ()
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
        if pane.source:
            self.renameRequested.emit(pane.source)
            return
        self.request_name(pane.label, lambda name: self.set_label(pane, name))

    def request_name(self, original, accept):
        dialog = ResultActionDialog(tr("sheet.tab_name"), self, theme=self.theme, compact_form=True)
        edit = CdwLineEdit(original, theme=self.theme)
        edit.selectAll()
        dialog.form.addRow(tr("sheet.name"), edit)

        def apply():
            name = edit.text().strip()
            used = {n.casefold() for n in self._used_names() if n != original}
            if not valid_name(name):
                dialog.feedback.setText(tr("sql.invalid_name"))
                return
            if name in used:
                dialog.feedback.setText(tr("sheet.tab_used"))
                return
            if name != original:
                accept(name)
            dialog.accept()

        dialog.finish(tr("plan.apply"), apply)
        edit.setFocus()
        dialog.exec()
        dialog.deleteLater()

    def set_label(self, pane, name):
        pane.label = name
        index = self.indexOf(pane)
        if index >= 0:
            self.tabBar().setTabData(index, name)
            self.setTabText(index, name.replace("&", "&&") + (" *" if pane.dirty else ""))
        self.pendingChanged.emit()

    def _used_names(self, exclude=None):
        for pane in self._tables.values():
            if pane is not exclude:
                yield pane.label
        for index in range(self.count()):
            if isinstance(self.widget(index), PendingTab):
                yield self.tabBar().tabData(index)
        for table in self.catalog:
            if not exclude or table.name != exclude.source:
                yield table.display_name

    def _available_label(self, title, pane=None):
        return unique_name(title, self._used_names(pane))

    def _remember_data(self):
        if pane := self.current_pane():
            self._last_data = pane

    def data_panes(self):
        return [self.widget(i) for i in range(self.count()) if isinstance(self.widget(i), ResultTab)]

    def retained(self):
        return tuple(self._tables.values())

    def table(self, name):
        return next((p for p in self.retained() if (p.source or p.label) == name), None)

    def sql_tables(self):
        return EditorTables(self.catalog, self.editor_sheets())

    def editor_sheets(self, bindings=None):
        sheets = tuple(EditorSheet(p.label, p.snapshot, p.source_model.grid,
                                   p.sheet_key, p.preset_inputs, p.source) for p in self.retained())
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

    def show_table(self, pane):
        index = self.indexOf(pane)
        if index < 0:
            title = pane.label + (" *" if pane.dirty else "")
            index = self.addTab(pane, self._tab_icon(pane, self.theme.current), title)
            self.tabBar().setTabData(index, pane.label)
            self._add_close(index, pane)
        else:
            self.setCurrentIndex(index)
        return pane

    def hide_table(self, pane):
        pane.output_grid()
        if self._last_data is pane:
            self._last_data = None
        index = self.indexOf(pane)
        if index >= 0:
            self.removeTab(index)

    def add_snapshot(self, snapshot):
        if existing := self._tables.get(snapshot.id):
            return self.show_table(existing)
        pane = ResultTab(snapshot, theme=self.theme)
        pane.source = snapshot.source_name or next(
            (t.name for t in self.catalog if snapshot.whole_table and
             snapshot.editable_table in (t.name, t.quoted_name)), "")
        if pane.source and self.table(pane.source):
            # An explicit "open latest" during conflict review must not replace the edited grid.
            pane.source = ""
            pane.snapshot = replace(snapshot, source_name="", editable_file="", editable_table="",
                                    main_table="", whole_table=False)
        pane.label = self._available_label(snapshot.title or self.UNTITLED_RESULT, pane)
        self._tables[snapshot.id] = pane

        def modified():
            indicator = " *" if pane.dirty else ""
            index = self.indexOf(pane)
            if index >= 0:
                self.setTabText(index, self.tabBar().tabData(index).replace("&", "&&") + indicator)
            self.pendingChanged.emit()
        pane.source_model.pendingChanged.connect(modified)
        self.show_table(pane)
        self.added.emit(pane)
        return pane

    def remove_snapshot(self, snapshot_id):
        if pane := self._tables.pop(snapshot_id, None):
            self.hide_table(pane)
            self.pendingChanged.emit()
            if hasattr(pane, "sheet_actions"):
                pane.sheet_actions.handle.actions = None
                pane.sheet_actions = None
            pane.deleteLater()

    def file_panes(self, path):
        return [p for p in self.retained() if p.snapshot.editable_file == path]

    def unlink(self, pane):
        pane.snapshot = replace(pane.snapshot, editable_file="", editable_table="", executed_sql="",
                                source_name="", main_table="", whole_table=False)
        pane.source = ""
        pane.preset_inputs = ()
        pane.preset_id = None
        self.pendingChanged.emit()

    def rename_table(self, path, previous, name):
        for pane in self.file_panes(path):
            if pane.snapshot.main_table != previous:
                continue
            original = pane.snapshot
            pane.snapshot = original.renamed(name)
            pane.source = pane.snapshot.source_name
            if (pane.snapshot.editor_sql and hasattr(pane, "sql_buffer")
                    and pane.sql_buffer.document.toPlainText() == original.editor_sql):
                pane.sql_buffer.reset_query(pane.snapshot.editor_sql)
            index = self.indexOf(pane)
            label = self._available_label(name, pane)
            pane.label = label
            if index < 0:
                continue
            self.tabBar().setTabData(index, label)
            self.setTabText(index, label + (" *" if pane.dirty else ""))

        self.pendingChanged.emit()

    def detach_database(self, path):
        for pane in self.file_panes(path):
            self.unlink(pane)

    def confirm_discard(self):
        return all(p.confirm_discard() for p in (*self.retained(), *self.properties_tabs()))

    def current_pane(self):
        pane = self.currentWidget()
        return pane if isinstance(pane, ResultTab) else None
