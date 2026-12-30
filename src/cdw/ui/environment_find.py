"""Find and replace in environment names and values."""
from cdw.i18n import tr
from cdw.ui.find_bar import FindBar, substitute


class EnvironmentFindBar(FindBar):
    def __init__(self, table, launcher, *, theme):
        super().__init__(launcher, theme=theme, selection_label=tr("find.selection"))
        self.table = table
        self.spans = {}
        self.table.itemSelectionChanged.connect(self._selection_changed)
        self.table.history.indexChanged.connect(self._table_changed)

    def refresh(self):
        self.hits = []
        self.spans = {}
        self.current = 0
        message = ""
        if not self.isHidden() and self.query.text():
            pattern = self._pattern()
            if pattern.isValid():
                self._collect(pattern)
                message = tr("find.none")
            else:
                message = tr("find.invalid")
        for button in (self.previous, self.next, self.replace_one, self.replace_all):
            button.setEnabled(bool(self.hits))
        if not self.hits:
            self.count.setText(message)
        self.move_match(0)

    def _collect(self, pattern):
        selected = self.table.selectionModel() if self.selection.isChecked() else None
        for row in range(self.table.rowCount()):
            for column in range(self.table.columnCount()):
                if selected and not selected.isSelected(self.table.model().index(row, column)):
                    continue
                matches = pattern.globalMatch(self.table.item(row, column).text())
                while matches.hasNext():
                    hit = matches.next()
                    self.hits.append((row, column, hit))
                    self.spans.setdefault((row, column), []).append(hit)

    def move_match(self, offset):
        if not self.hits:
            self.table.show_matches({})
            return
        self.current = (self.current + offset) % len(self.hits)
        self.count.setText(f"{self.current + 1}/{len(self.hits)}")
        self.table.show_matches(self.spans, self.hits[self.current])

    def replace(self, replace_all):
        if not self.hits:
            return
        row, column, active = self.hits[self.current]
        spans = self.spans if replace_all else {(row, column): [active]}
        changes = {}
        for cell, matches in spans.items():
            changes[cell], resume = substitute(self.table.item(*cell).text(), matches,
                                               self.replacement.text(), self.query.regex.isChecked())
        self.table.replace_cells(changes)
        if not replace_all and self.hits:
            resume += int(active.capturedLength() == 0)
            self.current = next((i for i, (r, c, hit) in enumerate(self.hits)
                                 if (r, c, hit.capturedStart()) >= (row, column, resume)), 0)
            self.move_match(0)
