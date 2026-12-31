"""Confirm exactly which catalog objects will be removed."""
from cdw.i18n import tr
from cdw.ui.design.message_actions import MessageAction
from cdw.ui.design.spec import TextRole
from cdw.ui.option_form import OptionForm, OptionValue
from cdw.ui.widgets import CdwAlertDialog, CdwLabel, CdwWidget


class CatalogDeleteDialog(CdwAlertDialog):
    def __init__(self, parent, *, table=None, preset=None, path=None, references=()):
        action = MessageAction.DELETE_TABLE if table else MessageAction.DELETE_PRESET
        super().__init__(parent, theme=parent.theme, action=action)
        body = CdwWidget(theme=self.theme)
        self.form = OptionForm(body, theme=self.theme)
        self.form_scroll.setWidget(body)
        self.table = table
        self.preset = preset
        if path:
            self._value(tr("dbfile.file"), path)
        if table:
            self._value(tr("ui.pages.sql.text.tables"), table)
        if preset:
            self._value(tr("common.preset"), preset)
        if path:
            self._note(tr("data.drop_original"), TextRole.ERROR)
        elif preset and not references:
            self._note(tr("preset.keep_tables"), TextRole.MUTED)
        if references:
            self.form.add_section(tr("preset.in_use"))
            for kind, label in (("task", tr("pages.tasks.title")), ("sql", tr("sqlpreset.title"))):
                names = [name for key, name in references if key == kind]
                if names:
                    self._value(label, "\n".join(names))
            self._note(tr("preset.blocked"), TextRole.MUTED)
        self.submit_button.setEnabled(bool(table or (preset and not references)))

    def _value(self, label, text):
        self.form.addRow(label, OptionValue(text, theme=self.theme))

    def _note(self, text, role):
        note = CdwLabel(text, role=role, theme=self.theme)
        note.setWordWrap(True)
        self.form.addRow(note)
