"""Gateway 派生投影的 SQLite 崩溃恢复与提交边界。"""

import json
import os
import sqlite3
import subprocess
import sys
import time
from contextlib import closing

import pytest

from agent_py_agent.agent.gateway_parts import recovery_pending_index as recovery
from agent_py_agent.agent.gateway_parts import request_active_index as active
from agent_py_agent.agent.gateway_parts import request_ready_index as ready
from agent_py_agent.agent.gateway_parts.request_ready_schema import initialize_ready_index
from agent_py_agent.agent.io.readonly_sqlite import ProjectionReadUnavailableError
from agent_py_agent.agent.io.sqlite_pool import discard_budgeted_writer
from agent_py_agent.agent.runtime_db.recovery_guard import (
    runtime_db_recovery_pending,
)
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.cli.prepare_runtime_db_rollback import main as rollback_main

KEPT_VIEW = False


@pytest.fixture(autouse=True)
def _legacy_projection_layout():
    with kept_files.writable_process_scope(False):
        yield


@pytest.mark.parametrize("database", ["request-ready.sqlite3", "recovery_pending.sqlite3"])
def test_expired_after_successful_write_keeps_the_transaction(tmp_path, monkeypatch, database):
    path = tmp_path / database
    expired = False

    def check(deadline):
        if deadline is not None and expired:
            raise BlockingIOError("local IO resource budget expired")

    monkeypatch.setattr(recovery, "check_io_deadline", check)
    with recovery.private_projection_connection(path, deadline=time.monotonic() + 10) as db:
        assert db.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        assert db.execute("PRAGMA synchronous").fetchone() == (1,)
        db.execute("CREATE TABLE projection (value INTEGER)")
        db.execute("INSERT INTO projection VALUES (1)")
        expired = True

    with recovery.private_projection_connection(path, read_only=True) as db:
        assert db.execute("SELECT value FROM projection").fetchall() == [(1,)]


def test_ready_publish_crossing_slice_keeps_row_and_retries_notification(tmp_path, monkeypatch):
    inbox = tmp_path / "requests" / "pending"
    inbox.mkdir(parents=True)
    request = inbox / "queued.json"
    request.write_text(json.dumps({
        "id": "queued", "kind": "ask", "status": "pending", "user_id": "user", "created_at": 1.0,
    }), encoding="utf-8")
    exhausted = False
    original_checkpoint = ready._write_ready_checkpoint

    def write_checkpoint(*args):
        nonlocal exhausted
        result = original_checkpoint(*args)
        exhausted = True
        return result

    def expired(budget):
        return exhausted and budget.deadline is not None

    monkeypatch.setattr(ready, "_write_ready_checkpoint", write_checkpoint)
    monkeypatch.setattr(ready._ReadyDeadline, "expired", expired)
    notifications = []
    assert ready.reconcile_ready_slice(
        inbox, deadline=time.monotonic() + 10, on_ready=lambda: notifications.append(True),
    )
    assert [path for path, _ in ready.select_ready_requests(inbox).candidates] == [request]
    assert notifications == []
    ready.reconcile_ready_slice(inbox, on_ready=lambda: notifications.append(True))
    assert notifications == [True]


@pytest.mark.parametrize("is_ready", [True, False], ids=["request-ready", "recovery-pending"])
def test_legacy_hot_journal_reports_extended_code_and_maintenance_recovers(tmp_path, is_ready):
    inbox = tmp_path / "requests" / "pending"
    index = recovery.RecoveryPendingIndex(tmp_path)
    if is_ready:
        inbox.mkdir(parents=True)
        path = ready._database(inbox)
        with closing(sqlite3.connect(path)) as db, db:
            initialize_ready_index(db)
    else:
        path = index.path
        index.begin("receipt", "committed")
        discard_budgeted_writer(path)

    with closing(sqlite3.connect(path)) as db, db:
        assert db.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",)
        db.execute("CREATE TABLE crash_probe (value BLOB)")
        db.execute("INSERT INTO crash_probe VALUES ('committed')")

    # Cache spill 确保在子进程退出前数据库已修改，SQLite 必须恢复原行。
    code = """
import os, sqlite3, sys
db = sqlite3.connect(sys.argv[1])
db.execute('PRAGMA cache_size=3')
db.execute('BEGIN IMMEDIATE')
db.execute("UPDATE crash_probe SET value='uncommitted'")
db.executemany('INSERT INTO crash_probe VALUES (?)', [(b'x' * 4096,)] * 100)
os._exit(0)
"""
    subprocess.run([sys.executable, "-c", code, os.fspath(path)], check=True, timeout=15)

    with pytest.raises(ProjectionReadUnavailableError) as caught:
        if is_ready:
            ready.select_ready_requests(inbox)
        else:
            index.page("receipt")
    error = caught.value
    assert (error.database, error.operation) == (path.name, "query")
    assert (error.sqlite_errorcode, error.sqlite_errorname) == (776, "SQLITE_READONLY_ROLLBACK")
    assert error.retryable and error.reason == "sqlite_hot_journal"
    assert path.with_name(path.name + "-journal").exists()

    if is_ready:
        ready.reconcile_ready_slice(inbox)
    else:
        index.refresh("receipt", tmp_path / "input_receipts")
        assert [key for key, _ in index.page("receipt")] == ["committed"]

    with recovery.private_projection_connection(path, read_only=True) as db:
        assert db.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        assert db.execute("SELECT value FROM crash_probe").fetchall() == [("committed",)]
    assert not path.with_name(path.name + "-journal").exists()


def test_legacy_read_lock_defers_wal_migration_until_next_slice(tmp_path):
    inbox = tmp_path / "requests" / "pending"
    inbox.mkdir(parents=True)
    path = ready._database(inbox)
    with closing(sqlite3.connect(path)) as reader:
        with reader:
            initialize_ready_index(reader)
        reader.execute("BEGIN")
        assert reader.execute("PRAGMA user_version").fetchone() == (3,)

        deferrals = []
        assert ready.reconcile_ready_slice(inbox, on_deferred=deferrals.append)
        assert len(deferrals) == 1 and deferrals[0].sqlite_errorcode == sqlite3.SQLITE_BUSY
        assert reader.execute("PRAGMA journal_mode").fetchone() == ("delete",)
        reader.rollback()

    ready.reconcile_ready_slice(inbox)
    with recovery.private_projection_connection(path, read_only=True) as db:
        assert db.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        assert db.execute("PRAGMA user_version").fetchone() == (3,)


def test_readiness_writer_never_replays_an_orphaned_wal_into_its_new_file(tmp_path):
    path = tmp_path / "request-ready.sqlite3"
    code = """
import os, sqlite3, sys
with sqlite3.connect(sys.argv[1]) as db:
    db.execute('PRAGMA journal_mode=WAL')
    db.execute('CREATE TABLE projection (value INTEGER)')
    db.execute('INSERT INTO projection VALUES (1)')
os._exit(0)
"""
    subprocess.run([sys.executable, "-c", code, os.fspath(path)], check=True, timeout=15)
    path.rename(tmp_path / "detached.sqlite3")
    leaves = [path.with_name(path.name + suffix) for suffix in ("-wal", "-shm")]
    before = [leaf.read_bytes() for leaf in leaves]
    with recovery.private_projection_connection(path) as db:
        assert db.execute("SELECT name FROM sqlite_master").fetchall() == []
    assert not runtime_db_recovery_pending(path)
    kept = [next(tmp_path.glob(f"{path.name}.damaged-*{suffix}")) for suffix in ("-wal", "-shm")]
    assert [leaf.read_bytes() for leaf in kept] == before


def _retire_cold_wal(path):
    discard_budgeted_writer(path)
    with path.open("rb") as db_file:
        db_file.seek(18)
        assert db_file.read(2) == b"\x02\x02"
    _assert_no_wal_sidecars(path)


def _assert_no_wal_sidecars(path):
    assert not path.with_name(path.name + "-wal").exists()
    assert not path.with_name(path.name + "-shm").exists()


def _projection_tree_snapshot(gateway):
    snapshot = {}
    for path in gateway.rglob("*"):
        info = path.stat()
        snapshot[path.relative_to(gateway)] = (
            info.st_ino, info.st_mode, info.st_mtime_ns, info.st_ctime_ns,
            path.read_bytes() if path.is_file() else None,
        )
    return snapshot


def test_cold_wal_projections_keep_ready_active_and_recovery_reads(tmp_path):
    inbox = tmp_path / "requests" / "pending"
    inbox.mkdir(parents=True)
    (inbox.parent / "processing").mkdir()
    request = inbox / "queued.json"
    payload = {"id": "queued", "kind": "ask", "status": "pending", "user_id": "user", "created_at": 1.0}
    request.write_text(json.dumps(payload), encoding="utf-8")
    ready.reconcile_ready_slice(inbox)
    for _ in range(10):
        if not active.reconcile_active_slice(inbox, wait=True):
            break
    else:
        pytest.fail("活动索引维护未收敛")
    ready_db = ready._database(inbox)
    shards = (active.active_request_shard(payload),)
    initial_frontiers = active.read_active_frontiers(inbox, shards)
    assert initial_frontiers is not None
    _retire_cold_wal(ready_db)

    directory_mode = tmp_path.stat().st_mode & 0o777
    tmp_path.chmod(0o500)
    try:
        assert [path for path, _ in ready.select_ready_requests(inbox).candidates] == [request]
        assert active.read_active_frontiers(inbox, shards) == initial_frontiers
        _assert_no_wal_sidecars(ready_db)
    finally:
        tmp_path.chmod(directory_mode)
    deferrals = []
    ready.reconcile_ready_slice(inbox, on_deferred=deferrals.append)
    assert deferrals == []
    assert [path for path, _ in ready.select_ready_requests(inbox).candidates] == [request]

    receipts = tmp_path / "input_receipts"
    receipts.mkdir()
    index = recovery.RecoveryPendingIndex(tmp_path)
    index.begin("receipt", "queued")
    _retire_cold_wal(index.path)
    assert [key for key, _ in index.page("receipt")] == ["queued"]
    _assert_no_wal_sidecars(index.path)
    (receipts / "discovered.json").write_text("{}", encoding="utf-8")
    index.refresh("receipt", receipts, force=True)
    _retire_cold_wal(index.path)
    assert [key for key, _ in index.page("receipt")] == ["discovered", "queued"]
    _assert_no_wal_sidecars(index.path)


def test_offline_rollback_converts_only_gateway_projections_and_retries_after_reader_closes(tmp_path, capsys):
    owner = tmp_path / "offline-owner"
    owner.mkdir(mode=0o700)
    RuntimeRepository(owner / "runtime.db")
    gateway = tmp_path / "offline-gateway"
    inbox = gateway / "requests" / "pending"
    inbox.mkdir(parents=True)
    ready_db = ready._database(inbox)
    ready.reconcile_ready_slice(inbox)
    _retire_cold_wal(ready_db)
    index = recovery.RecoveryPendingIndex(gateway)
    index.begin("receipt", "initial")
    _retire_cold_wal(index.path)

    # 另一个进程提交后直接退出，让新记录只保存在热 WAL 中。
    code = """
import os, sqlite3, sys
db = sqlite3.connect(sys.argv[1])
db.execute("PRAGMA wal_autocheckpoint=0")
db.execute("INSERT INTO entries VALUES ('receipt', 'committed-in-wal', 2, 1, 'missing')")
db.commit()
os._exit(0)
"""
    subprocess.run([sys.executable, "-c", code, os.fspath(index.path)], check=True, timeout=15)
    recovery_wal = index.path.with_name(index.path.name + "-wal")
    assert recovery_wal.stat().st_size > 32
    # 模拟热 WAL 缺 SHM，SQLite 普通只读连接也可能重建此侧车。
    index.path.with_name(index.path.name + "-shm").unlink(missing_ok=True)
    non_target = gateway / "other.sqlite3"
    with closing(sqlite3.connect(non_target)) as db:
        assert db.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)

    for invalid in (gateway / "missing", gateway / ".." / gateway.name):
        assert rollback_main(["--owner-home", str(owner), "--gateway-root", str(invalid), "--apply"]) == 2
        rejected = json.loads(capsys.readouterr().out)
        assert (rejected["error_code"], rejected["effect_outcome"]) == (
            "GATEWAY_ROLLBACK_ROOT_INVALID", "not_started",
        )

    args = ["--owner-home", str(owner), "--gateway-root", str(gateway)]
    snapshot = _projection_tree_snapshot(gateway)
    assert rollback_main(args) == 0
    receipt = json.loads(capsys.readouterr().out)
    assert (receipt["state"], receipt["effect_outcome"]) == ("preview", "not_started")
    for needle in (ready_db.name, index.path.name, "--apply"):
        assert needle in receipt["next_action"]
    assert _projection_tree_snapshot(gateway) == snapshot
    assert recovery_wal.stat().st_size > 32
    with ready_db.open("rb") as db_file:
        db_file.seek(18)
        assert db_file.read(2) == b"\x02\x02"

    # 持有原生热 WAL 只读事务时，前一个安全投影可完成，后一个必须拒绝。
    with closing(sqlite3.connect(index.path.as_uri() + "?mode=ro", uri=True)) as reader:
        reader.execute("BEGIN")
        assert reader.execute("SELECT COUNT(*) FROM entries").fetchone() == (2,)
        assert rollback_main([*args, "--apply"]) == 2
        receipt = json.loads(capsys.readouterr().out)
        assert (receipt["state"], receipt["effect_outcome"]) == ("refused", "partial")
        assert receipt["error_code"] == "GATEWAY_PROJECTION_ROLLBACK_BLOCKED"

    assert rollback_main([*args, "--apply"]) == 0
    assert json.loads(capsys.readouterr().out)["state"] == "ready"
    snapshot = _projection_tree_snapshot(gateway)
    assert rollback_main(args) == 0
    assert json.loads(capsys.readouterr().out)["state"] == "ready"
    assert _projection_tree_snapshot(gateway) == snapshot
    for path, query, expected in (
        (ready_db, "SELECT COUNT(*) FROM requests", (0,)),
        (index.path, "SELECT COUNT(*) FROM entries WHERE pending=1", (2,)),
    ):
        _assert_no_wal_sidecars(path)
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as old_reader:
            assert old_reader.execute("PRAGMA journal_mode").fetchone() == ("delete",)
            assert old_reader.execute(query).fetchone() == expected
        _assert_no_wal_sidecars(path)
    with closing(sqlite3.connect(non_target)) as db:
        assert db.execute("PRAGMA journal_mode").fetchone() == ("wal",)


@pytest.mark.parametrize("recovery_projection", [False, True])
def test_offline_rollback_preview_checks_default_gateway_and_refuses_recovery_intent(
    tmp_path, capsys, recovery_projection,
):
    owner = tmp_path / "offline-owner"
    owner.mkdir(mode=0o700)
    RuntimeRepository(owner / "runtime.db")
    gateway = owner / "workspace" / "runtime" / "services" / "gateway"
    ready_path = gateway / "request-ready.sqlite3"
    recovery_path = recovery.RecoveryPendingIndex(gateway).path
    target = recovery_path if recovery_projection else ready_path
    target.parent.mkdir(parents=True)
    args = ["--owner-home", str(owner)]

    with closing(sqlite3.connect(target)) as db:
        db.execute("CREATE TABLE projection (value INTEGER)")
        assert db.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
    snapshot = _projection_tree_snapshot(gateway)
    assert rollback_main(args) == 0
    receipt = json.loads(capsys.readouterr().out)
    assert (receipt["state"], receipt["effect_outcome"]) == ("preview", "not_started")
    assert target.name in receipt["next_action"]
    assert _projection_tree_snapshot(gateway) == snapshot

    # 恢复标记即使没有主库也必须阻止旧版就绪结论。
    target.unlink()
    target.with_name(target.name + ".recovery-intent.json").write_text("{}", encoding="utf-8")
    snapshot = _projection_tree_snapshot(gateway)
    assert rollback_main(args) == 2
    receipt = json.loads(capsys.readouterr().out)
    assert (receipt["state"], receipt["error_code"], receipt["effect_outcome"]) == (
        "refused", "GATEWAY_PROJECTION_ROLLBACK_BLOCKED", "not_started",
    )
    assert target.name in receipt["next_action"]
    assert "recovery_pending" in receipt["next_action"]
    assert _projection_tree_snapshot(gateway) == snapshot
