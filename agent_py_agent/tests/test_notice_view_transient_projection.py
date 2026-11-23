"""S1-6（V2-W5）：通知子视图把可重试的投影瞬态读失败单独分型，不再报成通用码。"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation.agent_activity import _related_subagent_tasks
from agent_py_agent.agent.gateway_parts.http_handlers import _notice_view_errors
from agent_py_agent.agent.io.readonly_sqlite import ProjectionReadUnavailableError
from agent_py_agent.agent.runtime_db.recovery_guard import RuntimeDatabaseDeferred


def _agent(failure):
    def tree_reader(_root_id):
        raise failure

    def selected_reader(_ids):
        raise AssertionError("树读口失败后不能再读 canonical run")

    store = SimpleNamespace(list_agent_tree=tree_reader)
    return SimpleNamespace(subagents=SimpleNamespace(local_store=store, list_runs_by_ids_report=selected_reader))


def _subagent_view_error(failure):
    tasks, warnings = _related_subagent_tasks(_agent(failure), root_task_ids={"task-1"}, parent_run_ids=set(),
                                              depth=1)
    assert tasks is None
    activity = {"subagent_projection_ok": False, "subagent_projection_warnings": warnings}
    [error] = _notice_view_errors(True, activity)
    assert error["view"] == "subagents" and error["effect_outcome"] == "not_started"
    return error


def _wrapped(cause):
    try:
        raise RuntimeError("树读口包装") from cause
    except RuntimeError as wrapper:
        return wrapper


@pytest.mark.parametrize(("failure", "reason"), [
    (ProjectionReadUnavailableError("generation moved", reason="projection_generation_changed", retryable=True),
     "projection_generation_changed"),
    (_wrapped(RuntimeDatabaseDeferred("connection_slots_exhausted")), "connection_slots_exhausted"),
    (ProjectionReadUnavailableError("odd", reason="Not A Code!", retryable=True), "unspecified"),
])
def test_retryable_projection_failure_is_typed_transient_with_its_reason(failure, reason):
    error = _subagent_view_error(failure)
    assert error["error_code"] == "PROJECTION_READ_UNAVAILABLE"
    assert error["retryable"] is True and error["failure_kind"] == "projection_transient"
    assert error["reason"] == {"reason": reason, "retryable": True}
    assert error["next_action"] == "使用同一会话和该视图上次有效的游标重读。"


@pytest.mark.parametrize("failure", [
    ProjectionReadUnavailableError("unverified", reason="unverified_read", retryable=False),
    RuntimeDatabaseDeferred("physical_close_unconfirmed"),
    OSError("disk"),
])
def test_non_retryable_failure_keeps_the_generic_code(failure):
    error = _subagent_view_error(failure)
    assert error["error_code"] == "NOTICE_VIEW_UNAVAILABLE" and "retryable" not in error


def test_permission_repair_keeps_its_dedicated_code():
    failure = ProjectionReadUnavailableError("mode", reason="projection_permission_repair_required")
    assert _subagent_view_error(failure)["error_code"] == "PROJECTION_PERMISSION_REPAIR_REQUIRED"
