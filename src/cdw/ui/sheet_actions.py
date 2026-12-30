"""Commands for one result tab. Send immutable data, never Qt models, to the worker."""
from dataclasses import dataclass, replace
from weakref import WeakMethod

from qtpy.QtCore import QEvent, QObject, Qt
from qtpy.QtGui import QKeySequence
from qtpy.QtWidgets import QApplication

from cdw.domain.calculations import CalculationSchema, operation_kind
from cdw.domain.contracts import CdwError
from cdw.domain.schema import SCALAR_TYPES
from cdw.domain.sheets import Grid, column_label, copy_cells, invalid, parse_clipboard
from cdw.i18n import tr
from cdw.ui.calculations import CalculationDialog
from cdw.ui.context_menu import Command, show_menu
from cdw.ui.controller import Operation
from cdw.ui.design.icons import IconName
from cdw.ui.design.spec import DialogSize
from cdw.ui.result_actions import ResultActionDialog
from cdw.ui.result_table import ViewChoices, ViewRows
from cdw.ui.sheet_handle import FillHandle
from cdw.ui.widgets import CdwComboBox, CdwLineEdit, CdwMenu


@dataclass
class Outcome:
    grid: Grid | None = None
    clipboard: str | None = None
    focus_view: bool = True


class SheetActions(QObject):
    ASYNC_CELLS = 10000
    LABELS = {
        "value": tr("sheet.value"),
        "name": tr("sheet.name"),
        "dtype": tr("sheet.dtype"),
        "expression": tr("sheet.expression"),
        "fill": tr("sheet.fill"),
        "type": tr("sheet.type"),
        "calc": tr("sheet.calc"),
        "rename": tr("sheet.rename"),
        "add_left": tr("sheet.add_left"),
        "add_right": tr("sheet.add_right"),
    }

    def __init__(self, pane, section):
        super().__init__(pane)
        self.pane = pane
        self.section = section
        self.view = pane.view
        self.proxy = pane.proxy
        self.proxy.run_view = WeakMethod(self.run)
        self.model = pane.source_model
        self.theme = pane.theme
        self.view.installEventFilter(self)
        if self.model.editable:
            self.view.itemDelegate().fillRequested.connect(self.fill)
        self.model.invalid.connect(self.section.log.emit)
        self.model.modelReset.connect(self.view.fit_columns)
        for widget, callback in ((self.view, self.cells), (pane.header, self.columns),
                                 (self.view.verticalHeader(), self.rows)):
            widget.setContextMenuPolicy(Qt.CustomContextMenu)
            widget.customContextMenuRequested.connect(callback)
        self.handle = FillHandle(self.view, self)

    def eventFilter(self, obj, event):
        if event.type() != QEvent.KeyPress or self.section.controller.busy:
            return False
        for key, callback in ((QKeySequence.Copy, self.copy), (QKeySequence.Cut, lambda: self.copy(True)),
                              (QKeySequence.Paste, self.paste), (QKeySequence.Find, self.search),
                              (QKeySequence.Replace, lambda: self.search(True))):
            if event.matches(key):
                callback()
                return True
        if event.key() == Qt.Key_Delete:
            self.fill(None if event.modifiers() & Qt.ControlModifier else "")
            return True
        if event.modifiers() == Qt.ControlModifier:
            if event.key() == Qt.Key_D:
                self.down()
                return True
            if event.key() in (Qt.Key_Enter, Qt.Key_Return):
                self.ask_fill()
                return True
        bar = self.section.find_bar
        if event.key() == Qt.Key_F3 and bar.query.text():
            if bar.isHidden():
                bar.open_find()
            else:
                bar.move_match(-1 if event.modifiers() & Qt.ShiftModifier else 1)
            return True
        if event.key() == Qt.Key_Escape and not bar.isHidden():
            bar.close_find()
            return True
        return False

    def run(self, work, *, size=0):
        controller = self.section.controller
        if controller.busy:
            return
        if size >= self.ASYNC_CELLS:
            identifier = self.pane.snapshot.id
            controller.submit(Operation.SHEET, lambda: (identifier, work()))
        else:
            try:
                self.complete(work())
            except CdwError as exc:
                self.section.error.emit(exc)

    def complete(self, outcome):
        if isinstance(outcome, (ViewChoices, ViewRows)):
            if self.proxy.result is outcome.result:
                self.proxy.install(outcome)
                if isinstance(outcome, ViewChoices):
                    self.pane.open_filter(outcome.column)
            return
        if outcome.clipboard is not None:
            QApplication.clipboard().setText(outcome.clipboard)
        grid = outcome.grid
        if grid is None or grid is self.model.grid:
            return
        self.model.apply(grid)
        if outcome.focus_view:
            self.view.setFocus()

    def change(self, work, *, size=0):
        grid = self.model.grid
        self.run(lambda: Outcome(work(grid)), size=size)

    def visible(self, rows):
        if not self.proxy.sort_levels and self.proxy.rowCount() == len(self.model.grid):
            return rows
        return self.proxy.source_rows(rows)

    def ranges(self):
        ranges = self.view.selectionModel().selection()
        if not ranges:
            current = self.view.currentIndex()
            r, c = max(0, current.row()), max(0, current.column())
            return [(range(r, min(r+1, self.proxy.rowCount())), range(c, c+1))]
        return [(range(a.top(), a.bottom()+1), range(a.left(), a.right()+1)) for a in ranges]

    def rectangle(self):
        areas = self.ranges()
        if len(areas) != 1:
            self.section.log.emit(tr("sheet.multirange"))
            return None
        return areas[0]

    def copy(self, cut=False):
        rect = self.rectangle()
        if not rect:
            return
        rows, cols = rect
        rows = self.visible(rows)
        grid = self.model.grid
        def work():
            data = copy_cells(grid, rows, cols)
            return Outcome(grid.fill(rows, cols, None) if cut else None, data)
        self.run(work, size=len(rows)*len(cols))

    def paste(self, headers=False):
        rect = self.rectangle()
        if not rect:
            return
        clipboard = QApplication.clipboard()
        mime = clipboard.mimeData()
        if mime is None or not mime.hasText():
            self.section.log.emit(tr("sheet.paste_error"))
            return
        data = clipboard.text()
        view_rows, cols = rect
        rows = self.visible(view_rows)
        grid = self.model.grid
        mapped = self.proxy.rowCount() != len(grid) or bool(self.proxy.sort_levels)
        if mapped and len(view_rows) <= 1 and len(cols) == 1:
            length = max(1, data.count("\n") + 1)
            available = self.visible(range(view_rows.start, min(self.proxy.rowCount(), view_rows.start+length)))
        else:
            available = None

        def work():
            matrix = parse_clipboard(data)
            target = rows
            if available is not None:
                height = len(matrix) - int(headers)
                if height > len(available):
                    invalid(tr("sheet.filtered"))
                target = available[:max(1, height)]
            updated = grid.paste(matrix, target, cols, headers, mapped=available is not None)
            return Outcome(updated)
        self.run(work, size=max(len(data), len(rows)*len(cols)))

    def fill(self, value):
        areas = [(self.visible(r), c) for r, c in self.ranges()]
        def work(grid):
            for rows, cols in areas:
                grid = grid.fill(rows, cols, value)
            return grid
        self.change(work, size=sum(len(r)*len(c) for r, c in areas))

    def down(self, series=False):
        rect = self.rectangle()
        if not rect:
            return
        rows, cols = rect
        seed = 2 if series and len(rows) > 2 and self.model.cell(self.proxy.source_row(rows[1]), cols[0]) is not None else 1
        if len(rows) > seed:
            self.extend(rows[:seed], rows[seed:], cols, series)

    def extend(self, seed, target, cols, series):
        seed, target = self.visible(seed), self.visible(target)
        self.change(lambda g: g.extend(seed, target, cols, series), size=len(target)*len(cols))

    def extend_right(self, rows, seed, target, series):
        rows = self.visible(rows)
        self.change(lambda g: g.extend_right(rows, seed, target, series), size=len(rows)*len(target))

    def _menu(self, widget, pos, options):
        show_menu(self.pane, widget.viewport().mapToGlobal(pos), options)

    def cells(self, pos):
        index = self.view.indexAt(pos)
        if index.isValid() and not self.view.selectionModel().isSelected(index):
            self.view.setCurrentIndex(index)
        options = [
            Command(tr("sheet.copy"), IconName.COPY, self.copy),
            Command(tr("sheet.cut"), IconName.CUT, lambda: self.copy(True)),
            Command(tr("sheet.paste"), IconName.PASTE, self.paste),
            Command(tr("sheet.headers"), IconName.TABLE, lambda: self.paste(True)),
            None,
        ]
        if index.isValid():
            if index.flags() & Qt.ItemIsEditable:
                options.insert(0, Command(tr("common.edit"), IconName.EDIT, lambda: self.view.edit(index)))
            options.extend([
                Command(tr("sheet.clear"), IconName.CLEAR, lambda: self.fill("")),
                Command(tr("data.null"), IconName.OMIT, lambda: self.fill(None)),
                Command(tr("sheet.fill"), IconName.REPLACE_ALL, self.ask_fill),
                Command(tr("sheet.down"), IconName.FIND_NEXT, self.down),
                Command(tr("sheet.series"), IconName.HASH, lambda: self.down(True)),
                None,
            ])
        options.extend([
            Command(tr("sheet.empty"), IconName.ADD, self.append_row),
            Command(tr("sheet.search"), IconName.SEARCH, self.search),
        ])
        self._menu(self.view, pos, options)

    def append_row(self):
        self.change(lambda g: g.insert(len(g)), size=len(self.model.grid))

    def rows(self, pos):
        header = self.view.verticalHeader()
        row = header.logicalIndexAt(pos)
        if row < 0:
            return
        selected = self.view.selectionModel()
        if not selected.rowIntersectsSelection(row):
            self.view.selectRow(row)
        areas = self.ranges()
        indices = areas[0][0] if len(areas) == 1 else sorted({r for rows, _ in areas for r in rows})
        rows = self.visible(indices)
        size = max(len(self.model.grid), len(rows)*self.model.columnCount())
        def insert(below, duplicate=False):
            at = rows[-1]+1 if below else rows[0]
            self.change(lambda g: g.insert(at, len(rows), rows if duplicate else ()), size=size)
        self._menu(header, pos, [
            Command(tr("sheet.above"), IconName.ADD, lambda: insert(False)),
            Command(tr("sheet.below"), IconName.ADD, lambda: insert(True)),
            Command(tr("sheet.duplicate"), IconName.COPY, lambda: insert(True, True)),
            Command(tr("sheet.delete"), IconName.DELETE, lambda: self.change(lambda g: g.delete(rows), size=size))])

    def columns(self, pos):
        header = self.pane.header
        col = header.logicalIndexAt(pos)
        if col < 0:
            return
        count = self.model.columnCount()
        selected = sorted({c for _, cols in self.ranges() for c in cols})
        cols = selected if col in selected else [col]
        def move(delta):
            self.change(lambda g: g.move(col, col+delta))
        self._menu(header, pos, [
            Command(tr("sheet.add_left"), IconName.ADD, lambda: self.column_dialog("add_left", col)),
            Command(tr("sheet.add_right"), IconName.ADD, lambda: self.column_dialog("add_right", col)),
            Command(tr("sheet.rename"), IconName.EDIT, lambda: self.column_dialog("rename", col)),
            Command(tr("sheet.type"), IconName.SETTINGS, lambda: self.column_dialog("type", col)),
            Command(tr("sheet.left"), IconName.FIND_NEXT, (lambda: move(-1)) if col else None, rotation=90),
            Command(tr("sheet.right"), IconName.FIND_NEXT, (lambda: move(1)) if col+1 < count else None, rotation=-90),
            Command(tr("sheet.drop"), IconName.DELETE, (lambda: self.change(lambda g: g.drop(cols)))
             if len(cols) < count else None), None,
            Command(tr("sheet.dedup_selected"), IconName.GROUP, lambda: self.dedup(cols)),
            Command(tr("sheet.calc"), IconName.ADD, lambda: self.column_dialog("calc"))])

    def tools(self, menu):
        actions = {menu.addAction(key): callback for key, callback in (
            (tr("sheet.copy_sheet"), self.copy_sheet), (tr("sheet.headers"), lambda: self.paste(True)),
            (tr("sheet.empty"), self.append_row), (tr("sheet.add_right"), lambda: self.column_dialog(
                "add_right", max(0, self.view.currentIndex().column()))),
            (tr("sheet.search"), self.search), (tr("sheet.dedup"), self.dedup),
            (tr("sheet.calc"), lambda: self.column_dialog("calc")))}

        if self.model.grid.helpers:
            submenu = CdwMenu(menu, theme=self.theme)
            submenu.setTitle(tr("calc.hidden_columns"))
            menu.addMenu(submenu)
            for field in self.model.grid.helpers:
                actions[submenu.addAction(field.name)] = lambda name=field.name: self.change(lambda g: g.reveal(name))
        return actions

    def copy_sheet(self):
        grid = self.model.grid
        indices = self.proxy.selection()
        if indices is not None:
            grid = replace(grid, order=tuple(grid.order[i] for i in indices))
        self.section.result_tabs.new_sheet(grid.result(), self.pane.snapshot.title)

    def dedup(self, cols=None):
        rows = self.visible(range(self.proxy.rowCount()))
        cols = cols or range(self.model.columnCount())
        self.change(lambda g: g.deduplicate(rows, cols), size=len(self.model.grid)*len(cols))

    def ask(self, title, fields):
        if title == "calc":
            grid = self.model.grid
            fields = grid.calculation_fields
            sample = {}
            if self.proxy.rowCount():
                row = self.proxy.source_row(max(0, self.view.currentIndex().row()))
                source = replace(grid, fields=fields)
                sample = {field.name: source.cell(row, col) for col, field in enumerate(fields)
                          if operation_kind(field.dtype) in ("date", "datetime")}
            columns = CalculationSchema({f.name: f.dtype for f in fields}, hidden=(f.name for f in grid.helpers))
            dialog = CalculationDialog(self.pane, columns, sample=sample)
            try:
                if dialog.exec():
                    spec = dialog.spec
                    return {"name": spec.name, "dtype": spec.dtype, "calculation": spec}
                return None
            finally:
                dialog.deleteLater()
        size = DialogSize.SMALL
        dialog = ResultActionDialog(self.LABELS[title], self.pane, theme=self.theme, dialog_size=size)
        widgets = {}
        for key, default, choices in fields:
            if choices:
                widget = CdwComboBox(theme=self.theme)
                if key == "dtype":
                    widget.setEditable(True)
                    widget.setInsertPolicy(CdwComboBox.NoInsert)
                widget.addItems(choices)
                widget.setCurrentText(default)
            else:
                widget = CdwLineEdit(theme=self.theme)
                widget.setText(default)
                widget.selectAll()
            dialog.form.addRow(self.LABELS[key], widget)
            widgets[key] = widget
        dialog.finish(tr("sheet.apply"), dialog.accept)
        accepted = dialog.exec()
        dialog.deleteLater()
        if accepted:
            return {key: w.currentText() if isinstance(w, CdwComboBox) else w.text() for key, w in widgets.items()}

    def ask_fill(self):
        result = self.ask("fill", [("value", "", None)])
        if result:
            self.fill(result["value"])

    def column_dialog(self, command, col=0):
        grid = self.model.grid
        f = grid.fields[col]
        fields = []
        if command not in ("type", "calc"):
            index = len(grid.fields)
            names = {field.name.casefold() for field in grid.calculation_fields}
            while column_label(index).casefold() in names:
                index += 1
            fields.append(("name", f.name if command == "rename" else column_label(index), None))
        if command not in ("rename", "calc"):
            default = f.dtype if command == "type" else "VARCHAR"
            fields.append(("dtype", default, tuple(dict.fromkeys((*SCALAR_TYPES, default)))))
        result = self.ask(command, fields)
        if not result:
            return
        if command == "type" and result["dtype"] == f.dtype:
            return
        name = result.get("name", f.name)
        if command == "rename":
            self.change(lambda g: g.rename(col, name))
            return
        service = self.section.controller.service
        title = self.pane.snapshot.title

        def transform(g):
            output = service.transform_sheet(g, name=name, dtype=result["dtype"],
                                             col=col if command == "type" else None,
                                             expression=result.get("expression"), title=title,
                                             calculation=result.get("calculation"))
            if command.startswith("add"):
                return output.move(len(g.fields), col + int(command == "add_right"))
            return output
        self.change(transform, size=self.ASYNC_CELLS)

    def search(self, replace=False):
        self.section.find_bar.open_find(replace)

    def find(self, needle):
        self.search()
        self.section.find_bar.query.setText(needle)
