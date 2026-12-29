"""本地库显式切换、并发写入和各阶段恢复的真实 SQLite 回归。"""
from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from contextvars import Context
from datetime import timedelta
from pathlib import Path
from threading import Event, Thread, current_thread

import pytest

from agent_py_agent.agent.io.readonly_sqlite import readonly_sqlite_connection
from agent_py_agent.agent.local_storage import shadow_rebuild as rebuild
from agent_py_agent.agent.local_storage.schema import (
    FTS_ROWID_ALIGNED_KEY,
    LOCAL_DB_EPOCH_KEY,
    _local_schema_fingerprint,
)
from agent_py_agent.agent.local_storage.store import LocalStore
from agent_py_agent.agent.runtime_db.recovery_guard import (
    RuntimeDatabaseDeferred,
    runtime_db_recovery_pending,
)
from agent_py_agent.agent.user_space.directory_paging import directory_page
from agent_py_agent.agent.user_space.storage_lanes import StorageLaneBudget


# 函数用途: 提供足够的预检空间，真实文件仍写入测试隔离目录。
def _enough_space(_):
    return 128 * rebuild.SHADOW_REBUILD_MIN_FREE_RESERVE_BYTES


# 函数用途: 读取相同关键表的复制指纹，关闭临时连接。
def _facts(path):
    with closing(sqlite3.connect(path)) as conn:
        return rebuild._fingerprint(conn)


# 函数用途: 建立含 FTS、正文、旧预览和非连续 rowid 的存量 NONE 库。
@pytest.fixture
def legacy_store(tmp_path, request):
    parent = getattr(request, "param", "local")
    db = tmp_path / parent / "local.db"
    store = LocalStore(db)
    if not store.fts_available:
        pytest.skip("SQLite installation does not support the LocalStore FTS tokenizer")
    for record_id, content in (("first", "first stable payload"),
                               ("removed", "removed historical content"),
                               ("last", "空闲页重建 stable payload"),
                               ("preview", "preview retained when the body is absent")):
        store.upsert_record(source_type="fixture", source_id=record_id, title=record_id,
                            content=content, record_id=record_id)
    from agent_py_agent.agent.local_storage.short_body_export import export_local_store_bodies
    export_local_store_bodies(db, clear_db_bodies=True)
    store._resolve_content_path(store._content_file("preview").as_posix()).unlink()
    with closing(sqlite3.connect(db)) as conn:
        with conn:
            conn.execute("DELETE FROM records WHERE id='removed'")
            conn.execute("DELETE FROM records_fts WHERE id='removed'")
        conn.execute("PRAGMA journal_mode=DELETE")
        conn.execute("PRAGMA auto_vacuum=NONE")
        conn.execute("VACUUM")
        assert conn.execute("PRAGMA auto_vacuum").fetchone() == (0,)
        conn.execute("PRAGMA journal_mode=WAL")
    return store


# 函数用途: 通过显式入口重建库，同时禁用本用例无关的在线裁剪。
def _run(store, **kwargs):
    return store.shadow_rebuild_to_incremental(prune_first=False, disk_free_fn=_enough_space, **kwargs)


# 函数用途: 查验临时库及恢复意图全部退役。
def _assert_clean(store):
    db = store.db_path
    assert set(db.parent.glob(db.name + ".shadow-*")) <= {rebuild._automatic_state_path(db)}
    assert not runtime_db_recovery_pending(db)


# 函数用途: 端到端核对新库、旧代备份以及同一个被动读接口的换代行为。
def test_offline_switch_preserves_keys_and_rebuilds_aligned_fts(legacy_store):
    store = legacy_store
    db = store.db_path
    with readonly_sqlite_connection(db, stable_wal_snapshot=True) as observer:
        epoch = observer.execute("SELECT value FROM metadata WHERE key=?", (LOCAL_DB_EPOCH_KEY,)).fetchone()[0]
    old = db.stat()
    expected = _facts(db)
    result = _run(store, now=1000.0)
    assert result["status"] == "switched", result
    assert (result["old_epoch"], result["new_epoch"]) == (1, 2)
    assert result["backup_retain_until"] == 1000.0 + timedelta(days=7).total_seconds()
    backup = Path(result["backup_path"])
    assert backup.stat().st_ino == old.st_ino and db.stat().st_ino != old.st_ino
    assert _facts(db) == _facts(backup) == expected
    with readonly_sqlite_connection(db, stable_wal_snapshot=True) as observer:
        assert observer.execute("SELECT value FROM metadata WHERE key=?", (LOCAL_DB_EPOCH_KEY,)).fetchone()[0] == str(int(epoch) + 1)
        assert observer.execute("PRAGMA auto_vacuum").fetchone() == (2,)
        assert observer.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert observer.execute("PRAGMA foreign_key_check").fetchall() == []
        assert observer.execute("SELECT value FROM metadata WHERE key=?", (FTS_ROWID_ALIGNED_KEY,)).fetchone() == ("true",)
        assert observer.execute("SELECT r.id FROM records r LEFT JOIN records_fts f ON r.rowid=f.rowid "
                                "WHERE f.id IS NULL OR f.id<>r.id").fetchall() == []
        assert observer.execute("SELECT id FROM records_fts WHERE records_fts MATCH '空闲页'").fetchall() == [("last",)]
    # 冷 WAL 被动读取可能通过 immutable 打开；检查物理日志模式须走原生 SQLite 连接。
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone() == ("wal",)
    assert [result.id for result in store.search("preview retained")] == ["preview"]
    assert _run(store)["status"] == "already_incremental"
    _assert_clean(store)


# 函数用途: 预检拒绝不会产生影子数据库或改变原库。
def test_space_precheck_keeps_original_inode_and_bytes(legacy_store):
    db = legacy_store.db_path
    original = db.stat().st_ino, db.read_bytes()
    result = legacy_store.shadow_rebuild_to_incremental(prune_first=False, disk_free_fn=lambda _: 0)
    assert (result["status"], result["reason"], result["performed"]) == ("not_started", "insufficient_disk", False)
    assert result["required_bytes"] > rebuild.SHADOW_REBUILD_MIN_FREE_RESERVE_BYTES
    assert (db.stat().st_ino, db.read_bytes()) == original
    _assert_clean(legacy_store)


# 函数用途: 用 SQLite 自身的语句入口断言 VACUUM INTO 首次创建候选路径。
def test_vacuum_into_target_was_never_precreated(legacy_store, monkeypatch):
    opened = rebuild._open
    observed = []

    # 类用途: 只截取测试中的实际 VACUUM INTO 参数。
    class Monitor:
        # 函数用途: 透传原连接操作。
        def __init__(self, connection):
            self.connection = connection

        # 函数用途: 在语句执行前核对参数指向尚未出现的候选。
        def execute(self, statement, params=()):
            if statement == "VACUUM INTO ?":
                [target] = params
                observed.append(Path(target))
                assert not observed[-1].exists()
            return self.connection.execute(statement, params)

        # 函数用途: 释放测试包装的原连接。
        def close(self):
            self.connection.close()

    # 函数用途: 仅包装实际读取原库的连接，影子库仍由 SQLite 原样打开。
    def monitor(path, *, writable=False):
        conn = opened(path, writable=writable)
        return Monitor(conn) if path == legacy_store.db_path and not writable else conn

    monkeypatch.setattr(rebuild, "_open", monitor)
    assert _run(legacy_store)["status"] == "switched"
    assert len(observed) == 1
    _assert_clean(legacy_store)


# 函数用途: 即使文件签名与关键键集合均无变化，也必须用同一 watcher 拒绝已有行上的提交。
def test_committed_update_during_build_is_detected_by_data_version(legacy_store, monkeypatch):
    db = legacy_store.db_path
    old_inode, old_facts = db.stat().st_ino, _facts(db)
    fixed = rebuild._source_signature(db)
    signature = rebuild._source_signature
    monkeypatch.setattr(rebuild, "_source_signature", lambda path: fixed if path == db else signature(path))

    # 函数用途: 在校验结束后提交只改变非键值的写入。
    def update(phase):
        if phase == "after_verify":
            with closing(sqlite3.connect(db)) as writer, writer:
                writer.execute("UPDATE records SET title='new committed title' WHERE id='last'")

    result = _run(legacy_store, phase_hook=update)
    assert (result["status"], result["reason"], result["performed"]) == ("not_started", "source_changed", False)
    assert db.stat().st_ino == old_inode and _facts(db) == old_facts
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT title FROM records WHERE id='last'").fetchone() == ("new committed title",)
        assert conn.execute("PRAGMA auto_vacuum").fetchone() == (0,)
    _assert_clean(legacy_store)


# 类用途: 测试进程退出语义，保留已落盘阶段且释放当前测试句柄。
class SimulatedCrash(BaseException):
    pass


# 函数用途: 每个公开阶段中断后原样接续，并保留全部已提交数据。
@pytest.mark.parametrize("boundary", [
    "after_vacuum_into", "after_convert", "after_verify", "inside_fence_before_rename",
    "after_backup_before_replace", "after_replace",
])
def test_recovery_at_every_phase_boundary(legacy_store, boundary):
    db = legacy_store.db_path
    original, expected = db.stat().st_ino, _facts(db)

    # 函数用途: 在指定的阶段模拟中断。
    def interrupt(phase):
        if phase == boundary:
            raise SimulatedCrash(phase)

    with pytest.raises(SimulatedCrash, match=boundary):
        _run(legacy_store, phase_hook=interrupt)
    assert not runtime_db_recovery_pending(db)
    switched = boundary in {"after_backup_before_replace", "after_replace"}
    if boundary == "after_backup_before_replace":
        assert not db.exists()
        reopened = LocalStore(db)
        assert reopened.db_path == db and db.exists()
        assert rebuild.recover_interrupted_shadow_rebuild(db)["outcome"] == "no_pending_rebuild"
    else:
        recovered = rebuild.recover_interrupted_shadow_rebuild(db)
        assert recovered == {"recovered": True, "outcome": "switch_completed" if switched else "not_started_cleaned"}
    assert _facts(db) == expected
    assert (db.stat().st_ino != original) is switched
    assert rebuild.recover_interrupted_shadow_rebuild(db)["outcome"] == "no_pending_rebuild"
    _assert_clean(legacy_store)


# 函数用途: 验证双门严格等待活动连接且有限超时不会触碰现存原库。
def test_live_generation_lease_prevents_switch(legacy_store):
    db = legacy_store.db_path
    with legacy_store._connection() as active:
        inode = db.stat().st_ino
        result = _run(legacy_store, fence_window_seconds=0.05)
        assert (result["status"], result["reason"]) == ("not_started", "fence_window_exceeded"), result
        assert db.stat().st_ino == inode
        assert active.execute("SELECT count(*) FROM records").fetchone()[0] == 3
    _assert_clean(legacy_store)


# 函数用途: 在围栏内到达的新写者和被动读者均等待，发表后复用原调用。
def test_new_local_connections_wait_for_fence_and_observe_published_epoch(legacy_store):
    from agent_py_agent.agent.local_storage import schema

    store = legacy_store
    waiting = {"writer": Event(), "reader": Event()}
    completed = {}
    threads = []

    # 类用途: 观察真实等待点，让测试不依赖休眠或线程调度顺序。
    class ObservedFence:
        # 函数用途: 绑定实际围栏释放事件。
        def __init__(self, released):
            self.released = released

        # 函数用途: 等待者已读取围栏后再通知测试并等待同一个事件。
        def wait(self, timeout):
            waiting[current_thread().name].set()
            return self.released.wait(timeout)

    # 函数用途: 通过同一个实例继续提交原有事件 API。
    def write():
        store.upsert_record(source_type="fixture", source_id="after", title="after", content="after the fence")
        completed["writer"] = True

    # 函数用途: 通过真实被动读取口观察新库的代号。
    def read():
        with store._passive_connection() as conn:
            completed["reader"] = conn.execute("SELECT value FROM metadata WHERE key=?",
                                               (LOCAL_DB_EPOCH_KEY,)).fetchone()[0]

    # 函数用途: 双门取得后启动显式独立上下文中的测试线程。
    def at_fence(phase):
        if phase != "inside_fence_before_rename":
            return
        released, deadline = schema._shadow_fences[store.db_path]
        schema._shadow_fences[store.db_path] = (ObservedFence(released), deadline)
        for name, operation in (("writer", write), ("reader", read)):
            thread = Thread(target=Context().run, args=(operation,), name=name)
            thread.start()
            threads.append(thread)
        assert all(event.wait(5) for event in waiting.values())
        assert not completed

    try:
        assert _run(store, phase_hook=at_fence)["status"] == "switched"
    finally:
        for thread in threads:
            thread.join(10)
            assert not thread.is_alive()
    assert completed == {"reader": "2", "writer": True}
    _assert_clean(store)


# 函数用途: 主文件移动后一并恢复原 WAL 族，确保未 checkpoint 的已提交更新也保存在备份中。
def test_recovery_after_only_moving_main_preserves_original_wal(legacy_store, monkeypatch):
    db = legacy_store.db_path
    script = ("import os,sqlite3,sys; c=sqlite3.connect(sys.argv[1]); "
              "c.execute('UPDATE records SET title=? WHERE id=?', ('WAL committed', 'last')); "
              "c.commit(); os._exit(0)")
    subprocess.run([sys.executable, "-c", script, str(db)], check=True, timeout=15)
    assert Path(str(db) + "-wal").stat().st_size > 0
    old_inode = db.stat().st_ino
    original = rebuild.os.replace

    # 函数用途: 在第一笔不可逆换名前的 journal 已提交后，模拟只移动了主文件。
    def interrupt(source, target, **folder):
        original(source, target, **folder)
        if source == db and ".bak-" in Path(target).name:
            raise SimulatedCrash("main moved")

    with monkeypatch.context() as fault:
        fault.setattr(rebuild.os, "replace", interrupt)
        with pytest.raises(SimulatedCrash, match="main moved"):
            _run(legacy_store)
    assert not db.exists()
    assert rebuild.recover_interrupted_shadow_rebuild(db)["outcome"] == "switch_completed"
    [backup] = [path for path in db.parent.glob(db.name + ".bak-*") if path.stat().st_ino == old_inode]
    for path in (db, backup):
        with closing(sqlite3.connect(path)) as conn:
            assert conn.execute("SELECT title FROM records WHERE id='last'").fetchone() == ("WAL committed",)
    _assert_clean(legacy_store)


# 函数用途: 保留期按切换而不是旧库修改时间计算；正在借用的旧代从清理中延期。
def test_backup_expiry_respects_age_and_active_readers(legacy_store):
    db = legacy_store.db_path
    result = _run(legacy_store, now=1000.0)
    backup, expires = Path(result["backup_path"]), result["backup_retain_until"]
    assert rebuild.prune_expired_shadow_backups(db, now=expires - 1)["removed"] == 0
    with closing(sqlite3.connect(backup)) as active:
        assert active.execute("SELECT count(*) FROM records").fetchone() == (3,)
        assert rebuild.prune_expired_shadow_backups(db, now=expires + 1) == {"removed": 0, "deferred": 1}
        assert backup.exists()
    assert rebuild.prune_expired_shadow_backups(db, now=expires + 1) == {"removed": 1, "deferred": 0}
    assert not list(db.parent.glob(db.name + ".bak-*"))
    assert db.exists()
    _assert_clean(legacy_store)


# 函数用途: 已移动原库但影子明确缺失时，恢复原库而不是新建空库。
def test_missing_candidate_restores_original_backup(legacy_store):
    db = legacy_store.db_path
    original, expected = db.stat().st_ino, _facts(db)

    # 函数用途: 在主库和 sidecar 全部备份后保留原阶段日志。
    def interrupt(phase):
        if phase == "after_backup_before_replace":
            raise SimulatedCrash(phase)

    with pytest.raises(SimulatedCrash):
        _run(legacy_store, phase_hook=interrupt)
    shadow, _ = rebuild._artifacts(db, rebuild._load(db))
    shadow.unlink()
    assert rebuild.recover_interrupted_shadow_rebuild(db)["outcome"] == "backup_restored"
    assert db.stat().st_ino == original and _facts(db) == expected
    assert not list(db.parent.glob(db.name + ".bak-*"))
    _assert_clean(legacy_store)


# 函数用途: 外层核对之后、原库连接排空之前落地的原始提交，必须由排空后的二次核对拦下，不能随影子发表而丢失。
def test_commit_landing_before_connection_lockout_defers_switch(legacy_store, monkeypatch):
    db = legacy_store.db_path
    old_inode = db.stat().st_ino
    locked_out = rebuild.sqlite_connections_locked_out
    written = []

    # 函数用途: 第一次排空原库连接之前，模拟一个非托管连接刚好提交并关闭。
    def commit_then_lock_out(path):
        if path == db and not written:
            with closing(sqlite3.connect(db)) as writer, writer:
                writer.execute("UPDATE records SET title='committed before lockout' WHERE id='last'")
            written.append(path)
        return locked_out(path)

    monkeypatch.setattr(rebuild, "sqlite_connections_locked_out", commit_then_lock_out)
    result = _run(legacy_store)
    assert written == [db]
    assert result["status"] == "not_started", result
    assert (result["reason"], result["performed"]) == ("source_changed", False)
    assert db.stat().st_ino == old_inode
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT title FROM records WHERE id='last'").fetchone() == ("committed before lockout",)
        assert conn.execute("PRAGMA auto_vacuum").fetchone() == (0,)
    _assert_clean(legacy_store)


# 函数用途: 影子在校验之后被改写时，即使源库未变也不得发表，原库及其数据保持原样。
def test_shadow_changed_after_verification_is_never_published(legacy_store):
    db = legacy_store.db_path
    old_inode, old_facts = db.stat().st_ino, _facts(db)

    # 函数用途: 校验完成后对影子写入一笔外来修改。
    def tamper(phase):
        if phase == "after_verify":
            shadow, _ = rebuild._artifacts(db, rebuild._load(db))
            with closing(sqlite3.connect(shadow)) as writer, writer:
                writer.execute("UPDATE records SET title='tampered after verify' WHERE id='first'")

    result = _run(legacy_store, phase_hook=tamper)
    assert (result["status"], result["performed"]) == ("not_started", False), result
    assert (result["phase"], result["detail"]) == ("fenced_sync", "shadow_candidate_changed_after_verification")
    assert db.stat().st_ino == old_inode and _facts(db) == old_facts
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT title FROM records WHERE id='first'").fetchone() == ("first",)
    _assert_clean(legacy_store)


# 函数用途: 影子全文索引缺一行时核验失败且不发表；integrity_check 与关键表指纹都看不出这种缺口。
def test_shadow_fts_missing_a_row_fails_verification(legacy_store):
    db = legacy_store.db_path
    old_inode = db.stat().st_ino

    # 函数用途: 转换完成后从影子全文索引删掉一行，模拟重建漏行。
    def drop_fts_row(phase):
        if phase == "after_convert":
            shadow, _ = rebuild._artifacts(db, rebuild._load(db))
            with closing(sqlite3.connect(shadow)) as writer, writer:
                writer.execute("DELETE FROM records_fts WHERE id='first'")

    result = _run(legacy_store, phase_hook=drop_fts_row)
    assert result["status"] == "not_started", result
    assert (result["reason"], result["performed"]) == ("verification_failed", False)
    assert result["detail"] == "shadow_fts_coverage_mismatch"
    assert db.stat().st_ino == old_inode
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT count(*) FROM records_fts WHERE id='first'").fetchone() == (1,)
    _assert_clean(legacy_store)


# 函数用途: 空间预检按 250% 活页加保留余量计算：差一字节拒绝，恰好够时照常切换。
def test_space_precheck_requires_live_data_percent_plus_reserve(legacy_store):
    db = legacy_store.db_path
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        pages = conn.execute("PRAGMA page_count").fetchone()[0] - conn.execute("PRAGMA freelist_count").fetchone()[0]
        live = pages * conn.execute("PRAGMA page_size").fetchone()[0]
    reserve = rebuild.SHADOW_REBUILD_MIN_FREE_RESERVE_BYTES
    required = rebuild.SHADOW_REBUILD_LIVE_DATA_PERCENT * live // 100 + reserve
    assert required > live + reserve
    short = legacy_store.shadow_rebuild_to_incremental(prune_first=False, disk_free_fn=lambda _: required - 1)
    assert short["status"] == "not_started", short
    assert short["reason"] == "insufficient_disk"
    assert (short["required_bytes"], short["free_bytes"]) == (required, required - 1)
    exact = legacy_store.shadow_rebuild_to_incremental(prune_first=False, disk_free_fn=lambda _: required)
    assert exact["status"] == "switched", exact
    _assert_clean(legacy_store)


@pytest.mark.parametrize("interrupt_switch", [False, True])
def test_offline_realign_retires_only_candidate_fts_companions(legacy_store, interrupt_switch):
    store = legacy_store
    db = store.db_path
    old_inode = db.stat().st_ino
    store.rebuild_fts_step(max_rows=1, max_ms=5000, start_new=True)
    for _ in range(20):
        with closing(sqlite3.connect(db)) as conn:
            in_verify = conn.execute(
                "SELECT 1 FROM maintenance_fts_job WHERE phase='verify' AND verify_cursor IS NOT NULL"
            ).fetchone()
        if in_verify:
            break
        store.rebuild_fts_step(max_rows=1, max_ms=5000)
    else:
        pytest.fail("未能进入包含见证的在线核验阶段")

    store.upsert_record(source_type="fixture", source_id="first", record_id="first",
                        title="first", content="replayed original pending content")
    companion_tables = ("maintenance_fts_job", "maintenance_fts_delta_pending", "maintenance_fts_verify_witness")

    def snapshot(path):
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as conn:
            rows = {table: conn.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall() for table in companion_tables}
            rows["metadata"] = conn.execute("SELECT * FROM metadata ORDER BY key").fetchall()
            return rows

    source_state = snapshot(db)
    assert all(source_state[table] for table in companion_tables)
    old_job_id = source_state["maintenance_fts_job"][0][1]

    class SimulatedCrash(Exception):
        pass

    def crash_before_publish(phase):
        if phase == "after_backup_before_replace":
            raise SimulatedCrash

    if interrupt_switch:
        with pytest.raises(SimulatedCrash):
            _run(store, phase_hook=crash_before_publish)
        shadow, _ = rebuild._artifacts(db, rebuild._load(db))
        shadow.unlink()
        assert rebuild.recover_interrupted_shadow_rebuild(db)["outcome"] == "backup_restored"
        assert db.stat().st_ino == old_inode
        assert snapshot(db) == source_state
        resumed = store.rebuild_fts_step(max_rows=1, max_ms=5000)
        assert resumed["job_id"] == old_job_id and resumed["progressed"], resumed
    else:
        result = _run(store)
        assert result["status"] == "switched", result
        assert snapshot(Path(result["backup_path"])) == source_state
        with closing(sqlite3.connect(db)) as conn:
            assert conn.execute("SELECT name FROM sqlite_master WHERE name GLOB 'maintenance_fts_*'").fetchall() == []
        restarted = store.rebuild_fts_step(max_rows=1, max_ms=5000, start_new=True)
        assert restarted["job_id"] != old_job_id and restarted["progressed"], restarted
    assert [result.id for result in store.search("replayed original")] == ["first"]
    _assert_clean(store)


def _automatic_call(store, **overrides):
    options = dict(min_free_page_ratio=0.01, deadline=rebuild.time.monotonic() + 30,
                   is_idle=lambda: True, fence_window_seconds=2, disk_free_fn=_enough_space,
                   shadow_owner_quiet_seconds=0)
    options.update(overrides)
    return rebuild.automatic_shadow_rebuild_step(store.db_path, **options)


def _add_free_pages(store):
    with closing(sqlite3.connect(store.db_path)) as conn, conn:
        conn.execute("CREATE TABLE historical_deleted_pages (body BLOB)")
        conn.execute("INSERT INTO historical_deleted_pages VALUES (zeroblob(262144))")
        conn.execute("DROP TABLE historical_deleted_pages")
        assert conn.execute("PRAGMA freelist_count").fetchone()[0] > 0


_OWNER_LOCAL_STORE_PATHS = (
    "owners/local/main/local_store",
    "owners/providers/feishu/users/ou_shadow_regression/local_store",
)


@pytest.mark.parametrize("legacy_store", _OWNER_LOCAL_STORE_PATHS, indirect=True)
def test_automatic_shadow_quiet_window_and_durable_backoff(legacy_store, monkeypatch):
    store = legacy_store
    db = store.db_path
    _add_free_pages(store)
    monkeypatch.setattr(rebuild, "SHADOW_REBUILD_AUTO_MIN_FILE_BYTES", 0)
    now = 1000
    monkeypatch.setattr(rebuild.time, "time", lambda: now)
    options = dict(owner_root=db.parent.parent, shadow_owner_quiet_seconds=10,
                   shadow_backoff_initial_seconds=10, shadow_backoff_max_seconds=25)
    attempts = 0
    notify = rebuild._notify

    def observe_vacuum(hook, phase):
        nonlocal attempts
        if phase == "after_vacuum_into":
            attempts += 1
            with closing(sqlite3.connect(db)) as writer, writer:
                writer.execute("UPDATE records SET title=? WHERE id='last'", (f"generation {attempts}",))
        notify(hook, phase)

    monkeypatch.setattr(rebuild, "_notify", observe_vacuum)
    path = rebuild._automatic_state_path(db)
    with monkeypatch.context() as context:
        context.setattr(rebuild, "_automatic_space_check", lambda *_: pytest.fail("space check preceded quiet"))
        assert _automatic_call(store, **options)["reason"] == "shadow_owner_recently_active"
        with closing(sqlite3.connect(db)) as writer, writer:
            writer.execute("UPDATE records SET title='recent activity' WHERE id='last'")
        now += 9
        assert _automatic_call(store, **options)["reason"] == "shadow_owner_recently_active"
    assert attempts == 0
    assert json.loads(path.read_bytes())["quiet_since"] == now
    with rebuild.locked_json_path(rebuild._operation_lock(db)):
        persisted = rebuild._load_automatic_state(db)
        for stamp in persisted["quiet_stamp"].values():
            if stamp is not None:
                stamp[0] += 1
        rebuild.write_private_json_file_atomic_unlocked(path, persisted)
    now += 10
    fingerprint = rebuild._fingerprint
    fingerprinted = False

    def write_after_fingerprint(watcher):
        nonlocal fingerprinted
        result = fingerprint(watcher)
        fingerprinted = True
        with closing(sqlite3.connect(db)) as writer, writer:
            writer.execute("UPDATE records SET title='activity during preflight' WHERE id='last'")
        return result

    with monkeypatch.context() as context:
        context.setattr(rebuild, "_fingerprint", write_after_fingerprint)
        assert _automatic_call(store, **options)["reason"] == "shadow_owner_recently_active"
    assert fingerprinted and attempts == 0
    state = json.loads(path.read_bytes())
    assert state["quiet_since"] == now and state["failures"] == 0
    now += 10
    for count, delay in enumerate((10, 20, 25, 25), 1):
        assert _automatic_call(store, **options)["reason"] == "source_changed"
        assert attempts == count
        state = json.loads(path.read_bytes())
        assert (state["failures"], state["next_attempt_at"]) == (count, now + delay)
        assert not rebuild._journal(db).exists()
        now += delay - 1
        with monkeypatch.context() as context:
            context.setattr(rebuild, "_automatic_space_check", lambda *_: pytest.fail("space check preceded backoff"))
            assert _automatic_call(store, **options)["reason"] == "shadow_background_backoff"
        now += 1
        assert _automatic_call(store, **options)["reason"] == "shadow_owner_recently_active"
        assert json.loads(path.read_bytes())["quiet_since"] == now
        now += 10


@pytest.mark.parametrize("legacy_store", _OWNER_LOCAL_STORE_PATHS, indirect=True)
@pytest.mark.parametrize("interrupted_reset", [False, True])
def test_automatic_shadow_conversion_resumes_with_both_gates_blocked(legacy_store, monkeypatch, interrupted_reset):
    store = legacy_store
    db = store.db_path
    _add_free_pages(store)
    monkeypatch.setattr(rebuild, "SHADOW_REBUILD_AUTO_MIN_FILE_BYTES", 0)
    monkeypatch.setattr(rebuild.time, "time", lambda: 1000)
    foreground = Event()
    convert = rebuild._convert

    def defer_conversion(*args, window, **kwargs):
        foreground.set()
        return convert(*args, window=window, **kwargs)

    with monkeypatch.context() as context:
        context.setattr(rebuild, "_convert", defer_conversion)
        pending = _automatic_call(store, owner_root=db.parent.parent, is_idle=lambda: not foreground.is_set())
    assert pending.get("candidate_retained"), pending
    journal = rebuild._load(db)
    assert journal["phase"] == "converting"
    candidate, _ = rebuild._artifacts(db, journal)
    candidate_inode = candidate.stat().st_ino
    path = rebuild._automatic_state_path(db)
    with rebuild.locked_json_path(rebuild._operation_lock(db)):
        state = dict(failures=2, next_attempt_at=2000, quiet_stamp=None, quiet_since=1000)
        rebuild.write_private_json_file_atomic_unlocked(path, state)
    monkeypatch.setattr(rebuild, "_build", lambda *a, **kw: pytest.fail("conversion candidate was rebuilt"))
    monkeypatch.setattr(rebuild, "_automatic_space_check", lambda *_: pytest.fail("conversion candidate got preflight"))
    with monkeypatch.context() as context:
        if interrupted_reset:
            def fail_reset(_):
                raise OSError("deterministic interruption during sidecar reset")

            context.setattr(rebuild, "_clear_automatic_state", fail_reset)
        result = _automatic_call(store, owner_root=db.parent.parent, shadow_owner_quiet_seconds=600)
    if interrupted_reset:
        assert (result["status"], result["performed"]) == ("recovery_pending", True), result
        assert path.exists()
        assert rebuild.recover_interrupted_shadow_rebuild(db)["outcome"] == "switch_completed"
    else:
        assert result["status"] == "switched", result
    assert db.stat().st_ino == candidate_inode
    assert not path.exists()
    _assert_clean(store)


@pytest.mark.parametrize("legacy_store", _OWNER_LOCAL_STORE_PATHS, indirect=True)
def test_automatic_shadow_crash_discard_is_counted_once(legacy_store, monkeypatch):
    store = legacy_store
    db = store.db_path
    _add_free_pages(store)
    monkeypatch.setattr(rebuild, "SHADOW_REBUILD_AUTO_MIN_FILE_BYTES", 0)
    monkeypatch.setattr(rebuild.time, "time", lambda: 1000)

    class SimulatedCrash(Exception):
        pass

    def crash_after_vacuum(hook, phase):
        if phase == "after_vacuum_into":
            raise SimulatedCrash

    with monkeypatch.context() as context:
        context.setattr(rebuild, "_notify", crash_after_vacuum)
        with pytest.raises(SimulatedCrash):
            _automatic_call(store, owner_root=db.parent.parent, shadow_backoff_initial_seconds=10)
    candidate, _ = rebuild._artifacts(db, rebuild._load(db))
    assert candidate.is_file()
    with monkeypatch.context() as context:
        def crash_before_journal_clear(_):
            raise SimulatedCrash

        context.setattr(rebuild, "_clear", crash_before_journal_clear)
        with pytest.raises(SimulatedCrash):
            rebuild.recover_interrupted_shadow_rebuild(db)
    path = rebuild._automatic_state_path(db)
    persisted = json.loads(path.read_bytes())
    assert (persisted["failures"], persisted["next_attempt_at"]) == (1, 1010)
    assert not candidate.exists()
    assert rebuild.recover_interrupted_shadow_rebuild(db)["outcome"] == "not_started_cleaned"
    assert json.loads(path.read_bytes()) == persisted
    assert _automatic_call(store, owner_root=db.parent.parent)["reason"] == "shadow_background_backoff"
    _assert_clean(store)


@pytest.mark.parametrize("legacy_store", _OWNER_LOCAL_STORE_PATHS, indirect=True)
def test_automatic_shadow_discards_conversion_after_pre_unlink_crash(legacy_store, monkeypatch):
    store = legacy_store
    db = store.db_path
    _add_free_pages(store)
    monkeypatch.setattr(rebuild, "SHADOW_REBUILD_AUTO_MIN_FILE_BYTES", 0)
    monkeypatch.setattr(rebuild.time, "time", lambda: 1000)

    class SimulatedCrash(Exception):
        pass

    def conversion_failed(*args, **kwargs):
        raise ValueError("deterministic failure with a valid conversion candidate")

    def crash_before_unlink(candidate):
        journal = rebuild._load(db)
        assert journal["phase"] == "converting"
        assert journal["automatic_failure"]["failures"] == 1
        assert "conversion_proof" not in journal
        assert candidate.is_file()
        raise SimulatedCrash

    with monkeypatch.context() as context:
        context.setattr(rebuild, "_convert", conversion_failed)
        context.setattr(rebuild, "_discard", crash_before_unlink)
        with pytest.raises(SimulatedCrash):
            _automatic_call(store, owner_root=db.parent.parent, shadow_backoff_initial_seconds=10)
    journal = rebuild._load(db)
    candidate, _ = rebuild._artifacts(db, journal)
    path = rebuild._automatic_state_path(db)
    assert candidate.is_file() and not path.exists()
    assert rebuild.recover_interrupted_shadow_rebuild(db)["outcome"] == "not_started_cleaned"
    assert not candidate.exists()
    persisted = json.loads(path.read_bytes())
    assert (persisted["failures"], persisted["next_attempt_at"]) == (1, 1010)
    assert _automatic_call(store, owner_root=db.parent.parent)["reason"] == "shadow_background_backoff"
    _assert_clean(store)


@pytest.mark.parametrize("legacy_store", _OWNER_LOCAL_STORE_PATHS, indirect=True)
def test_automatic_shadow_restores_only_healthy_backup_before_reading_backoff(legacy_store, monkeypatch):
    store = legacy_store
    db = store.db_path
    _add_free_pages(store)
    old_inode = db.stat().st_ino
    expected = _facts(db)
    monkeypatch.setattr(rebuild, "SHADOW_REBUILD_AUTO_MIN_FILE_BYTES", 0)
    monkeypatch.setattr(rebuild.time, "time", lambda: 1000)

    class SimulatedCrash(Exception):
        pass

    def crash_after_backup(hook, phase):
        if phase == "after_backup_before_replace":
            raise SimulatedCrash

    with monkeypatch.context() as context:
        context.setattr(rebuild, "_notify", crash_after_backup)
        with pytest.raises(SimulatedCrash):
            _automatic_call(store, owner_root=db.parent.parent, shadow_backoff_initial_seconds=10)
    candidate, backup = rebuild._artifacts(db, rebuild._load(db))
    candidate.unlink()
    assert backup.stat().st_ino == old_inode and not db.exists()

    path = rebuild._automatic_state_path(db)
    path.write_bytes(b'{"failures":')
    for _ in range(2):
        recovery = rebuild.recover_interrupted_shadow_rebuild(db, switch_only=True)
        assert recovery["outcome"] == "recovery_pending", recovery
        assert recovery["error_type"] == "JSONDecodeError"
        assert db.stat().st_ino == old_inode and not backup.exists()
        assert _facts(db) == expected

    path.unlink()
    assert rebuild.recover_interrupted_shadow_rebuild(db, switch_only=True)["outcome"] == "not_started_cleaned"
    state = json.loads(path.read_bytes())
    assert (state["failures"], state["next_attempt_at"]) == (1, 1010)
    _assert_clean(store)


def test_automatic_shadow_preflight_keeps_source_untouched(legacy_store, monkeypatch, tmp_path):
    store = legacy_store
    _add_free_pages(store)
    old_inode = store.db_path.stat().st_ino
    assert _automatic_call(store)["reason"] == "shadow_background_below_size"
    assert _automatic_call(store, is_idle=lambda: False)["reason"] == "shadow_foreground_active"
    assert _automatic_call(store, deadline=0)["reason"] == "shadow_background_budget_exhausted"
    parent_alias = tmp_path / "aliased-parent"
    parent_alias.symlink_to(store.db_path.parent, target_is_directory=True)
    result = rebuild.automatic_shadow_rebuild_step(
        parent_alias / store.db_path.name, min_free_page_ratio=0.01,
        deadline=rebuild.time.monotonic() + 30, is_idle=lambda: True, fence_window_seconds=2,
    )
    assert result["reason"] == "shadow_background_path_unavailable"
    monkeypatch.setattr(rebuild, "SHADOW_REBUILD_AUTO_MIN_FILE_BYTES", 0)
    assert _automatic_call(store, files_dir=tmp_path / "external")["reason"] == "shadow_background_files_scope_unverified"
    assert _automatic_call(store, files_dir=parent_alias, owner_root=tmp_path)["reason"] == "shadow_background_path_unavailable"
    assert _automatic_call(store, min_free_page_ratio=1)["reason"] == "shadow_background_below_free_page_ratio"
    disk = _automatic_call(store, disk_free_fn=lambda _: 0)
    charged = max(store.db_path.stat().st_size, disk["snapshot_live_bytes"]) + disk["wal_bytes"]
    assert (disk["reason"], disk["required_bytes"]) == (
        "insufficient_disk", (charged * 5 + 1) // 2 + rebuild.SHADOW_REBUILD_MIN_FREE_RESERVE_BYTES,
    )
    assert store.db_path.stat().st_ino == old_inode
    _assert_clean(store)


@pytest.mark.parametrize("foreground_returns", [False, True])
def test_automatic_vacuum_keeps_wal_readable_and_rechecks_idle(legacy_store, monkeypatch, foreground_returns):
    store = legacy_store
    db = store.db_path
    _add_free_pages(store)
    old_inode = db.stat().st_ino
    monkeypatch.setattr(rebuild, "SHADOW_REBUILD_AUTO_MIN_FILE_BYTES", 0)
    store._content_file("preview").write_text("preview retained when the body is absent", encoding="utf-8")
    vacuum_started = Event()
    read_finished = Event()
    open_db = rebuild._open
    notify = rebuild._notify

    def open_with_vacuum_observation(path, *, writable=False):
        conn = open_db(path, writable=writable)
        if path == db and not writable:
            def observe(statement):
                if statement.startswith("VACUUM INTO"):
                    vacuum_started.set()
                    read_finished.wait(5)
            conn.set_trace_callback(observe)
        return conn

    read_facts = []

    def read_during_build():
        if vacuum_started.wait(5):
            with readonly_sqlite_connection(db, stable_wal_snapshot=True) as reader:
                read_facts.append(reader.execute("SELECT title FROM records WHERE id='last'").fetchone()[0])
            read_finished.set()

    foreground = Event()

    def observe_phase(hook, phase):
        if phase == "after_verify" and foreground_returns:
            foreground.set()
        notify(hook, phase)

    monkeypatch.setattr(rebuild, "_open", open_with_vacuum_observation)
    monkeypatch.setattr(rebuild, "_notify", observe_phase)
    reader = Thread(target=read_during_build)
    reader.start()
    try:
        result = _automatic_call(store, is_idle=lambda: not foreground.is_set())
    finally:
        reader.join(timeout=6)
    assert not reader.is_alive()
    assert read_facts == ["last"]
    if foreground_returns:
        assert result["reason"] == "shadow_verified_candidate_deferred", result
        assert result["deferred_reason"] == "shadow_foreground_active" and result["candidate_retained"]
        assert db.stat().st_ino == old_inode
        assert not list(db.parent.glob(db.name + ".bak-*"))
        candidate, _ = rebuild._artifacts(db, rebuild._load(db))
        assert candidate.is_file()
        assert rebuild.recover_interrupted_shadow_rebuild(db)["outcome"] == "verified_candidate_pending"
        with monkeypatch.context() as context:
            context.setattr(rebuild, "_build", lambda *a, **kw: pytest.fail("verified snapshot was rebuilt"))
            resumed = _automatic_call(store)
        assert resumed["status"] == "switched", resumed
    else:
        assert result["status"] == "switched", result
        assert db.stat().st_ino != old_inode
        backup = Path(result["backup_path"])
        assert backup.stat().st_ino == old_inode
        with closing(sqlite3.connect(db)) as active, closing(sqlite3.connect(backup)) as original:
            assert active.execute("PRAGMA auto_vacuum").fetchone() == (2,)
            assert original.execute("PRAGMA auto_vacuum").fetchone() == (0,)
    _assert_clean(store)


def test_automatic_shadow_interrupts_sql_build_when_foreground_resumes(legacy_store, monkeypatch):
    store = legacy_store
    db = store.db_path
    _add_free_pages(store)
    old_inode = db.stat().st_ino
    expected = _facts(db)
    monkeypatch.setattr(rebuild, "SHADOW_REBUILD_AUTO_MIN_FILE_BYTES", 0)
    foreground = Event()
    open_db = rebuild._open

    def open_with_vacuum_observation(path, *, writable=False):
        conn = open_db(path, writable=writable)
        if path == db and not writable:
            def observe(statement):
                if statement.startswith("VACUUM INTO"):
                    foreground.set()
            conn.set_trace_callback(observe)
        return conn

    monkeypatch.setattr(rebuild, "_open", open_with_vacuum_observation)
    monkeypatch.setattr(rebuild, "SHADOW_REBUILD_SQL_PROGRESS_OP_COUNT", 1)
    result = _automatic_call(store, is_idle=lambda: not foreground.is_set())
    assert foreground.is_set()
    assert (result["reason"], result["phase"], result["performed"]) == ("shadow_foreground_active", "vacuum_into", False)
    assert json.loads(rebuild._automatic_state_path(db).read_bytes())["failures"] == 1
    assert db.stat().st_ino == old_inode
    assert _facts(db) == expected
    _assert_clean(store)


def test_switch_only_recovery_preserves_unpublished_build(legacy_store):
    db = legacy_store.db_path

    class SimulatedCrash(Exception):
        pass

    def crash_after_build(phase):
        if phase == "after_vacuum_into":
            raise SimulatedCrash

    no_journal = rebuild.recover_interrupted_shadow_rebuild(db, switch_only=True, deadline=0)
    assert no_journal["outcome"] == "no_pending_rebuild"
    assert not list(db.parent.glob(db.name + ".rebuild-control*"))
    with pytest.raises(SimulatedCrash):
        _run(legacy_store, phase_hook=crash_after_build)
    shadow, _ = rebuild._artifacts(db, rebuild._load(db))
    refused = rebuild.recover_interrupted_shadow_rebuild(
        db, switch_only=True, deadline=rebuild.time.monotonic() + 1,
    )
    assert refused["reason"] == "shadow_build_not_switching"
    assert shadow.exists() and rebuild._journal(db).exists()
    assert rebuild.recover_interrupted_shadow_rebuild(db)["recovered"]
    _assert_clean(legacy_store)



@pytest.mark.parametrize("shape", ["aligned", "old_rowid", "missing_tree", "file_written_before_sql"])
@pytest.mark.parametrize("entry", ["automatic", "explicit"])
def test_shadow_preserves_exact_indexed_text_when_original_body_is_missing(legacy_store, monkeypatch, shape, entry):
    store = legacy_store
    db = store.db_path
    _add_free_pages(store)
    hidden_term = "unindexedbythepreview"
    full_text = ("visible text " * 1500) + hidden_term
    record = store.upsert_record(source_type="fixture", source_id="preview", record_id="preview",
                                 title="preview", content=full_text)
    body_path = store._resolve_content_path(record.content_path)
    if shape == "old_rowid":
        with closing(sqlite3.connect(db)) as conn, conn:
            old = conn.execute("SELECT id,title,content FROM records_fts WHERE id='preview'").fetchone()
            conn.execute("DELETE FROM records_fts WHERE id='preview'")
            conn.execute("INSERT INTO records_fts(rowid,id,title,content) VALUES(12345,?,?,?)", old)
            conn.execute("UPDATE metadata SET value='false' WHERE key=?", (FTS_ROWID_ALIGNED_KEY,))
        job = store.rebuild_fts_step(max_rows=1, max_ms=5000, start_new=True)
        downgrade = store.prepare_fts_downgrade_step(
            target="1203", target_schema_fingerprint=_local_schema_fingerprint(True),
            expected_job_id=job["job_id"], max_rows=32,
        )
        assert downgrade["ready"], downgrade
    if shape == "missing_tree":
        store.files_dir.rename(store.files_dir.with_name("inaccessible-files"))
    elif shape == "file_written_before_sql":
        body_path.write_text("speculativebodynevercommitted", encoding="utf-8")
    else:
        body_path.unlink()

    def raw(path):
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as conn:
            assert hidden_term not in conn.execute("SELECT content_preview FROM records WHERE id='preview'").fetchone()[0]
            indexed = conn.execute("SELECT id,title,CAST(content AS BLOB) FROM records_fts ORDER BY id").fetchall()
            hits = conn.execute("SELECT id FROM records_fts WHERE records_fts MATCH ?", (hidden_term,)).fetchall()
            assert not conn.execute(
                "SELECT id FROM records_fts WHERE records_fts MATCH 'speculativebodynevercommitted'"
            ).fetchall()
            return indexed, hits

    before = raw(db)
    assert before[1] == [("preview",)]
    old_inode = db.stat().st_ino
    monkeypatch.setattr(rebuild, "SHADOW_REBUILD_AUTO_MIN_FILE_BYTES", 0)
    switched = _automatic_call(store) if entry == "automatic" else _run(store)
    assert switched["status"] == "switched", switched
    backup = Path(switched["backup_path"])
    assert backup.stat().st_ino == old_inode and raw(backup) == raw(db) == before
    if shape == "old_rowid":
        with closing(sqlite3.connect(backup)) as old:
            assert old.execute(
                "SELECT count(*) FROM sqlite_master WHERE type='trigger' AND name GLOB 'maintenance_fts_*'"
            ).fetchone() == (5,)
    with closing(sqlite3.connect(db)) as conn:
        assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name GLOB 'shadow_source_*'").fetchone()
    _assert_clean(store)


@pytest.mark.parametrize("lost_index", ["missing", "contentless", "stale_body"])
def test_automatic_defers_only_when_no_original_text_or_hash_verified_preview(legacy_store, monkeypatch, lost_index):
    store = legacy_store
    db = store.db_path
    _add_free_pages(store)
    full_text = ("visible text " * 1500) + "onlyavailableinthefullbody"
    record = store.upsert_record(source_type="fixture", source_id="preview", record_id="preview",
                                 title="preview", content=full_text)
    body_path = store._resolve_content_path(record.content_path)
    if lost_index == "stale_body":
        body_path.write_text("uncommitted conflicting body", encoding="utf-8")
    else:
        body_path.unlink()
    with closing(sqlite3.connect(db)) as conn, conn:
        if lost_index in {"missing", "stale_body"}:
            conn.execute("DELETE FROM records_fts WHERE id='preview'")
        else:
            conn.execute("UPDATE records_fts SET content=NULL WHERE id='preview'")
    original = db.stat().st_ino
    monkeypatch.setattr(rebuild, "SHADOW_REBUILD_AUTO_MIN_FILE_BYTES", 0)
    result = _automatic_call(store)
    assert (result["reason"], result["performed"], result.get("phase")) == (
        "shadow_background_fts_body_missing", False, "converting",
    ), result
    assert db.stat().st_ino == original
    assert not list(db.parent.glob(db.name + ".bak-*"))
    assert rebuild._body_block_stamp(db).is_file()
    _assert_clean(store)
    backoff_until = rebuild._load_automatic_state(db)["next_attempt_at"]
    monkeypatch.setattr(rebuild.time, "time", lambda: backoff_until)
    with monkeypatch.context() as context:
        context.setattr(rebuild, "_build", lambda *a, **kw: pytest.fail("stable missing body restarted VACUUM"))
        assert _automatic_call(store)["body_block_reused"]
    body_path.write_text(full_text, encoding="utf-8")
    resumed = _automatic_call(store)
    assert resumed["status"] == "switched", resumed
    assert not rebuild._body_block_stamp(db).exists()


def test_contentless_old_fts_can_recover_exact_preview_when_source_hash_matches(legacy_store, monkeypatch):
    store = legacy_store
    db = store.db_path
    _add_free_pages(store)
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("UPDATE records_fts SET content=NULL WHERE id='preview'")
    monkeypatch.setattr(rebuild, "SHADOW_REBUILD_AUTO_MIN_FILE_BYTES", 0)
    result = _automatic_call(store)
    assert result["status"] == "switched", result
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT content FROM records_fts WHERE id='preview'").fetchone() == (
            "preview retained when the body is absent",
        )


def test_automatic_space_reserves_uncheckpointed_live_wal_pages(legacy_store, monkeypatch):
    db = legacy_store.db_path
    _add_free_pages(legacy_store)
    monkeypatch.setattr(rebuild, "SHADOW_REBUILD_AUTO_MIN_FILE_BYTES", 0)
    previous_size = db.stat().st_size
    with closing(sqlite3.connect(db)) as writer:
        writer.execute("PRAGMA wal_autocheckpoint=0")
        with writer:
            writer.execute("CREATE TABLE live_wal_pages (body BLOB)")
            writer.execute("INSERT INTO live_wal_pages VALUES (zeroblob(524288))")
            writer.execute("CREATE TABLE free_wal_pages (body BLOB)")
            writer.execute("INSERT INTO free_wal_pages VALUES (zeroblob(524288))")
            writer.execute("DROP TABLE free_wal_pages")
        legacy_reserve = (previous_size * 5 + 1) // 2 + rebuild.SHADOW_REBUILD_MIN_FREE_RESERVE_BYTES
        result = _automatic_call(legacy_store, disk_free_fn=lambda _: legacy_reserve)
        assert result["reason"] == "insufficient_disk"
        assert db.stat().st_size == previous_size
        assert result["snapshot_live_bytes"] > previous_size
        assert result["wal_bytes"] > 0
        assert result["required_bytes"] > legacy_reserve


def test_bounded_shadow_backup_prune_resumes_and_respects_idle_fence(legacy_store):
    store = legacy_store
    db = store.db_path
    switched = _run(store, backup_retention_days=0, now=1000)
    backup = Path(switched["backup_path"])
    budget = StorageLaneBudget(max_items=1, max_bytes=None, deadline=rebuild.time.monotonic()+30)
    cursor = {}
    with closing(sqlite3.connect(backup)) as reader:
        reader.execute("BEGIN")
        reader.execute("SELECT id FROM records LIMIT 1").fetchone()
        blocked, deferred = 0, 0
        for _ in range(60):
            page = rebuild.prune_expired_shadow_backups(db, now=2000, retention_days=0, budget=budget, cursor=cursor, directory_page=directory_page)
            assert page["items"] <= 1
            deferred += page["deferred"]
            blocked += page["removed"]
            cursor = page["cursor"]
            if page["complete"]:
                break
        assert deferred == 1 and not blocked
        assert backup.exists()
    refused = rebuild.prune_expired_shadow_backups(
        db, now=2000, retention_days=0, budget=budget, cursor={}, is_idle=lambda: False,
        directory_page=directory_page,
    )
    assert refused["removed"] == 0 and backup.exists()
    cursor = {}
    for _ in range(60):
        page = rebuild.prune_expired_shadow_backups(db, now=2000, retention_days=0, budget=budget, cursor=cursor, directory_page=directory_page)
        assert page["items"] <= 1
        if page["removed"]:
            break
        cursor = page["cursor"]
    else:
        pytest.fail("bounded traversal did not reach expired backup")
    assert not backup.exists()



@pytest.mark.parametrize("source_changed", [False, True])
def test_verified_shadow_fence_timeout_resumes_only_exact_source_generation(legacy_store, monkeypatch, source_changed):
    store = legacy_store
    db = store.db_path
    _add_free_pages(store)
    store._content_file("preview").write_text("preview retained when the body is absent", encoding="utf-8")
    old_inode = db.stat().st_ino
    monkeypatch.setattr(rebuild, "SHADOW_REBUILD_AUTO_MIN_FILE_BYTES", 0)
    original = rebuild.sqlite_connections_locked_out

    def timeout_before_rename(path):
        if path == db:
            raise BlockingIOError("deterministic native reader during switch")
        return original(path)

    with monkeypatch.context() as context:
        context.setattr(rebuild, "sqlite_connections_locked_out", timeout_before_rename)
        pending = _automatic_call(store, fence_window_seconds=0.05)
    assert pending["reason"] == "shadow_verified_candidate_deferred", pending
    assert pending["phase"] == "fenced_sync" and pending["candidate_retained"]
    state = rebuild._load(db)
    assert state["phase"] == "verified_ready"
    candidate, _ = rebuild._artifacts(db, state)
    verified_inode = candidate.stat().st_ino
    assert rebuild.recover_interrupted_shadow_rebuild(db)["outcome"] == "verified_candidate_pending"
    if source_changed:
        with rebuild.locked_json_path(rebuild._operation_lock(db)):
            del state["automatic_backoff"]
            rebuild._save(db, state, state["phase"])
        with closing(sqlite3.connect(db)) as writer, writer:
            writer.execute("UPDATE records SET title='new authority' WHERE id='last'")
    monkeypatch.setattr(rebuild, "_build", lambda *a, **kw: pytest.fail("resume rebuilt an already verified candidate"))
    resumed = _automatic_call(store)
    if source_changed:
        assert resumed["reason"] == "source_changed", resumed
        assert json.loads(rebuild._automatic_state_path(db).read_bytes())["failures"] == 1
        assert db.stat().st_ino == old_inode and not candidate.exists()
        with closing(sqlite3.connect(db)) as observer:
            assert observer.execute("SELECT title FROM records WHERE id='last'").fetchone() == ("new authority",)
    else:
        assert resumed["status"] == "switched", resumed
        assert db.stat().st_ino == verified_inode
        assert Path(resumed["backup_path"]).stat().st_ino == old_inode
    _assert_clean(store)


@pytest.mark.parametrize("stop", ["foreground", "hard_interrupt", "source_changed"])
def test_automatic_shadow_keeps_committed_fts_pages_on_interrupt(legacy_store, monkeypatch, stop):
    store = legacy_store
    db = store.db_path
    _add_free_pages(store)
    monkeypatch.setattr(rebuild, "SHADOW_REBUILD_AUTO_MIN_FILE_BYTES", 0)
    monkeypatch.setattr(rebuild, "STORAGE_LANE_SLICE_ENTRIES", 1)
    foreground = Event()
    index_page = rebuild._index_fts_page

    def interrupt_index(conn, records, after, window):
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
        assert conn.execute("PRAGMA cache_size").fetchone()[0] == -(rebuild.SHADOW_REBUILD_CACHE_BYTES // 1024)
        with monkeypatch.context() as context:
            if stop == "foreground" and after is not None:
                index_body = rebuild._shadow_fts_body

                def interrupt_during_batch(records, row, window):
                    content = index_body(records, row, window)
                    if row["id"] == "preview":
                        foreground.set()
                    return content

                context.setattr(rebuild, "STORAGE_LANE_SLICE_ENTRIES", 2)
                context.setattr(rebuild, "_shadow_fts_body", interrupt_during_batch)
            index_page(conn, records, after, window)
        if stop == "hard_interrupt":
            raise SimulatedCrash("after_fts_page")
        if stop == "source_changed":
            foreground.set()

    with monkeypatch.context() as context:
        context.setattr(rebuild, "_index_fts_page", interrupt_index)
        context.setattr(rebuild, "SHADOW_REBUILD_SQL_PROGRESS_OP_COUNT", 1)
        if stop == "hard_interrupt":
            with pytest.raises(SimulatedCrash, match="after_fts_page"):
                _automatic_call(store)
        else:
            pending = _automatic_call(store, is_idle=lambda: not foreground.is_set())
            assert pending["reason"] == "shadow_foreground_active" and pending["candidate_retained"]
    state = rebuild._load(db)
    assert state["phase"] == "converting"
    candidate, _ = rebuild._artifacts(db, state)
    candidate_inode = candidate.stat().st_ino
    assert not rebuild._side(candidate, "-wal").exists()
    with closing(sqlite3.connect(candidate)) as observer:
        assert observer.execute("SELECT id FROM records_fts").fetchall() == [("first",)]
    assert rebuild.recover_interrupted_shadow_rebuild(db)["outcome"] == "conversion_candidate_pending"

    if stop == "source_changed":
        with closing(sqlite3.connect(db)) as writer, writer:
            writer.execute("UPDATE records SET title='new source title' WHERE id='last'")

    monkeypatch.setattr(rebuild, "_build", lambda *a, **kw: pytest.fail("resume repeated the source snapshot"))
    resumed = _automatic_call(store)
    if stop == "source_changed":
        assert resumed["reason"] == "source_changed"
        with closing(sqlite3.connect(db)) as observer:
            assert observer.execute("SELECT title FROM records WHERE id='last'").fetchone() == ("new source title",)
    else:
        assert resumed["status"] == "switched", resumed
        assert db.stat().st_ino == candidate_inode
        with closing(sqlite3.connect(db)) as observer:
            assert observer.execute("PRAGMA auto_vacuum").fetchone() == (2,)
            assert observer.execute("PRAGMA journal_mode").fetchone() == ("wal",)
            assert observer.execute("PRAGMA integrity_check").fetchone() == ("ok",)
            assert observer.execute("SELECT id FROM records_fts ORDER BY rowid").fetchall() == [
                ("first",), ("last",), ("preview",),
            ]
            assert observer.execute("SELECT id FROM records_fts WHERE records_fts MATCH 'retained'").fetchall() == [
                ("preview",),
            ]
            assert observer.execute("SELECT name FROM sqlite_schema WHERE name GLOB 'shadow_source_*'").fetchall() == []
        with closing(sqlite3.connect(resumed["backup_path"])) as backup:
            assert backup.execute("PRAGMA auto_vacuum").fetchone() == (0,)
    _assert_clean(store)


def test_verified_shadow_resumes_when_only_persisted_device_numbers_change(legacy_store, monkeypatch):
    store = legacy_store
    db = store.db_path
    _add_free_pages(store)
    monkeypatch.setattr(rebuild, "SHADOW_REBUILD_AUTO_MIN_FILE_BYTES", 0)
    foreground = Event()
    notify = rebuild._notify

    def observe_phase(hook, phase):
        if phase == "after_verify":
            foreground.set()
        notify(hook, phase)

    monkeypatch.setattr(rebuild, "_notify", observe_phase)
    pending = _automatic_call(store, is_idle=lambda: not foreground.is_set())
    assert pending["reason"] == "shadow_verified_candidate_deferred", pending
    state = rebuild._load(db)
    proof = state["resume_proof"]
    for stamps in (proof["source_stamp"], proof["shadow_stamp"]):
        for stamp in stamps.values():
            if stamp is not None:
                stamp[0] += 1
    records = rebuild._OfflineRecords(db.parent, store.files_dir)
    prior_parts = [
        (name, (generation[0] + 1, *generation[1:]))
        for name, generation in rebuild._fts_directory_parts(records)
    ]
    proof["body_facts"] = rebuild._fts_directory(records, prior_parts)
    rebuild._save(db, state, "verified_ready")

    resumed = _automatic_call(store)
    assert resumed["status"] == "switched", resumed
    _assert_clean(store)


def test_verified_resume_rejects_candidate_changed_after_saved_stamp_check(legacy_store, monkeypatch):
    store = legacy_store
    db = store.db_path
    _add_free_pages(store)
    monkeypatch.setattr(rebuild, "SHADOW_REBUILD_AUTO_MIN_FILE_BYTES", 0)
    active = Event()
    notify = rebuild._notify

    def defer_switch(hook, phase):
        if phase == "after_verify":
            active.set()
        notify(hook, phase)

    monkeypatch.setattr(rebuild, "_notify", defer_switch)
    deferred = _automatic_call(store, is_idle=lambda: not active.is_set())
    assert deferred["reason"] == "shadow_verified_candidate_deferred"
    shadow, _ = rebuild._artifacts(db, rebuild._load(db))
    compare = rebuild._same_resume_stamp

    def mutate_after_match(path, current, saved):
        matches = compare(path, current, saved)
        if matches and path == shadow:
            with closing(sqlite3.connect(shadow)) as writer, writer:
                writer.execute("UPDATE records SET title='changed after verification' WHERE id='last'")
        return matches

    monkeypatch.setattr(rebuild, "_same_resume_stamp", mutate_after_match)
    refused = _automatic_call(store)
    assert refused["detail"] == "shadow_candidate_changed_after_verification", refused
    with closing(sqlite3.connect(db)) as original:
        assert original.execute("SELECT title FROM records WHERE id='last'").fetchone() == ("last",)
    _assert_clean(store)


def test_conversion_deferral_before_resume_check_keeps_prior_candidate_stamp(legacy_store, monkeypatch):
    store = legacy_store
    db = store.db_path
    _add_free_pages(store)
    monkeypatch.setattr(rebuild, "SHADOW_REBUILD_AUTO_MIN_FILE_BYTES", 0)
    active = Event()
    index = rebuild._index_fts_page

    def defer_conversion(*args):
        index(*args)
        active.set()

    with monkeypatch.context() as context:
        context.setattr(rebuild, "_index_fts_page", defer_conversion)
        deferred = _automatic_call(store, is_idle=lambda: not active.is_set())
    assert deferred["reason"] == "shadow_foreground_active" and deferred["candidate_retained"]
    state = rebuild._load(db)
    saved = state["conversion_proof"]["shadow_stamp"]
    shadow, _ = rebuild._artifacts(db, state)
    with closing(sqlite3.connect(shadow)) as writer, writer:
        writer.execute("UPDATE records SET title='changed during deferral' WHERE id='last'")
    assert rebuild._resume_file_stamp(shadow) != saved
    active.clear()
    resume = rebuild._resume_conversion

    def interrupt_before_resume_check(*args):
        active.set()
        return resume(*args)

    with monkeypatch.context() as context:
        context.setattr(rebuild, "_resume_conversion", interrupt_before_resume_check)
        deferred = _automatic_call(store, is_idle=lambda: not active.is_set())
    assert deferred["reason"] == "shadow_foreground_active" and deferred["candidate_retained"]
    assert rebuild._load(db)["conversion_proof"]["shadow_stamp"] == saved
    refused = _automatic_call(store)
    assert refused["reason"] == "source_changed", refused
    with closing(sqlite3.connect(db)) as original:
        assert original.execute("SELECT title FROM records WHERE id='last'").fetchone() == ("last",)
    _assert_clean(store)


def test_shadow_resumes_after_committed_fts_segment_merge(legacy_store, monkeypatch):
    store = legacy_store
    db = store.db_path
    for number in range(5):
        record_id = f"merge-{number}"
        store.upsert_record(source_type="fixture", source_id=record_id, title=record_id,
                            content=f"merge proof document {number}", record_id=record_id)
    _add_free_pages(store)
    monkeypatch.setattr(rebuild, "SHADOW_REBUILD_AUTO_MIN_FILE_BYTES", 0)
    monkeypatch.setattr(rebuild, "STORAGE_LANE_SLICE_ENTRIES", 1)
    active = Event()
    merge = rebuild._merge_fts_page
    merged_segments = []

    def interrupt_after_merge(conn, after):
        before = conn.execute("SELECT count(DISTINCT segid) FROM records_fts_idx").fetchone()[0]
        changes = conn.total_changes
        merge(conn, after)
        remaining = conn.execute("SELECT count(DISTINCT segid) FROM records_fts_idx").fetchone()[0]
        if remaining < before:
            assert conn.total_changes - changes >= 2
            merged_segments.append(remaining)
            active.set()

    with monkeypatch.context() as context:
        context.setattr(rebuild, "_merge_fts_page", interrupt_after_merge)
        interrupted = _automatic_call(store, is_idle=lambda: not active.is_set())
    assert interrupted["reason"] == "shadow_foreground_active" and interrupted["candidate_retained"], interrupted
    assert merged_segments
    candidate, _ = rebuild._artifacts(db, rebuild._load(db))
    candidate_inode = candidate.stat().st_ino
    with closing(sqlite3.connect(candidate)) as observer:
        assert observer.execute("SELECT count(DISTINCT segid) FROM records_fts_idx").fetchone() == (merged_segments[0],)
    monkeypatch.setattr(rebuild, "_build", lambda *a, **kw: pytest.fail("merge recovery repeated the source snapshot"))
    resumed = _automatic_call(store)
    assert resumed["status"] == "switched", resumed
    assert db.stat().st_ino == candidate_inode
    with closing(sqlite3.connect(db)) as published:
        assert dict(published.execute(
            "SELECT k,v FROM records_fts_config WHERE k IN ('automerge','crisismerge')"
        )) == {"automerge": 4, "crisismerge": 16}
        assert published.execute(
            "SELECT id FROM records_fts WHERE records_fts MATCH 'merge' ORDER BY id"
        ).fetchall() == [(f"merge-{number}",) for number in range(5)]
    _assert_clean(store)
