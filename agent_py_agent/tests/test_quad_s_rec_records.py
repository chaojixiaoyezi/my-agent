"""S-REC 回归测试：Q-06 派生记录删除与 upsert 并发互斥、Q-12 TTL 擦删迁移遗留旧平铺正文。"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
from contextlib import closing
from pathlib import Path

import pytest

from agent_py_agent.agent.common import json_io
from agent_py_agent.agent.common.global_write_commit import global_write_commit_scope
from agent_py_agent.agent.local_storage import LocalStore, records
from agent_py_agent.agent.local_storage.models import PREVIEW_CHARS

NOW = 2_000_000_000.0
CUTOFF = NOW - 30 * 86400
LONG_BODY_CHARS = PREVIEW_CHARS + 4096


# LLM: 只提供线程安全同步门，不替代真实 SQLite、文件锁或业务算法。
# 类用途: 为多线程协调器回归提供串行化的全局写作用域。
class _ThreadSafeDoor:
    # LLM: 仅初始化互斥锁与计数器，不持连接或路径状态。
    # 函数用途: 初始化协调器测试门。
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.calls = 0

    # LLM: 在门内串行执行每个协调器末叶，保持单次提交互斥语义。
    # 函数用途: 以线程安全方式承接 global_write_commit_scope 回调。
    def __call__(self, operation):
        with self._lock:
            self.calls += 1
            return operation()


# LLM: 按生产 API 写完记录后再以 SQL 回写旧平铺布局，不伪造 schema 或绕过表约束。
# 函数用途: 构造一条迁移前仍在旧版平铺路径上的派生记录。
def _seed_legacy_derived_record(
    tmp_path: Path,
    record_id: str,
    *,
    legacy_body: str = "legacy secret plaintext payload",
    coordinator: bool = False,
    door: _ThreadSafeDoor | None = None,
):
    db_path = tmp_path / "index.db"
    seed_store = LocalStore(db_path, enable_fts=True)
    created = seed_store.upsert_record(
        source_type="subagent_run",
        source_id=f"src-{record_id}",
        title="legacy",
        content=legacy_body,
        metadata={"status": "done"},
        record_id=record_id,
    )
    bucketed = seed_store.root / created.content_path
    flat = seed_store.files_dir / f"{record_id}.txt"
    bucketed.rename(flat)
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute(
            "UPDATE records SET content_path = ? WHERE id = ?",
            (flat.relative_to(seed_store.root).as_posix(), record_id),
        )
    if coordinator:
        assert door is not None
        with global_write_commit_scope(door):
            store = LocalStore(db_path, enable_fts=True, coordinator_io=True)
    else:
        store = LocalStore(db_path, enable_fts=True)
    return store, flat, bucketed


# LLM: 只改确定时间戳以便 TTL 立即命中，不改动正文、哈希或锁路径。
# 函数用途: 将指定记录或整表记录老化到截止时间之前。
def _age_records(db_path: Path, stamp: float = CUTOFF - 100.0) -> None:
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute("UPDATE records SET created_at = ?, updated_at = ?", (stamp, stamp))


# LLM: 仅用于迁移阶段向单次旧平铺 unlink 注入一次 OSError，其余路径照常执行。
# 函数用途: 通过一次注入的平铺删除错误完成迁移，留下旧平铺明文副本。
def _migrate_leaving_stale_flat(
    store: LocalStore,
    flat: Path,
    record_id: str,
    monkeypatch: pytest.MonkeyPatch,
    *,
    migrated_body: str = "migrated terminal derived body",
    door: _ThreadSafeDoor | None = None,
) -> None:
    original_unlink = store._unlink_body
    injected = False

    # LLM: 首次命中旧平铺路径抛一次 PermissionError，模拟迁移后清理中断。
    # 函数用途: 拦截并注入单次旧平铺正文 unlink 错误。
    def fail_flat_once(path: Path) -> None:
        nonlocal injected
        if not injected and path.resolve() == flat.resolve():
            injected = True
            raise PermissionError(13, "simulated flat unlink error", str(path))
        original_unlink(path)

    with monkeypatch.context() as patch:
        patch.setattr(store, "_unlink_body", fail_flat_once)
        if store.coordinator_io:
            assert door is not None
            with global_write_commit_scope(door):
                store.upsert_record(
                    source_type="subagent_run",
                    source_id=f"src-{record_id}",
                    title="migrated",
                    content=migrated_body,
                    metadata={"status": "done"},
                    record_id=record_id,
                )
        else:
            store.upsert_record(
                source_type="subagent_run",
                source_id=f"src-{record_id}",
                title="migrated",
                content=migrated_body,
                metadata={"status": "done"},
                record_id=record_id,
            )
    assert injected is True


# LLM: 仅直读测试库的待删清单与记录哈希，不修改状态。
# 函数用途: 读取 metadata 中的派生待删文件条目列表。
def _read_pending_entries(db_path: Path) -> list[dict]:
    with closing(sqlite3.connect(db_path)) as conn:
        row = conn.execute(
            "SELECT value FROM metadata WHERE key = 'derived_prune_pending_files'"
        ).fetchone()
    return json.loads(row[0]) if row else []


# LLM: 按给定模式推进 TTL 清理，覆盖全量批次与有界分拍两条真实路径。
# 函数用途: 执行一次（或分拍至收敛）派生记录 TTL 清理并返回汇总结果。
def _run_ttl(
    store: LocalStore,
    *,
    bounded: bool,
    door: _ThreadSafeDoor | None = None,
    max_ticks: int = 40,
    budget: int = 2,
) -> dict:
    # LLM: 在需要协调器作用域时按需进入 global_write_commit_scope。
    # 函数用途: 以真实模式执行单次 prune_derived_records 调用。
    def invoke(**kwargs) -> dict:
        if store.coordinator_io:
            assert door is not None
            with global_write_commit_scope(door):
                return store.prune_derived_records(**kwargs)
        return store.prune_derived_records(**kwargs)

    if not bounded:
        return invoke(before=CUTOFF, protected_refs=())
    deleted_ids: list[str] = []
    report: dict = {}
    for _ in range(max_ticks):
        report = invoke(before=CUTOFF, protected_refs=(), max_scan=budget, max_delete=budget)
        deleted_ids.extend(report["deleted_ids"])
        if not report["partial"]:
            break
    return {**report, "deleted_ids": deleted_ids}


# LLM: 用 Event 确定性暂停在 SQL 删除已提交、unlink 尚未执行的窗口，零 sleep 复现并验证 Q-06。
# 函数用途: 验证普通模式 delete_record 与同 ID 超 12,000 字符 upsert 并发后保留完整新正文与正确哈希。
def test_q06_default_delete_and_concurrent_upsert_preserves_full_long_body(tmp_path, monkeypatch):
    db_path = tmp_path / "local.db"
    deleter = LocalStore(db_path)
    upserter = LocalStore(db_path)
    record_id = "q06-default-same-id"
    deleter.upsert_record(
        source_type="memory",
        source_id="initial",
        title="old",
        content="old-body-" + ("A" * LONG_BODY_CHARS),
        record_id=record_id,
    )
    new_body = "new-body-" + ("B" * LONG_BODY_CHARS)
    expected_hash = hashlib.sha256(new_body.encode("utf-8")).hexdigest()

    lock_path = db_path.with_name(db_path.name + ".derived-records")
    before_unlink = threading.Event()
    allow_unlink = threading.Event()
    unlink_finished = threading.Event()
    upsert_entered_lock = threading.Event()
    upsert_body_written = threading.Event()
    upsert_finished = threading.Event()
    errors: list[BaseException] = []
    acquired_before_unlink: list[bool] = []
    original_unlink = deleter._unlink_body
    original_lock = records._derived_mutation_lock
    original_write_locked = upserter._write_body_locked

    # LLM: 在真实 unlink 之前停住删除线程，并核实 SQL 行此时已提交删除。
    # 函数用途: 确定性打开 SQL 删除提交后、unlink 前的交错窗口。
    def paused_unlink(path: Path) -> None:
        with closing(sqlite3.connect(db_path)) as conn:
            assert conn.execute("SELECT 1 FROM records WHERE id = ?", (record_id,)).fetchone() is None
        before_unlink.set()
        assert allow_unlink.wait(5), "timed out waiting to release delete unlink"
        original_unlink(path)
        unlink_finished.set()

    # LLM: 仅观测 upserter 取派生锁时点，不改变锁本身语义。
    # 函数用途: 记录并发 upsert 进入取锁和真正获锁与 unlink 完成的相对顺序。
    def observed_lock(store: LocalStore):
        if store is upserter:
            upsert_entered_lock.set()
        cm = original_lock(store)

        class _Observed:
            def __enter__(self):
                value = cm.__enter__()
                if store is upserter:
                    acquired_before_unlink.append(not unlink_finished.is_set())
                return value

            def __exit__(self, exc_type, exc, tb):
                return cm.__exit__(exc_type, exc, tb)

        return _Observed()

    # LLM: 仅标记 upserter 开始写新正文，不修改写入内容。
    # 函数用途: 确认删除持锁期间 upsert 无法抢先写正文。
    def observed_write(path: Path, body: str) -> None:
        upsert_body_written.set()
        original_write_locked(path, body)

    monkeypatch.setattr(deleter, "_unlink_body", paused_unlink)
    monkeypatch.setattr(records, "_derived_mutation_lock", observed_lock)
    monkeypatch.setattr(upserter, "_write_body_locked", observed_write)

    # LLM: 在独立线程运行真实 delete_record。
    # 函数用途: 执行删除分支并捕获异常。
    def run_delete() -> None:
        try:
            assert deleter.delete_record(record_id) is True
        except BaseException as exc:
            errors.append(exc)

    # LLM: 在独立线程运行真实 upsert_record。
    # 函数用途: 执行同 ID 重建分支并捕获异常。
    def run_upsert() -> None:
        try:
            result = upserter.upsert_record(
                source_type="memory",
                source_id="recreated",
                title="recreated",
                content=new_body,
                record_id=record_id,
            )
            assert len(result.content) == len(new_body)
        except BaseException as exc:
            errors.append(exc)
        finally:
            upsert_finished.set()

    delete_thread = threading.Thread(target=run_delete)
    upsert_thread = threading.Thread(target=run_upsert)
    delete_thread.start()
    try:
        assert before_unlink.wait(5), "delete did not reach pre-unlink hook"
        lock_held = json_io.path_thread_lock(lock_path).locked()
        upsert_thread.start()
        assert upsert_entered_lock.wait(5), "upsert did not enter lock path"
        if not lock_held:
            # 基线未持锁：让 upsert 在 unlink 前完整提交，再放行 unlink 确定性复现截断。
            assert upsert_finished.wait(5)
            allow_unlink.set()
        else:
            with pytest.raises(BlockingIOError):
                with json_io.locked_json_path(lock_path, blocking=False):
                    pass
            assert not upsert_body_written.is_set()
            allow_unlink.set()
        delete_thread.join(5)
        upsert_thread.join(5)
    finally:
        allow_unlink.set()
        delete_thread.join(5)
        upsert_thread.join(5)

    assert not errors, errors
    final = LocalStore(db_path).get_record(record_id)
    assert final is not None
    assert len(final.content) == len(new_body) > PREVIEW_CHARS
    assert final.content == new_body
    assert acquired_before_unlink == [False]
    with closing(sqlite3.connect(db_path)) as conn:
        row = conn.execute("SELECT content_hash FROM records WHERE id = ?", (record_id,)).fetchone()
    assert row is not None and row[0] == expected_hash


# LLM: 用 Event 确定性暂停在协调器删除 SQL 提交后、unlink 前，覆盖 C+C 非阻塞拒绝重试及 C+默认阻塞串行两种交错。
# 函数用途: 验证协调器模式 delete_record / _delete_record_coordinator 全程持派生锁并保留完整新正文与哈希。
@pytest.mark.parametrize("via_internal", [False, True], ids=["public-delete", "direct-coordinator"])
@pytest.mark.parametrize("upserter_coordinator", [True, False], ids=["c-upsert", "default-upsert"])
def test_q06_coordinator_delete_and_concurrent_upsert_preserves_full_long_body(
    tmp_path, monkeypatch, via_internal, upserter_coordinator
):
    db_path = tmp_path / "local.db"
    door = _ThreadSafeDoor()
    with global_write_commit_scope(door):
        deleter = LocalStore(db_path, coordinator_io=True)
        record_id = "q06-coord-same-id"
        deleter.upsert_record(
            source_type="memory",
            source_id="initial",
            title="old",
            content="old-coord-" + ("X" * LONG_BODY_CHARS),
            record_id=record_id,
        )
        upserter = (
            LocalStore(db_path, coordinator_io=True)
            if upserter_coordinator
            else LocalStore(db_path, coordinator_io=False)
        )

    new_body = "new-coord-" + ("Y" * LONG_BODY_CHARS)
    expected_hash = hashlib.sha256(new_body.encode("utf-8")).hexdigest()
    lock_path = db_path.with_name(db_path.name + ".derived-records")
    before_unlink = threading.Event()
    allow_unlink = threading.Event()
    upsert_entered_lock = threading.Event()
    errors: list[BaseException] = []
    blocking_errors: list[BlockingIOError] = []
    original_local_write = deleter._local_write
    original_lock = records._derived_mutation_lock
    paused_once = False

    # LLM: 在协调器 SQL 删除已提交、即将进入 unlink 末门之前（door 锁外）暂停，避免占住 door 锁掩盖竞争。
    # 函数用途: 确定性制造协调器删除提交后与 unlink 前的真实可并发交错窗口。
    def paused_local_write(operation):
        nonlocal paused_once
        if not paused_once:
            with closing(sqlite3.connect(db_path)) as conn:
                row_gone = conn.execute("SELECT 1 FROM records WHERE id = ?", (record_id,)).fetchone() is None
            if row_gone:
                paused_once = True
                before_unlink.set()
                assert allow_unlink.wait(5), "timed out waiting to release coordinator unlink"
        return original_local_write(operation)

    # LLM: 仅通知主线程并发 upsert 已进入取锁入口，不改变锁行为。
    # 函数用途: 同步观测并发 upsert 取锁时机。
    def observed_lock(store: LocalStore):
        if store is upserter:
            upsert_entered_lock.set()
        return original_lock(store)

    monkeypatch.setattr(deleter, "_local_write", paused_local_write)
    monkeypatch.setattr(records, "_derived_mutation_lock", observed_lock)

    # LLM: 在全局写作用域内运行真实协调器删除。
    # 函数用途: 触发 delete_record 或直接调用 _delete_record_coordinator。
    def run_delete() -> None:
        try:
            with global_write_commit_scope(door):
                removed = (
                    deleter._delete_record_coordinator(record_id)
                    if via_internal
                    else deleter.delete_record(record_id)
                )
                assert removed is True
        except BaseException as exc:
            errors.append(exc)

    # LLM: 在独立线程运行同 ID 长正文 upsert，记录协调器非阻塞冲突。
    # 函数用途: 触发并发重建，协调器冲突时记录 BlockingIOError。
    def run_upsert() -> None:
        try:
            if upserter_coordinator:
                with global_write_commit_scope(door):
                    upserter.upsert_record(
                        source_type="memory",
                        source_id="recreated",
                        title="recreated",
                        content=new_body,
                        record_id=record_id,
                    )
            else:
                upserter.upsert_record(
                    source_type="memory",
                    source_id="recreated",
                    title="recreated",
                    content=new_body,
                    record_id=record_id,
                )
        except BlockingIOError as exc:
            blocking_errors.append(exc)
        except BaseException as exc:
            errors.append(exc)

    delete_thread = threading.Thread(target=run_delete)
    upsert_thread = threading.Thread(target=run_upsert)
    delete_thread.start()
    try:
        assert before_unlink.wait(5), "coordinator delete did not reach pre-unlink hook"
        lock_held = json_io.path_thread_lock(lock_path).locked()
        upsert_thread.start()
        assert upsert_entered_lock.wait(5), "upsert did not reach lock entry"
        if upserter_coordinator:
            # C 模式非阻塞：修好后立即抛 BlockingIOError，基线则会抢跑提交。
            upsert_thread.join(5)
            assert not upsert_thread.is_alive()
            allow_unlink.set()
            delete_thread.join(5)
        else:
            if not lock_held:
                upsert_thread.join(5)
                allow_unlink.set()
            else:
                with pytest.raises(BlockingIOError):
                    with json_io.locked_json_path(lock_path, blocking=False):
                        pass
                allow_unlink.set()
            delete_thread.join(5)
            upsert_thread.join(5)
    finally:
        allow_unlink.set()
        delete_thread.join(5)
        upsert_thread.join(5)

    assert not errors, errors
    if upserter_coordinator and blocking_errors:
        with global_write_commit_scope(door):
            retried = upserter.upsert_record(
                source_type="memory",
                source_id="recreated",
                title="recreated",
                content=new_body,
                record_id=record_id,
            )
            assert len(retried.content) == len(new_body)

    with global_write_commit_scope(door):
        final = LocalStore(db_path, coordinator_io=True).get_record(record_id)
    assert final is not None
    assert len(final.content) == len(new_body) > PREVIEW_CHARS
    assert final.content == new_body
    if upserter_coordinator:
        assert len(blocking_errors) == 1, "coordinator upsert must fail fast with BlockingIOError while delete holds lock"
    with closing(sqlite3.connect(db_path)) as conn:
        row = conn.execute("SELECT content_hash FROM records WHERE id = ?", (record_id,)).fetchone()
    assert row is not None and row[0] == expected_hash


# LLM: 追踪真实删除的锁、擦除、SQL 提交、unlink 与 checkpoint 顺序，以及孤立正文删除持锁语义。
# 函数用途: 核实两种模式都保持"持锁内查行→先擦正文→SQL提交→unlink→出锁→checkpoint"，且孤立正文擦删也在锁内。
@pytest.mark.parametrize("coordinator", [False, True], ids=["default", "coordinator"])
def test_q06_delete_ordering_and_orphan_deletion_hold_derived_lock(tmp_path, monkeypatch, coordinator):
    db_path = tmp_path / "local.db"
    door = _ThreadSafeDoor()
    if coordinator:
        with global_write_commit_scope(door):
            store = LocalStore(db_path, coordinator_io=True)
            item = store.upsert_record(source_type="memory", source_id="order", title="t", content="secret")
    else:
        store = LocalStore(db_path)
        item = store.upsert_record(source_type="memory", source_id="order", title="t", content="secret")

    lock_path = db_path.with_name(db_path.name + ".derived-records")
    events: list[str] = []
    write_attr = "_write_coordinator_content" if coordinator else "_write_body_locked"
    orig_write = getattr(store, write_attr)
    orig_unlink = store._unlink_body
    orig_checkpoint = store._truncate_redacted_wal
    orig_event = store._record_event

    # LLM: 检查当前是否已持有派生锁。
    # 函数用途: 用非阻塞探针确认派生锁处于占用状态。
    def assert_lock_held() -> None:
        assert json_io.path_thread_lock(lock_path).locked()

    # LLM: 包装擦除调用以记录阶段并核对锁状态。
    # 函数用途: 确认擦除发生在锁内且早于 SQL 删除。
    def wrapped_write(path: Path, body: str) -> None:
        assert_lock_held()
        events.append("scrub")
        orig_write(path, body)

    # LLM: 包装删除事件记录以确认 SQL 删除位于锁内且在擦除之后。
    # 函数用途: 记录 SQL 删除提交阶段。
    def wrapped_event(conn, event_type, record_id=None, payload=None, **kwargs):
        if event_type == "record_deleted":
            assert_lock_held()
            events.append("sql_delete")
        return orig_event(conn, event_type, record_id=record_id, payload=payload, **kwargs)

    # LLM: 包装 unlink 以确认仍在派生锁保护内。
    # 函数用途: 记录 unlink 阶段并核对锁状态。
    def wrapped_unlink(path: Path) -> None:
        assert_lock_held()
        events.append("unlink")
        orig_unlink(path)

    # LLM: 包装 WAL checkpoint 以确认排在 unlink 之后。
    # 函数用途: 记录 checkpoint 阶段。
    def wrapped_checkpoint() -> None:
        events.append("checkpoint")
        orig_checkpoint()

    monkeypatch.setattr(store, write_attr, wrapped_write)
    monkeypatch.setattr(store, "_record_event", wrapped_event)
    monkeypatch.setattr(store, "_unlink_body", wrapped_unlink)
    monkeypatch.setattr(store, "_truncate_redacted_wal", wrapped_checkpoint)

    if coordinator:
        with global_write_commit_scope(door):
            assert store.delete_record(item.id) is True
    else:
        assert store.delete_record(item.id) is True

    assert events == ["scrub", "sql_delete", "unlink", "checkpoint"]
    assert not json_io.path_thread_lock(lock_path).locked()

    # 孤立正文（同时含分桶与旧平铺）也必须在派生锁内完成擦除与删除。
    orphan_id = "orphan-dual-copy"
    orphan_bucketed = store._content_file(orphan_id)
    orphan_flat = store._legacy_content_file(orphan_id)
    orphan_bucketed.parent.mkdir(parents=True, exist_ok=True)
    orphan_bucketed.write_text("orphan bucketed plaintext", encoding="utf-8")
    orphan_flat.write_text("orphan flat plaintext", encoding="utf-8")
    events.clear()

    if coordinator:
        with global_write_commit_scope(door):
            assert store.delete_record(orphan_id) is True
    else:
        assert store.delete_record(orphan_id) is True

    assert events == ["scrub", "scrub", "unlink", "unlink"]
    assert not orphan_bucketed.exists() and not orphan_flat.exists()
    assert not json_io.path_thread_lock(lock_path).locked()


# LLM: 迁移时注入一次旧平铺 unlink 错误，随后走全量批次或有界分拍 TTL，核实两份正文都被擦删且 pending 归零。
# 函数用途: 验证 Q-12 在普通/协调器及全量/分拍四条 TTL 路径下均消除迁移残留旧平铺明文。
@pytest.mark.parametrize("bounded", [False, True], ids=["batch", "step"])
@pytest.mark.parametrize("coordinator", [False, True], ids=["default", "coordinator"])
def test_q12_ttl_clears_stale_legacy_flat_plaintext_after_migration_unlink_error(
    tmp_path, monkeypatch, bounded, coordinator
):
    door = _ThreadSafeDoor() if coordinator else None
    record_id = "q12-migrated-rec"
    store, flat, bucketed = _seed_legacy_derived_record(
        tmp_path,
        record_id,
        legacy_body="sensitive legacy plaintext before migration",
        coordinator=coordinator,
        door=door,
    )
    _migrate_leaving_stale_flat(
        store,
        flat,
        record_id,
        monkeypatch,
        migrated_body="newer bucketed body with different hash",
        door=door,
    )
    assert flat.is_file() and flat.read_text(encoding="utf-8") == "sensitive legacy plaintext before migration"
    assert bucketed.is_file() and bucketed.read_text(encoding="utf-8") == "newer bucketed body with different hash"

    _age_records(store.db_path)
    result = _run_ttl(store, bounded=bounded, door=door)

    assert record_id in result["deleted_ids"]
    assert result["pending_files"] == 0
    assert _read_pending_entries(store.db_path) == []
    assert not bucketed.exists()
    assert not flat.exists()


# LLM: 在 TTL 清理旧平铺副本时再注入一次 unlink 错误，核实旧明文已先擦空、pending 准确，重启重试后清零且不伤同 ID 新代。
# 函数用途: 验证 Q-12 的故障重试、重启恢复与同 ID 新代保护不变量。
@pytest.mark.parametrize("bounded", [False, True], ids=["batch", "step"])
@pytest.mark.parametrize("coordinator", [False, True], ids=["default", "coordinator"])
def test_q12_ttl_flat_unlink_failure_scrubs_tracks_pending_and_preserves_recreated_generation(
    tmp_path, monkeypatch, bounded, coordinator
):
    door = _ThreadSafeDoor() if coordinator else None
    record_id = "q12-retry-recreate"
    store, flat, bucketed = _seed_legacy_derived_record(
        tmp_path,
        record_id,
        legacy_body="old flat secret that must be scrubbed",
        coordinator=coordinator,
        door=door,
    )
    _migrate_leaving_stale_flat(
        store,
        flat,
        record_id,
        monkeypatch,
        migrated_body="migrated bucketed body",
        door=door,
    )
    _age_records(store.db_path)

    original_unlink_beneath = records.unlink_file_beneath
    flat_unlink_failures = 0

    # LLM: 仅在当前上下文拦旧平铺副本的 unlink，验证先擦空、pending 留债与后续重启补删。
    # 函数用途: 向 TTL 文件删除步骤的旧平铺副本注入单次/当前阶段 OSError。
    def fail_flat_ttl_unlink(root: Path, parts: tuple[str, ...]) -> None:
        nonlocal flat_unlink_failures
        if parts == (f"{record_id}.txt",):
            flat_unlink_failures += 1
            raise OSError("simulated transient ttl flat unlink error")
        original_unlink_beneath(root, parts)

    with monkeypatch.context() as patch:
        patch.setattr(records, "unlink_file_beneath", fail_flat_ttl_unlink)
        if not bounded:
            first = _run_ttl(store, bounded=False, door=door)
        else:
            deleted_ids: list[str] = []
            first = {}
            for _ in range(10):
                if store.coordinator_io:
                    with global_write_commit_scope(door):
                        first = store.prune_derived_records(before=CUTOFF, protected_refs=(), max_scan=2, max_delete=2)
                else:
                    first = store.prune_derived_records(before=CUTOFF, protected_refs=(), max_scan=2, max_delete=2)
                deleted_ids.extend(first["deleted_ids"])
                if flat_unlink_failures >= 1:
                    break
            first = {**first, "deleted_ids": deleted_ids}

    assert flat_unlink_failures == 1
    assert record_id in first["deleted_ids"]
    assert not bucketed.exists()
    assert flat.is_file(), "flat file should still exist after injected unlink OSError"
    assert flat.read_text(encoding="utf-8") == "", "flat plaintext must be scrubbed before unlink"
    assert first["pending_files"] == 1
    pending = _read_pending_entries(store.db_path)
    assert len(pending) == 1 and pending[0]["id"] == record_id

    # 在重试清理之前，以相同 record_id 重建全新一代记录（>12,000 字符）。
    new_body = "recreated-generation-" + ("Z" * LONG_BODY_CHARS)
    expected_hash = hashlib.sha256(new_body.encode("utf-8")).hexdigest()
    if coordinator:
        with global_write_commit_scope(door):
            store.upsert_record(
                source_type="memory",
                source_id="recreated-gen",
                title="new-gen",
                content=new_body,
                record_id=record_id,
            )
    else:
        store.upsert_record(
            source_type="memory",
            source_id="recreated-gen",
            title="new-gen",
            content=new_body,
            record_id=record_id,
        )

    # 模拟进程重启后重开 LocalStore，继续执行 TTL 结算欠账。
    if coordinator:
        with global_write_commit_scope(door):
            reopened = LocalStore(store.db_path, enable_fts=True, coordinator_io=True)
    else:
        reopened = LocalStore(store.db_path, enable_fts=True)
    second = _run_ttl(reopened, bounded=bounded, door=door)

    assert second["pending_files"] == 0
    assert _read_pending_entries(store.db_path) == []
    assert not flat.exists(), "stale legacy flat copy must disappear after retry"
    if coordinator:
        with global_write_commit_scope(door):
            recreated = reopened.get_record(record_id)
    else:
        recreated = reopened.get_record(record_id)
    assert recreated is not None
    assert len(recreated.content) == len(new_body) > PREVIEW_CHARS
    assert recreated.content == new_body
    with closing(sqlite3.connect(store.db_path)) as conn:
        row = conn.execute("SELECT content_hash FROM records WHERE id = ?", (record_id,)).fetchone()
    assert row is not None and row[0] == expected_hash


# LLM: 覆盖两份待删文件都在重建前延期、新代复用平铺路径，以及平铺位置被换成符号链接三种边界。
# 函数用途: 确认 TTL 清理旧平铺副本绝不伤及同名新代正文或外部符号链接目标。
def test_q12_ttl_protects_recreated_bucketed_reused_flat_and_symlink_targets(tmp_path, monkeypatch):
    # 子场景 1：两份待删文件均延期后，同名新代落在分桶路径；重试应清掉旧平铺且保住新代分桶正文。
    record_id = "q12-deferred-both"
    store, flat, bucketed = _seed_legacy_derived_record(tmp_path / "case1", record_id)
    _migrate_leaving_stale_flat(store, flat, record_id, monkeypatch)
    _age_records(store.db_path)
    with monkeypatch.context() as patch:
        patch.setattr(records, "_DERIVED_FILE_CLEANUP_MAX_FILES", 0)
        deferred = store.prune_derived_records(before=CUTOFF, protected_refs=())
    assert deferred["deleted_ids"] == [record_id]
    assert deferred["pending_files"] == 2
    assert flat.is_file() and bucketed.is_file()

    new_body = "fresh-bucketed-" + ("M" * LONG_BODY_CHARS)
    store.upsert_record(
        source_type="memory",
        source_id="fresh",
        title="fresh",
        content=new_body,
        record_id=record_id,
    )
    after = LocalStore(store.db_path).prune_derived_records(before=CUTOFF, protected_refs=())
    assert not flat.exists()
    assert after["pending_files"] == 1
    fresh = store.get_record(record_id)
    assert fresh is not None and fresh.content == new_body

    # 子场景 2：同名新代如果通过兼容路径直接引用平铺文件，TTL 重试必须保留该平铺文件。
    record_id2 = "q12-reused-flat"
    store2, flat2, _bucketed2 = _seed_legacy_derived_record(tmp_path / "case2", record_id2)
    _migrate_leaving_stale_flat(store2, flat2, record_id2, monkeypatch)
    _age_records(store2.db_path)
    with monkeypatch.context() as patch:
        patch.setattr(records, "_DERIVED_FILE_CLEANUP_MAX_FILES", 0)
        assert store2.prune_derived_records(before=CUTOFF, protected_refs=())["pending_files"] == 2
    flat2.write_text("recreated legacy flat generation", encoding="utf-8")
    with closing(sqlite3.connect(store2.db_path)) as conn, conn:
        conn.execute(
            "INSERT INTO records (id, source_type, source_id, title, content_path, content_hash,"
            " content_preview, metadata_json, visibility, created_at, updated_at)"
            " VALUES (?, 'memory', 'flat-new', 'flat-new', ?, ?, ?, '{}', 'private', ?, ?)",
            (
                record_id2,
                flat2.relative_to(store2.root).as_posix(),
                hashlib.sha256(b"recreated legacy flat generation").hexdigest(),
                "recreated legacy flat generation",
                NOW,
                NOW,
            ),
        )
    after2 = LocalStore(store2.db_path).prune_derived_records(before=CUTOFF, protected_refs=())
    assert flat2.read_text(encoding="utf-8") == "recreated legacy flat generation"
    assert after2["pending_files"] == 1

    # 子场景 3：旧平铺位置是符号链接时，TTL 严禁跟随链接擦除或删除外部目标。
    if os.name != "nt":
        record_id3 = "q12-flat-symlink"
        store3, flat3, _bucketed3 = _seed_legacy_derived_record(tmp_path / "case3", record_id3)
        _migrate_leaving_stale_flat(store3, flat3, record_id3, monkeypatch)
        outside = tmp_path / "case3" / "outside-secret.txt"
        outside.write_text("do not touch outside target", encoding="utf-8")
        flat3.unlink()
        flat3.symlink_to(outside)
        _age_records(store3.db_path)
        after3 = store3.prune_derived_records(before=CUTOFF, protected_refs=())
        assert after3["deleted_ids"] == [record_id3]
        assert after3["pending_files"] == 1
        assert outside.read_text(encoding="utf-8") == "do not touch outside target"
