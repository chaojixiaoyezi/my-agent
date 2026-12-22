"""私有投影写租期、SQLite 容量与跨进程边界的真实往返。"""

import errno
import os
import sqlite3
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, suppress

import pytest

from agent_py_agent.agent.common import nofollow_fs
from agent_py_agent.agent.gateway_parts import recovery_pending_index as projection
from agent_py_agent.agent.io import readonly_sqlite, sqlite_pool
from agent_py_agent.tests.test_sqlite_scope_checkpoint_reset import (
    isolated_sqlite_cache as isolated_sqlite_cache,
)

_HAS_CHECKPOINT_CONTROL = hasattr(sqlite3.Connection, "setconfig") and hasattr(
    sqlite3, "SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE",
)


@pytest.fixture
def path(tmp_path, isolated_sqlite_cache):
    private = tmp_path / "projection"
    private.mkdir(mode=0o700)
    database = private / "writer.sqlite3"
    yield database
    sqlite_pool.invalidate(database)


@pytest.fixture
def opens(monkeypatch):
    original = projection.open_budgeted_sqlite
    connections = []

    def record(*args, **kwargs):
        connection = original(*args, **kwargs)
        connections.append(connection)
        return connection

    monkeypatch.setattr(projection, "open_budgeted_sqlite", record)
    return connections


def _append(path, value, **options):
    with projection.private_projection_connection(path, **options) as connection:
        connection.execute("CREATE TABLE IF NOT EXISTS facts(value)")
        connection.execute("INSERT INTO facts VALUES (?)", (value,))


def _rows(path):
    with closing(sqlite3.connect(path)) as connection:
        return connection.execute("SELECT value FROM facts ORDER BY value").fetchall()


def _assert_closed_and_unreserved(path, connections):
    assert connections
    assert all(sqlite_pool.physical_sqlite_close_confirmed(db) for db in connections)
    assert str(path) not in sqlite_pool.sqlite_health_snapshot()["by_db"]


def test_one_connect_and_no_redundant_chmod(path, opens, monkeypatch):
    path.touch()
    path.chmod(0o640)
    original = os.chmod
    repairs = []

    def observe(target, mode, **options):
        if target == path.name and options.get("dir_fd") is not None:
            repairs.append(mode)
        original(target, mode, **options)

    monkeypatch.setattr(projection.os, "chmod", observe)
    for value in range(100):
        _append(path, value)

    if _HAS_CHECKPOINT_CONTROL:
        assert len(opens) == 1
        row = sqlite_pool.sqlite_health_snapshot()["by_db"][str(path)]
        assert (row["reserved"], row["in_use"], row["idle"]) == (1, 0, 1)
    else:
        assert len(opens) == 100
        _assert_closed_and_unreserved(path, opens)
    assert repairs == [0o600]
    assert _rows(path) == [(value,) for value in range(100)]


def test_file_replacement_reopens_and_does_not_write_old_inode(path, opens):
    _append(path, 1)
    original = path.with_name("original.sqlite3")
    replacement = path.with_name("replacement.sqlite3")
    try:
        _append(replacement, 2)
    finally:
        sqlite_pool.invalidate(replacement)
    previous = opens[0]
    path.rename(original)
    replacement.rename(path)
    _append(path, 3)

    assert len(opens) == 3
    with pytest.raises(sqlite3.ProgrammingError):
        previous.execute("SELECT 1")
    assert _rows(original) == [(1,)]
    assert _rows(path) == [(2,), (3,)]


def test_retirement_returns_capacity_and_next_write_reopens(path, opens):
    _append(path, 1)
    retired = sqlite_pool.retire_idle_connections(
        path=path, now=time.monotonic() + sqlite_pool.SQLITE_POOL_IDLE_TIMEOUT_SECONDS + 1,
    )
    if _HAS_CHECKPOINT_CONTROL:
        assert retired >= 1
    else:
        assert retired == 0
        _assert_closed_and_unreserved(path, opens)
    assert str(path) not in sqlite_pool.sqlite_health_snapshot()["by_db"]
    with pytest.raises(sqlite3.ProgrammingError):
        opens[0].execute("SELECT 1")
    _append(path, 2)
    assert len(opens) == 2
    if not _HAS_CHECKPOINT_CONTROL:
        _assert_closed_and_unreserved(path, opens)
    assert _rows(path) == [(1,), (2,)]


def test_invalidate_during_lease_leaves_writer_open_until_commit(path, opens):
    _append(path, 1)
    entered = threading.Event()
    proceed = threading.Event()

    def writer():
        with projection.private_projection_connection(path) as connection:
            connection.execute("INSERT INTO facts VALUES (2)")
            assert sqlite_pool.thread_holds_sqlite_transaction()
            entered.set()
            assert proceed.wait(5)
            assert connection.execute("SELECT count(*) FROM facts").fetchone() == (2,)

    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(writer)
        try:
            assert entered.wait(5)
            if _HAS_CHECKPOINT_CONTROL:
                assert len(opens) == 1
            else:
                assert len(opens) == 2
                assert sqlite_pool.physical_sqlite_close_confirmed(opens[0])
                assert not sqlite_pool.physical_sqlite_close_confirmed(opens[1])
            assert not sqlite_pool.thread_holds_sqlite_transaction()
            sqlite_pool.retire_idle_connections(path=path, now=float("inf"))
            sqlite_pool.invalidate(path)
            assert sqlite_pool.sqlite_health_snapshot()["by_db"][str(path)]["in_use"] == 1
        finally:
            proceed.set()
        future.result(timeout=5)
    assert str(path) not in sqlite_pool.sqlite_health_snapshot()["by_db"]
    _append(path, 3)
    if _HAS_CHECKPOINT_CONTROL:
        assert len(opens) == 2
    else:
        assert len(opens) == 3
        _assert_closed_and_unreserved(path, opens)
    assert _rows(path) == [(1,), (2,), (3,)]


def test_threads_serialize_and_share_one_connection(path, opens):
    start = threading.Barrier(2)

    def write(value):
        start.wait(timeout=5)
        with projection.private_projection_connection(path) as connection:
            assert sqlite_pool.sqlite_health_snapshot()["by_db"][str(path)]["in_use"] == 1
            connection.execute("CREATE TABLE IF NOT EXISTS facts(value)")
            connection.execute("INSERT INTO facts VALUES (?)", (value,))
            return connection

    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(write, 1)
        second = executor.submit(write, 2)
        first_db, second_db = first.result(timeout=10), second.result(timeout=10)
        if _HAS_CHECKPOINT_CONTROL:
            assert first_db is second_db
        else:
            assert first_db is not second_db
    if _HAS_CHECKPOINT_CONTROL:
        assert len(opens) == 1
    else:
        assert len(opens) == 2
        _assert_closed_and_unreserved(path, opens)
    assert _rows(path) == [(1,), (2,)]


@pytest.mark.skipif(not hasattr(os, "fork"), reason="requires fork")
def test_fork_resets_writer_and_child_budget(path):
    program = """
import os, sqlite3, sys
from pathlib import Path
from agent_py_agent.agent.gateway_parts.recovery_pending_index import private_projection_connection as writer
from agent_py_agent.agent.io.sqlite_connection import TrackedSQLiteConnection
from agent_py_agent.agent.io.sqlite_pool import PooledSqlite, physical_sqlite_close_confirmed, sqlite_health_snapshot

path = Path(sys.argv[1])
caches_writer = sys.argv[2] == "cached"
with writer(path) as inherited:
    inherited.execute("CREATE TABLE facts(value)")
    inherited.execute("INSERT INTO facts VALUES (1)")

if not caches_writer:
    assert physical_sqlite_close_confirmed(inherited)
    # 原生短连接已归还；使用真实的独立缓存条目验证 fork 确实重置父进程账本。
    sentinel = path.with_name("sentinel.sqlite3")
    pool = PooledSqlite(sentinel, verify_open=lambda: sqlite3.connect(
        sentinel, check_same_thread=False, factory=TrackedSQLiteConnection,
    ), ensure_schema=lambda db: db.execute("CREATE TABLE IF NOT EXISTS sentinel(n)").close())
    with pool.checkout() as connection:
        assert connection.execute("SELECT 1").fetchone() == (1,)
    assert sqlite_health_snapshot()["by_db"][str(sentinel)]["idle"] == 1

pid = os.fork()
if pid == 0:
    try:
        assert str(path) not in sqlite_health_snapshot()["by_db"]
        if not caches_writer:
            assert str(sentinel) not in sqlite_health_snapshot()["by_db"]
        with writer(path) as child:
            assert child is not inherited
            assert sqlite_health_snapshot()["by_db"][str(path)]["in_use"] == 1
            child.execute("INSERT INTO facts VALUES (2)")
        if caches_writer:
            assert sqlite_health_snapshot()["by_db"][str(path)]["idle"] == 1
        else:
            assert physical_sqlite_close_confirmed(child)
            assert str(path) not in sqlite_health_snapshot()["by_db"]
    except BaseException:
        import traceback
        traceback.print_exc()
        os._exit(1)
    os._exit(0)
assert os.waitpid(pid, 0)[1] == 0
with writer(path) as parent:
    if caches_writer:
        assert parent is inherited
    else:
        assert parent is not inherited
        assert sqlite_health_snapshot()["by_db"][str(sentinel)]["idle"] == 1
    assert parent.execute("SELECT value FROM facts ORDER BY value").fetchall() == [(1,), (2,)]
if not caches_writer:
    assert physical_sqlite_close_confirmed(parent)
    assert str(path) not in sqlite_health_snapshot()["by_db"]
"""
    options = ["-X", "gil=0"] if not getattr(sys, "_is_gil_enabled", lambda: True)() else []
    lifecycle = "cached" if _HAS_CHECKPOINT_CONTROL else "short"
    result = subprocess.run([sys.executable, "-B", *options, "-c", program, str(path), lifecycle],
                            capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr


def test_permission_drift_is_rechecked_on_warm_writer(path, opens):
    _append(path, 1)
    path.parent.chmod(0o777)
    try:
        with pytest.raises(PermissionError, match="not a trusted directory"):
            _append(path, 2)
    finally:
        path.parent.chmod(0o700)
    assert len(opens) == 1
    assert _rows(path) == [(1,)]


@pytest.mark.parametrize("suffix", ["-journal", "-wal", "-shm"])
def test_sidecar_type_is_rechecked_on_warm_writer(path, opens, suffix):
    _append(path, 1)
    sidecar = path.with_name(path.name + suffix)
    sidecar.mkdir()
    try:
        with pytest.raises(ValueError, match="single-link regular file"):
            _append(path, 2)
    finally:
        sidecar.rmdir()
    assert len(opens) == 1
    assert _rows(path) == [(1,)]


def test_database_error_busy_and_borrowed_deadline_drop_writer(path, opens, monkeypatch):
    _append(path, 1)
    with pytest.raises(sqlite3.DatabaseError):
        with projection.private_projection_connection(path) as connection:
            connection.execute("INSERT INTO missing VALUES (2)")
    _append(path, 3)
    with closing(sqlite3.connect(path)) as competing:
        competing.execute("BEGIN IMMEDIATE")
        with pytest.raises(BlockingIOError, match="projection is busy"):
            _append(path, 4, blocking=False)
    _append(path, 5)
    before_expiry = len(opens)
    with pytest.raises(BlockingIOError, match="budget expired"):
        _append(path, 6, deadline=time.monotonic() - 1)
    assert len(opens) == before_expiry
    _append(path, 7)
    if _HAS_CHECKPOINT_CONTROL:
        assert len(opens) == 3
    else:
        assert len(opens) == 6
        _assert_closed_and_unreserved(path, opens)

    check_deadline = projection.check_io_deadline
    expired = threading.Event()

    def expire_after_borrow(deadline):
        check_deadline(time.monotonic() - 1 if expired.is_set() else deadline)

    monkeypatch.setattr(projection, "check_io_deadline", expire_after_borrow)
    with pytest.raises(BlockingIOError, match="budget expired"):
        with projection.private_projection_connection(path, deadline=time.monotonic() + 10) as connection:
            connection.execute("INSERT INTO facts VALUES (8)")
            expired.set()
    expired.clear()
    _append(path, 9)
    if _HAS_CHECKPOINT_CONTROL:
        assert len(opens) == 4
    else:
        assert len(opens) == 8
        _assert_closed_and_unreserved(path, opens)
    assert _rows(path) == [(1,), (3,), (5,), (7,), (9,)]


def test_warm_borrow_restores_durability_factory_and_timeout(path, opens):
    with projection.private_projection_connection(path, blocking=False) as connection:
        assert connection.execute("PRAGMA busy_timeout").fetchone()[0] == 0
        connection.execute("PRAGMA synchronous=NORMAL")
        connection.row_factory = sqlite3.Row
    with projection.private_projection_connection(path) as connection:
        assert connection.execute("PRAGMA synchronous").fetchone() == (2,)
        assert connection.execute("PRAGMA busy_timeout").fetchone() == (5000,)
    if _HAS_CHECKPOINT_CONTROL:
        assert len(opens) == 1
    else:
        assert len(opens) == 2 and opens[0] is not opens[1]
        _assert_closed_and_unreserved(path, opens)


def test_handled_sql_error_is_not_reused(path, opens):
    _append(path, 1)
    with projection.private_projection_connection(path) as connection:
        with suppress(sqlite3.DatabaseError):
            connection.execute("SELECT value FROM missing")
    _append(path, 2)
    if _HAS_CHECKPOINT_CONTROL:
        assert len(opens) == 2
    else:
        assert len(opens) == 3
        _assert_closed_and_unreserved(path, opens)
        assert _rows(path) == [(1,), (2,)]


def test_windows_without_dir_fd_keeps_existing_writer_refusal(path, opens, monkeypatch):
    _append(path, 1)
    monkeypatch.setattr(nofollow_fs, "_supports_dir_fd", lambda: False)
    monkeypatch.setattr(readonly_sqlite, "_OPEN_BY_DIR_FD", False)
    with pytest.raises(OSError) as error:
        _append(path, 2)
    assert error.value.errno == errno.ENOTSUP
    assert len(opens) == 1
    assert _rows(path) == [(1,)]


def test_nonblocking_competitor_does_not_abort_cold_writer(path, monkeypatch):
    original = projection.open_budgeted_sqlite
    opening = threading.Event()
    proceed = threading.Event()

    def pause(*args, **kwargs):
        opening.set()
        assert proceed.wait(5)
        return original(*args, **kwargs)

    monkeypatch.setattr(projection, "open_budgeted_sqlite", pause)
    with ThreadPoolExecutor(max_workers=1) as executor:
        granted = executor.submit(_append, path, 1)
        try:
            assert opening.wait(5)
            with pytest.raises(BlockingIOError):
                _append(path, 2, blocking=False)
        finally:
            proceed.set()
        granted.result(timeout=5)
    assert _rows(path) == [(1,)]


def test_wal_survives_commit_until_writer_retires(path, opens):
    wal = path.with_name(path.name + "-wal")
    with projection.private_projection_connection(path) as connection:
        assert connection.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        if not _HAS_CHECKPOINT_CONTROL:
            connection.execute("CREATE TABLE facts(value)")
            connection.execute("INSERT INTO facts VALUES (1)")
            connection.commit()
            assert wal.stat().st_size > 32
    if not _HAS_CHECKPOINT_CONTROL:
        _assert_closed_and_unreserved(path, opens)
        assert not wal.exists()
        assert _rows(path) == [(1,)]
        return
    _append(path, 1)
    assert wal.is_file()
    assert len(opens) == 1
    assert _rows(path) == [(1,)]
    sqlite_pool.retire_idle_connections(path=path, now=float("inf"))
    assert not wal.exists()


def _snapshot_sqlite_files(paths):
    # 用另一个进程读取原始侧车，测试自身不能释放当前进程 SQLite 的 POSIX 文件锁。
    program = """
from hashlib import sha256
from pathlib import Path
import sys

for given in sys.argv[1:]:
    path = Path(given)
    print(path.stat().st_ino, sha256(path.read_bytes()).hexdigest())
"""
    return subprocess.check_output([sys.executable, "-B", "-c", program, *map(str, paths)], timeout=15)


def _kept_family(path):
    """搬走留存的那一族：主库、WAL、SHM，按原来的先后。"""
    (main,) = {kept.name.removesuffix("-wal").removesuffix("-shm") for kept in path.parent.glob(f"{path.name}.damaged-*")}
    return [path.with_name(main + suffix) for suffix in ("", "-wal", "-shm")]


@pytest.mark.parametrize("retire_first", [False, True])
def test_main_replacement_with_live_wal_keeps_the_old_files_and_starts_a_new_one(path, opens, caplog, retire_first):
    from agent_py_agent.agent.runtime_db.recovery_guard import (
        RuntimeDatabaseRecoveryRequired,
        runtime_db_recovery_pending,
    )

    with projection.private_projection_connection(path) as connection:
        assert connection.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        connection.execute("CREATE TABLE facts(value)")
        connection.execute("INSERT INTO facts VALUES ('old')")

    replacement = path.with_name("replacement.sqlite3")
    with closing(sqlite3.connect(replacement)) as new, new:
        new.execute("CREATE TABLE facts(value)")
        new.execute("INSERT INTO facts VALUES ('new')")
    old = path.with_name("old.sqlite3")
    path.rename(old)
    replacement.rename(path)
    leaves = [path, path.with_name(path.name + "-wal"), path.with_name(path.name + "-shm")]
    if not _HAS_CHECKPOINT_CONTROL:
        # 原代已由最后一次关闭完成检查点。新主库不应继承原代行或残留侧车。
        _assert_closed_and_unreserved(path, opens)
        assert all(not sidecar.exists() for sidecar in leaves[1:])
        before = _snapshot_sqlite_files([old])
        if retire_first:
            assert sqlite_pool.retire_idle_connections(path=path, now=float("inf")) == 0
        for value in ("next-1", "next-2"):
            _append(path, value)
        assert len(opens) == 3
        _assert_closed_and_unreserved(path, opens)
        assert not runtime_db_recovery_pending(path)
        assert _snapshot_sqlite_files([old]) == before
        assert _rows(old) == [("old",)]
        assert _rows(path) == [("new",), ("next-1",), ("next-2",)]
        return
    before = _snapshot_sqlite_files(leaves)
    if retire_first:
        sqlite_pool.retire_idle_connections(path=path, now=float("inf"))
    else:
        # 借用时才发现混代：这一次拒绝并登记意图，文件还没动。
        with pytest.raises(RuntimeDatabaseRecoveryRequired) as error:
            _append(path, "unexpected")
        assert error.value.reason == "connection_generation_conflict"
        assert error.value.effect_outcome == "not_started"
    assert runtime_db_recovery_pending(path)
    assert _snapshot_sqlite_files(leaves) == before

    _append(path, "next")

    assert not runtime_db_recovery_pending(path)
    assert _rows(path) == [("next",)]
    kept = _kept_family(path)
    assert _snapshot_sqlite_files(kept) == before
    assert f"path={path} kept_as={kept[0].name} reason=connection_generation_conflict" in caplog.text
    assert len(opens) == 2
    with pytest.raises(sqlite3.ProgrammingError):
        opens[0].execute("SELECT 1")
    with closing(sqlite3.connect(kept[0].as_uri() + "?mode=ro&immutable=1", uri=True)) as new:
        # 只核新主库字节，绝不把仍属旧库的 WAL 交给 SQLite 重放。
        assert new.execute("SELECT value FROM facts").fetchall() == [("new",)]


def _seed_uncheckpointed_native_wal(path):
    # 用原生 SQLite 留下已提交但未检查点的 WAL，模拟主库移走后仍在原路径的真实侧车。
    program = """
import os, sqlite3, sys

db = sqlite3.connect(sys.argv[1])
assert db.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
db.execute("CREATE TABLE facts(value)")
db.execute("INSERT INTO facts VALUES ('old')")
db.commit()
os._exit(0)
"""
    subprocess.run([sys.executable, "-B", "-c", program, str(path)], check=True, timeout=15)


@pytest.mark.parametrize("left_by_earlier_process", [None, "connection_generation_conflict", "sqlite_structural_error"])
def test_main_file_deleted_by_hand_is_replaced_by_a_new_one(path, caplog, left_by_earlier_process):
    from agent_py_agent.agent.runtime_db.recovery_guard import (
        request_runtime_db_recovery,
        runtime_db_recovery_pending,
    )

    _seed_uncheckpointed_native_wal(path)
    path.unlink()
    sidecars = [path.with_name(path.name + suffix) for suffix in ("-wal", "-shm")]
    before = _snapshot_sqlite_files(sidecars)
    if left_by_earlier_process:
        request_runtime_db_recovery(path, reason=left_by_earlier_process)

    _append(path, "next")

    assert _rows(path) == [("next",)]
    assert not runtime_db_recovery_pending(path)
    kept = _kept_family(path)
    assert not kept[0].exists() and _snapshot_sqlite_files(kept[1:]) == before
    reason = left_by_earlier_process or "connection_generation_conflict"
    assert f"GATEWAY_PROJECTION_SET_ASIDE path={path} kept_as={kept[0].name} reason={reason}" in caplog.text


@pytest.mark.parametrize("reason", [None, "storage_migration"])
def test_intent_of_an_offline_recovery_is_left_alone(path, reason):
    from agent_py_agent.agent.runtime_db.recovery_guard import (
        RuntimeDatabaseRecoveryRequired,
        request_runtime_db_recovery,
        runtime_db_recovery_pending,
    )

    _seed_uncheckpointed_native_wal(path)
    request_runtime_db_recovery(path, reason=reason)
    leaves = [path.with_name(path.name + suffix) for suffix in ("", "-wal", "-shm")]
    before = _snapshot_sqlite_files(leaves)

    with pytest.raises(RuntimeDatabaseRecoveryRequired):
        _append(path, "unexpected")
    with pytest.raises(readonly_sqlite.ProjectionReadUnavailableError, match="recovery_pending"):
        with projection.private_projection_connection(path, read_only=True):
            pytest.fail("别人的恢复还没结束，不能读")

    assert runtime_db_recovery_pending(path)
    assert _snapshot_sqlite_files(leaves) == before


def test_files_stay_in_place_while_a_reader_holds_the_generation(path):
    from agent_py_agent.agent.runtime_db.recovery_guard import (
        request_runtime_db_recovery,
        runtime_db_generation_guard,
        runtime_db_recovery_pending,
    )

    _seed_uncheckpointed_native_wal(path)
    leaves = [path.with_name(path.name + suffix) for suffix in ("", "-wal", "-shm")]
    before = _snapshot_sqlite_files(leaves)
    with runtime_db_generation_guard(path):
        request_runtime_db_recovery(path, reason="connection_generation_conflict")
        with pytest.raises(BlockingIOError):
            _append(path, "unexpected")
        assert runtime_db_recovery_pending(path)
        assert _snapshot_sqlite_files(leaves) == before

    _append(path, "next")
    assert _rows(path) == [("next",)]
    assert _snapshot_sqlite_files(_kept_family(path)) == before


def test_writer_cannot_reopen_during_stale_wal_retirement(path, opens, monkeypatch):
    from agent_py_agent.agent.runtime_db.recovery_guard import (
        RuntimeDatabaseRecoveryRequired,
        runtime_db_recovery_pending,
    )

    old = path.with_name("old.sqlite3")
    if _HAS_CHECKPOINT_CONTROL:
        with projection.private_projection_connection(path) as connection:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("CREATE TABLE facts(value)")
            connection.execute("INSERT INTO facts VALUES ('old')")
        replacement = path.with_name("replacement.sqlite3")
        with closing(sqlite3.connect(replacement)) as new, new:
            new.execute("CREATE TABLE facts(value)")
            new.execute("INSERT INTO facts VALUES ('new')")
        path.rename(old)
        replacement.rename(path)
    else:
        _seed_uncheckpointed_native_wal(path)
        path.rename(old)
    sidecars = [path.with_name(path.name + suffix) for suffix in ("-wal", "-shm")]
    before = _snapshot_sqlite_files(sidecars)

    original = projection._request_projection_generation_review
    preparing = threading.Event()
    proceed = threading.Event()

    def pause(candidate):
        preparing.set()
        assert proceed.wait(5)
        original(candidate)

    monkeypatch.setattr(projection, "_request_projection_generation_review", pause)
    with ThreadPoolExecutor(max_workers=1) as executor:
        if _HAS_CHECKPOINT_CONTROL:
            first = executor.submit(sqlite_pool.retire_idle_connections, path=path, now=float("inf"))
        else:
            first = executor.submit(_append, path, "first")
        try:
            assert preparing.wait(5)
            if _HAS_CHECKPOINT_CONTROL:
                # 旧连接还没退完：拒绝这一次，谁的文件都不动。
                with pytest.raises(RuntimeDatabaseRecoveryRequired) as error:
                    _append(path, "unexpected")
                assert error.value.effect_outcome == "not_started"
                assert len(opens) == 1
                assert path.exists() and _snapshot_sqlite_files(sidecars) == before
            else:
                with pytest.raises(BlockingIOError):
                    _append(path, "unexpected", blocking=False)
                assert not opens and not path.exists()
        finally:
            proceed.set()
        if _HAS_CHECKPOINT_CONTROL:
            assert first.result(timeout=5) >= 1
        else:
            first.result(timeout=5)

    _append(path, "next")
    assert not runtime_db_recovery_pending(path)
    assert _rows(path) == ([("next",)] if _HAS_CHECKPOINT_CONTROL else [("first",), ("next",)])
    kept = _kept_family(path)
    assert _snapshot_sqlite_files(kept[1:]) == before
    if _HAS_CHECKPOINT_CONTROL:
        assert len(opens) == 2
        with closing(sqlite3.connect(kept[0].as_uri() + "?mode=ro&immutable=1", uri=True)) as new:
            assert new.execute("SELECT value FROM facts").fetchall() == [("new",)]


@pytest.mark.parametrize("old_mode", ["wal", "delete"])
def test_full_generation_replacement_reopens_only_with_old_wal_identity_proof(path, opens, old_mode):
    from agent_py_agent.agent.runtime_db.recovery_guard import (
        RuntimeDatabaseRecoveryRequired,
        runtime_db_recovery_pending,
    )

    with projection.private_projection_connection(path) as connection:
        assert connection.execute(f"PRAGMA journal_mode={old_mode}").fetchone() == (old_mode,)
        connection.execute("CREATE TABLE facts(value)")
        connection.execute("INSERT INTO facts VALUES ('old')")
    if not _HAS_CHECKPOINT_CONTROL:
        _assert_closed_and_unreserved(path, opens)
        assert not path.with_name(path.name + "-wal").exists()
        assert not path.with_name(path.name + "-shm").exists()
    replacement = path.with_name("replacement.sqlite3")
    with closing(sqlite3.connect(replacement)) as new:
        assert new.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        with new:
            new.execute("CREATE TABLE facts(value)")
            new.execute("INSERT INTO facts VALUES ('new')")
        suffixes = ("", "-wal", "-shm")
        leaves = [path.with_name(path.name + suffix) for suffix in suffixes]
        for target, suffix in zip(leaves, suffixes, strict=True):
            if target.exists():
                target.rename(path.with_name("old.sqlite3" + suffix))
            replacement.with_name(replacement.name + suffix).rename(target)
        before = _snapshot_sqlite_files(leaves[:2])
        shm_identity = leaves[2].stat().st_ino

        if old_mode == "wal" or not _HAS_CHECKPOINT_CONTROL:
            with projection.private_projection_connection(path) as current:
                assert current.execute("SELECT value FROM facts").fetchall() == [("new",)]
            assert len(opens) == 2
            assert not runtime_db_recovery_pending(path)
            if not _HAS_CHECKPOINT_CONTROL:
                _assert_closed_and_unreserved(path, opens)
        else:
            # 没有旧 WAL/SHM 的身份事实，普通写者不能授予这份侧车代次。
            with pytest.raises(RuntimeDatabaseRecoveryRequired) as error:
                _append(path, "unexpected")
            assert error.value.effect_outcome == "not_started"
            assert len(opens) == 1
            assert runtime_db_recovery_pending(path)
            _append(path, "next")
            assert not runtime_db_recovery_pending(path)
            assert _rows(path) == [("next",)]
            leaves = _kept_family(path)
        assert _snapshot_sqlite_files(leaves[:2]) == before
        assert leaves[2].stat().st_ino == shm_identity
        assert new.execute("SELECT value FROM facts").fetchall() == [("new",)]
        with pytest.raises(sqlite3.ProgrammingError):
            opens[0].execute("SELECT 1")


def test_permission_denial_does_not_checkpoint_idle_wal(path, opens):
    with ExitStack() as readers:
        with projection.private_projection_connection(path) as connection:
            assert connection.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
            connection.execute("CREATE TABLE facts(value)")
            connection.execute("INSERT INTO facts VALUES (1)")
            if not _HAS_CHECKPOINT_CONTROL:
                # 活读事务让真实 WAL 在短写者关闭后仍可接受字节级检查。
                connection.commit()
                reader = readers.enter_context(closing(sqlite3.connect(path)))
                reader.execute("BEGIN")
                assert reader.execute("SELECT value FROM facts").fetchall() == [(1,)]
        if not _HAS_CHECKPOINT_CONTROL:
            _assert_closed_and_unreserved(path, opens)
        leaves = [path, path.with_name(path.name + "-wal"), path.with_name(path.name + "-shm")]
        before = _snapshot_sqlite_files(leaves)
        path.parent.chmod(0o777)
        try:
            with pytest.raises(PermissionError, match="not a trusted directory"):
                _append(path, 2)
        finally:
            path.parent.chmod(0o700)

        assert _snapshot_sqlite_files(leaves) == before
        with pytest.raises(sqlite3.ProgrammingError):
            opens[0].execute("SELECT 1")
        _append(path, 3)
        assert len(opens) == 2
        assert _rows(path) == [(1,), (3,)]
        if not _HAS_CHECKPOINT_CONTROL:
            assert reader.execute("SELECT value FROM facts").fetchall() == [(1,)]
            _assert_closed_and_unreserved(path, opens)


def test_no_safe_checkpoint_switch_uses_original_short_lifecycle(path, opens, monkeypatch):
    if _HAS_CHECKPOINT_CONTROL:
        monkeypatch.setattr(projection, "_set_projection_close_checkpoint", lambda db, *, disabled: False)
    _append(path, 1)
    _append(path, 2)
    assert len(opens) == 2
    assert all(sqlite_pool.physical_sqlite_close_confirmed(db) for db in opens)
    assert str(path) not in sqlite_pool.sqlite_health_snapshot()["by_db"]
    assert _rows(path) == [(1,), (2,)]
