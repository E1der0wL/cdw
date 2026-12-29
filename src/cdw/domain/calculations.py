"""A single typed output per input row. No UI or execution state is persisted."""
from dataclasses import dataclass
import re

from cdw.i18n import tr


DATE_UNITS = ("days", "weeks", "months", "years", "hours", "minutes", "seconds")
INFO_FIELDS = ("time", "date", "id", "table", "host", "user")
RUNTIME_MODES = ("python", "info", "env")


@dataclass(frozen=True)
class Calculation:
    name: str
    dtype: str
    mode: str
    expression: str
    null_on_error: bool = False
    offset: int = 0
    unit: str = "days"

    def __post_init__(self):
        if (not all(isinstance(s, str) and "\0" not in s for s in (self.name, self.dtype, self.expression))
                or not self.name.strip() or not self.dtype.strip() or len(self.expression) > 16384
                or self.mode not in ("sql", "formula", "date", "fixed", *RUNTIME_MODES)
                or type(self.null_on_error) is not bool
                or self.unit not in DATE_UNITS or type(self.offset) is not int or abs(self.offset) > 10**8
                or (self.mode != "fixed" and not self.expression.strip())
                or (self.mode == "info" and self.expression not in INFO_FIELDS)
                or (self.mode == "env" and not re.fullmatch(r"[^=\s]+", self.expression))):
            raise ValueError(tr("calc.invalid"))
        object.__setattr__(self, "name", self.name.strip())
        object.__setattr__(self, "dtype", self.dtype.upper().strip())

    def check_name(self, columns):
        if self.name.casefold() in {name.casefold() for name in columns}:
            raise ValueError(tr("calc.duplicate").format(name=self.name))

    @classmethod
    def read(cls, item):
        if isinstance(item, cls):
            return item
        try:
            return cls(**item)
        except TypeError as exc:
            raise ValueError(tr("calc.invalid")) from exc


def runtime_step(step):
    return step["kind"] == "calculate" and Calculation.read(step["calculation"]).mode in RUNTIME_MODES
