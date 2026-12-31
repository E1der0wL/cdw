"""Shared presentation formatting, independent of a particular page."""
from datetime import datetime

from cdw.domain.temporal import TEMPORAL
from cdw.i18n import tr

_TEMPORAL_TEXT = {
    "datetime": (tr("units.datetime"), "YYYY-MM-DD HH:MM:SS"),
    "date": (tr("units.date"), "YYYY-MM-DD"),
    "time": (tr("units.time"), "HH:MM:SS"),
}
TEMPORAL_LABELS = {kind: _TEMPORAL_TEXT[kind][0] for kind in TEMPORAL}
TEMPORAL_HINTS = {kind: _TEMPORAL_TEXT[kind][1] for kind in TEMPORAL}


TIME_FORMAT = "%m-%d %H:%M:%S"
EMPTY_VALUE = "—"


def format_time(value: str | None) -> str:
    return datetime.fromisoformat(value).astimezone().strftime(TIME_FORMAT) if value else EMPTY_VALUE
