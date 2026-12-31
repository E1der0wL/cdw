"""Track intermediate columns through task projections before final delivery."""
from uuid import uuid4

import duckdb

from cdw.domain.calculations import Calculation
from cdw.domain.join_keys import JoinKeys
from cdw.i18n import tr
from cdw.infrastructure.duckdb_session import quote_identifier as col
from cdw.infrastructure.plan_references import query_sources
from cdw.infrastructure.plan_sql import query_body


def _sql_helpers(db, sql, helpers, columns):
    qualified = set()
    refs = query_sources(db, sql, qualified=qualified)
    sources = {name.casefold(): {key.casefold() for key in keys}
               for name, keys in helpers.items() if keys and (refs is None or name.casefold() in refs)}
    if not sources:
        return set()
    names = set().union(*sources.values())
    # Subqueries can already have deduplicated labels before the outer
    # SELECT. A suffix makes a column a candidate, not proof of its origin.
    candidates = {}
    for out in columns:
        label = out.casefold()
        while label not in names:
            label, _, suffix = label.rpartition("_")
            if not suffix.isdecimal() or not label:
                break
        else:
            candidates[out] = label
    if not candidates:
        return set()
    if refs is None:
        # Dynamic table functions have no reliable list of source names.
        if len(set(candidates.values())) != len(candidates):
            raise ValueError(tr("calc.ambiguous_hidden"))
        return set(candidates)
    visible = {}
    if len(refs) > 1:
        for ref in refs:
            fields = {c.casefold() for c in db.sql(f"FROM {col(ref)}").columns}
            visible[ref] = (fields - sources.get(ref, set())) & names
    overlap = set().union(*visible.values())
    if not overlap:
        # A real column named e.g. total_1 must not inherit total's visibility.
        labels = db.sql(sql).columns
        return {out for out, label in zip(columns, labels, strict=True) if label.casefold() in names}
    ambiguous = {out for out, label in candidates.items() if label in overlap}
    hidden = {out for out in candidates if out.casefold() in names - overlap}
    # An expression may require its original numeric/string type. In that
    # case, tag the other side. Never run a second copy of the user's SQL.
    for tagged, invert in ((sources, False), (visible, True)):
        # A schema-qualified reference would bypass a CTE of the same name.
        if any(name in qualified and keys & overlap for name, keys in tagged.items()):
            continue
        try:
            marked = _tagged_outputs(db, sql, columns, tagged, overlap)
            return hidden | (ambiguous - marked if invert else ambiguous & marked)
        except duckdb.BinderException:
            continue
    raise ValueError(tr("calc.ambiguous_hidden"))


def _tagged_outputs(db, sql, columns, sources, overlap):
    """Track direct column references through projection and star expansion by binding only."""
    marker = "_cdw_helper_" + uuid4().hex
    ctes = []
    for name, keys in sources.items():
        tags = ", ".join(f"NULL::STRUCT({marker} BOOLEAN) AS {col(key)}" for key in keys & overlap)
        if tags:
            ctes.append(f"{col(name)} AS (SELECT * REPLACE ({tags}) FROM {col(name)})")
    projection = db.sql(f"WITH {', '.join(ctes)} SELECT * FROM (\n{sql}\n)")
    if projection.columns != list(columns):
        raise ValueError(tr("calc.ambiguous_hidden"))
    return {out for out, dtype in zip(columns, projection.types, strict=True) if marker in str(dtype)}


def hidden_columns(db, step, helpers, columns):
    """Follow helper names through the source branches, including duplicate join labels."""
    kind = step["kind"]
    hidden = helpers.get(step["input"], set()).copy()
    if kind == "calculate":
        spec = Calculation.read(step["calculation"])
        if spec.hidden:
            hidden.add(spec.name)
    elif kind == "rename":
        names = dict(step["pairs"])
        hidden = {names.get(c, c) for c in hidden}
    elif kind == "merge":
        right = helpers.get(step["right"], set())
        pairs = step.get("pairs")
        hidden.update({new for old, new in pairs if old in right} if pairs else right)
    elif kind == "join":
        keys = JoinKeys.read(step)
        hidden.difference_update(keys.left_drop)
        right = helpers.get(step["right"], set())
        if right and step["mode"] not in ("ANTI", "SEMI"):
            hidden.update(a for a, b in keys.combine if b in right)
            available = db.sql(f"FROM {col(step['right'])}").columns
            labels = keys.right_columns(step["columns"], available)
            hidden.update(c for key, c in zip(labels, columns[-len(labels):]) if key in right)
    elif kind == "sql":
        return _sql_helpers(db, query_body(step["sql"]), helpers, columns)
    folded = {key.casefold() for key in hidden}
    return {key for key in columns if key.casefold() in folded}
