"""Opt-in workspace metadata. Never serialize rows, bound command arguments or edit history."""
import json
from pathlib import Path

from qtpy.QtCore import Qt

from cdw.domain.contracts import CdwError
from cdw.domain.filtering import ColumnFilter, FilterOperator, compile_filter
from cdw.domain.sql_presets import SqlSource
from cdw.domain.workspace import QuerySnapshot
from cdw.i18n import tr
from cdw.ui.controller import Operation
from cdw.ui.result_table import ordered_rows
from cdw.ui.result_tabs import PendingTab, ResultTab
from cdw.ui.workspace.drafts import SqlBuffer
from cdw.ui.widgets import CdwButton, CdwLabel, CdwVBoxLayout


def _view_state(pane):
    proxy = pane.proxy
    filters = []
    for i in range(proxy.columnCount()):
        spec = proxy.filter_for(i)
        if spec.active:
            keys = None if spec.selected_keys is None else list(spec.selected_keys)
            filters.append((i, spec.operator.value, spec.first, spec.second, keys))
    return dict(columns=proxy.result.columns, types=proxy.result.types,
                widths=[pane.view.columnWidth(i) for i in range(proxy.columnCount())],
                sort=[(i, order == Qt.DescendingOrder) for i, order in proxy.sort_levels],
                filters=filters)


def _view_specs(result, record):
    if tuple(record["columns"]) != result.columns or tuple(record["types"]) != result.types:
        return None
    orders = {i: Qt.DescendingOrder if desc else Qt.AscendingOrder for i, desc in record["sort"]}
    filters = {i: ColumnFilter(FilterOperator(op), first, second,
                               None if keys is None else frozenset(map(tuple, keys)))
               for i, op, first, second, keys in record["filters"]}
    if any(not 0 <= i < len(result.columns) for i in (*orders, *filters)):
        return None
    predicates = {i: compile_filter(result.kinds[i], spec) for i, spec in filters.items()}
    return orders, filters, predicates


def _validate_state(state):
    def sizes(values):
        return isinstance(values, list) and all(type(n) is int and 0 <= n < 2**31 for n in values)

    if not (all(sizes(state[k]) for k in ("panel", "split", "catalog", "sections"))
            and isinstance(state["files"], list) and all(isinstance(s, str) for s in state["files"])
            and isinstance(state["tabs"], list) and isinstance(state["active"], int)):
        raise ValueError()
    if not isinstance(state["copies"], list) or not all(
            isinstance(r, dict) and all(isinstance(r[k], str) for k in ("table", "path", "schema", "id", "name"))
            for r in state["copies"]):
        raise ValueError()
    for record in state["tabs"] or [state["empty"]]:
        if not (isinstance(record["sql"], str) and sizes([record[k] for k in
                ("position", "anchor", "vertical", "horizontal")])):
            raise ValueError()
        if not state["tabs"]:
            continue
        if record.get("file") or record.get("properties"):
            if not isinstance(record["file"], str) or not isinstance(record["table"], str):
                raise ValueError()
        if not record.get("properties"):
            if not (isinstance(record["executed"], str) and isinstance(record["key"], str)
                    and isinstance(record["editor"], bool) and isinstance(record["inputs"], list)
                    and all(isinstance(pair, list) and len(pair) == 2 and all(isinstance(v, str) for v in pair)
                            for pair in record["inputs"])
                    and isinstance(record["title"], str) and sizes(record["widths"])
                    and all(isinstance(record[k], list) for k in ("columns", "types", "filters", "sort"))):
                raise ValueError()
            if record.get("preset") and not isinstance(record["alias"], str):
                raise ValueError()


def _read_tables(service, state):
    # Reopen only existing files and direct table views from the live catalog.
    # No saved editor text is ever executed here.
    links, loaded, failures = {}, {}, []
    for path in state["files"]:
        try:
            if not Path(path).is_file():
                raise FileNotFoundError(path)
            name, readonly = service.attach_database(path)
            links[name] = readonly
        except (OSError, CdwError, ValueError):
            failures.append(path)
    tables = service.workspace_tables()
    # Reconstruct file-backed working copies only for explicitly restored connections.
    for record in state["copies"]:
        try:
            origin = SqlSource(record["table"], path=record["path"], schema=record["schema"],
                               table_id=record["id"], workspace_name=record["name"])
            if origin.path not in links:
                continue
            batch = service.sql_presets.run(service.sql_presets.plan((origin,)))
            tables = batch.tables
        except (OSError, CdwError, ValueError, TypeError, KeyError):
            failures.append(record["path"])
    catalog = {t.display_name: t for t in tables if t.origin}
    for i, tab in enumerate(state["tabs"]):
        if not tab.get("file"):
            continue
        try:
            path, name = tab["file"], tab["table"]
            if tab.get("properties"):
                if not Path(path).is_file():
                    raise FileNotFoundError(path)
                loaded[i] = service.table_schema(path, name, allow_unmanaged=True)
            else:
                table = catalog[tab["title"]]
                sql = f"SELECT * FROM {table.name};"
                if tab["editor"]:
                    snapshot = service.run_editor_sql(None, sql, sheets=())
                else:
                    snapshot = service.query_workspace(None, sql)
                loaded[i] = (snapshot, None)
                specs = _view_specs(snapshot.result, tab)
                if specs:
                    orders, filters, predicates = specs
                    if orders or filters:
                        loaded[i] = (snapshot, ordered_rows(snapshot.result, filters, predicates, orders, {}))
        except (OSError, CdwError, ValueError, TypeError, KeyError, IndexError):
            failures.append(tab["file"])
    return links, tables, loaded, failures


class WorkspaceSession:
    def __init__(self, page):
        self.page = page
        self.settings = page.drafts.settings
        self.enabled = self.settings.value("workspace/restore", False, type=bool)
        self.resuming = None
        self.loading = None
        page.controller.completed.connect(self._completed)
        page.controller.failed.connect(self._failed)

    def toggle(self, enabled):
        self.enabled = enabled
        self.settings.setValue("workspace/restore", enabled)
        if not enabled:
            self.settings.remove("workspace/state")
        self.settings.sync()

    def _record(self, tab, label):
        if isinstance(tab, PendingTab):
            record = tab.record.copy()
        elif isinstance(tab, ResultTab):
            snapshot = tab.snapshot
            record = dict(title=label, key=tab.sheet_key, executed=snapshot.executed_sql,
                          editor=snapshot.from_editor, inputs=snapshot.sheet_inputs, **_view_state(tab))
            # Only an exact, unmodified full-table read can use automatic reconnect.
            table = next((t for t in self.page.table_tree.tables
                          if snapshot.editable_table in (t.name, t.quoted_name)), None)
            direct = not snapshot.from_editor or (table and snapshot.executed_sql.strip().rstrip(";") in
                     (f"SELECT * FROM {table.name}", f"SELECT * FROM {table.quoted_name}"))
            if snapshot.sheet and not snapshot.created_at:
                record["blank"] = True
            elif direct and snapshot.whole_table and table and table.origin:
                record.update(file=table.origin.path, table=table.origin.table)
            elif direct and snapshot.whole_table and snapshot.editable_table and hasattr(tab, "preset_id"):
                record.update(preset=tab.preset_id, alias=tab.source_alias)
        elif tab.original:
            record = dict(properties=True, file=tab.path_edit.text(), table=tab.original.name)
        else:
            return None
        return dict(record, **tab.sql_buffer.state())

    def save(self):
        if not self.enabled or self.loading is not None:
            return
        page = self.page
        tabs = page.result_tabs
        page.sheet_sql.active.capture(page)
        records, active = [], 0
        for i in range(tabs.count()):
            record = self._record(tabs.widget(i), tabs.tabBar().tabData(i))
            if record:
                if i == tabs.currentIndex():
                    active = len(records)
                records.append(record)
        copies = [dict(table=t.origin.table, path=t.origin.path, schema=t.origin.schema,
                       id=t.origin.table_id, name=t.display_name) for t in page.table_tree.tables
                  if t.origin and t.origin.path in page.schema_tree.linked_files]
        state = dict(tabs=records, active=active, files=list(page.schema_tree.linked_files), copies=copies,
                     sections=page.sidebar.panes.sizes(),
                     empty=None if records else page.sheet_sql.empty.state(), panel=page.workspace_split.sizes(),
                     split=page.query_split.sizes(), catalog=[page.schema_tree.columnWidth(i)
                                                            for i in range(page.schema_tree.columnCount())])
        self.settings.setValue("workspace/state", json.dumps(state, ensure_ascii=False))
        self.settings.sync()

    def start(self):
        if not self.enabled or not self.settings.contains("workspace/state"):
            return False
        try:
            state = json.loads(self.settings.value("workspace/state"))
            _validate_state(state)
        except (KeyError, TypeError, ValueError):
            self.page.log(tr("session.failed"))
            return False
        self.loading = state
        service = self.page.service
        return self.page.controller.submit(Operation.RESTORE, lambda: _read_tables(service, state))

    def finish(self, value):
        page, state = self.page, self.loading
        self.loading = None
        links, tables, loaded, failures = value
        page.schema_tree.linked_files.update(links)
        page.tables.refresh(tables)
        tabs = page.result_tabs
        active = None
        if not state["tabs"]:
            page.sheet_sql.empty.restore(state["empty"])
            page.sheet_sql.empty.activate(page)
        for i, record in enumerate(state["tabs"]):
            if record.get("properties"):
                if i not in loaded:
                    continue
                tab = page.open_schema(record["file"], record["table"], definition=loaded[i])
            elif i in loaded:
                snapshot, order = loaded[i]
                tab = tabs.add_snapshot(snapshot)
                self._rename(tab, record["title"])
                if order:
                    tab.proxy.install(order)
                self._widths(tab, record)
            elif record.get("blank"):
                tab = tabs.new_sheet()
                self._rename(tab, record["title"])
                self._widths(tab, record)
            else:
                tab = self._pending(record)
            if isinstance(tab, ResultTab):
                tab.sheet_key = record["key"]
            tab.sql_buffer.restore(record)
            tab.sql_buffer.activate(page)
            if i == state["active"]:
                active = tab
        if active:
            tabs.setCurrentWidget(active)
        for i, width in enumerate(state["catalog"]):
            page.schema_tree.setColumnWidth(i, width)
        for splitter, sizes in ((page.workspace_split, state["panel"]), (page.query_split, state["split"]),
                                (page.sidebar.panes, state["sections"])):
            if len(sizes) == 2 and sum(sizes):
                splitter.setSizes(sizes)
        page.tables.sync()
        if failures:
            page.log(tr("session.failed"))

    def _pending(self, record):
        page = self.page
        tab = PendingTab(theme=page.theme)
        tab.record = record
        tab.sql_buffer = SqlBuffer(tab, page.sql_editor)
        layout = CdwVBoxLayout(tab, theme=page.theme)
        preset = page.schema_tree.preset_items.get(record.get("preset"))
        if record.get("preset") and not preset:
            button = CdwLabel(tr("session.missing_preset"), theme=page.theme)
        elif preset:
            button = CdwButton(tr("session.collect"), theme=page.theme)
            button.clicked.connect(lambda: self._collect(tab))
        elif record["executed"].strip():
            button = CdwButton(tr("session.reload"), theme=page.theme)
            button.clicked.connect(lambda: self._reload(tab))
        else:
            button = CdwLabel(tr("session.wait"), theme=page.theme)
        layout.addWidget(button, 0, Qt.AlignCenter)
        page.result_tabs.add_pending(tab, record["title"])
        return tab

    def _reload(self, tab):
        page = self.page
        if page.controller.busy or page.result_tabs.currentWidget() is not tab:
            return
        sql = tab.record["executed"]
        try:
            page.result_tabs.editor_sheets(tab.record["inputs"])
            sheets = page.result_tabs.sql_tables()
        except CdwError as error:
            page.log(error.details)
            return
        if not page.service.can_transform_sql(sql):
            page.log(tr("session.failed"))
            return
        if page.controller.run_editor_sql(None, sql, sheets):
            self.resuming = tab

    def _collect(self, tab):
        page = self.page
        tree = page.schema_tree
        item = tree.preset_items.get(tab.record["preset"])
        if item and not page.controller.busy:
            tree.select_only(item)
            page.collect(configure=True, table_name=tab.record["alias"])
            if page.controller.busy:
                self.resuming = tab

    def _failed(self, operation, _error):
        self.resuming = None
        if operation == Operation.RESTORE:
            self.loading = None
            self.page.controller.context()

    def _rename(self, pane, name):
        tabs = self.page.result_tabs
        i = tabs.indexOf(pane)
        if hasattr(pane, "label"):
            pane.label = name
        tabs.tabBar().setTabData(i, name)
        tabs.setTabText(i, name.replace("&", "&&"))
        tabs.pendingChanged.emit()

    @staticmethod
    def _widths(pane, record):
        if tuple(record["columns"]) == pane.proxy.result.columns:
            for i, width in enumerate(record["widths"]):
                pane.view.setColumnWidth(i, width)

    def _completed(self, operation, value):
        if operation != Operation.QUERY:
            return
        pending, self.resuming = self.resuming, None
        if not isinstance(value, QuerySnapshot):
            return
        tabs = self.page.result_tabs
        pane = tabs.current_pane()
        if not pane:
            return
        if value.whole_table and value.editable_table and not value.editable_file:
            for table in self.page.table_tree.tables:
                if not table.preset_id:
                    continue
                if value.editable_table in (table.name, table.quoted_name):
                    pane.preset_id, pane.source_alias = table.preset_id, table.display_name
                    break
        if not pending or tabs.indexOf(pending) < 0:
            return
        record = pending.record
        if record.get("preset"):
            if (getattr(pane, "preset_id", None), getattr(pane, "source_alias", None)) != (
                    record["preset"], record["alias"]):
                # The user collected into another table. Leave the original tab pending.
                return
        elif value.executed_sql != record["executed"]:
            return
        pane.sheet_key = record["key"]
        # A replay replaces only the result. Keep the pending draft and undo history.
        pane.sql_buffer.document.deleteLater()
        pane.sql_buffer = pending.sql_buffer
        pane.sql_buffer.document.setParent(pane)
        pane.sql_buffer.activate(self.page)
        tabs.tabBar().moveTab(tabs.indexOf(pane), tabs.indexOf(pending))
        tabs.remove_pending(pending)
        self._rename(pane, record["title"])
        self._widths(pane, record)
        try:
            specs = _view_specs(pane.proxy.result, record)
            if specs and (specs[0] or specs[1]):
                pane.proxy._set_order(*specs)
        except (TypeError, ValueError, IndexError, KeyError):
            self.page.log(tr("session.failed"))
        tabs.pendingChanged.emit()
