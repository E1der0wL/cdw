"""The local server's exposed operations, shared by both ends of the boundary."""

from dataclasses import dataclass
from types import MappingProxyType
from typing import Literal


@dataclass(frozen=True)
class JobPolicy:
    handler: Literal["service", "task", "collection", "result_task", "source_task"] = "service"
    uses_result: bool = False
    cancellable: bool = False
    interrupt_query: bool = False


# Only this allowlist may be bound to public job handlers.
JOB_POLICIES = MappingProxyType({
    "copy_result": JobPolicy(uses_result=True),
    "clipboard": JobPolicy(uses_result=True),
    "export_result": JobPolicy(uses_result=True),
    "save_database": JobPolicy(uses_result=True),
    "database_tables": JobPolicy(),
    "run_source_task": JobPolicy("source_task", cancellable=True),
    "save_edits": JobPolicy(uses_result=True),
    "execute_change": JobPolicy(),
    "run_result_task": JobPolicy("result_task", uses_result=True, cancellable=True),
    "query": JobPolicy(cancellable=True, interrupt_query=True),
    "query_workspace": JobPolicy(cancellable=True, interrupt_query=True),
    "collect": JobPolicy("collection", cancellable=True),
    "preview": JobPolicy(cancellable=True),
    "preview_plan": JobPolicy("task", cancellable=True),
    "pivot_result": JobPolicy(uses_result=True, cancellable=True, interrupt_query=True),
    "run_task": JobPolicy("task", cancellable=True),
})


class RemoteApi:
    SERVICE_METHODS = frozenset(("save_preset", "list_presets", "get_preset", "load_appearance", "save_appearance",
                                 "preset_choices", "home_summary", "run_details",
                                 "list_runs", "last_success", "workspace_tables", "list_tables", "release_result"))
    TASK_METHODS = frozenset(("list_tasks", "task_choices", "result_task_choices", "get_task", "save_task", "delete_task"))
    SCHEDULE_METHODS = frozenset(("list_workflows", "get_workflow", "save_workflow", "delete_workflow",
                                  "list_schedules", "get_schedule", "save_schedule", "save_bundle",
                                  "set_schedule_enabled", "delete_schedule", "list_runs", "get_run"))
    RESULT_OPERATIONS = frozenset(name for name, policy in JOB_POLICIES.items() if policy.uses_result)
    QUERY_OPERATIONS = frozenset(name for name, policy in JOB_POLICIES.items() if policy.interrupt_query)
    JOB_OPERATIONS = frozenset(JOB_POLICIES)
