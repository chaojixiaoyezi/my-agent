"""真实调度、临时 owner 和合成脚本；只有模型路线、探针及渠道使用进程内替身。"""
import time
from collections import OrderedDict
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.assets.descriptor import AssetDescriptor
from agent_py_agent.agent.assets.script_store import ScriptStore
from agent_py_agent.agent.backends import provider_availability as availability
from agent_py_agent.agent.backends.base import EchoBackend
from agent_py_agent.agent.backends.errors import ProviderQuotaExhaustedError
from agent_py_agent.agent.conversation import (
    BackgroundMainAgentRuntime,
    BackgroundMainAgentScheduler,
    background_supply_backoff,
    runtime,
)
from agent_py_agent.agent.scheduler.execution_policy import execution_definition_ref
from agent_py_agent.agent.scheduler.repository import SchedulerJobCreateRequest
from agent_py_agent.agent.settings import AgentConfig, model_scope
from agent_py_agent.agent.workflows import ScriptRunner
from agent_py_agent.tests.test_scheduler_runtime import _Backend, _RetryDelivery

_ROUTE = "synthetic-route"
_SCHEDULE = {"kind": "every", "every_seconds": 3600, "anchor_at": 1000, "timezone": "UTC"}


@pytest.fixture(params=["local", "feishu"])
def case(tmp_path, request, monkeypatch):
    from agent_py_agent.agent.core import SimpleAgent

    provider = request.param
    user = "main" if provider == "local" else "ou_supply_test"
    config = AgentConfig(model_backend="echo", enable_plugins=False, my_agent_home=str(tmp_path / "home"),
        my_agent_owner_provider=provider, my_agent_owner_kind="main" if provider == "local" else "user",
        my_agent_owner_id=user)
    agent = SimpleAgent(config, tmp_path)
    backend = _Backend()
    agent.backend = EchoBackend()
    agent.backend.generate = backend.generate
    channels = agent.delivery_service = _RetryDelivery()
    channels.status = "sent" if provider == "feishu" else "not_applicable"
    store = agent.conversation_store
    home = agent.home_paths.owner_home_dir
    thread = store.threads.get_or_create({
        "channel": provider, "channel_conversation_id": "oc_supply", "canonical_user_id": user,
        "channel_user_id": user, "owner_id": agent.home_paths.owner_id, "owner_home": str(home),
        "workspace_root": str(tmp_path), "now": 900})
    service = agent.scheduler_service
    service.monitor_jitter_window_seconds = 0
    # 这一组验的是脚本和要用模型的活排在同一个聊天里时互不耽误。8 月以前没写归属的聊天仍是这样跑。
    service.own_thread_provider = None
    rt = BackgroundMainAgentRuntime(agent=agent, store=store, channels=channels)
    scheduler = BackgroundMainAgentScheduler({"runtime": rt, "store": store, "scheduler_service": service})
    notices, probes, scripts = [], [], []
    config_stub = SimpleNamespace(model_name="fixture", model_backend="echo", api_base="", api_key_env="",
                                  model_auth_ref="", config_sources={"model_name": {"profile_id": "test"}})
    monkeypatch.setattr(availability, "_windows", OrderedDict())
    monkeypatch.setattr(background_supply_backoff, "_thread_config", lambda *_: config_stub)
    monkeypatch.setattr(model_scope, "provider_availability_key", lambda *_: _ROUTE)
    monkeypatch.setattr(background_supply_backoff, "_submit_provider_work", lambda callback: callback())
    monkeypatch.setattr(background_supply_backoff, "_probe", lambda *_: probes.append("probe") or True)
    monkeypatch.setattr(runtime, "_send_supply_notice", lambda _, notice: notices.append(notice) or "合成任务")
    monkeypatch.setattr(scheduler._supply_backoff, "_destination", lambda tid: tid)
    run = ScriptRunner.run_script

    def observe(self, script_id, *args, **kwargs):
        scripts.append(script_id)
        return run(self, script_id, *args, **kwargs)

    monkeypatch.setattr(ScriptRunner, "run_script", observe)
    err = ProviderQuotaExhaustedError("synthetic", details={"retry_after_seconds": 600})
    window = availability.record_failure(_ROUTE, "quota", err, 1000)
    assert window.kind == "quota" and window.deadline == 1600
    try:
        yield SimpleNamespace(agent=agent, scheduler=scheduler, tid=thread.thread_id, repo=agent.scheduler_repository,
            store=store, backend=backend, scripts=scripts, probes=probes, notices=notices, window=window)
    finally:
        scheduler.close_gateway_ready_planning()
        service.monitor_pool.shutdown()


def _due(case, kind="fixed"):
    fields = {}
    if kind != "model":
        code = 'raise SystemExit(3)' if kind == "failure" else 'print(6 * 7)'
        if kind == "quiet":
            code = "n = 6 * 7"
        definition = ScriptStore(case.agent.home_paths.owner_home_dir).save_script(
            AssetDescriptor("counter", "script", "合成计算", metadata={"effects": "read_only"}), code)
        if kind in {"pre", "quiet"}:
            fields["pre_script"] = "counter"
            if case.agent.home_paths.owner_provider == "local":
                fields["creator"] = {"local": True}
        elif kind == "rule":
            fields["rules"] = [{"id": "counter", "name": "旧规则", "use_llm": False, "schedule": _SCHEDULE,
                "tool": {"name": "scripts", "arguments": {"action": "run", "script_id": "counter"}}}]
        else:
            fields["execution_target"] = {"kind": "script", "asset_id": "counter", "input_ref": {"inputs": {}},
                "execution_definition_ref": execution_definition_ref("script", "counter", definition)}
    job, _ = case.repo.create_job(SchedulerJobCreateRequest(name=kind, prompt="脚本巡检", thread_id=case.tid,
        source_thread_id=case.tid, schedule=_SCHEDULE, now=900, delivery={"mode": "none"}, **fields))
    case.agent.scheduler_service.enqueue_ready_runs(now=1001)
    return next(run for run in case.repo.queued_runs(now=1001) if run["job_id"] == job["job_id"])


def _resume(case):
    scheduler = case.scheduler
    assert scheduler.ready_thread_ids(now=1600) == ()
    assert case.probes == ["probe"] and availability.current(_ROUTE) is None
    assert scheduler.ready_thread_ids(now=1601) == (case.tid,)
    scheduler.tick_thread(case.tid, now=1601)
    assert len(case.backend.prompts) == 1 and not case.store.wakes.pending()


@pytest.mark.parametrize("kind", ["fixed", "rule", "quiet"])
def test_no_model_wake_finishes_without_supply_probe_or_notice(case, kind):
    run = _due(case, kind)
    scheduler, tid = case.scheduler, run["thread_id"]
    # 每拍沿用真实存储时限；探测页可在取到首行前到期，最多给三次原生规划拍。
    assert any(scheduler.has_ready_wake(now=1002) for _ in range(3))
    assert scheduler.ready_thread_ids(now=1002, limit=1, deadline=time.monotonic() + 5) == (tid,)
    scheduler.tick_thread(tid, now=1002)
    history, errors = case.repo.history()
    assert not errors and [(r["run_id"], r["status"]) for r in history] == [(run["run_id"], "done")]
    assert history[0].get("model_call_count", 0) == 0
    if kind == "quiet":
        assert history[0]["delivery_reason"] == "pre_script_quiet"
    assert case.scripts == ["counter"] and not case.backend.prompts
    assert not case.store.wakes.pending() and not scheduler.has_ready_wake(now=1003)
    assert scheduler.ready_thread_ids(now=1003) == ()
    assert not case.notices and not case.probes and availability.current(_ROUTE) == case.window


def test_blocked_wake_does_not_spend_consume_limit_or_lose_recovery(case, monkeypatch):
    monkeypatch.setattr(runtime, "PENDING_WAKE_CONSUME_LIMIT_COUNT", 1)
    model = case.store.wakes.raise_signal({"thread_id": case.tid, "reason": "subagent_runner_finished", "now": 950})
    run = _due(case)
    assert run["thread_id"] == case.tid and case.store.wakes.pending()[0] == model
    scheduler = case.scheduler
    assert scheduler.ready_thread_ids(now=1002) == (case.tid,)
    scheduler.tick_thread(case.tid, now=1002)
    assert case.repo.get_active_run(run["run_id"]) is None and case.scripts == ["counter"]
    assert case.store.wakes.pending() == [model] and not case.backend.prompts
    assert not scheduler.has_ready_wake(now=1003) and scheduler.ready_thread_ids(now=1004) == ()
    assert [(n.task_id, n.recovered) for n in case.notices] == [(model.root_task_id, False)]
    _resume(case)
    assert case.scripts == ["counter"]


def test_only_script_step_advances_then_original_summary_resumes(case):
    run = _due(case, "pre")
    scheduler = case.scheduler
    scheduler.tick_thread(case.tid, now=1002)
    active = case.repo.get_active_run(run["run_id"])
    assert active["pre_script_observation"]["stdout"].strip() == "42" and active["status"] == "queued"
    assert not case.backend.prompts and case.scripts == ["counter"]
    assert not scheduler.has_ready_wake(now=1003) and scheduler.ready_thread_ids(now=1004) == ()
    assert [n.task_id for n in case.notices] == [run["run_id"]]
    scheduler.tick_thread(case.tid, now=1005)
    assert case.repo.get_active_run(run["run_id"])["claim_epoch"] == active["claim_epoch"]
    _resume(case)
    assert case.scripts == ["counter"] and "42" in case.backend.prompts[0]
    rows, errors = case.repo.history()
    assert not errors and [(r["run_id"], r["status"]) for r in rows] == [(run["run_id"], "done")]


def test_script_failure_defers_model_repair_not_business_execution(case):
    run = _due(case, "failure")
    scheduler = case.scheduler
    scheduler.tick_thread(case.tid, now=1002)
    active = case.repo.get_active_run(run["run_id"])
    assert active["target_outcome"]["status"] == "failed" and active["status"] == "queued"
    assert case.scripts == ["counter"] and not case.backend.prompts
    assert scheduler.ready_thread_ids(now=1003) == ()
    assert [n.task_id for n in case.notices] == [run["run_id"]]
    _resume(case)
    assert case.scripts == ["counter"]


def test_exact_wake_authority_only_and_cooldown_preserved(case, monkeypatch):
    run = _due(case)
    scheduler = case.scheduler
    scheduler._supply_backoff.record_failure(case.tid, 1001)
    with monkeypatch.context() as patch:
        for delta in [{"owner": {}}, {"job_id": "job_other"}, {"thread_id": "other"}, {"wake_signal_id": "other"},
                      {"definition_generation": 999}, {"status": "running"}, {"cancel_requested_at": 1001},
                      {"dispatch_retired": True}, {"use_llm": True}, {"execution_target": {}},
                      {"target_start": {"phase": "started"}}, {"trigger": "failure_investigation"}, None]:
            patch.setattr(case.repo, "get_active_run", lambda *_a, **_k: None if delta is None else {**run, **delta})
            assert scheduler.ready_thread_ids(now=1002) == (), delta
    assert scheduler.ready_thread_ids(now=1002) == (case.tid,)
    scheduler.tick_thread(case.tid, now=1002)
    assert case.scripts == ["counter"] and not case.notices
    assert scheduler._supply_backoff.next_attempt_at(case.tid) == 1031


def test_same_thread_model_job_and_observation_remain_gated(case):
    run = _due(case, "model")
    case.store.observations.append({"thread_id": case.tid, "event_type": "test", "summary": "仅执行脚本",
                                    "requires_main_agent": True, "now": 1001})
    assert case.scheduler.ready_thread_ids(now=1002) == ()
    case.scheduler.tick_thread(case.tid, now=1002)
    assert case.repo.get_active_run(run["run_id"])["claim_epoch"] == 0
    assert case.store.observations.unhandled_requiring_main(limit=0)
    assert not case.backend.prompts and not case.scripts


def test_scheduled_model_and_fixed_script_share_a_thread_but_not_supply(case):
    model = _due(case, "model")
    script = _due(case)
    assert model["thread_id"] == script["thread_id"] == case.tid
    scheduler = case.scheduler
    assert scheduler.ready_thread_ids(now=1002) == (case.tid,)
    scheduler.tick_thread(case.tid, now=1002)
    assert case.repo.get_active_run(script["run_id"]) is None and case.scripts == ["counter"]
    assert case.repo.get_active_run(model["run_id"])["claim_epoch"] == 0 and not case.backend.prompts
    assert [n.task_id for n in case.notices] == [model["run_id"]]
    assert not scheduler.has_ready_wake(now=1003) and scheduler.ready_thread_ids(now=1004) == ()
    _resume(case)
    assert case.repo.get_active_run(model["run_id"]) is None and case.scripts == ["counter"]
