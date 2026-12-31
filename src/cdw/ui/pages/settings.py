from dataclasses import replace

from qtpy.QtCore import QSignalBlocker
from qtpy.QtGui import QFontDatabase

from cdw.domain.appearance import AppearanceSettings, FONT_SIZE_RANGE, ThemeMode, UI_SCALE_RANGE
from cdw.domain.contracts import CdwError
from cdw.i18n import tr
from cdw.ui.execution_environments import ProfileSettings
from cdw.ui.background import LatestRequest
from cdw.ui.design.icons import IconName
from cdw.ui.design.spec import LayoutRole, TextRole
from cdw.ui.pages.base import BasePage, PageId, PageSpec
from cdw.ui.widgets import (
    CdwButton, CdwMessageBox, CdwCheckBox, CdwColorEdit, CdwComboBox, CdwDoubleSpinBox, CdwFormLayout, CdwLabel, CdwSection,
)


class SettingsPage(BasePage):

    MODE_LABELS = {ThemeMode.SYSTEM: tr('appearance.system'),
                   ThemeMode.LIGHT: tr('appearance.light'), ThemeMode.DARK: tr('appearance.dark')}
    PERCENT = 100
    SCALE_STEP = 5
    FONT_STEP = 0.5
    FONT_DECIMALS = 1
    COLOR_FIELDS = (("accent", "accent"), ("page_background", "page_background"), ("background", "window"),
                    ("secondary_background", "secondary_surface"), ("foreground", "text"))
    TEXT = {
        'title': tr('pages.settings.title'),
        'subtitle': tr('ui.pages.settings.text.subtitle'),
        'appearance': tr('ui.pages.settings.text.appearance'),
        'mode': tr('ui.pages.settings.text.mode'),
        'font': tr('ui.pages.settings.text.font'),
        'code_font': tr('ui.pages.settings.text.code_font'),
        'accent': tr('ui.pages.settings.text.accent'),
        'background': tr('ui.pages.settings.text.background'),
        'page_background': tr('ui.pages.settings.text.page_background'),
        'foreground': tr('ui.pages.settings.text.foreground'),
        'secondary_background': tr('ui.pages.settings.text.secondary_background'),
        'color_help': tr('ui.pages.settings.text.color_help'),
        'font_size': tr('ui.pages.settings.text.font_size'),
        'scale': tr('ui.pages.settings.text.scale'),
        'system_font': tr('ui.pages.settings.text.system_font'),
        'missing_font': tr('ui.pages.settings.text.missing_font'),
        'font_help': tr('ui.pages.settings.text.font_help'),
        'reset': tr('ui.pages.settings.text.reset'),
        'saved': tr('ui.pages.settings.text.saved'),
        'failed': tr('ui.pages.settings.text.failed'),
    }

    SPEC = PageSpec(PageId.SETTINGS, TEXT["title"], TEXT["title"], TEXT["subtitle"], IconName.SETTINGS)

    def __init__(self, parent=None, *, theme=None, workspace=None, history=None, environments=None):
        self.environments = environments
        self.history = history
        self.workspace = workspace
        super().__init__(parent, theme=theme)
        self.build_content()

    def build_content(self):
        card = CdwSection(SettingsPage.TEXT["appearance"], theme=self.theme)
        form = CdwFormLayout(role=LayoutRole.FORM, theme=self.theme)
        card.content.addLayout(form)
        self.mode_combo = CdwComboBox(theme=self.theme)
        self.mode_combo.setObjectName("appearance_mode")
        for mode, title in SettingsPage.MODE_LABELS.items():
            self.mode_combo.addItem(title, mode.value)
        self.color_edits = {}
        for name, _ in SettingsPage.COLOR_FIELDS:
            control = CdwColorEdit(SettingsPage.TEXT[name], theme=self.theme)
            control.setAccessibleDescription(SettingsPage.TEXT["color_help"])
            control.setObjectName(f"appearance_{name}")
            self.color_edits[name] = control
        self.font_combo = self._font_combo("appearance_font")
        self.code_font_combo = self._font_combo("appearance_code_font")
        self.font_size_spin = CdwDoubleSpinBox(theme=self.theme)
        self.font_size_spin.setObjectName("appearance_font_size")
        self.font_size_spin.setRange(*FONT_SIZE_RANGE)
        self.font_size_spin.setDecimals(SettingsPage.FONT_DECIMALS)
        self.font_size_spin.setSingleStep(SettingsPage.FONT_STEP)
        self.font_size_spin.setSuffix(" pt")
        self.scale_spin = CdwDoubleSpinBox(theme=self.theme)
        self.scale_spin.setObjectName("appearance_scale")
        self.scale_spin.setRange(*(value * SettingsPage.PERCENT for value in UI_SCALE_RANGE))
        self.scale_spin.setDecimals(0)
        self.scale_spin.setSingleStep(SettingsPage.SCALE_STEP)
        self.scale_spin.setSuffix(" %")
        self._controls = (self.mode_combo, *self.color_edits.values(),
                          self.font_combo, self.code_font_combo, self.font_size_spin, self.scale_spin)
        for key, control in zip(("mode", *(name for name, _ in SettingsPage.COLOR_FIELDS), "font", "code_font", "font_size", "scale"), self._controls):
            form.addRow(SettingsPage.TEXT[key], control)
        if self.environments is not None:
            self.profiles = ProfileSettings(self.environments, theme=self.theme)
            form.addRow(tr("execution.title"), self.profiles)
        if self.workspace:
            self.restore_workspace = CdwCheckBox(tr("session.restore"), theme=self.theme)
            self.restore_workspace.setChecked(self.workspace.enabled)
            self.restore_workspace.toggled.connect(self.workspace.toggle)
            form.addRow(tr("session.title"), self.restore_workspace)
        if self.history:
            self.history_combo = CdwComboBox(theme=self.theme)
            self.history_combo.addItem(tr("history.all"), 0)
            for count in (1000, 10000):
                self.history_combo.addItem(tr("history.recent").format(count=count), count)
            form.addRow(tr("history.limit"), self.history_combo)
            self.history_combo.setEnabled(False)
            self._retention = LatestRequest(self)
            self._retention.completed.connect(self._history_loaded)
            self.history_combo.currentIndexChanged.connect(self._history_changed)
            self._retention.start(self.history.limit)
        self.scale_spin.setAccessibleDescription(SettingsPage.TEXT["font_help"])
        self.reset_button = CdwButton(SettingsPage.TEXT["reset"], icon=IconName.RESET, theme=self.theme)
        self.reset_button.setObjectName("appearance_reset")
        self.reset_button.clicked.connect(lambda: self._save(AppearanceSettings()))
        card.header.addWidget(self.reset_button)
        self.feedback = CdwLabel(self.theme.load_warning, role=TextRole.MUTED, theme=self.theme)
        self.feedback.setWordWrap(True)
        card.content.addWidget(self.feedback)
        self.content.addWidget(card)
        self.content.addStretch()
        self._load(self.theme.current)
        self.theme.changed.connect(self._load)
        self.mode_combo.currentIndexChanged.connect(lambda _: self._change(mode=ThemeMode(self.mode_combo.currentData())))
        for name, control in self.color_edits.items():
            control.colorCommitted.connect(lambda value, name=name: self._change_color(name, value))
        self.font_combo.currentIndexChanged.connect(lambda _: self._change(font_family=self.font_combo.currentData()))
        self.code_font_combo.currentIndexChanged.connect(lambda _: self._change(code_font_family=self.code_font_combo.currentData()))
        self.font_size_spin.valueChanged.connect(lambda value: self._change(font_size=value))
        self.scale_spin.valueChanged.connect(lambda value: self._change(ui_scale=value / SettingsPage.PERCENT))

    def _history_loaded(self, limit, error):
        if error:
            self._show_save_error(error)
            if not hasattr(self, "_limit"):
                return
            limit = self._limit
        self._limit = limit
        with QSignalBlocker(self.history_combo):
            self.history_combo.setCurrentIndex(self.history_combo.findData(limit))
        self.history_combo.setEnabled(True)

    def _history_changed(self):
        limit = self.history_combo.currentData()
        if limit and (not self._limit or limit < self._limit):
            if CdwMessageBox.question(self, CdwMessageBox.Action.TRIM_HISTORY,
                                      tr("history.confirm").format(count=limit)) != CdwMessageBox.Yes:
                self._history_loaded(self._limit, None)
                return
        self.history_combo.setEnabled(False)
        history = self.history

        def save():
            history.save(limit)
            return limit

        self._retention.start(save)

    def _font_combo(self, name):
        combo = CdwComboBox(theme=self.theme)
        combo.setObjectName(name)
        combo.addItem(SettingsPage.TEXT["system_font"], "")
        for family in sorted(QFontDatabase.families()):
            combo.addItem(family, family)
        return combo

    def _load(self, style):
        settings = style.preferences
        for control in self._controls:
            control.blockSignals(True)
        self.mode_combo.setCurrentIndex(self.mode_combo.findData(settings.mode.value))
        for name, token in SettingsPage.COLOR_FIELDS:
            self.color_edits[name].setText(getattr(settings.colors_for(style.mode), name))
            self.color_edits[name].setPlaceholderText(style.colors[token])
        for combo, family in ((self.font_combo, settings.font_family), (self.code_font_combo, settings.code_font_family)):
            if combo.findData(family) < 0:
                combo.addItem(SettingsPage.TEXT["missing_font"].format(name=family), family)
            combo.setCurrentIndex(combo.findData(family))
        self.font_size_spin.setValue(settings.font_size)
        self.scale_spin.setValue(settings.ui_scale * SettingsPage.PERCENT)
        for control in self._controls:
            control.blockSignals(False)

    def _change(self, **values):
        self._save(replace(self.theme.preferences, **values))

    def _change_color(self, name, value):
        try:
            settings = self.theme.preferences.with_active_colors(system_mode=self.theme.current.mode, **{name: value})
        except ValueError as exc:
            self._show_save_error(exc)
            return
        if settings != self.theme.preferences:
            self._save(settings)

    def _show_save_error(self, exc):
        self._load(self.theme.current)
        self.feedback.setText(SettingsPage.TEXT["failed"].format(details=str(exc)))

    def _save(self, settings):
        try:
            self.theme.set_preferences(settings)
        except (CdwError, ValueError, OSError) as exc:
            self._show_save_error(exc)
            return
        self.feedback.setText(SettingsPage.TEXT["saved"])
