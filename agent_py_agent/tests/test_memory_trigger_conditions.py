"""失败自省仅调整本次任务，不能写入用户记忆。"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.subagents.models import FailureType

pytestmark = pytest.mark.integration


def _agent(tmp_path: Path) -> SimpleAgent:
    return SimpleAgent(
        AgentConfig(model_backend="echo", my_agent_home=str(tmp_path / "home")),
        tmp_path,
    )


def _task(agent: SimpleAgent):
    task = agent.subagents.create_run(goal="一个会超时的大任务", thought="t", plan=["p"])
    task.status = "TIMEOUT"
    task.failure_type = FailureType.RUNNER_TIMEOUT.value
    task.runner_attempts = 1
    task.attributes["dynamic_timeout_seconds"] = 60.0
    agent.subagents.save(task)
    return task


def test_introspection_retains_task_evidence_without_owner_writes(tmp_path: Path) -> None:
    agent = _agent(tmp_path)
    task = _task(agent)
    runner_result = SimpleNamespace(
        ok=False,
        status="TIMEOUT",
        message="runner timed out",
        failure_type=FailureType.RUNNER_TIMEOUT.value,
    )

    agent._handle_failure_introspection(task.id, task, runner_result)

    saved = agent.subagents.load(task.id)
    assert saved.attributes["failure_introspection_data"]["suggested_params"]
    assert agent.memory_candidates.list() == []
    assert agent.memory.all() == []
