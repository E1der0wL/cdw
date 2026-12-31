"""Shared SQL authoring controls. Callers own data access and execution."""
from qtpy.QtCore import QEvent, Qt, Signal
from qtpy.QtGui import QTextCursor
from qtpy.QtWidgets import QSizePolicy

from cdw.domain.calculations import Calculation, CalculationSchema
from cdw.i18n import tr
from cdw.ui.design.icons import IconName
from cdw.ui.design.spec import ButtonVariant, LayoutRole, TextRole
from cdw.ui.sql_tools.dialog import KINDS, StepDialog
from cdw.ui.query_assist import AssistedQueryEditor
from cdw.ui.widgets import CdwHBoxLayout, CdwIconButton, CdwLabel, CdwMenu, CdwSectionSplitter, CdwVBoxLayout, CdwWidget
from cdw.ui.workspace_toolbar import AttachedToolbar


def unique_name(label, names):
    used = {name.casefold() for name in names}
    name = label
    number = 1
    while name.casefold() in used:
        number += 1
        name = f"{label} {number}"
    return name


def change_reference(steps, old, new):
    return [{key: new if key in ("input", "right") and value == old else value
             for key, value in step.items()} for step in steps]


class SqlEditorPanel(CdwWidget):
    requested = Signal(str)
    TOOLS = {"merge": IconName.MERGE, "join": IconName.JOIN, "group": IconName.GROUP,
             "filter": IconName.FILTER, "sort": IconName.SORT}

    def __init__(self, *, theme):
        super().__init__(theme=theme)
        content = CdwVBoxLayout(self, role=LayoutRole.FLUSH, theme=theme)
        self.fold_button = CdwIconButton(tr("plan.fold"), icon=IconName.CHEVRON_DOWN, icon_rotation=180,
                                         variant=ButtonVariant.TOOL, theme=theme)
        self.toolbar = AttachedToolbar(tr("plan.sql_title"), theme=theme, fold_button=self.fold_button)
        self.heading = self.toolbar.heading
        content.addWidget(self.toolbar)
        self.actions = CdwWidget(theme=theme)
        row = CdwHBoxLayout(self.actions, role=LayoutRole.SECTION_HEADER, theme=theme)
        self.toolbar.row.addWidget(self.actions)
        self.buttons = {}
        for kind, icon in self.TOOLS.items():
            button = CdwIconButton(KINDS[kind], icon=icon, variant=ButtonVariant.TOOL, theme=theme)
            button.clicked.connect(lambda checked=False, k=kind: self.requested.emit(k))
            self.buttons[kind] = button
            row.addWidget(button)
        more = CdwIconButton(tr("plan.more"), icon=IconName.MORE, variant=ButtonVariant.TOOL, theme=theme)
        self.more_button = more
        self.menu = CdwMenu(more, theme=theme)
        self._overflow = {}
        for kind, button in self.buttons.items():
            action = self.menu.addAction(KINDS[kind])
            action.triggered.connect(button.click)
            action.setVisible(False)
            self._overflow[button] = action
        for kind, label in KINDS.items():
            if kind not in self.TOOLS and kind != "pivot":
                self.menu.addAction(label).triggered.connect(lambda checked=False, k=kind: self.requested.emit(k))
        more.clicked.connect(lambda: self.menu.popup(more.mapToGlobal(more.rect().bottomLeft())))
        row.addWidget(more)
        self.diagnostic = CdwLabel(role=TextRole.ERROR, padding_role=LayoutRole.TOOLBAR, theme=theme)
        self.diagnostic.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.toolbar.row.addWidget(self.diagnostic, 1)
        self.toolbar.installEventFilter(self)
        self.editor = AssistedQueryEditor(theme=theme)
        self.editor.foldedChanged.connect(self._sync_fold)
        self.editor.diagnosticChanged.connect(self.diagnostic.setText)
        self.editor.setProperty("cdwAttached", True)
        content.addWidget(self.editor, 1)
        self._chain = None

    def eventFilter(self, watched, event):
        if watched is self.toolbar and event.type() in (QEvent.Resize, QEvent.LayoutRequest):
            self._fit_tools()
        return super().eventFilter(watched, event)

    def _fit_tools(self):
        row = self.toolbar.row
        available = row.contentsRect().width()
        for index in range(row.count()):
            item = row.itemAt(index)
            if item.widget() not in (self.actions, self.diagnostic):
                available -= item.sizeHint().width()
        # Reserve one square for the menu, even when every helper fits.
        self.actions.setMinimumWidth(self.more_button.width())
        available -= self.more_button.width() + self.theme.current.metric("gap_small")
        for button, action in self._overflow.items():
            available -= button.width() + self.actions.layout().spacing()
            if button.isHidden() != (available < 0):
                button.setVisible(available >= 0)
                action.setVisible(available < 0)

    def split_with(self, results, sizes, name):
        self._splitter = CdwSectionSplitter(Qt.Vertical, self, results, sizes, theme=self.theme)
        self._splitter.setObjectName(name)
        self._expanded_sizes = sizes
        self.fold_button.clicked.connect(self._toggle_sql)
        return self._splitter

    def _sync_fold(self, folded):
        self.fold_button.set_icon_rotation(0 if folded else 180)
        label = tr("plan.expand") if folded else tr("plan.fold")
        self.fold_button.setToolTip(label)
        self.fold_button.setAccessibleName(label)

    def _toggle_sql(self):
        if self.editor.height():
            self._expanded_sizes = self._splitter.sizes()
            self._splitter.setSizes([0, self._splitter.height()])
        else:
            self._splitter.setSizes(self._expanded_sizes)

    def focus_editor(self):
        if not self.editor.height():
            self._toggle_sql()
        self.editor.setFocus()

    def reset_chain(self):
        self._chain = None

    def prepare(self, kind, schemas, base, *, right=None, reserved=(), labels=None, on_register=None):
        taken = [*schemas, *reserved]
        names = {key: unique_name(title, taken) for key, title in KINDS.items()}
        initial = dict(name=names[kind], input=base)
        if right in schemas and right != base:
            initial["right"] = right
        dialog = StepDialog(kind, schemas, initial, self, preparing=True, labels=labels,
                            register=on_register is not None, names=names)
        try:
            if not dialog.exec():
                return None
            if dialog.register:
                on_register(dialog.step)
                return None
            step = dialog.step
            if step["kind"] == "calculate":
                schema = schemas[step["input"]]
                if step["input"] == base and self._chain and self.editor.toPlainText() == self._chain[0]:
                    schema = self._draft_schema(schema)
                elif not isinstance(schema, CalculationSchema):
                    schema = CalculationSchema(schema)
                return schema.bind_calculation(step)
            return step
        finally:
            dialog.deleteLater()

    def _draft_schema(self, schema):
        # SQL inspection returns names and types but loses the placement of earlier helpers.
        placements = dict(getattr(schema, "placements", {}))
        for step in reversed(self._chain[1]):
            if step["kind"] != "calculate":
                break
            spec = Calculation.read(step["calculation"])
            placements[spec.name] = spec.position_key
        return CalculationSchema(schema, hidden=getattr(schema, "hidden", ()), placements=placements)

    def insert(self, draft, reserved, render):
        # Flatten consecutive helpers while the generated query is unchanged.
        if len(draft) == 2 and self._chain and draft[0].get("sql") == self._chain[0]:
            previous = self._chain[1]
            helper = change_reference([draft[-1]], draft[0]["name"], previous[-1]["name"])[0]
            names = [*reserved, *(step["name"] for step in previous)]
            helper["name"] = unique_name(KINDS[helper["kind"]], names)
            draft = [*previous, helper]
        generated = render(draft)
        self._chain = generated, draft
        self.replace_query(generated)

    def replace_query(self, generated):
        # One undo operation restores the complete previous query.
        cursor = self.editor.textCursor()
        cursor.select(QTextCursor.Document)
        cursor.insertText(generated)
        self.editor.setTextCursor(cursor)
