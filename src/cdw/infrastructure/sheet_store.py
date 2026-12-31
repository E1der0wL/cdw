"""Stage batches on the database thread. Calculate sheet values in a private database."""
from contextlib import contextmanager
from dataclasses import replace
from itertools import islice
from uuid import uuid4

import duckdb
import pyarrow as pa

from cdw.domain.calculations import AUTO_TYPE, Calculation
from cdw.domain.contracts import CdwError, ErrorCode
from cdw.domain.schema import column_type
from cdw.domain.sheets import Field, invalid, text
from cdw.i18n import tr
from cdw.infrastructure.calculations import CalculationContext, calculate_table, inputs, private_engine
from cdw.infrastructure.column_types import interpret_calculated
from cdw.infrastructure.duckdb_mutations import _target
from cdw.infrastructure.duckdb_session import quote_identifier as qi, quote_literal
from cdw.infrastructure.duckdb_types import column_kind

BATCH = 65536


@contextmanager
def batch(db, arrays):
    alias = "input_" + uuid4().hex
    db.register(alias, pa.table(arrays))
    try:
        yield alias
    finally:
        db.unregister(alias)


def chunks(grid, columns):
    for start in range(0, len(grid), BATCH):
        rows = range(start, min(len(grid), start + BATCH))
        data = {"pos": pa.array(rows, type=pa.int64())}
        for c in columns:
            f = grid.fields[c]
            values = (grid.cell(r, c) for r in rows)
            if f.dtype == "BLOB":
                data[f"c{c}"] = pa.array(values, type=pa.binary())
            else:
                data[f"c{c}"] = pa.array(map(text, values), type=pa.string())
        yield data


def materialize(db, table, ordinal, grid, *, check_cancel=None):
    fields = [f"{qi(f.name)} {column_type(f.dtype)}" for f in grid.fields]
    db.execute(f"CREATE TEMP TABLE {table} ({ordinal} BIGINT, {', '.join(fields)})")
    for data in chunks(grid, range(len(fields))):
        if check_cancel:
            check_cancel()
        with batch(db, data) as alias:
            db.execute(f"INSERT INTO {table} SELECT * FROM {alias}")


def _calculated_chunks(grid, spec, title, context=None):
    grid = replace(grid, fields=grid.calculation_fields, helpers=())
    needed = inputs(spec)
    refs = [i for i, f in enumerate(grid.fields) if f.name.casefold() in needed]
    fields = [f"CAST(c{i} AS {column_type(grid.fields[i].dtype)}) AS {qi(grid.fields[i].name)}" for i in refs]
    # A dummy input keeps constants at one value per row, even without references.
    projection = ", ".join(fields) or f"pos AS {qi('_row_' + uuid4().hex)}"
    context = context or CalculationContext(title)
    with private_engine() as db:
        offset = 0
        command_inputs = []
        for data in chunks(grid, refs):
            if context.cancel is not None and context.cancel.is_set():
                raise CdwError(ErrorCode.CANCELLED)
            with batch(db, data) as alias:
                table = db.execute(f"SELECT {projection} FROM {alias}").fetch_arrow_table()
            if spec.mode == "command":
                # Keep only the referenced columns. One distinct set spans all sheet batches.
                command_inputs.append(table)
                continue
            result = calculate_table(db, table, spec, context, offset)
            yield from result.column(-1).chunks
            offset += table.num_rows
        if command_inputs:
            result = calculate_table(db, pa.concat_tables(command_inputs), spec, context)
            yield from result.column(-1).chunks


def _calculated_values(grid, spec, title, context):
    for chunk in _calculated_chunks(grid, spec, title, context):
        yield from chunk.to_pylist()


def _place_output(grid, spec):
    if spec.hidden:
        return grid.hide_last()
    if spec.position_key is None:
        return grid
    fields = list(grid.fields)
    added = replace(fields.pop(), position_key=spec.position_key)
    try:
        at = spec.insertion_index([f.name for f in fields], placements={f.name: f.position_key for f in fields})
    except ValueError as exc:
        invalid(str(exc))
    fields.insert(at, added)
    return grid.columns(fields)


def transform(db, grid, name, dtype, col=None, expression=None, *, calculation=None, title="", context=None):
    if calculation and calculation.dtype == AUTO_TYPE:
        # Keep only the new column between batches. Resolve ambiguous units
        # once across all rows before constructing the typed sheet field.
        try:
            raw = replace(calculation, dtype="VARCHAR")
            parts = list(_calculated_chunks(grid, raw, title, context))
            values, _ = interpret_calculated(pa.chunked_array(parts, type=pa.string()), calculation)
            del parts
            resolved = str(db.from_arrow(pa.table({"v": values})).types[0])
            output = grid.add(len(grid.fields), name, resolved, column_kind(resolved))
            rows = (v for start in range(0, len(values), BATCH) for v in values.slice(start, BATCH).to_pylist())
            output = output.write(range(len(grid)), [len(grid.fields)], [rows])
            return _place_output(output, calculation)
        except (ValueError, duckdb.Error) as exc:
            raise CdwError(ErrorCode.INVALID_QUERY, str(exc)) from exc
    dtype = column_type(dtype)
    kind = column_kind(dtype)
    if col is not None:
        fields = list(grid.fields)
        fields[col] = Field(name, dtype, kind)
        output = grid.columns(fields)
        return output.write(range(len(grid)), [col], [(grid.cell(row, col) for row in range(len(grid)))])
    output = grid.add(len(grid.fields), name, dtype, kind)
    if calculation is None and expression is None:
        return output
    try:
        spec = calculation or Calculation(name, dtype, "formula", expression)
        output = output.write(range(len(grid)), [len(grid.fields)], [_calculated_values(grid, spec, title, context)])
        return _place_output(output, spec)
    except (ValueError, duckdb.Error) as exc:
        raise CdwError(ErrorCode.INVALID_QUERY, str(exc)) from exc


def _positions(db, positions, grid):
    db.execute(f"CREATE TEMP TABLE {positions}(id BIGINT, pos BIGINT)")
    for start in range(0, len(grid), BATCH):
        ids = grid.order[start:start+BATCH]
        with batch(db, {"id": pa.array(ids), "pos": pa.array(range(start, start + len(ids)))}) as alias:
            db.execute(f"INSERT INTO {positions} SELECT * FROM {alias}")


def _populate_edits(db, work, ordinal, grid, cols):
    assignments = []
    for f, c in zip(grid.fields, cols):
        if not f.pages:
            continue
        assignments.append(f"{c}=w.{c}")
        edits = f.edits()
        while part := list(islice(edits, BATCH)):
            keys, values = zip(*part)
            if f.dtype == "BLOB" or f.dtype.endswith("[]"):
                data = pa.array(values)
            else:
                data = pa.array(map(text, values), type=pa.string())
            with batch(db, {"k": pa.array(keys), "v": data}) as alias:
                db.execute(f"UPDATE {work} w SET {c}=v.v FROM {alias} v WHERE w.{ordinal}=v.k")
    return assignments


def stage_edit_table(db, state, grid, work):
    """Clone a snapshot with sparse cell changes, preserving its row IDs."""
    db.execute(f"CREATE TEMP TABLE {work} AS SELECT * FROM {state.table}")
    _populate_edits(db, work, qi(state.index_column), grid, [qi(f.name) for f in grid.fields])


def apply_rows(db, state, grid, sequences=None, *, update_snapshot=True):
    """Validate before writing. Only original rows with exactly one match may change."""
    target = state.target
    if not target or _target(db, target.parts) != target or grid.base is not state.snapshot.result:
        raise CdwError(ErrorCode.STORAGE_FAILED, tr("data.stale"))
    if len(grid.fields) != len(grid.base.columns) or any(
            f.source != i or f.name != grid.base.columns[i] for i, f in enumerate(grid.fields)):
        invalid(tr("data.read_only"))
    size = len(grid.base.rows)
    ordinal = qi(state.index_column)
    cols = [qi(f.name) for f in grid.fields]
    projection = ", ".join(cols)
    work = "work_" + uuid4().hex
    positions = "positions_" + uuid4().hex
    affected = "affected_" + uuid4().hex
    changed = sorted({key for f in grid.fields for key, _ in f.edits() if key < size})
    _positions(db, positions, grid)
    with batch(db, {"id": pa.array(changed, type=pa.int64())}) as alias:
        db.execute(f"CREATE TEMP TABLE {affected} AS SELECT s.{ordinal} AS id, p.pos IS NULL AS removed "
                   f"FROM {state.table} s LEFT JOIN {positions} p ON p.id=s.{ordinal} "
                   f"WHERE p.pos IS NULL OR s.{ordinal} IN (SELECT id FROM {alias})")
    match = " AND ".join(f"t.{c} IS NOT DISTINCT FROM s.{c}" for c in cols)
    old = f"{state.table} s JOIN {affected} a ON s.{ordinal}=a.id"
    count, removed = db.execute(f"SELECT count(*), count(*) FILTER (WHERE removed) FROM {affected}").fetchone()
    if count:
        unique = db.execute(f"SELECT count(*) FROM (SELECT s.{ordinal} FROM {old} JOIN {target.sql} t "
                            f"ON {match} GROUP BY s.{ordinal} HAVING count(*)=1)").fetchone()[0]
        if unique != count:
            raise CdwError(ErrorCode.STORAGE_FAILED, tr("data.stale"))
    db.execute(f"CREATE TEMP TABLE {work} AS SELECT p.id AS {ordinal}, "
               + ", ".join(f"s.{c}" for c in cols)
               + f" FROM {positions} p LEFT JOIN {state.table} s ON s.{ordinal}=p.id")
    assignments = _populate_edits(db, work, ordinal, grid, cols)
    if removed:
        n = db.execute(f"DELETE FROM {target.sql} AS t USING {old} WHERE a.removed AND {match}").fetchone()[0]
        if n != removed:
            raise CdwError(ErrorCode.STORAGE_FAILED, tr("data.stale"))
    if count > removed:
        n = db.execute(f"UPDATE {target.sql} AS t SET {', '.join(assignments)} FROM {old} "
                       f"JOIN {work} w ON w.{ordinal}=a.id WHERE NOT a.removed AND {match}").fetchone()[0]
        if n != count - removed:
            raise CdwError(ErrorCode.STORAGE_FAILED, tr("data.stale"))
    if grid.next_id > size:
        for name, sequence in (sequences or {}).items():
            db.execute(f"UPDATE {work} SET {qi(name)}=nextval({quote_literal(sequence)}) WHERE {ordinal} >= {size}")
        db.execute(f"INSERT INTO {target.sql} ({projection}) SELECT {projection} FROM {work} "
                   f"WHERE {ordinal} >= {size} ORDER BY {ordinal}")
    if update_snapshot:
        db.execute(f"DELETE FROM {state.table}")
        db.execute(f"INSERT INTO {state.table} SELECT p.pos, w.* EXCLUDE ({ordinal}) "
                   f"FROM {work} w JOIN {positions} p ON p.id=w.{ordinal}")
    for table in (work, positions, affected):
        db.execute(f"DROP TABLE {table}")
