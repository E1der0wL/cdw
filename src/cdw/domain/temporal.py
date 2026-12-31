"""Parse complete calendar values without filling in today's date."""

from dataclasses import dataclass
from datetime import date, datetime, time, timezone
from functools import lru_cache
import re
from threading import local

from dateutil import parser as date_parser


@dataclass(frozen=True)
class TemporalType:
    kind: str
    sql: str
    python: type
    info_key: str

    def project(self, stamp: datetime):
        if self.python is date:
            return stamp.date()
        if self.python is time:
            return stamp.time()
        return stamp


# The order is shared by type selectors. Execution fields have their own stored keys.
TEMPORAL_FIELDS = (
    TemporalType("datetime", "TIMESTAMP", datetime, "time"),
    TemporalType("date", "DATE", date, "date"),
    TemporalType("time", "TIME", time, "clock"),
)
TEMPORAL = {field.kind: field.python for field in TEMPORAL_FIELDS}
TEMPORAL_TYPES = {field.sql: field for field in TEMPORAL_FIELDS}
TEMPORAL_INFO = {field.info_key: field for field in TEMPORAL_FIELDS}
DATE_PARTS = ("year", "month", "day")
TIME_PARTS = ("hour", "minute", "second")

MAX_TEMPORAL_LENGTH = 256


_ISO = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}(?:[ Tt][0-9]{2}:[0-9]{2}(?::[0-9]{2}(?:[.,][0-9]+)?)?"
    r"(?:[Zz]|[+-][0-9]{2}(?::?[0-9]{2})?)?)?"
)
_CLOCK = re.compile(r"(?i)\d{1,2}:\d{2}(?::\d{2}(?:\.\d{1,6})?)?(?:\s*[ap]\.?m\.?)?")
_YEAR = re.compile(r"(?<!\d)\d{4}(?!\d)")
# bjobs appends a finish estimate code to a complete timestamp.
_LSF_FINISH = re.compile(
    r"((?:[A-Za-z]{3}\s+)?[A-Za-z]{3}\s+\d{1,2}\s+\d{1,2}:\d{2}:\d{2}\s+\d{4})\s+[ELX]"
)
_MERIDIEM = re.compile(r"(?i)\d\s*[ap]\.?m\.?\b")
_CHINESE_CLOCK = re.compile(r"(\d{1,2})\s*[时時点點]\s*(\d{1,2})\s*分(?:\s*(\d{1,2})\s*秒)?")
_DEFAULT = datetime(2000, 1, 1)
_LOCAL = local()


def _clock_text(match):
    # The Chinese date grammar recognizes a colon clock after the calendar.
    hour, minute, second = match.groups(default="0")
    return f"{hour}:{minute.zfill(2)}:{second.zfill(2)}"


def _localized(text):
    # Load language data only for a fallback. Keep mutable parser state per worker.
    if not hasattr(_LOCAL, "parser"):
        from dateparser import DateDataParser

        _LOCAL.parser = DateDataParser(settings={
            "PARSERS": ["absolute-time"],
            "STRICT_PARSING": True,
            "RETURN_TIME_AS_PERIOD": True,
        })
    result = _LOCAL.parser.get_date_data(_CHINESE_CLOCK.sub(_clock_text, text))
    if result.date_obj is None:
        return None
    return result.date_obj if result.period == "time" else result.date_obj.date()


def _offset(name, seconds):
    # Hand named zones that dateutil cannot resolve to the multilingual parser.
    if name and seconds is None:
        raise ValueError(name)
    return seconds


def _general(text):
    try:
        value = date_parser.parse(text, yearfirst=True, default=_DEFAULT, tzinfos=_offset)
        # dateutil substitutes missing components from the default. Only retry
        # when a calendar component coincides with a possible default.
        if value.day == 1 or value.month == 1 or value.year == _DEFAULT.year:
            other = date_parser.parse(text, yearfirst=True, default=datetime(2004, 2, 2), tzinfos=_offset)
            if value.date() != other.date():
                return None
        if value.time() != time.min or ":" in text or _MERIDIEM.search(text):
            return value
        return value.date()
    except (ValueError, OverflowError):
        return _localized(text)


@lru_cache(maxsize=16384)
def parse_temporal(text: str) -> date | time | None:
    """Cache successes and misses across previews, columns and collections."""
    try:
        if _ISO.fullmatch(text):
            if text[11:13] == "24":
                return None
            value = date_parser.isoparse(text)
            if len(text) == 10:
                return value.date()
        elif _CLOCK.fullmatch(text):
            return date_parser.parse(text, default=_DEFAULT).time()
        else:
            # Require a year and at least one separate number (the day).
            # Do not restrict the month name, script, punctuation or order.
            year = _YEAR.search(text)
            if year is None or not any(c.isdecimal() for c in text[:year.start()] + text[year.end():]):
                return None
            if text.endswith(("L", "E", "X")) and (finish := _LSF_FINISH.fullmatch(text)):
                text = finish[1]
            value = _general(text)
        if isinstance(value, datetime) and value.tzinfo is not None:
            return value.astimezone(timezone.utc)
        return value
    except (ValueError, OverflowError):
        return None
