"""未配置模型后端的结构化调用报错契约，以及共享的 owner 调度测试夹具。"""
from __future__ import annotations

import pytest

from agent_py_agent.agent.backends.base import UnconfiguredBackend
from agent_py_agent.agent.backends.errors import ModelNotConfiguredError
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.settings import AgentConfig

FEISHU_USER = "ou_synthetic_direct_scope"


def _owner_agent(tmp_path, owner):
    if owner == "feishu":
        config = AgentConfig(model_backend="", my_agent_home=str(tmp_path / "home"), my_agent_owner_provider="feishu",
                             my_agent_owner_kind="user", my_agent_owner_id=FEISHU_USER, enable_plugins=False)
    else:
        config = AgentConfig(model_backend="", my_agent_home=str(tmp_path / "home"), my_agent_owner_provider="local",
                             my_agent_owner_kind="main", my_agent_owner_id="main", enable_plugins=False)
    return SimpleAgent(config, tmp_path)


def _run_once(agent, scheduler):
    agent.scheduler_service.enqueue_ready_runs(now=1000)
    scheduler.tick(now=1001)
    history, errors = agent.scheduler_repository.history()
    assert errors == [] and len(history) == 1, history
    return history[0]


def test_unconfigured_backend_structured_entry_reports_model_not_configured():
    backend = UnconfiguredBackend()
    from agent_py_agent.agent.backends.base import ProviderRequestOptions

    for call in (lambda: backend.generate_structured("x", response_schema={"type": "object"},
                                                     request_options=ProviderRequestOptions(system_instruction="s")),
                 lambda: backend.generate_structured("x", response_schema={"type": "object"}),
                 lambda: backend.generate_json("x")):
        with pytest.raises(ModelNotConfiguredError) as failure:
            call()
        assert failure.value.error_code == "MODEL_NOT_CONFIGURED"
