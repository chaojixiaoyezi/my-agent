"""子代理 HTTP 429 速失败与供应类失败零重派钉子测试（2026-12-05 实测）。

生产事实（:8420 运行 746305f42，local/main 67 个子代理）：17 个 FAILED 全部是 ProviderUsageLimitError（HTTP 429），
failure_type=transient_error、runner_attempts=1、provider_retry_count=0；最后进展后 1.5–14 s 即失败，没有走完
(10,25,45,100,180) 退避阶梯；redispatch_provider_supply_failures 一个也没有重派。

根因一：父级 send_guidance 工具写入的子代理消息没有去重键。带着这批消息的模型调用 429 失败后，
restore_for_retry 已把整批记为 rejected，但无回执条目不计入退回条数；_restore_submitted_turn_input 按“退回条数>0”
才清在途标记，_guidance_submission_id 残留，模型轮重试守卫 retry_allowed 随即拒绝一切重发，原 429 原样上抛。

根因二：runner 收口把 FAILED/TIMEOUT 原样投影到子代理会话关联，生命周期门对每个带会话身份的失败 run 都返回
run_link_closed，监督重派静默跳过（不写任何摘要，gateway.log 无行）。修复只重开“关联状态与本 run canonical 终态
逐字一致”的关联，CAS 后再走同一 durable 启动；未派出就恢复原投影。

全部只在 tmp_path 内运行，假后端零网络，不启动 Gateway、子进程或真实模型。
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core import provider_transient_auto_resume as retry
from agent_py_agent.agent.agent_core._tool_loop_service import execute_tool_loop
from agent_py_agent.agent.agent_core.orchestration.dispatch import capability_auto_sweep
from agent_py_agent.agent.agent_core.orchestration.dispatch.conversation_lifecycle_gate import (
    conversation_lifecycle_decisions,
)
from agent_py_agent.agent.agent_core.runtime.guidance import (
    active_turn_input_has_unconfirmed_delivery,
    restore_turn_input_after_failed_provider_call,
)
from agent_py_agent.agent.backends import ModelResponse, provider_backoff
from agent_py_agent.agent.backends.errors import ProviderUsageLimitError
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.settings.config import AgentConfig
from agent_py_agent.agent.settings.deployment_policy import RuntimeGuardPolicy
from agent_py_agent.tests.test_rf_w2_provider_supply_redispatch import _attempt, _fake_start
from agent_py_agent.tests.test_runtime_guidance import _tool_loop_params

_GUIDANCE = "父级补充：改用已有资料直接收口"


# 函数用途: 按父级 send_guidance 工具（runtime/guidance_tool.py::_queue_guidance）的原形状写一条无去重键子代理消息。
def _parent_guidance(agent: SimpleAgent, run_id: str):
    return agent.conversation_store.guidance.append({
        "target_type": "agent_run", "target_id": run_id, "message": _GUIDANCE,
        "sender": "main_agent", "priority": "normal", "delivery": "next_turn", "metadata": {},
    })


# 类用途: 前 failures 次调用返回 HTTP 429（ProviderUsageLimitError），之后正常回复；记录每次出站内容。
class _RateLimitedBackend:
    name = "rate-limited"

    def __init__(self, failures: int) -> None:
        self.failures = failures
        self.wires: list[str] = []

    # 函数用途: 记录出站消息，按调用次数抛 429 或返回正常回复。
    def generate(self, prompt: str, on_chunk=None, **kwargs) -> ModelResponse:
        del on_chunk
        self.wires.append(json.dumps(kwargs.get("messages") or prompt, ensure_ascii=False))
        if len(self.wires) <= self.failures:
            raise ProviderUsageLimitError('HTTP 429: {"type":"error","error":{"type":"rate_limit_error"}}',
                                          status_code=429)
        return ModelResponse(text="已按父级补充收口。", backend=self.name)


def test_parent_guidance_carried_by_a_429_call_keeps_the_full_backoff_ladder(tmp_path, monkeypatch):
    sleeps: list[float] = []
    monkeypatch.setattr(retry, "wait_interruptibly", sleeps.append)
    agent = SimpleAgent(AgentConfig(model_backend="echo", subagent_workspace="subs"), tmp_path)
    params = _tool_loop_params()
    _parent_guidance(agent, params.run_id)
    backend = _RateLimitedBackend(failures=2)
    agent.backend = backend

    response = execute_tool_loop(agent, params).final_response

    # 修复前：1 次调用、0 次等待即抛 429（_guidance_submission_id 残留，retry_allowed=False）。
    assert response.text == "已按父级补充收口。"
    assert len(backend.wires) == 3 and len(sleeps) == 2
    delays = retry.provider_transient_retry_delays(getattr(agent, "runtime_guard_policy", None))
    jitter = 0.5
    for index, waited in enumerate(sleeps):
        assert delays[index] * (1 - jitter) <= waited <= delays[index] * (1 + jitter)
    # 每次重发都按新调用重新提交同一批消息，模型在每个出站里只看到一次，成功后确认消费。
    assert [wire.count(_GUIDANCE) for wire in backend.wires] == [1, 1, 1]
    assert not active_turn_input_has_unconfirmed_delivery(params.live_archive_state)
    assert agent.conversation_store.guidance.pending("agent_run", params.run_id, limit=20) == []


def test_failed_call_restore_clears_in_flight_marker_for_keyless_guidance(tmp_path, monkeypatch):
    monkeypatch.setattr(retry, "provider_transient_retry_delays", lambda _policy: ())
    agent = SimpleAgent(AgentConfig(model_backend="echo", subagent_workspace="subs"), tmp_path)
    params = _tool_loop_params()
    _parent_guidance(agent, params.run_id)
    agent.backend = _RateLimitedBackend(failures=1)

    with pytest.raises(ProviderUsageLimitError):
        execute_tool_loop(agent, params)

    state = params.live_archive_state
    # 失败调用的批次已退回（rejected），在途标记随之清掉；这批消息仍留在本尝试的待确认集合里等下一次调用重提。
    assert not active_turn_input_has_unconfirmed_delivery(state)
    assert len(state["_guidance_ack_ids"]) == 1
    # 过期调用编号退回仍是空操作，不碰任何状态。
    assert restore_turn_input_after_failed_provider_call(agent, params, provider_call_id="stale-call") == 0


# 函数用途: 建一个带完整会话身份、已按 runner 收口投影终态关联的供应类失败子代理（真实 SubAgentManager + ConversationStore）。
def _scoped_failed_run(tmp_path: Path, *, channel: str, link_status: str = "FAILED",
                       parent_status: str = "active", limit: int = 2):
    agent = SimpleAgent(AgentConfig(model_backend="echo", subagent_workspace="subs",
                                    my_agent_home=str(tmp_path / "home")), tmp_path)
    manager, store = agent.subagents, agent.conversation_store
    task = manager.create_run(goal="读取材料并汇报", thought="供应失败", plan=["run"], depth=1)
    thread = store.threads.get_or_create({
        "canonical_user_id": "u-429", "channel": channel,
        "channel_conversation_id": f"chat-{task.id}", "channel_user_id": "u-429",
    })
    parent_task_id = f"parent-{task.id}"
    store.tasks.bind({"thread_id": thread.thread_id, "task_id": parent_task_id, "goal": "parent",
                      "status": parent_status})
    store.tasks.bind({"thread_id": thread.thread_id, "task_id": task.id, "goal": task.goal, "status": "active"})

    def scope(current):
        current.attributes = {**dict(current.attributes or {}), "conversation_thread_id": thread.thread_id,
                              "conversation_task_id": parent_task_id}

    manager.mutate(task.id, scope)
    _attempt(manager, task.id, 1)
    # 与 runner_completion_wake._notify_parent_terminal 同一写法：终态原样投影到子代理会话关联。
    store.tasks.update_status({"task_id": task.id, "status": link_status})
    shell = SimpleNamespace(config=AgentConfig(), subagents=manager, root=Path(manager.workspace),
                            home_paths=SimpleNamespace(home=Path(manager.workspace)),
                            conversation_store=store,
                            runtime_guard_policy=RuntimeGuardPolicy(provider_transient_redispatch_limit=limit))
    return shell, manager, store, thread, manager.load(task.id)


# 函数用途: 读出子代理会话关联的当前状态（小写）。
def _link_status(store, thread, run_id: str) -> str:
    links = {link.task_id: link for link in store.tasks.list(thread.thread_id)}
    return str(links[run_id].status or "").lower()


@pytest.fixture
def _clean_supervision(monkeypatch):
    from agent_py_agent.agent.settings import model_profiles

    monkeypatch.setattr(model_profiles, "model_catalog_generation", lambda _paths: "gen-429")
    monkeypatch.setattr(provider_backoff, "SHARED_PROVIDER_BACKOFF", provider_backoff.ProviderBackoff())


@pytest.mark.parametrize("channel", ["feishu", "tui"])
def test_scoped_provider_supply_failure_reopens_its_own_link_and_redispatches(
    tmp_path, monkeypatch, _clean_supervision, channel,
):
    agent, manager, store, thread, task = _scoped_failed_run(tmp_path, channel=channel)
    decision = conversation_lifecycle_decisions(agent, [task])[task.id]
    assert decision.reason == "run_link_closed" and decision.task_status == "failed"
    calls: list = []
    bg, start = _fake_start(manager, calls)
    seen_links: list[str] = []

    def start_after_gate(actual_agent, tasks, request_params, **kwargs):
        # 真实 auto_start_tasks 会再过一次生命周期门：重开必须发生在启动之前。
        seen_links.append(_link_status(store, thread, task.id))
        assert conversation_lifecycle_decisions(actual_agent, tasks)[task.id].allowed
        return start(actual_agent, tasks, request_params, **kwargs)

    monkeypatch.setattr(bg, "auto_start_tasks", start_after_gate)

    summary = capability_auto_sweep.redispatch_provider_supply_failures(agent)

    # 修复前：calls == []，摘要只有 provider_supply_redispatched=0。
    assert calls == [[task.id]] and seen_links == ["active"]
    assert summary["provider_supply_redispatched"] == 1
    assert summary["provider_supply_link_reopened"] == 1 and summary["provider_supply_link_restored"] == 0
    assert manager.load(task.id)._extra_fields["provider_retry_count"] == 1


def test_unlaunched_reopen_restores_the_failure_projection(tmp_path, monkeypatch, _clean_supervision):
    agent, manager, store, thread, task = _scoped_failed_run(tmp_path, channel="feishu")
    from agent_py_agent.agent.agent_core.orchestration.background import dispatch as bg

    monkeypatch.setattr(bg, "auto_start_tasks", lambda *_args, **_kwargs: {"status": "failed", "run_ids": []})

    summary = capability_auto_sweep.redispatch_provider_supply_failures(agent)

    assert summary["provider_supply_redispatched"] == 0
    assert summary["provider_supply_link_reopened"] == 1 and summary["provider_supply_link_restored"] == 1
    assert _link_status(store, thread, task.id) == "failed"
    assert manager.load(task.id).status == "FAILED"
    assert conversation_lifecycle_decisions(agent, [manager.load(task.id)])[task.id].reason == "run_link_closed"


def test_start_exception_restores_the_failure_projection(tmp_path, monkeypatch, _clean_supervision):
    agent, manager, store, thread, task = _scoped_failed_run(tmp_path, channel="tui")
    from agent_py_agent.agent.agent_core.orchestration.background import dispatch as bg

    def boom(*_args, **_kwargs):
        raise RuntimeError("已有启动尚未回收，拒绝重复接纳")

    monkeypatch.setattr(bg, "auto_start_tasks", boom)

    with pytest.raises(RuntimeError):
        capability_auto_sweep.redispatch_provider_supply_failures(agent)

    assert _link_status(store, thread, task.id) == "failed"


@pytest.mark.parametrize("link_status", ["CANCELLED", "superseded", "taken_over", "completed", "abandoned"])
def test_link_closed_for_any_other_reason_is_never_reopened(tmp_path, monkeypatch, _clean_supervision,
                                                            link_status):
    agent, manager, store, thread, task = _scoped_failed_run(tmp_path, channel="feishu", link_status=link_status)
    calls: list = []
    bg, start = _fake_start(manager, calls)
    monkeypatch.setattr(bg, "auto_start_tasks", start)

    summary = capability_auto_sweep.redispatch_provider_supply_failures(agent)

    assert calls == [] and summary["provider_supply_redispatched"] == 0
    assert "provider_supply_link_reopened" not in summary
    assert _link_status(store, thread, task.id) == link_status.lower()


def test_closed_parent_keeps_failed_child_closed(tmp_path, monkeypatch, _clean_supervision):
    agent, manager, store, thread, task = _scoped_failed_run(tmp_path, channel="feishu", parent_status="cancelled")
    calls: list = []
    bg, start = _fake_start(manager, calls)
    monkeypatch.setattr(bg, "auto_start_tasks", start)

    summary = capability_auto_sweep.redispatch_provider_supply_failures(agent)

    assert conversation_lifecycle_decisions(agent, [task])[task.id].reason == "parent_link_closed"
    assert calls == [] and "provider_supply_link_reopened" not in summary
    assert _link_status(store, thread, task.id) == "failed"


def test_exhausted_redispatch_budget_never_reopens_the_link(tmp_path, monkeypatch, _clean_supervision):
    from agent_py_agent.agent.agent_core.orchestration.dispatch import orphan_revive_ledger

    agent, manager, store, thread, task = _scoped_failed_run(tmp_path, channel="tui", limit=1)
    calls: list = []
    bg, start = _fake_start(manager, calls)
    monkeypatch.setattr(bg, "auto_start_tasks", start)
    wall = [time.time()]
    monkeypatch.setattr(orphan_revive_ledger, "time", SimpleNamespace(time=lambda: wall[0]))

    first = capability_auto_sweep.redispatch_provider_supply_failures(agent)
    assert first["provider_supply_redispatched"] == 1 and calls == [[task.id]]
    # 重派后再次 429：runner 收口重新把 FAILED 投影到关联。
    store.tasks.update_status({"task_id": task.id, "status": "FAILED"})
    wall[0] += orphan_revive_ledger.ORPHAN_REVIVE_BACKOFF_MAX_SECONDS

    second = capability_auto_sweep.redispatch_provider_supply_failures(agent)

    assert len(calls) == 1 and second["provider_supply_budget_exhausted"] == 1
    assert "provider_supply_link_reopened" not in second
    assert _link_status(store, thread, task.id) == "failed"
    receipt = manager.load(task.id).attributes["provider_supply_redispatch"]
    assert receipt["status"] == "retry_budget_exhausted" and receipt["limit"] == 1
