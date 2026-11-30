"""私有投影写租期、SQLite 容量与跨进程边界的真实往返。"""

import errno
import os
import sqlite3
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, suppress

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
needs_checkpoint_control = pytest.mark.skipif(
    not _HAS_CHECKPOINT_CONTROL, reason="cached projection writers require SQLite close-checkpoint control",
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


@needs_checkpoint_control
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

    assert len(opens) == 1
    assert repairs == [0o600]
    assert _rows(path) == [(value,) for value in range(100)]

    row = sqlite_pool.sqlite_health_snapshot()["by_db"][str(path)]
    assert (row["reserved"], row["in_use"], row["idle"]) == (1, 0, 1)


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


@needs_checkpoint_control
def test_retirement_returns_capacity_and_next_write_reopens(path, opens):
    _append(path, 1)
    retired = sqlite_pool.retire_idle_connections(
        now=time.monotonic() + sqlite_pool.SQLITE_POOL_IDLE_TIMEOUT_SECONDS + 1,
    )
    assert retired >= 1
    assert str(path) not in sqlite_pool.sqlite_health_snapshot()["by_db"]
    with pytest.raises(sqlite3.ProgrammingError):
        opens[0].execute("SELECT 1")
    _append(path, 2)
    assert len(opens) == 2
    assert _rows(path) == [(1,), (2,)]


@needs_checkpoint_control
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
            assert len(opens) == 1
            assert not sqlite_pool.thread_holds_sqlite_transaction()
            sqlite_pool.retire_idle_connections(now=float("inf"))
            sqlite_pool.invalidate(path)
            assert sqlite_pool.sqlite_health_snapshot()["by_db"][str(path)]["in_use"] == 1
        finally:
            proceed.set()
        future.result(timeout=5)
    assert str(path) not in sqlite_pool.sqlite_health_snapshot()["by_db"]
    _append(path, 3)
    assert len(opens) == 2
    assert _rows(path) == [(1,), (2,), (3,)]


@needs_checkpoint_control
def test_threads_serialize_and_share_one_connection(path, opens):
    start = threading.Barrier(2)

    def write(value):
        start.wait(timeout=5)
        with projection.private_projection_connection(path) as connection:
            connection.execute("CREATE TABLE IF NOT EXISTS facts(value)")
            connection.execute("INSERT INTO facts VALUES (?)", (value,))
            return connection

    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(write, 1)
        second = executor.submit(write, 2)
        assert first.result(timeout=10) is second.result(timeout=10)
    assert len(opens) == 1
    assert _rows(path) == [(1,), (2,)]


@pytest.mark.skipif(not hasattr(os, "fork"), reason="requires fork")
@needs_checkpoint_control
def test_fork_resets_writer_and_child_budget(path):
    program = """
import os, sys
from pathlib import Path
from agent_py_agent.agent.gateway_parts.recovery_pending_index import private_projection_connection as writer
from agent_py_agent.agent.io.sqlite_pool import sqlite_health_snapshot

path = Path(sys.argv[1])
with writer(path) as inherited:
    inherited.execute("CREATE TABLE facts(value)")
    inherited.execute("INSERT INTO facts VALUES (1)")

pid = os.fork()
if pid == 0:
    try:
        assert str(path) not in sqlite_health_snapshot()["by_db"]
        with writer(path) as child:
            assert child is not inherited
            child.execute("INSERT INTO facts VALUES (2)")
        assert sqlite_health_snapshot()["by_db"][str(path)]["idle"] == 1
    except BaseException:
        import traceback
        traceback.print_exc()
        os._exit(1)
    os._exit(0)
assert os.waitpid(pid, 0)[1] == 0
with writer(path) as parent:
    assert parent is inherited
    assert parent.execute("SELECT value FROM facts ORDER BY value").fetchall() == [(1,), (2,)]
"""
    options = ["-X", "gil=0"] if not getattr(sys, "_is_gil_enabled", lambda: True)() else []
    result = subprocess.run([sys.executable, "-B", *options, "-c", program, str(path)],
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


@needs_checkpoint_control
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
    with pytest.raises(BlockingIOError, match="budget expired"):
        _append(path, 6, deadline=time.monotonic() - 1)
    _append(path, 7)
    assert len(opens) == 3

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
    assert len(opens) == 4
    assert _rows(path) == [(1,), (3,), (5,), (7,), (9,)]


@needs_checkpoint_control
def test_warm_borrow_restores_durability_factory_and_timeout(path, opens):
    with projection.private_projection_connection(path, blocking=False) as connection:
        assert connection.execute("PRAGMA busy_timeout").fetchone()[0] == 0
        connection.execute("PRAGMA synchronous=NORMAL")
        connection.row_factory = sqlite3.Row
    with projection.private_projection_connection(path) as connection:
        assert connection.execute("PRAGMA synchronous").fetchone() == (2,)
        assert connection.execute("PRAGMA busy_timeout").fetchone() == (5000,)
    assert len(opens) == 1


@needs_checkpoint_control
def test_handled_sql_error_is_not_reused(path, opens):
    _append(path, 1)
    with projection.private_projection_connection(path) as connection:
        with suppress(sqlite3.DatabaseError):
            connection.execute("SELECT value FROM missing")
    _append(path, 2)
    assert len(opens) == 2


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


@needs_checkpoint_control
def test_wal_survives_commit_until_writer_retires(path, opens):
    with projection.private_projection_connection(path) as connection:
        assert connection.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
    _append(path, 1)
    wal = path.with_name(path.name + "-wal")
    assert wal.is_file()
    assert len(opens) == 1
    assert _rows(path) == [(1,)]
    sqlite_pool.retire_idle_connections(now=float("inf"))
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


@pytest.mark.parametrize("retire_first", [False, True])
@needs_checkpoint_control
def test_main_replacement_with_live_wal_fails_closed_on_every_retry(path, opens, retire_first):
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
    before = _snapshot_sqlite_files(leaves)
    if retire_first:
        sqlite_pool.retire_idle_connections(now=float("inf"))

    for _ in range(2):
        with pytest.raises(RuntimeDatabaseRecoveryRequired) as error:
            _append(path, "unexpected")
        assert error.value.reason == "connection_generation_conflict"
        assert error.value.effect_outcome == "not_started"
        assert error.value.retryable is False
    assert _snapshot_sqlite_files(leaves) == before

    assert runtime_db_recovery_pending(path)
    assert len(opens) == 1
    with pytest.raises(sqlite3.ProgrammingError):
        opens[0].execute("SELECT 1")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as new:
        # 只核新主库字节，绝不把仍属旧库的 WAL 交给 SQLite 重放。
        assert new.execute("SELECT value FROM facts").fetchall() == [("new",)]


@needs_checkpoint_control
def test_writer_cannot_reopen_during_stale_wal_retirement(path, opens, monkeypatch):
    from agent_py_agent.agent.runtime_db.recovery_guard import RuntimeDatabaseRecoveryRequired

    with projection.private_projection_connection(path) as connection:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("CREATE TABLE facts(value)")
        connection.execute("INSERT INTO facts VALUES ('old')")
    replacement = path.with_name("replacement.sqlite3")
    with closing(sqlite3.connect(replacement)) as new, new:
        new.execute("CREATE TABLE facts(value)")
        new.execute("INSERT INTO facts VALUES ('new')")
    path.rename(path.with_name("old.sqlite3"))
    replacement.rename(path)

    original = projection._request_projection_generation_review
    preparing = threading.Event()
    proceed = threading.Event()

    def pause(candidate):
        preparing.set()
        assert proceed.wait(5)
        original(candidate)

    monkeypatch.setattr(projection, "_request_projection_generation_review", pause)
    with ThreadPoolExecutor(max_workers=1) as executor:
        retired = executor.submit(sqlite_pool.retire_idle_connections, now=float("inf"))
        try:
            assert preparing.wait(5)
            with pytest.raises(RuntimeDatabaseRecoveryRequired) as error:
                _append(path, "unexpected")
            assert error.value.effect_outcome == "not_started"
            assert len(opens) == 1
        finally:
            proceed.set()
        assert retired.result(timeout=5) >= 1

    with pytest.raises(RuntimeDatabaseRecoveryRequired):
        _append(path, "unexpected")
    assert len(opens) == 1
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as new:
        assert new.execute("SELECT value FROM facts").fetchall() == [("new",)]


@pytest.mark.parametrize("old_mode", ["wal", pytest.param("delete", marks=needs_checkpoint_control)])
def test_full_generation_replacement_reopens_only_with_old_wal_identity_proof(path, opens, old_mode):
    from agent_py_agent.agent.runtime_db.recovery_guard import (
        RuntimeDatabaseRecoveryRequired,
        runtime_db_recovery_pending,
    )

    with projection.private_projection_connection(path) as connection:
        assert connection.execute(f"PRAGMA journal_mode={old_mode}").fetchone() == (old_mode,)
        connection.execute("CREATE TABLE facts(value)")
        connection.execute("INSERT INTO facts VALUES ('old')")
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

        if old_mode == "wal":
            with projection.private_projection_connection(path) as current:
                assert current.execute("SELECT value FROM facts").fetchall() == [("new",)]
            assert len(opens) == 2
            assert not runtime_db_recovery_pending(path)
        else:
            # 没有旧 WAL/SHM 的身份事实，普通写者不能授予这份侧车代次。
            with pytest.raises(RuntimeDatabaseRecoveryRequired) as error:
                _append(path, "unexpected")
            assert error.value.effect_outcome == "not_started"
            assert len(opens) == 1
            assert runtime_db_recovery_pending(path)
        assert _snapshot_sqlite_files(leaves[:2]) == before
        assert leaves[2].stat().st_ino == shm_identity
        assert new.execute("SELECT value FROM facts").fetchall() == [("new",)]
        with pytest.raises(sqlite3.ProgrammingError):
            opens[0].execute("SELECT 1")


@needs_checkpoint_control
def test_permission_denial_does_not_checkpoint_idle_wal(path, opens):
    with projection.private_projection_connection(path) as connection:
        assert connection.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        connection.execute("CREATE TABLE facts(value)")
        connection.execute("INSERT INTO facts VALUES (1)")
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


def test_no_safe_checkpoint_switch_uses_original_short_lifecycle(path, opens, monkeypatch):
    if _HAS_CHECKPOINT_CONTROL:
        monkeypatch.setattr(projection, "_set_projection_close_checkpoint", lambda db, *, disabled: False)
    _append(path, 1)
    _append(path, 2)
    assert len(opens) == 2
    assert all(sqlite_pool.physical_sqlite_close_confirmed(db) for db in opens)
    assert str(path) not in sqlite_pool.sqlite_health_snapshot()["by_db"]
    assert _rows(path) == [(1,), (2,)]
