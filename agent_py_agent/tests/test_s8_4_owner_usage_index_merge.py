"""所有者用量投影的并行写入、复建和旧库退役行为验证。"""

from __future__ import annotations

import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from contextvars import Context
from statistics import median, quantiles

import pytest

from agent_py_agent.agent.conversation import (
    ConversationStore,
    owner_usage_index,
    store_usage,
    usage_index,
)
from agent_py_agent.agent.io.sqlite_connection import SQLITE_JOURNAL_SIZE_LIMIT_BYTES
from agent_py_agent.agent.io.sqlite_probe import sqlite_connections_locked_out
from agent_py_agent.agent.runtime_db.recovery_guard import runtime_db_generation_guard
from agent_py_agent.agent.runtime_errors import DataCorruptionError
from agent_py_agent.tests.test_s2_9_usage_index_connection_lifetime import _request


# 函数用途: 生成一组显式互不相同的会话和对应原账目录。
def _store(root, count):
    store = ConversationStore(root)
    threads = [store.threads.create(canonical_user_id=f"user-{number}").thread_id for number in range(count)]
    return store.model_usage, threads


# LLM: 所有线程故意复用事件 ID，确保作用域来自复合主键；记录 BEGIN 等待到 COMMIT 的实测时间。
# 函数用途: 验证并行追加、数字汇总、只读时间窗口、事务边界和单库布局。
def test_one_database_scopes_parallel_writes_and_windows(tmp_path, monkeypatch, capsys):
    usage, thread_ids = _store(tmp_path / "owner", 10)
    local = threading.local()
    original = usage_index.usage_write_transaction

    # 函数用途: 记录线程局部事务时间，确保测试本身不串行化生产写者。
    @contextmanager
    def measured(conn):
        started = time.perf_counter_ns()
        with original(conn):
            local.writing = True
            try:
                yield
            finally:
                local.writing = False
        if (samples := getattr(local, "samples", None)) is not None:
            samples.append((time.perf_counter_ns() - started) / 1_000_000)

    # 函数用途: 给真实文件操作增加测试断言，确认文件操作位于 SQLite 写事务外。
    def outside_transaction(operation):
        # 函数用途: 核对当前线程写事务状态后调用原操作。
        def checked(*args, **kwargs):
            assert not getattr(local, "writing", False)
            return operation(*args, **kwargs)
        return checked

    monkeypatch.setattr(usage_index, "usage_write_transaction", measured)
    monkeypatch.setattr(usage_index, "_reader", outside_transaction(usage_index._reader))
    monkeypatch.setattr(usage_index, "_identity", outside_transaction(usage_index._identity))
    monkeypatch.setattr(store_usage, "append_private_jsonl_records_unlocked",
                        outside_transaction(store_usage.append_private_jsonl_records_unlocked))
    start = threading.Barrier(len(thread_ids))

    # 函数用途: 同时向所有者库提交一个线程的真实原账并核对结果。
    def write(number, thread_id):
        local.samples = []
        start.wait(timeout=10)
        events = [usage.append_once(_request(thread_id, ordinal)) for ordinal in range(number + 1)]
        assert usage.summary(thread_id)["event_count"] == len(events)
        report, errors = usage.events_window_report(thread_id, since=0, until=100)
        assert not errors and list(report) == events
        return local.samples

    try:
        with ThreadPoolExecutor(max_workers=len(thread_ids)) as pool:
            futures = [Context().run(pool.submit, write, number, thread_id)
                       for number, thread_id in enumerate(thread_ids)]
            samples = [sample for future in futures for sample in future.result(timeout=30)]
    finally:
        assert usage.wait_window_sources(10)
    with capsys.disabled():
        p99 = quantiles(samples, n=100, method="inclusive")[98]
        print(f" W7 write transactions n={len(samples)} p50={median(samples):.3f} ms p99={p99:.3f} ms")
    assert len(samples) >= sum(range(1, len(thread_ids) + 1))
    db = owner_usage_index.owner_usage_db_path(usage._directory)
    assert sorted(usage._directory.glob("*.sqlite3")) == [db]
    with usage._index(thread_ids[0])._connection() as conn:
        assert conn.execute("PRAGMA auto_vacuum").fetchone()[0] == 2
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert conn.execute("PRAGMA synchronous").fetchone()[0] == 2
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
        assert conn.execute("PRAGMA journal_size_limit").fetchone()[0] == SQLITE_JOURNAL_SIZE_LIMIT_BYTES
        assert conn.execute("PRAGMA cache_size").fetchone()[0] == -2048
        counts = dict(conn.execute("SELECT thread_id,count(*) FROM events GROUP BY thread_id"))
    assert counts == {thread_id: number + 1 for number, thread_id in enumerate(thread_ids)}


# LLM: 最后一条连接关闭时的 checkpoint 与随后的 WAL 索引恢复会短暂独占库（CI 上并行写读时窗口读报 database is locked）。
#   这里用另一条独占锁模式连接确定地复现这段独占期：开读那一刻锁仍被持有，持有者稍后释放。
# 函数用途: 验证时间窗口读等到短暂独占的持有者释放后返回完整事件，不把瞬时锁冲突当成读失败。
def test_window_read_waits_out_a_transient_exclusive_holder(tmp_path):
    usage, [thread_id] = _store(tmp_path / "owner", 1)
    events = [usage.append_once(_request(thread_id, ordinal)) for ordinal in range(3)]
    assert usage.wait_window_sources(10)
    db = owner_usage_index.owner_usage_db_path(usage._directory)
    holder = sqlite3.connect(db, isolation_level=None, check_same_thread=False)
    release = threading.Timer(0.5, holder.close)
    try:
        holder.execute("PRAGMA locking_mode=EXCLUSIVE")
        holder.execute("BEGIN EXCLUSIVE")
        with closing(sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True, timeout=0)) as probe:
            with pytest.raises(sqlite3.OperationalError, match="database is locked"):
                probe.execute("SELECT count(*) FROM sqlite_master").fetchone()
        release.start()
        report, errors = usage.events_window_report(thread_id, since=0, until=100)
        assert not errors and list(report) == events
    finally:
        release.cancel()
        if release.ident is not None:
            release.join()
        holder.close()


# 函数用途: 验证重复回放、冲突拒绝、失库复建及跨所有者物理隔离。
def test_duplicate_and_projection_rebuild_preserve_billing(tmp_path):
    left, [left_id] = _store(tmp_path / "left", 1)
    right, [right_id] = _store(tmp_path / "right", 1)
    try:
        event = left.append_once(_request(left_id, 1))
        assert left.append_once(_request(left_id, 1)) == event
        conflict = {**_request(left_id, 2), "event_id": event.event_id, "request_id": "changed"}
        with pytest.raises(DataCorruptionError, match="reused with different input"):
            left.append_once(conflict)
        right.append_once(_request(right_id, 1))
        before = left.summary(left_id)
        assert before["event_count"] == 1
        first, second = left._index(left_id).path, right._index(right_id).path
        assert first != second and first.is_file() and second.is_file()
        assert left.wait_window_sources(10) and right.wait_window_sources(10)
        with runtime_db_generation_guard(first, exclusive=True, create_intent=False), sqlite_connections_locked_out(first):
            first.unlink()
        assert left.summary(left_id) == before
        assert left.events_report(left_id) == ([event], [])
        assert right.summary(right_id)["event_count"] == 1
    finally:
        assert left.wait_window_sources(10) and right.wait_window_sources(10)


# LLM: 模拟曾经发布的 SQLite 旧格式，源事件仍通过真实追加入口产生。
# 函数用途: 构造与规范原账匹配的旧用量投影。
def _make_legacy(usage, thread_id):
    usage.append_once(_request(thread_id, 1))
    index = usage._index(thread_id)
    with index._connection() as new, closing(sqlite3.connect(index.legacy_path)) as old:
        old.execute("CREATE TABLE events(id TEXT PRIMARY KEY,digest TEXT)")
        old.execute("CREATE TABLE totals(scope TEXT PRIMARY KEY,calls TEXT,count INTEGER,known INTEGER)")
        old.executemany("INSERT INTO events VALUES (?,?)", new.execute(
            "SELECT id,digest FROM events WHERE thread_id=?", (thread_id,)))
        old.executemany("INSERT INTO totals VALUES (?,?,?,?)", new.execute(
            "SELECT scope,calls,count,known FROM totals WHERE thread_id=?", (thread_id,)))
        old.commit()
    return index


# 函数用途: 使用公开维护入口验证合法保留、争议、未结算和带游标的显式退役。
def test_explicit_legacy_retirement_respects_protection(tmp_path):
    usage, (eligible, disputed, unsettled) = _store(tmp_path / "owner", 3)
    try:
        indexes = [_make_legacy(usage, thread_id) for thread_id in (eligible, disputed, unsettled)]
        before = {index.legacy_path: index.legacy_path.read_bytes() for index in indexes}
        held = usage.migrate_legacy_usage_dbs(legal_hold=True)
        assert held["reason"] == "legal_hold" and held["results"] == []
        assert {path: path.read_bytes() for path in before} == before
        cursor, results = None, {}
        for _ in range(100):
            page = usage.migrate_legacy_usage_dbs(max_dbs=2, cursor=cursor, disputed_thread_ids={disputed},
                                                  unsettled_checker=lambda thread_id: thread_id == unsettled)
            assert len(page["results"]) <= 2
            for item in page["results"]:
                results.setdefault(item["thread_id"], item)
            if page["complete"]:
                break
            cursor = page["cursor"]
        else:
            pytest.fail("legacy usage directory did not finish")
        assert results[eligible]["status"] == "retired"
        assert results[disputed]["reason"] == "disputed" and results[unsettled]["reason"] == "unsettled"
        assert not indexes[0].legacy_path.exists()
        for index in indexes[1:]:
            assert index.legacy_path.read_bytes() == before[index.legacy_path]
        assert all(usage.summary(thread_id)["event_count"] == 1 for thread_id in (eligible, disputed, unsettled))
    finally:
        assert usage.wait_window_sources(10)


# 函数用途: 按旧库路径调用真实退役状态机，便于插入单故障。
def _retire(index):
    return owner_usage_index.migrate_and_retire_legacy_thread_usage_db(index.source, index.thread_id, index)


# 函数用途: 证明覆盖冲突或仍持有 SQLite 连接时不移除旧库。
@pytest.mark.parametrize("fault", ["conflict", "active_handle"])
def test_unsafe_legacy_projection_stays_in_place(tmp_path, fault):
    usage, [thread_id] = _store(tmp_path / "owner", 1)
    try:
        index = _make_legacy(usage, thread_id)
        if fault == "conflict":
            with closing(sqlite3.connect(index.legacy_path)) as conn:
                conn.execute("UPDATE events SET digest='different at the same row count'")
                conn.commit()
            assert _retire(index)["status"] == "disputed"
        else:
            with closing(sqlite3.connect(index.legacy_path)) as conn:
                conn.execute("BEGIN")
                assert conn.execute("SELECT count(*) FROM events").fetchone() == (1,)
                assert _retire(index)["status"] == "deferred"
                assert conn.execute("SELECT count(*) FROM events").fetchone() == (1,)
        assert index.legacy_path.is_file()
    finally:
        assert usage.wait_window_sources(10)


# 函数用途: 注入主库移除后丢失确认，证明重入使用已验证身份并补齐回执。
def test_legacy_retirement_resumes_after_main_unlink(tmp_path, monkeypatch):
    usage, [thread_id] = _store(tmp_path / "owner", 1)
    record = owner_usage_index._record_retirement

    # 函数用途: 模拟移除主文件后持久确认写入失败。
    def lose_final_receipt(conn, thread_id, legacy, status, *args):
        if status == "retired":
            raise OSError("injected loss after unlink")
        return record(conn, thread_id, legacy, status, *args)

    # 函数用途: 禁止重入时根据已经移除的旧文件重新授权。
    def cannot_reverify(*_args):
        pytest.fail("retirement tried to reassess an already verified phase")

    try:
        index = _make_legacy(usage, thread_id)
        with monkeypatch.context() as patch:
            patch.setattr(owner_usage_index, "_record_retirement", lose_final_receipt)
            assert _retire(index)["reason"] == "retirement_pending"
        assert not index.legacy_path.exists()
        monkeypatch.setattr(owner_usage_index, "_canonical_event_count", cannot_reverify)
        assert _retire(index) == {"status": "retired", "event_count": 1}
        assert _retire(index) == {"status": "already_retired"}
    finally:
        assert usage.wait_window_sources(10)


# LLM: 通过实际保留计划搬移原账和旧库，再让 Curator 的实际恢复计划归还；共用库从未搬移。
# 函数用途: 验证线程退役只丢弃属主库中的单线程投影，恢复后从规范账本重建。
def test_retention_restore_uses_canonical_ledger_without_moving_owner_db(tmp_path):
    import json
    from dataclasses import replace

    from agent_py_agent.agent.memory_store.retention_apply import execute_retention_plan
    from agent_py_agent.tests.test_b4_gpt_retention_curator_dependency import _execute_restore
    from agent_py_agent.tests.test_mem_wave1_s4_bounded_reads_retention import (
        _NOW,
        _ROWS,
        _old_thread,
        _plan_all,
        _retention_owner,
        _write_curator_state,
    )

    home, service = _retention_owner(tmp_path, profile="")
    service.config.retention_scan_slice_ms = 5000
    thread, rows = _old_thread(home, _ROWS)
    store = ConversationStore(home.owner_home_dir / "conversations")
    usage = store.model_usage
    survivor = store.threads.create(canonical_user_id="survivor").thread_id
    try:
        index = _make_legacy(usage, thread.thread_id)
        usage.append_once(_request(survivor, 1))
        assert usage.wait_window_sources(10)
        _write_curator_state(home, {thread.thread_id: rows[-1].message_id})
        original = index.source.read_bytes(), index.legacy_path.read_bytes()
        plan, [action], _ = _plan_all(service)
        assert index.path not in action.related_paths
        result = execute_retention_plan(home=home, candidates=service.candidates, now=_NOW, config=service.config,
                                        plan=replace(plan, actions=(action,)))
        assert [item.status for item in result.actions] == ["trashed"]
        assert index.path.exists() and not index.source.exists()
        with index._connection() as conn:
            assert conn.execute("SELECT DISTINCT thread_id FROM events").fetchall()[0][0] == survivor
            assert conn.execute("SELECT count(*) FROM events").fetchone()[0] == 1

        service.config.memory_curator_model_profile = "aux-profile"
        home.owner_audit_dir.mkdir(parents=True, exist_ok=True)
        (home.owner_audit_dir / "late.jsonl").write_text(json.dumps({
            "event_id": "late", "thread_id": thread.thread_id, "created_at": _NOW.isoformat(),
        }) + "\n", encoding="utf-8")
        plan, _, _ = _plan_all(service)
        result = _execute_restore(home, service, plan, action)
        assert [item.status for item in result.actions] == ["restored"], result.errors
        assert (index.source.read_bytes(), index.legacy_path.read_bytes()) == original
        assert usage.summary(thread.thread_id)["event_count"] == 1
        assert usage.summary(survivor)["event_count"] == 1
    finally:
        assert usage.wait_window_sources(10)


# 函数用途: 单线程退役入口自身也遵守法律保全：不碰旧库，也不写退役回执。
def test_per_thread_retirement_honors_legal_hold(tmp_path):
    usage, [thread_id] = _store(tmp_path / "owner", 1)
    try:
        index = _make_legacy(usage, thread_id)
        before = index.legacy_path.read_bytes()
        result = owner_usage_index.migrate_and_retire_legacy_thread_usage_db(
            index.source, index.thread_id, index, legal_hold=True)
        assert result == {"status": "skipped", "reason": "legal_hold"}
        assert index.legacy_path.read_bytes() == before
        with index._connection() as conn:
            assert conn.execute("SELECT count(*) FROM legacy_retirements").fetchone()[0] == 0
    finally:
        assert usage.wait_window_sources(10)


# 函数用途: 旧库少一条事件而累计数字仍相同时，条数核对必须判争议并保留旧库。
def test_legacy_missing_an_event_row_is_disputed(tmp_path):
    usage, [thread_id] = _store(tmp_path / "owner", 1)
    try:
        index = _make_legacy(usage, thread_id)
        with closing(sqlite3.connect(index.legacy_path)) as conn:
            conn.execute("DELETE FROM events")
            conn.commit()
        before = index.legacy_path.read_bytes()
        assert _retire(index)["status"] == "disputed"
        assert index.legacy_path.read_bytes() == before
    finally:
        assert usage.wait_window_sources(10)


# 函数用途: 退役意图落盘后旧库被换成另一份文件时，续跑判争议并保留这份未核验的文件。
def test_resumed_retirement_refuses_a_replaced_legacy_db(tmp_path, monkeypatch):
    usage, [thread_id] = _store(tmp_path / "owner", 1)
    record = owner_usage_index._record_retirement

    # 函数用途: 记下 retiring 阶段后，模拟进程在摘除旧库之前中断。
    def stop_after_retiring(conn, thread_id, legacy, status, *args):
        result = record(conn, thread_id, legacy, status, *args)
        if status == "retiring":
            raise OSError("injected stop before unlink")
        return result

    try:
        index = _make_legacy(usage, thread_id)
        with monkeypatch.context() as patch:
            patch.setattr(owner_usage_index, "_record_retirement", stop_after_retiring)
            assert _retire(index)["reason"] == "retirement_pending"
        legacy = index.legacy_path
        replacement = legacy.with_name(legacy.name + ".replacement")
        with closing(sqlite3.connect(replacement)) as conn:
            conn.execute("CREATE TABLE events(id TEXT PRIMARY KEY,digest TEXT)")
            conn.commit()
        replacement.replace(legacy)
        expected = legacy.read_bytes()
        assert _retire(index) == {"status": "disputed", "reason": "legacy_identity_changed",
                                  "side_effects": "not_started"}
        assert legacy.read_bytes() == expected
    finally:
        assert usage.wait_window_sources(10)


# 函数用途: 属主投影自己标记覆盖不完整时，即使事件与数字都对得上也不退役旧库。
def test_partial_owner_coverage_marker_blocks_legacy_retirement(tmp_path):
    usage, [thread_id] = _store(tmp_path / "owner", 1)
    try:
        index = _make_legacy(usage, thread_id)
        with index._connection() as conn:
            with owner_usage_index.usage_write_transaction(conn):
                index._put(conn, "coverage", "partial")
        before = index.legacy_path.read_bytes()
        assert _retire(index) == {"status": "deferred", "reason": "coverage_incomplete"}
        assert index.legacy_path.read_bytes() == before
    finally:
        assert usage.wait_window_sources(10)
