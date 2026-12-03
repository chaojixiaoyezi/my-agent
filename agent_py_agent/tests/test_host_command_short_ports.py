"""以真实 SQLite 原账核对宿主命令的执行登记、审批时限和重送责任。"""

import json

import pytest

from agent_py_agent.agent.contracts.tool_approval import ToolApprovalDecision
from agent_py_agent.agent.runtime_db.host_commands import read_host_command_unstarted_receipt
from agent_py_agent.agent.runtime_db.managed_operation_store import ManagedOperationStore
from agent_py_agent.agent.tooling.host_commands import execution
from agent_py_agent.tests.test_host_command_approval import approval_case
from agent_py_agent.tests.test_host_command_execution import case


def test_operation_and_executor_are_persisted_before_handler(tmp_path, monkeypatch):
    repo, request, tool, prepare = case(tmp_path)
    original = tool.execute
    seen = []

    def observe(params):
        binding = repo.find_host_command(request)
        attempt = repo.get_attempt(binding.attempt_id)
        record = execution._operation(repo, binding)
        executor = json.loads(attempt["metadata_json"])["executor"]
        seen.append((record.operation_id, record.run_id, record.status, executor["status"], executor["token"]))
        return original(params)

    monkeypatch.setattr(tool, "execute", observe)
    result = execution.execute_host_command(repo, request, prepare)
    binding = repo.find_host_command(request)
    attempt = repo.get_attempt(binding.attempt_id)
    executor = json.loads(attempt["metadata_json"])["executor"]
    assert result["state"] == "succeeded" and tool.calls == 1
    assert seen == [(request.operation_id, binding.run_id, "running", "running", executor["token"])]
    assert attempt["agent_run_id"] == binding.agent_run_id and attempt["status"] == "done"
    assert executor["status"] == "exited" and repo.get_task_run(binding.task_run_id)["closed_at"]


def test_settled_request_replay_never_prepares_or_reenters_tool(tmp_path):
    repo, request, tool, prepare = case(tmp_path)
    assert execution.execute_host_command(repo, request, prepare)["state"] == "succeeded"
    binding = repo.find_host_command(request)
    record = execution._operation(repo, binding)
    result = execution.execute_host_command(repo, request, lambda _: pytest.fail("重送重新准备了已结清的操作"))
    assert result["state"] == "succeeded" and tool.calls == 1
    assert execution._operation(repo, binding) == record
    assert len(repo.attempts_for_run(binding.agent_run_id)) == 1


def test_original_approval_timeout_reaches_user_decision(tmp_path):
    repo, request, tool, prepare = approval_case(tmp_path)
    deadlines = []

    def approve(payload, **_kwargs):
        assert tool.calls == 0 and payload["binding"]["operation_id"] == request.operation_id
        deadlines.append(payload["expires_at"] - payload["requested_at"])
        return ToolApprovalDecision(payload["permission_id"], "approved")

    result = execution.execute_host_command(repo, request, prepare, request_permission=approve,
                                            approval_timeout_seconds=17)
    assert result["state"] == "succeeded" and tool.calls == 1 and deadlines == [17]


def test_lost_claim_receipt_preserves_original_debt_and_prevents_reexecution(tmp_path, monkeypatch):
    repo, request, tool, prepare = case(tmp_path)
    original = ManagedOperationStore.claim_tool_operation

    def lose_receipt(store, claim):
        original(store, claim)
        raise OSError("已持久领取，模拟回执丢失")

    monkeypatch.setattr(ManagedOperationStore, "claim_tool_operation", lose_receipt)
    result = execution.execute_host_command(repo, request, prepare)
    binding = repo.find_host_command(request)
    assert result["state"] == "outcome_unknown" and tool.calls == 0
    assert execution._operation(repo, binding).operation_id == request.operation_id
    assert read_host_command_unstarted_receipt(repo, binding) is None
    assert repo.get_attempt(binding.attempt_id)["status"] == "unknown"
    assert not repo.get_task_run(binding.task_run_id)["closed_at"]
    with repo._runtime_connection() as conn:
        assert conn.execute("SELECT count(*) FROM resource_locks").fetchone()[0] > 0
    replay = execution.execute_host_command(repo, request, lambda _: pytest.fail("未知执行被重新准备"))
    assert replay["state"] == "outcome_unknown" and not tool.calls
