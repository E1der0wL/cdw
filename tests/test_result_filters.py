"""Public filtering contracts and actual header/popup interactions."""

from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
import os
from pathlib import Path

import pytest
from qtpy.QtCore import QDate, Qt
from qtpy.QtGui import QColor, QFontDatabase, QFontMetrics
from qtpy.QtTest import QTest
from qtpy.QtWidgets import QApplication

from cdw.domain.appearance import AppearanceSettings, ThemeMode
from cdw.domain.contracts import QueryResult
from cdw.infrastructure.duckdb_types import column_kind
from cdw.application.service import ApplicationService
from cdw.config import build_config
from cdw.domain.filtering import (
    ColumnFilter, ColumnKind, FilterOperator, compile_filter, distinct_values, value_key,
)
from cdw.ui.design.manager import ThemeManager
from cdw.ui.models import ResultTableModel
from cdw.ui.result_table import ResultTablePane
from cdw.ui.temporal import TemporalPicker


@pytest.fixture(scope="module")
def application():
    app = QApplication.instance() or QApplication([])
    if os.name == "nt" and os.environ.get("QT_QPA_PLATFORM") == "offscreen":
        for filename in ("malgun.ttf", "malgunbd.ttf", "consola.ttf"):
            QFontDatabase.addApplicationFont(str(Path(os.environ["WINDIR"]) / "Fonts" / filename))
    return app


@pytest.fixture
def pane_factory(application):
    manager = ThemeManager()
    manager.activate()
    panes = []

    def create(rows, types=("INTEGER", "VARCHAR"), columns=None):
        result = QueryResult(columns or tuple(f"column_{index}" for index in range(len(types))),
                             types, tuple(tuple(row) for row in rows), False, 0.125, tuple(column_kind(dtype) for dtype in types))
        pane = ResultTablePane(result, theme=manager)
        pane.resize(800, 480)
        pane.show()
        panes.append(pane)
        application.processEvents()
        return pane

    yield create
    for pane in panes:
        pane.close()
        pane.deleteLater()
    application.processEvents()


def test_color_switch_preserves_widths_and_cached_values_without_remeasuring(application, pane_factory, monkeypatch):
    pane = pane_factory(((i, str(i % 5)) for i in range(30000)))
    pane.view.setColumnWidth(0, 232)
    pane.proxy.sort(0, Qt.DescendingOrder)
    choices = pane.proxy.choices(1)
    keys = pane.proxy._keys[0]
    changes, measurements = [], []
    pane.source_model.dataChanged.connect(lambda *_: changes.append(True))
    monkeypatch.setattr(pane.view, "_content_width", lambda col: measurements.append(col) or 10)
    pane.theme.set_preferences(AppearanceSettings(mode=ThemeMode.DARK))
    application.processEvents()
    assert not changes and not measurements
    assert pane.view.columnWidth(0) == 232
    assert pane.proxy.choices(1) is choices and pane.proxy._keys[0] is keys
    assert pane.proxy.index(0, 0).data() == "29999"
    pane.theme.set_preferences(AppearanceSettings(mode=ThemeMode.DARK, ui_scale=1.25))
    application.processEvents()
    assert measurements


def test_wide_result_samples_widths_without_scanning_or_hiding_rows(pane_factory):
    class Text(str):
        reads = 0

        def __str__(self):
            Text.reads += 1
            return super().__str__()

    columns = 110
    pane = pane_factory(((Text(str(i)),) * columns for i in range(1000)), types=("VARCHAR",) * columns)
    assert pane.proxy.sourceModel() is pane.source_model
    Text.reads = 0
    pane.view.fit_columns()
    assert columns <= Text.reads <= pane.view.SAMPLE_CELLS
    assert pane.proxy.rowCount() == 1000
    assert pane.proxy.index(999, columns - 1).data() == "999"
    pane.view.setColumnWidth(0, 230)
    pane.proxy.sort(0, Qt.DescendingOrder)
    assert pane.view.columnWidth(0) == 230
    assert pane.proxy.index(0, 0).data() == "999"
    assert pane.row_indices()[0] == 999


@pytest.mark.parametrize("operator,first,second,expected", [
    (FilterOperator.GREATER_EQUAL, "2", "", [2, 3, 10]),
    (FilterOperator.LESS_EQUAL, "2", "", [1, 2]),
    (FilterOperator.GREATER, "2", "", [3, 10]),
    (FilterOperator.LESS, "2", "", [1]),
    (FilterOperator.BETWEEN, "2", "3", [2, 3]),
])
def test_numeric_ranges_are_typed_and_inclusive_where_requested(operator, first, second, expected):
    predicate = compile_filter(ColumnKind.NUMBER, ColumnFilter(operator, first, second))
    assert [value for value in (None, 1, 2, 3, 10) if predicate(value)] == expected


def test_precise_numbers_are_not_rounded_or_collapsed():
    first = Decimal("123456789012345678901234567890.1234567")
    second = Decimal("123456789012345678901234567890.1234568")
    predicate = compile_filter(ColumnKind.NUMBER, ColumnFilter(FilterOperator.GREATER, str(first)))
    assert not predicate(first) and predicate(second)
    assert value_key(first) != value_key(second)
    assert value_key(Decimal("2.00")) == value_key(2)
    assert value_key(Decimal("-0.00")) == value_key(0)


def test_duplicates_null_and_blank_are_separate_choices():
    choices = distinct_values((None, "", "NULL", "red", "red"), ColumnKind.TEXT)
    assert len(choices) == 4
    assert next(choice for choice in choices if choice.value == "red").count == 2
    predicate = compile_filter(ColumnKind.TEXT, ColumnFilter(selected_keys=frozenset((value_key(None), value_key("")))))
    assert predicate(None) and predicate("")
    assert not predicate("NULL") and not predicate("red")
    assert not compile_filter(ColumnKind.TEXT, ColumnFilter(selected_keys=frozenset()))("")


def test_calendar_and_timezone_ranges():
    predicate = compile_filter(ColumnKind.DATE, ColumnFilter(FilterOperator.BETWEEN, "2026-02-01", "2026-03-01"))
    assert predicate(date(2026, 2, 1)) and predicate(date(2026, 3, 1))
    assert not predicate(date(2026, 1, 31))
    instant = compile_filter(ColumnKind.DATETIME, ColumnFilter(FilterOperator.EQUAL, "2026-01-01T09:00:00+09:00"))
    assert instant(datetime(2026, 1, 1, tzinfo=timezone.utc))
    assert instant(datetime(2026, 1, 1))


@pytest.mark.parametrize("kind,specification", [
    (ColumnKind.NUMBER, ColumnFilter(FilterOperator.GREATER, "letters")),
    (ColumnKind.NUMBER, ColumnFilter(FilterOperator.LESS, "NaN")),
    (ColumnKind.NUMBER, ColumnFilter(FilterOperator.BETWEEN, "3", "2")),
    (ColumnKind.DATE, ColumnFilter(FilterOperator.EQUAL, "2026-02-30")),
    (ColumnKind.TIME, ColumnFilter(FilterOperator.EQUAL, "25:00:00")),
    (ColumnKind.TIME, ColumnFilter(FilterOperator.BETWEEN, "18:00", "09:00")),
    (ColumnKind.NUMBER, ColumnFilter(FilterOperator.REGEX, "^2")),
    (ColumnKind.TEXT, ColumnFilter(FilterOperator.BETWEEN, "a", "z")),
    (ColumnKind.TEXT, ColumnFilter(FilterOperator.REGEX, "[")),
])
def test_invalid_conditions_are_rejected(kind, specification):
    with pytest.raises(ValueError):
        compile_filter(kind, specification)


def test_numeric_sort_null_last_ties_stable_and_clear_restores_source(pane_factory):
    pane = pane_factory([(10, "a"), (2, "b"), (None, "c"), (2, "d")])
    pane.proxy.sort(0, Qt.AscendingOrder)
    assert pane.row_indices() == (1, 3, 0, 2)
    pane.proxy.sort(0, Qt.DescendingOrder)
    assert pane.row_indices() == (0, 1, 3, 2)
    pane.proxy.sort(-1)
    assert pane.row_indices() == (0, 1, 2, 3)


def test_filters_intersect_and_failed_update_keeps_last_result(pane_factory):
    pane = pane_factory([(1, "apple"), (2, "Apricot"), (3, "banana"), (4, "apple"), (5, None)])
    pane.proxy.apply_filter(0, ColumnFilter(FilterOperator.BETWEEN, "2", "4"))
    pane.proxy.apply_filter(1, ColumnFilter(FilterOperator.REGEX, "(?i)^a"))
    assert pane.row_indices() == (1, 3)
    with pytest.raises(ValueError):
        pane.proxy.apply_filter(1, ColumnFilter(FilterOperator.REGEX, "["))
    assert pane.row_indices() == (1, 3)
    pane.proxy.apply_filter(1, ColumnFilter(FilterOperator.CONTAINS, "APP", selected_keys=frozenset((value_key("apple"),))))
    assert pane.row_indices() == (3,)
    pane.proxy.clear_filter(0)
    assert pane.row_indices() == (0, 3)


def test_independent_tabs_and_raw_snapshot_values(pane_factory):
    long_text = "x" * (ResultTableModel.MAX_CELL_CHARACTERS + 100)
    rows = [(2, long_text), (1, "short")]
    first, second = pane_factory(rows), pane_factory(rows)
    first.proxy.sort(0, Qt.AscendingOrder)
    first.proxy.apply_filter(0, ColumnFilter(FilterOperator.GREATER_EQUAL, "2"))
    assert first.row_indices() == (0,) and second.row_indices() == (0, 1)
    result = first.current_result()
    assert result.rows == ((2, long_text),)
    assert result.columns == first.source_model.result.columns
    assert result.types == ("INTEGER", "VARCHAR")
    assert first.source_model.result.rows == tuple(rows)
    assert first.source_model.data(first.source_model.index(0, 1), ResultTableModel.RAW_VALUE_ROLE) == long_text
    assert first.source_model.data(first.source_model.index(0, 1)) != long_text


def test_header_button_opens_popup_and_apply_is_explicit(application, pane_factory):
    pane = pane_factory([(1, "one"), (2, "two"), (10, "ten")])
    QTest.mouseClick(pane.header.viewport(), Qt.LeftButton, pos=pane.header.button_rect(0).center())
    application.processEvents()
    popup = pane.filter_popup
    assert popup is not None and popup.isVisible()
    assert popup.windowFlags() & Qt.NoDropShadowWindowHint
    assert not popup.testAttribute(Qt.WA_TranslucentBackground)
    assert popup.mask().isEmpty()
    frame = popup.grab().toImage()
    for x in (0, frame.width() - 1):
        for y in (0, frame.height() - 1):
            assert frame.pixelColor(x, y) == QColor(popup.theme.current.colors["border"])
    popup.operator_combo.setCurrentIndex(popup.operator_combo.findData(FilterOperator.BETWEEN.value))
    popup.lower_edit.setText("2")
    popup.upper_edit.setText("10")
    assert pane.row_indices() == (0, 1, 2)
    QTest.mouseClick(popup.apply_button, Qt.LeftButton)
    assert pane.row_indices() == (1, 2) and not popup.isVisible()


def test_initial_column_width_keeps_full_header_and_sort_marker_visible(application, pane_factory):
    pane = pane_factory([(42.5, "healthy")], types=("DOUBLE", "VARCHAR"), columns=("cpu_percent", "status"))
    metrics = QFontMetrics(pane.header.font())
    initial_width = pane.header.sectionSize(0)
    for order, caption in ((Qt.AscendingOrder, "cpu_percent ↑"), (Qt.DescendingOrder, "cpu_percent ↓")):
        pane.proxy.sort(0, order)
        application.processEvents()
        available = pane.header.text_rect(0)
        assert pane.header.sectionSize(0) == initial_width
        assert metrics.elidedText(caption, Qt.ElideRight, available.width()) == caption
        assert available.right() < pane.header.button_rect(0).left()


def test_popup_validation_leaves_active_filter_unchanged(application, pane_factory):
    pane = pane_factory([(1, "one"), (2, "two")])
    pane.proxy.apply_filter(1, ColumnFilter(FilterOperator.EQUAL, "one"))
    popup = pane.open_filter(1)
    popup.operator_combo.setCurrentIndex(popup.operator_combo.findData(FilterOperator.REGEX.value))
    popup.lower_edit.setText("[")
    QTest.mouseClick(popup.apply_button, Qt.LeftButton)
    application.processEvents()
    assert popup.isVisible() and popup.error_label.isVisible()
    assert pane.row_indices() == (0,)
    assert pane.proxy.filter_for(1).operator is FilterOperator.EQUAL


def test_enter_in_condition_field_applies_filter_instead_of_sorting(application, pane_factory):
    pane = pane_factory([(10, "ten"), (2, "two"), (1, "one")])
    popup = pane.open_filter(0)
    popup.operator_combo.setCurrentIndex(popup.operator_combo.findData(FilterOperator.GREATER.value))
    popup.lower_edit.setText("2")
    popup.lower_edit.setFocus()
    application.processEvents()
    QTest.keyClick(popup.lower_edit, Qt.Key_Return)
    assert pane.row_indices() == (0,)
    assert pane.proxy.sortColumn() == -1
    assert not popup.isVisible()


def test_filter_popup_folds_without_losing_pending_input(application, pane_factory):
    pane = pane_factory([(1, "one"), (2, "two"), (10, "ten")])
    popup = pane.open_filter(0)
    assert popup.condition_button.text() == "조건"
    assert popup.selection_button.text() == "선택"
    assert popup.search_edit.placeholderText() == "검색"
    popup.operator_combo.setCurrentIndex(popup.operator_combo.findData("greater"))
    popup.lower_edit.setText("1")
    popup.search_edit.setText("10")
    popup.select_all.click()
    assert popup.summary.text() == "2개"
    opened = popup.height()
    popup.selection_button.click()
    popup.condition_button.click()
    application.processEvents()
    assert popup.height() < opened
    assert not popup.search_edit.isVisible() and not popup.lower_edit.isVisible()
    assert pane.row_indices() == (0, 1, 2)
    popup.condition_button.click()
    popup.selection_button.click()
    application.processEvents()
    assert popup.search_edit.text() == "10" and popup.lower_edit.text() == "1"
    assert popup.select_all.checkState() == Qt.Unchecked
    popup.apply_button.click()
    assert pane.row_indices() == (1,)


def test_search_selection_and_cancel_do_not_change_existing_filter(pane_factory):
    pane = pane_factory([(1, "apple"), (2, "banana"), (3, "apple")])
    popup = pane.open_filter(1)
    popup.search_edit.setText("app")
    assert popup.value_items[value_key("banana")].isHidden()
    QTest.mouseClick(popup.select_all, Qt.LeftButton)
    popup.search_edit.clear()
    assert not popup.value_items[value_key("banana")].isHidden()
    assert popup.value_items[value_key("apple")].checkState(0) == Qt.Unchecked
    assert pane.row_indices() == (0, 1, 2)
    QTest.mouseClick(popup.cancel_button, Qt.LeftButton)
    assert pane.row_indices() == (0, 1, 2)
    popup = pane.open_filter(1)
    popup.value_items[value_key("banana")].setCheckState(0, Qt.Unchecked)
    QTest.mouseClick(popup.apply_button, Qt.LeftButton)
    assert pane.row_indices() == (0, 2)


def test_date_tree_year_month_day_selection_and_timestamps(pane_factory):
    values = [datetime(2025, 12, 31, 9), datetime(2026, 1, 2, 9), datetime(2026, 1, 2, 18), datetime(2026, 2, 1), None]
    pane = pane_factory([(value,) for value in values], types=("TIMESTAMP",))
    popup = pane.open_filter(0)
    day = popup.value_items[value_key(values[1])]
    assert day is popup.value_items[value_key(values[2])]
    month, year = day.parent(), day.parent().parent()
    assert (day.text(0), month.text(0), year.text(0)) == ("02일", "01월", "2026년")
    QTest.mouseClick(popup.select_all, Qt.LeftButton)
    month.setCheckState(0, Qt.Checked)
    assert year.checkState(0) == Qt.PartiallyChecked
    QTest.mouseClick(popup.apply_button, Qt.LeftButton)
    assert pane.row_indices() == (1, 2)
    popup = pane.open_filter(0)
    assert popup.value_items[value_key(values[1])].checkState(0) == Qt.Checked
    year = popup.value_items[value_key(values[1])].parent().parent()
    year.setCheckState(0, Qt.Checked)
    QTest.mouseClick(popup.apply_button, Qt.LeftButton)
    assert pane.row_indices() == (1, 2, 3)


@pytest.mark.parametrize("dtype, start, step, labels", [
    ("DATE", date(2026, 1, 1), timedelta(days=1), ("2026년", "01월", "01일")),
    ("TIME", datetime(2026, 1, 1, 9), timedelta(seconds=1), ("09시", "00분", "00초")),
    ("TIMESTAMP", datetime(2026, 1, 1, 9), timedelta(seconds=1),
     ("2026년", "01월", "01일", "09시", "00분", "00초")),
])
def test_large_temporal_filters_keep_lazy_tree_and_selection(pane_factory, dtype, start, step, labels):
    data = [start + i * step for i in range(10001)]
    if dtype == "TIME":
        data = [stamp.time() for stamp in data]
    pane = pane_factory([(value,) for value in data], types=(dtype,))
    popup = pane.open_filter(0)
    root = popup.values_tree.topLevelItem(0)
    assert root.childCount() == 0
    popup.select_all.click()
    item = root
    for label in labels:
        assert item.text(0) == label
        if label != labels[-1]:
            item.setExpanded(True)
            item = item.child(0)
    item.setCheckState(0, Qt.Checked)
    assert root.checkState(0) == Qt.PartiallyChecked
    popup.apply_button.click()
    assert pane.row_indices() == (0,)


def test_search_in_a_temporal_branch_only_checks_matches(pane_factory):
    values = ["2026-01-02 12:45:01", "2026-01-02 12:45:02", "2026-01-02 13:00:00", None]
    pane = pane_factory([(v,) for v in values], types=("TIMESTAMP",))
    popup = pane.open_filter(0)
    popup.select_all.click()
    popup.search_edit.setText("12:45")
    popup.values_tree.topLevelItem(0).setCheckState(0, Qt.Checked)
    popup.search_edit.clear()
    assert popup.values_tree.counts() == (2, 4, 2)
    popup.apply_button.click()
    assert pane.row_indices() == (0, 1)


@pytest.mark.parametrize("dtype, expected", [
    ("DATE", "2028-02-29"), ("TIME", "15:04:05"), ("TIMESTAMP", "2028-02-29 15:04:05"),
])
def test_temporal_pickers_in_both_range_fields(application, pane_factory, dtype, expected):
    pane = pane_factory([(expected,)], types=(dtype,))
    popup = pane.open_filter(0)
    popup.operator_combo.setCurrentIndex(popup.operator_combo.findData("between"))
    application.processEvents()
    for edit in (popup.lower_edit, popup.upper_edit):
        assert edit.action_button.isVisible()
        assert edit.action_button.geometry().right() == edit.rect().right()
        QTest.mouseClick(edit.action_button, Qt.LeftButton)
        picker = application.activePopupWidget()
        assert isinstance(picker, TemporalPicker)
        if picker.calendar:
            picker.calendar.setSelectedDate(QDate(2028, 2, 29))
        for box, n in zip(picker.clock, (15, 4, 5)):
            box.setCurrentIndex(n)
        QTest.mouseClick(picker.apply_button, Qt.LeftButton)
        assert popup.isVisible() and edit.text() == expected
    popup.lower_edit.action_button.click()
    QTest.keyClick(application.activePopupWidget(), Qt.Key_Escape)
    assert popup.lower_edit.text() == expected and popup.isVisible()
    popup.apply_button.click()
    assert not popup.isVisible() and pane.row_indices() == (0,)


def test_empty_result_keeps_schema_and_keyboard_sort_controls(application, pane_factory):
    empty = pane_factory([], types=("DATE",))
    assert empty.current_result().types == ("DATE",) and empty.row_indices() == ()
    popup = empty.open_filter(0)
    assert not popup.select_all.isEnabled()
    QTest.mouseClick(popup.apply_button, Qt.LeftButton)
    pane = pane_factory([(2, "b"), (1, "a")])
    pane.view.setCurrentIndex(pane.proxy.index(0, 0))
    QTest.keyClick(pane.view, Qt.Key_Down, Qt.AltModifier)
    application.processEvents()
    QTest.mouseClick(pane.filter_popup.ascending_button, Qt.LeftButton)
    assert pane.row_indices() == (1, 0)
    popup = pane.open_filter(0)
    QTest.mouseClick(popup.unsort_button, Qt.LeftButton)
    assert pane.row_indices() == (0, 1)


@pytest.mark.parametrize("expression,kind,label", [
    ("42::DECIMAL(12, 2)", ColumnKind.NUMBER, "숫자"),
    ("DATE '2026-11-01'", ColumnKind.DATE, "날짜"),
    ("TIMESTAMP '2026-11-01 09:30:00'", ColumnKind.DATETIME, "날짜·시각"),
    ("TIMESTAMPTZ '2026-11-01 09:30:00+09:00'", ColumnKind.DATETIME, "날짜·시각"),
    ("TIME '09:30:00'", ColumnKind.TIME, "시각"),
    ("TIMETZ '09:30:00+09:00'", ColumnKind.TIME, "시각"),
    ("'2026-11-01'::VARCHAR", ColumnKind.TEXT, "문자"),
    ("true", ColumnKind.BOOLEAN, "논리값"),
    ("[TIMESTAMP '2026-11-01 09:30:00']", ColumnKind.OTHER, "값 선택"),
    ("[42::DECIMAL(12, 2)]", ColumnKind.OTHER, "값 선택"),
])
def test_filter_controls_follow_actual_sql_column_types(tmp_path, pane_factory, expression, kind, label):
    service = ApplicationService(build_config(tmp_path))
    try:
        result = service.query_workspace(None, f"SELECT {expression} AS sample").result
    finally:
        service.close()
    pane = pane_factory(result.rows, result.types, result.columns)
    popup = pane.open_filter(0)
    assert pane.proxy.kind(0) is kind
    assert f"{label} 필터" in popup.windowTitle()
    assert result.types[0] in popup.type_label.text()
    operators = {popup.operator_combo.itemData(i) for i in range(popup.operator_combo.count())}
    assert {"any", "is_null", "not_null"} <= operators
    if kind in (ColumnKind.NUMBER, ColumnKind.DATE, ColumnKind.DATETIME, ColumnKind.TIME):
        assert {"equal", "not_equal", "greater", "greater_equal", "less", "less_equal", "between"} <= operators
        assert not {"regex", "contains", "starts_with", "ends_with", "is_empty"} & operators
        popup.operator_combo.setCurrentIndex(popup.operator_combo.findData("between"))
        assert popup.lower_edit.isVisible() and popup.upper_edit.isVisible()
        assert not popup.boolean_combo.isVisible()
    elif kind is ColumnKind.TEXT:
        assert {"equal", "not_equal", "contains", "starts_with", "ends_with", "regex", "is_empty"} <= operators
        assert not {"greater", "less", "between"} & operators
        # Date-looking VARCHAR data remains a flat text checklist.
        assert popup.values_tree.topLevelItem(0).text(0) == "2026-11-01"
    elif kind is ColumnKind.BOOLEAN:
        assert operators == {"any", "equal", "not_equal", "is_null", "not_null"}
        popup.operator_combo.setCurrentIndex(popup.operator_combo.findData("equal"))
        assert popup.boolean_combo.isVisible() and not popup.lower_edit.isVisible()
    else:
        assert operators == {"any", "is_null", "not_null"}
        assert not popup.lower_edit.isVisible() and not popup.upper_edit.isVisible()


def test_time_range_sort_and_invalid_condition_preserve_result(pane_factory):
    values = [time(18), time(9, 30), None, time(9, 29, 59, 999999), time(10)]
    pane = pane_factory([(value,) for value in values], types=("TIME",))
    popup = pane.open_filter(0)
    popup.operator_combo.setCurrentIndex(popup.operator_combo.findData("between"))
    popup.lower_edit.setText("09:30")
    popup.upper_edit.setText("10:00")
    QTest.mouseClick(popup.apply_button, Qt.LeftButton)
    assert pane.row_indices() == (1, 4)
    popup = pane.open_filter(0)
    popup.lower_edit.setText("not a time")
    QTest.mouseClick(popup.apply_button, Qt.LeftButton)
    assert popup.isVisible() and popup.error_label.isVisible()
    assert pane.row_indices() == (1, 4)
    popup.reject()
    pane.proxy.clear_filter(0)
    pane.proxy.sort(0, Qt.AscendingOrder)
    assert pane.row_indices() == (3, 1, 4, 0, 2)
    instant = compile_filter(ColumnKind.TIME, ColumnFilter(FilterOperator.EQUAL, "09:30:00.123456+09:00"))
    assert instant(time(0, 30, 0, 123456, tzinfo=timezone.utc))
    assert not instant(time(0, 30, 0, 123455, tzinfo=timezone.utc))


def test_boolean_choice_apply_and_reopen(pane_factory):
    pane = pane_factory([(True,), (False,), (None,), (False,)], types=("BOOLEAN",))
    popup = pane.open_filter(0)
    popup.operator_combo.setCurrentIndex(popup.operator_combo.findData("equal"))
    popup.boolean_combo.setCurrentIndex(popup.boolean_combo.findData("false"))
    QTest.mouseClick(popup.apply_button, Qt.LeftButton)
    assert pane.row_indices() == (1, 3)
    popup = pane.open_filter(0)
    assert popup.boolean_combo.currentData() == "false"
    popup.operator_combo.setCurrentIndex(popup.operator_combo.findData("is_null"))
    assert not popup.boolean_combo.isVisible()
    QTest.mouseClick(popup.apply_button, Qt.LeftButton)
    assert pane.row_indices() == (2,)


def test_sort_keys_change_with_column_and_new_result(pane_factory):
    pane = pane_factory([(2, "a"), (1, "b")])
    pane.proxy.sort(0, Qt.AscendingOrder)
    assert pane.row_indices() == (1, 0)
    pane.proxy.sort(1, Qt.AscendingOrder)
    assert pane.row_indices() == (0, 1)
    pane.source_model.set_result(QueryResult(("n",), ("INTEGER",), ((2,), (3,), (1,)), False, 0,
                                            (ColumnKind.NUMBER,)))
    pane.proxy.sort(0, Qt.AscendingOrder)
    assert pane.row_indices() == (2, 0, 1)


def test_large_value_list_keeps_hidden_selections_across_search_and_reopen(pane_factory):
    pane = pane_factory([(i, f"row-{i:04}") for i in range(1000)])
    popup = pane.open_filter(1)
    model = popup.values_tree.model()
    assert model.rowCount() == 1000 and popup.selected_keys() is None
    popup.search_edit.setText("ROW-000")
    assert model.rowCount() == 10
    QTest.mouseClick(popup.select_all, Qt.LeftButton)
    assert popup.select_all.checkState() == Qt.Unchecked
    assert popup.summary.text() == "990개"
    assert model.setData(model.index(0), Qt.Checked, Qt.CheckStateRole)
    assert popup.select_all.checkState() == Qt.PartiallyChecked
    popup.search_edit.setText("no match")
    assert model.rowCount() == 0
    popup.search_edit.clear()
    assert model.index(0).data(Qt.CheckStateRole) == Qt.Checked
    assert model.index(1).data(Qt.CheckStateRole) == Qt.Unchecked
    QTest.mouseClick(popup.apply_button, Qt.LeftButton)
    assert pane.row_indices() == (0, *range(10, 1000))
    popup = pane.open_filter(1)
    model = popup.values_tree.model()
    assert model.index(1).data(Qt.CheckStateRole) == Qt.Unchecked
    QTest.mouseClick(popup.select_all, Qt.LeftButton)
    assert popup.selected_keys() is None
    QTest.mouseClick(popup.select_all, Qt.LeftButton)
    assert popup.selected_keys() == frozenset()


def test_date_tree_keeps_partial_selection_of_timestamps_on_the_same_day(pane_factory):
    a, b = datetime(2026, 1, 2, 9), datetime(2026, 1, 2, 18)
    pane = pane_factory([(a,), (b,)], types=("TIMESTAMP",))
    pane.proxy.apply_filter(0, ColumnFilter(selected_keys=frozenset([value_key(a)])))
    popup = pane.open_filter(0)
    assert popup.value_items[value_key(a)].checkState(0) == Qt.PartiallyChecked
    QTest.mouseClick(popup.apply_button, Qt.LeftButton)
    assert pane.row_indices() == (0,)


def test_multicolumn_sort_and_intersecting_filters(pane_factory):
    rows = [(2, "b"), (2, "c"), (1, "b"), (None, "b"), (2, None), (1, "a"), (2, "c")]
    pane = pane_factory(rows)
    QTest.mouseClick(pane.open_filter(0).ascending_button, Qt.LeftButton)
    QTest.mouseClick(pane.open_filter(1).ascending_button, Qt.LeftButton)
    assert pane.proxy.sort_levels == ((0, Qt.AscendingOrder), (1, Qt.AscendingOrder))
    assert pane.row_indices() == (5, 2, 0, 1, 6, 4, 3)
    QTest.mouseClick(pane.open_filter(1).descending_button, Qt.LeftButton)
    assert pane.row_indices() == (2, 5, 1, 6, 0, 4, 3)
    popup = pane.open_filter(0)
    QTest.mouseClick(popup.descending_button, Qt.LeftButton)
    assert pane.row_indices() == (1, 6, 0, 4, 2, 5, 3)
    pane.proxy.apply_filter(0, ColumnFilter(FilterOperator.GREATER_EQUAL, "2"))
    pane.proxy.apply_filter(1, ColumnFilter(FilterOperator.REGEX, "[bc]"))
    assert pane.proxy.selection() == (1, 6, 0)
    popup = pane.open_filter(1)
    QTest.mouseClick(popup.ascending_button, Qt.LeftButton)
    assert pane.row_indices() == (0, 1, 6)
    QTest.mouseClick(pane.open_filter(0).unsort_button, Qt.LeftButton)
    assert pane.proxy.sort_levels == ((1, Qt.AscendingOrder),)
    QTest.mouseClick(pane.header.viewport(), Qt.LeftButton, pos=pane.header.text_rect(0).center())
    assert pane.view.selectionModel().isColumnSelected(0)
    assert pane.proxy.sort_levels == ((1, Qt.AscendingOrder),)
    assert pane.current_result().rows == tuple(rows[i] for i in (0, 1, 6))
