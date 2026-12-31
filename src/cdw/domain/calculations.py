"""A single typed output per input row. No UI or execution state is persisted."""
from dataclasses import asdict, dataclass
import re

from cdw.domain.column_command import ColumnCommand
from cdw.domain.filtering import FilterOperator, OPERAND_FREE_OPERATORS
from cdw.domain.temporal import DATE_PARTS, TEMPORAL_INFO, TEMPORAL_TYPES, TIME_PARTS
from cdw.i18n import tr


DATE_UNITS = ("days", "weeks", "months", "years", "hours", "minutes", "seconds")
INFO_FIELDS = (*TEMPORAL_INFO, "id", "table", "host", "user")
RUNTIME_MODES = ("command", "python", "info", "env")
CALCULATION_MODES = ("operation", "regex", "sql", "formula", "date", "fixed", "concat",
                     "condition", *RUNTIME_MODES)
AUTO_TYPE = "AUTO"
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

    def __post_init__(self):
        if (self.kind not in ("column", "text", "null") or not _text(self.value)
                or (self.kind == "column" and not self.value.strip())
                or (self.kind == "null" and self.value)):
            raise ValueError(tr("calc.invalid"))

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
            if (value.kind == "null" or (value.kind == "text" and not re.fullmatch(
                    r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?", value.value.strip()))):
                raise ValueError(tr("calc.numeric_operand"))
            object.__setattr__(self, "operand", value)
        elif self.operand is not None:
            raise ValueError(tr("calc.invalid"))


ARITHMETIC = ("+", "-", "*", "/", "%")
REGEX_OPERATORS = ("extract", "replace")
OPERATIONS = {
    "number": (*ARITHMETIC, "abs", "round"),
    "text": ("trim", "upper", "lower", "length", *REGEX_OPERATORS),
    "boolean": ("not",),
    "list": ("length",),
    "date": ("date", *DATE_PARTS),
    "datetime": ("date", *DATE_PARTS, *TIME_PARTS),
    "time": TIME_PARTS,
}
OPERATOR_TYPES = {"is_null"}.union(*OPERATIONS.values()).difference({"date", *REGEX_OPERATORS})


_INTEGER_NAMES = frozenset(("INT", "INT8", "INT16", "INT32", "INT64", "INT128",
                            "TINYINT", "SMALLINT", "INTEGER", "BIGINT", "HUGEINT"))


def is_integer_type(dtype):
    return str(dtype).strip().upper().removeprefix("U") in _INTEGER_NAMES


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
    if is_integer_type(name) or name.startswith(("FLOAT", "DECIMAL", "NUMERIC")) or name in ("DOUBLE", "REAL"):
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


@dataclass(frozen=True)
class Calculation:
    name: str
    dtype: str
    mode: str
    expression: str | tuple[ColumnValue, ...] | Condition | Operation | ColumnCommand
    null_on_error: bool = False
    offset: int = 0
    unit: str = "days"
    regex: RegexRule | None = None
    hidden: bool = False
    position: str = "last"
    after: str = ""
    ordinal: int = 1
    source_kind: str = ""

    def __post_init__(self):
        if not isinstance(self.source_kind, str) or (self.source_kind and (
                self.source_kind not in OPERATIONS or self.mode not in ("operation", "date", "regex"))):
            raise ValueError(tr("calc.invalid"))
        if (self.position not in ("last", "first", "after", "ordinal") or not _text(self.after)
                or (self.position == "after" and not self.after.strip())
                or type(self.ordinal) is not int or not 1 <= self.ordinal <= 2**31 - 1):
            raise ValueError(tr("calc.invalid_position"))
        if (not _text(self.name) or not _text(self.dtype) or not self.name.strip() or not self.dtype.strip()
                or type(self.hidden) is not bool
                or self.mode not in CALCULATION_MODES
                or type(self.null_on_error) is not bool
                or self.unit not in DATE_UNITS or type(self.offset) is not int or abs(self.offset) > 10**8):
            raise ValueError(tr("calc.invalid"))
        if (self.regex is not None) != (self.mode == "regex"):
            raise ValueError(tr("calc.regex_invalid"))
        object.__setattr__(self, "regex", RegexRule.read(self.regex))
        if self.mode == "concat":
            if not isinstance(self.expression, (list, tuple)) or not self.expression:
                raise ValueError(tr("calc.no_parts"))
            parts = tuple(ColumnValue.read(p) for p in self.expression)
            if any(p.kind == "null" for p in parts) or not any(p.value for p in parts):
                raise ValueError(tr("calc.no_parts"))
            object.__setattr__(self, "expression", parts)
        elif self.mode in ("condition", "operation", "command"):
            model = {"condition": Condition, "operation": Operation, "command": ColumnCommand}[self.mode]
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

    @property
    def position_key(self):
        if self.hidden or self.position == "last":
            return None
        if self.position == "after":
            return self.after.casefold()
        return self.ordinal if self.position == "ordinal" else 1

    def insertion_index(self, columns, *, hidden=(), placements=None):
        """Map a visible one-based position to a physical column, keeping ties stable."""
        key = self.position_key
        if key is None:
            return len(columns)
        visible = [i for i, name in enumerate(columns) if name not in hidden]
        if isinstance(key, str):
            anchor = next((i for i in visible if columns[i].casefold() == key), None)
            if anchor is None:
                raise ValueError(tr("calc.missing_anchor").format(name=self.after))
            index = anchor + 1
        else:
            index = visible[key - 1] if key <= len(visible) else len(columns)
        if placements:
            # Later calculations in the same slot follow the earlier ones.
            for i in reversed(visible):
                if i < index:
                    break
                if placements.get(columns[i]) == key:
                    return i + 1
        return index

    def check_types(self, columns):
        if self.mode not in ("operation", "date", "regex"):
            return
        kinds = {name.casefold(): operation_kind(t) for name, t in columns.items()}
        if self.mode == "operation":
            key, op = self.expression.column, self.expression.operator
        else:
            key, op = self.expression, self.regex.mode if self.regex else "date"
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


class CalculationSchema(dict):
    """Typed input names, with helpers available to calculations but not to placement."""

    def __init__(self, types, *, hidden=(), placements=None):
        super().__init__(types)
        self.hidden = frozenset(hidden)
        self.placements = placements or {}

    def index_for(self, spec):
        return spec.insertion_index(tuple(self), hidden=self.hidden, placements=self.placements)

    def bind_calculation(self, step):
        """Bind types and placement only while rendering. Saved steps use their current input."""
        spec = Calculation.read(step["calculation"])
        if spec.mode == "formula":
            step = dict(step, formula_types=dict(self))
        if spec.position_key is None:
            return step
        at = self.index_for(spec)
        return dict(step, column_prefix=tuple(self)[:at] if at < len(self) else None)


def runtime_step(step):
    if step["kind"] != "calculate":
        return False
    spec = Calculation.read(step["calculation"])
    return spec.mode in RUNTIME_MODES or spec.interpret
