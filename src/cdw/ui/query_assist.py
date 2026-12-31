"""Interactive assistance shared by both SQL workspaces."""
from functools import partial

from qtpy.QtCore import QRect, QSize, QStringListModel, QThreadPool, QTimer, Qt, Signal, Slot
from qtpy.QtGui import QColor, QFontMetrics, QGuiApplication, QTextCharFormat, QTextCursor
from qtpy.QtWidgets import QCompleter, QStyle, QStyledItemDelegate, QTextEdit

from cdw.application.sql_assist import FUNCTIONS, KEYWORDS, SqlCatalog
from cdw.i18n import tr
from cdw.ui.design.icons import IconName
from cdw.ui.design.spec import TextRole
from cdw.ui.background import ServerAction
from cdw.ui.widgets import CdwQueryEditor


def _units(text):
    # QTextCursor uses UTF-16 offsets, including for supplementary characters.
    return len(text.encode("utf-16-le")) // 2


class CompletionRows(QStyledItemDelegate):
    """Compact completions. Only the SQL text is exposed to QCompleter for insertion."""

    MAX_ROWS = 14

    def __init__(self, popup, theme):
        super().__init__(popup)
        self.theme = theme
        self.height = popup.fontMetrics().height() + theme.current.metric("gap_small")
        self.catalog = SqlCatalog({})
        self.labels = {
            "keyword": tr("sql.suggest.keyword"), "function": tr("sql.suggest.function"),
            "source": tr("sql.suggest.source"), "sheet": tr("sql.suggest.sheet"),
            "column": tr("sql.suggest.column"), "table": tr("sql.suggest.table"),
        }

    def prepare(self, popup, options, catalog, available):
        self.catalog = catalog
        style = self.theme.current
        self.gap = style.metric("gap_small")
        self.meta_font = self.theme.font(TextRole.CAPTION)
        font = self.theme.font(TextRole.CODE)
        font.setPointSizeF(style.font_points() * .9)
        popup.setFont(font)
        self.metrics = QFontMetrics(font, popup)
        meta = QFontMetrics(self.meta_font, popup)
        self.badge = max(self.metrics.height(), meta.height())
        self.height = self.badge + self.gap
        self.label_width = max(map(meta.horizontalAdvance, self.labels.values()))
        # Bound measurement work even for catalogs with thousands of columns.
        text_width = max(map(self.metrics.horizontalAdvance, options[:128]))
        preferred = text_width + self.badge + self.label_width + 6 * self.gap + popup.verticalScrollBar().sizeHint().width()
        scale = style.preferences.ui_scale
        return min(available, round(760 * scale), max(round(420 * scale), preferred))

    def sizeHint(self, option, index):
        return QSize(1, self.height)

    def kind(self, text):
        if text in self.catalog.sheet_labels:
            return "sheet", IconName.TABLE
        if text in self.catalog.table_labels:
            return ("source", IconName.DATABASE) if self.catalog.workspace else ("table", "T")
        if text in FUNCTIONS:
            return "function", "ƒ"
        return ("keyword", "K") if text in KEYWORDS else ("column", "C")

    def paint(self, painter, option, index):
        text = index.data()
        kind, symbol = self.kind(text)
        colors = self.theme.current.colors
        selected = bool(option.state & QStyle.State_Selected)
        painter.save()
        rect, gap = option.rect, self.gap
        if selected or option.state & QStyle.State_MouseOver:
            painter.fillRect(rect, QColor(colors["selection" if selected else "hover"]))
        badge = QRect(rect.x() + gap, rect.y() + gap // 2, self.badge, self.badge)
        tint = QColor(colors["accent_text"] if kind in ("table", "column", "sheet") else colors["muted"])
        fill = QColor(tint)
        fill.setAlpha(36)
        painter.setPen(Qt.NoPen)
        painter.setBrush(fill)
        painter.drawRoundedRect(badge, 3, 3)
        painter.setFont(self.meta_font)
        painter.setPen(tint)
        if isinstance(symbol, IconName):
            self.theme.icons.icon(symbol, tint.name(), centered=True).paint(painter, badge)
        else:
            painter.drawText(badge, Qt.AlignCenter, symbol)
        meta = rect.adjusted(0, 0, -gap, 0)
        painter.setPen(QColor(colors["muted"]))
        painter.drawText(meta, Qt.AlignRight | Qt.AlignVCenter, self.labels[kind])
        name = rect.adjusted(self.badge + gap * 2, 0, -self.label_width - gap * 3, 0)
        painter.setFont(option.font)
        painter.setPen(QColor(colors["selection_text" if selected else "text"]))
        painter.drawText(name, Qt.AlignLeft | Qt.AlignVCenter, self.metrics.elidedText(text, Qt.ElideMiddle, name.width()))
        painter.restore()


class AssistedQueryEditor(CdwQueryEditor):
    diagnosticChanged = Signal(str)

    def __init__(self, *, theme):
        super().__init__(theme=theme)
        self.catalog = SqlCatalog({})
        self._suggestions = QStringListModel(self)
        self.completer = QCompleter(self._suggestions, self)
        self.completer.setWidget(self)
        self.completer.setMaxVisibleItems(CompletionRows.MAX_ROWS)
        popup = self.completer.popup()
        popup.setProperty("cdwCompletion", True)
        popup.setUniformItemSizes(True)
        self.verticalScrollBar().valueChanged.connect(popup.hide)
        self.horizontalScrollBar().valueChanged.connect(popup.hide)
        popup.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self._rows = CompletionRows(popup, self.theme)
        popup.setItemDelegate(self._rows)
        self.completer.activated[str].connect(self._insert)
        self._fragment = ""
        self._timer = QTimer(self, singleShot=True, interval=400)
        self._timer.timeout.connect(self._analyze)
        self._worker = None
        self._version = 0
        self.textChanged.connect(self._invalidate)

    def set_catalog(self, tables, *, ddl=False, workspace=False):
        if tables != self.catalog.tables or ddl != self.catalog.ddl or workspace != self.catalog.workspace:
            self.catalog = SqlCatalog(tables, ddl=ddl, workspace=workspace)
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
        # cursorRect is relative to the viewport, while QCompleter uses the editor.
        rect = self.cursorRect()
        rect.moveTopLeft(self.viewport().mapTo(self, rect.topLeft()))
        screen = QGuiApplication.screenAt(self.mapToGlobal(rect.center())) or self.screen()
        available = screen.availableGeometry()
        gap = self.theme.current.metric("gap_small")
        rect.adjust(0, -gap, 0, gap)
        rect.setWidth(self._rows.prepare(popup, options, self.catalog, available.width() - 2 * gap))
        self._suggestions.setStringList(options)
        popup.setCurrentIndex(self.completer.completionModel().index(0, 0))
        self.completer.complete(rect)
        # Qt can clamp a tall popup back across the cursor near the screen edge.
        # Keep a full line clear even if only a few suggestion rows fit.
        rect.moveTopLeft(self.mapToGlobal(rect.topLeft()))
        popup.setGeometry(self._popup_rect(rect, available, popup.size()))

    @staticmethod
    def _popup_rect(line, available, size):
        above = line.top() - available.top()
        below = available.bottom() - line.bottom()
        use_below = below >= size.height() or below >= above
        height = min(size.height(), max(0, below if use_below else above))
        y = line.bottom() + 1 if use_below else line.top() - height
        width = min(size.width(), available.width())
        x = min(max(available.left(), line.left()), available.right() - width + 1)
        return QRect(x, y, width, height)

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
