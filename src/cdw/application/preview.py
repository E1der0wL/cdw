"""Interpret captured output without rerunning its source or writing a table."""

import time

from cdw.application.ports import PreviewReaderPort
from cdw.domain.contracts import CdwError, CollectionPreview, Preset


class PreviewReader:
    def __init__(self, parser: PreviewReaderPort, limit: int):
        self._parser = parser
        self._limit = limit

    def reinterpret(self, preset: Preset, previous: CollectionPreview, cancel=None) -> CollectionPreview:
        if previous.return_code:
            return previous
        started = time.monotonic()
        rules = self._parser.load_rules(preset)
        return self.render(preset, previous.stdout, previous.stdout, previous.stderr, rules, started, cancel)

    def render(self, preset, raw, stdout, stderr, rules, started, cancel=None):
        hidden = {}
        try:
            options = {"cancel": cancel} if any(s.mode == "command" for s in preset.parsing.calculations) else {}
            frame, units = self._parser.parse_with_units(raw, preset, rules, hidden_types=hidden, **options)
        except CdwError as error:
            if cancel and cancel.is_set():
                raise
            return CollectionPreview(stdout, stderr, (), (), (), 0, time.monotonic() - started,
                                     f"{error}\n{error.details}".strip())
        return CollectionPreview(stdout, stderr, tuple(frame.columns), tuple(str(dtype) for dtype in frame.dtypes),
                                 tuple(frame.head(self._limit).iter_rows()), frame.height,
                                 time.monotonic() - started, units=units,
                                 hidden_types=tuple(hidden.items()),
                                 categories=tuple(rules.typical.items()) if rules else ())
