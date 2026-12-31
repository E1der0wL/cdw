"""Single-line command with atomic, explicitly inserted argument objects."""
from dataclasses import replace
from uuid import uuid4

from qtpy.QtCore import QMimeData, QSizeF, Qt
from qtpy.QtGui import QColor, QTextCharFormat, QTextCursor, QTextFormat, QPyTextObject
from qtpy.QtWidgets import QTextEdit

from cdw.i18n import tr
from cdw.ui.design.icons import IconName
from cdw.ui.preset_inputs import Chip, TokenCommand
from cdw.ui.widgets import CdwFieldActionButton, StyledWidgetMixin

OBJECT = QTextFormat.UserObject + 1
REFERENCE = QTextFormat.UserProperty + 1
MIME_TYPE = "application/x-cdw-command-selection"


class _TokenRenderer(QPyTextObject):
    def intrinsicSize(self, document, position, fmt):
        editor = self.parent()
        metrics = editor.fontMetrics()
        style = editor.theme.current
        return QSizeF(metrics.horizontalAdvance(fmt.property(REFERENCE)) + 2 * style.metric("gap_small"),
                      metrics.height() + 2 * style.metric("border"))

    def drawObject(self, painter, rect, document, position, fmt):
        editor = self.parent()
        style = editor.theme.current
        painter.save()
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(style.colors["selection"]))
        radius = style.metric("gap_small")
        painter.drawRoundedRect(rect, radius, radius)
        painter.setFont(editor.font())
        painter.setPen(QColor(style.colors["selection_text"]))
        painter.drawText(rect, Qt.AlignCenter, fmt.property(REFERENCE))
        painter.restore()


class TokenField(StyledWidgetMixin, QTextEdit):
    """Qt stores the chip and its settings as one character in the undo history."""
    CONTROL = True
    DATA = REFERENCE + 1

    def __init__(self, *, theme):
        super().__init__()
        self.setProperty("cdwCommand", True)
        self.setAcceptRichText(False)
        self.setAcceptDrops(False)
        self.setTabChangesFocus(True)
        self.setLineWrapMode(QTextEdit.NoWrap)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.document().setDocumentMargin(0)
        self._renderer = _TokenRenderer(self)
        self.document().documentLayout().registerHandler(OBJECT, self._renderer)
        self._copied = None
        self.setAccessibleDescription(tr("args.token_help"))
        self.action_button = CdwFieldActionButton(tr("args.add"), self, icon=IconName.ADD, theme=theme)
        self.action_button.clicked.connect(self.add_parameter)
        self._bind_theme(theme)

    def apply_style(self, style):
        super().apply_style(style)
        self.document().setDefaultFont(self.font())
        self.setFixedHeight(self.minimumHeight())
        self.document().markContentsDirty(0, self.document().characterCount())
        self._layout_action()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, "theme"):
            self._layout_action()

    def _layout_action(self):
        style = self.theme.current
        width = style.metric("field_button_width")
        self.setViewportMargins(0, 0, width, 0)
        self.action_button.setGeometry(self.width() - width, 0, width, self.height() - style.metric("border"))
        self.action_button.raise_()

    def setText(self, text):
        self.setPlainText(text)
        self.moveCursor(QTextCursor.End)

    def text(self):
        return "".join(part if isinstance(part, str) else part.label for part in self.command().parts)

    def _objects(self):
        block = self.document().begin()
        while block.isValid():
            it = block.begin()
            while not it.atEnd():
                fragment = it.fragment()
                fmt = fragment.charFormat()
                if fmt.objectType() == OBJECT:
                    chip = fmt.property(self.DATA)
                    for i in range(fragment.position(), fragment.position() + fragment.length()):
                        yield i, chip
                it += 1
            block = block.next()

    def command(self, selection=None):
        start = selection.selectionStart() if selection else 0
        end = selection.selectionEnd() if selection else self.document().characterCount() - 1
        cursor = QTextCursor(self.document())
        cursor.setPosition(start)
        parts = []
        for position, chip in self._objects():
            if start <= position < end:
                cursor.setPosition(position, QTextCursor.KeepAnchor)
                parts.extend((cursor.selectedText(), chip))
                cursor.setPosition(position + 1)
        cursor.setPosition(end, QTextCursor.KeepAnchor)
        parts.append(cursor.selectedText().replace("\u2029", "\n"))
        return TokenCommand(tuple(parts))

    @classmethod
    def _format(cls, chip):
        fmt = QTextCharFormat()
        fmt.setObjectType(OBJECT)
        fmt.setProperty(REFERENCE, chip.label)
        fmt.setProperty(cls.DATA, chip)
        fmt.setVerticalAlignment(QTextCharFormat.AlignMiddle)
        return fmt

    def _insert(self, parts):
        cursor = self.textCursor()
        cursor.beginEditBlock()
        for part in parts:
            if isinstance(part, Chip):
                cursor.insertText("\ufffc", self._format(part))
            elif part:
                cursor.insertText(part, QTextCharFormat())
        cursor.endEditBlock()
        cursor.setCharFormat(QTextCharFormat())
        self.setTextCursor(cursor)

    def mouseDoubleClickEvent(self, event):
        index = self.cursorForPosition(event.pos()).position()
        objects = dict(self._objects())
        for position in (index, index - 1):
            if position in objects:
                cursor = self.textCursor()
                cursor.setPosition(position)
                left = self.cursorRect(cursor).left()
                cursor.setPosition(position + 1)
                right = self.cursorRect(cursor).left()
                if min(left, right) <= event.pos().x() <= max(left, right):
                    self.edit_parameter(position)
                    return
        super().mouseDoubleClickEvent(event)

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key_Return, Qt.Key_Enter):
            return
        if event.key() == Qt.Key_F2:
            position = self.textCursor().position()
            objects = dict(self._objects())
            for pos in (position, position - 1):
                if pos in objects:
                    self.edit_parameter(pos)
                    return
        super().keyPressEvent(event)

    def createMimeDataFromSelection(self):
        command = self.command(self.textCursor())
        mime = QMimeData()
        mime.setText("".join(p if isinstance(p, str) else p.label for p in command.parts))
        if any(isinstance(p, Chip) for p in command.parts):
            # Only a copy originating in this editor can carry live objects.
            key = uuid4().bytes
            self._copied = key, command
            mime.setData(MIME_TYPE, key)
        return mime

    def insertFromMimeData(self, mime):
        if self._copied and bytes(mime.data(MIME_TYPE)) == self._copied[0]:
            current = {c.parameter.id: c.parameter for _, c in self._objects()}

            def restore(part):
                if not isinstance(part, Chip):
                    return part
                return replace(part, parameter=current.get(part.parameter.id, part.parameter))

            self._insert(tuple(restore(part) for part in self._copied[1].parts))
        elif mime.hasText():
            self._insert((" ".join(mime.text().splitlines()),))
