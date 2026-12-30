"""Rebuild a desktop SQL preset from captured command sources and attached catalogs."""
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import ExitStack
from dataclasses import dataclass, replace
from threading import Event

from cdw.domain.contracts import CdwError, ErrorCode, StorageMode, Progress, RunState
from cdw.domain.plans import TaskPlan
from cdw.domain.sql_names import catalog_name, quote_identifier
from cdw.domain.sql_presets import SqlPreset, SqlSource
from cdw.i18n import tr
from cdw.infrastructure.sql_presets import resolve_query, task_query, short_names


@dataclass(frozen=True)
class CollectionPlan:
    sources: tuple[SqlSource, ...]
    queries: tuple[SqlPreset, ...] = ()


@dataclass(frozen=True)
class BatchResult:
    tables: list
    files: dict
    outputs: tuple[str, ...]
    stderr: tuple[str, ...]


class SqlPresets:
    MAX_WORKERS = 4

    def __init__(self, service):
        self.service = service
        self.metadata = service.metadata
        self.recent = {}

    def definitions(self):
        return {p.id: p for p in self.metadata.sql_presets()}

    def discard_absent(self, tables):
        present = {t.name for t in tables if t.preset_id}
        self.recent = {key: src for key, src in self.recent.items() if src.qualified in present}

    def discover(self, sql, tables, previous=()):
        available = {s.parts: s for s in previous}
        for source in self.metadata.workspace_sources():
            item = SqlSource(source.table_name, source.id)
            available.setdefault(item.parts, item)
        for table in tables:
            if table.storage_mode == StorageMode.FILE:
                item = SqlSource(table.display_name, path=table.storage_key, schema=table.schema_name)
            elif table.preset_id:
                item = SqlSource(table.display_name, table.preset_id)
            else:
                continue
            old = available.get(item.parts)
            if not old or old.preset_id != item.preset_id:
                available[item.parts] = item
        return resolve_query(sql, available.values())[0]

    def persistent_inputs(self, sql, tables, sheets, previous=()):
        short = short_names(sql)
        originals = {".".join(map(quote_identifier, (catalog_name(t.storage_key), t.schema_name, t.display_name)))
                     for t in tables}
        for sheet in sheets:
            if sheet.name.casefold() in short:
                snap = sheet.snapshot
                if (sheet.grid.dirty or not snap.whole_table or sheet.name != snap.title
                        or snap.editable_table not in originals):
                    raise CdwError(ErrorCode.INVALID_QUERY, tr("plan.transient").format(name=sheet.name))
        return self.discover(sql, tables, previous)

    def task_plan(self, sql, tables, sheets=(), previous=()):
        inputs = self.persistent_inputs(sql, tables, sheets, previous)
        sources, query = task_query(sql, inputs)
        if not sources:
            raise CdwError(ErrorCode.INVALID_QUERY, tr("plan.needs_source"))
        name = "SQL"
        taken = {s.alias.casefold() for s in sources}
        while name.casefold() in taken:
            name += "_"
        step = dict(kind="sql", input=sources[0].alias, name=name, sql=query)
        return TaskPlan(sources, (step,))

    def save(self, preset):
        sources = tuple(replace(s, table_id=self.service._store.table_identity(s.path, s.table))
                        if s.path and s.schema == "main" and not s.table_id else s for s in preset.sources)
        preset = replace(preset, sources=sources)
        self.service._check_owner(preset)
        definitions = self.definitions()
        definitions[preset.id] = preset
        self.plan((SqlSource(preset.table_name, preset.id),), definitions)
        self.metadata.save_sql_preset(preset)
        return preset

    def plan(self, selections, definitions=None):
        """Deduplicate shared inputs and order derived tables after their dependencies."""
        definitions = self.definitions() if definitions is None else definitions
        seen, active, sources, queries = {}, set(), [], []

        def visit(item):
            if item.preset_id in active:
                raise CdwError(ErrorCode.INVALID_PRESET, tr("sqlpreset.cycle").format(name=item.table))
            if item.parts in seen:
                if seen[item.parts] != item:
                    raise CdwError(ErrorCode.PRESET_CONFLICT, item.qualified)
                return
            seen[item.parts] = item
            query = definitions.get(item.preset_id)
            if query is None:
                sources.append(item)
                return
            active.add(query.id)
            inputs, bound = resolve_query(query.sql, query.sources)
            for child in inputs:
                visit(child)
            active.remove(query.id)
            queries.append(replace(query, table_name=item.table, sql=bound))

        for selection in selections:
            visit(selection)
        plan = CollectionPlan(tuple(sources), tuple(queries))
        self.validate(plan)
        return plan

    def validate(self, plan):
        self._owners((*plan.sources, *plan.queries))

    def _owners(self, items):
        owners = {s.table_name: s.id for s in self.metadata.workspace_sources()}
        names = set()
        for item in items:
            if isinstance(item, SqlPreset):
                name, owner = item.table_name, item.id
            elif not item.path:
                name, owner = item.table, item.preset_id
            else:
                continue
            if (name in names or owners.get(name, owner) != owner
                    or self.service._collected_tables.get(name, owner) != owner):
                raise CdwError(ErrorCode.PRESET_CONFLICT, name)
            names.add(name)

    def _collect(self, source, cancel):
        try:
            return self.service.collect(source.preset_id, cancel, parameters=dict(source.parameters),
                                        table_name=source.table, extra_arguments=source.extra_arguments)
        except CdwError as exc:
            raise CdwError(exc.code, f"{source.table} · {exc.details or exc}") from exc

    def run(self, plan, reuse=(), *, cancel=None, progress=None):
        with ExitStack() as cleanup:
            result = self._run(plan, reuse, cancel or Event(), progress, cleanup)
            cleanup.pop_all()
            return result

    def _run(self, plan, reuse, cancel, progress, cleanup):
        self.validate(plan)
        current = {t.name: t.preset_id for t in self.service.workspace_tables()}
        commands, files, messages = [], {}, []
        for item in plan.sources:
            if item.path:
                continue
            if item.qualified in reuse:
                if current.get(item.qualified) != item.preset_id:
                    raise CdwError(ErrorCode.NOT_FOUND, item.qualified)
                continue
            self.service.get_preset(item.preset_id).bind(dict(item.parameters), item.table,
                                                         extra_arguments=item.extra_arguments)
            commands.append(item)

        def check():
            if cancel.is_set():
                raise CdwError(ErrorCode.CANCELLED)

        check()
        existing = set(self.service._store.linked_paths())
        attached = set()
        for item in plan.sources:
            if item.path:
                if item.path not in files:
                    path, readonly = self.service.attach_database(item.path)
                    if path not in existing:
                        cleanup.callback(self.service.detach_database, path)
                    files[path] = readonly
                    attached.update(t.name for t in self.service.linked_tables(path))
                if item.table_id and self.service._store.table_identity(item.path, item.table) != item.table_id:
                    raise CdwError(ErrorCode.SCHEMA_MISMATCH, tr("schema.replaced").format(name=item.table))
                if item.qualified not in attached:
                    raise CdwError(ErrorCode.NOT_FOUND, item.qualified)
        if commands:
            with ThreadPoolExecutor(max_workers=min(self.MAX_WORKERS, len(commands)), thread_name_prefix="cdw-batch") as pool:
                futures = {pool.submit(self._collect, s, cancel): s for s in commands}
                try:
                    for index, future in enumerate(as_completed(futures), 1):
                        result = future.result()
                        source = futures[future]
                        if result.stderr:
                            messages.append(f"{source.table}\n{result.stderr}")
                        if progress:
                            progress(Progress(result.run_id, RunState.RUNNING, f"{source.table} ({index}/{len(commands)})"))
                except Exception:
                    for future in futures:
                        future.cancel()
                    cancel.set()
                    raise
        check()
        for query in plan.queries:
            check()
            if progress:
                progress(Progress(query.id, RunState.RUNNING, tr("busy.query")))
            self.service._store.materialize_sql(query.table_name, query.sql, cancel=cancel)
            self.service._collected_tables[query.table_name] = query.id
        outputs = tuple(q.qualified_table for q in plan.queries) or tuple(s.qualified for s in plan.sources)
        return BatchResult(self.service.workspace_tables(), files, outputs, tuple(messages))
