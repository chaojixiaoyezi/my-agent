"""旧版绑定业务空间的监控：首轮执行前即拒并暂停，只在原通道提醒一次，之后不再每轮静默失败。"""
from __future__ import annotations

import json
import time
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
from agent_py_agent.agent.conversation import (
    BackgroundMainAgentRuntime,
    BackgroundMainAgentScheduler,
)
from agent_py_agent.agent.conversation.business_contracts import BusinessExecutionContext
from agent_py_agent.agent.conversation.host_actor import actor_from_scope
from agent_py_agent.agent.scheduler import tool as schedule_tool
from agent_py_agent.agent.scheduler.tool import ScheduleTool
from agent_py_agent.tests.test_monitor_direct_model_scope import FEISHU_USER, _owner_agent
from agent_py_agent.tests.test_scheduler_runtime import _RetryDelivery


@pytest.fixture(params=["local", "feishu"])
def legacy_monitor(tmp_path, request, monkeypatch):
    provider = request.param
    actor = "main" if provider == "local" else FEISHU_USER
    agent = _owner_agent(tmp_path, provider)
    agent.scheduler_service.monitor_jitter_window_seconds = 0
    store = agent.conversation_store
    origin = store.threads.get_or_create({
        "channel": provider, "channel_user_id": actor, "channel_conversation_id": "oc_space_monitor",
        "canonical_user_id": actor, "owner_id": agent.home_paths.owner_id,
        "owner_home": str(agent.home_paths.owner_home_dir), "cwd": str(tmp_path),
    })
    params = RunParams(request_id="space-monitor", task_attributes={"conversation_thread_id": origin.thread_id})
    if provider == "feishu":
        params.host_channel_actor = actor_from_scope(agent, SimpleNamespace(channel=provider,
            channel_conversation_id="oc_space_monitor", channel_user_id=actor), origin.thread_id, params.request_id)
    agent._current_run_params = params
    delivery = _RetryDelivery()
    delivery.status = "not_applicable" if provider == "local" else "sent"
    agent.delivery_service = delivery
    runtime = BackgroundMainAgentRuntime(agent=agent, store=store, channels=delivery)
    scheduler = BackgroundMainAgentScheduler({"runtime": runtime, "store": store, "scheduler_service": agent.scheduler_service})
    # 旧版在业务空间任务里建监控时冻结的快照；本版本不再产生，只能从升级前的数据读到。
    legacy = BusinessExecutionContext(
        owner_id=str(agent.home_paths.owner_id), space_id="space-legacy", project_ref=None, task_id="stask-legacy",
        space_revision=2, binding_id=None, selected_method_refs=(), asset_version_refs=(),
        schema_version="business-execution-context.v1").to_dict()
    monkeypatch.setattr(schedule_tool, "capture_business_context", lambda _agent: legacy)
    created = ScheduleTool(agent).execute({"action": "create", "name": "空间巡检", "description": "检查进度",
        "prompt": "汇报进度", "schedule_kind": "every", "every_seconds": 600, "delivery": {"mode": "origin"}})
    assert created.ok, created.output
    job_id = json.loads(created.output)["job"]["job_id"]
    repo = agent.scheduler_repository
    assert repo.get_job(job_id)["business_context"] == legacy
    model_calls = []
    monkeypatch.setattr(agent, "run", lambda *a, **k: model_calls.append(1) or pytest.fail("旧空间监控不能进入模型"))

    def notices():
        if provider == "local":
            return [m.content for m in store.messages.recent(origin.thread_id, limit=20)
                    if m.metadata.get("monitor_attention_notice")]
        return [env.content for ctx, env, _ in delivery.attempts if ctx.idempotency_key.startswith("monitor-attention:")]

    def run_due_round():
        now = repo.get_job(job_id)["next_run_at"]
        monkeypatch.setattr(time, "time", lambda: now)
        agent.scheduler_service.enqueue_ready_runs(now=now)
        run, = repo.queued_runs(now=now)
        scheduler.tick_thread(run["thread_id"], now=now)
        return run

    try:
        yield SimpleNamespace(agent=agent, repo=repo, job_id=job_id, store=store, notices=notices,
                              run_due_round=run_due_round, model_calls=model_calls)
    finally:
        agent.scheduler_service.monitor_pool.shutdown()


def test_first_refusal_pauses_monitor_and_notifies_once_on_its_channel(legacy_monitor):
    c = legacy_monitor
    run = c.run_due_round()
    job = c.repo.get_job(c.job_id)
    assert job["status"] == "paused" and "业务空间已移除" in job["paused_reason"]
    assert not c.store.wakes.pending() and not c.repo.get_active_run(run["run_id"])
    rows, errors = c.repo.history(job_id=c.job_id)
    assert not errors and [(r["status"], r["error_code"]) for r in rows] == [("failed", "SCHEDULER_SPACE_RETIRED")]
    assert c.model_calls == []
    # 暂停后不再排新轮，也就不会每轮静默失败；提醒只有一条。
    later = time.time() + 7 * 86400
    c.agent.scheduler_service.enqueue_ready_runs(now=later)
    assert not c.repo.queued_runs(now=later)
    notice, = c.notices()
    assert "空间巡检" in notice and "已暂停" in notice and "业务空间已移除" in notice
    assert "/" not in notice and "my-agent" not in notice


def test_no_model_context_inheritance_and_no_new_binding_from_legacy_turn(legacy_monitor):
    from agent_py_agent.agent.scheduler.execution_policy import (
        ScheduledBusinessContextError,
        capture_business_context,
    )

    c = legacy_monitor
    row = c.repo.get_job(c.job_id)["business_context"]
    params = RunParams(task_attributes={"business_context": row})
    agent = SimpleNamespace(home_paths=c.agent.home_paths, _current_run_params=params)
    assert capture_business_context(agent) is None
    context = BusinessExecutionContext.from_dict(row)
    params.business_context = context
    agent.subagents = SimpleNamespace(runtime_db=SimpleNamespace(business_context_for_execution=lambda **kw: context))
    with pytest.raises(ScheduledBusinessContextError, match="SCHEDULER_SPACE_RETIRED"):
        capture_business_context(agent)


def test_legacy_run_is_frozen_but_not_executable_and_unbound_job_stays_unbound(legacy_monitor):
    from copy import deepcopy
    from dataclasses import replace

    from agent_py_agent.agent.conversation.business_contracts import BusinessPackageVersion
    from agent_py_agent.agent.scheduler.execution_policy import (
        ScheduledBusinessContextError,
        scheduled_business_context,
        verified_scheduled_business_metadata,
    )
    from agent_py_agent.agent.scheduler.repository import _reserved_run

    c = legacy_monitor
    job = c.repo.get_job(c.job_id)
    context = replace(BusinessExecutionContext.from_dict(job["business_context"]),
        asset_version_refs=("synthetic-v1",), selected_method_refs=("capability:synthetic-pack",),
        package_versions=(BusinessPackageVersion("capability:synthetic-pack", "digest-v1", "activation-v1"),),
        package_versions_state="frozen")
    job["business_context"] = context.to_dict()
    run = _reserved_run(job, trigger="schedule", scheduled_for=1000, dispatch_after=1000, now=1000)
    repo = SimpleNamespace(owner=c.repo.owner, get_job=lambda *args, **kwargs: job, get_active_run=lambda _: run)
    agent = SimpleNamespace(scheduler_repository=repo, home_paths=c.agent.home_paths, conversation_store=c.store)
    params = RunParams(task_id=run["run_id"], source="scheduler_tool", business_context=context,
                       task_attributes={"conversation_thread_id": run["thread_id"]})
    with pytest.raises(ScheduledBusinessContextError, match="RUN_UNCLAIMED"):
        verified_scheduled_business_metadata(agent, params, c.agent.home_paths.owner_id)
    run.update(status="claimed", claim_id="synthetic-claim")
    with pytest.raises(ScheduledBusinessContextError, match="SCHEDULER_SPACE_RETIRED"):
        verified_scheduled_business_metadata(agent, params, c.agent.home_paths.owner_id)
    job["business_context"]["package_versions"][0]["version_ref"] = "digest-v2"
    assert run["business_context"] == context.to_dict()
    with pytest.raises(ScheduledBusinessContextError, match="SOURCE_CONFLICT"):
        scheduled_business_context(agent, run)
    with pytest.raises(ScheduledBusinessContextError, match="OWNER_MISMATCH"):
        scheduled_business_context(agent, {**run, "owner": {"id": "other"}})
    legacy = deepcopy(run)
    legacy.pop("business_context")
    job.pop("business_context")
    assert scheduled_business_context(agent, legacy) is None
