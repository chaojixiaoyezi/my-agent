"""原后台孤儿只在执行身份与运行态仍匹配时恢复。"""
import pytest

from agent_py_agent.agent.agent_core.orchestration.dispatch.capability_auto_sweep import (
    auto_start_orphan_run,
)
from agent_py_agent.agent.subagents.manager import SubAgentManager
from agent_py_agent.tests.test_dispatch_liveness_and_revive import (
    _agent,
    _capture_auto_start,
    _make_child,
    _session,
)


@pytest.mark.parametrize("status,age,eligible", [
    ("PENDING", 120, True), ("PENDING", 0, False), ("CANCELLED", 120, False),
])
def test_scoped_recovery_checks_original_identity_and_runner_evidence(tmp_path, monkeypatch, status, age, eligible):
    manager = SubAgentManager(tmp_path / "owner" / "subagents")
    target = _make_child(manager, status=status, session=_session(age_seconds=age))
    other = _make_child(manager, status="PLANNING")
    identity = (target.id, target.root_id, target.parent_id, target.owner)
    before = manager.load(other.id)
    calls = _capture_auto_start(monkeypatch)
    auto_start_orphan_run(_agent(tmp_path, manager), target.id)
    after = manager.load(target.id)
    assert (after.id, after.root_id, after.parent_id, after.owner) == identity
    assert calls == ([[target.id]] if eligible else [])
    assert manager.load(other.id) == before
    if not eligible:
        assert after.status == target.status and after.runner_attempts == target.runner_attempts
