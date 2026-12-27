"""Table catalog and actions belonging to a query result tab."""

from collections import Counter
from datetime import datetime
from pathlib import Path

from qtpy.QtCore import QMimeData, Qt, Signal
from qtpy.QtGui import QFontMetrics
from qtpy.QtWidgets import QApplication, QHeaderView, QTreeWidgetItem

from cdw.domain.contracts import CdwError, StorageMode
from cdw.domain.workspace import CopyFormat, ExportFormat
from cdw.i18n import tr
from cdw.ui.controller import Operation
from cdw.ui.database_dialogs import SaveDatabaseDialog
from cdw.ui.design.icons import IconName
from cdw.ui.formatting import EMPTY_VALUE, format_time
from cdw.ui.result_actions import ChooseTaskDialog, ExportResultDialog
from cdw.ui.result_tabs import QueryResultsTabs
from cdw.ui.widgets import CdwButton, CdwMenu, CdwSection, CdwTreeWidget


class CatalogTree(CdwTreeWidget):
    FILE_ROLE = Qt.UserRole + 1
    CATALOG_COLUMNS = (tr('common.type'), tr('common.name'), tr('common.updated'))
    CATALOG_TYPE_LABELS = {StorageMode.FILE: tr('storage.file'), StorageMode.MEMORY: tr('storage.memory')}

    def __init__(self, *, theme):
        super().__init__(theme=theme)
        self.linked_files = {}
        self.tables = ()
        self.setHeaderLabels(self.CATALOG_COLUMNS)
        self.setRootIsDecorated(True)
        self.setTreePosition(1)
        self.setProperty("cdwInsetTree", True)
        self.header().setStretchLastSection(False)
        self.header().setSectionResizeMode(1, QHeaderView.Stretch)
        self.theme.changed.connect(self._style_catalog)
        self._style_catalog(self.theme.current)

    def _style_catalog(self, style):
        metrics = QFontMetrics(self.font())
        padding = 2 * style.metric("padding_y")
        type_width = max(metrics.horizontalAdvance(text) for text in self.CATALOG_TYPE_LABELS.values())
        time_width = metrics.horizontalAdvance(format_time(datetime.now().isoformat()))
        self.setColumnWidth(0, max(style.metric("catalog_type_width"), type_width + padding))
        self.setColumnWidth(2, max(style.metric("catalog_time_width"), time_width + padding))

    def selected_file(self):
        selected = self.selectedItems()
        if not selected:
            return None
        item = selected[0]
        while item.parent() is not None:
            item = item.parent()
        return item.data(0, self.FILE_ROLE)

    def show_tables(self, tables) -> None:
        self.tables = tuple(tables)
        selected_file = self.selected_file()
        current = self.currentItem()
        selected_table = current.data(0, Qt.UserRole) if selected_file and current else None
        self.clear()
        groups = {}
        names = Counter(Path(path).name.casefold() for path in self.linked_files)
        for path, readonly in self.linked_files.items():
            name = Path(path).name
            if names[name.casefold()] > 1:
                name = str(Path(*Path(path).parts[-2:]))
            if readonly:
                name = tr("dbfile.readonly_name").format(name=name)
            group = QTreeWidgetItem([tr("storage.file"), name, ""])
            group.setData(0, self.FILE_ROLE, path)
            group.setData(1, Qt.AccessibleDescriptionRole, path)
            self.addTopLevelItem(group)
            if selected_file == path:
                self.setCurrentItem(group)
            groups[path] = group
        for table in self.tables:
            kind = self.CATALOG_TYPE_LABELS[table.storage_mode]
            group = groups.get(table.storage_key)
            item = QTreeWidgetItem([kind if group is None else "", table.display_name,
                                    format_time(table.updated_at) if table.updated_at else EMPTY_VALUE])
            item.setData(0, Qt.UserRole, table.name)
            item.setData(1, Qt.AccessibleDescriptionRole, f"{table.name}\n{table.storage_key}")
            for name, dtype in table.columns:
                child = QTreeWidgetItem([dtype, name, ""])
                item.addChild(child)
            if group is None:
                self.addTopLevelItem(item)
            else:
                group.addChild(item)
                group.setExpanded(True)
                if selected_table == table.name:
                    self.setCurrentItem(item)
            item.setExpanded(False)


class QueryResultsSection(CdwSection):
    log = Signal(str)
    error = Signal(object)
    tasks_requested = Signal()

    SHARE_ACTIONS = ((tr('share.copy_text'), CopyFormat.TEXT), (tr('share.copy_html'), CopyFormat.HTML),
                     (tr('share.export_csv'), ExportFormat.CSV), (tr('share.export_json'), ExportFormat.JSON),
                     (tr('share.export_duckdb'), ExportFormat.DUCKDB))
    TEXT = {
        'copied': tr('ui.pages.sql.text.copied'),
        'exported': tr('ui.pages.sql.text.exported'),
        'no_tasks': tr('ui.pages.sql.text.no_tasks'),
        'query_done': tr('ui.pages.sql.text.query_done'),
        'result_section': tr('ui.pages.sql.text.result_section'),
        'run_task': tr('pages.tasks.title'),
        'save_table': tr('ui.pages.sql.text.save_table'),
        'share': tr('ui.pages.sql.text.share'),
        'working': tr('ui.pages.sql.text.working'),
    }

    def __init__(self, controller, task_service, directory, *, theme):
        super().__init__(self.TEXT["result_section"], theme=theme)
        self.controller = controller
        self.task_service = task_service
        self.directory = directory
        self.share_button = CdwButton(self.TEXT["share"], icon=IconName.DOCUMENT)
        self.task_button = CdwButton(self.TEXT["run_task"], icon=IconName.TASKS)
        self.save_table_button = CdwButton(self.TEXT["save_table"], icon=IconName.CHECK)
        self.database_button = CdwButton(tr("dbfile.upload"), icon=IconName.DATABASE)
        self.database_button.clicked.connect(self.save_database)
        self.revert_button = CdwButton("", icon=IconName.RESET)
        self.revert_button.setToolTip(tr("data.revert"))
        self.revert_button.setAccessibleName(tr("data.revert"))
        self.revert_button.clicked.connect(self._revert)
        self.share_button.clicked.connect(self.share_result)
        self.task_button.clicked.connect(self.run_result_task)
        self.save_table_button.clicked.connect(self.save_edits)
        for button in (self.share_button, self.task_button, self.revert_button, self.save_table_button, self.database_button):
            self.header.addWidget(button)
        self.result_tabs = QueryResultsTabs(theme=self.theme)
        self.result_tabs.setObjectName("query_results_tabs")
        self.result_tabs.pendingChanged.connect(self._set_busy)
        self.result_tabs.currentChanged.connect(self._set_busy)
        self.result_tabs.closeRequested.connect(self.close_result_tab)
        self.content.addWidget(self.result_tabs, 1)
        self.controller.state_changed.connect(self._set_busy)
        self.controller.completed.connect(self._completed)
        self._set_busy()

    def _set_busy(self, *_):
        pane = self.result_tabs.current_pane()
        available = pane is not None and not self.controller.busy
        dirty = pane is not None and pane.dirty
        self.share_button.setEnabled(available and not dirty)
        self.database_button.setEnabled(available and not dirty)
        self.task_button.setEnabled(available and not dirty)
        self.revert_button.setVisible(dirty)
        self.revert_button.setEnabled(available)
        self.save_table_button.setEnabled(available and dirty)
        self.result_tabs.setEnabled(self.controller.state.operation != Operation.SAVE_EDITS)

    def _revert(self):
        pane = self.result_tabs.current_pane()
        if pane and pane.confirm_discard():
            pane.source_model.finish()

    def close_result_tab(self, index):
        if self.controller.busy or index < 0:
            return
        pane = self.result_tabs.widget(index)
        if pane is not None and pane.confirm_discard():
            self.controller.release_result(pane.snapshot.id)

    def share_result(self):
        if self.controller.busy or self.result_tabs.current_pane() is None:
            return
        menu = CdwMenu(self, theme=self.theme)
        choices = {}
        for index, (title, kind) in enumerate(self.SHARE_ACTIONS):
            if index == 2:
                menu.addSeparator()
            choices[menu.addAction(title)] = kind
        action = menu.exec(self.share_button.mapToGlobal(self.share_button.rect().bottomLeft()))
        kind = choices.get(action)
        menu.deleteLater()
        if kind in (CopyFormat.TEXT, CopyFormat.HTML):
            self.copy_result(kind)
        elif kind is not None:
            self.export_result(kind)

    def copy_result(self, format):
        pane = self.result_tabs.current_pane()
        if pane is not None and not self.controller.busy:
            if self.controller.copy_result(pane.snapshot.id, format, pane.proxy.selection()):
                self.log.emit(self.TEXT["working"])

    def export_result(self, format):
        pane = self.result_tabs.current_pane()
        if pane is None or self.controller.busy:
            return
        dialog = ExportResultDialog(format, self.result_tabs.tabText(self.result_tabs.currentIndex()),
                                    self.directory, self, theme=self.theme)
        if dialog.exec():
            if self.controller.export_result(pane.snapshot.id, dialog.path, dialog.format,
                                             dialog.delimiter, pane.proxy.selection()):
                self.log.emit(self.TEXT["working"])
        dialog.deleteLater()

    def save_database(self):
        pane = self.result_tabs.current_pane()
        if pane is None or pane.dirty or self.controller.busy:
            return
        dialog = SaveDatabaseDialog(self.controller.service, self, theme=self.theme)
        if dialog.exec() and self.controller.upload_result(pane.snapshot.id, dialog.target,
                                                          pane.proxy.selection(), dialog.schema.revision):
            self.log.emit(self.TEXT["working"])
        dialog.deleteLater()

    def save_edits(self):
        pane = self.result_tabs.current_pane()
        if pane is not None and pane.editing:
            pane.view.itemDelegate().commit_active()
        if pane is not None and pane.source_model.pending and not self.controller.busy:
            edits = tuple((row, column, value) for (row, column), value in pane.source_model.pending.items())
            if self.controller.save_edits(pane.snapshot.id, edits):
                self.log.emit(self.TEXT["working"])

    def run_result_task(self):
        pane = self.result_tabs.current_pane()
        if pane is None or self.controller.busy:
            return
        try:
            tasks = self.task_service.result_task_choices()
        except CdwError as error:
            self.error.emit(error)
            return
        if not tasks:
            self.tasks_requested.emit()
            self.log.emit(self.TEXT["no_tasks"])
            return
        dialog = ChooseTaskDialog(tasks, self, theme=self.theme)
        if dialog.exec():
            requires_input = next(required for key, _, required in tasks if key == dialog.task_id)
            if requires_input:
                started = self.controller.run_result_task(dialog.task_id, pane.snapshot.id, pane.proxy.selection())
            else:
                started = self.controller.run_task(dialog.task_id)
            if started:
                self.log.emit(self.TEXT["working"])
        dialog.deleteLater()

    def _completed(self, operation, value):
        if not self.controller.accepting:
            return
        if operation == Operation.QUERY:
            self.result_tabs.add_snapshot(value)
            self.log.emit(self.TEXT["query_done"])
        elif operation == Operation.SAVE_EDITS:
            snapshot_id, updates = value
            for index in range(self.result_tabs.count()):
                pane = self.result_tabs.widget(index)
                if pane.snapshot.id == snapshot_id:
                    pane.apply_saved(updates)
                    break
            self.log.emit(tr("data.saved").format(count=len(updates)))
        elif operation == Operation.RELEASE_RESULT:
            self.result_tabs.remove_snapshot(value)
        elif operation == Operation.COPY:
            text, html = value
            mime = QMimeData()
            mime.setText(text)
            if html is not None:
                mime.setHtml(html)
            QApplication.clipboard().setMimeData(mime)
            self.log.emit(self.TEXT["copied"])
        elif operation == Operation.SAVE_DATABASE:
            self.log.emit(tr("dbfile.saved").format(path=value))
        elif operation == Operation.EXPORT:
            self.log.emit(self.TEXT["exported"].format(path=value))
