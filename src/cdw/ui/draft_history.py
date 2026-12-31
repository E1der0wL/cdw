"""Bounded history for immutable editor snapshots."""
from collections import deque


class DraftHistory:
    def __init__(self, state, limit=100):
        self.initial = self.current = state
        self._undo = deque(maxlen=limit)
        self._redo = deque(maxlen=limit)

    @property
    def dirty(self):
        return self.current != self.initial

    @property
    def can_undo(self):
        return bool(self._undo)

    @property
    def can_redo(self):
        return bool(self._redo)

    def record(self, state):
        if state == self.current:
            return False
        self._undo.append(self.current)
        self.current = state
        self._redo.clear()
        return True

    def move(self, redo):
        source, target = (self._redo, self._undo) if redo else (self._undo, self._redo)
        if not source:
            return False
        target.append(self.current)
        self.current = source.pop()
        return True
