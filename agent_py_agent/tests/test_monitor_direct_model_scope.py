"""直接执行（use_llm=false）的定时工作流里的模型步骤：与 LLM 轮次用同一 owner 调度模型；没有可用模型时明确报
MODEL_NOT_CONFIGURED 而不是 "backend does not support provider request options"。

部署配置不带 model_backend（与 gateway 及现网 desktop.yaml 相同），local/main 与飞书普通用户 owner 各跑一遍。"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agent_py_agent.agent.assets.descriptor import AssetDescriptor
from agent_py_agent.agent.assets.workflow_store import (
    WorkflowDefinition,
    WorkflowStepSpec,
    WorkflowStore,
)
from agent_py_agent.agent.backends import ModelResponse
from agent_py_agent.agent.backends.base import BaseBackend, UnconfiguredBackend
from agent_py_agent.agent.backends.errors import ModelNotConfiguredError
from agent_py_agent.agent.conversation import (
    BackgroundMainAgentRuntime,
    BackgroundMainAgentScheduler,
)
from agent_py_agent.agent.conversation.host_actor import actor_from_scope
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.scheduler.tool import ScheduleTool
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.settings.model_profiles import execute_model_profile_operation
from agent_py_agent.tests.test_model_profiles import profile
from agent_py_agent.tests.test_scheduler_runtime import _RetryDelivery

FEISHU_USER = "ou_synthetic_direct_scope"


# 记录被调用的结构化请求；声明支持请求级选项，与真实 HTTP 后端一致。
class _ProfileBackend(BaseBackend):
    supports_provider_request_options = True

    def __init__(self):
        self.calls = []

    def generate(self, prompt, on_chunk=None, tools=None, tool_choice=None, messages=None,
                 on_thinking_delta=None, on_tool_input_progress=None, request_options=None):
        self.calls.append(prompt)
        return ModelResponse(text='{"conclusion":"磁盘正常"}', backend="profile-backend")


def _owner_agent(tmp_path, owner):
    if owner == "feishu":
        config = AgentConfig(model_backend="", my_agent_home=str(tmp_path / "home"), my_agent_owner_provider="feishu",
                             my_agent_owner_kind="user", my_agent_owner_id=FEISHU_USER, enable_plugins=False)
    else:
        config = AgentConfig(model_backend="", my_agent_home=str(tmp_path / "home"), my_agent_owner_provider="local",
                             my_agent_owner_kind="main", my_agent_owner_id="main", enable_plugins=False)
    return SimpleAgent(config, tmp_path)


def _direct_monitor(tmp_path, owner, *, configure_model=True):
    agent = _owner_agent(tmp_path, owner)
    # gateway 进程不保存扁平模型：未进入调度作用域时拿到的就是未配置后端。
    assert isinstance(agent.backend, UnconfiguredBackend)
    agent.scheduler_service.monitor_jitter_window_seconds = 0
    if configure_model:
        profile_id = "6f1c2a52-6c4e-4d39-9d1e-0b0f6f3c1a11"
        execute_model_profile_operation(agent, "add", {"profile_id": profile_id, "profile": profile()})
        execute_model_profile_operation(agent, "set_default", {"profile_id": profile_id})
    home = agent.home_paths.owner_home_dir
    WorkflowStore(home, workspace_root=tmp_path).save_workflow(WorkflowDefinition(
        AssetDescriptor(id="judge_flow", kind="workflow", name="合成判断"),
        steps=(WorkflowStepSpec(step_id="judge", name="写结论", mode="llm_prompt",
                                description="读输入，返回键 conclusion：一句结论"),)))
    channel = "feishu" if owner == "feishu" else "local"
    user = FEISHU_USER if owner == "feishu" else "synthetic"
    thread = agent.conversation_store.threads.get_or_create({
        "channel": channel, "channel_conversation_id": "oc_synthetic", "channel_user_id": user, "canonical_user_id": user,
        "owner_id": agent.home_paths.owner_id, "owner_home": str(home), "cwd": str(tmp_path), "now": 900})
    agent._current_run_params = SimpleNamespace(request_id="direct-scope", task_id="",
                                                task_attributes={"conversation_thread_id": thread.thread_id})
    if owner == "feishu":
        agent._current_run_params.host_channel_actor = actor_from_scope(agent, SimpleNamespace(
            channel="feishu", channel_conversation_id="oc_synthetic", channel_user_id=user), thread.thread_id, "direct-scope")
    with patch("agent_py_agent.agent.scheduler.tool.time.time", return_value=900):
        result = ScheduleTool(agent).execute({
            "action": "create", "description": "合成：直接运行判断工作流", "name": "直接判断", "schedule_kind": "every",
            "every_seconds": 600, "anchor_at": 1000, "timezone": "UTC", "delivery": {"mode": "none"},
            "execution_target": {"kind": "workflow", "asset_id": "judge_flow", "input_ref": {"inputs": {}}}})
    assert result.ok, result.output
    channels = _RetryDelivery()
    agent.delivery_service = channels
    runtime = BackgroundMainAgentRuntime(agent=agent, store=agent.conversation_store, channels=channels)
    scheduler = BackgroundMainAgentScheduler({"runtime": runtime, "store": agent.conversation_store,
                                             "scheduler_service": agent.scheduler_service})
    return agent, scheduler


def _run_once(agent, scheduler):
    agent.scheduler_service.enqueue_ready_runs(now=1000)
    scheduler.tick(now=1001)
    history, errors = agent.scheduler_repository.history()
    assert errors == [] and len(history) == 1, history
    return history[0]


@pytest.mark.parametrize("owner", ["tui", "feishu"])
def test_direct_bound_model_step_uses_owner_scheduled_model(tmp_path, owner):
    agent, scheduler = _direct_monitor(tmp_path, owner)
    backend = _ProfileBackend()
    with patch("agent_py_agent.agent.settings.model_scope._profile_backend", return_value=backend):
        row = _run_once(agent, scheduler)
    assert row["status"] == "done", row
    assert len(backend.calls) == 1
    assert row["structured_result"]["final_output"] == {"conclusion": "磁盘正常"}
    # 作用域只在本次执行内有效；部署默认依赖保持未配置，不被热改。
    assert isinstance(agent.backend, UnconfiguredBackend)


@pytest.mark.parametrize("owner", ["tui", "feishu"])
def test_direct_bound_model_step_without_model_reports_model_not_configured(tmp_path, owner):
    agent, scheduler = _direct_monitor(tmp_path, owner, configure_model=False)
    row = _run_once(agent, scheduler)
    assert row["status"] == "failed", row
    text = str(row.get("response") or "") + str(row.get("error_message") or "")
    assert "MODEL_NOT_CONFIGURED" in text and "/model" in text, text
    assert "provider request options" not in text


@pytest.mark.parametrize("owner", ["tui", "feishu"])
def test_direct_bound_unresolvable_model_source_fails_only_model_calls(tmp_path, owner):
    agent, scheduler = _direct_monitor(tmp_path, owner)
    # 来源会话被删：脚本步骤不该因此停摆，模型步骤带原因失败而不是改用其它模型。
    with patch("agent_py_agent.agent.scheduler.execution.scheduled_model_scope",
               side_effect=ValueError("定时模型来源会话不存在")):
        row = _run_once(agent, scheduler)
    assert row["status"] == "failed", row
    text = str(row.get("response") or "") + str(row.get("error_message") or "")
    assert "MODEL_NOT_CONFIGURED" in text and "定时模型来源会话不存在" in text, text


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
