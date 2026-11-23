"""RF-W2 供应类失败重派钉子测试（T2.1–T2.4）。

20-TUI 实测（2026-11-22）：8 个子代理因 MiniMax 429 / ProviderRetryBlocked 落 FAILED，runner_attempts=1、
provider_retry_count=0，永不重派。两道闸：批次启动记录整批共享、宿主 pid 一直活，失败成员仍被当成"启动中"；
自动监督只复活 PLANNING/PENDING，从不回看供应类 FAILED。本文件钉住：已结算成员不再被批次记录挡住；
监督步骤只在原候选门、生命周期门、复活账退避与共享供应商窗口全部放行后经同一启动入口重派，额度用尽写一次回执；
非供应类失败、用户停止、父级关闭不被复活；与显式派工并发时 reserve_runner_start CAS 只放行一个执行轮。
全部只在 tmp_path 与隔离 MY_AGENT_HOME 内运行，不启动模型、Gateway 或子进程。
"""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.orchestration.dispatch import (
    capability_auto_sweep,
    orphan_revive_ledger,
)
from agent_py_agent.agent.agent_core.runner.dispatch import (
    RunnerCandidatePolicy,
    _background_start_active,
    _is_dispatch_runner_candidate,
    _runner_retry_reason,
)
from agent_py_agent.agent.backends import provider_backoff
from agent_py_agent.agent.runtime_db.operations import RuntimeConflictError
from agent_py_agent.agent.settings.config import AgentConfig
from agent_py_agent.agent.settings.deployment_policy import RuntimeGuardPolicy
from agent_py_agent.agent.subagents.manager import SubAgentManager
from agent_py_agent.agent.subagents.runner_start import reserve_runner_start


# LLM: 与 test_opt_recovery_counters 同一口径：开始与收口各走一次 canonical mutate，恢复计数只由持久化层推进。
# 函数用途: 在临时任务上走一拍"开始→按给定终态收口"的真实执行轮。
def _attempt(manager: SubAgentManager, run_id: str, number: int, *, status: str = "FAILED",
             failure: str = "transient_error"):
    def start(task):
        task.runner_active_attempt_id = f"attempt-{number}"
        task.status = "RUNNING"
        task.failure_type = ""

    manager.mutate(run_id, start)

    def settle(task):
        task.runner_attempts += 1
        task.runner_active_attempt_id = ""
        task.status = status
        task.failure_type = failure
        task.turn_end_reason = "error"

    return manager.mutate(run_id, settle)


# 函数用途: 创建一个子代理并按需挂上整批共享的后台启动记录、runner 会话或停止回执（只经 canonical mutate 写入）。
def _settled(manager: SubAgentManager, *, status: str = "FAILED", failure: str = "transient_error",
             batch: dict | None = None, session: dict | None = None, cancel: dict | None = None):
    task = manager.create_run(goal=f"provider supply {status}", thought="供应失败", plan=["run"], depth=1)
    if status in {"FAILED", "TIMEOUT", "CANCELLED"}:
        _attempt(manager, task.id, 1, status=status, failure=failure)

    def attach(current):
        if status not in {"FAILED", "TIMEOUT", "CANCELLED"}:
            current.status = status
            current.failure_type = failure
        attrs = dict(current.attributes or {})
        for key, value in (("background_start", batch), ("runner_session", session), ("cancel_subagents", cancel)):
            if value is not None:
                attrs[key] = dict(value)
        current.attributes = attrs

    manager.mutate(task.id, attach)
    return manager.load(task.id)


def _batch_record() -> dict:
    return {"launch_id": "bg-batch-rf-w2", "status": "running", "pid": os.getpid(),
            "attempt_id": "attempt-batch", "updated_at": time.time()}


def _fresh_session(run_id: str) -> dict:
    now = time.time()
    return {"schema_version": "runner_session_pool.v1", "session_id": f"sess-{run_id}", "run_id": run_id,
            "worker_pid": os.getpid(), "status": "running", "heartbeat_at": now, "interval_seconds": 5.0,
            "started_at": now - 1, "ended_at": 0.0}


# 函数用途: 与既有监督测试同形的最小 agent 外壳（无会话存储时生命周期门按未绑定任务放行）。
def _agent(manager: SubAgentManager, *, limit: int = 2) -> SimpleNamespace:
    return SimpleNamespace(config=AgentConfig(), subagents=manager, root=Path(manager.workspace),
                           home_paths=SimpleNamespace(home=Path(manager.workspace)),
                           runtime_guard_policy=RuntimeGuardPolicy(provider_transient_redispatch_limit=limit))


# 函数用途: 替换后台启动入口：模拟"真实启动后供应商立即再次 429"，并按启动语义推进计数。
def _fake_start(manager: SubAgentManager, calls: list):
    from agent_py_agent.agent.agent_core.orchestration.background import dispatch as bg

    def start(agent, tasks, request_params, *, expected_attempt_ids=None, retry_failed=False):
        assert retry_failed is True
        ids = [str(task.id) for task in tasks]
        calls.append(ids)
        for run_id in ids:
            _attempt(manager, run_id, manager.load(run_id).runner_attempts + 1)
        return {"status": "started", "run_ids": ids}

    return bg, start


def test_t2_1_settled_batch_member_is_not_launching_and_becomes_provider_retry_candidate(tmp_path):
    manager = SubAgentManager(tmp_path / "subs")
    failed = _settled(manager, batch=_batch_record())
    running = _settled(manager, status="RUNNING", failure="", batch=_batch_record(), session=_fresh_session("running"))
    pending = _settled(manager, status="PENDING", failure="", batch=_batch_record())

    assert failed.attributes["background_start"]["status"] == "running"
    assert failed.attributes["background_start"]["pid"] == os.getpid()
    assert _background_start_active(failed) is False
    assert _background_start_active(running) is True
    assert _background_start_active(pending) is True
    policy = RunnerCandidatePolicy(runner_retry_limit=1)
    assert _is_dispatch_runner_candidate(failed, policy=policy) is True
    assert _runner_retry_reason(failed, 1).startswith("failure_type=transient_error; retry=1/+")
    # 已结算但 runner 会话仍新鲜（线程尚在收尾）时仍按在启处理，不提前重派。
    unwinding = _settled(manager, batch=_batch_record(), session=_fresh_session("unwinding"))
    assert _background_start_active(unwinding) is True


def test_t2_2_supervisor_waits_for_provider_window_and_ledger_then_stops_at_budget(tmp_path, monkeypatch):
    from agent_py_agent.agent.settings import model_profiles

    manager = SubAgentManager(tmp_path / "subs")
    task = _settled(manager)
    agent = _agent(manager, limit=2)
    calls: list = []
    bg, start = _fake_start(manager, calls)
    monkeypatch.setattr(bg, "auto_start_tasks", start)
    monkeypatch.setattr(model_profiles, "model_catalog_generation", lambda _paths: "gen-rf-w2")
    clock = [1000.0]
    backoff = provider_backoff.ProviderBackoff(clock=lambda: clock[0], jitter=lambda: 0.5)
    monkeypatch.setattr(provider_backoff, "SHARED_PROVIDER_BACKOFF", backoff)
    wall = [time.time()]
    monkeypatch.setattr(orphan_revive_ledger, "time", SimpleNamespace(time=lambda: wall[0]))
    permit, _wait, _change = backoff.reserve("https://provider.example")
    backoff.finish(permit, outcome="failed")

    deferred = capability_auto_sweep.redispatch_provider_supply_failures(agent)
    assert deferred["provider_supply_window_deferred"] == 1 and calls == []
    assert deferred["provider_open_routes"] == 1

    clock[0] += 3.0
    first = capability_auto_sweep.redispatch_provider_supply_failures(agent)
    assert first["provider_supply_redispatched"] == 1 and calls == [[task.id]]
    assert manager.load(task.id)._extra_fields["provider_retry_count"] == 1
    ledger = orphan_revive_ledger._load(orphan_revive_ledger.revive_ledger_path(manager.workspace))
    assert ledger[task.id]["attempts"] == 1 and ledger[task.id]["last_reason"] == "provider_supply_failure"

    backoff_skip = capability_auto_sweep.redispatch_provider_supply_failures(agent)
    assert backoff_skip["provider_supply_revive_skipped"] == {"backoff": 1} and len(calls) == 1

    wall[0] += orphan_revive_ledger.ORPHAN_REVIVE_BACKOFF_INITIAL_SECONDS * 2
    second = capability_auto_sweep.redispatch_provider_supply_failures(agent)
    assert second["provider_supply_redispatched"] == 1 and len(calls) == 2
    assert manager.load(task.id)._extra_fields["provider_retry_count"] == 2

    wall[0] += orphan_revive_ledger.ORPHAN_REVIVE_BACKOFF_MAX_SECONDS
    exhausted = capability_auto_sweep.redispatch_provider_supply_failures(agent)
    current = manager.load(task.id)
    receipt = current.attributes["provider_supply_redispatch"]
    assert exhausted["provider_supply_budget_exhausted"] == 1 and len(calls) == 2
    assert receipt["status"] == "retry_budget_exhausted" and receipt["provider_retry_count"] == 2
    assert receipt["reason_code"] == "PROVIDER_SUPPLY_RETRY_BUDGET_EXHAUSTED" and receipt["limit"] == 2
    assert current.status == "FAILED"
    again = capability_auto_sweep.redispatch_provider_supply_failures(agent)
    assert again.get("provider_supply_budget_exhausted") == 0 and len(calls) == 2


def test_t2_3_non_provider_user_stopped_and_closed_parent_runs_are_not_revived(tmp_path, monkeypatch):
    manager = SubAgentManager(tmp_path / "subs")
    _settled(manager, failure="runner_error")
    _settled(manager, status="CANCELLED", failure="cancelled",
             cancel={"reason": "conversation_user_stop", "previous_status": "FAILED"})
    closed_parent = _settled(manager)
    agent = _agent(manager)
    calls: list = []
    bg, start = _fake_start(manager, calls)
    monkeypatch.setattr(bg, "auto_start_tasks", start)
    original = capability_auto_sweep.conversation_lifecycle_decisions

    def decisions(actual_agent, tasks, **kwargs):
        result = original(actual_agent, tasks, **kwargs)
        if closed_parent.id in result:
            result[closed_parent.id] = SimpleNamespace(allowed=False, reason="parent_superseded")
        return result

    monkeypatch.setattr(capability_auto_sweep, "conversation_lifecycle_decisions", decisions)

    summary = capability_auto_sweep.redispatch_provider_supply_failures(agent)

    assert calls == [] and summary["provider_supply_redispatched"] == 0
    assert "provider_supply_budget_exhausted" not in summary


def test_t2_4_supervisor_and_explicit_dispatch_race_reserves_exactly_one_attempt(tmp_path, monkeypatch):
    manager = SubAgentManager(tmp_path / "subs")
    task = _settled(manager)
    agent = _agent(manager, limit=8)
    from agent_py_agent.agent.agent_core.orchestration.background import dispatch as bg

    winners: list[tuple[str, str]] = []
    conflicts: list[str] = []
    lock = threading.Lock()

    def reserve(source: str) -> dict:
        try:
            attempt = reserve_runner_start(manager, task.id, launch_id=source)
        except RuntimeConflictError:
            with lock:
                conflicts.append(source)
            return {"status": "failed", "run_ids": []}
        with lock:
            winners.append((source, attempt))
        return {"status": "started", "run_ids": [task.id]}

    def supervisor_start(actual_agent, tasks, request_params, *, expected_attempt_ids=None, retry_failed=False):
        return reserve(f"supervisor-{threading.get_ident()}")

    monkeypatch.setattr(bg, "auto_start_tasks", supervisor_start)
    # 进程级共享退避换成干净实例，避免同进程其它用例遗留的关闭窗口把监督线程全部推迟。
    monkeypatch.setattr(provider_backoff, "SHARED_PROVIDER_BACKOFF", provider_backoff.ProviderBackoff())
    barrier = threading.Barrier(32)

    def worker(index: int) -> None:
        barrier.wait()
        if index % 2:
            capability_auto_sweep.redispatch_provider_supply_failures(agent)
        else:
            reserve(f"explicit-{index}")

    threads = [threading.Thread(target=worker, args=(index,)) for index in range(32)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    assert not any(thread.is_alive() for thread in threads)

    assert len(winners) == 1, winners
    explicit = [name for name in conflicts if name.startswith("explicit")]
    explicit += [name for name, _attempt in winners if name.startswith("explicit")]
    assert len(explicit) == 16
    source, attempt = winners[0]
    record = manager.load(task.id).attributes["background_start"]
    assert record["launch_id"] == source and record["attempt_id"] == attempt
    # 赛后再扫一次：已有预留的 run 不会被监督派出第二个执行轮。
    capability_auto_sweep.redispatch_provider_supply_failures(agent)
    assert len(winners) == 1


@pytest.mark.parametrize("opened", [False, True])
def test_provider_backoff_peek_is_read_only(opened):
    clock = [50.0]
    backoff = provider_backoff.ProviderBackoff(clock=lambda: clock[0], jitter=lambda: 0.5)
    if opened:
        permit, _wait, _change = backoff.reserve("https://provider.example")
        backoff.finish(permit, outcome="failed")
    before = backoff.open_seconds()
    assert backoff.open_seconds("https://provider.example") == before
    assert (before > 0) is opened
    # S1-6（V2-W8）：只数仍在窗口内的线路；健康线路不计入，计数本身也不占许可。
    healthy, _wait, _change = backoff.reserve("https://other.example")
    backoff.finish(healthy, outcome="success")
    assert backoff.open_route_count() == (1 if opened else 0)
    # 窥视不能占用许可或推进探针：真实 reserve 的结果与窥视前一致。
    clock[0] += 10.0
    assert backoff.open_seconds() == 0.0
    permit, wait, _change = backoff.reserve("https://provider.example")
    assert permit is not None and wait == 0.0
