"""Cross-layer contracts for application assembly and extension points."""
from unittest.mock import Mock

from cdw.application.scheduling import SchedulingService
from cdw.config import build_config
from cdw.desktop import DesktopSchedules, DesktopService
from cdw.domain.calculations import CALCULATION_MODES
from cdw.domain.contracts import CommandOutput
from cdw.domain.plans import PlanSource, TaskPlan
from cdw.domain.schedules import ScheduleDashboard, ScheduleData
from cdw.domain.steps import STEP_TYPES
from cdw.infrastructure.calculations import SQL_EXPRESSIONS
from cdw.infrastructure.parsers import OutputParser
from cdw.infrastructure.plan_sql import STEP_RENDERERS
from cdw.ui.calculations import CalculationFields
from cdw.ui.sql_tools.form import KINDS, StepForm
from helpers import make_preset


def test_transformations_have_matching_domain_ui_and_engine_support():
    assert set(STEP_TYPES) == set(STEP_RENDERERS)
    assert set(STEP_TYPES) - {"sql"} == set(KINDS) == set(StepForm.BUILDERS)
    assert set(CALCULATION_MODES) == set(CalculationFields.VALUE_READERS)
    assert set(CALCULATION_MODES) - {"python", "command"} == set(SQL_EXPRESSIONS)


def test_desktop_combines_local_dashboard_with_server_status():
    local, remote = Mock(spec=SchedulingService), Mock()
    local.dashboard.return_value = ScheduleData([], [], {}, {})
    remote.status.return_value = {"running": False}
    schedules = DesktopSchedules(local, remote)
    assert schedules.dashboard(12) == ScheduleDashboard({"running": False}, local.dashboard.return_value)
    local.dashboard.assert_called_once_with(12)
    remote.status.assert_called_once_with()
    remote.start.assert_not_called()


def test_collection_and_independent_task_previews_share_injected_adapters(tmp_path):
    runner, parser = Mock(), Mock(wraps=OutputParser())
    runner.run.return_value = CommandOutput(b'[{"host":"demo"}]', b"", 0)
    app = DesktopService(build_config(tmp_path), runner=runner, parser=parser)
    try:
        preset = app.save_preset(make_preset(app.config))
        assert app.collect(preset.id).inserted_rows == 1
        plan = TaskPlan((PlanSource("hosts", preset_id=preset.id),))
        for key in ("one", "two", "one"):
            app.tasks.preview_plan(plan, session=key)
        app.tasks.clear_preview(session="one")
        assert app.tasks.preview_source_rows(plan.sources[0], session="two") == 1
        assert runner.run.call_count == parser.parse_with_units.call_count == 3
    finally:
        app.close()
