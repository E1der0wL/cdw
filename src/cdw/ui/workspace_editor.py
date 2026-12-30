"""Registration pages that keep their draft while the user visits another page."""
from copy import deepcopy

from qtpy.QtCore import QRect, Qt, Signal
from qtpy.QtGui import QColor, QFontMetrics, QPainter

from cdw.i18n import tr
from cdw.ui.busy_overlay import BusyOverlay
from cdw.ui.design.icons import IconName
from cdw.ui.design.spec import ButtonVariant, LayoutRole, TextRole
from cdw.ui.pages.base import BasePage
from cdw.ui.workspace_toolbar import Toolbar
from cdw.ui.widgets import (
    CdwButton, CdwHBoxLayout, CdwIconButton, CdwLabel, CdwLineEdit, CdwMessageBox, CdwScrollArea,
    CdwTabWidget, CdwVBoxLayout, CdwWidget,
)


class _EditorLayout(CdwVBoxLayout):
    def apply_style(self, style):
        super().apply_style(style)
        # Include the space above the centered action in the outer inset.
        above = (style.metric("toolbar_height") - style.metric("editor_action_height")) // 2
        self.setContentsMargins(0, max(0, style.metric("editor_bar_inset") - above), 0, 0)


class _EditorAction(CdwButton):
    CONTROL = False

    def apply_style(self, style):
        super().apply_style(style)
        content = max(self.fontMetrics().height(), self.iconSize().height())
        self.setFixedHeight(max(style.metric("editor_action_height"), content + 2 * style.metric("tool_padding")))


class _EditorName(CdwLineEdit):
    """Render the name as a title until the user focuses the field."""

    def __init__(self, *, theme):
        super().__init__(theme=theme)
        self.setProperty("cdwEditorName", True)
        self.setCursor(Qt.PointingHandCursor)
        self._before_edit = ""
        self.textChanged.connect(self.updateGeometry)

    def sizeHint(self):
        hint = super().sizeHint()
        style = self.theme.current
        metrics = QFontMetrics(self.theme.font(TextRole.EDITOR_TITLE, style))
        width = metrics.horizontalAdvance(self.text()) + style.metric("header_icon") + style.metric("gap")
        hint.setWidth(max(width, style.metric("editor_name_width")))
        return hint

    def focusInEvent(self, event):
        self._before_edit = self.text()
        self.setCursor(Qt.IBeamCursor)
        super().focusInEvent(event)

    def focusOutEvent(self, event):
        super().focusOutEvent(event)
        self.setCursor(Qt.PointingHandCursor)
        self.update()

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Escape:
            self.setText(self._before_edit)
            self.clearFocus()
        elif event.key() in (Qt.Key_Enter, Qt.Key_Return):
            self.clearFocus()
        else:
            super().keyPressEvent(event)

    def paintEvent(self, event):
        if self.hasFocus():
            super().paintEvent(event)
            return
        style = self.theme.current
        font = self.theme.font(TextRole.EDITOR_TITLE, style)
        metrics = QFontMetrics(font)
        gap, size = style.metric("gap_small"), style.metric("header_icon")
        title = metrics.elidedText(self.text() or self.placeholderText(), Qt.ElideRight,
                                   max(0, self.width() - size - gap))
        painter = QPainter(self)
        painter.setFont(font)
        painter.setPen(QColor(style.colors["text" if self.text() else "muted"]))
        painter.drawText(self.rect(), Qt.AlignLeft | Qt.AlignVCenter | Qt.TextSingleLine, title)
        icon = self.theme.icons.icon(IconName.EDIT, style.colors["muted"])
        icon.paint(painter, QRect(metrics.horizontalAdvance(title) + gap, (self.height() - size) // 2, size, size))
        painter.end()


class EmbeddedEditor(CdwWidget):
    finished = Signal(bool)

    def __init__(self, *, theme, back, surface="window", bar_role=LayoutRole.TOOLBAR_SPACED):
        super().__init__(theme=theme, surface=surface)
        layout = _EditorLayout(self, role=LayoutRole.ROW, theme=self.theme)
        self.toolbar = Toolbar(theme=self.theme, role=bar_role, surface="editorBar")
        header = self.toolbar.row
        layout.addWidget(self.toolbar)
        self.back_button = CdwIconButton(back, icon=IconName.CHEVRON_DOWN, icon_rotation=90,
                                         variant=ButtonVariant.TOOL, theme=self.theme)
        self.back_button.clicked.connect(self._back)
        header.addWidget(self.back_button)
        self.body = layout
        self.header = header

    def _loaded(self):
        # Compare the raw inputs, including invalid drafts, without parsing or running them.
        self._initial = deepcopy(self._state())

    def confirm_discard(self):
        if self._state() == self._initial:
            return True
        prompt = tr("editor.discard").format(name=self.name_edit.text().strip() or self.windowTitle())
        return CdwMessageBox.question(self, CdwMessageBox.Action.DISCARD, prompt) == CdwMessageBox.Yes

    def _back(self):
        if self.confirm_discard():
            self.reject()

    def reject(self):
        self.finished.emit(False)
        self.hide()

    def accept(self):
        self.finished.emit(True)
        self.hide()

    def closeEvent(self, event):
        self.reject()
        event.setAccepted(not self.isVisible())


class WorkspaceEditor(EmbeddedEditor):
    def __init__(self, *, theme, back, name, editing):
        super().__init__(theme=theme, back=back, surface="workspaceEditor", bar_role=LayoutRole.EDITOR_BAR)
        header = self.header
        layout = self.body
        self.name_edit = _EditorName(theme=self.theme)
        self.name_edit.setAccessibleName(name)
        self.name_edit.setPlaceholderText(name)
        header.addWidget(self.name_edit)
        header.addStretch(1)
        self.actions = CdwHBoxLayout(role=LayoutRole.ROW, theme=self.theme)
        header.addLayout(self.actions)
        label = tr("ui.preset_dialog.labels.update") if editing else tr("ui.preset_dialog.labels.save")
        self.save_button = _EditorAction(label, icon=IconName.CHECK, variant=ButtonVariant.PRIMARY, theme=self.theme)
        self.save_button.clicked.connect(self._save)
        header.addWidget(self.save_button)
        self.tabs = CdwTabWidget(theme=self.theme, underlined=True)
        # Reserve the frame even when a tab needs scrollbars. Tab content
        # supplies its own padding below the tab bar on all four sides.
        pane = CdwVBoxLayout(role=LayoutRole.EDITOR_TABS, theme=self.theme)
        pane.addWidget(self.tabs, 1)
        layout.addLayout(pane, 1)
        self.feedback = CdwLabel(role=TextRole.ERROR, theme=self.theme)
        self.feedback.setWordWrap(True)
        layout.addWidget(self.feedback)
        self.busy_overlay = BusyOverlay(self)
        self.busy_overlay.cancel_requested.connect(self._cancel_preview)

    def _add_tab(self, page, title):
        scroll = CdwScrollArea(theme=self.theme)
        scroll.setWidget(page)
        # QScrollArea enables auto-fill on setWidget, covering the editor frame.
        page.setAutoFillBackground(False)
        self.tabs.addTab(scroll, title)
        return scroll

    def _state(self):
        return (self.name_edit.text(), self.cwd_edit.text(), self.environment_editor.table.snapshot())


class EditablePage(BasePage):
    """Keep the underlying view alive while a nested editor is open."""

    def __init__(self, parent=None, *, theme=None):
        super().__init__(parent, theme=theme)
        self.editors = []
        self.overview = CdwWidget(theme=self.theme)
        self.overview_layout = CdwVBoxLayout(self.overview, role=LayoutRole.FLUSH, theme=self.theme)
        self.content.addWidget(self.overview, 1)

    @property
    def editor(self):
        return self.editors[-1] if self.editors else None

    def open_editor(self, editor):
        (self.editor or self.overview).hide()
        self.editors.append(editor)
        self.content.addWidget(editor, 1)
        if isinstance(editor, WorkspaceEditor):
            editor.busy_overlay.setParent(self.window())
        editor.finished.connect(self._editor_finished)
        editor.show()
        if editor.original is None:
            editor.name_edit.setFocus()
        else:
            editor.setFocus()

    def _editor_finished(self, saved):
        editor = self.editors.pop()
        if isinstance(editor, WorkspaceEditor):
            editor.busy_overlay.finish()
            editor.busy_overlay.deleteLater()
        self.content.removeWidget(editor)
        editor.hide()
        editor.deleteLater()
        (self.editor or self.overview).show()
        self.editor_closed(editor, saved)
