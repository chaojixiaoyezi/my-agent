"""S0-5：常开的轻量健康观测。

真实闲置数、失败阶段、维护欠账与 FD 余量此前都看不见。这里钉住：
- 每线程分片计数器/直方图：读时合并、死线程格子并入退役累计（线程反复新建时格子数有界）、标签数有上限；
- SQLite：准入排队与写事务开启等待进直方图；每库 in_use / idle / closing / queued 与最久借出时长；
- HTTP 边缘：停泊唤醒按来源计数；
- 维护：每个存储域的运行、游标推进、完成、失败与推迟原因；
- /status health 段：请求线程不扫 FD（交后台 ReadView），库路径只给文件名加摘要，失败只记 health_error；
- 定期预算日志带 FD 相对水位与告警位。
"""
from __future__ import annotations

import json
import os
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from collections import deque
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.gateway_parts import status_health as status_module
from agent_py_agent.agent.gateway_parts.http_lanes import _DeferredHTTPResponses
from agent_py_agent.agent.io import sqlite_pool
from agent_py_agent.agent.observability import health_metrics as hm
from agent_py_agent.agent.runtime_db.recovery_guard import RuntimeDatabaseDeferred
from agent_py_agent.agent.user_space import owner_maintenance
from agent_py_agent.cli.gateway_loops import _RequestDispatcher
from agent_py_agent.tests._gateway_status_sampling import sample_status_once
from agent_py_agent.tests.test_gateway_admission_wait import _paths

_WAIT = 30.0


def _run_threads(count, target):
    threads = [threading.Thread(target=target, args=(index,)) for index in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(_WAIT)
    assert not any(thread.is_alive() for thread in threads)


def test_counter_merges_thread_shards_and_folds_exited_threads():
    counter = hm.ShardedCounter("probe")
    start = threading.Barrier(8)

    def work(index):
        start.wait(_WAIT)
        for _ in range(2000):
            counter.add("a")
        counter.add("b", index)

    _run_threads(8, work)
    assert counter.snapshot() == {"a": 16000, "b": sum(range(8))}
    # 退出线程的格子并入退役累计，登记表只剩存活线程。
    assert counter._shards == []
    for _ in range(300):
        _run_threads(1, lambda _index: counter.add("churn"))
    assert len(counter._shards) <= hm._SHARD_FOLD_THRESHOLD_COUNT
    assert counter.snapshot() == {"a": 16000, "b": sum(range(8)), "churn": 300}


def test_histogram_quantiles_are_bucket_upper_bounds_and_labels_are_capped():
    histogram = hm.ShardedHistogram("probe", max_labels=2)
    for _ in range(98):
        histogram.observe(0.001, "fast")
    histogram.observe(1.0, "fast")
    histogram.observe(1.0, "fast")
    row = histogram.snapshot()["fast"]
    # 1 ms 落在 (512 µs, 1024 µs] 桶，1 s 落在 (2^19 µs, 2^20 µs] 桶；分位数取桶上界，宁高勿低。
    assert row == {"count": 100, "p50_ms": 1.024, "p99_ms": 1048.576, "max_ms": 1000.0}
    histogram.observe(0.5, "second")
    histogram.observe(0.5, "third")
    histogram.observe(-1.0, "fourth")
    snapshot = histogram.snapshot()
    assert set(snapshot) == {"fast", "second", hm.OVERFLOW_LABEL}
    assert snapshot[hm.OVERFLOW_LABEL]["count"] == 2
    assert snapshot[hm.OVERFLOW_LABEL]["max_ms"] == 500.0


def _check_thread_start_counter():
    original = threading.Thread.start
    assert hm.thread_snapshot()["counter_installed"] is False
    hm.install_thread_start_counter()
    installed = threading.Thread.start
    assert installed.__wrapped__ is original
    hm.install_thread_start_counter()
    assert threading.Thread.start is installed

    before = hm.thread_snapshot()["started_total"]
    born = []
    _run_threads(3, lambda _index: born.append(threading.current_thread()))
    assert len(born) == len(set(born)) == 3
    assert all(thread.native_id is not None for thread in born)
    snapshot = hm.thread_snapshot()
    assert snapshot["counter_installed"] is True and snapshot["live"] >= 1
    assert snapshot["started_total"] - before == 3


def test_thread_start_counter_is_idempotent_and_counts_births():
    # 在独立解释器验证进程级钩子的首次安装，不重置共享进程的计数器。
    code = ("from agent_py_agent.tests.test_s0_5_health_metrics import _check_thread_start_counter\n"
            "_check_thread_start_counter()")
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=Path(__file__).resolve().parents[2], capture_output=True, text=True, timeout=_WAIT, check=False,
    )
    assert result.returncode == 0, result.stderr or result.stdout


class _Watch:
    def __init__(self, changed, source):
        self._changed = changed
        self.source_key = source

    def read_stamp(self):
        return 1

    def changed(self, _stamp):
        return self._changed


def _parked(connection, *, deadline, changed=False, owner="o"):
    return SimpleNamespace(ready=False, connection=connection, deadline=deadline, owner_id=owner,
                           scope_key=("scope",), watch=_Watch(changed, f"src-{id(connection)}"), prefix=bytearray())


def test_parked_wakes_are_counted_by_source():
    server = SimpleNamespace(max_outstanding_requests=8, max_request_workers=8, shutdown_request=lambda conn: None)
    deferred = _DeferredHTTPResponses(server)
    left, right = socket.socketpair()
    closed, _peer = socket.socketpair()
    closed.close()
    try:
        before = hm.PARKED_WAKES.snapshot()
        now = time.monotonic()
        changed = _parked(left, deadline=now + 30, changed=True)
        expired = _parked(right, deadline=now - 1)
        gone = _parked(closed, deadline=now + 30)
        ready = {}
        deferred._probe((changed, expired, gone), now, ready)
        assert [item for queue in ready.values() for item in queue] == [changed, expired]
        quiet = _parked(left, deadline=now + 30)
        deferred._probe((quiet,), now, {})
        after = hm.PARKED_WAKES.snapshot()
        # 只比较本用例改变过的标签：同进程里更早的用例可能已建出别的唤醒标签（如 S5-4 的 data）。
        delta = {label: after.get(label, 0) - before.get(label, 0) for label in after
                 if after.get(label, 0) != before.get(label, 0)}
        assert delta == {"change": 1, "timeout": 1, "disconnect": 1, "idle": 1}
        assert deferred.parked_count() == 0
    finally:
        left.close()
        right.close()
        _peer.close()


def _refusal():
    return RuntimeDatabaseDeferred("sqlite_connection_capacity_database",
                                   effect_scope="database_connection_admission", effect_outcome="not_started")


def test_fifo_wait_is_observed_per_lane_and_database_kind():
    ledger = sqlite_pool._CapacityLedger()
    key = (Path("/srv/owners/a/local.db"), "ordinary")
    label = "ordinary:local.db"
    before = hm.SQLITE_WAIT.snapshot().get(label, {}).get("count", 0)
    head_entered, release_head = threading.Event(), threading.Event()

    def head():
        with ledger.fifo_turn(key, time.monotonic() + _WAIT, _refusal()):
            head_entered.set()
            release_head.wait(_WAIT)

    thread = threading.Thread(target=head)
    thread.start()
    assert head_entered.wait(_WAIT)
    assert ledger.snapshot()["sqlite_queued"] == 1
    with pytest.raises(RuntimeDatabaseDeferred):
        with ledger.fifo_turn(key, time.monotonic() + 0.05, _refusal()):
            pass
    release_head.set()
    thread.join(_WAIT)
    row = hm.SQLITE_WAIT.snapshot()[label]
    assert row["count"] - before == 2
    assert row["max_ms"] >= 50.0
    assert ledger.snapshot()["sqlite_queued"] == 0


@pytest.fixture
def isolated_sqlite_pool_ledger(monkeypatch):
    monkeypatch.setattr(sqlite_pool, "_REGISTRY", sqlite_pool._Registry())
    monkeypatch.setattr(sqlite_pool, "_CAPACITY", sqlite_pool._CapacityLedger())


@pytest.fixture
def pool(tmp_path):
    path = tmp_path / "health.sqlite"

    def open_db():
        return sqlite3.connect(path, check_same_thread=False, cached_statements=0)

    pooled = sqlite_pool.PooledSqlite(path, verify_open=open_db, ensure_schema=lambda _db: None)
    yield pooled
    sqlite_pool.invalidate(path)


def _db_row(pool):
    return sqlite_pool.sqlite_health_snapshot()["by_db"].get(str(pool.path))


@pytest.mark.usefixtures("isolated_sqlite_pool_ledger")
def test_pool_rows_split_in_use_idle_closing_and_queued(pool, monkeypatch):
    with pool.checkout() as conn:
        conn.execute("select 1").fetchone()
        time.sleep(0.02)
        row = _db_row(pool)
        assert row["in_use"] == 1 and row["idle"] == 0
        assert row["oldest_lease_seconds"] >= 0.02
    row = _db_row(pool)
    # 缓存的空闲连接仍持有自己的容量预约。
    assert row == {"reserved": 1, "reserved_by_lane": {"ordinary": 1}, "in_use": 0, "idle": 1, "closing": 0,
                   "queued": 0, "oldest_lease_seconds": 0.0}
    # 已标记关闭、物理关闭尚未完成的连接单列 closing，不冒充空闲。
    (entry,) = sqlite_pool._REGISTRY.entries[pool.path]
    monkeypatch.setattr(entry, "closed", True)
    monkeypatch.setitem(sqlite_pool._CAPACITY.waiters, (pool.path, "ordinary"), deque([(threading.Event(), "r")]))
    row = _db_row(pool)
    assert (row["in_use"], row["idle"], row["closing"], row["queued"]) == (0, 0, 1, 1)


def test_ledger_reservations_cover_connections_outside_the_pool(tmp_path, monkeypatch):
    monkeypatch.setattr(sqlite_pool, "_REGISTRY", sqlite_pool._Registry())
    monkeypatch.setattr(sqlite_pool, "_CAPACITY", sqlite_pool._CapacityLedger())
    path = (tmp_path / "guarded.sqlite").resolve()
    expected = sqlite_pool.sqlite_health_snapshot()["limits"]["per_db"]
    tickets = []
    try:
        while True:
            try:
                tickets.append(sqlite_pool.reserve_sqlite_connection(path))
            except RuntimeDatabaseDeferred as refusal:
                assert refusal.reason == "sqlite_connection_capacity_database"
                break
        row = sqlite_pool.sqlite_health_snapshot()["by_db"][str(path)]
        assert row["reserved"] == len(tickets) == expected
        assert row["reserved_by_lane"] == {"ordinary": len(tickets)} and row["in_use"] == row["idle"] == 0
    finally:
        for ticket in tickets:
            ticket.release()
    assert str(path) not in sqlite_pool.sqlite_health_snapshot()["by_db"]


def test_write_checkout_observes_write_wait(pool):
    before = hm.SQLITE_WRITE_WAIT.snapshot().get("health.sqlite", {}).get("count", 0)
    with pool.checkout(write=True) as conn:
        conn.execute("create table if not exists t (x)")
    with pool.checkout(write=True) as conn:
        conn.execute("insert into t values (1)")
    assert hm.SQLITE_WRITE_WAIT.snapshot()["health.sqlite"]["count"] - before == 2


def test_maintenance_domains_record_progress_errors_and_receipt_facts(monkeypatch):
    def row(kind):
        return hm.MAINTENANCE.snapshot().get(kind, {"runs": 0, "advances": 0, "completes": 0, "errors": 0})

    before = {kind: row(kind) for kind in ("long_term", "gateway_terminal")}

    def advancing(cursor, budget):
        return {"cursor": {"offset": cursor.get("offset", 0) + 1}, "complete": True, "items": 1, "bytes": 1}

    def failing(cursor, budget):
        raise ValueError("boom")

    adapters = {"long_term": advancing, "gateway_terminal": failing}
    # 注册表顺序里 long_term 在 gateway_terminal 之前；失败后本拍停止，后续域不再运行。
    state = owner_maintenance.run_storage_maintenance_slice({}, adapters, max_items=10, max_seconds=10)
    assert [error["kind"] for error in state["errors"]] == ["gateway_terminal"]
    ran = row("long_term")
    assert (ran["runs"] - before["long_term"]["runs"], ran["advances"] - before["long_term"]["advances"],
            ran["completes"] - before["long_term"]["completes"]) == (1, 1, 1)
    assert ran["runs_since_progress"] == 0 and ran["last_complete_at"] is not None
    failed = row("gateway_terminal")
    assert failed["errors"] - before["gateway_terminal"]["errors"] == 1
    assert failed["last_error_code"] == "ValueError"

    clock = [1000.0]
    monkeypatch.setattr(hm, "_monotonic", lambda: clock[0])
    health = hm._MaintenanceHealth()
    health.record_run("k", advanced=False, complete=False)
    health.record_run("k", advanced=False, complete=False)
    health.record_receipt("k", oldest_due_age_seconds=50.0, deferred_reason="budget", item_errors=2)
    health.record_receipt("k", oldest_due_age_seconds=10.0)
    snapshot = health.snapshot()["k"]
    assert snapshot["runs_since_progress"] == 2 and snapshot["item_errors"] == 2
    assert snapshot["oldest_due_age_seconds"] == 50.0 and snapshot["deferred_reasons"] == {"budget": 1}
    # 窗口过期后由新报告覆盖，旧的大值不会一直挂着。
    clock[0] += hm.MAINTENANCE_DUE_WINDOW_SECONDS + 1
    health.record_receipt("k", oldest_due_age_seconds=10.0)
    assert health.snapshot()["k"]["oldest_due_age_seconds"] == 10.0
    for index in range(hm._MAINTENANCE_REASON_MAX_COUNT + 3):
        health.record_receipt("k", deferred_reason=f"r{index}")
    assert len(health.snapshot()["k"]["deferred_reasons"]) == hm._MAINTENANCE_REASON_MAX_COUNT + 1


def _fake_server(parked=3, streams=2):
    return SimpleNamespace(server=SimpleNamespace(_deferred=SimpleNamespace(parked_count=lambda: parked)),
                           business_stream_pool=SimpleNamespace(active_count=streams))


def test_status_health_samples_fds_off_the_request_thread(monkeypatch, pool):
    monkeypatch.setattr(status_module, "_VIEW", None)
    monkeypatch.setattr(status_module, "_FD_SAMPLES", deque(maxlen=status_module.HEALTH_FD_TREND_SAMPLE_COUNT))
    notice_hints = hm.ShardedCounter("test_parked_notice_hints")
    notice_hints.add("thread_batches", 3)
    monkeypatch.setattr(hm, "PARKED_NOTICE_HINTS", notice_hints)
    sampled_on = []
    release_sample = threading.Event()
    real = status_module.sqlite_pool.connection_budget_snapshot

    def recording():
        sampled_on.append(threading.current_thread().name)
        assert release_sample.wait(_WAIT)
        return real()

    monkeypatch.setattr(status_module.sqlite_pool, "connection_budget_snapshot", recording)
    try:
        with pool.checkout() as conn:
            conn.execute("select 1").fetchone()
            first = status_module.status_health(_fake_server())
        assert first["sampled"]["state"] == "initializing" and "fds" not in first["sampled"]
    finally:
        release_sample.set()
    deadline = time.monotonic() + _WAIT
    while status_module._sample_view().generation("process") is None and time.monotonic() < deadline:
        time.sleep(0.01)
    health = status_module.status_health(_fake_server())
    assert sampled_on and threading.current_thread().name not in sampled_on
    assert all(name.startswith("read-view-") for name in sampled_on)
    fds = health["sampled"]["fds"]
    assert fds["total"] > 0 and fds["usage_percent"] is not None and fds["trend"]["samples"] >= 1
    # S5-5：替身服务器没有车道路由与执行器，车道段为空表。
    assert health["http"] == {"parked": 3, "parked_wakes": health["http"]["parked_wakes"], "sse_active": 2,
                              "parked_notice_hints": {"thread_batches": 3},
                              "lanes": {"lanes": {}, "window_seconds": hm.HTTP_LANE_WAIT_WINDOW_SECONDS}}
    sqlite_part = health["sqlite"]
    assert sqlite_part["totals"]["databases"] >= 1 and "sqlite_cached_by_db" not in sqlite_part["ledger"]
    labels = [*sqlite_part["top"], *health["sampled"]["sqlite_connections"]["top"]]
    assert labels and all("/" not in label and "#" in label for label in labels)
    assert str(pool.path) not in json.dumps(health)
    # S1-3 起收尾水位已接入；S1-4 起 stop 收敛水位也已接入。
    assert health["closeout"]["instrumented"] is True and "counts" in health["closeout"]
    assert health["stop"]["instrumented"] is True and "counts" in health["stop"]


def test_fd_trend_reports_slope_and_monotonic_rise(monkeypatch):
    monkeypatch.setattr(status_module, "_FD_SAMPLES", deque(maxlen=status_module.HEALTH_FD_TREND_SAMPLE_COUNT))
    clock = [0.0]
    monkeypatch.setattr(status_module.health_metrics, "monotonic", lambda: clock[0])
    for total in (100, 110, 120, 130, 140):
        trend = status_module._fd_trend(total)
        clock[0] += 10.0
    assert trend["per_minute"] == 60.0 and trend["rising"] is False
    trend = status_module._fd_trend(150)
    assert trend["samples"] == status_module.HEALTH_FD_TREND_MIN_COUNT and trend["rising"] is True
    clock[0] += 10.0
    assert status_module._fd_trend(149)["rising"] is False


def test_status_page_carries_health_and_survives_its_failure(monkeypatch, tmp_path):
    paths = _paths(tmp_path)
    for folder in (paths.inbox, paths.processing):
        folder.mkdir(parents=True)
    paths.state.write_text(json.dumps({"status": "running", "pid": os.getpid(), "started_at": time.time()}))
    server = SimpleNamespace(paths=paths, **vars(_fake_server()))
    sent = []
    handler = SimpleNamespace(_send_json=lambda status, body: sent.append((status, body)))
    sample_status_once(handler, server)
    status, body = sent[-1]
    assert status == 200 and set(body["health"]) == {
        "sampled", "sqlite", "lock_timing", "http", "runtime", "maintenance", "closeout", "stop", "caches", "subprocess_admission"}
    assert isinstance(body["health"]["lock_timing"]["rows"], list)
    json.dumps(body)

    def broken(_server):
        raise RuntimeError("probe failed")

    monkeypatch.setattr(status_module, "status_health", broken)
    sample_status_once(handler, server)
    status, body = sent[-1]
    assert status == 200 and "health" not in body and body["health_error"]


def test_budget_log_reports_relative_fd_watermark(monkeypatch, capsys):
    import agent_py_agent.agent.io.sqlite_pool as pool_module

    monkeypatch.setattr(status_module, "usable_fd_limit", lambda soft: 1000)
    monkeypatch.setattr(pool_module, "connection_budget_snapshot", lambda: {
        "sqlite": {"by_db": {}}, "fds": {"total": 750, "soft_limit": 4096}})
    stub = SimpleNamespace()
    _RequestDispatcher._log_connection_budget(stub)
    line = next(text for text in capsys.readouterr().out.splitlines() if text.startswith("[gateway-connection-budget]"))
    fds = json.loads(line.split(" ", 1)[1])["fds"]
    assert fds["usage_percent"] == 75.0 and fds["alarm"] is True
