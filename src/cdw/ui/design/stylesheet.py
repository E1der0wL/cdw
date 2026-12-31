"""QSS generation. All color and dimension choices come from StyleSpec."""

from qtpy.QtWidgets import QApplication, QStyle

from cdw.ui.design.spec import ButtonVariant, ResolvedStyle, TextRole, VisualState

STATE_SELECTORS = {
    VisualState.NORMAL: "", VisualState.HOVER: ":hover", VisualState.SELECTED: ":checked",
    VisualState.SELECTED_HOVER: ":checked:hover:enabled", VisualState.DISABLED: ":disabled",
}
BASE_QSS = """
QWidget {{ color: {text}; }}
QMainWindow, QDialog, QWidget[cdwSurface="window"] {{ background: {window}; }}
QWidget[cdwSurface="page"] {{ background: {page_background}; }}
QWidget[cdwSurface="filterSort"] {{ background: {subtle}; border-radius: {header_radius}px; }}
QWidget[cdwSurface="filterSort"] QPushButton[cdwHeaderAction="true"]:checked {{ background: {selection}; color: {accent_text}; }}
QWidget[cdwSurface="panel"] {{ background: {sidebar}; }}
QWidget[cdwSurface="popup"] {{ background: {surface}; border: none; border-radius: {popup_radius}px; }}
QDialog[cdwSurface="popup"], QDialog[cdwAlert="true"] {{
    background: {surface}; border: {border_width}px solid {border}; border-radius: {popup_radius}px; }}
QFrame[cdwSurface="card"] {{ background: {secondary_surface}; border: {border_width}px solid {border}; border-radius: {radius}px; }}
QWidget[cdwSurface="pageBody"], QWidget[cdwSurface="workspaceEditor"] {{
    background: {window}; border: {border_width}px solid {border}; border-radius: {radius}px; }}
QWidget[cdwSurface="columnPicker"] {{ background: {surface}; border: {border_width}px solid {border};
    border-top: none; border-bottom-left-radius: {radius}px; border-bottom-right-radius: {radius}px; }}
QListView[cdwColumns="true"] {{ background: {surface}; border: none; outline: none; }}
QWidget[cdwSurface="section"] {{ background: transparent; border: none; }}
QLabel {{ background: transparent; border: none; }}
QLabel:disabled, QCheckBox:disabled, QRadioButton:disabled {{ color: {disabled_text}; }}
QCheckBox[cdwManaged="true"] {{ padding: 0; }}
QCheckBox[cdwFieldCheck="true"] {{ padding: 0 {field_text_inset}px; }}
QCheckBox[cdwManaged="true"]::indicator, QAbstractItemView[cdwChecks="true"]::indicator {{
    width: {check_size}px; height: {check_size}px; background: transparent; border: none; }}
QPushButton {{ outline: none; border: {border_width}px solid {border}; border-radius: {radius}px;
    padding: {padding_y}px {padding_x}px; }}
QPushButton[cdwSplit="main"] {{ border-top-right-radius: 0; border-bottom-right-radius: 0; }}
QPushButton[cdwSplit="options"] {{ border-top-left-radius: 0; border-bottom-left-radius: 0; }}
QPushButton[cdwVariant="primary"][cdwSplit="options"]:enabled {{ border-left-color: {on_accent}; }}
QPushButton[cdwVariant="navigation"] {{ text-align: left; }}
QPushButton[cdwCompact="true"] {{ text-align: center; padding-left: 0; padding-right: 0; }}
QPushButton[cdwCell="true"] {{ border: none; border-bottom: {border_width}px solid {border}; border-radius: 0; padding: 0; }}
QPushButton[cdwVariant="field_action"] {{ border: none; border-radius: {underline_radius}px; padding: 0; }}
QLineEdit > QPushButton[cdwVariant="field_action"]:disabled {{ background: transparent; }}
QLineEdit, QTextEdit[cdwCommand="true"], QComboBox, QSpinBox, QDoubleSpinBox {{ background: {surface}; color: {text};
    border: none; border-bottom: {border_width}px solid {border}; border-radius: {underline_radius}px;
    padding: {padding_y}px {padding_x}px; selection-background-color: {selection}; selection-color: {selection_text}; }}
QLineEdit:focus, QTextEdit[cdwCommand="true"]:focus, QComboBox:focus, QSpinBox:focus, QDoubleSpinBox:focus, QPlainTextEdit:focus {{ border-color: {accent}; }}
QWidget[cdwSurface="tableRule"] {{ background: {table_header_line}; border: none; }}
QWidget[cdwSurface="schemaBar"] {{ background: {table_header}; border: none;
    border-top: {border_width}px solid {table_header_line}; }}
QWidget[cdwSurface="sidePanel"] {{ background: {window}; border: {border_width}px solid {border};
    border-radius: {radius}px; }}
QLineEdit[cdwEditorName="true"] {{ padding-left: 0; border-color: transparent; }}
QLineEdit[cdwEditorName="true"]:focus {{ border-color: {accent}; }}
/* Use a drop-down list for both editable and selection-only controls. */
QComboBox {{ combobox-popup: 0; padding-right: {field_button_width}px; }}
QComboBox:editable {{ padding-right: 0; }}
QComboBox[cdwChoiceHint="true"]:enabled {{ color: {muted}; }}
QComboBox:enabled:hover, QComboBox:enabled:on {{ border-color: {accent}; }}
QLineEdit:disabled, QComboBox:disabled, QSpinBox:disabled, QDoubleSpinBox:disabled,
QPlainTextEdit:disabled, QTextEdit:disabled {{
    color: {disabled_text}; background: {disabled_bg}; border-color: {disabled_border};
    selection-background-color: {disabled_border}; selection-color: {disabled_text}; }}
QComboBox::drop-down {{ subcontrol-origin: padding; subcontrol-position: top right;
    width: {field_button_width}px; background: transparent; border: none;
    border-radius: {underline_radius}px; }}
QComboBox::drop-down:hover, QComboBox::drop-down:on {{ background: {hover}; }}
QComboBox::drop-down:disabled {{ background: {disabled_bg}; }}
QComboBox::down-arrow {{ image: none; width: 0; height: 0; }}
QSpinBox, QDoubleSpinBox {{ padding-right: {field_button_width}px; }}
QSpinBox > QLineEdit, QDoubleSpinBox > QLineEdit {{ background: transparent; border: none; padding: 0; }}
QSpinBox::up-button, QSpinBox::down-button, QDoubleSpinBox::up-button, QDoubleSpinBox::down-button {{ subcontrol-origin: padding;
    width: {field_button_width}px; background: transparent; border: none; border-radius: {underline_radius}px; }}
QSpinBox::up-button, QDoubleSpinBox::up-button {{ subcontrol-position: top right; }}
QSpinBox::down-button, QDoubleSpinBox::down-button {{ subcontrol-position: bottom right; }}
QSpinBox::up-button:hover, QSpinBox::down-button:hover,
QDoubleSpinBox::up-button:hover, QDoubleSpinBox::down-button:hover {{ background: {hover}; }}
QSpinBox::up-button:disabled, QSpinBox::down-button:disabled,
QDoubleSpinBox::up-button:disabled, QDoubleSpinBox::down-button:disabled {{ background: transparent; }}
QSpinBox::up-arrow, QSpinBox::down-arrow, QDoubleSpinBox::up-arrow, QDoubleSpinBox::down-arrow {{ image: none; width: 0; height: 0; }}
QAbstractItemView[cdwCompletion="true"] {{ background: {surface}; color: {text}; border: {border_width}px solid {border}; padding: 0px; outline: none; }}
QComboBox QAbstractItemView {{ background: {surface}; color: {text};
    border: {border_width}px solid {control_outline}; border-radius: {popup_radius}px; padding: {gap_small}px; outline: none;
    selection-background-color: {selection}; selection-color: {selection_text}; }}
QComboBox QAbstractItemView::item {{ padding: {padding_y}px {padding_x}px; border-radius: {radius}px; }}
QComboBox QAbstractItemView::item:selected {{ background: {selection}; color: {selection_text}; }}
QPlainTextEdit {{ background: {secondary_surface}; color: {text}; border: {border_width}px solid {border};
    border-radius: {radius}px; padding: {padding_y}px; selection-background-color: {selection}; selection-color: {selection_text}; }}
QPlainTextEdit[cdwInlinePreview="true"] {{ background: transparent; border: none;
    padding: {padding_y}px {field_text_inset}px; }}
QDialogButtonBox[cdwOptions="true"] {{ button-layout: 1; }}
QTableView, QTreeView {{ outline: none; }}
QCalendarWidget QWidget#qt_calendar_navigationbar {{ background: {surface}; }}
QCalendarWidget QToolButton {{ color: {text}; background: {surface}; border: none; padding: {padding_y}px; }}
QCalendarWidget QToolButton:hover {{ background: {selection}; }}
QCalendarWidget QTableView {{ border: none; padding: 0; selection-background-color: {selection};
    selection-color: {selection_text}; }}
QTableView, QTreeWidget {{ background: {surface}; color: {text}; alternate-background-color: {subtle};
    border: {border_width}px solid {border}; border-radius: {radius}px; gridline-color: {table_grid}; selection-background-color: {selection}; selection-color: {selection_text}; }}
QTableView[cdwManaged="true"] {{ border: none; border-radius: 0; padding: 0; }}
QTableView[cdwManaged="true"]::item {{ padding: 0 {table_item_inset}px; }}
QTableView[cdwManaged="true"] QLineEdit {{ padding: 0 {table_field_inset}px; }}
QTableView[cdwManaged="true"] QLineEdit[cdwCellEditor="true"] {{ padding: 0 {table_editor_inset}px; }}
QTableView[cdwManaged="true"] QComboBox {{ padding-left: {padding_y}px; }}
QTableView[cdwManaged="true"] QComboBox:editable {{ padding-left: {table_field_inset}px; }}
QTableView QComboBox:enabled:hover:!focus:!on {{ border-color: {border}; }}
QTableView[cdwSchema="true"] QComboBox:enabled:hover:!focus:!on {{ border-color: transparent; }}
QTableView QComboBox::drop-down:hover:!on {{ background: transparent; }}
QTableView[cdwAttached="true"] {{
    border: {border_width}px solid {border}; border-radius: {radius}px; padding: {radius}px; }}
QPlainTextEdit[cdwAttached="true"], QTableView[cdwAttached="true"] {{
    border-top-left-radius: 0; border-top-right-radius: 0; border-top: none; }}
QPlainTextEdit[cdwAttached="true"]:focus {{ border-color: {border}; }}
QTableView[cdwSchema="true"] QPushButton[cdwCell="true"] {{
    border: none; border-radius: 0; padding: 0; }}
QTableView[cdwSchema="true"] QPushButton[cdwCell="true"]:!hover:!pressed {{ background: transparent; }}
QTableView[cdwSchema="true"] QComboBox::drop-down:disabled {{ background: transparent; }}
QTableView[cdwSchema="true"] QLineEdit, QTableView[cdwSchema="true"] QComboBox {{
    background: transparent; border-color: transparent; }}
QTableView[cdwSchema="true"] QLineEdit:focus, QTableView[cdwSchema="true"] QComboBox:focus {{
    background: transparent; border-color: {accent}; }}
QTableView[cdwMapping="true"] QLineEdit:enabled, QTableView[cdwMapping="true"] QComboBox:enabled {{
    background: transparent; }}
QTreeWidget {{ background: transparent; border: none; padding: {section_padding}px; }}
QTreeWidget[cdwInsetTree="true"] {{ padding: 0; }}
QListView[cdwFilterValues="true"] {{ background: transparent; border: none; padding: 0; outline: none; }}
QListView[cdwFilterValues="true"]::item, QTreeWidget[cdwFilterValues="true"]::item {{ min-height: {header_action}px; }}
QTreeWidget[cdwSourceList="true"]::item {{ padding: {gap_small}px; border-radius: {radius}px; }}
QTreeWidget[cdwSourceList="true"]::item:selected {{ background: {selection}; color: {selection_text}; }}
QHeaderView::section, QTableCornerButton::section {{
    background: {table_header}; color: {table_header_text}; border: none;
    border-right: {border_width}px solid {table_header_line};
    border-bottom: {border_width}px solid {table_header_line}; }}
QHeaderView::section {{ padding: {padding_y}px; }}
QListWidget[cdwPanelList="true"] {{ background: {window}; alternate-background-color: {subtle};
    border: none; padding: 0; outline: none; }}
QTreeWidget QHeaderView {{ background: {window}; }}
QTreeWidget QHeaderView::section {{ background: {window}; color: {text}; border: none;
    padding: 0 {tree_item_inset}px; min-height: {control_height}px; }}
QTabWidget::pane {{ border: none; background: transparent; }}
QTabBar {{ background: transparent; border: none; }}
QTabBar::tab {{ padding: {padding_y}px {padding_x}px; background: transparent; color: {muted};
    margin: 0; border: {border_width}px solid transparent; border-bottom: none;
    border-radius: {underline_radius}px; }}
QTabBar::tab:selected {{ color: {accent_text}; }}
QTabBar[cdwUnderlined="true"]::tab {{ padding: {gap_small}px {padding_x}px; border: none; }}
QTabBar[cdwUnderlined="true"]::tab:first {{ margin-left: {padding_x}px; }}
QTabBar[cdwOptionTabs="true"]::tab:first {{ margin-left: 0; padding-left: {option_tab_inset}px; }}
QTabBar[cdwUnderlined="true"]::tab:selected {{ color: {accent_text}; font-weight: bold; }}
QTabBar::tab:hover {{ color: {text}; }}
QTabBar::tab:disabled {{ color: {disabled_text}; background: {disabled_bg}; }}
QTabBar::tear {{ image: none; width: 0; border: none; }}
QTabBar QPushButton[cdwVariant="field_action"] {{ background: transparent; margin: 0; padding: 0; }}
QTabBar QToolButton {{ background: {secondary_surface}; color: {text}; border: none;
    border-radius: {radius}px; margin: {border_width}px; }}
QFileDialog QTreeView::item {{ padding: {header_padding_y}px 0; }}
QFileDialog QToolButton {{ background: transparent; border: none;
    border-radius: {header_radius}px; padding: {padding_y}px; }}
QFileDialog QToolButton:disabled {{ background: transparent; color: {header_disabled}; }}
QFileDialog QToolButton:enabled:hover {{ background: {hover}; }}
QFileDialog QToolButton#listModeButton, QFileDialog QToolButton#detailModeButton {{
    border-bottom: {header_padding_y}px solid transparent; border-radius: 0; }}
QFileDialog QToolButton#listModeButton:pressed, QFileDialog QToolButton#detailModeButton:pressed {{
    border-bottom-color: {accent}; }}
QTabBar QToolButton:disabled {{ color: {disabled_text}; background: {disabled_bg}; }}
QStatusBar {{ background: {log_surface}; border-top: {border_width}px solid {border}; }}
QStatusBar::item {{ border: none; }}
QStatusBar[cdwClickable="true"]:hover {{ background: {log_surface}; }}
QStatusBar[cdwClickable="true"]:focus {{ border-top-color: {accent}; }}
QSplitter::handle {{ background: {border}; }}
QSplitter[cdwSectionSplit="true"]::handle, QSplitter[cdwSectionSplit="true"]::handle:hover {{ background: transparent; }}
QScrollArea {{ border: none; background: transparent; }}
QScrollBar:vertical {{ background: {subtle}; width: {gap}px; margin: 0; }}
QScrollBar:horizontal {{ background: {subtle}; height: {gap}px; margin: 0; }}
QScrollBar::handle {{ background: {border}; border-radius: {radius}px; min-width: {gap}px; min-height: {gap}px; }}
QScrollBar::add-line, QScrollBar::sub-line {{ width: 0; height: 0; }}
QScrollBar::add-page, QScrollBar::sub-page {{ background: transparent; }}
/* Qt already adds the tooltip frame width to the label margin on all sides. */
QToolTip, QToolTip[cdwSurface="popup"] {{ background: {tooltip_bg}; color: {tooltip_text};
    border: {border_width}px solid {control_outline}; border-radius: {popup_radius}px;
    padding: 0 {tooltip_padding_x}px; }}
QMenu, QMenu[cdwSurface="popup"] {{ background: {surface}; color: {text}; border-radius: {popup_radius}px;
    border: {border_width}px solid {control_outline}; padding: {header_gap}px; }}
QMenu::separator {{ height: {border_width}px; background: {border}; margin: {header_gap}px; }}
QMenu::item:selected {{ background: {selection}; color: {selection_text}; }}
QMenu::item:disabled {{ color: {disabled_text}; background: {disabled_bg}; }}
QTreeWidget::item:disabled {{ color: {disabled_text}; }}
"""


def build_stylesheet(style: ResolvedStyle) -> str:
    tokens = dict(style.colors)
    tokens.update(style.metrics)
    # "border" is a semantic color; geometry has its own explicit name.
    tokens["border"] = style.colors["border"]
    tokens["border_width"] = style.metric("border")
    # QLineEdit adds a fixed two-pixel text margin inside its stylesheet padding.
    tokens["field_text_inset"] = style.metric("padding_x") + 2
    # Match the header's text inset after Qt adds its own item text margin.
    item_margin = QApplication.style().pixelMetric(QStyle.PM_FocusFrameHMargin) + 1
    tokens["tree_item_inset"] = item_margin
    header_inset = style.metric("padding_y")
    tokens["table_item_inset"] = max(0, header_inset - item_margin)
    tokens["table_field_inset"] = max(0, header_inset - 2)
    # Delegate editors start inside the item padding, embedded fields at the cell edge.
    tokens["table_editor_inset"] = max(0, header_inset - tokens["table_item_inset"] - 2)
    tokens["option_tab_inset"] = style.metric("padding_x") - style.metric("tool_padding")
    sections = [BASE_QSS.format(**tokens)]
    for role in TextRole:
        color = style.colors[style.spec.fonts[role].color]
        sections.append(f'QLabel[cdwTextRole="{role.value}"]:enabled {{ color: {color}; }}')
    for variant in ButtonVariant:
        button = f'QPushButton[cdwVariant="{variant.value}"]'
        for state, selector in STATE_SELECTORS.items():
            background, foreground, border = style.button_colors(variant, state)
            target = f"{button}{selector}"
            if state == VisualState.HOVER:
                target += f", {button}:focus"
            sections.append(f'{target} '
                            f'{{ background: {background}; color: {foreground}; border-color: {border}; }}')
    sections.append('QPushButton[cdwVariant="field_action"] { border: none; }')
    sections.append(f'QPushButton[cdwVariant="tool"] {{ border: none; padding: 0 {tokens["gap_small"]}px; }}')
    sections.append('QPushButton[cdwVariant="tool"][cdwCompact="true"] { padding: 0; }')
    sections.append("""
QWidget[cdwSurface="findBar"] {{
    background: {secondary_surface}; border: {border_width}px solid {border};
    border-radius: {header_radius}px; }}
QPushButton[cdwVariant="tool"][cdwBesideField="true"] {{ background: transparent; }}
QPushButton[cdwVariant="tool"][cdwBesideField="true"]:hover:enabled,
QPushButton[cdwVariant="tool"][cdwBesideField="true"]:focus:enabled {{ border: none; background: {hover}; }}
QLineEdit[cdwOutlined="true"], QComboBox[cdwOutlined="true"] {{
    background: {surface}; border: {border_width}px solid {control_outline};
    border-radius: {header_radius}px; padding: 0 {gap_small}px; }}
QComboBox[cdwOutlined="true"] {{ padding-right: {field_button_width}px; }}
QLineEdit[cdwOutlined="true"]:focus, QComboBox[cdwOutlined="true"]:focus,
QComboBox[cdwOutlined="true"]:on {{ border-color: {accent}; }}
QLineEdit[cdwOutlined="true"]:disabled, QComboBox[cdwOutlined="true"]:disabled {{
    background: {disabled_bg}; border-color: {disabled_border}; }}
QLineEdit[cdwOutlined="true"] QPushButton[cdwVariant="field_action"] {{ border-radius: {header_radius}px; }}
QLineEdit[cdwOutlined="true"] QPushButton[cdwVariant="field_action"]:!hover:!focus {{ background: transparent; }}
QWidget[cdwSurface="findBar"] QPushButton[cdwVariant="tool"] {{ border-radius: {header_radius}px; }}
QWidget[cdwSurface="findBar"] QPushButton[cdwVariant="tool"]:!checked {{ background: transparent; }}
QWidget[cdwSurface="findBar"] QPushButton[cdwVariant="tool"]:hover:enabled,
QWidget[cdwSurface="findBar"] QPushButton[cdwVariant="tool"]:focus:enabled {{ background: {tool_hover}; }}
QWidget[cdwSurface="findBar"] QPushButton[cdwVariant="tool"]:checked:enabled {{ background: {selection}; }}
QWidget[cdwSurface="editorBar"] QPushButton[cdwVariant="tool"] {{ background: transparent; }}
QWidget[cdwSurface="editorBar"] QPushButton[cdwVariant="tool"]:enabled:hover,
QWidget[cdwSurface="editorBar"] QPushButton[cdwVariant="tool"]:enabled:focus {{ background: {hover}; }}
QWidget[cdwSurface="editorBar"] QPushButton[cdwVariant="primary"] {{ padding: 0 {padding_x}px; }}
QPushButton[cdwHeaderAction="true"] {{
    background: transparent; color: {text}; border: {border_width}px solid transparent;
    border-radius: {header_radius}px; padding: 0 {gap_small}px; }}
QPushButton[cdwHeaderAction="true"][cdwFilterHeading="true"]:enabled {{
    padding: 0; background: transparent; border-color: transparent; color: {text}; }}
QPushButton[cdwFilterHeading="true"]:enabled:hover, QPushButton[cdwFilterHeading="true"]:enabled:focus {{
    background: {hover}; }}
QDialog[cdwSurface="popup"] QPushButton[cdwVariant="tool"]:enabled:!hover:!checked:!focus {{ background: transparent; }}
QPushButton[cdwHeaderAction="true"][cdwCompact="true"] {{ padding: 0; }}
QPushButton[cdwHeaderAction="true"]:enabled:focus,
QPushButton[cdwHeaderAction="true"]:enabled:hover {{ background: {hover}; color: {text}; border-color: transparent; }}
QPushButton[cdwHeaderAction="true"]:enabled:pressed {{ background: {selection}; }}
QPushButton[cdwHeaderAction="true"][cdwVariant="primary"]:enabled {{ color: {accent_text}; }}
QPushButton[cdwHeaderAction="true"]:disabled {{ background: transparent; color: {header_disabled}; border-color: transparent; }}
""".format(**tokens))
    return "\n".join(sections)
