"""Transient menus use the same commands, permissions and prompts as the toolbar."""

import csv
from dataclasses import dataclass
from io import StringIO
from typing import Callable

from qtpy.QtCore import QPersistentModelIndex, Qt
from qtpy.QtWidgets import QAbstractItemView, QApplication

from cdw.i18n import tr
from cdw.ui.design.icons import IconName
from cdw.ui.models import ResultTableModel
from cdw.ui.widgets import CdwButton, CdwCommandMenu


@dataclass(frozen=True)
class Command:
    label: str
    icon: IconName
    run: Callable | None
    enabled: bool = True
    rotation: int = 0


def show_menu(owner, global_pos, items, *, valid=None):
    """Items can be commands, existing buttons or None for a group boundary."""
    menu = CdwCommandMenu(owner, theme=owner.theme)
    handlers = {}
    separator = False
    for item in items:
        if item is None:
            separator = bool(handlers)
            continue
        if separator:
            menu.addSeparator()
            separator = False
        if isinstance(item, CdwButton):
            item = Command(item.text() or item.accessibleName(), item.icon_name, item.click,
                           item.isEnabled(), item.icon_rotation)
        action = menu.add_command(item.label, item.icon, rotation=item.rotation)
        action.setEnabled(item.enabled and item.run is not None)
        handlers[action] = item.run
    try:
        choice = menu.exec(global_pos) if handlers else None
        if choice in handlers and choice.isEnabled() and (valid is None or valid()):
            handlers[choice]()
    finally:
        menu.deleteLater()


def bind_rows(view, commands):
    """Resolve the target before reading button state. Empty space has no row actions."""
    def open_menu(pos):
        index = view.indexAt(pos)
        selection = view.selectionModel()
        if index.isValid() and not selection.isSelected(index):
            view.setCurrentIndex(index)
        target = QPersistentModelIndex(index)
        row = index.row()
        key = index.siblingAtColumn(0).data(Qt.UserRole)
        items = commands(row)

        def still_selected():
            # A refresh can reuse an existing row for a different task or run.
            return row < 0 or (target.isValid() and target.row() == row
                               and index.siblingAtColumn(0).data(Qt.UserRole) == key
                               and view.selectionModel().isSelected(index))

        if items:
            show_menu(view, view.viewport().mapToGlobal(pos), items, valid=still_selected)

    view.setContextMenuPolicy(Qt.CustomContextMenu)
    view.customContextMenuRequested.connect(open_menu)


def _copy_selection(view):
    buffer = StringIO(newline="")
    writer = csv.writer(buffer, dialect="excel-tab")
    model = view.model()
    if isinstance(model, ResultTableModel):
        # DisplayRole truncates long strings. Copy the complete preview value.
        def value(row, col):
            return model.display_text(model.cell(row, col))
    else:
        def value(row, col):
            return model.index(row, col).data()

    for area in sorted(view.selectionModel().selection(), key=lambda a: (a.top(), a.left())):
        columns = [c for c in range(area.left(), area.right() + 1) if not view.isColumnHidden(c)]
        for row in range(area.top(), area.bottom() + 1):
            if not view.isRowHidden(row):
                writer.writerow(value(row, col) for col in columns)
    QApplication.clipboard().setText(buffer.getvalue())


def selection_commands(view):
    items = [Command(tr("sheet.copy"), IconName.COPY, lambda: _copy_selection(view),
                     view.selectionModel().hasSelection())]
    if view.selectionMode() != QAbstractItemView.SingleSelection:
        items.append(Command(tr("common.select_all"), IconName.SELECT_ALL, view.selectAll,
                             view.model().rowCount() > 0))
    return items


def bind_readonly(view):
    bind_rows(view, lambda row: selection_commands(view))
