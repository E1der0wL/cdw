"""SQL tool tabs retain their inputs and submit only the active operation."""
from weakref import WeakSet

from qtpy.QtWidgets import QAbstractButton, QComboBox, QDoubleSpinBox, QLineEdit, QPlainTextEdit

from cdw.domain.calculations import AUTO_TYPE, RUNTIME_MODES
from cdw.domain.temporal import TEMPORAL_TYPES
from cdw.domain.contracts import CdwError
from cdw.i18n import tr
from cdw.ui.design.icons import IconName
from cdw.ui.design.spec import DialogSize, LayoutRole, TextRole
from cdw.ui.option_form import OptionForm, OptionTabs
from cdw.ui.sql_tools.form import KINDS, StepForm, combo
from cdw.ui.unique_columns import UniqueColumns
from cdw.ui.widgets import (
    CdwDialog, CdwDialogScrollArea, CdwLabel, CdwVBoxLayout, CdwWidget, OptionButtons,
)


GROUPS = (
    (KINDS["merge"], ("merge",)),
    (KINDS["join"], ("join",)),
    (KINDS["group"], ("group",)),
    (KINDS["filter"], ("filter",)),
    (KINDS["sort"], ("sort",)),
    (tr("tools.columns"), ("calculate", "select", "rename", "cast", "replace", "fill", "split", "date")),
    (tr("tools.other"), ("list", "dedup", "limit", "tail", "unpivot")),
)


class StepDialog(CdwDialog):
    def __init__(self, kind, schemas, initial, parent, *, standalone=False, preparing=False, labels=None,
                 register=False, names=None, environments=None):
        integrated = preparing and kind != "pivot"
        wide = integrated or kind in ("join", "merge", "group", "pivot", "calculate")
        super().__init__(parent, theme=parent.theme, dialog_size=DialogSize.LARGE if wide else DialogSize.MEDIUM)
        self.setWindowTitle(tr("tools.title") if integrated else KINDS[kind])
        self.step = None
        self.register = False
        self.register_button = None
        self._step_only = False
        self._schemas = schemas
        self._initial = initial
        self._names = names or {}
        self._settings = dict(theme=self.theme, standalone=standalone, preparing=preparing,
                              labels=labels, register=register, environments=environments)
        self._forms = {}
        self._watched = WeakSet()
        self.selectors = {}
        self.tabs = None
        layout = CdwVBoxLayout(self, role=LayoutRole.OPTION_DIALOG, theme=self.theme)
        if integrated:
            self.tabs = OptionTabs(theme=self.theme)
            for i, (title, kinds) in enumerate(GROUPS):
                page = CdwWidget(theme=self.theme)
                body = CdwVBoxLayout(page, role=LayoutRole.OPTION_SECTIONS, theme=self.theme)
                if len(kinds) > 1:
                    picker = combo(self.theme, {k: KINDS[k] for k in kinds}, kind if kind in kinds else kinds[0])
                    picker.setAccessibleName(tr("tools.operation"))
                    picker.currentIndexChanged.connect(self._switch)
                    self.selectors[i] = picker
                    operation = OptionForm(theme=self.theme)
                    operation.addRow(tr("tools.operation"), picker)
                    body.addLayout(operation)
                self.tabs.addTab(page, title)
                if kind in kinds:
                    self.tabs.setCurrentIndex(i)
            self.tabs.currentChanged.connect(self._switch)
            layout.addWidget(self.tabs, 1)
        else:
            layout.addWidget(self._form_for(kind), 1)
        self.feedback = CdwLabel(role=TextRole.ERROR, theme=self.theme)
        self.feedback.setWordWrap(True)
        self.feedback.hide()
        layout.addWidget(self.feedback)
        buttons = OptionButtons(self, tr("common.cancel"), theme=self.theme)
        label = tr("plan.prepare") if preparing else tr("plan.apply")
        self.submit_button = buttons.add_action(label,
                                                buttons.ButtonRole.AcceptRole, icon=IconName.CHECK, primary=True)
        self.submit_button.setDefault(True)
        buttons.accepted.connect(self._submit)
        buttons.rejected.connect(self.reject)
        if register:
            self.register_button = buttons.add_action(tr("plan.register_step"), buttons.ButtonRole.ActionRole,
                                                      icon=IconName.ADD)
            self.register_button.clicked.connect(lambda: self._submit(register=True))
        layout.addWidget(buttons)
        self._activate(kind)

    def _form_for(self, kind):
        if kind not in self._forms:
            initial = dict(self._initial, name=self._names.get(kind, self._initial["name"]))
            body = StepForm(kind, self._schemas, initial, **self._settings)
            scroll = CdwDialogScrollArea(theme=self.theme)
            scroll.setWidget(body)
            self._forms[kind] = scroll
            if self.tabs:
                self.tabs.currentWidget().layout().addWidget(scroll, 1)
        return self._forms[kind]

    def _switch(self, *_):
        index = self.tabs.currentIndex()
        kind = self.selectors[index].currentData() if index in self.selectors else GROUPS[index][1][0]
        self._activate(kind)

    def _activate(self, kind):
        self.kind = kind
        self.form_scroll = self._form_for(kind)
        for key, scroll in self._forms.items():
            scroll.setVisible(key == kind)
        self.active = self.form_scroll.widget()
        self._structure_changed()

    @property
    def fields(self):
        return self.active.fields

    @property
    def form(self):
        return self.active.form

    @property
    def base(self):
        return self.active.base

    @property
    def right(self):
        return self.active.right

    @property
    def name_edit(self):
        return self.active.name_edit

    @property
    def calculation(self):
        return self.active.calculation

    def _structure_changed(self, *_):
        # Discover dynamic rows after a table switch or an add/remove action, not on each keystroke.
        for cls, signal, callback in ((QComboBox, "currentIndexChanged", self._structure_changed),
                                      (QAbstractButton, "clicked", self._structure_changed),
                                      (QLineEdit, "textChanged", self._changed),
                                      (QPlainTextEdit, "textChanged", self._changed),
                                      (QDoubleSpinBox, "valueChanged", self._changed),
                                      (UniqueColumns, "changed", self._changed)):
            for widget in self.active.findChildren(cls):
                if widget not in self._watched:
                    self._watched.add(widget)
                    if isinstance(widget, QAbstractButton) and widget.isCheckable():
                        widget.toggled.connect(self._changed)
                    else:
                        getattr(widget, signal).connect(callback)
        self._changed()

    def _changed(self, *_):
        self.feedback.hide()
        available = self.kind != "list" or bool(self.fields["column"].count())
        self.submit_button.setEnabled(available)
        if self.register_button is not None:
            sql = True
            if self.kind == "calculate":
                mode = self.calculation.active_mode()
                dtype = self.calculation.selected_type().upper()
                sql = (mode not in RUNTIME_MODES and not self.calculation.hidden.isChecked()
                       and dtype != AUTO_TYPE and (dtype not in TEMPORAL_TYPES or mode == "date"))
            self._step_only = not sql
            self.submit_button.setText(tr("plan.prepare") if sql else tr("plan.register_step"))
            self.register_button.setVisible(sql)
            self.register_button.setEnabled(available and sql)

    def _submit(self, *, register=False):
        try:
            self.step = self.active.value()
        except (CdwError, ValueError, KeyError) as error:
            self.feedback.setText(getattr(error, "details", "") or str(error))
            self.feedback.show()
            return
        self.register = register or self._step_only
        self.accept()
