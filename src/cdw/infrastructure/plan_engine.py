"""Run one plan in a private database. Only the selected file action may write externally."""
from contextlib import contextmanager
import threading
import time
from uuid import uuid4

import duckdb

from cdw.domain.calculations import Calculation, CalculationSchema, runtime_step
from cdw.infrastructure.calculations import CalculationContext, calculate_table
from cdw.domain.contracts import CdwError, DuplicatePolicy, ErrorCode, KeyMatch, KeyPolicy
from cdw.domain.join_keys import JoinKeys
from cdw.i18n import tr
from cdw.infrastructure.database_files import DatabaseFiles
from cdw.infrastructure.duckdb_queries import fetch_result, preview_source, relation_schema
from cdw.infrastructure.duckdb_session import DuckDBSession, MEMORY_TARGET, quote_identifier as col
from cdw.infrastructure.frame_adapter import input_table
from cdw.infrastructure.parsers import OutputParser
from cdw.infrastructure.plan_references import query_sources
from cdw.infrastructure.sql_presets import task_query
from cdw.infrastructure.plan_sql import execution_steps, repeated_join_keys, requires_materialization, step_sql
from cdw.infrastructure.runner import SubprocessRunner
from cdw.infrastructure.unique_keys import write_archive_rows


def _hidden_columns(db, step, helpers, columns):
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
        # Explicit aliases create new outputs. SELECT * keeps the original labels.
        refs = query_sources(db, step["sql"])
        hidden = {c for name, keys in helpers.items() if refs is None or name.casefold() in refs for c in keys}
    folded = {key.casefold() for key in hidden}
    return {key for key in columns if key.casefold() in folded}


def check(cancel):
    if cancel.is_set():
        raise CdwError(ErrorCode.CANCELLED)


@contextmanager
def private_files():
    session = DuckDBSession()
    try:
        session.connection(MEMORY_TARGET)
        yield DatabaseFiles(session)
    finally:
        session.close()


@contextmanager
def computing(cancel, database=None):
    options = dict(DuckDBSession.CONNECTION_OPTIONS, enable_external_access="false",
                   python_enable_replacements="false", threads="2")
    db = duckdb.connect(str(database) if database else ":memory:", config=options)
    done = threading.Event()

    def interrupt():
        while not done.wait(0.05):
            if cancel.is_set():
                db.interrupt()

    watcher = threading.Thread(target=interrupt, daemon=True)
    watcher.start()
    try:
        yield db
    except ValueError as exc:
        raise CdwError(ErrorCode.INVALID_QUERY, str(exc)) from exc
    except duckdb.Error as exc:
        check(cancel)
        raise CdwError(ErrorCode.QUERY_FAILED, str(exc)) from exc
    finally:
        done.set()
        watcher.join()
        db.close()


def validate_query(db, sql):
    """Validate one query and report whether a dynamic pivot needs a table."""
    statements = db.extract_statements(sql)
    if not statements or statements[-1].type.name != "SELECT":
        raise CdwError(ErrorCode.INVALID_QUERY)
    # DuckDB expands a single dynamic PIVOT into internal enum creation and
    # SELECT. query_body already rejects statement separators in the input.
    if any(s.type.name != "CREATE" or s.query for s in statements[:-1]):
        raise CdwError(ErrorCode.INVALID_QUERY)
    return len(statements) > 1


class PlanEngine:
    def __init__(self, get_preset, config, file_store=None, sql_presets=None):
        self.sql_presets = sql_presets
        self.get_preset = get_preset
        self.config = config
        self.file_store = file_store
        self.runner = SubprocessRunner()
        self.parser = OutputParser()

    def capture(self, sources, cancel, *, frames=None, run_id=None, started=None):
        queries = {}
        if self.sql_presets and any(s.preset_id for s in sources):
            queries = {q.id: q for q in self.sql_presets()}
        return self._capture(sources, cancel, frames, run_id, started, queries, set())

    def _capture(self, sources, cancel, frames, run_id, started, queries, active):
        if frames is None:
            frames = {}
        for source in sources:
            check(cancel)
            key = source.key
            if key in frames:
                continue
            if source.preset_id in queries:
                query = queries[source.preset_id]
                if query.id in active:
                    raise CdwError(ErrorCode.INVALID_PRESET, tr("sqlpreset.cycle").format(name=query.name))
                if source.parameters or source.extra_arguments:
                    raise CdwError(ErrorCode.INVALID_PRESET, tr("args.invalid"))
                children, sql = task_query(query.sql, query.sources)
                inputs = self._capture(children, cancel, frames, run_id, started, queries, active | {query.id})
                with computing(cancel) as db:
                    for alias, data in inputs.items():
                        db.register(alias, data)
                    validate_query(db, sql)
                    frames[key] = db.execute(sql).fetch_arrow_table()
            elif source.preset_id:
                preset = self.get_preset(source.preset_id).bind(source.parameters, extra_arguments=source.extra_arguments)
                rules = self.parser.load_rules(preset)
                output = self.runner.run(preset.command, cancel)
                check(cancel)
                frame, _ = self.parser.parse_with_units(output.stdout, preset, rules, run_id=run_id, started=started)
                frames[key] = input_table(frame)
            elif self.file_store is not None:
                frames[key] = self.file_store.read_arrow(source.path, source.schema, source.table, source.table_id)
            else:
                with private_files() as files:
                    frames[key] = files.read_arrow(source.path, source.schema, source.table, source.table_id)
        return {s.alias: frames[s.key] for s in sources}

    @staticmethod
    def _steps(db, plan, schemas, cancel, source_index, warnings, context, required):
        statements = []
        generated = True
        helpers = {}
        placements = {}

        def record(step, spec):
            name = step["name"]
            track = bool(helpers) or (spec is not None and spec.hidden)
            if schemas is None and not track:
                return
            relation = db.sql(f"FROM {col(name)}")
            if track:
                helpers[name] = _hidden_columns(db, step, helpers, relation.columns)
            if schemas is not None:
                schemas[name] = CalculationSchema(relation_schema(relation), hidden=helpers.get(name, ()),
                                                  placements=placements.get(name))

        last = plan.sources[source_index].alias
        for step in execution_steps(plan.steps):
            if required is not None and step["name"].casefold() not in required:
                continue
            check(cancel)
            last = step["name"]
            name = col(last)
            spec = None
            previous = placements.get(step["input"], {})
            if previous:
                placements[last] = previous
            if step["kind"] == "calculate":
                spec = Calculation.read(step["calculation"])
                source = f"SELECT * FROM {col(step['input'])}"
                schema = CalculationSchema(relation_schema(db.sql(source)), hidden=helpers.get(step["input"], ()),
                                           placements=previous)
                spec.check_name(schema)
                spec.check_types(schema)
                if spec.position_key is not None:
                    placements[last] = {**previous, spec.name: spec.position_key}
                if runtime_step(step):
                    context.table = step["input"]
                    table = db.execute(source).fetch_arrow_table()
                    output = calculate_table(db, table, spec, context)
                    if spec.position_key is not None:
                        names = list(schema)
                        names.insert(schema.index_for(spec), spec.name)
                        output = output.select(names)
                    db.register(last, output)
                    record(step, spec)
                    generated = False
                    continue
                step = schema.bind_position(step)
            sql = step_sql(step)
            dynamic_pivot = step["kind"] == "sql" and validate_query(db, sql)
            if (warnings is not None and step["kind"] == "join" and step["mode"] not in ("SEMI", "ANTI")
                    and repeated_join_keys(db, step)):
                warnings.append(last)
            if requires_materialization(step):
                # The any-key rule can release keys on update. Use the archive conflict resolver.
                source = col("_cdw_" + uuid4().hex)
                db.execute(f"CREATE TEMP TABLE {source} AS {sql}")
                db.execute(f"CREATE TEMP TABLE {name} AS SELECT * FROM {source} LIMIT 0")
                policy = KeyPolicy(tuple(step["keys"]), KeyMatch.ANY, DuplicatePolicy(step["conflict"]))
                columns = [c[0] for c in db.execute(f"SELECT * FROM {source} LIMIT 0").description]
                write_archive_rows(db, policy, name, columns, source, append=False)
                generated = False
            else:
                storage = "TABLE" if step["kind"] == "pivot" or dynamic_pivot else "VIEW"
                db.execute(f"CREATE TEMP {storage} {name} AS {sql}\n")
            record(step, spec)
            statements.append(f"{name} AS (\n  {sql}\n)")
        exclude = ""
        if hidden := helpers.get(last):
            if len(hidden) == len(db.sql(f"FROM {col(last)}").columns):
                raise ValueError(tr("calc.all_hidden"))
            exclude = " EXCLUDE (" + ", ".join(map(col, sorted(hidden))) + ")"
        query = f"SELECT *{exclude} FROM {col(last)}"
        prefix = "WITH " + ",\n".join(statements) + "\n" if statements else ""
        return query, prefix + query if generated else ""

    def evaluate(self, plan, inputs, cancel, *, preview=False, saving=None, source_index=0, database=None,
                 schema_only=False, run_id=None, clock=None, required=None):
        started = time.monotonic()
        with computing(cancel, database) as db:
            schemas = {} if preview else None
            warnings = []
            for alias, table in inputs.items():
                db.register(alias, table)
                if preview:
                    schemas[alias] = relation_schema(db.sql(f"SELECT * FROM {col(alias)}"))
            context = CalculationContext(plan.sources[source_index].alias)
            if run_id:
                context.run_id = run_id
            if clock:
                context.clock = clock
            query, generated = self._steps(db, plan, schemas, cancel, source_index,
                                           warnings if preview and not schema_only else None, context, required)
            check(cancel)
            if preview:
                if schema_only:
                    result = None
                elif not plan.steps:
                    table = inputs[plan.sources[source_index].alias]
                    result = preview_source(db, query, table, started, cancel)
                else:
                    result = fetch_result(db.execute(query), started, cancel, paged=True)
                return result, schemas, generated, tuple(warnings)
            if database:
                # Only the final table is persistent. All step intermediates are temporary.
                count = db.execute("CREATE TABLE main.result AS " + query).fetchone()[0]
                check(cancel)
                return count
            cursor = db.execute(query)
            if not plan.destination:
                return fetch_result(cursor, started, cancel)
            data = cursor.fetch_arrow_table()
        check(cancel)
        target = plan.destination
        if saving:
            saving(data.num_rows)
        protected = (self.config.metadata_database,)
        if self.file_store is not None:
            return self.file_store.collect_arrow(target, data, protected)
        with private_files() as files:
            return files.collect_arrow(target, data, protected)
