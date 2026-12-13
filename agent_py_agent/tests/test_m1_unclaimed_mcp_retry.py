"""未交付的 MCP 只重试原后代；用合成回执固定宽限和树证明边界，不启动或探测进程。"""
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.tooling import mcp_transport
from agent_py_agent.agent.tooling.mcp_client import MCPServerConfig, MCPStdioClient
from agent_py_agent.agent.tooling.process_registry import ProcessTerminationReceipt


@pytest.mark.parametrize("grace,original_complete,retry_complete", [
    (None, True, True), (0.25, True, True), (0.0, True, True),
    (None, False, True), (0.25, True, False),
])
def test_unclaimed_retry_preserves_stop_budget_and_tree_evidence(
    monkeypatch, grace, original_complete, retry_complete,
):
    client = MCPStdioClient(MCPServerConfig(name="synthetic", command="unused"))
    client._unclaimed_process = SimpleNamespace(pid=101, returncode=-15, stdin=None, stdout=None, stderr=None)
    client._unclaimed_birth_token = "root"
    client._unclaimed_receipt = ProcessTerminationReceipt(
        "root_reaped", False, -15, 2, (102,), tree_observation_complete=original_complete,
        unresolved_instances=({"pid": 102, "birth_token": "child"},),
    )
    retries = []

    def retry(pid, process, *, expected_birth_token, grace_seconds):
        retries.append((pid, process, expected_birth_token, grace_seconds))
        return ProcessTerminationReceipt("observed", retry_complete, None, 1, tree_observation_complete=retry_complete)

    monkeypatch.setattr(mcp_transport, "_process_instance_terminated", lambda *_: bool(retries))
    monkeypatch.setattr(mcp_transport, "terminate_process_tree", retry)
    assert client.cleanup_has_retry_target()
    result = client.stop(grace_seconds=grace)
    assert result.confirmed is (original_complete and retry_complete)
    assert result.tree_observation_complete is result.confirmed
    assert not result.unresolved_pids and not client.cleanup_has_retry_target()
    assert retries == [(102, None, "child", 3.0 if grace is None else grace)]
