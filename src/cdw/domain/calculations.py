"""A single typed output per input row. No UI or execution state is persisted."""
from dataclasses import asdict, dataclass
import re

from cdw.domain.filtering import FilterOperator, OPERAND_FREE_OPERATORS
from cdw.i18n import tr


DATE_UNITS = ("days", "weeks", "months", "years", "hours", "minutes", "seconds")
INFO_FIELDS = ("time", "date", "id", "table", "host", "user")
RUNTIME_MODES = ("python", "info", "env")
AUTO_TYPE = "AUTO"
TEMPORAL_TYPES = {"DATE": "date", "TIME": "time", "TIMESTAMP": "datetime"}
CONDITION_OPERATORS = (
    FilterOperator.EQUAL, FilterOperator.NOT_EQUAL, FilterOperator.GREATER, FilterOperator.GREATER_EQUAL,
    FilterOperator.LESS, FilterOperator.LESS_EQUAL, FilterOperator.CONTAINS, FilterOperator.STARTS_WITH,
    FilterOperator.ENDS_WITH, FilterOperator.IS_EMPTY, FilterOperator.IS_NULL, FilterOperator.NOT_NULL,
)


def _text(value):
    return isinstance(value, str) and "\0" not in value and len(value) <= 16384


@dataclass(frozen=True)
class RegexRule:
    pattern: str
    mode: str = "extract"
    group: int = 0
    replacement: str = ""

    def __post_init__(self):
        if (not _text(self.pattern) or not self.pattern or not _text(self.replacement)
                or self.mode not in ("extract", "replace")
                or type(self.group) is not int or not 0 <= self.group <= 9):
            raise ValueError(tr("calc.regex_invalid"))

    @classmethod
    def read(cls, item):
        if item is None or isinstance(item, cls):
            return item
        try:
            return cls(**item)
        except TypeError as exc:
            raise ValueError(tr("calc.regex_invalid")) from exc


@dataclass(frozen=True)
class ColumnValue:
    """Column references and literal text stay distinct even when their contents match."""
    kind: str
    value: str = ""
    regex: RegexRule | None = None

    def __post_init__(self):
        if (self.kind not in ("column", "text", "null") or not _text(self.value)
                or (self.kind == "column" and not self.value.strip())
                or (self.kind == "null" and self.value) or (self.regex is not None and self.kind != "column")):
            raise ValueError(tr("calc.invalid"))
        object.__setattr__(self, "regex", RegexRule.read(self.regex))

    @classmethod
    def read(cls, item):
        if isinstance(item, cls):
            return item
        try:
            return cls(**item)
        except TypeError as exc:
            raise ValueError(tr("calc.invalid")) from exc


@dataclass(frozen=True)
class Operation:
    column: str
    operator: str
    operand: ColumnValue | None = None

    def __post_init__(self):
        if (not _text(self.column) or not self.column.strip() or not _text(self.operator)
                or self.operator not in OPERATOR_TYPES):
            raise ValueError(tr("calc.invalid"))
        if self.operator in ARITHMETIC:
            value = ColumnValue.read(self.operand)
            if (value.kind == "null" or value.regex or (value.kind == "text" and not re.fullmatch(
                    r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?", value.value.strip()))):
                raise ValueError(tr("calc.numeric_operand"))
            object.__setattr__(self, "operand", value)
        elif self.operand is not None:
            raise ValueError(tr("calc.invalid"))


ARITHMETIC = ("+", "-", "*", "/", "%")
OPERATIONS = {
    "number": (*ARITHMETIC, "abs", "round"),
    "text": ("trim", "upper", "lower", "length"),
    "boolean": ("not",),
    "list": ("length",),
    "date": ("date", "year", "month", "day"),
    "datetime": ("date", "year", "month", "day", "hour", "minute", "second"),
    "time": ("hour", "minute", "second"),
}
OPERATOR_TYPES = {op for options in OPERATIONS.values() for op in options if op != "date"} | {"is_null"}


def operation_kind(dtype):
    # Column types come from Polars previews, Arrow helpers or DuckDB relations.
    name = str(dtype).upper().strip()
    if name.endswith("[]") or name.startswith(("LIST", "ARRAY", "LARGE_LIST", "FIXED_SIZE_LIST")):
        return "list"
    if name.startswith(("TIMESTAMP", "DATETIME")):
        return "datetime"
    if name == "DATE" or name.startswith(("DATE32", "DATE64")):
        return "date"
    if name.startswith("TIME"):
        return "time"
    if name.startswith(("FLOAT", "DECIMAL", "NUMERIC")) or name.removeprefix("U") in (
            "INT", "INT8", "INT16", "INT32", "INT64", "INT128",
            "TINYINT", "SMALLINT", "INTEGER", "BIGINT", "HUGEINT", "DOUBLE", "REAL"):
        return "number"
    if name in ("BOOLEAN", "BOOL"):
        return "boolean"
    if name in ("STRING", "LARGE_STRING", "TEXT", "VARCHAR", "CHAR", "UTF8"):
        return "text"
    return "other" if name and name != AUTO_TYPE else ""


@dataclass(frozen=True)
class Condition:
    column: str
    operator: str
    operand: ColumnValue | None
    when_true: ColumnValue
    when_false: ColumnValue

    def __post_init__(self):
        if not _text(self.column) or not self.column.strip() or self.operator not in CONDITION_OPERATORS:
            raise ValueError(tr("calc.invalid"))
        if self.operator in OPERAND_FREE_OPERATORS:
            if self.operand is not None:
                raise ValueError(tr("calc.invalid"))
        else:
            operand = ColumnValue.read(self.operand)
            if operand.kind == "null":
                raise ValueError(tr("calc.invalid"))
            object.__setattr__(self, "operand", operand)
        for key in ("when_true", "when_false"):
            object.__setattr__(self, key, ColumnValue.read(getattr(self, key)))
        if any(v and v.regex for v in (self.operand, self.when_true, self.when_false)):
            raise ValueError(tr("calc.invalid"))


@dataclass(frozen=True)
class Calculation:
    name: str
    dtype: str
    mode: str
    expression: str | tuple[ColumnValue, ...] | Condition | Operation
    null_on_error: bool = False
    offset: int = 0
    unit: str = "days"
    regex: RegexRule | None = None
    hidden: bool = False

    def __post_init__(self):
        if (not _text(self.name) or not _text(self.dtype) or not self.name.strip() or not self.dtype.strip()
                or type(self.hidden) is not bool
                or self.mode not in ("operation", "sql", "formula", "date", "fixed", "concat", "condition", *RUNTIME_MODES)
                or type(self.null_on_error) is not bool
                or self.unit not in DATE_UNITS or type(self.offset) is not int or abs(self.offset) > 10**8):
            raise ValueError(tr("calc.invalid"))
        if self.regex is not None and self.mode != "concat":
            raise ValueError(tr("calc.invalid"))
        if self.mode == "concat":
            object.__setattr__(self, "regex", RegexRule.read(self.regex))
            if not isinstance(self.expression, (list, tuple)) or not self.expression:
                raise ValueError(tr("calc.no_parts"))
            parts = tuple(ColumnValue.read(p) for p in self.expression)
            if any(p.kind == "null" for p in parts) or not any(p.value for p in parts):
                raise ValueError(tr("calc.no_parts"))
            object.__setattr__(self, "expression", parts)
        elif self.mode in ("condition", "operation"):
            model = Condition if self.mode == "condition" else Operation
            if not isinstance(self.expression, model):
                try:
                    object.__setattr__(self, "expression", model(**self.expression))
                except TypeError as exc:
                    raise ValueError(tr("calc.invalid")) from exc
        elif (not _text(self.expression) or (self.mode != "fixed" and not self.expression.strip())
                or (self.mode == "info" and self.expression not in INFO_FIELDS)
                or (self.mode == "env" and not re.fullmatch(r"[^=\s]+", self.expression))):
            raise ValueError(tr("calc.invalid"))
        object.__setattr__(self, "name", self.name.strip())
        object.__setattr__(self, "dtype", self.dtype.upper().strip())

    def to_dict(self):
        data = asdict(self)
        if self.mode == "concat":
            data["expression"] = list(data["expression"])
        return data

    def check_types(self, columns):
        if self.mode not in ("operation", "date"):
            return
        kinds = {name.casefold(): operation_kind(t) for name, t in columns.items()}
        key = self.expression if self.mode == "date" else self.expression.column
        op = "date" if self.mode == "date" else self.expression.operator
        kind = kinds.get(key.casefold())
        if kind and op != "is_null" and op not in OPERATIONS.get(kind, ()):
            raise ValueError(tr("calc.unsupported").format(name=key))
        if op in ARITHMETIC:
            rhs = self.expression.operand
            if rhs.kind == "column" and kinds.get(rhs.value.casefold(), "") not in ("number", ""):
                raise ValueError(tr("calc.numeric_operand"))

    def check_name(self, columns):
        if self.name.casefold() in {name.casefold() for name in columns}:
            raise ValueError(tr("calc.duplicate").format(name=self.name))

    @property
    def interpret(self):
        return self.dtype == AUTO_TYPE or (self.dtype in TEMPORAL_TYPES and self.mode != "date")

    @classmethod
    def read(cls, item):
        if isinstance(item, cls):
            return item
        try:
            return cls(**item)
        except TypeError as exc:
            raise ValueError(tr("calc.invalid")) from exc


def runtime_step(step):
    if step["kind"] != "calculate":
        return False
    spec = Calculation.read(step["calculation"])
    return spec.mode in RUNTIME_MODES or spec.interpret
