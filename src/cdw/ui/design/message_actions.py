"""Action labels and consequences for CDW confirmation dialogs."""

from dataclasses import dataclass

from cdw.i18n import tr
from cdw.ui.design.icons import IconName


@dataclass(frozen=True)
class Confirmation:
    title: str
    label: str
    icon: IconName
    destructive: bool = False
    cancel: str = tr("common.cancel")


class MessageAction:
    DISCARD = Confirmation(tr("alert.discard_title"), tr("alert.discard"), IconName.DELETE,
                           destructive=True, cancel=tr("alert.continue"))
    LOAD_SQL = Confirmation(tr("alert.load_sql_title"), tr("alert.load"), IconName.DOCUMENT,
                            destructive=True, cancel=tr("alert.continue"))
    SAVE_STEPS = Confirmation(tr("alert.save_steps_title"), tr("alert.save_steps"), IconName.SAVE,
                              destructive=True, cancel=tr("alert.continue"))
    MAKE_TASK = Confirmation(tr("plan.make_task"), tr("plan.make_task"), IconName.ADD)
    SAVE_TASK = Confirmation(tr("alert.save_task_title"), tr("alert.save_task"), IconName.SAVE)
    REPLACE_CHANGED = Confirmation(tr("upload.conflict_title"), tr("alert.replace"), IconName.REPLACE,
                                   destructive=True)
    REPLACE_TABLE = Confirmation(tr("alert.replace_table_title"), tr("alert.replace"), IconName.REPLACE,
                                 destructive=True)
    REPLACE_COLUMNS = Confirmation(tr("alert.replace_columns_title"), tr("alert.replace"), IconName.REPLACE,
                                   destructive=True)
    TRIM_HISTORY = Confirmation(tr("history.limit"), tr("alert.apply"), IconName.CHECK, destructive=True)
    APPLY_CHANGES = Confirmation(tr("alert.changes_title"), tr("alert.apply"), IconName.CHECK, destructive=True)
    UPLOAD = Confirmation(tr("alert.upload_title"), tr("dbfile.upload"), IconName.DATABASE)
    DELETE_ENVIRONMENT = Confirmation(tr("execution.title"), tr("common.delete"), IconName.DELETE, destructive=True)
    DELETE_TASK = Confirmation(tr("alert.delete_task"), tr("common.delete"), IconName.DELETE, destructive=True)
    DELETE_SCHEDULE = Confirmation(tr("alert.delete_schedule"), tr("common.delete"), IconName.DELETE, destructive=True)
    APPLY_SCHEMA = Confirmation(tr("schema.change_title"), tr("schema.apply"), IconName.CHECK,
                                cancel=tr("alert.continue"))
    DROP_COLUMNS = Confirmation(tr("schema.drop_title"), tr("sheet.drop"), IconName.DELETE,
                                destructive=True, cancel=tr("alert.continue"))
    DELETE_TABLE = Confirmation(tr("alert.delete_table"), tr("common.delete"), IconName.DELETE, destructive=True)
    DELETE_PRESET = Confirmation(tr("alert.delete_preset"), tr("common.delete"), IconName.DELETE, destructive=True)
    STOP = Confirmation(tr("alert.stop_title"), tr("alert.stop"), IconName.STOP, destructive=True)
    OVERWRITE = Confirmation(tr("alert.overwrite_title"), tr("alert.overwrite"), IconName.SAVE, destructive=True)
    OPEN_FOLDER = Confirmation(tr("alert.open_title"), tr("alert.open"), IconName.FOLDER)
    CREATE_FOLDER = Confirmation(tr("alert.create_title"), tr("alert.create"), IconName.FOLDER)
