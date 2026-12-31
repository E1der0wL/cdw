"""Session-local query drafts, optionally persisted in this workspace only."""
from qtpy.QtCore import QSettings, QTimer
from qtpy.QtGui import QTextCursor, QTextDocument
from qtpy.QtWidgets import QPlainTextDocumentLayout

from cdw.i18n import tr
from cdw.ui.widgets import CdwMenu


class SqlBuffer:
    """Keep undo history in a document owned by its tab, not by the shared editor."""

    def __init__(self, owner, editor, text=""):
        self.document = QTextDocument(owner)
        self.document.setDocumentLayout(QPlainTextDocumentLayout(self.document))
        self.document.setDefaultFont(editor.font())
        self.document.setPlainText(text)
        self.position = self.anchor = self.vertical = self.horizontal = 0
        self.preset = self.chain = None

    def state(self):
        return dict(sql=self.document.toPlainText(), position=self.position, anchor=self.anchor,
                    vertical=self.vertical, horizontal=self.horizontal)

    def restore(self, state):
        self.document.setPlainText(state["sql"])
        self.position, self.anchor = state["position"], state["anchor"]
        self.vertical, self.horizontal = state["vertical"], state["horizontal"]

    def reset_query(self, sql):
        """After a new result opens, leave the originating sheet on its own query."""
        if sql == self.document.toPlainText():
            return
        cursor = QTextCursor(self.document)
        cursor.select(QTextCursor.Document)
        cursor.insertText(sql)
        self.position = self.anchor = self.vertical = self.horizontal = 0
        self.preset = self.chain = None

    def capture(self, page):
        editor = page.sql_editor
        cursor = editor.textCursor()
        self.position, self.anchor = cursor.position(), cursor.anchor()
        self.vertical = editor.verticalScrollBar().value()
        self.horizontal = editor.horizontalScrollBar().value()
        self.preset, self.chain = page.workspace_presets.editing, page.sql_panel._chain

    def activate(self, page):
        editor = page.sql_editor
        editor.completer.popup().hide()
        self.document.setDefaultFont(editor.font())
        editor.setDocument(self.document)
        cursor = editor.textCursor()
        limit = self.document.characterCount() - 1
        cursor.setPosition(min(self.anchor, limit))
        cursor.setPosition(min(self.position, limit), QTextCursor.KeepAnchor)
        editor.setTextCursor(cursor)
        editor.verticalScrollBar().setValue(self.vertical)
        editor.horizontalScrollBar().setValue(self.horizontal)
        page.workspace_presets.editing = self.preset
        page.sql_panel._chain = self.chain


class SqlDrafts:
    LIMIT = 12

    def __init__(self, page):
        self.page = page
        self.settings = QSettings(str(page.service.config.data_directory / "window.ini"), QSettings.IniFormat)
        self.timer = QTimer(page)
        self.timer.setSingleShot(True)
        self.timer.setInterval(700)
        self.timer.timeout.connect(self.flush)
        menu = page.sql_panel.menu
        self.menu = CdwMenu(tr("draft.recent"), menu, theme=page.theme)
        menu.addMenu(self.menu)
        self.menu.aboutToShow.connect(self._populate)
        self.persist = menu.addAction(tr("draft.persist"))
        self.persist.setCheckable(True)
        self.persist.setChecked(self.settings.value("sql/restore", False, type=bool))
        self.persist.toggled.connect(self._toggle)
        self.recent = []
        if self.persist.isChecked():
            self.recent = self.settings.value("sql/drafts", [], type=list)[:self.LIMIT]
            if self.recent:
                self._restore(self.recent[0])
        page.sql_editor.textChanged.connect(self.changed)

    def changed(self):
        if self.persist.isChecked():
            self.timer.start()

    def _toggle(self, enabled):
        self.settings.setValue("sql/restore", enabled)
        if not enabled:
            self.settings.remove("sql/drafts")
        self.flush()

    def remember(self, text):
        if text.strip():
            self.recent = [text, *(x for x in self.recent if x != text)][:self.LIMIT]
            self.changed()

    def _entries(self):
        page = self.page
        current = page.sql_editor.toPlainText() if not page.properties else ""
        others = [tab.sql_buffer.document.toPlainText() for tab in page.result_tabs.data_panes()
                  if tab is not page.sheet_sql.owner and hasattr(tab, "sql_buffer")]
        return list(dict.fromkeys(x for x in (current, *others, *self.recent) if x.strip()))[:self.LIMIT]

    def flush(self):
        self.timer.stop()
        if self.persist.isChecked():
            self.settings.setValue("sql/drafts", self._entries())
        self.settings.sync()

    def _populate(self):
        self.menu.clear()
        for text in self._entries():
            label = " ".join(text.split())
            action = self.menu.addAction((label[:60] + ("…" if len(label) > 60 else "")).replace("&", "&&"))
            action.triggered.connect(lambda checked=False, sql=text: self._restore(sql))
        if not self.menu.actions():
            self.menu.addAction(tr("draft.none")).setEnabled(False)
        elif self.recent:
            self.menu.addSeparator()
            self.menu.addAction(tr("draft.clear")).triggered.connect(self._clear)

    def _clear(self):
        self.recent.clear()
        self.flush()

    def _restore(self, sql):
        self.remember(self.page.sql_editor.toPlainText())
        self.page.sql_panel.reset_chain()
        self.page.workspace_presets.editing = None
        self.page.sql_panel.replace_query(sql)
