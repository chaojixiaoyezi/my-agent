"""LLM: 效果后结算遇到连接准入延后的有界重试（2026-11-27 60 路压测 P1-1 机制 B）。

真机证据：runtime.db 单库连接满载（attempt_refused:sqlite_connection_capacity_database 6,769 次、608 次
RuntimeDatabaseDeferred），已完成的工具在 finish_tool_operation 时拿不到连接，被记成 UNKNOWN 并阻断整轮。

规则：
- 只重放"准入被拒、事务从未开始"的延后（effect_outcome=not_started、retryable）；预算内成功即正常结算。
- 预算耗尽、非准入类延后、本线程持有事务时的拒绝：不重试或停止重试，保持原 UNKNOWN 收口（settle_crash）。
- 冲突（holder/generation 不符）仍原样上抛，不改写权威行。
"""

from __future__ import annotations

import time
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.io import sqlite_pool
from agent_py_agent.agent.local_storage import LocalStore
from agent_py_agent.agent.local_storage.tool_operations import (
    TOOL_OPERATION_SUCCEEDED,
    TOOL_OPERATION_UNKNOWN,
    ToolOperationClaimRequest,
    ToolOperationCompletionRequest,
    new_tool_operation_holder,
)
from agent_py_agent.agent.runtime_db import managed_operation_store as managed
from agent_py_agent.agent.runtime_db import recovery_guard
from agent_py_agent.agent.runtime_db.operation_store_selector import select_operation_store
from agent_py_agent.agent.runtime_db.recovery_guard import RuntimeDatabaseDeferred
from agent_py_agent.tests.test_tool_operation_managed_gate import (
    _agent,
    _direct_register_chain,
    _repo,
    _store,
)


# LLM: 假时钟同步替换 recovery_guard/managed 的 time 与 sqlite_pool._now：sleep 推进 monotonic，重试与入队共享同一时钟。
# 函数用途: 安装可推进的假时钟，返回记录的睡眠时长列表。
def _fake_clock(monkeypatch):
    clock = {"now": 1000.0}
    sleeps: list[float] = []

    def sleep(seconds):
        sleeps.append(seconds)
        clock["now"] += seconds

    fake_time = SimpleNamespace(monotonic=lambda: clock["now"], sleep=sleep, time=time.time)
    monkeypatch.setattr(recovery_guard, "time", fake_time)
    monkeypatch.setattr(managed, "time", fake_time)
    monkeypatch.setattr(sqlite_pool, "_now", lambda: clock["now"])
    return sleeps


# 函数用途: 构造连接准入被拒（事务未开始）的延后异常。
def _admission_refusal(**overrides):
    exc = RuntimeDatabaseDeferred("sqlite_connection_capacity_database", effect_scope="database_connection_admission",
                                  effect_outcome=overrides.pop("effect_outcome", "not_started"))
    for key, value in overrides.items():
        setattr(exc, key, value)
    return exc


# LLM: 真实 runtime.db 权威链：登记 run/attempt 后领取一次执行，供结算断言读回权威行。
# 函数用途: 返回 (repo, store, claim, run_id)。
def _managed_claim(tmp_path, run_id="run-settle"):
    repo = _repo(tmp_path)
    _agent_run_id, attempt_id = _direct_register_chain(repo, run_id, task_id=f"task-{run_id}")
    store_obj = select_operation_store(_agent(repo=repo, tools=None, store=_store(tmp_path), root=tmp_path))
    claim = store_obj.claim_tool_operation(ToolOperationClaimRequest(
        owner_id="owner-a", run_id=run_id, task_id=f"task-{run_id}", operation_id=f"tool_call:{attempt_id}:call-1",
        tool="settle_write", args_hash="sha256:ab", idempotency_key=f"key-{run_id}", idempotency_scope="business",
        idempotency_namespace="settle_write", holder=new_tool_operation_holder(), lease_expires_at=9999999999.0,
        resource_scopes=("workspace:/settle-out",), attempt_id=attempt_id,
    ))
    assert claim.action == "execute"
    return repo, store_obj, claim, run_id


# 函数用途: 以 claim 的 holder/generation 结算成功。
def _finish(store_obj, claim, run_id, status=TOOL_OPERATION_SUCCEEDED):
    return store_obj.finish_tool_operation(ToolOperationCompletionRequest(
        owner_id="owner-a", run_id=run_id, operation_id=claim.record.operation_id,
        holder_id=claim.record.holder_id, generation=claim.record.generation,
        status=status, result={"ok": True}, error_code="",
    ))


# 函数用途: 让模块里的 _settle_operation_via_repo 先抛给定异常若干次，再走真实实现；返回调用计数。
def _flaky_settle(monkeypatch, failures):
    real = managed._settle_operation_via_repo
    calls = {"n": 0}

    def settle(*args, **kwargs):
        calls["n"] += 1
        if failures:
            raise failures.pop(0)
        return real(*args, **kwargs)

    monkeypatch.setattr(managed, "_settle_operation_via_repo", settle)
    return calls


# 函数用途: 读回操作行状态与未知原因。
def _row(repo, operation_id):
    with repo._runtime_connection() as conn:
        return conn.execute("SELECT status, outcome_json FROM tool_operations WHERE operation_id = ?",
                            (operation_id,)).fetchone()


def test_managed_settle_retries_admission_refusal_until_durable(tmp_path, monkeypatch):
    sleeps = _fake_clock(monkeypatch)
    repo, store_obj, claim, run_id = _managed_claim(tmp_path)
    calls = _flaky_settle(monkeypatch, [_admission_refusal(), _admission_refusal()])
    record = _finish(store_obj, claim, run_id)
    assert record.status == TOOL_OPERATION_SUCCEEDED
    assert calls["n"] == 3 and len(sleeps) == 2
    assert all(0 < delay <= recovery_guard.SETTLE_ADMISSION_RETRY_BUDGET_SECONDS for delay in sleeps)
    assert _row(repo, claim.record.operation_id)["status"] == "SUCCEEDED"


def test_managed_settle_budget_exhausted_keeps_unknown(tmp_path, monkeypatch):
    sleeps = _fake_clock(monkeypatch)
    repo, store_obj, claim, run_id = _managed_claim(tmp_path)
    calls = _flaky_settle(monkeypatch, [_admission_refusal() for _ in range(64)])
    with pytest.raises(RuntimeDatabaseDeferred):
        _finish(store_obj, claim, run_id)
    assert 1 < calls["n"] < 64
    # 最后一次睡眠按“期限 − 当前假时钟”截断，抖动是随机的，浮点累加可比预算多出 1e-13 量级；只容这一点舍入误差。
    assert sum(sleeps) <= recovery_guard.SETTLE_ADMISSION_RETRY_BUDGET_SECONDS + 1e-9
    row = _row(repo, claim.record.operation_id)
    assert row["status"] == "UNKNOWN" and "settle_crash:RuntimeDatabaseDeferred" in row["outcome_json"]


@pytest.mark.parametrize("failure", [
    _admission_refusal(effect_outcome="unknown"),
    _admission_refusal(admission_wait="skipped_in_transaction"),
    RuntimeDatabaseDeferred("physical_close_unconfirmed", effect_outcome="not_started"),
])
def test_managed_settle_non_admission_failures_are_not_retried(tmp_path, monkeypatch, failure):
    sleeps = _fake_clock(monkeypatch)
    repo, store_obj, claim, run_id = _managed_claim(tmp_path)
    calls = _flaky_settle(monkeypatch, [failure])
    with pytest.raises(RuntimeDatabaseDeferred):
        _finish(store_obj, claim, run_id)
    assert calls["n"] == 1 and sleeps == []
    assert _row(repo, claim.record.operation_id)["status"] == "UNKNOWN"


# LLM: 取消/中断请求出现后不再重试，交回原 UNKNOWN 收口，不拖住停止。
# 函数用途: 验证取消请求下准入延后不重试。
def test_managed_settle_does_not_retry_after_cancellation(tmp_path, monkeypatch):
    from agent_py_agent.agent.common import cancellation

    sleeps = _fake_clock(monkeypatch)
    repo, store_obj, claim, run_id = _managed_claim(tmp_path)
    calls = _flaky_settle(monkeypatch, [_admission_refusal()])
    monkeypatch.setattr(cancellation, "cancellation_requested", lambda: True)
    with pytest.raises(RuntimeDatabaseDeferred):
        _finish(store_obj, claim, run_id)
    assert calls["n"] == 1 and sleeps == []


# LLM: LocalStore（非托管运行）的同类结算：本函数对同一 holder/generation/结果幂等，准入被拒时整体重放。
# 函数用途: 验证 LocalStore.finish_tool_operation 在首次连接准入被拒后重试成功。
def test_local_store_finish_retries_admission_refusal(tmp_path, monkeypatch):
    sleeps = _fake_clock(monkeypatch)
    store = LocalStore(tmp_path / "local.db", enable_fts=False)
    now = time.time()
    claim = store.claim_tool_operation(ToolOperationClaimRequest(
        owner_id="owner-a", run_id="run-1", task_id="run-1", operation_id="tool_call:call-1", tool="counting_write",
        args_hash="sha256:cd", idempotency_key="idem:operation:test", idempotency_scope="operation",
        idempotency_namespace="counting_write", holder=new_tool_operation_holder(), lease_expires_at=now + 60, now=now,
    ))
    real_connection = store._connection
    refusals = [_admission_refusal()]

    def connection(*args, **kwargs):
        if refusals:
            raise refusals.pop(0)
        return real_connection(*args, **kwargs)

    monkeypatch.setattr(store, "_connection", connection)
    record = store.finish_tool_operation(ToolOperationCompletionRequest(
        owner_id="owner-a", run_id="run-1", operation_id="tool_call:call-1", holder_id=claim.record.holder_id,
        generation=claim.record.generation, status=TOOL_OPERATION_SUCCEEDED, result={"ok": True}, error_code="",
    ))
    assert record.status == TOOL_OPERATION_SUCCEEDED and len(sleeps) == 1
    assert store.get_tool_operation(owner_id="owner-a", run_id="run-1",
                                    operation_id="tool_call:call-1").status != TOOL_OPERATION_UNKNOWN
