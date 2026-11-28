"""沿工具正常入口验证进程终止和子代理物化的副作用结算。"""

from __future__ import annotations

import logging
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core import hierarchy_tools, orchestration_tools
from agent_py_agent.agent.local_storage import LocalStore
from agent_py_agent.agent.local_storage.tool_operations import (
    TOOL_OPERATION_FAILED,
    TOOL_OPERATION_UNKNOWN,
)
from agent_py_agent.agent.scheduler.repository import SchedulerStateError
from agent_py_agent.agent.tooling import shell
from agent_py_agent.agent.tooling.process_registry import ProcessTerminationReceipt
from agent_py_agent.tests._tool_runtime_harness import execute_canonical_test_call


@pytest.mark.parametrize("phase", ["preflight", "materialization"])
def test_create_scheduler_error_settles_operation_by_materialization_phase(tmp_path, monkeypatch, phase):
    code = "SCHEDULER_STORE_BUSY"
    prepared = SimpleNamespace(prepared_runs=[], task_params=[])
    published = tmp_path / "child-record"

    def fail_scheduler(*args):
        raise SchedulerStateError("asset read lock busy", error_code=code)

    def fail_after_publication(*args):
        published.write_text("child already recorded", encoding="utf-8")
        fail_scheduler()

    monkeypatch.setattr(orchestration_tools, "_reserve_owner_batch", lambda *args: None)
    if phase == "preflight":
        monkeypatch.setattr(orchestration_tools, "_prepare_create_subagents", fail_scheduler)
    else:
        monkeypatch.setattr(orchestration_tools, "_prepare_create_subagents", lambda *args: prepared)
        monkeypatch.setattr(orchestration_tools, "_materialize_create_subagents", fail_after_publication)

    store = LocalStore(tmp_path / "ops.db", enable_fts=False)
    result = execute_canonical_test_call(
        tmp_path,
        tools={"create_subagents": orchestration_tools.CreateSubagentsTool(SimpleNamespace(subagents=None))},
        tool_name="create_subagents",
        arguments={"items": [{"goal": "检查项目说明"}]},
        operation_id="op-create", idempotency_key="create-once",
        operation_store=store, operation_store_required=True,
    ).result
    stored = store.get_tool_operation(owner_id="test-owner", run_id="test-run", operation_id="op-create")
    assert result.handler_executed and not result.ok
    assert stored is not None
    details = result.metadata["handler_details"]
    assert published.exists() is (phase == "materialization")
    if phase == "preflight":
        assert result.effect_outcome == "not_started"
        assert result.metadata["reported_error_code"] == code
        assert details["failure_stage"] == "preflight"
        assert details["partial_creation_possible"] is False
        assert "asset read lock busy" in result.output
        assert stored.status == TOOL_OPERATION_FAILED
    else:
        assert result.effect_outcome == "unknown"
        assert details["partial_creation_possible"] is True
        assert stored.status == TOOL_OPERATION_UNKNOWN


def test_hierarchy_schedule_request_validation_did_not_start(monkeypatch):
    agent = SimpleNamespace(subagents=SimpleNamespace(load=lambda _: None))
    monkeypatch.setattr(hierarchy_tools, "current_subagent_run_id", lambda _: "parent")
    monkeypatch.setattr(hierarchy_tools, "checked_creation_capacity", lambda _: (10, {}))

    def fail_if_materialized(*args, **kwargs):
        pytest.fail("invalid hierarchy request must stop before materialization")

    monkeypatch.setattr(hierarchy_tools, "_materialize_child_creation", fail_if_materialized)
    # 传入已弃用的 apply，让真实 _schedule_request 拒绝该请求。
    outcome = hierarchy_tools.execute_child_creation(agent, {"apply": True}, tool_name="create_subagents")
    assert not outcome.ok
    assert outcome.error_code == "TOOL_INVALID_ARGUMENTS"
    assert "ValueError" in outcome.output
    assert outcome.effect_outcome == "not_started"


@pytest.mark.parametrize(
    ("confirmed", "return_code", "unresolved", "expected"),
    [(True, 0, (), "failed"), (False, 0, (123,), "unknown"), (True, None, (), "unknown")],
)
def test_shell_timeout_uses_termination_receipt_when_capture_is_incomplete(
    tmp_path, monkeypatch, caplog, confirmed, return_code, unresolved, expected,
):
    tool = shell.ShellTool(tmp_path)
    receipt = ProcessTerminationReceipt("test-receipt", confirmed, return_code, 1, unresolved)

    def time_out(*args):
        exc = shell.CommandTimeoutError("echo sample", 1, "partial", "", receipt, pipes_drained=False)
        exc.capture = {"complete": True}
        raise exc

    monkeypatch.setattr(tool, "_run_command", time_out)
    with caplog.at_level(logging.WARNING, logger=shell.__name__):
        outcome = tool.execute({"command": "echo sample"})
    assert not outcome.ok
    assert outcome.error_code == "TOOL_TIMEOUT"
    assert "超时不是成功" in outcome.output
    assert outcome.effect_outcome == expected
    assert outcome.result_envelope["process"]["capture"]["complete"] is False
    assert outcome.result_envelope["display"]["capture_complete"] is False
    warnings = [record.getMessage() for record in caplog.records if record.name == shell.__name__]
    if expected == "unknown":
        assert len(warnings) == 1
        for fact in ("test-receipt", f"confirmed={confirmed}", f"return_code={return_code}",
                     f"unresolved_pids={len(unresolved)}", "pipes_drained=False"):
            assert fact in warnings[0]
    else:
        assert warnings == []
