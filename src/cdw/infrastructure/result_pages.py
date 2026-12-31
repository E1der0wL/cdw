"""Immutable, random access to large Arrow results without a Python object per cell."""
from collections.abc import Sequence
from functools import lru_cache

# Avoid Arrow conversions that would change DuckDB values (UUID, HUGEINT,
# TIMESTAMP_NS, complex nested types, etc.). Those keep the native row adapter.
_SCALARS = frozenset({
    "BOOLEAN", "TINYINT", "SMALLINT", "INTEGER", "BIGINT", "UTINYINT", "USMALLINT",
    "UINTEGER", "UBIGINT", "FLOAT", "DOUBLE", "VARCHAR", "BLOB", "DATE", "TIME", "TIMESTAMP",
})


def supports_pages(types):
    return all(t in _SCALARS or (t.endswith("[]") and t[:-2] in _SCALARS)
               or (t.startswith("DECIMAL(") and t.endswith(")")) for t in types)


def _clock_values(array, nested):
    """Preserve DuckDB 24:00:00, which Arrow otherwise wraps to midnight."""
    import pyarrow as pa
    import pyarrow.compute as pc

    clocks = pc.list_flatten(array) if nested else array
    end = 86_400 * (1_000_000 if clocks.type.unit == "us" else 1_000_000_000)
    values = array.to_pylist()
    ticks = clocks.cast(pa.int64())
    if (pc.max(ticks).as_py() or 0) < end:
        return values
    # Only exceptional pages need a second pass. Flattening skips NULL lists.
    raw = iter(ticks.to_pylist())

    def restore(items):
        return ["24:00:00" if next(raw) == end else value for value in items]

    return [restore(row) if row is not None else None for row in values] if nested else restore(values)


def _values(array):
    import pyarrow as pa

    dtype = array.type
    nested = pa.types.is_list(dtype) or pa.types.is_large_list(dtype)
    if pa.types.is_time64(dtype.value_type if nested else dtype):
        return _clock_values(array, nested)
    try:
        return array.to_pylist()
    except OverflowError:
        # Preserve DuckDB's exact representation of infinity and dates outside
        # Python's year range. Only an exceptional column page takes this path.
        import duckdb

        with duckdb.connect(config={"threads": 1, "enable_external_access": False}) as db:
            return [v for v, in db.from_arrow(pa.table({"v": array})).fetchall()]


def _integer_mask(column, spec):
    from decimal import Decimal
    import pyarrow as pa
    import pyarrow.compute as pc
    from cdw.domain.filtering import FilterOperator as Op

    if spec.selected_keys is not None:
        return None
    if spec.operator == Op.IS_NULL:
        return pc.is_null(column)
    if spec.operator == Op.NOT_NULL:
        return pc.is_valid(column)
    comparisons = {Op.EQUAL: pc.equal, Op.NOT_EQUAL: pc.not_equal, Op.GREATER: pc.greater,
                   Op.GREATER_EQUAL: pc.greater_equal, Op.LESS: pc.less, Op.LESS_EQUAL: pc.less_equal}
    if spec.operator not in comparisons and spec.operator != Op.BETWEEN:
        return None

    def operand(text):
        # Stay on the regular Decimal path for fractions or out-of-range literals.
        value = Decimal(text)
        if value.copy_abs() >= 2**64 or value != value.to_integral_value():
            raise ValueError
        return pa.scalar(int(value), type=column.type)

    try:
        first = operand(spec.first)
        if spec.operator == Op.BETWEEN:
            return pc.and_(pc.greater_equal(column, first), pc.less_equal(column, operand(spec.second)))
        return comparisons[spec.operator](column, first)
    except (OverflowError, ValueError):
        return None


class PagedRows(Sequence):
    PAGE = 256
    CACHE_COLUMNS = 128
    BATCH = 16384

    def __init__(self, table, changes=None):
        self._table = table
        self._changes = changes or {}
        columns = table.columns

        @lru_cache(maxsize=self.CACHE_COLUMNS)
        def read(column, page):
            return _values(columns[column].slice(page * PagedRows.PAGE, PagedRows.PAGE))

        self._read = read

    @classmethod
    def from_cursor(cls, cursor, check_cancel):
        import pyarrow as pa

        batches = []
        with cursor.fetch_record_batch(cls.BATCH) as reader:
            for batch in reader:
                check_cancel()
                batches.append(batch)
            table = pa.Table.from_batches(batches, schema=reader.schema)
        return cls.from_table(table)

    @classmethod
    def from_table(cls, table):
        rows = cls(table)
        if len(rows) <= cls.PAGE and table.num_columns * len(rows) <= 8192:
            return tuple(rows)
        return rows

    def view_indices(self, filters, ascending):
        """Use exact Arrow integer comparisons and stable, NULL-last sorts where possible."""
        if self._changes or not (filters or ascending):
            return None
        import pyarrow as pa
        import pyarrow.compute as pc

        columns = self._table.columns
        if not all(pa.types.is_integer(columns[i].type) for i in filters.keys() | ascending.keys()):
            return None
        mask = None
        for index, spec in filters.items():
            matches = _integer_mask(columns[index], spec)
            if matches is None:
                return None
            mask = matches if mask is None else pc.and_(mask, matches)
        indices = pc.indices_nonzero(mask) if mask is not None else None
        if ascending:
            keys = [(str(i), "ascending" if asc else "descending") for i, asc in ascending.items()]
            data = pa.table({str(i): columns[i] for i in ascending})
            if indices is not None:
                data = data.take(indices)
            order = pc.sort_indices(data, sort_keys=keys, null_placement="at_end")
            indices = order if indices is None else indices.take(order)
        return indices.to_pylist()

    def updated(self, changes):
        return PagedRows(self._table, self._changes | changes)

    def __len__(self):
        return self._table.num_rows

    def cell(self, row, column):
        if self._changes and row in self._changes:
            return self._changes[row][column]
        return self._read(column, row // self.PAGE)[row % self.PAGE]

    def __getitem__(self, key):
        if isinstance(key, slice):
            start, stop, stride = key.indices(len(self))
            if stride == 1:
                return tuple(self._range(start, stop))
            return tuple(self[i] for i in range(start, stop, stride))
        row = range(len(self))[key]
        if row in self._changes:
            return self._changes[row]
        return tuple(self.cell(row, i) for i in range(self._table.num_columns))

    def _range(self, start, stop):
        for offset in range(start, stop, self.PAGE):
            chunk = self._table.slice(offset, min(self.PAGE, stop - offset))
            rows = zip(*(_values(column) for column in chunk.columns))
            if self._changes:
                for i, row in enumerate(rows, offset):
                    yield self._changes.get(i, row)
            else:
                yield from rows

    def __iter__(self):
        return self._range(0, len(self))

    def __eq__(self, other):
        if self is other:
            return True
        if not isinstance(other, Sequence):
            return NotImplemented
        return len(self) == len(other) and all(a == b for a, b in zip(self, other))
