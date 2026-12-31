"""Plan private SQL inputs and publish only explicitly selected results."""
from functools import lru_cache
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, replace
from threading import Event
from typing import Protocol

from cdw.application.file_sources import bind_file_sources
from cdw.application.workspace.catalog import WorkspaceCatalog

from cdw.domain.contracts import CdwError, ErrorCode, StorageMode, Progress, RunState, preset_for_registration
from cdw.domain.plans import TaskPlan
from cdw.domain.sql_names import MEMORY_CATALOG, source_table_name, unique_name
from cdw.domain.sql_presets import SqlPreset, SqlSource, check_table
from cdw.domain.workspace import EditorSheet, EditorTables
from cdw.i18n import tr


@dataclass(frozen=True)
class CollectionPlan:
    sources: tuple[SqlSource, ...]
    queries: tuple[SqlPreset, ...]
    # Positions in (sources + queries) survive alias edits in the collection dialog.
    selected: tuple[int, ...]
    dependencies: tuple[tuple[int, ...], ...]
    occupied: tuple[str, ...] = ()
    working: EditorTables | None = None
    result_names: tuple[str, ...] = ()

    @property
    def outputs(self) -> tuple[str, ...]:
        names = [s.qualified for s in self.sources] + [q.qualified_table for q in self.queries]
        return tuple(names[i] for i in self.selected)


@dataclass(frozen=True)
class BatchResult:
    tables: list
    outputs: tuple[str, ...]
    stderr: tuple[str, ...]


class SqlResolver(Protocol):
    def resolve_query(self, sql, available): ...
    def resolve_inputs(self, references, available): ...
    def query_references(self, sql): ...
    def task_query(self, sql, available): ...
    def evaluate(self, query, frames, cancel): ...


class RenameGuard(Protocol):
    def guard(self) -> AbstractContextManager: ...


class SqlDefinitions(Protocol):
    renames: RenameGuard

    def workspace_sources(self): ...
    def sql_presets(self): ...
    def save_sql_preset(self, preset): ...


class SqlWorkspace(Protocol):
    def can_transform_sql(self, text): ...
    def get_preset(self, preset_id): ...
    def capture_input(self, preset, cancel): ...
    def workspace_tables(self): ...


class SqlDependencies(Protocol):
    def read_arrow(self, path, schema, name, table_id): ...
    def working_arrow(self, table, sheet, *, cancel): ...
    def table_identity(self, path, name): ...
    def source_tables(self, path, *, include_views=False): ...


class SqlPresets:
    MAX_WORKERS = 4

    def __init__(self, service: SqlWorkspace, definitions: SqlDefinitions, catalog: WorkspaceCatalog,
                 files: SqlDependencies, resolver: SqlResolver):
        self.resolver = resolver
        self.service = service
        self.metadata = definitions
        self.catalog = catalog
        self.files = files
        self.recent = {}
        self._references = lru_cache(maxsize=4)(resolver.query_references)

    def definitions(self):
        return {p.id: p for p in self.metadata.sql_presets()}

    def discard_absent(self, tables):
        present = {t.name for t in tables if t.preset_id}
        self.recent = {key: src for key, src in self.recent.items() if src.qualified in present}

    @staticmethod
    def _available(tables, previous, presets):
        available = {s.parts: s for s in presets}
        for table in tables:
            if table.storage_mode == StorageMode.FILE:
                item = SqlSource(table.display_name, path=table.storage_key, schema=table.schema_name,
                                 table_id=table.table_id)
            elif table.origin:
                item = table.origin
            elif table.preset_id:
                item = SqlSource(table.display_name, table.preset_id)
            else:
                # Standalone results cannot be recreated from a same-named preset.
                available.pop((MEMORY_CATALOG, table.schema_name, table.display_name), None)
                continue
            available[item.parts] = item
        # An open edit keeps its captured IDs and arguments. A stale edit must
        # fail validation instead of silently switching to a namesake.
        available.update((s.parts, s) for s in previous)
        return available.values()

    @staticmethod
    def preset_bindings(inputs):
        # Bind the actual aliases, never the argument values or the editor's selection.
        return tuple(sorted({(s.table, s.preset_id) for s in inputs if s.preset_id}))

    def discover(self, sql, tables, previous=()):
        presets = (SqlSource(s.table_name, s.id) for s in self.metadata.workspace_sources())
        return self.resolver.resolve_query(sql, self._available(tables, previous, presets))[0]

    def analyze(self, sql):
        """Parse a draft without reading the live catalog or executing its expressions."""
        if not self.service.can_transform_sql(sql):
            return False, None
        try:
            return True, self._references(sql)
        except CdwError:
            return True, None

    def preview_inputs(self, sql, tables, sheets=(), previous=(), *, references=None):
        """Only collected inputs from this panel can be saved for automatic collection."""
        refs = self._references(sql) if references is None else references
        if not refs:
            return ()
        catalog = EditorTables(tables, sheets)
        sources = {s.parts: s for s in self._available(tables, (), ())}
        captured = {s.parts: s for s in previous}
        inputs = {}
        # Editing a definition may refer to private inputs which were never published.
        available = {s.parts: s for s in previous}
        available.update((t.parts, t) for t in catalog.available)
        for table in self.resolver.resolve_inputs(refs, tuple(available.values())):
            if isinstance(table, SqlSource):
                inputs[table.parts] = table
                continue
            source = sources.get(table.parts)
            sheet = catalog.sheet_for(table)
            if isinstance(table, EditorSheet) or not source or (sheet and sheet.grid.dirty):
                raise CdwError(ErrorCode.INVALID_QUERY, tr("plan.transient").format(name=table.name))
            if (sheet and source.preset_id and (source.table, source.preset_id) not in sheet.preset_inputs):
                raise CdwError(ErrorCode.INVALID_QUERY, tr("session.source_changed"))
            original = captured.get(source.parts, source)
            if (original.preset_id != source.preset_id or
                    original.table_id and original.table_id != source.table_id):
                raise CdwError(ErrorCode.INVALID_QUERY, tr("session.source_changed"))
            inputs[source.parts] = original
        return tuple(inputs.values())

    @staticmethod
    def _check_sheets(refs, tables, sheets):
        short = {table for catalog, schema, table in refs if not catalog and not schema}
        if not short:
            return
        originals = {t.quoted_name: t for t in tables}
        for sheet in sheets:
            if sheet.name.casefold() in short:
                snap = sheet.snapshot
                table = originals.get(snap.editable_table)
                if (sheet.grid.dirty or not snap.whole_table or sheet.name != snap.title or not table
                        or (table.preset_id and (table.display_name, table.preset_id) not in sheet.preset_inputs)
                        or (sheet.preset_inputs and not table.preset_id)):
                    raise CdwError(ErrorCode.INVALID_QUERY, tr("plan.transient").format(name=sheet.name))

    def persistent_inputs(self, sql, tables, sheets, previous=()):
        self._check_sheets(self._references(sql), tables, sheets)
        return self.discover(sql, tables, previous)

    def task_plan(self, sql, tables, sheets=(), previous=()):
        inputs = self.persistent_inputs(sql, tables, sheets, previous)
        return self.plan_from_inputs(sql, inputs)

    def plan_from_inputs(self, sql, inputs):
        sources, query = self.resolver.task_query(sql, inputs)
        if not sources:
            raise CdwError(ErrorCode.INVALID_QUERY, tr("plan.needs_source"))
        name = unique_name("sql", (s.alias for s in sources))
        step = dict(kind="sql", input=sources[0].alias, name=name, sql=query)
        return TaskPlan(sources, (step,))

    def save(self, preset):
        preset = preset_for_registration(preset)
        has_files = any(s.path for s in preset.sources)
        with self.metadata.renames.guard() if has_files else nullcontext():
            if has_files:
                sources = bind_file_sources(preset.sources, lambda path: self.files.source_tables(path, include_views=True))
                preset = replace(preset, sources=sources)
            definitions = self.definitions()
            definitions[preset.id] = preset
            self.plan((SqlSource(preset.table_name, preset.id),), definitions)
            return self.metadata.save_sql_preset(preset)

    def plan(self, selections, definitions=None):
        """Deduplicate shared inputs and order derived tables after their dependencies."""
        definitions = self.definitions() if definitions is None else definitions
        active, sources, queries = set(), {}, {}

        def visit(item):
            if item.preset_id in active:
                raise CdwError(ErrorCode.INVALID_PRESET, tr("sqlpreset.cycle").format(name=item.table))
            if item in sources or item in queries:
                return
            query = definitions.get(item.preset_id)
            if query is None:
                sources[item] = None
                return
            active.add(query.id)
            inputs, bound = self.resolver.resolve_query(query.sql, query.sources)
            for child in inputs:
                visit(child)
            active.remove(query.id)
            queries[item] = replace(query, table_name=item.table, sql=bound, sources=inputs)

        # Aliases are local to each query. Two presets may use the same alias for
        # different files or use the same command with different arguments.
        requested = tuple(dict.fromkeys(selections))
        for item in requested:
            visit(item)
        positions = {item: i for i, item in enumerate((*sources, *queries))}
        dependencies = tuple(tuple(positions[src] for src in query.sources) for query in queries.values())
        plan = CollectionPlan(tuple(sources), tuple(queries.values()),
                              tuple(positions[item] for item in requested), dependencies)
        self.validate(plan)
        return plan

    def validate(self, plan):
        for name in plan.result_names:
            check_table(name)
        if plan.result_names and len(plan.result_names) != len(plan.selected):
            raise CdwError(ErrorCode.INVALID_PRESET)

    def _capture(self, preset, cancel):
        try:
            return self.service.capture_input(preset, cancel)
        except CdwError as exc:
            raise CdwError(exc.code, f"{preset.table_name} · {exc.details or exc}") from exc

    def _reuse(self, name, workspace, cancel):
        # An explicit choice identifies one exact table, including in-progress edits.
        source = next((t for t in workspace.available if t.name == name), None)
        if source is None or getattr(source, "storage_mode", None) == StorageMode.FILE:
            raise CdwError(ErrorCode.NOT_FOUND, name)
        return self.files.working_arrow(source, workspace.sheet_for(source), cancel=cancel)

    def run(self, plan, reuse=None, *, cancel=None, progress=None):
        self.validate(plan)
        reuse = reuse or {}
        cancel = cancel or Event()
        frames, units, commands, messages = {}, {}, {}, []
        inputs = (*plan.sources, *plan.queries)
        selected = [inputs[i] for i in plan.selected]
        requested = plan.result_names or tuple(item.table_name if isinstance(item, SqlPreset)
                                               else item.workspace_name or item.table for item in selected)
        workspace = plan.working
        if reuse and workspace is None:
            workspace = EditorTables(tuple(self.service.workspace_tables()), ())

        def check():
            if cancel.is_set():
                raise CdwError(ErrorCode.CANCELLED)

        def report(identifier, message, completed):
            if progress and completed < total:
                progress(Progress(identifier, RunState.RUNNING, message, completed * 100 // total))

        check()
        total = sum(i not in reuse for i in range(len(plan.sources))) + len(plan.queries)
        report("", tr("busy.collect"), 0)
        completed = 0
        for slot, item in enumerate(plan.sources):
            check()
            if slot in reuse:
                frames[slot] = self._reuse(reuse[slot], workspace, cancel)
            elif item.path:
                frames[slot] = self.files.read_arrow(item.path, item.schema, item.table, item.table_id)
                completed += 1
                report("", item.table, completed)
            else:
                commands[slot] = self.service.get_preset(item.preset_id).bind(
                    dict(item.parameters), item.table, extra_arguments=item.extra_arguments)
        if commands:
            with ThreadPoolExecutor(max_workers=min(self.MAX_WORKERS, len(commands)), thread_name_prefix="cdw-batch") as pool:
                futures = {pool.submit(self._capture, preset, cancel): src for src, preset in commands.items()}
                try:
                    for future in as_completed(futures):
                        slot = futures.pop(future)
                        source = plan.sources[slot]
                        result, frames[slot], units[slot] = future.result()
                        if result.stderr:
                            messages.append(f"{source.table}\n{result.stderr}")
                        completed += 1
                        report(result.run_id, source.table, completed)
                except Exception:
                    for future in futures:
                        future.cancel()
                    cancel.set()
                    raise
        last_use = {slot: i for i, dependencies in enumerate(plan.dependencies, 1) for slot in dependencies}
        for index, query in enumerate(plan.queries, 1):
            check()
            report(query.id, f'{tr("busy.query")} ({index}/{len(plan.queries)})', completed)
            dependencies = plan.dependencies[index - 1]
            local = {src.parts: frames[slot] for src, slot in zip(query.sources, dependencies, strict=True)}
            frames[len(plan.sources) + index - 1] = self.resolver.evaluate(query, local, cancel)
            del local
            for slot in dependencies:
                if last_use[slot] == index and slot not in plan.selected:
                    del frames[slot]
            completed += 1
            report(query.id, query.table_name, completed)
        check()
        with self.catalog.allocate(requested, plan.occupied) as names:
            outputs = []
            for name, item, slot in zip(names, selected, plan.selected, strict=True):
                src = SqlSource(item.table_name, item.id) if isinstance(item, SqlPreset) else item
                outputs.append((name, src, frames[slot], units.get(slot, ())))
            self.catalog.publish(outputs, cancel)
            for name, src, *_ in outputs:
                if src.preset_id:
                    recent = replace(src, table=name)
                    self.recent[recent.parts] = recent
        result = BatchResult(self.service.workspace_tables(), tuple(map(source_table_name, names)), tuple(messages))
        if progress:
            progress(Progress("", RunState.SUCCEEDED, tr("sqlpreset.complete").format(count=len(names)), 100))
        return result
