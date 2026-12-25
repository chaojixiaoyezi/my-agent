"""Tests for fs-cut5: scoped_connection recovery check dedup, fast generation lock open, verified readonly join cache."""

from __future__ import annotations

import contextlib
import fcntl
import os
import select
import socket
import sqlite3
import tempfile
from pathlib import Path

import pytest

from agent_py_agent.agent.common.nofollow_fs import NoFollowPathError
from agent_py_agent.agent.io import sqlite_scope
from agent_py_agent.agent.io.sqlite_scope import scoped_connection, sqlite_connection_scope
from agent_py_agent.agent.runtime_db import recovery_guard
from agent_py_agent.agent.runtime_db.recovery_guard import (
    RuntimeDatabaseDeferred,
    request_runtime_db_recovery,
    runtime_db_generation_guard,
)
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository


class _OwnerReaders:
    """Thin readonly runtime.db join probe matching retired business_api_v13_readers.opens_table."""

    def __init__(
        self,
        home: Path,
        owner: str,
        store: object,
        repo: RuntimeRepository | None,
        *,
        probe_runtime_artifacts: bool = True,
    ) -> None:
        self.home, self.owner, self.store, self.repo = home, owner, store, repo
        self.runtime_artifacts = probe_runtime_artifacts and self.opens_table("artifact_records")

    def opens_table(self, table: str) -> bool:
        if self.repo is None or table not in {"tool_operations", "artifact_records"}:
            return False
        try:
            with self.repo._runtime_connection() as conn:
                conn.execute(
                    f"SELECT 1 FROM {table} x "
                    "JOIN agent_runs ar ON ar.agent_run_id=x.agent_run_id "
                    "JOIN task_runs tr ON tr.task_run_id=ar.task_run_id "
                    "JOIN tasks t ON t.task_id=tr.task_id LIMIT 0"
                )
            return True
        except (OSError, sqlite3.Error, ValueError):
            return False


def _owner_info(tmp_path: Path, kind: str) -> tuple[Path, str, Path]:
    agent_home = (tmp_path / "d1" / "d2" / "d3" / "d4" / "home").resolve()
    if kind == "local":
        owner_id = "local/main"
        owner_dir = agent_home / "owners" / "local" / "main"
    else:
        owner_id = "providers/feishu/users/ou_synth_cut5"
        owner_dir = agent_home / "owners" / "providers" / "feishu" / "users" / "ou_synth_cut5"
    owner_dir.mkdir(parents=True, exist_ok=True)
    current = tmp_path.resolve()
    for part in owner_dir.relative_to(current).parts:
        current = current / part
        current.chmod(0o700)
    return agent_home, owner_id, owner_dir


@pytest.mark.parametrize("owner_kind", ["local", "feishu"])
def test_same_answers_owner_readers_opens_table_and_scoped_connection(tmp_path: Path, owner_kind: str) -> None:
    agent_home, owner_id, owner_dir = _owner_info(tmp_path, owner_kind)
    db_path = owner_dir / "runtime.db"

    # Missing runtime.db returns False cleanly.
    ro_repo = RuntimeRepository(db_path, read_only=True)
    readers = _OwnerReaders(agent_home, owner_id, None, ro_repo, probe_runtime_artifacts=False)
    assert readers.opens_table("artifact_records") is False
    assert readers.opens_table("tool_operations") is False

    # Incomplete SQLite DB missing runtime join tables returns False.
    raw_conn = sqlite3.connect(str(db_path))
    try:
        raw_conn.execute("CREATE TABLE unrelated(id INTEGER)")
        raw_conn.commit()
    finally:
        raw_conn.close()
    assert readers.opens_table("artifact_records") is False
    db_path.unlink()

    # Full RuntimeRepository schema returns True for allowed join tables and False for unknown tables.
    RuntimeRepository(db_path)
    for _ in range(2):
        assert readers.opens_table("artifact_records") is True
        assert readers.opens_table("tool_operations") is True
        assert readers.opens_table("not_a_table") is False


def test_no_stale_answers_when_directory_replaced_by_symlink_or_new_inode(tmp_path: Path) -> None:
    agent_home, owner_id, owner_dir = _owner_info(tmp_path, "feishu")
    db_path = owner_dir / "runtime.db"
    RuntimeRepository(db_path)
    ro_repo = RuntimeRepository(db_path, read_only=True)
    readers = _OwnerReaders(agent_home, owner_id, None, ro_repo)
    assert readers.opens_table("artifact_records") is True
    assert readers.opens_table("tool_operations") is True

    # 1) Directory renamed and a new directory created in its place (new inode, no runtime.db yet) -> False!
    archived_owner = owner_dir.with_name("ou_synth_cut5_archived")
    owner_dir.rename(archived_owner)
    owner_dir.mkdir(mode=0o700)
    assert readers.opens_table("artifact_records") is False
    assert readers.opens_table("tool_operations") is False

    # Once a fresh RuntimeRepository is initialized in the new directory inode -> True again.
    RuntimeRepository(db_path)
    assert readers.opens_table("artifact_records") is True

    # 2) Directory replaced by a symlink to archived_owner (which HAS a valid runtime.db!) -> must refuse (False)!
    second_archive = owner_dir.with_name("ou_synth_cut5_v2")
    owner_dir.rename(second_archive)
    owner_dir.symlink_to(archived_owner)
    assert readers.opens_table("artifact_records") is False
    assert readers.opens_table("tool_operations") is False


def test_no_stale_answers_when_db_lock_or_wal_has_second_hard_link(tmp_path: Path) -> None:
    agent_home, owner_id, owner_dir = _owner_info(tmp_path, "local")
    db_path = owner_dir / "runtime.db"
    RuntimeRepository(db_path)
    ro_repo = RuntimeRepository(db_path, read_only=True)
    readers = _OwnerReaders(agent_home, owner_id, None, ro_repo)
    assert readers.opens_table("tool_operations") is True

    # 1) runtime.db given a second hard link (st_nlink == 2) -> False.
    db_link = owner_dir / "runtime.db.extra"
    os.link(db_path, db_link)
    try:
        assert readers.opens_table("tool_operations") is False
    finally:
        db_link.unlink()
    assert readers.opens_table("tool_operations") is True

    # 2) runtime.db.generation.lock given a second hard link (st_nlink == 2) -> opens_table False & guard refuses.
    gen_lock = owner_dir / "runtime.db.generation.lock"
    assert gen_lock.exists()
    lock_link = owner_dir / "gen.lock.extra"
    os.link(gen_lock, lock_link)
    try:
        assert readers.opens_table("tool_operations") is False
        with pytest.raises(NoFollowPathError):
            with runtime_db_generation_guard(db_path):
                pass
    finally:
        lock_link.unlink()
    assert readers.opens_table("tool_operations") is True

    # 3) runtime.db-wal given a second hard link while WAL sidecar exists -> False.
    holder = sqlite3.connect(str(db_path))
    try:
        holder.execute("PRAGMA journal_mode=WAL").fetchone()
        holder.execute("BEGIN IMMEDIATE")
        holder.execute("INSERT OR REPLACE INTO metadata(key, value) VALUES ('cut5_probe', '1')")
        holder.commit()
        wal_path = owner_dir / "runtime.db-wal"
        assert wal_path.exists()
        assert readers.opens_table("tool_operations") is True
        wal_link = owner_dir / "wal.extra"
        os.link(wal_path, wal_link)
        try:
            assert readers.opens_table("tool_operations") is False
        finally:
            wal_link.unlink()
    finally:
        holder.close()


def test_no_stale_answers_when_files_replaced_by_non_regular_files(tmp_path: Path) -> None:
    agent_home, owner_id, owner_dir = _owner_info(tmp_path, "feishu")
    db_path = owner_dir / "runtime.db"
    RuntimeRepository(db_path)
    ro_repo = RuntimeRepository(db_path, read_only=True)
    readers = _OwnerReaders(agent_home, owner_id, None, ro_repo)
    assert readers.opens_table("artifact_records") is True

    # 1) runtime.db replaced by symlink, directory, or FIFO -> opens_table returns False.
    saved_db = owner_dir / "saved_runtime.db"
    db_path.rename(saved_db)

    db_path.symlink_to(saved_db)
    assert readers.opens_table("artifact_records") is False
    db_path.unlink()

    db_path.mkdir()
    assert readers.opens_table("artifact_records") is False
    db_path.rmdir()

    os.mkfifo(db_path)
    assert readers.opens_table("artifact_records") is False
    db_path.unlink()

    saved_db.rename(db_path)
    assert readers.opens_table("artifact_records") is True

    # 2) .generation.lock replaced by symlink, directory, FIFO, or AF_UNIX socket -> NoFollowPathError & False.
    gen_lock = owner_dir / "runtime.db.generation.lock"
    saved_lock = owner_dir / "saved.generation.lock"
    gen_lock.rename(saved_lock)

    gen_lock.symlink_to(saved_lock)
    assert readers.opens_table("artifact_records") is False
    with pytest.raises(NoFollowPathError):
        with runtime_db_generation_guard(db_path):
            pass
    gen_lock.unlink()

    gen_lock.mkdir()
    assert readers.opens_table("artifact_records") is False
    with pytest.raises(NoFollowPathError):
        with runtime_db_generation_guard(db_path):
            pass
    gen_lock.rmdir()

    os.mkfifo(gen_lock)
    assert readers.opens_table("artifact_records") is False
    with pytest.raises(NoFollowPathError):
        with runtime_db_generation_guard(db_path):
            pass
    gen_lock.unlink()

    saved_lock.rename(gen_lock)

    # Short path for AF_UNIX socket sun_path limit on macOS.
    short_root = os.environ.get("TMPDIR") or str(tmp_path)
    with tempfile.TemporaryDirectory(dir=short_root, prefix="sk5_") as short_dir:
        short_db = Path(short_dir) / "r.db"
        short_lock = Path(short_dir) / "r.db.generation.lock"
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.bind(str(short_lock))
            with pytest.raises(NoFollowPathError):
                with runtime_db_generation_guard(short_db):
                    pass
        finally:
            sock.close()


@pytest.mark.skipif(not hasattr(os, "geteuid"), reason="POSIX uid check")
def test_no_stale_answers_when_recovery_intent_or_uid_changes(tmp_path: Path, monkeypatch) -> None:
    agent_home, owner_id, owner_dir = _owner_info(tmp_path, "feishu")
    db_path = owner_dir / "runtime.db"
    RuntimeRepository(db_path)
    ro_repo = RuntimeRepository(db_path, read_only=True)
    readers = _OwnerReaders(agent_home, owner_id, None, ro_repo)
    assert readers.opens_table("artifact_records") is True

    # 1) uid change invalidates cached readiness immediately.
    other_uid = os.geteuid() + 500
    with monkeypatch.context() as mp:
        mp.setattr(os, "getuid", lambda: other_uid)
        mp.setattr(os, "geteuid", lambda: other_uid)
        assert readers.opens_table("artifact_records") is False
    assert readers.opens_table("artifact_records") is True

    # 2) Recovery intent file invalidates both opens_table and scoped_connection immediately (even inside scope).
    with sqlite_connection_scope(enabled=True):
        with scoped_connection(db_path, False, lambda: sqlite3.connect(str(db_path))) as c1:
            c1.execute("SELECT 1").fetchone()
        request_runtime_db_recovery(db_path)
        assert readers.opens_table("artifact_records") is False
        with pytest.raises(RuntimeDatabaseDeferred):
            with scoped_connection(db_path, False, lambda: sqlite3.connect(str(db_path))):
                pass


def test_regression_guard_opens_table_and_scoped_connection_syscalls(tmp_path: Path, monkeypatch) -> None:
    agent_home, owner_id, owner_dir = _owner_info(tmp_path, "feishu")
    db_path = owner_dir / "runtime.db"
    assert len(db_path.parent.parts) >= 12
    RuntimeRepository(db_path)
    ro_repo = RuntimeRepository(db_path, read_only=True)
    readers = _OwnerReaders(agent_home, owner_id, None, ro_repo, probe_runtime_artifacts=False)

    # Warm once.
    assert readers.opens_table("artifact_records") is True

    orig_open = os.open
    orig_stat = os.stat
    orig_lstat = os.lstat
    counts = {"open": 0, "stat": 0}

    def spy_open(path, flags, mode=0o777, *, dir_fd=None):
        counts["open"] += 1
        return orig_open(path, flags, mode, dir_fd=dir_fd)

    def spy_stat(path, *args, dir_fd=None, follow_symlinks=True, **kwargs):
        if not isinstance(path, int):
            counts["stat"] += 1
        return orig_stat(path, *args, dir_fd=dir_fd, follow_symlinks=follow_symlinks, **kwargs)

    def spy_lstat(path, *args, dir_fd=None, **kwargs):
        counts["stat"] += 1
        return orig_lstat(path, *args, dir_fd=dir_fd, **kwargs)

    monkeypatch.setattr(os, "open", spy_open)
    monkeypatch.setattr(os, "stat", spy_stat)
    monkeypatch.setattr(os, "lstat", spy_lstat)

    # 1) runtime_db_generation_guard fast lock open: at most 2 os.open calls instead of anchor walk.
    counts["open"] = counts["stat"] = 0
    with runtime_db_generation_guard(db_path):
        pass
    assert 1 <= counts["open"] <= 2, (
        f"expected at most 2 os.open calls for runtime_db_generation_guard, got {counts}"
    )

    # 2) runtime_db_recovery_pending(parent_fd=...) checks via dir_fd fstatat with 0 os.open calls.
    parent_fd = orig_open(owner_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        counts["open"] = counts["stat"] = 0
        assert recovery_guard.runtime_db_recovery_pending(db_path, parent_fd=parent_fd) is False
        assert counts["open"] == 0 and counts["stat"] == 1
    finally:
        os.close(parent_fd)

    # 3) scoped_connection deduplicates entry runtime_db_recovery_pending across scoped_guarded_connection (2 -> 1).
    monkeypatch.undo()
    pending_checks = [0]
    orig_pending = recovery_guard.runtime_db_recovery_pending

    def spy_pending(target, *args, **kwargs):
        pending_checks[0] += 1
        return orig_pending(target, *args, **kwargs)

    monkeypatch.setattr(sqlite_scope, "runtime_db_recovery_pending", spy_pending)
    with sqlite_connection_scope(enabled=True):
        with scoped_connection(db_path, False, lambda: sqlite3.connect(str(db_path))):
            pass
        pending_checks[0] = 0
        with scoped_connection(db_path, False, lambda: sqlite3.connect(str(db_path))):
            pass
    assert pending_checks[0] == 1, f"expected 1 runtime_db_recovery_pending check per scoped borrow, got {pending_checks[0]}"


@pytest.mark.parametrize("owner_kind", ["local", "feishu"])
def test_p1_1_no_stale_true_on_inplace_drop_corrupt_or_unreadable_wal(tmp_path: Path, owner_kind: str) -> None:
    agent_home, owner_id, owner_dir = _owner_info(tmp_path, owner_kind)

    # Case A: in-place DROP TABLE on same (st_dev, st_ino).
    db_drop = owner_dir / "drop_runtime.db"
    RuntimeRepository(db_drop)
    ro_drop = RuntimeRepository(db_drop, read_only=True)
    readers_drop = _OwnerReaders(agent_home, owner_id, None, ro_drop)
    assert readers_drop.opens_table("tool_operations") is True

    writer = sqlite3.connect(str(db_drop))
    try:
        writer.execute("DROP TABLE tool_operations")
        writer.commit()
        writer.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    finally:
        writer.close()
    assert readers_drop.opens_table("tool_operations") is False

    # Case B: in-place 8 KiB header/body overwrite on same (st_dev, st_ino) with st_size >= 4096.
    db_corrupt = owner_dir / "corrupt_runtime.db"
    RuntimeRepository(db_corrupt)
    ro_corrupt = RuntimeRepository(db_corrupt, read_only=True)
    readers_corrupt = _OwnerReaders(agent_home, owner_id, None, ro_corrupt)
    assert readers_corrupt.opens_table("artifact_records") is True
    with open(db_corrupt, "r+b") as handle:
        handle.seek(0)
        handle.write(b"X" * 8192)
        handle.flush()
    assert readers_corrupt.opens_table("artifact_records") is False

    # Case C: unreadable -wal sidecar (chmod 0o000) while WAL exists.
    if hasattr(os, "geteuid") and os.geteuid() != 0:
        db_wal = owner_dir / "wal_runtime.db"
        RuntimeRepository(db_wal)
        ro_wal = RuntimeRepository(db_wal, read_only=True)
        readers_wal = _OwnerReaders(agent_home, owner_id, None, ro_wal)
        holder = sqlite3.connect(str(db_wal))
        wal_file = owner_dir / "wal_runtime.db-wal"
        try:
            holder.execute("PRAGMA journal_mode=WAL").fetchone()
            holder.execute("INSERT OR REPLACE INTO metadata(key, value) VALUES ('p1_1', '1')")
            holder.commit()
            assert wal_file.exists()
            assert readers_wal.opens_table("tool_operations") is True
            wal_file.chmod(0o000)
            try:
                assert readers_wal.opens_table("tool_operations") is False
            finally:
                wal_file.chmod(0o600)
        finally:
            holder.close()


@pytest.mark.parametrize("owner_kind", ["local", "feishu"])
def test_p1_2_no_cache_poisoning_on_post_connect_inode_swap(tmp_path: Path, monkeypatch, owner_kind: str) -> None:
    agent_home, owner_id, owner_dir = _owner_info(tmp_path, owner_kind)
    db_path = owner_dir / "toctou_runtime.db"
    RuntimeRepository(db_path)

    # Prepare an 8 KiB+ valid SQLite file lacking runtime join tables.
    replacement_db = owner_dir / "replacement_incomplete.db"
    raw = sqlite3.connect(str(replacement_db))
    try:
        raw.execute("CREATE TABLE filler(data BLOB)")
        raw.execute("INSERT INTO filler(data) VALUES (?)", (b"Z" * 8192,))
        raw.commit()
    finally:
        raw.close()
    assert replacement_db.stat().st_size >= 8192

    ro_repo = RuntimeRepository(db_path, read_only=True)
    readers = _OwnerReaders(agent_home, owner_id, None, ro_repo, probe_runtime_artifacts=False)
    orig_conn = ro_repo._runtime_connection
    swapped = [False]

    @contextlib.contextmanager
    def swapping_runtime_connection(*args, **kwargs):
        with orig_conn(*args, **kwargs) as conn:
            yield conn
        if not swapped[0]:
            swapped[0] = True
            replacement_db.replace(db_path)

    with monkeypatch.context() as mp:
        mp.setattr(ro_repo, "_runtime_connection", swapping_runtime_connection)
        assert readers.opens_table("artifact_records") is True

    # After swap to incomplete DB, the next call must NOT return a poisoned True.
    assert readers.opens_table("artifact_records") is False


@pytest.mark.parametrize("owner_kind", ["local", "feishu"])
def test_p1_3_refuses_active_exclusive_gen_lock_and_untrusted_ancestor(tmp_path: Path, owner_kind: str) -> None:
    agent_home, owner_id, owner_dir = _owner_info(tmp_path, owner_kind)
    db_path = owner_dir / "lock_anc_runtime.db"
    RuntimeRepository(db_path)
    ro_repo = RuntimeRepository(db_path, read_only=True)
    readers = _OwnerReaders(agent_home, owner_id, None, ro_repo)
    assert readers.opens_table("artifact_records") is True

    # Case A: active LOCK_EX on .generation.lock without .recovery-intent.json -> opens_table must return False.
    gen_lock = owner_dir / "runtime.db.generation.lock"
    if not gen_lock.exists():
        gen_lock = owner_dir / "lock_anc_runtime.db.generation.lock"
    lock_fd = os.open(gen_lock, os.O_RDWR)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert readers.opens_table("artifact_records") is False
    finally:
        os.close(lock_fd)
    assert readers.opens_table("artifact_records") is True

    # Case B: ancestor directory above owner_dir made world-writable (0o777, non-sticky) -> opens_table must return False.
    if hasattr(os, "geteuid"):
        ancestor = agent_home / "owners"
        ancestor.chmod(0o777)
        try:
            assert readers.opens_table("artifact_records") is False
        finally:
            ancestor.chmod(0o700)
        assert readers.opens_table("artifact_records") is True


@pytest.mark.parametrize("owner_kind", ["local", "feishu"])
def test_p2_1_generation_lock_fifo_refused_without_opening(tmp_path: Path, monkeypatch, owner_kind: str) -> None:
    _agent_home, _owner_id, owner_dir = _owner_info(tmp_path, owner_kind)
    db_path = owner_dir / "fifo_gen.db"
    fifo_lock = owner_dir / "fifo_gen.db.generation.lock"
    os.mkfifo(fifo_lock)

    reader_fd = os.open(fifo_lock, os.O_RDONLY | os.O_NONBLOCK)
    try:
        assert select.select([reader_fd], [], [], 0) == ([], [], [])

        orig_open = os.open
        leaf_opens = [0]

        def spy_open(path, flags, mode=0o777, *, dir_fd=None):
            name = os.fsdecode(path) if not isinstance(path, int) else ""
            # O_PATH 只认名字、不打开管道本身，不会惊动对面的读者。
            if Path(name).name == fifo_lock.name and not flags & getattr(os, "O_PATH", 0):
                leaf_opens[0] += 1
            return orig_open(path, flags, mode, dir_fd=dir_fd)

        monkeypatch.setattr(os, "open", spy_open)

        with pytest.raises(NoFollowPathError):
            with runtime_db_generation_guard(db_path):
                pass
        assert leaf_opens[0] == 0, f"FIFO generation lock must never be opened, got {leaf_opens[0]}"
        assert select.select([reader_fd], [], [], 0) == ([], [], []), "FIFO reader was woken/EOF by generation guard"
    finally:
        os.close(reader_fd)
