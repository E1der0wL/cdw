"""Shared controls and UTF-16 replacement logic for searchable tables."""
import re
from functools import partial

from qtpy.QtCore import QEvent, QRegularExpression, Qt
from qtpy.QtGui import QKeySequence, QShortcut
from qtpy.QtWidgets import QSizePolicy

from cdw.i18n import tr
from cdw.ui.design.icons import IconName
from cdw.ui.design.spec import ButtonVariant, LayoutRole, TextRole
from cdw.ui.widgets import CdwGridLayout, CdwHBoxLayout, CdwIconButton, CdwLabel, CdwWidget
from cdw.ui.workspace_toolbar import ToolbarLineEdit


class _Icon(CdwIconButton):
    CONTROL = False
    ICON_METRIC = "header_icon"

    def __init__(self, label, icon, theme, *, parent, toggle=False, rotation=0):
        super().__init__(label, parent, variant=ButtonVariant.TOOL, icon=icon, icon_rotation=rotation, theme=theme)
        self.setCheckable(toggle)

    def apply_style(self, style):
        super().apply_style(style)
        self.setFixedSize(style.metric("header_action"), style.metric("header_action"))


class _Input(ToolbarLineEdit):
    def __init__(self, label, theme, *, parent):
        super().__init__(parent, theme=theme)
        self.setPlaceholderText(label)
        self.setAccessibleName(label)


class _Query(_Input):
    def __init__(self, parent, theme):
        super().__init__(tr("sheet.find"), theme, parent=parent)
        # Icon buttons resolve the find bar's stylesheet during construction.
        self.options = CdwWidget(self, theme=theme)
        self.case = _Icon(tr("find.case"), IconName.MATCH_CASE, theme, parent=self.options, toggle=True)
        self.word = _Icon(tr("find.word"), IconName.MATCH_WORD, theme, parent=self.options, toggle=True)
        self.regex = _Icon(tr("find.regex"), IconName.MATCH_REGEX, theme, parent=self.options, toggle=True)
        row = CdwHBoxLayout(self.options, role=LayoutRole.FLUSH, theme=theme)
        for button in (self.case, self.word, self.regex):
            row.addWidget(button)
        theme.changed.connect(self._arrange)
        self._arrange()

    def sizeHint(self):
        hint = super().sizeHint()
        hint.setWidth(max(hint.width(), self.fontMetrics().horizontalAdvance("M" * 21)))
        return hint

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._arrange()

    def _arrange(self):
        width = self.options.sizeHint().width() + 2 * self.theme.current.metric("border")
        self.options.setGeometry(self.width() - width, 0, self.options.sizeHint().width(), self.height())
        self.setTextMargins(0, 0, width, 0)


class FindBar(CdwWidget):
    def __init__(self, launcher, *, theme, selection_label):
        super().__init__(theme=theme, surface="findBar")
        self.hide()
        self.launcher = launcher
        self.hits = []
        self.current = 0
        self.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)
        grid = CdwGridLayout(self, role=LayoutRole.FIND_BAR, theme=theme)
        grid.setColumnStretch(1, 1)
        self.toggle = _Icon(tr("find.toggle"), IconName.CHEVRON_DOWN, theme, parent=self, rotation=270)
        grid.addWidget(self.toggle, 0, 0, 2, 1, Qt.AlignVCenter)
        self.query = _Query(self, theme)
        grid.addWidget(self.query, 0, 1)
        row = CdwHBoxLayout(role=LayoutRole.SECTION_HEADER, theme=theme)
        grid.addLayout(row, 0, 2)
        self.count = CdwLabel(role=TextRole.CAPTION, theme=theme)
        self.count.setWordWrap(False)
        self.count.setAlignment(Qt.AlignCenter)
        self.previous = _Icon(tr("find.previous"), IconName.FIND_NEXT, theme, parent=self, rotation=180)
        self.next = _Icon(tr("sheet.next"), IconName.FIND_NEXT, theme, parent=self)
        self.selection = _Icon(selection_label, IconName.FIND_SELECTION, theme, parent=self, toggle=True)
        self.dismiss = _Icon(tr("common.close"), IconName.CLOSE, theme, parent=self)
        for widget in (self.count, self.previous, self.next, self.selection, self.dismiss):
            row.addWidget(widget)

        self.replacement = _Input(tr("sheet.replace"), theme, parent=self)
        grid.addWidget(self.replacement, 1, 1)
        actions = CdwHBoxLayout(role=LayoutRole.SECTION_HEADER, theme=theme)
        grid.addLayout(actions, 1, 2)
        self.replace_one = _Icon(tr("find.replace"), IconName.REPLACE, theme, parent=self)
        self.replace_all = _Icon(tr("sheet.replace_all"), IconName.REPLACE_ALL, theme, parent=self)
        actions.addWidget(self.replace_one)
        actions.addWidget(self.replace_all)
        actions.addStretch()
        self._expand(False)
        self.launcher.clicked.connect(self._launch)
        self.dismiss.clicked.connect(self.close_find)
        self.toggle.clicked.connect(self.toggle_replace)
        self.previous.clicked.connect(lambda: self.move_match(-1))
        self.next.clicked.connect(lambda: self.move_match(1))
        self.previous.clicked.connect(self.query.setFocus)
        self.next.clicked.connect(self.query.setFocus)
        self.replace_one.clicked.connect(lambda: self.replace(False))
        self.replace_all.clicked.connect(lambda: self.replace(True))
        self.query.textChanged.connect(self.refresh)
        for option in (self.query.case, self.query.word, self.query.regex, self.selection):
            option.toggled.connect(self.refresh)
            option.clicked.connect(self.query.setFocus)
        for edit in (self.query, self.replacement):
            edit.installEventFilter(self)
        for keys, callback in (("Esc", self.close_find), ("F3", partial(self.move_match, 1)),
                               ("Shift+F3", partial(self.move_match, -1))):
            shortcut = QShortcut(QKeySequence(keys), self)
            shortcut.setContext(Qt.WidgetWithChildrenShortcut)
            shortcut.activated.connect(callback)
        theme.changed.connect(self._size_count)
        self._size_count()

    def _size_count(self):
        self.query.setMinimumWidth(self.query.options.sizeHint().width()
                                   + self.query.fontMetrics().horizontalAdvance("MMMMMM"))
        self.count.setMinimumWidth(self.count.fontMetrics().horizontalAdvance(tr("find.invalid")))

    def _launch(self):
        self.open_find()

    def open_find(self, replace=False):
        if not self.launcher.isCheckable():
            self.launcher.hide()
        else:
            self.launcher.setChecked(True)
        self.show()
        if replace:
            self._expand(True)
        self.query.setFocus()
        self.query.selectAll()
        self.refresh()

    def close_find(self):
        self.hide()
        self.launcher.setChecked(False)
        self.launcher.show()
        self.refresh()
        if self.table is not None:
            self.table.setFocus()

    def toggle_replace(self):
        self._expand(self.replacement.isHidden())
        (self.query if self.replacement.isHidden() else self.replacement).setFocus()

    def _expand(self, enabled):
        self.toggle.set_icon_rotation(0 if enabled else 270)
        for widget in (self.replacement, self.replace_one, self.replace_all):
            widget.setVisible(enabled)

    def eventFilter(self, obj, event):
        if event.type() == QEvent.KeyPress and event.key() in (Qt.Key_Return, Qt.Key_Enter):
            if obj is self.query:
                self.move_match(-1 if event.modifiers() & Qt.ShiftModifier else 1)
            elif obj is self.replacement:
                self.replace(False)
            return True
        return super().eventFilter(obj, event)

    def _table_changed(self):
        if not self.isHidden():
            self.refresh()

    def _selection_changed(self):
        if self.selection.isChecked():
            self._table_changed()

    def _pattern(self):
        pattern = self.query.text()
        if not self.query.regex.isChecked():
            pattern = QRegularExpression.escape(pattern)
        if self.query.word.isChecked():
            pattern = rf"(?<!\w)(?:{pattern})(?!\w)"
        options = QRegularExpression.UseUnicodePropertiesOption
        if not self.query.case.isChecked():
            options |= QRegularExpression.CaseInsensitiveOption
        return QRegularExpression(pattern, options)


def substitute(text, matches, replacement, regex):
    """Return the changed text and the UTF-16 position after the last replacement."""
    def group(match):
        token = match.group()[1:]
        if token == "$":
            return "$"
        number = int(token)
        return hit.captured(number) if number <= hit.regularExpression().captureCount() else match.group()

    original = text.encode("utf-16-le")
    result = bytearray()
    end = 0
    for hit in matches:
        result.extend(original[end:hit.capturedStart() * 2])
        value = re.sub(r"\$(?:\$|[0-9]{1,2})", group, replacement) if regex else replacement
        result.extend(value.encode("utf-16-le"))
        end = hit.capturedEnd() * 2
    resume = len(result) // 2
    result.extend(original[end:])
    return result.decode("utf-16-le"), resume
