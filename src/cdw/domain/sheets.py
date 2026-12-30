"""Persistent spreadsheet edits. Stable row IDs are independent of visible order."""
from __future__ import annotations

import csv
from bisect import bisect_right
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from io import StringIO
from itertools import chain, repeat

from cdw.domain.cell_types import cell_value
from cdw.domain.contracts import CdwError, ErrorCode, QueryResult
from cdw.domain.filtering import ColumnKind
from cdw.domain.schema import Column
from cdw.i18n import tr

PAGE = 512
UNCHANGED = object()


class DenseBlock:
    """Avoid a dictionary key and hash-table slot for every pasted cell."""
    __slots__ = ("values", "count")

    def __init__(self, edits):
        self.count = len(edits)
        values = [UNCHANGED] * PAGE
        for i, value in edits.items():
            values[i] = value
        self.values = tuple(values)

    def get(self, offset, default=None):
        value = self.values[offset]
        return default if value is UNCHANGED else value

    def __len__(self):
        return self.count

    def __contains__(self, offset):
        return self.values[offset] is not UNCHANGED

    def items(self):
        return ((i, v) for i, v in enumerate(self.values) if v is not UNCHANGED)

    def copy(self):
        return dict(self.items())


class RowOrder:
    """Share contiguous runs across history, even for middle-of-table inserts."""
    __slots__ = ("parts", "ends")

    def __init__(self, parts):
        from itertools import accumulate
        self.parts = tuple(p for p in parts if p)
        self.ends = tuple(accumulate(map(len, self.parts)))

    def __len__(self):
        return self.ends[-1] if self.ends else 0

    def __iter__(self):
        return chain.from_iterable(self.parts)

    def spans(self, start, stop):
        for i in range(bisect_right(self.ends, start), len(self.parts)):
            offset = self.ends[i-1] if i else 0
            if offset >= stop:
                break
            part = self.parts[i]
            yield part[max(0, start-offset):stop-offset]

    def __getitem__(self, index):
        if isinstance(index, slice):
            start, stop, step = index.indices(len(self))
            if step != 1:
                return tuple(self[i] for i in range(start, stop, step))
            return tuple(chain.from_iterable(self.spans(start, stop)))
        if index < 0:
            index += len(self)
        if not 0 <= index < len(self):
            raise IndexError(index)
        i = bisect_right(self.ends, index)
        return self.parts[i][index - (self.ends[i-1] if i else 0)]

    def splice(self, start, stop, inserted=()):
        return RowOrder((*self.spans(0, start), inserted, *self.spans(stop, len(self))))


def invalid(message=tr("sheet.invalid")):
    raise CdwError(ErrorCode.INVALID_QUERY, message)


def blank():
    return QueryResult(("A",), ("VARCHAR",), ((None,),), False, 0, (ColumnKind.TEXT,))


@dataclass(frozen=True, slots=True)
class Field:
    name: str
    dtype: str = "VARCHAR"
    kind: ColumnKind = ColumnKind.TEXT
    source: int | None = None
    pages: dict = field(default_factory=dict)
    position_key: int | str | None = None

    def edits(self):
        for page, values in self.pages.items():
            for offset, value in values.items():
                yield page * PAGE + offset, value


def text(value):
    return None if value is None else str(value)


@dataclass(frozen=True, slots=True, eq=False)
class Grid:
    base: QueryResult
    fields: tuple[Field, ...]
    order: range | tuple[int, ...] | RowOrder
    next_id: int
    structural: bool = False
    helpers: tuple[Field, ...] = ()

    @property
    def calculation_fields(self):
        return self.fields + self.helpers

    def hide_last(self):
        return replace(self, fields=self.fields[:-1], helpers=(*self.helpers, self.fields[-1]))

    def reveal(self, name):
        field = next(f for f in self.helpers if f.name == name)
        return replace(self, fields=(*self.fields, field), helpers=tuple(f for f in self.helpers if f is not field))

    @classmethod
    def start(cls, result):
        if isinstance(result.rows, cls):
            return result.rows
        fields = tuple(Field(name, result.types[i], result.kinds[i], i) for i, name in enumerate(result.columns))
        return cls(result, fields, range(len(result.rows)), len(result.rows))

    @property
    def dirty(self):
        return self.structural or any(f.pages for f in self.fields)

    def result(self):
        return replace(self.base, columns=tuple(f.name for f in self.fields),
                       types=tuple(f.dtype for f in self.fields), kinds=tuple(f.kind for f in self.fields), rows=self)

    def __len__(self):
        return len(self.order)

    def __getitem__(self, row):
        if isinstance(row, slice):
            return tuple(self[i] for i in range(*row.indices(len(self))))
        key = self.order[row]
        original = self.base.rows[key] if key < len(self.base.rows) else None
        page, offset = divmod(key, PAGE)
        return tuple(f.pages.get(page, {}).get(offset, original[f.source] if original and f.source is not None else None)
                     for f in self.fields)

    def cell(self, row, col):
        key = self.order[row]
        f = self.fields[col]
        block = f.pages.get(key // PAGE)
        if block and key % PAGE in block:
            return block.get(key % PAGE)
        if f.source is not None and key < len(self.base.rows):
            return self.base.cell(key, f.source)
        return None

    def changed(self, row, col):
        key = self.order[row]
        return key % PAGE in self.fields[col].pages.get(key // PAGE, ())

    def write(self, rows, cols, values, *, typed=False):
        """Copy only touched pages. Values may be a generator over the old grid."""
        fields = list(self.fields)
        any_change = False
        for col, data in zip(cols, values, strict=True):
            f = fields[col]
            pages = f.pages.copy()
            touched = set()
            for row, value in zip(rows, data, strict=True):
                key = self.order[row]
                page, offset = divmod(key, PAGE)
                old = self.base.cell(key, f.source) if f.source is not None and key < len(self.base.rows) else None
                current = pages[page].get(offset, old) if page in pages else old
                if not typed:
                    value = cell_value(f, row, value)
                if (typed and current == value) or text(current) == text(value):
                    continue
                if isinstance(old, (dict, list, tuple, bytes)) and not (typed and (f.dtype == "BLOB" or f.dtype.endswith("[]"))):
                    invalid(tr("data.read_only"))
                if page not in touched:
                    pages[page] = pages.get(page, {}).copy()
                    touched.add(page)
                if text(old) == text(value):
                    pages[page].pop(offset, None)
                else:
                    pages[page][offset] = value
            if touched:
                any_change = True
                for page in touched:
                    if not pages[page]:
                        del pages[page]
                    elif len(pages[page]) > PAGE // 4:
                        pages[page] = DenseBlock(pages[page])
                fields[col] = replace(f, pages=pages)
        return replace(self, fields=tuple(fields)) if any_change else self

    def fill(self, rows, cols, value):
        return self.write(rows, cols, (repeat(value, len(rows)) for _ in cols))

    def _splice(self, start, stop, inserted=()):
        order = self.order if isinstance(self.order, RowOrder) else RowOrder((self.order,))
        return order.splice(start, stop, inserted)

    def insert(self, at, count=1, duplicate=()):
        end = self.next_id + count
        if at == len(self) and isinstance(self.order, range) and self.next_id == at:
            order = range(end)
        else:
            order = self._splice(at, at, range(self.next_id, end))
        grid = replace(self, order=order, next_id=end, structural=True)
        if duplicate:
            source = replace(self, fields=self.calculation_fields)
            cols = range(len(source.fields))
            expanded = replace(grid, fields=source.fields)
            updated = expanded.write(range(at, at + count), cols, ((source.cell(r, c) for r in duplicate) for c in cols))
            grid = replace(grid, fields=updated.fields[:len(self.fields)], helpers=updated.fields[len(self.fields):])
        return grid

    def delete(self, rows):
        if isinstance(rows, range) and rows.step == 1 and rows:
            return replace(self, order=self._splice(rows.start, rows.stop), structural=True)
        removed = set(rows)
        if not removed:
            return self
        first = min(removed)
        if max(removed) - first + 1 == len(removed):
            return replace(self, order=self._splice(first, first + len(removed)), structural=True)
        return replace(self, order=tuple(k for i, k in enumerate(self.order) if i not in removed), structural=True)

    def deduplicate(self, rows, cols):
        seen = set()
        duplicates = []
        for r in rows:
            key = tuple(text(self.cell(r, c)) for c in cols)
            if key in seen:
                duplicates.append(r)
            else:
                seen.add(key)
        return self.delete(duplicates)

    def columns(self, fields):
        names = {f.name.casefold() for f in fields if f.name.strip() and "\0" not in f.name}
        if not fields or len(names) != len(fields) or any(f.name.casefold() in names for f in self.helpers):
            invalid(tr("schema.invalid_columns"))
        return replace(self, fields=tuple(fields), structural=True)

    def add(self, at, name, dtype="VARCHAR", kind=ColumnKind.TEXT):
        Column(name, dtype)
        return self.columns((*self.fields[:at], Field(name, dtype, kind), *self.fields[at:]))

    def rename(self, col, name):
        fields = list(self.fields)
        fields[col] = replace(fields[col], name=name)
        return self.columns(fields)

    def move(self, col, to):
        fields = list(self.fields)
        fields.insert(to, fields.pop(col))
        return self.columns(fields)

    def drop(self, cols):
        return self.columns(tuple(f for i, f in enumerate(self.fields) if i not in cols))

    def paste(self, data, rows, cols, headers=False, *, mapped=False):
        if not data:
            return self
        width = len(data[0])
        if not width or any(len(line) != width for line in data):
            invalid()
        grid = self
        left = cols[0] if cols else 0
        top = rows[0] if rows else 0
        if headers:
            names, data = data[0], data[1:]
            fields = list(self.fields)
            fields[left:left + width] = [replace(fields[left+i], name=name) if left+i < len(fields)
                                         else Field(name) for i, name in enumerate(names)]
            grid = self.columns(fields)
            if not data:
                return grid
        if len(rows) <= 1 and len(cols) <= 1:
            if not mapped:
                rows = range(top, top + len(data))
            cols = range(left, left + width)
        elif mapped and len(cols) == 1 and width > 1:
            cols = range(left, left + width)
        if len(rows) % len(data) or len(cols) % width:
            invalid()
        if cols[-1] >= len(grid.fields):
            names = {f.name.casefold() for f in grid.fields}
            fields = list(grid.fields)
            i = len(fields)
            while len(fields) <= cols[-1]:
                name = column_label(i)
                i += 1
                if name.casefold() not in names:
                    fields.append(Field(name))
            grid = grid.columns(fields)
        if rows and max(rows) >= len(grid):
            grid = grid.insert(len(grid), max(rows) + 1 - len(grid))
        return grid.write(rows, cols, ((data[i % len(data)][c % width] for i in range(len(rows)))
                                       for c in range(len(cols))))

    def extend(self, seed, target, cols, series=True):
        return self.write(target, cols, (sequence([self.cell(r, c) for r in seed], len(target), series) for c in cols))

    def extend_right(self, rows, seed, target, series=True):
        result = self
        for start in range(0, len(rows), 16384):
            part = rows[start:start+16384]
            lines = (sequence([self.cell(r, c) for c in seed], len(target), series) for r in part)
            result = result.write(part, target, zip(*lines))
        return result

    def substitute(self, rows, cols, find, replacement):
        def values(col):
            for r in rows:
                value = self.cell(r, col)
                yield str(value).replace(find, replacement) if value is not None and find in str(value) else value
        return self.write(rows, cols, (values(c) for c in cols))


def column_label(index):
    label = ""
    while index >= 0:
        index, rem = divmod(index, 26)
        label = chr(65 + rem) + label
        index -= 1
    return label


def sequence(values, count, series):
    if series and all(v is not None for v in values):
        for parse, step in ((Decimal, 1), (date.fromisoformat, timedelta(days=1)),
                            (datetime.fromisoformat, timedelta(days=1))):
            try:
                numbers = [parse(str(v)) for v in values]
                delta = numbers[-1] - numbers[-2] if len(numbers) > 1 else step
                if all(b-a == delta for a, b in zip(numbers, numbers[1:])):
                    for i in range(1, count + 1):
                        yield str(numbers[-1] + delta * i)
                    return
            except (InvalidOperation, ValueError):
                continue
    for i in range(count):
        yield values[i % len(values)]


def parse_clipboard(data):
    if not data:
        return [[""]]
    try:
        return [row or [""] for row in csv.reader(StringIO(data, newline=""), dialect="excel-tab", strict=True)]
    except csv.Error:
        invalid()


def copy_cells(grid, rows, cols):
    buffer = StringIO(newline="")
    writer = csv.writer(buffer, dialect="excel-tab")
    for r in rows:
        writer.writerow(grid.cell(r, c) for c in cols)
    return buffer.getvalue()
