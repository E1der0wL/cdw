"""Interpret captured output. This component cannot start a process or write a table."""

import time

from cdw.application.ports import PreviewReaderPort
from cdw.domain.contracts import CdwError, CollectionPreview, Preset


class PreviewReader:
    def __init__(self, parser: PreviewReaderPort, limit: int):
        self._parser = parser
        self._limit = limit

    def reinterpret(self, preset: Preset, previous: CollectionPreview) -> CollectionPreview:
        if previous.return_code:
            return previous
        started = time.monotonic()
        rules = self._parser.load_rules(preset)
        return self.render(preset, previous.stdout, previous.stdout, previous.stderr, rules, started)

    def render(self, preset, raw, stdout, stderr, rules, started):
        hidden = {}
        try:
            frame, units = self._parser.parse_with_units(raw, preset, rules, hidden_types=hidden)
        except CdwError as error:
            return CollectionPreview(stdout, stderr, (), (), (), 0, time.monotonic() - started,
                                     f"{error}\n{error.details}".strip())
        return CollectionPreview(stdout, stderr, tuple(frame.columns), tuple(str(dtype) for dtype in frame.dtypes),
                                 tuple(frame.head(self._limit).iter_rows()), frame.height,
                                 time.monotonic() - started, units=units,
                                 hidden_types=tuple(hidden.items()),
                                 categories=tuple(rules.typical.items()) if rules else ())
