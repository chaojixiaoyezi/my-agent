"""调度选模失败在原轮结算，提醒分别到本地来源会话与飞书普通用户。"""
from __future__ import annotations

import json
import time
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
from agent_py_agent.agent.assets.descriptor import AssetDescriptor
from agent_py_agent.agent.assets.script_store import ScriptStore
from agent_py_agent.agent.backends.base import EchoBackend
from agent_py_agent.agent.backends.errors import (
    ModelNotConfiguredError,
    ProviderTransientError,
)
from agent_py_agent.agent.conversation import (
    BackgroundMainAgentRuntime,
    BackgroundMainAgentScheduler,
)
from agent_py_agent.agent.conversation.host_actor import actor_from_scope
from agent_py_agent.agent.scheduler.execution import scheduled_direct_model_scope
from agent_py_agent.agent.scheduler.execution_policy import resolve_execution_target
from agent_py_agent.agent.scheduler.tool import ScheduleTool
from agent_py_agent.agent.settings.model_profiles import execute_model_profile_operation
from agent_py_agent.agent.settings.model_scope import current_model_selection
from agent_py_agent.tests.test_model_profiles import add
from agent_py_agent.tests.test_monitor_direct_model_scope import FEISHU_USER, _owner_agent
from agent_py_agent.tests.test_scheduler_runtime import _Backend, _RetryDelivery


@pytest.fixture(params=["local", "feishu"])
def monitor(tmp_path, request, monkeypatch):
    provider = request.param
    actor = "main" if provider == "local" else FEISHU_USER
    agent = _owner_agent(tmp_path, provider)
    agent.scheduler_service.monitor_jitter_window_seconds = 0
    store = agent.conversation_store
    origin = store.threads.get_or_create({
        "channel": provider, "channel_user_id": actor, "channel_conversation_id": "oc_monitor_model",
        "canonical_user_id": actor, "owner_id": agent.home_paths.owner_id,
        "owner_home": str(agent.home_paths.owner_home_dir), "cwd": str(tmp_path),
    })
    params = RunParams(request_id="monitor-model", task_attributes={"conversation_thread_id": origin.thread_id})
    if provider == "feishu":
        params.host_channel_actor = actor_from_scope(agent, SimpleNamespace(channel=provider,
            channel_conversation_id="oc_monitor_model", channel_user_id=actor), origin.thread_id, params.request_id)
    agent._current_run_params = params
    delivery = _RetryDelivery()
    delivery.status = "not_applicable" if provider == "local" else "sent"
    agent.delivery_service = delivery
    runtime = BackgroundMainAgentRuntime(agent=agent, store=store, channels=delivery)
    scheduler = BackgroundMainAgentScheduler({"runtime": runtime, "store": store, "scheduler_service": agent.scheduler_service})
    tool = ScheduleTool(agent)
    fixed, _ = add(agent, model_name="old-model")
    created = tool.execute({"action": "create", "name": "巡检", "description": "检查进度", "prompt": "汇报进度",
        "schedule_kind": "every", "every_seconds": 600, "delivery": {"mode": "origin"},
        "policy": {"on_failure": {"investigate": True, "retry_once": True}},
        "execution": {"mode": "isolated", "model_policy": "fixed", "profile_id": fixed}})
    assert created.ok, created.output
    job_id = json.loads(created.output)["job"]["job_id"]
    execute_model_profile_operation(agent, "delete_model", {"profile_id": fixed})
    repo = agent.scheduler_repository
    backend = _Backend()
    backend.probe_tool_capability = EchoBackend().probe_tool_capability
    from agent_py_agent.agent.settings.model_scope import _profile_backend

    def build(host, config):
        if config.model_name == "owner-default":
            return backend
        return _profile_backend(host, config)

    monkeypatch.setattr("agent_py_agent.agent.settings.model_scope._profile_backend", build)

    def notices():
        if provider == "local":
            return [m.content for m in store.messages.recent(origin.thread_id, limit=20)
                    if m.metadata.get("monitor_attention_notice")]
        return [env.content for ctx, env, _ in delivery.attempts if ctx.idempotency_key.startswith("monitor-attention:")]

    def reserve():
        now = repo.get_job(job_id)["next_run_at"]
        monkeypatch.setattr(time, "time", lambda: now)
        agent.scheduler_service.enqueue_ready_runs(now=now)
        run, = repo.queued_runs(now=now)
        return run

    try:
        yield SimpleNamespace(agent=agent, repo=repo, job_id=job_id, tool=tool, store=store, origin=origin,
                              backend=backend, scheduler=scheduler, notices=notices, reserve=reserve)
    finally:
        agent.scheduler_service.monitor_pool.shutdown()


def _default(agent):
    profile, _ = add(agent, model_name="owner-default")
    execute_model_profile_operation(agent, "set_default", {"profile_id": profile})
    return profile


@pytest.mark.parametrize("missing", ["deleted", "unconfigured"])
def test_runs_on_owner_default_and_notifies_once(monitor, missing):
    c = monitor
    if missing == "unconfigured":
        execute_model_profile_operation(c.agent, "select", {"profile_id": "default"}, thread_id=c.origin.thread_id)
        c.repo.update_job(c.job_id, patch={"execution": {"mode": "isolated"}},
                          expected_version=c.repo.get_job(c.job_id)["version"])
    saved = c.repo.get_job(c.job_id)["execution"]
    default = _default(c.agent)
    for _ in range(2):
        run = c.reserve()
        c.scheduler.tick_thread(run["thread_id"], now=time.time())
        assert not c.store.wakes.pending()
        assert c.repo.get_job(c.job_id)["execution"] == saved
    rows, errors = c.repo.history(job_id=c.job_id)
    assert not errors and [r["status"] for r in rows] == ["done", "done"]
    assert all(r["model_fallback_profile_id"] == default for r in rows)
    assert len(c.backend.prompts) == 2
    notice, = c.notices()
    assert "默认模型" in notice and "巡检" in notice


@pytest.mark.parametrize("missing", ["deleted", "unconfigured"])
def test_no_default_closes_wake_and_pauses_until_chat_resume(monitor, missing):
    c = monitor
    if missing == "unconfigured":
        c.repo.update_job(c.job_id, patch={"execution": {"mode": "isolated"}},
                          expected_version=c.repo.get_job(c.job_id)["version"])
    run = c.reserve()
    c.scheduler.tick_thread(run["thread_id"], now=time.time())
    job = c.repo.get_job(c.job_id)
    assert job["status"] == "paused" and "模型" in job["paused_reason"]
    assert not c.store.wakes.pending() and not c.repo.get_active_run(run["run_id"])
    assert c.store.tasks.load(run["run_id"]).status == "failed"
    assert not c.repo.queued_runs(now=time.time() + 600)
    rows, errors = c.repo.history(job_id=c.job_id)
    assert not errors and [(r["status"], r["error_code"]) for r in rows] == [("failed", "MODEL_NOT_CONFIGURED")]
    notice, = c.notices()
    assert all(word in notice for word in ("模型", "暂停", "回复", "恢复"))
    assert "/model" not in notice and "schedule update" not in notice
    profile = _default(c.agent)
    result = c.tool.execute({"action": "update", "job_id": c.job_id, "description": "用指定模型检查进度",
                             "execution": {"mode": "isolated", "model_policy": "fixed", "profile_id": profile}})
    assert result.ok, result.output
    result = c.tool.execute({"action": "resume", "job_id": c.job_id})
    assert result.ok, result.output
    assert c.repo.get_job(c.job_id)["status"] == "active"
    assert c.repo.get_job(c.job_id)["execution"]["profile_id"] == profile


def test_direct_scope_defers_missing_model_until_called_and_uses_owner_default(monitor):
    c = monitor
    # 只测试直接执行边界的惰性选模和执行回执，使用当前支持的脚本目标。
    scripts = ScriptStore(c.agent.home_paths.owner_home_dir, workspace_root=c.agent.root)
    scripts.save_script(AssetDescriptor(id="direct_check", kind="script", name="合成检查",
                                         metadata={"effects": "read_only"}), 'print("{}")')
    target, _ = resolve_execution_target(c.agent, {"kind": "script", "asset_id": "direct_check"})
    job = c.repo.get_job(c.job_id)
    rule = {"id": "check", "name": "检查", "use_llm": False, "schedule": job["schedule"],
            "execution": job["execution"],
            "execution_target": target}
    c.repo.update_job(c.job_id, patch={"rules": [rule]}, expected_version=job["version"])
    service = c.agent.scheduler_service

    def start():
        run = c.reserve()
        request = SimpleNamespace(thread_id=run["thread_id"], task_id=run["run_id"])
        signal = c.store.wakes.pending_one(run["wake_signal_id"])
        claim = service.claim_wake(signal, now=time.time()).claim
        c.repo.mark_run_running(claim.run_id, claim.claim_id, now=time.time())
        return claim, scheduled_direct_model_scope(c.agent, service, claim, request)

    claim, scope = start()
    with scope:
        assert c.repo.get_job(c.job_id)["status"] == "active"
        with pytest.raises(ModelNotConfiguredError) as failure:
            c.agent.backend.generate("检查")
        assert "/model" not in str(failure.value) and "schedule update" not in str(failure.value)
    service.finish(claim, status="failed", error_code=failure.value.error_code, error_message=str(failure.value))
    paused = c.repo.get_job(c.job_id)
    assert paused["status"] == "paused" and paused["rules"][0]["enabled"]
    assert paused["rules"][0]["last_error_code"] == "MODEL_NOT_CONFIGURED"
    notices = paused["attention"]["notices"]
    assert [n["event"] for n in notices] == ["model_paused"]
    profile = _default(c.agent)
    assert c.tool.execute({"action": "resume", "job_id": c.job_id}).ok
    assert not c.repo.get_job(c.job_id)["attention"]["notices"]
    claim, scope = start()
    with scope:
        assert current_model_selection(c.agent).resolved_profile_id == profile
        assert c.agent.backend.generate("检查").text
    service.finish(claim, status="done", model_call_count=1)
    notices = [*notices, *c.repo.get_job(c.job_id)["attention"]["notices"]]
    assert [n["event"] for n in notices] == ["model_paused", "model_fallback"]


def test_prior_definition_cannot_pause_edited_monitor(monitor):
    c = monitor
    run = c.reserve()
    profile = _default(c.agent)
    c.repo.update_job(c.job_id, patch={"execution": {**run["execution"], "profile_id": profile}},
                      expected_version=c.repo.get_job(c.job_id)["version"])
    execute_model_profile_operation(c.agent, "set_default", {"profile_id": "default"})
    c.scheduler.tick_thread(run["thread_id"], now=time.time())
    assert not c.store.wakes.pending() and not c.notices()
    assert c.repo.get_job(c.job_id)["status"] == "active"


def test_transient_provider_failure_preserves_same_wake(monitor, monkeypatch):
    c = monitor
    profile = _default(c.agent)
    c.repo.update_job(c.job_id, patch={"execution": {"mode": "isolated", "model_policy": "fixed", "profile_id": profile}},
                      expected_version=c.repo.get_job(c.job_id)["version"])

    def unavailable(*args, **kwargs):
        raise ProviderTransientError("busy", status_code=503)

    monkeypatch.setattr("agent_py_agent.agent.conversation.runtime._invoke_background_main_agent_with_model", unavailable)
    run = c.reserve()
    c.scheduler.tick_thread(run["thread_id"], now=time.time())
    assert c.repo.get_active_run(run["run_id"])["status"] == "queued"
    assert c.store.wakes.pending_one(run["wake_signal_id"])
    assert not c.notices() and c.repo.get_job(c.job_id)["status"] == "active"


def test_resume_retires_unsent_model_pause_before_reconnect(monitor):
    from agent_py_agent.agent.conversation.background_delivery import flush_attention

    c = monitor
    service = c.agent.scheduler_service
    for _ in range(2):
        run = c.reserve()
        signal = c.store.wakes.pending_one(run["wake_signal_id"])
        claim = service.claim_wake(signal, now=time.time()).claim
        c.repo.mark_run_running(claim.run_id, claim.claim_id, now=time.time())
        service.finish(claim, status="failed", error_code="MODEL_NOT_CONFIGURED")
        c.store.wakes.mark_handled(signal.wake_signal_id, now=time.time())
        paused = c.repo.get_job(c.job_id)
        assert paused["status"] == "paused"
        assert c.repo.resume_job(c.job_id, expected_version=paused["version"])["status"] == "active"
    assert flush_attention(c.agent, c.job_id)
    assert c.notices() == []
