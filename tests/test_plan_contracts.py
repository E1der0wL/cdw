import json

import pytest

from cdw.domain.plans import PlanSource, TaskPlan
from cdw.infrastructure.server_wire import WireCodec

JOBS = PlanSource("Jobs", preset_id="jobs")


def test_plan_is_an_immutable_snapshot():
    source = [JOBS]
    row = ["id", "=", "1"]
    step = dict(kind="filter", name="one", input="jobs", conditions=[row])
    plan = TaskPlan(source, [step])
    source.clear()
    row.clear()
    step["name"] = "Jobs"
    plan.check_connections()
    frozen, = plan.steps
    assert frozen["name"] == "one" and frozen["input"] == "Jobs"
    assert frozen["conditions"][0] == ("id", "=", "1")
    with pytest.raises(TypeError):
        frozen["name"] = "oops"
    with pytest.raises(TypeError):
        frozen["conditions"][0][0] = "oops"
    assert TaskPlan.from_dict(json.loads(json.dumps(plan.to_dict()))) == plan
    codec = WireCodec()
    assert codec.decode(codec.encode(plan)) == plan


@pytest.mark.parametrize("data", [dict(kind="bad"), dict(kind="sql", sql=" "),
                                  dict(kind="join"), dict(kind="limit", count=0), dict(kind="sort"),
                                  dict(kind="sort", sort=[["id", "wrong"]]),
                                  dict(kind="filter", conditions=[["id"]]),
                                  dict(kind="select", columns="name"),
                                  dict(kind="group", groups=[], values=[]),
                                  dict(kind="list", column="host", operation="extract", label="a"),
                                  dict(kind="limit", count=2**63)])
def test_invalid_operations_rejected_before_preview(data):
    with pytest.raises(ValueError):
        TaskPlan((JOBS,), (dict(data, input="Jobs", name="output"),))
