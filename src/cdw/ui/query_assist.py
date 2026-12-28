"""Interactive assistance shared by both SQL workspaces."""
from functools import partial

from qtpy.QtCore import QStringListModel, QThreadPool, QTimer, Qt, Signal, Slot
from qtpy.QtGui import QColor, QTextCharFormat, QTextCursor
from qtpy.QtWidgets import QCompleter, QTextEdit

from cdw.application.sql_assist import SqlCatalog
from cdw.ui.background import ServerAction
from cdw.ui.widgets import CdwQueryEditor


def _units(text):
    # QTextCursor uses UTF-16 offsets, including for supplementary characters.
    return len(text.encode("utf-16-le")) // 2


class AssistedQueryEditor(CdwQueryEditor):
    diagnosticChanged = Signal(str)

    def __init__(self, *, theme):
        super().__init__(theme=theme)
        self.catalog = SqlCatalog({})
        self._suggestions = QStringListModel(self)
        self.completer = QCompleter(self._suggestions, self)
        self.completer.setWidget(self)
        self.completer.popup().setProperty("cdwCompletion", True)
        self.completer.activated[str].connect(self._insert)
        self._fragment = ""
        self._timer = QTimer(self, singleShot=True, interval=400)
        self._timer.timeout.connect(self._analyze)
        self._worker = None
        self._version = 0
        self.textChanged.connect(self._invalidate)

    def set_catalog(self, tables):
        if tables != self.catalog.tables:
            self.catalog = SqlCatalog(tables)
            self.completer.popup().hide()
            self._invalidate()

    def _invalidate(self):
        self._version += 1
        self._timer.stop()
        self.setExtraSelections([])
        self.diagnosticChanged.emit("")
        if not self.document().isEmpty():
            self._timer.start()

    def _analyze(self):
        if self._worker:
            return
        sql = self.toPlainText()
        if not sql.strip():
            return
        self._checking = self._version
        self._worker = ServerAction(partial(self.catalog.diagnose, sql))
        self._worker.signals.completed.connect(self._checked, Qt.QueuedConnection)
        QThreadPool.globalInstance().start(self._worker)

    @Slot(object, object)
    def _checked(self, issue, error):
        self._worker = None
        if self._checking != self._version:
            if not self._timer.isActive():
                self._analyze()
            return
        if error or not issue:
            return
        self.diagnosticChanged.emit(issue.message)
        if issue.end > issue.start:
            sql = self.toPlainText()
            mark = QTextEdit.ExtraSelection()
            mark.cursor = self.textCursor()
            mark.cursor.setPosition(_units(sql[:issue.start]))
            mark.cursor.setPosition(_units(sql[:issue.end]), QTextCursor.KeepAnchor)
            mark.format.setUnderlineStyle(QTextCharFormat.WaveUnderline)
            mark.format.setUnderlineColor(QColor(self.theme.current.colors["error"]))
            self.setExtraSelections([mark])

    def _complete(self, manual=False):
        cursor = self.textCursor()
        sql = self.toPlainText()
        cursor.setPosition(0, QTextCursor.KeepAnchor)
        self._fragment, options = self.catalog.complete(sql, len(cursor.selectedText()), manual=manual)
        popup = self.completer.popup()
        if not options or (not manual and len(options) == 1 and options[0].casefold() == self._fragment.casefold()):
            popup.hide()
            return
        self._suggestions.setStringList(options)
        popup.setFont(self.font())
        popup.setCurrentIndex(self.completer.completionModel().index(0, 0))
        rect = self.cursorRect()
        margin = self.theme.current.metric("gap_small") * 2 + popup.verticalScrollBar().sizeHint().width()
        rect.setWidth(min(self.width(), popup.sizeHintForColumn(0) + margin))
        self.completer.complete(rect)

    @Slot(str)
    def _insert(self, suggestion):
        cursor = self.textCursor()
        cursor.setPosition(cursor.position() - _units(self._fragment), QTextCursor.KeepAnchor)
        cursor.insertText(suggestion)
        self.setTextCursor(cursor)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Space and event.modifiers() == Qt.ControlModifier:
            self._complete(manual=True)
            return
        popup = self.completer.popup()
        if popup.isVisible() and event.key() in (Qt.Key_Return, Qt.Key_Enter, Qt.Key_Tab, Qt.Key_Escape):
            event.ignore()
            return
        super().keyPressEvent(event)
        if event.text() and event.text().isprintable() and not event.modifiers() & (Qt.ControlModifier | Qt.AltModifier):
            self._complete()
        else:
            popup.hide()

    def inputMethodEvent(self, event):
        super().inputMethodEvent(event)
        if event.commitString() and not event.preeditString():
            self._complete()
