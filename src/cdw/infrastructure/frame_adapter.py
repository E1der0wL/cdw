"""Preserve declared types when adapting row-oriented readers for DuckDB."""

from itertools import batched

import polars as pl

from cdw.domain.contracts import CdwError, ErrorCode
from cdw.i18n import tr


_TYPES = {dtype.__name__.casefold(): dtype for dtype in (
    pl.Int8, pl.Int16, pl.Int32, pl.Int64, pl.UInt8, pl.UInt16, pl.UInt32, pl.UInt64,
    pl.Float32, pl.Float64, pl.Boolean, pl.String, pl.Binary, pl.Date, pl.Time, pl.Datetime, pl.Duration,
)}
_TYPES.update({
    "tinyint": pl.Int8, "smallint": pl.Int16, "integer": pl.Int32, "int": pl.Int32, "bigint": pl.Int64,
    "real": pl.Float32, "float": pl.Float32, "double": pl.Float64, "bool": pl.Boolean,
    "varchar": pl.String, "text": pl.String, "str": pl.String, "utf8": pl.String, "timestamp": pl.Datetime,
})


def _resolve(name, dtype):
    if isinstance(dtype, pl.DataType) or (isinstance(dtype, type) and issubclass(dtype, pl.DataType)):
        return dtype
    if isinstance(dtype, str) and (resolved := _TYPES.get(dtype.strip().casefold())) is not None:
        return resolved
    raise CdwError(ErrorCode.SCHEMA_MISMATCH, tr("storage.unsupported_dtype").format(name=name, dtype=dtype))


def input_table(frame):
    export = getattr(frame, "to_arrow", None)
    if callable(export):
        return export()
    try:
        columns = frame.columns
        if not all(isinstance(name, str) and name for name in columns):
            raise CdwError(ErrorCode.SCHEMA_MISMATCH)
        schema = {name: _resolve(name, dtype) for name, dtype in zip(columns, frame.dtypes, strict=True)}
        if not schema or len({name.casefold() for name in schema}) != len(columns):
            raise CdwError(ErrorCode.SCHEMA_MISMATCH)
        # Row-oriented construction can silently truncate floats in integer
        # columns. Validate columns strictly and bound the Python row buffer.
        table = pl.DataFrame(schema=schema)
        for rows in batched(frame.iter_rows(), 4096):
            data = zip(*rows, strict=True)
            batch = pl.DataFrame([pl.Series(name, values, dtype=dtype, strict=True)
                                  for (name, dtype), values in zip(schema.items(), data, strict=True)])
            table.vstack(batch, in_place=True)
        if table.height != frame.height:
            raise CdwError(ErrorCode.SCHEMA_MISMATCH)
        return table.to_arrow()
    except (pl.exceptions.PolarsError, TypeError, ValueError, OverflowError) as exc:
        raise CdwError(ErrorCode.SCHEMA_MISMATCH, str(exc)) from exc
