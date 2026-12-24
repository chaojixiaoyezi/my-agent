"""B7 性能与锁边界回归测试：历史账本无锁只读快路径、写锁释放于 transcript 落盘前、及恢复发现页零冗余写。"""
from __future__ import annotations

import os
import sqlite3
import stat
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.gateway_parts import (
    history_ledger as history_ledger_module,
)
from agent_py_agent.agent.gateway_parts import (
    recovery_pending_index as pending_module,
)
from agent_py_agent.agent.gateway_parts import (
    request_context,
    request_history,
)
from agent_py_agent.agent.gateway_parts.history_ledger import GatewayHistoryLedger
from agent_py_agent.agent.gateway_parts.recovery_pending_index import (
    RecoveryPendingIndex,
    projection_file_stamp,
)
from agent_py_agent.agent.io.sqlite_pool import discard_budgeted_writer
from agent_py_agent.agent.runtime_db import recovery_guard


def _retire_parked(path: Path) -> None:
    recovery_guard.retire_parked_runtime_connections(path)


def test_caught_up_append_and_queue_repair_succeed_while_ledger_write_lock_held(tmp_path, monkeypatch):
    store = ConversationStore(tmp_path / "conversations")
    thread = store.threads.create()
    agent = SimpleNamespace(conversation_store=store)
    monkeypatch.setattr(request_history, "index_conversation_message", lambda *args: None)

    store.messages.append({
        "thread_id": thread.thread_id,
        "role": "user",
        "content": "seed",
        "metadata": {"gateway_request_id": "req-seed"},
    })
    ledger = GatewayHistoryLedger(store)
    with ledger.connection() as conn:
        assert ledger.catch_up(conn, thread.thread_id)

    revision = store.messages.history_revision(thread.thread_id)
    verified, cause = request_context._verified_history_progress(store, thread.thread_id, revision=revision)
    assert verified is not None and not cause and verified["index_ready"] is True

    conversation = request_context.GatewayConversationContext(
        thread_id=thread.thread_id,
        history_revision=revision,
        history_repair_progress=verified,
    )

    with closing(sqlite3.connect(ledger.path, timeout=0.05)) as holder:
        holder.execute("BEGIN IMMEDIATE")
        try:
            # 1. 已追平线程的首次用户追加走只读快路径 + 锁外 transcript 落盘，< 0.5s 完成且无 database is locked。
            t0 = time.monotonic()
            ok = request_history.append_gateway_conversation_message(
                agent,
                {},
                conversation,
                request_id="req-fast-ro",
                role="user",
                content="hello while write lock held",
                defer_index_pending=True,
            )
            elapsed_append = time.monotonic() - t0
            assert ok is True
            assert elapsed_append < 0.5

            # 2. _queue_gateway_conversation_repair 不再取 .gateway-history.sqlite3 写锁。
            t1 = time.monotonic()
            request_history._queue_gateway_conversation_repair(
                agent,
                {},
                conversation,
                request_id="req-repair-fast",
                role="assistant",
                content="deferred reply",
            )
            elapsed_repair = time.monotonic() - t1
            assert elapsed_repair < 0.5
        finally:
            holder.rollback()
            _retire_parked(ledger.path)

    rows = store.messages.recent(thread.thread_id, limit=10)
    assert [row.content for row in rows] == ["seed", "hello while write lock held"]
    repair_files = list((store.storage.root / "message_repairs").glob("*.json"))
    assert len(repair_files) == 1


def test_concurrent_appends_on_8_threads_release_ledger_lock_before_message_append(tmp_path, monkeypatch):
    store = ConversationStore(tmp_path / "conversations")
    threads = [store.threads.create().thread_id for _ in range(8)]
    agent = SimpleNamespace(conversation_store=store)
    monkeypatch.setattr(request_history, "index_conversation_message", lambda *args: None)

    # 先让线程 0 处于未建覆盖状态（触发 ledger.connection() 写事务路径），验证其在 store.messages.append 之前已释放写锁。
    paused_thread_a = threading.Event()
    release_thread_a = threading.Event()
    thread_b_ledger_write_done = threading.Event()
    original_append = store.messages.append

    def gated_append(payload, **kwargs):
        if payload.get("thread_id") == threads[0] and not paused_thread_a.is_set():
            paused_thread_a.set()
            assert release_thread_a.wait(timeout=10), "thread B should complete ledger write while thread A is in append"
        return original_append(payload, **kwargs)

    monkeypatch.setattr(store.messages, "append", gated_append)

    def run_thread_a():
        return request_history.append_gateway_conversation_message(
            agent,
            {},
            SimpleNamespace(thread_id=threads[0]),
            request_id="req-a",
            role="assistant",
            content="msg-a",
        )

    def run_thread_b():
        assert paused_thread_a.wait(timeout=5)
        ledger = GatewayHistoryLedger(store)
        with ledger.connection() as conn:
            assert ledger.catch_up(conn, threads[1])
        thread_b_ledger_write_done.set()
        release_thread_a.set()

    with ThreadPoolExecutor(max_workers=2) as pool:
        fa = pool.submit(run_thread_a)
        fb = pool.submit(run_thread_b)
        assert fa.result(timeout=10) is True
        fb.result(timeout=10)
    assert thread_b_ledger_write_done.is_set()

    # 8 个不同线程并发追加各自的消息，全部成功且无丢失或串扰。
    monkeypatch.setattr(store.messages, "append", original_append)
    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = [
            pool.submit(
                request_history.append_gateway_conversation_message,
                agent,
                {},
                SimpleNamespace(thread_id=tid),
                request_id=f"req-batch-{idx}",
                role="assistant",
                content=f"content-{idx}",
            )
            for idx, tid in enumerate(threads)
        ]
        assert all(f.result(timeout=10) for f in futures)

    for idx, tid in enumerate(threads):
        contents = [m.content for m in store.messages.recent(tid, limit=10)]
        assert f"content-{idx}" in contents


def test_repair_gateway_conversation_messages_releases_ledger_lock_before_append(tmp_path, monkeypatch):
    store = ConversationStore(tmp_path / "conversations")
    thread_a = store.threads.create().thread_id
    thread_b = store.threads.create().thread_id
    agent = SimpleNamespace(conversation_store=store)
    monkeypatch.setattr(request_history, "index_conversation_message", lambda *args: None)

    request_history._queue_gateway_conversation_repair(
        agent, {}, SimpleNamespace(thread_id=thread_a),
        request_id="req-rep-a", role="assistant", content="repaired-a",
    )

    entered_append = threading.Event()
    release_append = threading.Event()
    original_append = store.messages.append

    def gated_append(payload, **kwargs):
        if payload.get("thread_id") == thread_a and not entered_append.is_set():
            entered_append.set()
            assert release_append.wait(timeout=10)
        return original_append(payload, **kwargs)

    monkeypatch.setattr(store.messages, "append", gated_append)

    def run_repair():
        errors: list[dict] = []
        request_history.repair_gateway_conversation_messages(store, thread_a, errors)
        return errors

    with ThreadPoolExecutor(max_workers=2) as pool:
        fut = pool.submit(run_repair)
        assert entered_append.wait(timeout=5)
        try:
            ledger = GatewayHistoryLedger(store)
            with ledger.connection() as conn:
                assert ledger.catch_up(conn, thread_b)
        finally:
            release_append.set()
        errors = fut.result(timeout=10)
    assert errors == []
    assert [m.content for m in store.messages.recent(thread_a, limit=10)] == ["repaired-a"]


def test_recovery_pending_index_600_receipts_skips_midpass_writes_and_discovers_new_file(tmp_path, monkeypatch):
    from agent_py_agent.agent.user_space import kept_files

    with kept_files.writable_process_scope(False):
        directory = tmp_path / "input_receipts"
        directory.mkdir(parents=True)
        index = RecoveryPendingIndex(tmp_path)
        for idx in range(600):
            req_id = f"gwreq-b7-{idx:04d}"
            path = directory / f"{req_id}.json"
            path.write_text('{"id":"%s"}' % req_id, encoding="utf-8")
            version = index.begin("receipt", req_id)
            assert index.acknowledge("receipt", req_id, version, projection_file_stamp(path))

        def restart_discovery():
            # 只卸掉该临时库的目录证明，模拟进程重启；保留磁盘游标和目录身份。
            key = (pending_module._regular_identity(index.path), "receipt")
            with pending_module._INPROC_SCAN_CURSORS_LOCK:
                assert pending_module._DISCOVERY_CONFIRMED.pop(key)

        # R5-D：同一进程确认过目录后，单纯的 mtime 变化不触发全扫；冷启动必须重扫。
        for _ in range(15):
            index.refresh("receipt", directory)
            if index.settled("receipt", directory):
                break
        assert index.settled("receipt", directory)

        marker = directory / ".mtime-bump"
        marker.write_text("x", encoding="utf-8")
        marker.unlink()
        assert index.settled("receipt", directory)
        restart_discovery()
        assert not index.settled("receipt", directory)

        # 退役写连接让重扫从冷 WAL 开始，直接覆盖 immutable 只读准入。
        discard_budgeted_writer(index.path)
        assert not index.path.with_name(f"{index.path.name}-wal").exists()
        assert not index.path.with_name(f"{index.path.name}-shm").exists()

        write_calls: list[bool] = []
        original_connect = pending_module.private_projection_connection

        @contextmanager
        def spy_connect(path, *, blocking=True, deadline=None, read_only=False, existing_parent=False):
            if not read_only:
                write_calls.append(True)
            with original_connect(
                path, blocking=blocking, deadline=deadline, read_only=read_only, existing_parent=existing_parent
            ) as db:
                yield db

        monkeypatch.setattr(pending_module, "private_projection_connection", spy_connect)

        # 中间切片 0 次写事务，仅在收到目录 EOF 时写 1 次。
        for step in range(20):
            index.refresh("receipt", directory)
            if index.settled("receipt", directory):
                break
            assert write_calls == [], f"mid-pass step {step} should not open SQLite write transaction"
        assert index.settled("receipt", directory)
        assert len(write_calls) == 1

        # 新增未索引文件后，即使在多页扫描中也能立即发现并写入 pending=1。
        write_calls.clear()
        added = directory / "gwreq-b7-new-0001.json"
        added.write_text('{"id":"gwreq-b7-new-0001"}', encoding="utf-8")
        restart_discovery()
        assert not index.settled("receipt", directory)
        discovered = False
        for _ in range(15):
            index.refresh("receipt", directory)
            if any(key == "gwreq-b7-new-0001" for key, _ver in index.page("receipt")):
                discovered = True
                break
        assert discovered is True
        assert len(write_calls) >= 1


def test_history_ledger_read_connection_handles_transient_wal_nlink_zero(tmp_path, monkeypatch):
    store = ConversationStore(tmp_path / "conversations")
    thread = store.threads.create()
    store.messages.append({
        "thread_id": thread.thread_id,
        "role": "user",
        "content": "hello",
        "metadata": {"gateway_request_id": "req-wal"},
    })
    ledger = GatewayHistoryLedger(store)
    with ledger.connection() as conn:
        assert ledger.catch_up(conn, thread.thread_id)
    _retire_parked(ledger.path)

    wal_path = Path(str(ledger.path.absolute()) + "-wal")
    shm_path = Path(str(ledger.path.absolute()) + "-shm")
    orig_lstat = Path.lstat
    transient_calls = {"wal": 0, "shm": 0}

    def fake_lstat(self: Path):
        if self == wal_path and transient_calls["wal"] == 0:
            transient_calls["wal"] += 1
            return os.stat_result((stat.S_IFREG | 0o600, 1, 1, 0, 0, 0, 0, 0, 0, 0))
        if self == shm_path and transient_calls["shm"] == 0:
            transient_calls["shm"] += 1
            return os.stat_result((stat.S_IFREG | 0o600, 2, 1, 0, 0, 0, 0, 0, 0, 0))
        return orig_lstat(self)

    monkeypatch.setattr(Path, "lstat", fake_lstat)
    with ledger.read_connection() as conn:
        assert conn is not None
        assert ledger.matches(
            conn, thread.thread_id, role="user", request_id="req-wal",
            channel_message_id="", assistant_part_id="",
        )
    assert transient_calls == {"wal": 1, "shm": 1}


def test_history_ledger_connection_retries_transient_busy_only_when_blocking(tmp_path, monkeypatch):
    store = ConversationStore(tmp_path / "conversations")
    ledger = GatewayHistoryLedger(store)
    with ledger.connection():
        pass

    attempts = {"count": 0}
    orig_scoped = history_ledger_module.scoped_connection

    @contextmanager
    def flaky_scoped(*args, **kwargs):
        with orig_scoped(*args, **kwargs) as conn:
            attempts["count"] += 1
            if attempts["count"] <= 2:
                err = sqlite3.OperationalError("database is locked")
                err.sqlite_errorcode = sqlite3.SQLITE_BUSY
                raise err
            yield conn

    monkeypatch.setattr(history_ledger_module, "scoped_connection", flaky_scoped)
    with ledger.connection(blocking=True, sqlite_timeout=1.0) as conn:
        assert conn is not None
    assert attempts["count"] == 3

    # blocking=False 绝不重试，立即上抛。
    attempts["count"] = 0
    with pytest.raises(sqlite3.OperationalError, match="database is locked"):
        with ledger.connection(blocking=False, sqlite_timeout=1.0):
            pass
    assert attempts["count"] == 1

    # 结构/损坏错误绝不重试，立即上抛。
    corrupt_attempts = {"count": 0}

    @contextmanager
    def corrupt_scoped(*args, **kwargs):
        corrupt_attempts["count"] += 1
        err = sqlite3.DatabaseError("database disk image is malformed")
        err.sqlite_errorcode = sqlite3.SQLITE_CORRUPT
        raise err
        yield  # pragma: no cover

    monkeypatch.setattr(history_ledger_module, "scoped_connection", corrupt_scoped)
    with pytest.raises(sqlite3.DatabaseError, match="malformed"):
        with ledger.connection(blocking=True, sqlite_timeout=1.0):
            pass
    assert corrupt_attempts["count"] == 1
