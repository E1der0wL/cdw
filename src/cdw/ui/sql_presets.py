"""Workspace SQL registration and multi-source collection options."""
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

from qtpy.QtCore import Qt
from qtpy.QtWidgets import QApplication, QSizePolicy, QTreeWidgetItem

from cdw.domain.contracts import CdwError, checked_name
from cdw.domain.sql_names import MAX_NAME_LENGTH, unique_name
from cdw.domain.sql_presets import SqlPreset, check_table
from cdw.i18n import tr
from cdw.ui.context_menu import Command, bind_rows
from cdw.ui.design.icons import IconName
from cdw.ui.design.spec import DialogSize, LayoutRole, TextRole
from cdw.ui.option_form import OptionForm, OptionValue
from cdw.ui.parameters import ParameterFields, add_parameter_row
from cdw.ui.preset_inputs import InvalidCommandLine
from cdw.ui.result_actions import ResultActionDialog
from cdw.ui.widgets import (
    CdwCheckBox, CdwComboBox, CdwDivider, CdwHBoxLayout, CdwLabel, CdwLineEdit,
    CdwSectionHeading, CdwStackedWidget, CdwTreeWidget, CdwVBoxLayout, CdwWidget,
)


class CopyPresetDialog(ResultActionDialog):
    def __init__(self, page, original):
        super().__init__(tr("preset.copy"), page, theme=page.theme, compact_form=True, first_section=tr("common.preset"))
        self.original = original
        self.service = page.service
        tree = page.schema_tree
        names = {name.casefold() for _, name, *_ in tree.presets}
        suffix = "_copy"
        name = unique_name(original.name[:MAX_NAME_LENGTH - len(suffix)] + suffix, names)
        self.name = CdwLineEdit(name, theme=self.theme)
        self.form.addRow(tr("ui.preset_dialog.labels.name"), self.name)
        self.finish(tr("ui.preset_dialog.labels.save"), self._save, icon=IconName.CHECK)
        self.name.selectAll()

    def _save(self):
        try:
            name = checked_name(self.name.text().strip())
            copy = replace(self.original, id=str(uuid4()), name=name, table_name=name)
            save = self.service.sql_presets.save if isinstance(copy, SqlPreset) else self.service.save_preset
            self.saved = save(copy)
        except (CdwError, ValueError) as exc:
            self.feedback.setText(getattr(exc, "details", "") or str(exc))
            self.feedback.show()
            return
        self.accept()


class _SourceOptions(ResultActionDialog):
    def _source_rows(self, parent, sources, *, creating_task=False):
        self.registry = parent.service.sql_presets
        self.sources = sources
        self.remember = {}
        self.editors = {}
        if sources:
            if not creating_task:
                self.form.add_section(tr("plan.sources"))
            names = {key: name for key, name, *_ in parent.schema_tree.presets}
            for src in sources:
                if creating_task and src not in self.configurable:
                    continue
                label = src.path or names.get(src.preset_id, src.preset_id)
                if src.path or src.preset_id in parent.schema_tree.sql_presets:
                    self.form.addRow(src.workspace_name or src.table, OptionValue(label, theme=self.theme))
                    continue
                row = CdwWidget(theme=self.theme)
                line = CdwHBoxLayout(row, theme=self.theme)
                line.addWidget(OptionValue(label, theme=self.theme), 1)
                check = CdwCheckBox(tr("sqlpreset.args"), theme=self.theme)
                check.setAccessibleName(f"{src.table} · {tr('sqlpreset.args')}")
                line.addWidget(check)
                self.form.addRow(src.table, row)
                slot = CdwWidget(theme=self.theme)
                CdwVBoxLayout(slot, role=LayoutRole.FLUSH, theme=self.theme)
                self.form.addRow(slot)
                slot.hide()
                self.remember[src] = check
                check.toggled.connect(lambda enabled, s=src, w=slot: self._show_arguments(s, w, enabled))
                if not creating_task:
                    check.setChecked(bool(src.parameters or src.extra_arguments))

    def _show_arguments(self, src, slot, enabled):
        if enabled and src not in self.editors:
            preset = self.registry.service.get_preset(src.preset_id)
            current = self.registry.recent.get(src.parts)
            if src.parameters or src.extra_arguments or not current or current.preset_id != src.preset_id:
                current = src
            fields = ParameterFields(preset, dict(current.parameters), extra_arguments=current.extra_arguments,
                                     theme=self.theme)
            slot.layout().addWidget(fields)
            self.editors[src] = fields
        slot.setVisible(enabled)

    def _bound_sources(self, *, validate_defaults=False):
        sources = []
        for src in self.sources:
            if src in self.remember:
                values, extra = {}, ()
                if self.remember[src].isChecked():
                    values, extra, _ = self.editors[src].bind(src.table)
                elif validate_defaults:
                    try:
                        self.registry.service.get_preset(src.preset_id).bind()
                    except CdwError as exc:
                        raise ValueError(tr("plan.args_required").format(table=src.table)) from exc
                src = replace(src, parameters=tuple(values.items()), extra_arguments=extra)
            sources.append(src)
        return tuple(sources)


class TaskInputsDialog(_SourceOptions):
    def __init__(self, parent, sources, configurable):
        super().__init__(tr("plan.make_task"), parent, theme=parent.theme, first_section=tr("plan.sources"))
        self.configurable = configurable
        self._source_rows(parent, sources, creating_task=True)
        self.finish(tr("common.next"), self._submit, icon=IconName.CHECK)

    def _submit(self):
        try:
            self.bound = self._bound_sources(validate_defaults=True)
        except (CdwError, ValueError) as exc:
            self.feedback.setText(getattr(exc, "details", "") or str(exc))
            self.feedback.show()
            return
        self.accept()


class SqlPresetDialog(_SourceOptions):
    def __init__(self, parent, sql, sources, initial=None):
        super().__init__(tr("sqlpreset.edit") if initial else tr("sqlpreset.save"), parent,
                         theme=parent.theme, first_section=tr("sqlpreset.settings"))
        self.sql, self.initial = sql, initial
        self.name = CdwLineEdit(initial.name if initial else "", theme=self.theme)
        self.form.addRow(tr("ui.preset_dialog.labels.name"), self.name)
        self.copy = None
        if initial:
            self.copy = CdwCheckBox(theme=self.theme)
            self.form.addRow(tr("sqlpreset.copy"), self.copy)
        self._source_rows(parent, sources)
        self.finish(tr("ui.pages.sql.text.save_table"), self._save, icon=IconName.SAVE)

    def _save(self):
        try:
            original = self.initial if self.initial and not self.copy.isChecked() else None
            identifier = original.id if original else str(uuid4())
            sources = self._bound_sources()
            name = checked_name(self.name.text().strip())
            spec = SqlPreset(identifier, name, name,
                             self.sql, sources, edit_token=original.edit_token if original else None)
            self.saved = self.registry.save(spec)
        except (CdwError, ValueError) as exc:
            self.feedback.setText(getattr(exc, "details", "") or str(exc))
            self.feedback.show()
            return
        self.accept()


class SourceOptions(CdwWidget):
    def __init__(self, service, source, *, available, fixed, theme):
        super().__init__(theme=theme)
        self.source = source
        layout = CdwVBoxLayout(self, role=LayoutRole.FORM, theme=theme)
        form = OptionForm(theme=theme)
        form.add_section(tr("args.configure"))
        layout.addLayout(form)
        self.inputs = None
        self.fixed = fixed
        self.method = CdwComboBox(theme=theme)
        self.method.addItem(tr("sqlpreset.fresh"), "")
        preset = None if source.path else service.get_preset(source.preset_id)
        reserve = max([6, *(len(p.title) for p in preset.parameters)]) if preset else 6
        if preset:
            add_parameter_row(form, tr("common.preset"), OptionValue(preset.name, theme=theme), reserve=reserve)
        else:
            form.addRow(tr("dbfile.file"), OptionValue(source.path, theme=theme))
            form.addRow(tr("data.sources"), OptionValue(f"{source.schema}.{source.table}", theme=theme))
        name = source.workspace_name or unique_name(source.table)
        self.table = (OptionValue if fixed else CdwLineEdit)(name, theme=theme)
        add_parameter_row(form, tr("ui.preset_dialog.labels.table"), self.table, reserve=reserve)
        if fixed and available:
            for key, label in available:
                self.method.addItem(tr("data.work_table").format(name=label), key)
            add_parameter_row(form, tr("sqlpreset.method"), self.method, reserve=reserve)
        else:
            self.method.hide()
        if preset:
            self.inputs = ParameterFields(preset, dict(source.parameters), extra_arguments=source.extra_arguments,
                                          theme=theme, reserve=reserve)
            layout.addWidget(self.inputs, 1)
            self.method.currentIndexChanged.connect(lambda: self.inputs.setVisible(not self.reuse))
        else:
            layout.addStretch()

    @property
    def reuse(self):
        return self.method.currentData()

    @property
    def table_name(self):
        if self.fixed:
            return self.source.workspace_name or self.source.table
        return self.table.text().strip() or unique_name(self.source.table)

    def value(self):
        if not self.fixed:
            check_table(self.table_name)
        if self.source.path or self.reuse:
            return self.source
        parameters, extra, _ = self.inputs.bind(self.source.table)
        return replace(self.source, parameters=tuple(parameters.items()), extra_arguments=extra)


class BatchDialog(ResultActionDialog):
    def __init__(self, parent, plan, *, result=False):
        super().__init__(tr("args.options_title"), parent, theme=parent.theme,
                         dialog_size=DialogSize.LARGE if plan.sources else None,
                         compact_form=True, first_section=tr("sqlpreset.settings"))
        self.registry = parent.service.sql_presets
        self.plan = plan
        self.table = None
        if result:
            self.table = CdwLineEdit((plan.result_names or (plan.queries[-1].table_name,))[0], theme=self.theme)
            self.form.addRow(tr("sqlpreset.result"), self.table)
        elif plan.queries:
            names = ", ".join(table.rsplit(".", 1)[-1] for table in plan.outputs)
            self.form.addRow(tr("sqlpreset.result"), OptionValue(names, theme=self.theme))
        else:
            self.form_scroll.hide()
        self.pages = []
        self.list = CdwTreeWidget(theme=self.theme)
        self.list.setHeaderHidden(True)
        bind_rows(self.list, self._source_menu)
        self.list.setRootIsDecorated(False)
        self.list.setProperty("cdwInsetTree", True)
        self.list.setProperty("cdwSourceList", True)
        self.list.setMinimumWidth(self.theme.current.metric("sidebar_min_width"))
        self.stack = CdwStackedWidget(theme=self.theme)
        self.stack.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        if plan.sources:
            row = CdwHBoxLayout(role=LayoutRole.SUBSECTION if plan.queries else LayoutRole.ROW, theme=self.theme)
            left = CdwVBoxLayout(role=LayoutRole.FORM, theme=self.theme)
            left.addWidget(CdwSectionHeading(f"{tr('plan.sources')}   {len(plan.sources)}", theme=self.theme))
            left.addWidget(self.list, 1)
            row.addLayout(left, 1)
            row.addWidget(CdwDivider(Qt.Vertical, theme=self.theme, inset=False))
            row.addWidget(self.stack, 3)
            self.content.addLayout(row, 1)
        else:
            self.list.hide()
            self.stack.hide()
        available = [(t.name, t.display_name) for t in parent.table_tree.tables]
        available.extend((p.label, p.label) for p in parent.result_tabs.retained() if not p.source)
        for index, source in enumerate(plan.sources):
            page = SourceOptions(parent.service, source, available=available,
                                 fixed=index not in plan.selected, theme=self.theme)
            self.pages.append(page)
            self.stack.addWidget(page)
            self.list.addTopLevelItem(QTreeWidgetItem())
            page.method.currentIndexChanged.connect(self._summary)
            if isinstance(page.table, CdwLineEdit):
                page.table.textChanged.connect(self._summary)
        self.list.currentItemChanged.connect(lambda item: self.stack.setCurrentIndex(self.list.indexOfTopLevelItem(item)))
        self.summary = CdwLabel(role=TextRole.MUTED, theme=self.theme)
        if self.pages:
            self.list.setCurrentItem(self.list.topLevelItem(0))
            self.content.addWidget(self.summary)
            self._summary()
        self.finish(tr("sqlpreset.run") if plan.queries else tr("ui.pages.sql.text.collect"),
                    self._submit, icon=IconName.PLAY)

    def _source_menu(self, row):
        if row < 0:
            return []
        page = self.pages[row]
        name = page.table_name
        commands = [Command(tr("sheet.copy"), IconName.COPY, lambda: QApplication.clipboard().setText(name))]
        return commands

    def _summary(self):
        reuse = 0
        for i, page in enumerate(self.pages):
            reuse += bool(page.reuse)
            detail = Path(page.source.path).name if page.source.path else tr("common.preset")
            if page.reuse:
                detail = page.method.currentText()
            self.list.topLevelItem(i).setText(0, f"{page.table_name}\n{detail}")
        self.summary.setText(tr("sqlpreset.summary").format(fresh=len(self.pages) - reuse, reuse=reuse))

    def _submit(self):
        try:
            sources = []
            for i, page in enumerate(self.pages):
                try:
                    sources.append(page.value())
                except (CdwError, InvalidCommandLine):
                    self.list.setCurrentItem(self.list.topLevelItem(i))
                    raise
            names = [p.table_name for p in self.pages] + [q.table_name for q in self.plan.queries]
            requested = tuple(names[i] for i in self.plan.selected)
            if self.table:
                requested = (self.table.text().strip() or requested[0],)
            self.plan = replace(self.plan, sources=tuple(sources), result_names=requested)
            self.registry.validate(self.plan)
            self.reuse = {slot: p.reuse for slot, p in enumerate(self.pages) if p.reuse}
        except (CdwError, ValueError) as exc:
            self.feedback.setText(getattr(exc, "details", "") or str(exc))
            self.feedback.show()
            return
        self.accept()
