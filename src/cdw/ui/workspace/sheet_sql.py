"""Keep SQL drafts, cursor position and the submitted query with their sheet."""
from cdw.i18n import tr
from cdw.ui.result_tabs import ResultTab
from cdw.ui.schema_editor import SchemaEditor
from cdw.ui.workspace.drafts import SqlBuffer


class SheetSqlSession:
    def __init__(self, page):
        self.page = page
        self.owner = None
        self.submitted_from = None
        self.switching = False
        self.empty = SqlBuffer(page, page.sql_editor)

    @property
    def active(self):
        return self.empty if self.owner is None else self.owner.sql_buffer

    def switch(self):
        page = self.page
        owner = page.result_tabs.currentWidget()
        if owner is self.owner:
            return
        self.switching = True
        try:
            self._activate(owner)
        finally:
            self.switching = False
        page.drafts.changed()
        page._sync_catalog()
        page._update_helpers()

    def _activate(self, owner):
        page = self.page
        editor, panel = page.sql_editor, page.sql_panel
        old = self.owner
        previous = self.active
        previous.capture(page)
        if not isinstance(old, SchemaEditor):
            page.drafts.remember(editor.toPlainText())
        if owner is None and not isinstance(old, SchemaEditor):
            # Keep the last data query available even after its sheet is closed.
            self.empty.restore(previous.state())
            self.empty.preset, self.empty.chain = previous.preset, previous.chain
        self.owner = owner
        prop = page.properties
        new_tab = owner is not None and not hasattr(owner, "sql_buffer")
        if new_tab:
            sql = owner.snapshot.editor_sql if isinstance(owner, ResultTab) else ""
            owner.sql_buffer = SqlBuffer(owner, editor, sql)
            if sql and old is self.submitted_from and previous.document.toPlainText() == sql:
                owner.sql_buffer.preset, owner.sql_buffer.chain = previous.preset, previous.chain
                owner.sql_buffer.position, owner.sql_buffer.anchor = previous.position, previous.anchor
                owner.sql_buffer.vertical, owner.sql_buffer.horizontal = previous.vertical, previous.horizontal
        panel.actions.setVisible(not prop)
        page.save_sql_button.setVisible(not prop)
        page.sql_mode.setVisible(bool(prop))
        editor.setAccessibleDescription(tr("schema.ddl_hint") if prop else page.TEXT["sql_hint"])
        self.active.activate(page)
        if (new_tab and old is self.submitted_from and isinstance(old, ResultTab)
                and isinstance(owner, ResultTab) and owner.snapshot.editor_sql and not old.snapshot.sheet):
            previous.reset_query(old.snapshot.editor_sql)
