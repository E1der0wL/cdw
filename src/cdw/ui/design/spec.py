"""The authoritative, immutable internal design specification (no Qt imports)."""

from cdw.i18n import tr

from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import Mapping

from cdw.domain.appearance import AppearanceSettings, ThemeMode
from cdw.ui.design.colors import blend, contrasting_text, legible_text


class MetricMode(StrEnum):
    FIXED = "fixed"
    SCALED = "scaled"
    CLAMPED = "clamped"


class ButtonVariant(StrEnum):
    SECONDARY = "secondary"
    PRIMARY = "primary"
    DANGER = "danger"
    NAVIGATION = "navigation"
    FIELD_ACTION = "field_action"
    TOOL = "tool"


class VisualState(StrEnum):
    NORMAL = "normal"
    HOVER = "hover"
    SELECTED = "selected"
    SELECTED_HOVER = "selected_hover"
    DISABLED = "disabled"


class TextRole(StrEnum):
    BODY = "body"
    MUTED = "muted"
    HEADING = "heading"
    SECTION_HEADING = "section_heading"
    EDITOR_TITLE = "editor_title"
    METRIC = "metric"
    BRAND = "brand"
    CAPTION = "caption"
    EYEBROW = "eyebrow"
    ERROR = "error"
    CODE = "code"
    SQL_CODE = "sql_code"


CODE_TEXT_ROLES = frozenset((TextRole.CODE, TextRole.SQL_CODE))


class DialogSize(StrEnum):
    ALERT = "dialog_alert_width"
    SMALL = "dialog_small_width"
    MEDIUM = "dialog_medium_width"
    LARGE = "dialog_large_width"


class LayoutRole(StrEnum):
    ALERT = "alert"
    FLUSH = "flush"
    COLUMN_PICKER = "column_picker"
    TOOLBAR = "toolbar"
    FIND_BAR = "find_bar"
    EDITOR_BAR = "editor_bar"
    EDITOR_TABS = "editor_tabs"
    TOOLBAR_SPACED = "toolbar_spaced"
    SECTION_HEADER = "section_header"
    PANE_STACK = "pane_stack"
    PANE_CONTENT = "pane_content"
    PANE_FOOTER = "pane_footer"
    ROW = "row"
    CONTENT = "content"
    PAGE = "page"
    PAGE_BODY = "page_body"
    TITLE = "title"
    SECTION = "section"
    SUBSECTION = "subsection"
    SECTION_GROUPS = "section_groups"
    SECTIONS = "sections"
    CARD = "card"
    FORM = "form"
    OPTION_DIALOG = "option_dialog"
    OPTION_ROWS = "option_rows"
    OPTION_SECTIONS = "option_sections"
    SIDEBAR = "sidebar"
    DIALOG = "dialog"
    WINDOW_TITLEBAR = "window_titlebar"


@dataclass(frozen=True)
class MetricRule:
    base: float
    mode: MetricMode = MetricMode.FIXED
    minimum: float | None = None
    maximum: float | None = None

    def __post_init__(self):
        if self.base < 0:
            raise ValueError(tr('ui.design.spec.metricrule.post_init'))
        if self.mode is MetricMode.CLAMPED and (
            self.minimum is None or self.maximum is None or not 0 <= self.minimum <= self.base <= self.maximum
        ):
            raise ValueError(tr('ui.design.spec.metricrule.post_init_2'))

    def resolve(self, scale: float) -> int:
        value = self.base if self.mode is MetricMode.FIXED else self.base * scale
        if self.mode is MetricMode.CLAMPED:
            value = max(self.minimum, min(self.maximum, value))
        return round(value)


class MotionRole(StrEnum):
    PAGE = "page"
    TAB = "tab"
    SIDEBAR = "sidebar"


class MotionEasing(StrEnum):
    OUT_CUBIC = "out_cubic"


@dataclass(frozen=True)
class ResolvedMotion:
    duration_ms: int
    distance: int
    easing: MotionEasing


@dataclass(frozen=True)
class MotionRule:
    duration_ms: int
    distance: MetricRule
    easing: MotionEasing = MotionEasing.OUT_CUBIC

    def resolve(self, scale: float) -> ResolvedMotion:
        return ResolvedMotion(self.duration_ms, self.distance.resolve(scale), self.easing)


@dataclass(frozen=True)
class ColorRecipe:
    background: str
    foreground: str
    border: str


@dataclass(frozen=True)
class FontRule:
    multiplier: float
    bold: bool
    color: str


@dataclass(frozen=True)
class LayoutRecipe:
    margins: tuple[str, str, str, str]
    spacing: str


# Fixed geometry, proportional geometry and clamped geometry are selected here.
METRICS = MappingProxyType({
    "zero": MetricRule(0),
    "border": MetricRule(1),
    "radius": MetricRule(8, MetricMode.CLAMPED, 6, 12),
    # A lone bottom border stays straight, including integrated field actions.
    "underline_radius": MetricRule(0),
    "tab_underline": MetricRule(3, MetricMode.SCALED),
    "editor_name_width": MetricRule(280, MetricMode.SCALED),
    "editor_bar_inset": MetricRule(20, MetricMode.CLAMPED, 16, 30),
    "editor_action_height": MetricRule(31, MetricMode.SCALED),
    # Floating windows stay opaque/rectangular on the non-composited X11 target.
    "popup_radius": MetricRule(0),
    "tooltip_padding_x": MetricRule(3, MetricMode.SCALED),
    "log_padding_y": MetricRule(2),
    "padding_x": MetricRule(12, MetricMode.CLAMPED, 10, 18),
    "padding_y": MetricRule(7, MetricMode.CLAMPED, 5, 10),
    "gap": MetricRule(12, MetricMode.CLAMPED, 8, 18),
    "gap_small": MetricRule(8, MetricMode.CLAMPED, 6, 12),
    "tool_padding": MetricRule(4, MetricMode.SCALED),
    "page_margin": MetricRule(24, MetricMode.CLAMPED, 16, 32),
    "section_padding": MetricRule(20, MetricMode.CLAMPED, 16, 28),
    "section_gap": MetricRule(20, MetricMode.CLAMPED, 16, 28),
    "option_row_gap": MetricRule(6, MetricMode.CLAMPED, 4, 9),
    "option_label_width": MetricRule(98, MetricMode.SCALED),
    "card_margin": MetricRule(18, MetricMode.CLAMPED, 14, 24),
    "sidebar_width": MetricRule(210, MetricMode.SCALED),
    "sidebar_min_width": MetricRule(170, MetricMode.SCALED),
    "sidebar_max_width": MetricRule(420, MetricMode.SCALED),
    "sidebar_resize_handle": MetricRule(8),
    "check_size": MetricRule(16, MetricMode.SCALED),
    "check_radius": MetricRule(4, MetricMode.SCALED),
    "icon": MetricRule(18, MetricMode.SCALED),
    "header_icon": MetricRule(16, MetricMode.SCALED),
    "row_number_icon": MetricRule(12, MetricMode.SCALED),
    "header_action": MetricRule(24, MetricMode.SCALED),
    "pane_action": MetricRule(20, MetricMode.SCALED),
    "header_padding_y": MetricRule(2, MetricMode.SCALED),
    "header_gap": MetricRule(4, MetricMode.SCALED),
    "header_radius": MetricRule(4, MetricMode.CLAMPED, 3, 6),
    "nav_icon": MetricRule(20, MetricMode.SCALED),
    "required_icon": MetricRule(12, MetricMode.SCALED),
    "spin_icon": MetricRule(12, MetricMode.SCALED),
    "spinner_size": MetricRule(88, MetricMode.SCALED),
    "spinner_stroke": MetricRule(5, MetricMode.SCALED),
    "control_height": MetricRule(34, MetricMode.SCALED),
    "toolbar_height": MetricRule(44, MetricMode.SCALED),
    "field_button_width": MetricRule(28, MetricMode.SCALED),
    "filter_popup_width": MetricRule(348, MetricMode.SCALED),
    "filter_popup_height": MetricRule(437, MetricMode.SCALED),
    "filter_values_height": MetricRule(56, MetricMode.SCALED),
    "filter_header_button_width": MetricRule(28, MetricMode.SCALED),
    "dialog_alert_width": MetricRule(420, MetricMode.SCALED),
    "dialog_small_width": MetricRule(400, MetricMode.SCALED),
    "dialog_medium_width": MetricRule(560, MetricMode.SCALED),
    "dialog_large_width": MetricRule(760, MetricMode.SCALED),
    "catalog_type_width": MetricRule(60, MetricMode.SCALED),
    "catalog_time_width": MetricRule(98, MetricMode.SCALED),
    "table_row": MetricRule(34, MetricMode.SCALED),
    "editor_height": MetricRule(140, MetricMode.SCALED),
    "compact_editor_height": MetricRule(100, MetricMode.SCALED),
    "splitter_handle": MetricRule(4),
    "log_width": MetricRule(700, MetricMode.SCALED),
    "log_height": MetricRule(660, MetricMode.SCALED),
    "window_width": MetricRule(1320),
    "window_height": MetricRule(900),
    "window_titlebar_height": MetricRule(34, MetricMode.SCALED),
    "window_resize_margin": MetricRule(6),
    "window_titlebar_padding": MetricRule(8, MetricMode.CLAMPED, 6, 12),
    "window_control_width": MetricRule(38, MetricMode.SCALED),
    "minimum_width": MetricRule(960),
    "minimum_height": MetricRule(640),
})

LAYOUTS = MappingProxyType({
    LayoutRole.FLUSH: LayoutRecipe(("zero",) * 4, "zero"),
    LayoutRole.SECTION_HEADER: LayoutRecipe(("zero",) * 4, "header_gap"),
    LayoutRole.PANE_STACK: LayoutRecipe(("border", "pane_title_top", "border", "padding_x"), "zero"),
    LayoutRole.PANE_FOOTER: LayoutRecipe(("zero", "zero", "zero", "pane_footer"), "zero"),
    LayoutRole.PANE_CONTENT: LayoutRecipe(("pane_inset_x", "zero") * 2, "gap_small"),
    LayoutRole.FIND_BAR: LayoutRecipe(("tool_padding", "header_padding_y") * 2, "header_gap"),
    LayoutRole.EDITOR_TABS: LayoutRecipe(("border", "zero", "border", "border"), "zero"),
    LayoutRole.EDITOR_BAR: LayoutRecipe(("editor_bar_inset", "zero") * 2, "gap_small"),
    LayoutRole.TOOLBAR_SPACED: LayoutRecipe(("padding_x", "zero") * 2, "gap_small"),
    LayoutRole.COLUMN_PICKER: LayoutRecipe(("padding_x", "gap_small") * 2, "header_gap"),
    LayoutRole.TOOLBAR: LayoutRecipe(("padding_x", "zero") * 2, "zero"),
    LayoutRole.ROW: LayoutRecipe(("zero",) * 4, "gap_small"),
    LayoutRole.CONTENT: LayoutRecipe(("zero",) * 4, "gap"),
    LayoutRole.PAGE: LayoutRecipe(("page_margin",) * 4, "section_gap"),
    LayoutRole.PAGE_BODY: LayoutRecipe(("card_margin",) * 4, "section_gap"),
    LayoutRole.TITLE: LayoutRecipe(("section_padding",) * 4, "gap_small"),
    LayoutRole.SECTION: LayoutRecipe(("section_padding",) * 4, "gap_small"),
    LayoutRole.SUBSECTION: LayoutRecipe(("zero", "gap", "zero", "zero"), "gap_small"),
    LayoutRole.SECTION_GROUPS: LayoutRecipe(("section_padding",) * 4, "section_gap"),
    LayoutRole.SECTIONS: LayoutRecipe(("zero",) * 4, "section_gap"),
    LayoutRole.CARD: LayoutRecipe(("card_margin",) * 4, "gap"),
    LayoutRole.FORM: LayoutRecipe(("zero",) * 4, "gap_small"),
    LayoutRole.OPTION_DIALOG: LayoutRecipe(("card_margin",) * 4, "section_gap"),
    LayoutRole.OPTION_ROWS: LayoutRecipe(("zero",) * 4, "option_row_gap"),
    LayoutRole.OPTION_SECTIONS: LayoutRecipe(("zero",) * 4, "section_gap"),
    LayoutRole.SIDEBAR: LayoutRecipe(("section_padding",) * 4, "gap_small"),
    LayoutRole.ALERT: LayoutRecipe(("section_gap",) * 4, "gap_small"),
    LayoutRole.DIALOG: LayoutRecipe(("card_margin",) * 4, "gap_small"),
    LayoutRole.WINDOW_TITLEBAR: LayoutRecipe(("window_titlebar_padding", "zero", "window_titlebar_padding", "zero"), "window_titlebar_padding"),
})

MOTIONS = MappingProxyType({
    MotionRole.PAGE: MotionRule(180, MetricRule(12, MetricMode.CLAMPED, 8, 16)),
    MotionRole.TAB: MotionRule(150, MetricRule(8, MetricMode.CLAMPED, 6, 12)),
    MotionRole.SIDEBAR: MotionRule(200, MetricRule(0)),
})

FONT_RULES = MappingProxyType({
    TextRole.BODY: FontRule(1.0, False, "text"),
    TextRole.MUTED: FontRule(1.0, False, "muted"),
    TextRole.HEADING: FontRule(1.8, True, "text"),
    TextRole.SECTION_HEADING: FontRule(1.05, True, "text"),
    TextRole.EDITOR_TITLE: FontRule(1.2, True, "text"),
    TextRole.METRIC: FontRule(2.0, True, "text"),
    TextRole.BRAND: FontRule(2.0, True, "text"),
    TextRole.CAPTION: FontRule(0.85, False, "muted"),
    TextRole.EYEBROW: FontRule(0.85, True, "accent_text"),
    TextRole.ERROR: FontRule(1.0, False, "error"),
    TextRole.CODE: FontRule(1.0, False, "text"),
    TextRole.SQL_CODE: FontRule(1.2, False, "text"),
})

LIGHT_COLORS = MappingProxyType({
    "page_background": "#e9edf3",
    "sidebar": "#e7edf5", "window": "#f4f6fa", "text": "#202d40",
    "secondary_surface": "#e7ebf1", "table_header": "#ffffff",
    "error": "#b42332", "error_hover": "#921b28", "on_error": "#ffffff",
    "success": "#137157", "warning": "#8a5700",
})
DARK_COLORS = MappingProxyType({
    "page_background": "#121314",
    "sidebar": "#141719", "window": "#202020", "text": "#e8edf5",
    "secondary_surface": "#292d30", "table_header": "#171717",
    "error": "#ff8592", "error_hover": "#ffabb5", "on_error": "#291017",
    "success": "#7dd9b6", "warning": "#f4cb7c",
})
# Interaction colors derive from the active mode and user overrides.
DEFAULT_ACCENTS = MappingProxyType({
    ThemeMode.LIGHT: "#137c6c",
    ThemeMode.DARK: "#6bd3bc",
})
COLOR_BLEND_WEIGHTS = MappingProxyType({
    "header_disabled": 0.38, "table_line": 0.16,
    "muted": 0.7, "border": 0.23, "control_outline": 0.53, "hover": 0.08,
    "disabled_bg": 0.15, "disabled_border": 0.27, "disabled_text": 0.65,
    "sidebar_hover": 0.08, "selection": 0.22, "accent_hover": 0.12,
})
BACKGROUND_ROLES = ("window", "surface")


def _recipes(normal, hover, selected, disabled):
    return MappingProxyType({VisualState.NORMAL: normal, VisualState.HOVER: hover,
                             VisualState.SELECTED: selected, VisualState.SELECTED_HOVER: selected,
                             VisualState.DISABLED: disabled})


DISABLED_RECIPE = ColorRecipe("disabled_bg", "disabled_text", "disabled_border")
FIELD_ICON_COLORS = MappingProxyType({
    VisualState.NORMAL: "muted", VisualState.HOVER: "text",
    VisualState.SELECTED: "accent_text", VisualState.SELECTED_HOVER: "accent_text",
    VisualState.DISABLED: "disabled_text",
})
BUTTON_RECIPES = MappingProxyType({
    ButtonVariant.SECONDARY: _recipes(ColorRecipe("surface", "text", "border"), ColorRecipe("hover", "text", "border"),
                                     ColorRecipe("selection", "selection_text", "accent"), DISABLED_RECIPE),
    ButtonVariant.PRIMARY: _recipes(ColorRecipe("accent", "on_accent", "accent"), ColorRecipe("accent_hover", "on_accent", "accent_hover"),
                                   ColorRecipe("accent_hover", "on_accent", "accent_hover"), DISABLED_RECIPE),
    ButtonVariant.DANGER: _recipes(ColorRecipe("error", "on_error", "error"), ColorRecipe("error_hover", "on_error", "error_hover"),
                                  ColorRecipe("error_hover", "on_error", "error_hover"), DISABLED_RECIPE),
    ButtonVariant.NAVIGATION: _recipes(ColorRecipe("sidebar", "muted", "sidebar"), ColorRecipe("sidebar_hover", "text", "sidebar_hover"),
                                      ColorRecipe("selection", "selection_text", "selection"), DISABLED_RECIPE),
    ButtonVariant.FIELD_ACTION: _recipes(ColorRecipe("surface", "muted", "surface"), ColorRecipe("hover", "text", "hover"),
                                        ColorRecipe("selection", "selection_text", "selection"), DISABLED_RECIPE),
    ButtonVariant.TOOL: _recipes(ColorRecipe("subtle", "text", "subtle"), ColorRecipe("tool_hover", "text", "tool_hover"),
                                ColorRecipe("selection", "selection_text", "selection"),
                                ColorRecipe("subtle", "disabled_text", "subtle")),
})


@dataclass(frozen=True)
class StyleSpec:
    metrics: Mapping[str, MetricRule]
    layouts: Mapping[LayoutRole, LayoutRecipe]
    fonts: Mapping[TextRole, FontRule]
    buttons: Mapping[ButtonVariant, Mapping[VisualState, ColorRecipe]]
    field_icon_colors: Mapping[VisualState, str]
    motions: Mapping[MotionRole, MotionRule]


STYLE_SPEC = StyleSpec(METRICS, LAYOUTS, FONT_RULES, BUTTON_RECIPES, FIELD_ICON_COLORS, MOTIONS)


@dataclass(frozen=True)
class ResolvedStyle:
    preferences: AppearanceSettings
    mode: ThemeMode
    colors: Mapping[str, str]
    metrics: Mapping[str, int]
    spec: StyleSpec

    def metric(self, name: str) -> int:
        return self.metrics[name]

    def motion(self, role: MotionRole) -> ResolvedMotion:
        return self.spec.motions[MotionRole(role)].resolve(self.preferences.ui_scale)

    def font_points(self, role: TextRole = TextRole.BODY) -> float:
        return self.preferences.font_size * self.preferences.ui_scale * self.spec.fonts[role].multiplier

    def button_colors(self, variant: ButtonVariant, state: VisualState) -> tuple[str, str, str]:
        recipe = self.spec.buttons[variant][state]
        return tuple(self.colors[key] for key in (recipe.background, recipe.foreground, recipe.border))

    def field_icon_color(self, state: VisualState) -> str:
        return self.colors[self.spec.field_icon_colors[state]]

    def layout(self, role: LayoutRole) -> tuple[tuple[int, int, int, int], int]:
        recipe = self.spec.layouts[role]
        return tuple(self.metric(name) for name in recipe.margins), self.metric(recipe.spacing)


def resolve_style(preferences: AppearanceSettings, spec: StyleSpec = STYLE_SPEC, *,
                  system_mode: ThemeMode = ThemeMode.LIGHT) -> ResolvedStyle:
    mode = preferences.effective_mode(system_mode)
    colors = dict(LIGHT_COLORS if mode is ThemeMode.LIGHT else DARK_COLORS)
    colors["log_surface"] = colors["window"]
    colors["scrim"] = "#69000000"
    custom = preferences.colors_for(mode)
    background = custom.background or colors["window"]
    foreground = custom.foreground or colors["text"]
    accent = custom.accent or DEFAULT_ACCENTS[mode]
    colors.update({role: background for role in BACKGROUND_ROLES})
    colors["page_background"] = custom.page_background or colors["page_background"]
    secondary = custom.secondary_background or colors["secondary_surface"]
    colors.update(secondary_surface=secondary, subtle=secondary)
    colors.update(text=foreground, tooltip_bg=secondary, tooltip_text=legible_text(foreground, secondary), accent=accent)
    for role in ("muted", "border", "control_outline", "hover", "header_disabled"):
        colors[role] = blend(background, foreground, COLOR_BLEND_WEIGHTS[role])
    header = colors["table_header"]
    line_weight = COLOR_BLEND_WEIGHTS["table_line"]
    colors["table_grid"] = blend(secondary, contrasting_text(secondary), line_weight)
    colors["table_header_line"] = blend(header, contrasting_text(header), line_weight)
    colors["table_header_text"] = legible_text(colors["muted"], header)
    colors["table_header_active"] = legible_text(accent, header)
    # Keep disabled surfaces distinct even when the user chooses a low-contrast foreground.
    neutral = contrasting_text(background)
    for role in ("disabled_bg", "disabled_border"):
        colors[role] = blend(background, neutral, COLOR_BLEND_WEIGHTS[role])
    muted_text = blend(background, foreground, COLOR_BLEND_WEIGHTS["disabled_text"])
    colors["disabled_text"] = legible_text(muted_text, colors["disabled_bg"])
    colors["tool_hover"] = blend(secondary, foreground, COLOR_BLEND_WEIGHTS["hover"])
    colors["sidebar_hover"] = blend(colors["sidebar"], foreground, COLOR_BLEND_WEIGHTS["sidebar_hover"])
    colors["selection"] = blend(background, accent, COLOR_BLEND_WEIGHTS["selection"])
    colors["selection_text"] = legible_text(foreground, colors["selection"])
    colors["accent_text"] = legible_text(accent, background)
    colors["on_accent"] = contrasting_text(accent)
    colors["accent_hover"] = blend(accent, contrasting_text(colors["on_accent"]), COLOR_BLEND_WEIGHTS["accent_hover"])
    metrics = {name: rule.resolve(preferences.ui_scale) for name, rule in spec.metrics.items()}
    # The panel frame already reserves one border on each side. Match the
    # toolbar's text origin and center line after rounding for the UI scale.
    metrics["pane_inset_x"] = metrics["padding_x"] - metrics["border"]
    metrics["pane_footer"] = metrics["padding_x"] - (metrics["splitter_handle"] - 1) // 2
    metrics["pane_title_top"] = (metrics["toolbar_height"] - 1) // 2 - (metrics["header_action"] - 1) // 2
    return ResolvedStyle(preferences, mode, MappingProxyType(colors), MappingProxyType(metrics), spec)
