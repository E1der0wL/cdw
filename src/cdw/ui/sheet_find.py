"""Search immutable sheet snapshots in visible order without changing the selection."""
from array import array
from bisect import bisect_left
from heapq import merge
from itertools import groupby
from threading import Event

from qtpy.QtCore import QItemSelectionModel, QThreadPool, QTimer, Slot

from cdw.domain.sheets import invalid
from cdw.i18n import tr
from cdw.ui.background import ServerAction
from cdw.ui.find_bar import FindBar, substitute
from cdw.ui.models import ResultTableModel
from cdw.ui.sheet_actions import Outcome, SheetActions


def _matches(pattern, text):
    iterator = pattern.globalMatch(text)
    while iterator.hasNext():
        yield iterator.next()


def _positions(rows, cols, width):
    for row in rows:
        for col in cols:
            yield row * width + col


class _Search:
    """Store eight bytes per occurrence. Resolve spans only for visible cells."""

    def __init__(self, pane, pattern, selection, literal, case_sensitive):
        self.grid = pane.source_model.grid
        self.width = len(self.grid.fields)
        self.rows = pane.proxy.selection() if pane.proxy.has_filters_or_sort else range(len(self.grid))
        self.resume = None
        self.pattern = pattern
        self.case_sensitive = case_sensitive
        self.literal = literal if case_sensitive else literal.lower()
        self.areas = [(range(a.top(), a.bottom() + 1), range(a.left(), a.right() + 1))
                      for a in pane.view.selectionModel().selection()] if selection else [
                          (range(len(self.rows)), range(self.width))]
        self.size = sum(len(rows) * len(cols) for rows, cols in self.areas)
        self.hits = array("Q")
        self.cancel = Event()
        self.active = None

    def cell(self, pos):
        row, col = divmod(pos, self.width)
        return self.grid.cell(self.rows[row], col)

    def scan(self):
        positions = [_positions(rows, cols, self.width) for rows, cols in self.areas]
        for pos in (positions[0] if len(positions) == 1 else merge(*positions)):
            if self.cancel.is_set():
                break
            value = self.cell(pos)
            if value is not None:
                text = ResultTableModel.display_text(value)
                # Exact literals and ASCII folding agree with Qt. Keep Unicode
                # caseless, whole-word and regex matching on the same Qt engine.
                if self.literal and (self.case_sensitive or text.isascii()):
                    count = (text if self.case_sensitive else text.lower()).count(self.literal)
                    for _ in range(count):
                        self.hits.append(pos)
                    continue
                it = self.pattern.globalMatch(text)
                while it.hasNext():
                    if self.cancel.is_set():
                        return self
                    it.next()
                    self.hits.append(pos)
        return self

    def get(self, cell):
        pos = cell[0] * self.width + cell[1]
        if self.active and self.active[0] == pos:
            return self.active[1]
        first = bisect_left(self.hits, pos)
        if first < len(self.hits) and self.hits[first] == pos:
            return list(_matches(self.pattern, ResultTableModel.display_text(self.cell(pos))))

    def activate(self, index):
        pos = self.hits[index]
        cell = divmod(pos, self.width)
        spans = self.get(cell)
        self.active = pos, spans
        return cell, spans[index - bisect_left(self.hits, pos)]

    def replace_all(self, replacement, regex):
        # Group by column to copy each changed grid page only once.
        columns = {}
        for pos, _ in groupby(self.hits):
            row, col = divmod(pos, self.width)
            columns.setdefault(col, array("Q")).append(self.rows[row])
        result = self.grid
        for col, rows in columns.items():
            def values():
                for row in rows:
                    value = self.grid.cell(row, col)
                    if isinstance(value, (dict, list, tuple, bytes)):
                        invalid(tr("data.read_only"))
                    text = str(value)
                    yield substitute(text, _matches(self.pattern, text), replacement, regex)[0]
            result = result.write(rows, [col], [values()])
        return Outcome(result, focus_view=False)


class SheetFindBar(FindBar):
    def __init__(self, tabs, launcher, *, theme):
        super().__init__(launcher, theme=theme, selection_label=tr("find.cells"))
        self.pane = self.table = self.search = None
        self.tabs = tabs
        self._restart = False
        self.resume = None
        self.timer = QTimer(self, singleShot=True, interval=150)
        self.timer.timeout.connect(self._start)
        tabs.currentChanged.connect(self._switch)

    def hideEvent(self, event):
        if self.search and not self.isHidden():
            self._restart = True
            self._clear()
        super().hideEvent(event)

    def showEvent(self, event):
        super().showEvent(event)
        if self._restart:
            self._restart = False
            self.refresh()

    def _switch(self, *_):
        if self.pane is not None:
            self._clear()
            self.table.selectionModel().selectionChanged.disconnect(self._selection_changed)
            self.pane.proxy.changed.disconnect(self._table_changed)
            self.pane.source_model.pendingChanged.disconnect(self._grid_changed)
        self.pane = self.tabs.current_pane()
        if self.pane is None:
            self.table = None
            self.close_find()
            return
        self.table = self.pane.view
        self.table.selectionModel().selectionChanged.connect(self._selection_changed)
        self.pane.proxy.changed.connect(self._table_changed)
        self.pane.source_model.pendingChanged.connect(self._grid_changed)
        self._table_changed()

    def _grid_changed(self):
        # Entering an editor also emits pendingChanged, without changing the data.
        if self.search and self.pane.source_model.grid is not self.search.grid:
            self.refresh()

    def _launch(self):
        if self.isHidden():
            self.open_find()
        else:
            self.close_find()

    def open_find(self, replace=False):
        if self.pane and self.launcher.isEnabled():
            super().open_find(replace)

    def _clear(self):
        self.timer.stop()
        self._signals = None
        if self.search:
            self.search.cancel.set()
            self.search = None
        if self.table is not None:
            delegate = self.table.itemDelegate()
            delegate.matches, delegate.active = {}, None
            self.table.viewport().update()
        self.hits = []
        self.current = 0
        for button in (self.previous, self.next, self.replace_one, self.replace_all):
            button.setEnabled(False)
        self.count.clear()

    def refresh(self):
        self._clear()
        if self.isHidden() or self.pane is None or not self.query.text():
            return
        pattern = self._pattern()
        if not pattern.isValid():
            self.count.setText(tr("find.invalid"))
            return
        literal = self.query.text()
        case = self.query.case.isChecked()
        if self.query.regex.isChecked() or self.query.word.isChecked() or (not case and not literal.isascii()):
            literal = ""
        self.search = _Search(self.pane, pattern, self.selection.isChecked(), literal, case)
        self.search.resume = self.resume
        if self.search.size >= SheetActions.ASYNC_CELLS:
            self.count.setText("…")
            self.timer.start()
        else:
            self._ready(self.search.scan(), None)

    def _start(self):
        worker = ServerAction(self.search.scan)
        self._signals = worker.signals
        worker.signals.completed.connect(self._ready)
        QThreadPool.globalInstance().start(worker)

    @Slot(object, object)
    def _ready(self, search, error):
        if error:
            if self.sender() is not self._signals:
                return
            self.count.setText(tr("find.invalid"))
            return
        if search is not self.search:
            return
        self.hits = search.hits
        if not self.hits:
            self.count.setText(tr("find.none"))
            return
        self.previous.setEnabled(True)
        self.next.setEnabled(True)
        self.replace_all.setEnabled(self.pane.source_model.editable)
        self.table.itemDelegate().matches = search
        if search.resume is not None:
            pos, offset = search.resume
            self.current = bisect_left(self.hits, pos)
            if self.current < len(self.hits) and self.hits[self.current] == pos:
                spans = search.get(divmod(pos, search.width))
                self.current += sum(hit.capturedStart() < offset for hit in spans)
        self.move_match(0)

    def move_match(self, offset):
        if not self.hits:
            return
        self.current = (self.current + offset) % len(self.hits)
        self.count.setText(f"{self.current + 1}/{len(self.hits)}")
        cell, hit = self.search.activate(self.current)
        index = self.pane.proxy.index(*cell)
        self.replace_one.setEnabled(self.pane.source_model.editable and not isinstance(
            self.search.cell(self.hits[self.current]), (dict, list, tuple, bytes)))
        self.table.itemDelegate().active = hit
        self.table.selectionModel().setCurrentIndex(index, QItemSelectionModel.NoUpdate)
        self.table.scrollTo(index)
        self.table.viewport().update()

    def replace(self, replace_all):
        if not self.hits or not self.isEnabled():
            return
        search = self.search
        actions = self.pane.sheet_actions
        replacement = self.replacement.text()
        regex = self.query.regex.isChecked()
        if replace_all:
            actions.run(lambda: search.replace_all(replacement, regex), size=len(self.hits))
        elif self.replace_one.isEnabled():
            pos = self.hits[self.current]
            row, col = divmod(pos, search.width)
            hit = self.table.itemDelegate().active
            value, end = substitute(str(search.cell(pos)), [hit], replacement, regex)
            if value == str(search.cell(pos)):
                self.move_match(1)
                return
            self.resume = pos, end + int(hit.capturedLength() == 0)
            try:
                actions.run(lambda: Outcome(search.grid.fill([search.rows[row]], [col], value), focus_view=False))
            finally:
                self.resume = None
