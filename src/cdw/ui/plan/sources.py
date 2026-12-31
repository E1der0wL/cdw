"""Selection and parameter binding for a task source."""
from cdw.domain.plans import PlanSource
from cdw.domain.sql_names import unique_name, valid_name
from cdw.i18n import tr
from cdw.ui.database_dialogs import TaskSourceDialog
from cdw.ui.parameters import add_parameter_row
from cdw.ui.widgets import CdwLineEdit


class SourcePicker(TaskSourceDialog):
    def __init__(self, application, old, parent, *, taken=()):
        super().__init__(application, parent, theme=parent.theme)
        self.taken = set(taken)
        self._list_tables = application.source_tables
        self.setWindowTitle(tr("plan.sources"))
        self.submit_button.setText(tr("plan.apply"))
        self.alias_edit = CdwLineEdit(old.alias if old else "", theme=self.theme)
        self.alias_edit.setPlaceholderText(tr("plan.alias_placeholder"))
        add_parameter_row(self.form, tr("plan.alias"), self.alias_edit)
        if old and old.preset_id:
            self.source_combo.setCurrentIndex(0)
            self.preset_combo.setCurrentIndex(self.preset_combo.findData(old.preset_id))
            self._parameters(values=dict(old.parameters), extra_arguments=old.extra_arguments)
        elif old:
            self.source_combo.setCurrentIndex(1)
            self.path_edit.setText(old.path)
            self._tables(selected=(old.schema, old.table), table_id=old.table_id)

    def _run(self):
        alias = self.alias_edit.text().strip()
        if alias and (not valid_name(alias) or alias in self.taken):
            self.feedback.setText(tr("plan.duplicate") if alias in self.taken else tr("sql.invalid_name"))
            self.alias_edit.setFocus()
            return
        super()._run()

    def selected(self):
        alias = self.alias_edit.text().strip()
        if "preset_id" in self.source:
            name = self.preset_combo.currentText().removesuffix(" · SQL")
            return PlanSource(alias or unique_name(name, self.taken),
                              preset_id=self.source["preset_id"],
                              parameters=tuple(self.source.get("parameters", {}).items()),
                              extra_arguments=self.source.get("extra_arguments", ()))
        schema, table = self.source["table"]
        return PlanSource(alias or unique_name(table, self.taken, fallback="source_data"),
                          path=self.source["path"], schema=schema, table=table,
                          table_id=self.table_ids.get((schema, table), ""))
