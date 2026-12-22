"""085 回归测试：增量 due_index 堆压缩与并发结算共享绝对截止时间。"""
from __future__ import annotations

import sqlite3
import threading
import time
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.io import sqlite_pool
from agent_py_agent.agent.runtime_db import managed_operation_store as managed
from agent_py_agent.agent.runtime_db import recovery_guard
from agent_py_agent.agent.scheduler.due_index import _due_components, _DueIncrementalInput
from agent_py_agent.tests.test_settlement_admission_retry import (
    _finish,
    _managed_claim,
)


def _composite_monitor_store(t0: float) -> dict:
    return {
        "owner": {"provider": "local", "kind": "main", "id": "main"},
        "jobs": {
            "job-composite": {
                "job_id": "job-composite",
                "status": "active",
                "next_run_at": t0 + 30.0,
                "rules": [
                    {"id": "rule-a", "enabled": True, "next_run_at": t0 + 30.0},
                    {"id": "rule-b", "enabled": True, "next_run_at": t0 + 60.0},
                    {"id": "rule-far", "enabled": True, "next_run_at": t0 + 86400.0},
                ],
            }
        },
        "runs": {},
    }


def test_due_heap_stays_bounded_across_200_hot_commits(capsys):
    """P1: 复合监控热提交 N=200 次后，static_heap 元素数必须等于活跃去重键数，不随 N 增长。"""
    t0 = 1_800_000_000.0
    store = _composite_monitor_store(t0)
    inc = _DueIncrementalInput(prior_state=None, changed_jobs=set(), changed_runs=set())
    static_due, _claims = _due_components(store, now=t0, incremental_input=inc)
    state = inc.next_state
    assert state is not None
    assert static_due == t0 + 30.0

    next_a = t0 + 30.0
    next_b = t0 + 60.0
    for step in range(200):
        if step % 2 == 0:
            now = next_a
            next_a += 60.0
        else:
            now = next_b
            next_b += 60.0
        job = store["jobs"]["job-composite"]
        job["rules"][0]["next_run_at"] = next_a
        job["rules"][1]["next_run_at"] = next_b
        job["next_run_at"] = min(next_a, next_b)

        inc = _DueIncrementalInput(
            prior_state=state,
            changed_jobs={"job-composite"},
            changed_runs=set(),
        )
        inc_due, _ = _due_components(store, now=now, incremental_input=inc)
        full_due, _ = _due_components(store, now=now)
        assert inc_due == full_due
        state = inc.next_state
        assert state is not None

    heap_len = len(state.static_heap._heap)
    distinct_len = len(state.static_heap._counts)
    with capsys.disabled():
        print(f" N=200 static_heap_len={heap_len} distinct_keys={distinct_len}", flush=True)
    assert distinct_len == 3
    assert heap_len == distinct_len

    # 禁用远期规则后再热提交一次，确认 copy() 会压缩掉不再活跃的远期堆项
    store["jobs"]["job-composite"]["rules"][2]["enabled"] = False
    inc = _DueIncrementalInput(prior_state=state, changed_jobs={"job-composite"}, changed_runs=set())
    _due_components(store, now=now + 1.0, incremental_input=inc)
    state = inc.next_state
    assert state is not None
    inc2 = _DueIncrementalInput(prior_state=state, changed_jobs={"job-composite"}, changed_runs=set())
    _due_components(store, now=now + 2.0, incremental_input=inc2)
    state2 = inc2.next_state
    assert state2 is not None
    assert len(state2.static_heap._counts) == 2
    assert len(state2.static_heap._heap) == 2


def test_settlement_retry_shares_outer_deadline_for_queue_and_busy_wait(tmp_path, monkeypatch):
    """P2: 并发结算退避重试后，FIFO 排队与 SQLite busy_timeout 必须共享外层剩余绝对截止时间。"""
    clock = {"now": 1000.0}

    def fake_sleep(seconds: float) -> None:
        clock["now"] += 3.5

    fake_time = SimpleNamespace(monotonic=lambda: clock["now"], sleep=fake_sleep, time=time.time)
    monkeypatch.setattr(recovery_guard, "time", fake_time)
    monkeypatch.setattr(managed, "time", fake_time)
    monkeypatch.setattr(sqlite_pool, "_now", lambda: clock["now"])
    repo, store_obj, claim, run_id = _managed_claim(tmp_path, run_id="run-deadline-share")

    observed_queue_budgets: list[float] = []
    observed_busy_ms: list[int] = []
    real_begin = managed.begin_queued_sqlite_write
    attempt = {"n": 0}

    def spy_begin(path, conn, *, deadline):
        attempt["n"] += 1
        observed_queue_budgets.append(deadline - clock["now"])
        observed_busy_ms.append(int(conn.execute("PRAGMA busy_timeout").fetchone()[0]))
        if attempt["n"] == 1:
            raise recovery_guard.SQLiteWriteAdmissionDeferred()
        return real_begin(path, conn, deadline=deadline)

    monkeypatch.setattr(managed, "begin_queued_sqlite_write", spy_begin)
    record = _finish(store_obj, claim, run_id)
    assert record.status == "succeeded"
    assert len(observed_queue_budgets) == 2
    # 第二次尝试已经过 3.5s 退避，剩余预算仅 1.5s，绝不能再给满 5s 排队或 2500ms 忙等
    assert observed_queue_budgets[1] <= 1.6
    assert observed_busy_ms[1] <= 1550


def test_begin_queued_sqlite_write_tightens_busy_timeout_after_fifo_wait(tmp_path, monkeypatch):
    """P2: begin_queued_sqlite_write 排完 FIFO 队头后，应按剩余截止时间收紧 PRAGMA busy_timeout。"""
    db_path = tmp_path / "queued_write.db"
    now = [1000.0]
    monkeypatch.setattr(sqlite_pool, "_now", lambda: now[0])
    conn = sqlite3.connect(db_path, isolation_level=None)
    try:
        conn.execute("PRAGMA busy_timeout=2500")
        wait_key = (sqlite_pool._absolute(db_path), "ordinary", "write")
        entered = threading.Event()
        release = threading.Event()

        def hold_head():
            with sqlite_pool._CAPACITY.fifo_turn(
                wait_key, now[0] + 60.0, recovery_guard.SQLiteWriteAdmissionDeferred
            ):
                entered.set()
                release.wait()

        holder = threading.Thread(target=hold_head)
        holder.start()
        entered.wait()

        def release_later():
            # 写入者真的排在后面了，时钟才走 0.18 秒并让出队头。
            while len(sqlite_pool._CAPACITY.waiters[wait_key]) < 2:
                time.sleep(0.002)
            now[0] += 0.18
            release.set()

        releaser = threading.Thread(target=release_later)
        releaser.start()

        observed_busy: list[int] = []

        class _SpyConn:
            def __init__(self, inner):
                self._inner = inner

            def execute(self, sql, *args):
                if sql == "BEGIN IMMEDIATE":
                    observed_busy.append(int(self._inner.execute("PRAGMA busy_timeout").fetchone()[0]))
                return self._inner.execute(sql, *args)

        sqlite_pool.begin_queued_sqlite_write(db_path, _SpyConn(conn), deadline=now[0] + 0.32)
        conn.rollback()
        holder.join()
        releaser.join()

        assert len(observed_busy) == 1
        assert 139 <= observed_busy[0] <= 140
    finally:
        conn.close()


def test_settlement_queue_deadline_matches_outer_deadline_when_clock_advances(tmp_path, monkeypatch):
    """091: PRAGMA 设置与入队之间推进 X 秒，传给 begin_queued_sqlite_write 的 deadline 必须严格等于外层 deadline。"""
    clock = {"now": 1000.0}
    advance_seconds = 1.25
    real_time = time

    fake_time = SimpleNamespace(
        monotonic=lambda: clock["now"],
        sleep=lambda seconds: clock.__setitem__("now", clock["now"] + seconds),
        time=real_time.time,
    )
    monkeypatch.setattr(recovery_guard, "time", fake_time)
    monkeypatch.setattr(managed, "time", fake_time)
    monkeypatch.setattr(sqlite_pool, "_now", lambda: clock["now"])

    repo, store_obj, claim, run_id = _managed_claim(tmp_path, run_id="run-one-deadline")
    outer_deadline = 1000.0 + recovery_guard.SETTLE_ADMISSION_RETRY_BUDGET_SECONDS

    real_busy_timeout = managed.sqlite_attempt_busy_timeout

    def advancing_busy_timeout(conn, timeout_ms):
        clock["now"] += advance_seconds
        return real_busy_timeout(conn, timeout_ms)

    monkeypatch.setattr(managed, "sqlite_attempt_busy_timeout", advancing_busy_timeout)

    observed_deadlines: list[float] = []
    real_begin = managed.begin_queued_sqlite_write

    def spy_begin(path, conn, *, deadline):
        observed_deadlines.append(deadline)
        return real_begin(path, conn, deadline=deadline)

    monkeypatch.setattr(managed, "begin_queued_sqlite_write", spy_begin)

    record = _finish(store_obj, claim, run_id)
    assert record.status == "succeeded"
    assert observed_deadlines == [outer_deadline]
