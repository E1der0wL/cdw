"""Validate spreadsheet input before it can enter an undoable grid."""
from datetime import date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from math import isfinite
import re
from uuid import UUID

from cdw.domain.contracts import CdwError, ErrorCode
from cdw.i18n import tr


_BITS = {"TINYINT": 8, "SMALLINT": 16, "INTEGER": 32, "BIGINT": 64, "HUGEINT": 128}
_LIMITS = {name: (-(1 << (bits - 1)), 1 << (bits - 1)) for name, bits in _BITS.items()}
_LIMITS.update({"U" + name: (0, 1 << bits) for name, bits in _BITS.items()})
_BOOLEAN = {"true": True, "false": False, "1": True, "0": False}
_NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[Ee][+-]?[0-9]+)?")


def _convert(dtype, value):
    raw = str(value).strip()
    if dtype in _LIMITS:
        lo, hi = _LIMITS[dtype]
        if re.fullmatch(r"[+-]?[0-9]+", raw):
            number = int(raw)
        elif _NUMBER.fullmatch(raw):
            number = Decimal(raw)
            if number != number.to_integral_value():
                raise ValueError
        else:
            raise ValueError
        if lo <= number < hi:
            return int(number)
    elif dtype in ("DOUBLE", "FLOAT") and _NUMBER.fullmatch(raw):
        number = float(raw)
        if isfinite(number) and (dtype == "DOUBLE" or abs(number) <= 3.4028234663852886e38):
            return number
    elif dtype.startswith("DECIMAL(") and _NUMBER.fullmatch(raw):
        width, scale = map(int, dtype[8:-1].split(","))
        number = Decimal(raw)
        if not number:
            return Decimal(0)
        digits = number.as_tuple()
        excess = -digits.exponent - scale
        if number.adjusted() < width - scale and (excess <= 0 or not any(digits.digits[-excess:])):
            return number
    elif dtype == "BOOLEAN":
        return _BOOLEAN[raw.lower()]
    elif dtype == "UUID":
        return UUID(raw)
    elif dtype == "DATE" and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", raw):
        return date.fromisoformat(raw)
    elif dtype == "TIME" or dtype.startswith("TIMESTAMP"):
        stamp = dtype != "TIME"
        prefix = r"[0-9]{4}-[0-9]{2}-[0-9]{2}[ T]" if stamp else ""
        if not re.fullmatch(prefix + r"[0-9]{2}:[0-9]{2}(?::[0-9]{2}(?:\.[0-9]+)?)?(?:Z|[+-][0-9]{2}:[0-9]{2})?", raw):
            raise ValueError
        parsed = datetime.fromisoformat(raw) if stamp else time.fromisoformat(raw)
        if parsed.tzinfo and dtype != "TIMESTAMP WITH TIME ZONE":
            raise ValueError
        precision = {"TIMESTAMP_S": 0, "TIMESTAMP_MS": 3, "TIMESTAMP_NS": 9}.get(dtype, 6)
        fraction = re.search(r"\.([0-9]+)", raw)
        if fraction and len(fraction[1].rstrip("0")) > precision:
            raise ValueError
        return raw if dtype == "TIMESTAMP_NS" else parsed
    elif dtype == "BLOB" and isinstance(value, bytes):
        return value
    elif dtype == "INTERVAL":
        if isinstance(value, timedelta):
            return value
        if re.fullmatch(r"[+-]?[0-9]{1,8} (?:days?|hours?|minutes?|seconds?)", raw, re.I):
            amount, unit = raw.lower().split()
            return timedelta(**{unit.rstrip("s") + "s": int(amount)})
    raise ValueError


def cell_value(field, row, value):
    if value is None:
        return None
    if field.dtype == "VARCHAR":
        return str(value)
    if value == "":
        return None
    try:
        return _convert(field.dtype, value)
    except (ValueError, OverflowError, InvalidOperation, KeyError) as exc:
        detail = tr("sheet.bad_type").format(row=row + 1, column=field.name, dtype=field.dtype)
        raise CdwError(ErrorCode.INVALID_QUERY, detail) from exc
