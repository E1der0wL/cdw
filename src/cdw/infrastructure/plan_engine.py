"""Run one plan in a private database. Only the selected file action may write externally."""
from contextlib import contextmanager
import threading
import time
from uuid import uuid4

import duckdb

from cdw.domain.contracts import CdwError, DuplicatePolicy, ErrorCode, KeyMatch, KeyPolicy
from cdw.i18n import tr
from cdw.infrastructure.database_files import DatabaseFiles
from cdw.infrastructure.duckdb_queries import fetch_result
from cdw.infrastructure.duckdb_session import DuckDBSession, MEMORY_TARGET, quote_identifier as col
from cdw.infrastructure.frame_adapter import input_table
from cdw.infrastructure.parsers import OutputParser
from cdw.infrastructure.plan_sql import repeated_join_keys, step_sql
from cdw.infrastructure.runner import SubprocessRunner
from cdw.infrastructure.unique_keys import write_archive_rows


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
    except duckdb.Error as exc:
        check(cancel)
        raise CdwError(ErrorCode.QUERY_FAILED, str(exc)) from exc
    finally:
        done.set()
        watcher.join()
        db.close()


class PlanEngine:
    def __init__(self, get_preset, config):
        self.get_preset = get_preset
        self.config = config
        self.runner = SubprocessRunner()
        self.parser = OutputParser()

    def capture(self, sources, cancel):
        frames = {}
        for source in sources:
            check(cancel)
            key = source.preset_id or (source.path, source.schema, source.table)
            if key in frames:
                continue
            if source.preset_id:
                preset = self.get_preset(source.preset_id)
                rules = self.parser.load_rules(preset)
                output = self.runner.run(preset.command, cancel)
                check(cancel)
                frame, _ = self.parser.parse_with_units(output.stdout, preset, rules)
                frames[key] = input_table(frame)
            else:
                with private_files() as files:
                    frames[key] = files.read_arrow(source.path, source.schema, source.table)
        return {s.alias: frames[s.preset_id or (s.path, s.schema, s.table)] for s in sources}

    @staticmethod
    def _steps(db, plan, schemas, cancel, source_index, warnings):
        statements = []
        generated = True
        last = plan.sources[source_index].alias
        for step in plan.steps:
            check(cancel)
            last = step["name"]
            name = col(last)
            sql = step_sql(step)
            if (warnings is not None and step["kind"] == "join" and step["mode"] not in ("SEMI", "ANTI")
                    and repeated_join_keys(db, step)):
                warnings.append(last)
            if step["kind"] in ("merge", "dedup") and step.get("keys") and step.get("match") == "any":
                # The any-key rule can release keys on update. Use the archive conflict resolver.
                source = col("_cdw_" + uuid4().hex)
                db.execute(f"CREATE TEMP TABLE {source} AS {sql}")
                db.execute(f"CREATE TEMP TABLE {name} AS SELECT * FROM {source} LIMIT 0")
                policy = KeyPolicy(tuple(step["keys"]), KeyMatch.ANY, DuplicatePolicy(step["conflict"]))
                columns = [c[0] for c in db.execute(f"SELECT * FROM {source} LIMIT 0").description]
                write_archive_rows(db, policy, name, columns, source, append=False)
                generated = False
            else:
                storage = "TABLE" if step["kind"] == "pivot" else "VIEW"
                db.execute(f"CREATE TEMP {storage} {name} AS {sql}")
            schemas[last] = tuple(c[0] for c in db.execute(f"SELECT * FROM {name} LIMIT 0").description)
            statements.append(f"{name} AS (\n  {sql}\n)")
        query = f"SELECT * FROM {col(last)}"
        prefix = "WITH " + ",\n".join(statements) + "\n" if statements else ""
        return query, prefix + query if generated else ""

    def evaluate(self, plan, inputs, cancel, *, preview=False, saving=None, source_index=0, database=None):
        started = time.monotonic()
        with computing(cancel, database) as db:
            schemas = {}
            warnings = []
            for alias, table in inputs.items():
                db.register(alias, table)
                schemas[alias] = tuple(table.column_names)
            if plan.manual:
                statements = db.extract_statements(plan.sql)
                if len(statements) != 1 or statements[0].type.name != "SELECT":
                    raise CdwError(ErrorCode.INVALID_QUERY)
                query, generated = plan.sql, ""
            else:
                query, generated = self._steps(db, plan, schemas, cancel, source_index, warnings if preview else None)
            check(cancel)
            if preview:
                limit = self.config.query_policy.preview_rows
                result = fetch_result(db.sql(query).limit(limit + 1), started, cancel, limit)
                return result, schemas, generated, tuple(warnings)
            if database:
                # Only the final table is persistent. All step intermediates are temporary.
                db.execute("CREATE TABLE main.result AS " + query)
                check(cancel)
                return
            cursor = db.execute(query)
            if not plan.destination:
                return fetch_result(cursor, started, cancel)
            data = cursor.fetch_arrow_table()
        check(cancel)
        target = plan.destination
        with private_files() as files:
            db = files.session.engine
            db.register("_output", data)
            check(cancel)
            if saving:
                saving()
            return files.write(target.path, target.table, target.mode, "SELECT * FROM _output", (),
                               (self.config.metadata_database,), target.keys)
