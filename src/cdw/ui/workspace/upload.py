"""Upload a frozen sheet selection and resolve concurrent destination changes."""
from dataclasses import dataclass, replace

from qtpy.QtWidgets import QDialog

from cdw.domain.plans import SheetUpload, UploadConflict
from cdw.domain.sheets import Grid
from cdw.domain.workspace import QuerySnapshot
from cdw.i18n import tr
from cdw.ui.controller import Operation
from cdw.ui.database_dialogs import SaveDatabaseDialog
from cdw.ui.design.icons import IconName
from cdw.ui.widgets import CdwMessageBox


@dataclass(frozen=True)
class UploadRetry:
    snapshot: QuerySnapshot
    grid: Grid | None
    indices: tuple[int, ...] | None
    upload: SheetUpload


class SheetUploader:
    def __init__(self, section):
        self.section = section
        self.controller = section.controller

    def choose(self):
        pane = self.section.result_tabs.current_pane()
        if pane is None or self.controller.busy:
            return
        if pane.editing:
            pane.view.itemDelegate().commit_active()
        dialog = SaveDatabaseDialog(self.controller.service, self.section, theme=self.section.theme, pane=pane)
        if dialog.exec():
            upload, snapshot, grid = dialog.upload, pane.snapshot, pane.output_grid()
            indices = None if upload.changes_only else pane.proxy.selection()
            self.submit(snapshot, grid, indices, upload)
        dialog.deleteLater()

    def submit(self, snapshot, grid, indices, upload):
        service = self.controller.service

        def save():
            try:
                return service.upload_sheet(snapshot, grid, indices, upload)
            except UploadConflict as conflict:
                return UploadRetry(snapshot, grid, indices, replace(upload, expected=conflict.current))

        if self.controller.submit(Operation.SAVE_DATABASE, save):
            self.section.log.emit(tr("ui.pages.sql.text.working"))

    def resolve(self, retry):
        target = retry.upload.target
        snapshot = retry.snapshot
        box = CdwMessageBox(self.section, action=CdwMessageBox.Action.REPLACE_CHANGED)
        box.setText(tr("upload.conflict_body").format(name=target.table) + "\n" + target.path)
        inspect = None
        if snapshot.upload_file == target.path and snapshot.upload_table == target.table:
            inspect = box.buttons.add_action(tr("upload.open_latest"), box.buttons.ButtonRole.ActionRole,
                                             icon=IconName.REFRESH)
            inspect.clicked.connect(lambda: box.done(2))
        try:
            choice = box.exec()
            if choice == 2 and inspect:
                if snapshot.origin:
                    service = self.controller.service
                    source = replace(snapshot.origin, workspace_name="")
                    plan = service.sql_presets.plan((source,))
                    names = tuple(p.label for p in self.section.result_tabs.retained() if not p.source)
                    self.controller.collect_many(replace(plan, occupied=names), {})
                else:
                    self.controller.query(None, f"SELECT * FROM {snapshot.editable_table}")
            elif choice == QDialog.Accepted:
                self.submit(snapshot, retry.grid, retry.indices, retry.upload)
            else:
                self.section.log.emit(tr("upload.conflict"))
        finally:
            box.deleteLater()
