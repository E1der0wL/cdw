"""Single-line source and step lists in the task editor."""
from pathlib import Path

from qtpy.QtCore import QEvent, QRect, QSignalBlocker, QSize, Qt
from qtpy.QtGui import QColor, QPainter
from qtpy.QtWidgets import QListWidget, QListWidgetItem, QStyle, QStyledItemDelegate

from cdw.i18n import tr
from cdw.ui.design.icons import IconName
from cdw.ui.panels import Panel, PanelGroup
from cdw.ui.primitives import StyledWidgetMixin, paint_check


class _ListRow(QStyledItemDelegate):
    def sizeHint(self, option, index):
        style = self.parent().theme.current
        return QSize(0, max(style.metric("header_action"), option.fontMetrics.height() + style.metric("gap_small")))

    def editorEvent(self, event, model, option, index):
        # Mouse clicks are handled by PanelList. Keep Qt's keyboard toggle.
        if event.type() == QEvent.KeyPress:
            return super().editorEvent(event, model, option, index)
        return False

    def paint(self, painter, option, index):
        view = self.parent()
        style = view.theme.current
        colors = style.colors
        gap = style.metric("header_gap")
        rect = option.rect
        area = rect.adjusted(gap, 0, -gap, 0)
        selected = bool(option.state & QStyle.State_Selected)
        painter.save()
        painter.setClipRect(rect)
        if selected:
            painter.setRenderHint(QPainter.Antialiasing)
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor(colors["selection"]))
            radius = style.metric("header_radius")
            painter.drawRoundedRect(rect, radius, radius)
        metrics = option.fontMetrics
        text = index.data()
        muted = QColor(colors["muted"])
        box = view.leading_rect(rect)
        area.setLeft(box.right() + 1 + style.metric("gap_small"))
        if view.steps:
            paint_check(painter, box, Qt.CheckState(index.data(Qt.CheckStateRole)), style,
                        enabled=view.isEnabled())
            number = index.data(Qt.AccessibleDescriptionRole)
            painter.setPen(muted)
            painter.drawText(area, Qt.AlignVCenter | Qt.AlignLeft, number)
            area.setLeft(area.left() + metrics.horizontalAdvance(number) + style.metric("gap_small"))
        else:
            icon = index.data(Qt.UserRole)
            view.theme.icons.icon(icon, colors["muted"], centered=True).paint(painter, box)
        if text == view.output_name:
            size = box.width()
            mark = QRect(area.right() - size + 1, box.y(), size, size)
            view.theme.icons.icon(IconName.CHECK, colors["accent_text"], centered=True).paint(painter, mark)
            area.setRight(mark.left() - gap)
        if not view.steps:
            detail = index.data(Qt.AccessibleDescriptionRole)
            label = metrics.elidedText(detail, Qt.ElideMiddle, max(0, area.width() // 2))
            painter.setPen(muted)
            painter.drawText(area, Qt.AlignVCenter | Qt.AlignRight, label)
            area.setRight(area.right() - metrics.horizontalAdvance(label) - style.metric("gap_small"))
        painter.setPen(QColor(colors["selection_text" if selected else "text"]))
        painter.drawText(area, Qt.AlignVCenter | Qt.AlignLeft, metrics.elidedText(text, Qt.ElideRight, max(0, area.width())))
        painter.restore()


class PanelList(StyledWidgetMixin, QListWidget):
    output_name = None
    _pressed_check = None

    def __init__(self, *, steps=False, theme):
        super().__init__()
        self.steps = steps
        self.setProperty("cdwPanelList", True)
        self.setUniformItemSizes(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setItemDelegate(_ListRow(self))
        self._bind_theme(theme)

    def apply_style(self, style):
        super().apply_style(style)
        self.setMinimumHeight(3 * style.metric("header_action"))
        self.scheduleDelayedItemsLayout()
        self.viewport().update()

    def leading_rect(self, rect):
        style = self.theme.current
        size = style.metric("check_size" if self.steps else "icon")
        return QRect(rect.x() + style.metric("header_gap"), rect.y() + (rect.height() - size) // 2, size, size)

    def _check_at(self, event):
        if self.steps and event.button() == Qt.LeftButton:
            pos = event.position().toPoint()
            item = self.itemAt(pos)
            if item is not None and self.leading_rect(self.visualItemRect(item)).contains(pos):
                return item

    def mousePressEvent(self, event):
        self._pressed_check = self._check_at(event)
        if self._pressed_check is None:
            return super().mousePressEvent(event)
        self.setCurrentItem(self._pressed_check)
        event.accept()

    def mouseReleaseEvent(self, event):
        if self._pressed_check is None:
            return super().mouseReleaseEvent(event)
        item, self._pressed_check = self._pressed_check, None
        if self._check_at(event) is item:
            item.setCheckState(Qt.Unchecked if item.checkState() == Qt.Checked else Qt.Checked)
        event.accept()

    def mouseDoubleClickEvent(self, event):
        if self._check_at(event) is None:
            return super().mouseDoubleClickEvent(event)
        event.accept()

    def populate(self, entries):
        with QSignalBlocker(self):
            current = self.currentRow()
            self._pressed_check = None
            self.clear()
            for position, entry in enumerate(entries, start=1):
                if self.steps:
                    item = QListWidgetItem(entry["name"])
                    item.setData(Qt.AccessibleDescriptionRole, f"{position}.")
                    item.setCheckState(Qt.Checked if entry.get("enabled", True) else Qt.Unchecked)
                else:
                    item = QListWidgetItem(entry.alias)
                    item.setData(Qt.UserRole, IconName.TERMINAL if entry.preset_id else IconName.DATABASE)
                    item.setData(Qt.AccessibleDescriptionRole, Path(entry.path).name if entry.path else tr("common.preset"))
                self.addItem(item)
            if current >= 0:
                self.setCurrentRow(min(current, self.count() - 1))


class _PlanPane(Panel):
    def __init__(self, title, *, theme, steps=False):
        super().__init__(title, theme=theme)
        self.items = PanelList(theme=theme, steps=steps)
        self.items.setAccessibleName(title)
        self.content.addWidget(self.items, 1)


class PlanSidebar(PanelGroup):
    def __init__(self, *, theme):
        sources = _PlanPane(tr("plan.data"), theme=theme)
        steps = _PlanPane(tr("plan.steps"), theme=theme, steps=True)
        super().__init__((sources, steps), (200, 300), theme=theme)
        self.sources, self.steps = sources, steps
