"""Workspace SQL registration and multi-source collection options."""
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

from qtpy.QtCore import Qt
from qtpy.QtWidgets import QApplication, QSizePolicy, QTreeWidgetItem

from cdw.domain.contracts import CdwError
from cdw.domain.sql_names import source_table_name
from cdw.domain.sql_presets import SqlPreset, check_table
from cdw.i18n import tr
from cdw.ui.context_menu import Command, bind_rows
from cdw.ui.design.icons import IconName
from cdw.ui.design.spec import DialogSize, LayoutRole, TextRole
from cdw.ui.option_form import OptionForm, OptionValue
from cdw.ui.parameters import ParameterFields, add_parameter_row
from cdw.ui.preset_inputs import InvalidCommandLine
from cdw.ui.result_actions import DEFAULT_RESULT_NAME, ResultActionDialog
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
        tables = {table for *_, table in tree.presets} | {t.name for t in tree.tables}
        number = 1
        while True:
            suffix = "_copy" + (str(number) if number > 1 else "")
            table = original.table_name[:63 - len(suffix)] + suffix
            name = tr("preset.copy_name").format(name=original.name) + (f" {number}" if number > 1 else "")
            if name.casefold() not in names and source_table_name(table) not in tables:
                break
            number += 1
        self.name = CdwLineEdit(name, theme=self.theme)
        self.table = CdwLineEdit(table, theme=self.theme)
        self.form.addRow(tr("ui.preset_dialog.labels.name"), self.name)
        self.form.addRow(tr("sqlpreset.result"), self.table)
        self.finish(tr("ui.preset_dialog.labels.save"), self._save, icon=IconName.CHECK)
        self.name.selectAll()

    def _save(self):
        try:
            copy = replace(self.original, id=str(uuid4()), name=self.name.text().strip(),
                           table_name=self.table.text().strip())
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
                    self.form.addRow(src.table, OptionValue(label, theme=self.theme))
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
        except (CdwError, InvalidCommandLine, ValueError) as exc:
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
        self.table = CdwLineEdit(initial.table_name if initial else "", theme=self.theme)
        occupied = {name for *_, name in parent.schema_tree.presets}
        occupied.update(t.name for t in parent.schema_tree.tables)
        suggestion = DEFAULT_RESULT_NAME
        index = 1
        while source_table_name(suggestion) in occupied:
            index += 1
            suggestion = f"{DEFAULT_RESULT_NAME}_{index}"
        self.table.setPlaceholderText(suggestion)
        self.form.addRow(tr("ui.preset_dialog.labels.name"), self.name)
        self.form.addRow(tr("sqlpreset.result"), self.table)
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
            spec = SqlPreset(identifier, self.name.text(), self.table.text().strip() or self.table.placeholderText(),
                             self.sql, sources, edit_token=original.edit_token if original else None)
            self.saved = self.registry.save(spec)
        except (CdwError, InvalidCommandLine) as exc:
            self.feedback.setText(getattr(exc, "details", "") or str(exc))
            self.feedback.show()
            return
        self.accept()


class SourceOptions(CdwWidget):
    def __init__(self, service, source, *, current, fixed, theme):
        super().__init__(theme=theme)
        self.source = source
        layout = CdwVBoxLayout(self, role=LayoutRole.FORM, theme=theme)
        form = OptionForm(theme=theme)
        form.add_section(tr("args.configure"))
        layout.addLayout(form)
        self.method = None
        if source.path:
            form.addRow(tr("dbfile.file"), OptionValue(source.path, theme=theme))
            form.addRow(tr("ui.preset_dialog.labels.table"), OptionValue(f"{source.schema}.{source.table}", theme=theme))
            layout.addStretch()
            return
        preset = service.get_preset(source.preset_id)
        reserve = max([6, *(len(p.title) for p in preset.parameters)])
        add_parameter_row(form, tr("common.preset"), OptionValue(preset.name, theme=theme), reserve=reserve)
        self.table = (OptionValue if fixed else CdwLineEdit)(source.table, theme=theme)
        add_parameter_row(form, tr("ui.preset_dialog.labels.table"), self.table, reserve=reserve)
        self.method = CdwComboBox(theme=theme)
        self.method.addItem(tr("sqlpreset.fresh"), False)
        if current:
            self.method.addItem(tr("sqlpreset.reuse"), True)
        add_parameter_row(form, tr("sqlpreset.method"), self.method, reserve=reserve)
        form.setRowVisible(self.method, current)
        self.inputs = ParameterFields(preset, dict(source.parameters), extra_arguments=source.extra_arguments,
                                      theme=theme, reserve=reserve)
        layout.addWidget(self.inputs, 1)
        self.method.currentIndexChanged.connect(self._sync)

    def _sync(self):
        self.inputs.setVisible(not self.reuse)
        self.table.setEnabled(not self.reuse)

    @property
    def reuse(self):
        return self.method is not None and self.method.currentData()

    def value(self):
        if self.source.path or self.reuse:
            return self.source
        name = self.table.text().strip()
        check_table(name)
        parameters, extra, _ = self.inputs.bind(name)
        return replace(self.source, table=name, parameters=tuple(parameters.items()), extra_arguments=extra)


class BatchDialog(ResultActionDialog):
    def __init__(self, parent, plan, *, result=False):
        super().__init__(tr("args.options_title"), parent, theme=parent.theme,
                         dialog_size=DialogSize.LARGE if plan.sources else None,
                         compact_form=True, first_section=tr("sqlpreset.settings"))
        self.registry = parent.service.sql_presets
        self.plan = plan
        self.table = None
        if result:
            self.table = CdwLineEdit(plan.queries[-1].table_name, theme=self.theme)
            self.form.addRow(tr("sqlpreset.result"), self.table)
        elif plan.queries:
            names = ", ".join(query.table_name for query in plan.queries)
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
        available = {t.name: t.preset_id for t in parent.schema_tree.tables}
        for source in plan.sources:
            page = SourceOptions(parent.service, source, current=available.get(source.qualified) == source.preset_id,
                                 fixed=bool(plan.queries), theme=self.theme)
            self.pages.append(page)
            self.stack.addWidget(page)
            self.list.addTopLevelItem(QTreeWidgetItem())
            if page.method is not None:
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
        name = page.source.table if page.source.path or page.reuse else page.table.text()
        commands = [Command(tr("sheet.copy"), IconName.COPY, lambda: QApplication.clipboard().setText(name))]
        if page.method is not None and page.method.count() > 1:
            method = page.method
            commands.extend([None, Command(method.itemText(0), IconName.REFRESH, lambda: method.setCurrentIndex(0),
                                           page.reuse),
                             Command(method.itemText(1), IconName.TABLE, lambda: method.setCurrentIndex(1),
                                     not page.reuse)])
        return commands

    def _summary(self):
        files = set()
        reuse = fresh = 0
        for i, page in enumerate(self.pages):
            if page.source.path:
                files.add(page.source.path)
                detail = f"{Path(page.source.path).name} · {tr('sqlpreset.link')}"
            else:
                reuse += int(page.reuse)
                fresh += int(not page.reuse)
                detail = f"{tr('common.preset')} · {page.method.currentText()}"
            name = page.source.table if page.source.path or page.reuse else page.table.text()
            self.list.topLevelItem(i).setText(0, f"{name}\n{detail}")
        self.summary.setText(tr("sqlpreset.summary").format(fresh=fresh, reuse=reuse, files=len(files)))

    def _submit(self):
        try:
            queries = self.plan.queries
            if self.table:
                name = self.table.text().strip()
                check_table(name)
                queries = (*queries[:-1], replace(queries[-1], table_name=name))
            sources = []
            for i, page in enumerate(self.pages):
                try:
                    sources.append(page.value())
                except (CdwError, InvalidCommandLine):
                    self.list.setCurrentItem(self.list.topLevelItem(i))
                    raise
            self.plan = replace(self.plan, sources=tuple(sources), queries=queries)
            self.registry.validate(self.plan)
            self.reuse = {page.source.qualified for page in self.pages if page.reuse}
        except (CdwError, InvalidCommandLine) as exc:
            self.feedback.setText(getattr(exc, "details", "") or str(exc))
            self.feedback.show()
            return
        self.accept()
