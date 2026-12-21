"""三方审计 H11 / Neon P1-3 回归：工具结算已提交后，返回记录不得再依赖第二次 runtime.db 连接准入。

旧实现只对结算写入做准入重试，提交后另开连接回读权威行；回读在连接满载时被拒（RuntimeDatabaseDeferred），
协调器就把已落库的 SUCCEEDED 降成 unknown / completion_persistence_failed 并阻断整轮。
现在结算事务在提交前同连接读出权威行、提交成功后才交付；真实提交失败与身份冲突的语义不变；
有界准入重试在退避醒来后按同一口径复核期限与停止，退避期间到来的取消不再换来一次重放。
"""

from __future__ import annotations

import contextlib
import sqlite3
import time
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common import cancellation
from agent_py_agent.agent.concurrency import interrupt
from agent_py_agent.agent.io import sqlite_pool
from agent_py_agent.agent.local_storage.tool_operations import (
    TOOL_OPERATION_SUCCEEDED,
    ToolOperationCompletionRequest,
)
from agent_py_agent.agent.runtime_db import managed_operation_store as managed
from agent_py_agent.agent.runtime_db import recovery_guard
from agent_py_agent.agent.runtime_db.recovery_guard import RuntimeDatabaseDeferred
from agent_py_agent.agent.runtime_db.repository import RuntimeConflictError
from agent_py_agent.tests._tool_runtime_harness import runtime_snapshot_for_tools
from agent_py_agent.tests.test_settlement_admission_retry import (
    _admission_refusal,
    _fake_clock,
    _finish,
    _flaky_settle,
    _managed_claim,
    _row,
)
from agent_py_agent.tests.test_tool_operation_managed_gate import (
    _direct_register_chain,
    _gate_call,
    _managed_chain,
    _params,
    _PathWriteTool,
    _repo,
    _store,
    _traced_call,
)


# LLM: 只在“结算事务已提交”到“返回记录交付”之间布置一次连接准入拒绝：真实结算原语返回即上膛，
#   _settled_record 结束即撤下。旧实现在这段里另开连接回读，必然撞上；新实现这段不再开连接。
# 函数用途: 安装提交后回读窗口内的一次性准入拒绝，返回记录上膛/触发次数的计数器。
def _refuse_post_commit_readback(monkeypatch, repo):
    state = {"armed": False, "fired": 0, "commits": 0}
    real_connection = repo._runtime_connection
    real_settle = managed._settle_operation_via_repo
    real_settled_record = managed.ManagedOperationStore._settled_record

    def connection(*args, **kwargs):
        if state["armed"]:
            state["armed"] = False
            state["fired"] += 1
            raise _admission_refusal()
        return real_connection(*args, **kwargs)

    def settle(*args, **kwargs):
        settled = real_settle(*args, **kwargs)
        state["commits"] += 1
        state["armed"] = True
        return settled

    def settled_record(self, *args, **kwargs):
        try:
            return real_settled_record(self, *args, **kwargs)
        finally:
            state["armed"] = False

    monkeypatch.setattr(repo, "_runtime_connection", connection)
    monkeypatch.setattr(managed, "_settle_operation_via_repo", settle)
    monkeypatch.setattr(managed.ManagedOperationStore, "_settled_record", settled_record)
    return state


def test_post_commit_readback_refusal_returns_committed_success(tmp_path, monkeypatch):
    _fake_clock(monkeypatch)
    repo, store_obj, claim, run_id = _managed_claim(tmp_path, "run-readback")
    state = _refuse_post_commit_readback(monkeypatch, repo)
    record = _finish(store_obj, claim, run_id)
    assert state == {"armed": False, "fired": 0, "commits": 1}  # 提交后没有第二次连接准入
    assert record.status == TOOL_OPERATION_SUCCEEDED
    assert (record.operation_id, record.holder_id, record.generation) == (
        claim.record.operation_id, claim.record.holder_id, claim.record.generation)
    assert record.run_id == run_id and record.completed_at > 0 and record.result == {"ok": True}
    assert _row(repo, claim.record.operation_id)["status"] == "SUCCEEDED"
    # 同事务读出的记录与提交后的权威行逐字段一致（旧实现另开连接读到的就是这一行）。
    assert record == managed._operation_record(repo, claim.record.operation_id, owner_id="owner-a",
                                               run_id=run_id, task_id="")


def test_post_commit_refusal_through_coordinator_keeps_success_and_one_handler_call(tmp_path, monkeypatch):
    _fake_clock(monkeypatch)
    repo = _repo(tmp_path)
    store = _store(tmp_path)
    _agent_run_id, attempt_id = _direct_register_chain(repo, "run-h11", task_id="task-h11")
    tool = _PathWriteTool("managed_write_h11")
    agent = _managed_chain(repo, store, [tool], tmp_path)
    snap = runtime_snapshot_for_tools({"managed_write_h11": tool}, run_id="run-h11")
    params = _params(run_id="run-h11", task_id="task-h11", snapshot=snap)
    call = _gate_call(run_id="run-h11", tool_name="managed_write_h11", operation_id=f"tool_call:{attempt_id}:call-h11",
                      snapshot=snap, attempt_id=attempt_id)
    state = _refuse_post_commit_readback(monkeypatch, repo)

    execution = _traced_call(agent, params, call)

    assert execution.result.error_code != "TOOL_OPERATION_OUTCOME_UNKNOWN", execution.result.output
    assert execution.result.ok, execution.result.output
    assert state["commits"] == 1 and state["fired"] == 0
    assert tool.calls == 1
    assert len(tool.settlements) == 1  # 权威终态落库后才通知工具
    operations = repo.operations_for_attempt(attempt_id)
    assert [row["status"] for row in operations] == ["SUCCEEDED"]
    # 同 effect key 重放只取回已落库结果，绝不再调 handler。
    replay = _traced_call(agent, params, call)
    assert replay.result.ok and tool.calls == 1
    assert [row["status"] for row in repo.operations_for_attempt(attempt_id)] == ["SUCCEEDED"]


def test_replaced_settle_primitive_without_row_gets_retried_readonly_readback(tmp_path, monkeypatch):
    # 测试替身替换了结算原语且不交回行（旧调用形状）：退回另行回读，但回读在准入重试内，延后不变成“结果未知”。
    sleeps = _fake_clock(monkeypatch)
    repo, store_obj, claim, run_id = _managed_claim(tmp_path, "run-legacy-double")
    real_settle = managed._settle_operation_via_repo

    def settle_without_row(*args, **kwargs):
        real_settle(*args, **kwargs)

    monkeypatch.setattr(managed, "_settle_operation_via_repo", settle_without_row)
    state = _refuse_post_commit_readback(monkeypatch, repo)
    record = _finish(store_obj, claim, run_id)
    assert state["commits"] == 1 and state["fired"] == 1 and len(sleeps) == 1
    assert record.status == TOOL_OPERATION_SUCCEEDED
    assert _row(repo, claim.record.operation_id)["status"] == "SUCCEEDED"


def test_refusal_before_settlement_transaction_still_retries_then_succeeds(tmp_path, monkeypatch):
    sleeps = _fake_clock(monkeypatch)
    repo, store_obj, claim, run_id = _managed_claim(tmp_path, "run-pre-commit")
    real_connection = repo._runtime_connection
    real_settle = managed._settle_operation_via_repo
    state = {"armed": False, "fired": 0, "settle_calls": 0}

    def connection(*args, **kwargs):
        if state["armed"]:
            state["armed"] = False
            state["fired"] += 1
            raise _admission_refusal()
        return real_connection(*args, **kwargs)

    def settle(*args, **kwargs):
        state["settle_calls"] += 1
        state["armed"] = state["settle_calls"] == 1  # 只拒第一次结算事务自己的连接准入：事务从未开始
        return real_settle(*args, **kwargs)

    monkeypatch.setattr(repo, "_runtime_connection", connection)
    monkeypatch.setattr(managed, "_settle_operation_via_repo", settle)
    record = _finish(store_obj, claim, run_id)
    assert state == {"armed": False, "fired": 1, "settle_calls": 2}
    assert len(sleeps) == 1
    assert record.status == TOOL_OPERATION_SUCCEEDED
    assert _row(repo, claim.record.operation_id)["status"] == "SUCCEEDED"


# LLM: 只替换结算事务那一次借出的连接：所有调用照转真实连接，唯独 COMMIT 报 I/O 错（CAS 已执行、提交失败、整事务回滚）。
# 类用途: 模拟真实提交失败的连接代理。
class _CommitFails:
    def __init__(self, conn):
        self._conn = conn

    def __getattr__(self, name):
        return getattr(self._conn, name)

    def commit(self):
        raise sqlite3.OperationalError("disk I/O error")


def test_true_commit_failure_keeps_unknown_semantics(tmp_path, monkeypatch):
    sleeps = _fake_clock(monkeypatch)
    repo, store_obj, claim, run_id = _managed_claim(tmp_path, "run-commit-fails")
    real_connection = repo._runtime_connection
    real_settle = managed._settle_operation_via_repo
    state = {"armed": False, "settle_calls": 0}

    @contextlib.contextmanager
    def connection(*args, **kwargs):
        with real_connection(*args, **kwargs) as conn:
            if state["armed"]:
                state["armed"] = False
                yield _CommitFails(conn)
            else:
                yield conn

    def settle(*args, **kwargs):
        state["settle_calls"] += 1
        state["armed"] = True
        return real_settle(*args, **kwargs)

    monkeypatch.setattr(repo, "_runtime_connection", connection)
    monkeypatch.setattr(managed, "_settle_operation_via_repo", settle)
    with pytest.raises(sqlite3.OperationalError, match="disk I/O error"):
        _finish(store_obj, claim, run_id)
    assert state["settle_calls"] == 1 and sleeps == []  # 真实写失败不按准入延后重放
    row = _row(repo, claim.record.operation_id)
    assert row["status"] == "UNKNOWN" and "settle_crash:OperationalError" in row["outcome_json"]


def test_holder_conflict_keeps_authoritative_row_untouched(tmp_path, monkeypatch):
    sleeps = _fake_clock(monkeypatch)
    repo, store_obj, claim, run_id = _managed_claim(tmp_path, "run-conflict")
    before = _row(repo, claim.record.operation_id)["status"]
    with pytest.raises(RuntimeConflictError):
        store_obj.finish_tool_operation(ToolOperationCompletionRequest(
            owner_id="owner-a", run_id=run_id, operation_id=claim.record.operation_id,
            holder_id="holder-forged", generation=claim.record.generation,
            status=TOOL_OPERATION_SUCCEEDED, result={"ok": True}, error_code="",
        ))
    assert sleeps == [] and before not in {"SUCCEEDED", "UNKNOWN"}
    assert _row(repo, claim.record.operation_id)["status"] == before  # 冲突不改写权威行，留给真 holder 收口


# LLM: 假时钟的 sleep 在“睡眠期间”触发停止：取消、中断，或时间越过整个预算（期限耗尽）。
# 函数用途: 安装在退避期间到来停止信号的假时钟，返回睡眠记录。
def _stop_during_backoff(monkeypatch, stop):
    clock = {"now": 1000.0}
    flags = {"cancel": False, "interrupt": False}
    sleeps: list[float] = []

    def sleep(seconds):
        sleeps.append(seconds)
        clock["now"] += seconds
        if stop == "deadline":
            clock["now"] += recovery_guard.SETTLE_ADMISSION_RETRY_BUDGET_SECONDS
        else:
            flags[stop] = True

    fake_time = SimpleNamespace(monotonic=lambda: clock["now"], sleep=sleep, time=time.time)
    monkeypatch.setattr(recovery_guard, "time", fake_time)
    monkeypatch.setattr(managed, "time", fake_time)
    monkeypatch.setattr(sqlite_pool, "_now", lambda: clock["now"])
    monkeypatch.setattr(cancellation, "cancellation_requested", lambda: flags["cancel"])
    monkeypatch.setattr(interrupt, "is_interrupted", lambda *args, **kwargs: flags["interrupt"])
    return sleeps


@pytest.mark.parametrize("stop", ["cancel", "interrupt", "deadline"])
def test_stop_arriving_during_backoff_prevents_next_persist(monkeypatch, stop):
    sleeps = _stop_during_backoff(monkeypatch, stop)
    refusal = _admission_refusal()
    calls = []

    def persist():
        calls.append(len(calls))
        if len(calls) == 1:
            raise refusal
        return "persisted-again"

    with pytest.raises(RuntimeDatabaseDeferred) as caught:
        recovery_guard.retry_settlement_admission(persist)
    assert caught.value is refusal  # 与退避前的放弃同一语义：原样上抛这次延后
    assert calls == [0] and len(sleeps) == 1


def test_managed_finish_cancelled_during_backoff_settles_unknown_once(tmp_path, monkeypatch):
    sleeps = _stop_during_backoff(monkeypatch, "cancel")
    repo, store_obj, claim, run_id = _managed_claim(tmp_path, "run-cancel-backoff")
    calls = _flaky_settle(monkeypatch, [_admission_refusal()])
    with pytest.raises(RuntimeDatabaseDeferred):
        _finish(store_obj, claim, run_id)
    assert calls["n"] == 1 and len(sleeps) == 1
    row = _row(repo, claim.record.operation_id)
    assert row["status"] == "UNKNOWN" and "settle_crash:RuntimeDatabaseDeferred" in row["outcome_json"]
