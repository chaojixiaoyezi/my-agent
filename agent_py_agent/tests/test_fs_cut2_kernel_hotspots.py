"""Call-count and safety regression tests for fs-cut2 kernel-time hot spots."""

from __future__ import annotations

import errno
import os
import sqlite3
import stat
import sys
import time
from contextlib import closing, contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.attempt import sandbox as sandbox_module
from agent_py_agent.agent.attempt.sandbox import AttemptSandboxSpec
from agent_py_agent.agent.common import json_io
from agent_py_agent.agent.gateway_parts.recovery_pending_index import RecoveryPendingIndex
from agent_py_agent.agent.gateway_parts.request_ready_index import (
    ReadyReconcileDeferral,
    _ReadyDeadline,
)
from agent_py_agent.agent.io import readonly_sqlite as reader
from agent_py_agent.agent.io import sqlite_pool
from agent_py_agent.agent.io.readonly_sqlite import (
    ProjectionReadUnavailableError,
    readonly_sqlite_connection,
)
from agent_py_agent.agent.io.sqlite_scope import sqlite_connection_scope
from agent_py_agent.agent.memory_archive import storage as archive_storage
from agent_py_agent.agent.runtime_db.recovery_guard import (
    request_runtime_db_recovery,
    runtime_db_generation_guard,
)
from agent_py_agent.agent.subagents.manager import SubAgentManager
from agent_py_agent.agent.subagents.services import agent_run_state


def _owner_root(tmp_path: Path, owner_kind: str) -> Path:
    base = tmp_path / "d1" / "d2" / "d3" / "home"
    if owner_kind == "local":
        root = base / "owners" / "local" / "main"
    else:
        root = base / "owners" / "providers" / "feishu" / "users" / "ou_synth_fscut2"
    root.mkdir(parents=True, exist_ok=True)
    current = tmp_path
    for part in root.relative_to(tmp_path).parts:
        current = current / part
        current.chmod(0o700)
    return root


def _seed_wal_db(db_path: Path, *, with_generation_lock: bool, value: int = 42) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    db_path.parent.chmod(0o700)
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE IF NOT EXISTS items(v INTEGER)")
        conn.execute("DELETE FROM items")
        conn.execute("INSERT INTO items(v) VALUES (?)", (value,))
        conn.commit()
    db_path.chmod(0o600)
    if with_generation_lock:
        with runtime_db_generation_guard(db_path):
            pass


@pytest.mark.skipif(os.name == "nt", reason="POSIX dir_fd projection checks")
@pytest.mark.parametrize(
    ("owner_kind", "with_generation_lock"),
    [("feishu", True), ("feishu", False), ("local", True), ("local", False)],
)
def test_review2_only_generation_guarded_deadline_reads_are_reused(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    owner_kind: str,
    with_generation_lock: bool,
) -> None:
    sqlite_pool.retire_idle_connections(
        now=sqlite_pool._now() + sqlite_pool.SQLITE_POOL_IDLE_TIMEOUT_SECONDS,
    )
    owner_dir = _owner_root(tmp_path, owner_kind)
    db_path = owner_dir / "proj" / "sub" / "state.sqlite3"
    _seed_wal_db(db_path, with_generation_lock=with_generation_lock, value=77)
    depth = len(db_path.parent.parts)
    assert depth >= 11

    # Hold one writer connection so WAL + SHM stay live (realistic live WAL mode).
    holder = sqlite3.connect(db_path)
    holder.execute("SELECT v FROM items").fetchone()
    try:
        orig_connect = sqlite3.connect
        connects = []

        def spy_connect(*args, **kwargs):
            connects.append(orig_connect(*args, **kwargs))
            return connects[-1]

        monkeypatch.setattr(sqlite3, "connect", spy_connect)
        with sqlite_connection_scope(True):
            for _ in range(10):
                with readonly_sqlite_connection(
                    db_path, blocking=False, deadline=time.monotonic() + 5, stable_wal_snapshot=True,
                ) as ro:
                    assert ro.execute("SELECT v FROM items").fetchone() == (77,)
            print("connect/10", owner_kind, with_generation_lock, len(connects))
            assert len(connects) == (1 if with_generation_lock else 10)
            if not with_generation_lock:
                for conn in connects:
                    with pytest.raises(sqlite3.ProgrammingError):
                        conn.execute("SELECT 1")
    finally:
        holder.close()


@pytest.mark.skipif(os.name == "nt", reason="POSIX dir_fd projection checks")
def test_pooled_deadline_interrupt_and_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    sqlite_pool.retire_idle_connections(
        now=sqlite_pool._now() + sqlite_pool.SQLITE_POOL_IDLE_TIMEOUT_SECONDS,
    )
    owner_dir = _owner_root(tmp_path, "feishu")
    proj_dir = owner_dir / "safe_proj"
    db_path = proj_dir / "state.sqlite3"
    _seed_wal_db(db_path, with_generation_lock=True, value=11)

    with sqlite_connection_scope(True):
        with readonly_sqlite_connection(
            db_path,
            blocking=False,
            deadline=time.monotonic() + 5.0,
        ) as ro1:
            assert ro1.execute("SELECT v FROM items").fetchone() == (11,)

        # 只替换本模块的单调时钟，不改变整个测试进程的睡眠、计量与资源预算。
        monotonic = time.monotonic
        offset = [0.0]

        class ReadClock:
            @staticmethod
            def monotonic():
                return monotonic() + offset[0]

        monkeypatch.setattr(reader, "time", ReadClock)

        entered_borrow = False
        completed_slow_query = False
        with pytest.raises(ProjectionReadUnavailableError) as timed_out:
            with readonly_sqlite_connection(
                db_path,
                blocking=False,
                deadline=time.monotonic() + 5,
            ) as ro_slow:
                entered_borrow = True
                offset[0] = 10
                ro_slow.execute(
                    "WITH RECURSIVE cnt(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM cnt WHERE x < 5000) "
                    "SELECT sum(x) FROM cnt"
                ).fetchone()
                completed_slow_query = True
        assert entered_borrow and not completed_slow_query, (
            "expected set_progress_handler to interrupt query mid-execution"
        )
        assert timed_out.value.reason == "projection_read_deadline"

        offset[0] = 0
        # Progress handler must not poison subsequent borrows in the same scope.
        with readonly_sqlite_connection(
            db_path,
            blocking=False,
            deadline=time.monotonic() + 5.0,
        ) as ro_recovered:
            assert ro_recovered.execute("SELECT v FROM items").fetchone() == (11,)


def _projection(tmp_path: Path) -> Path:
    path = tmp_path / "a" / "b" / "db" / "state.sqlite"
    _seed_wal_db(path, with_generation_lock=True)
    return path


def _read_once(path: Path):
    with readonly_sqlite_connection(path, deadline=time.monotonic() + 5) as db:
        assert db.execute("SELECT v FROM items").fetchone() == (42,)


@pytest.mark.parametrize("refresh", [False, True])
def test_recovery_read_preserves_deadline_interrupt(tmp_path, monkeypatch, refresh):
    index = RecoveryPendingIndex(tmp_path)
    with index.connect():
        pass
    index.deadline = time.monotonic() + 30
    offset = 0
    monkeypatch.setattr(reader, "time", SimpleNamespace(monotonic=lambda: time.monotonic() + offset))

    def slow_read(db, kind):
        nonlocal offset
        offset = 60
        db.execute("WITH RECURSIVE n(v) AS (VALUES(0) UNION ALL SELECT v+1 FROM n WHERE v<200) "
                   "SELECT sum(v) FROM n").fetchone()
        pytest.fail("the query ran past the reader deadline")

    with sqlite_connection_scope(True), pytest.raises(ProjectionReadUnavailableError) as caught:
        if refresh:
            monkeypatch.setattr(index, "_refresh_position", slow_read)
            index._read_refresh_snapshot("terminal")
        else:
            with index._read_connection() as db:
                slow_read(db, "terminal")
    error = caught.value
    assert error.sqlite_errorcode == sqlite3.SQLITE_INTERRUPT
    assert (error.reason, error.retryable, error.operation, error.effect_outcome) == (
        "projection_read_deadline", True, "query", "started",
    )


@pytest.mark.parametrize("phase", ["open", "query", "close"])
def test_recovery_snapshot_only_translates_the_original_query_error(tmp_path, phase):
    error = sqlite3.OperationalError("mock boundary error")
    error.sqlite_errorcode = sqlite3.SQLITE_INTERRUPT

    @contextmanager
    def reader_context():
        if phase == "open":
            raise error
        with closing(sqlite3.connect(":memory:")) as db:
            yield db
        if phase == "close":
            raise error

    index = RecoveryPendingIndex(tmp_path)
    expected = ProjectionReadUnavailableError if phase == "query" else sqlite3.OperationalError
    with pytest.raises(expected) as caught:
        with index._read_snapshot(reader_context()):
            if phase == "query":
                raise error
    if phase == "query":
        assert caught.value.__cause__ is error
        assert caught.value.reason == "unverified_read" and not caught.value.retryable
    else:
        assert caught.value is error


def test_ready_read_defers_only_typed_retryable_deadline_interrupts(tmp_path):
    budget = _ReadyDeadline(time.monotonic() + 1)
    cause = sqlite3.OperationalError("synthetic interrupt")
    cause.sqlite_errorcode = sqlite3.SQLITE_INTERRUPT
    assert budget.deferral(cause) is None
    error = reader.projection_read_failure(cause, tmp_path / "index", "started", deadline_interrupted=True)
    error.__cause__ = cause
    assert budget.deferral(error) == ReadyReconcileDeferral("snapshot", "deadline", sqlite3.SQLITE_INTERRUPT)
    error.retryable = False
    assert budget.deferral(error) is None
    assert budget.deferral(cause) is None


def test_recovery_pending_releases_only_the_idle_database(tmp_path):
    path = _projection(tmp_path)
    other = _projection(tmp_path / "other")
    with sqlite_connection_scope(True):
        with readonly_sqlite_connection(path) as db:
            idle = db._target
        with readonly_sqlite_connection(other) as db:
            unaffected = db._target
        assert not idle.in_transaction
        request_runtime_db_recovery(path)
        with pytest.raises(ProjectionReadUnavailableError) as caught:
            _read_once(path)
        assert caught.value.reason == "recovery_pending" and caught.value.retryable
        with pytest.raises(sqlite3.ProgrammingError):
            _ = idle.in_transaction
        with readonly_sqlite_connection(other) as db:
            assert db._target is unaffected


def test_shrinking_timeout_reuses_one_connection_and_restores_wait(tmp_path):
    path = _projection(tmp_path)
    physical = []
    with sqlite_connection_scope(True):
        for timeout, blocking in ((3, True), (1, True), (0.25, True), (2, False), (4, True)):
            with readonly_sqlite_connection(path, timeout=timeout, blocking=blocking) as db:
                physical.append(db._target)
                assert db.execute("PRAGMA busy_timeout").fetchone() == (int(timeout * 1000) if blocking else 0,)
            assert physical[0].execute("PRAGMA busy_timeout").fetchone() == (3000,)
        assert len(set(physical)) == 1


@pytest.mark.skipif(os.name == "nt", reason="POSIX WAL probe")
def test_stable_cold_wal_never_leaves_an_idle_immutable_connection(tmp_path, monkeypatch):
    path = _projection(tmp_path)
    original = sqlite3.connect
    seen = []

    def connect(*args, **kwargs):
        db = original(*args, **kwargs)
        seen.append(db)
        return db

    monkeypatch.setattr(sqlite3, "connect", connect)
    with sqlite_connection_scope(True):
        for _ in range(2):
            with readonly_sqlite_connection(path, stable_wal_snapshot=True, deadline=time.monotonic() + 5) as db:
                assert db.execute("SELECT v FROM items").fetchone() == (42,)
            with pytest.raises(sqlite3.ProgrammingError):
                seen[-1].execute("SELECT 1")
        assert len(seen) == 2
        assert all(not Path(f"{path}{suffix}").exists() for suffix in ("-wal", "-shm"))


@pytest.mark.skipif(os.name == "nt", reason="POSIX directory chain")
def test_review1_every_ancestor_is_reverified_before_and_after_warm_read(tmp_path, monkeypatch):
    path = _projection(tmp_path)
    observed = []
    original = reader._ensure_trusted_ancestor

    def observe(fd, directory, opened, **kwargs):
        observed.append(directory)
        return original(fd, directory, opened, **kwargs)

    monkeypatch.setattr(reader, "_ensure_trusted_ancestor", observe)
    with sqlite_connection_scope(True):
        with readonly_sqlite_connection(path, deadline=time.monotonic() + 5) as db:
            before = set(observed)
            observed.clear()
            assert db.execute("SELECT v FROM items").fetchone() == (42,)
        assert before == set(path.parents)
        assert set(observed) == before
        observed.clear()
        with readonly_sqlite_connection(path, deadline=time.monotonic() + 5) as db:
            assert not observed
            assert db.execute("SELECT v FROM items").fetchone() == (42,)
        assert not observed


@pytest.mark.skipif(os.name == "nt", reason="POSIX directory budget")
def test_review3_warm_read_reserves_directory_fds_until_closed(tmp_path, monkeypatch):
    path = _projection(tmp_path)
    reserve = sqlite_pool.reserve_readonly_sqlite_connection
    original_open, original_close = os.open, os.close
    tickets, directories = [], set()

    def reserve_spy(*args, **kwargs):
        ticket = reserve(*args, **kwargs)
        if kwargs.get("directory_fds"):
            tickets.append(ticket)
        return ticket

    def open_spy(name, flags, *args, **kwargs):
        if flags & os.O_DIRECTORY:
            assert tickets and tickets[0].state == "pending"
            fd = original_open(name, flags, *args, **kwargs)
            directories.add(fd)
            return fd
        return original_open(name, flags, *args, **kwargs)

    def close_spy(fd):
        if fd in directories:
            assert tickets[0].state == "open"
            directories.remove(fd)
        return original_close(fd)

    monkeypatch.setattr(sqlite_pool, "reserve_readonly_sqlite_connection", reserve_spy)
    monkeypatch.setattr(os, "open", open_spy)
    monkeypatch.setattr(os, "close", close_spy)
    monkeypatch.setattr(os, "supports_dir_fd", os.supports_dir_fd | {open_spy})
    with sqlite_connection_scope(True):
        with readonly_sqlite_connection(path, deadline=time.monotonic() + 5) as db:
            assert len(tickets) == 1
            assert tickets[0].fds == len(directories) == len(path.parent.parts)
            assert db.execute("SELECT v FROM items").fetchone() == (42,)
        assert not directories
        assert tickets[0].state == "released"
        tickets.clear()
        with readonly_sqlite_connection(path, deadline=time.monotonic() + 5) as db:
            assert not tickets and not directories
            assert db.execute("SELECT v FROM items").fetchone() == (42,)
        assert not tickets and not directories


@pytest.mark.parametrize("use_scope", [False, True])
def test_review4_busy_timeout_capped_by_request_and_restored(tmp_path, use_scope):
    path = _projection(tmp_path)
    with sqlite_connection_scope(use_scope):
        for seconds in (12, 2, 12):
            with readonly_sqlite_connection(path, timeout=6, deadline=time.monotonic() + seconds) as db:
                busy_ms = db.execute("PRAGMA busy_timeout").fetchone()[0]
                if seconds == 2:
                    assert 0 <= busy_ms <= 2000
                else:
                    assert busy_ms == 6000


def test_review5_deadline_guard_setup_failure_is_not_a_caller_error(tmp_path, monkeypatch):
    path = _projection(tmp_path)

    @contextmanager
    def expired(*args, **kwargs):
        reader.check_io_deadline(time.monotonic() - 1)
        yield

    with sqlite_connection_scope(True):
        _read_once(path)
        monkeypatch.setattr(reader, "_deadline_progress_guard", expired, raising=False)
        with pytest.raises(ProjectionReadUnavailableError) as raised:
            _read_once(path)
    error = raised.value
    assert error.reason == "projection_read_deadline" and error.retryable
    assert (error.operation, error.effect_outcome) == ("open", "not_started")


def test_deadline_guard_preserves_the_callers_error(tmp_path):
    path = _projection(tmp_path)
    cause = BlockingIOError("unrelated caller budget")
    with sqlite_connection_scope(True), pytest.raises(BlockingIOError) as raised:
        with readonly_sqlite_connection(path, deadline=time.monotonic() + 5):
            raise cause
    assert raised.value is cause


@pytest.mark.parametrize("used", [0, -1, 7, 9])
def test_review6_incomplete_darwin_fd_sample_uses_directory_or_preserves_unknown(monkeypatch, used):
    def sample(pid, flavor, arg, buf, size):
        return 64 if buf is None else used

    def directory(name):
        assert name == "/dev/fd"
        return ["3", "7", "9"]

    def unavailable(name):
        raise OSError("sample unavailable")

    monkeypatch.setattr(sqlite_pool, "_DARWIN_PROC_PIDINFO", sample, raising=False)
    monkeypatch.setattr(os, "listdir", directory)
    assert sqlite_pool._open_fds() == [3, 7, 9]
    ledger = sqlite_pool._CapacityLedger()
    ledger.calibrate(0)
    assert ledger.fd_sample[1] == 3
    previous = ledger.fd_sample
    monkeypatch.setattr(os, "listdir", unavailable)
    assert sqlite_pool._open_fds() is None
    ledger.calibrate(float("inf"))
    assert ledger.fd_sample is previous


@pytest.mark.skipif(os.name == "nt", reason="POSIX owner bits")
@pytest.mark.parametrize("kind", ["text", "json", "capped"])
def test_review7_repair_masked_owner_bits_on_the_opened_file(tmp_path, monkeypatch, kind):
    target = tmp_path / "private"
    original = os.open

    def masked_open(path, flags, mode=0o777, **kwargs):
        # 模拟创建时属主位被掩去，不改全进程 umask。
        if flags & os.O_EXCL and mode == 0o600:
            mode = 0
        return original(path, flags, mode, **kwargs)

    monkeypatch.setattr(os, "open", masked_open)
    monkeypatch.setattr(os, "supports_dir_fd", os.supports_dir_fd | {masked_open})
    if kind == "text":
        json_io.write_private_text_file_atomic_unlocked(target, "42")
    elif kind == "json":
        json_io.write_private_json_file_atomic_no_newline_unlocked(target, 42)
    else:
        json_io._stage_capped_file(target, b"42")
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert target.read_text() == "42"


def test_item2a_sandbox_git_markers_cache_hit_skips_resolve(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sandbox_module._MacosGitMarkerCache.entries.clear()
    root = tmp_path / "ws_root"
    for i in range(10):
        for j in range(3):
            (root / f"pkg_{i}" / f"mod_{j}" / "src").mkdir(parents=True, exist_ok=True)
    (root / "pkg_0" / ".git").mkdir(exist_ok=True)
    spec = AttemptSandboxSpec(
        root,
        root,
        root,
        root,
        implicit_attempt_write_roots=False,
        extra_write_roots=(root,),
    )
    first = sandbox_module._macos_git_markers(spec, ttl_seconds=5.0)
    assert any(marker.name == ".git" for marker in first)

    orig_resolve = Path.resolve
    resolves = [0]

    def spy_resolve(self, *args, **kwargs):
        resolves[0] += 1
        return orig_resolve(self, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", spy_resolve)
    second = sandbox_module._macos_git_markers(spec, ttl_seconds=5.0)
    assert second == first
    print("resolve", resolves[0])
    assert resolves[0] <= 2, f"expected <= 2 root Path.resolve calls on cache hit, got {resolves[0]}"

    added = root / "pkg_1" / "mod_0" / "src" / ".git"
    added.mkdir()
    assert added in sandbox_module._macos_git_markers(spec, ttl_seconds=5.0)


def test_item2b_agent_run_state_resolves_once_per_read(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = SubAgentManager(tmp_path / "subagents")
    task = manager.create_run(
        goal="synthetic state resolve count check",
        thought="verify single resolve per state read",
        plan=["create", "save", "read"],
    )
    task.status = "RUNNING"
    manager.save(task)
    task_file = manager.workspace / task.id / "task.json"

    orig_resolve = Path.resolve
    resolves = [0]

    def spy_resolve(self, *args, **kwargs):
        resolves[0] += 1
        return orig_resolve(self, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", spy_resolve)
    payload = agent_run_state.read_agent_state_payload(task_file, workspace=manager.workspace)
    assert payload["id"] == task.id and payload["status"] == "RUNNING"
    print("resolve", resolves[0])
    assert resolves[0] <= 1, f"expected <= 1 Path.resolve per state read, got {resolves[0]}"


@pytest.mark.skipif(os.name == "nt", reason="POSIX mode tightening")
def test_archive_walk_scans_by_descriptor_and_counts_refused_directory(tmp_path, monkeypatch):
    root = tmp_path / "memory_archive"
    (root / "refused").mkdir(parents=True)
    (root / "ordinary").mkdir()
    leaf = root / "ordinary" / "event.json"
    leaf.write_text("{}")
    leaf.chmod(0o644)
    real_open, real_scan = os.open, os.scandir
    scanned = []

    def open_entry(name, flags, *args, **kwargs):
        if name in ("ordinary", "refused"):
            assert isinstance(kwargs.get("dir_fd"), int)
            required = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
            assert flags & required == required
            if name == "refused":
                raise OSError(errno.ELOOP, "mock no-follow refusal")
        return real_open(name, flags, *args, **kwargs)

    def scan(fd):
        scanned.append(fd)
        return real_scan(fd)

    monkeypatch.setattr(os, "open", open_entry)
    monkeypatch.setattr(os, "scandir", scan)
    result = archive_storage.tighten_memory_archive_permissions(root)
    assert result["symlink_skipped_count"] == 1
    assert result["failed_count"] == 0 and result["tightened_files"] == 1
    assert len(scanned) == 2 and all(isinstance(fd, int) for fd in scanned)
    assert stat.S_IMODE(leaf.stat().st_mode) == 0o600


@pytest.mark.skipif(os.name == "nt", reason="POSIX mode tightening")
def test_archive_fd_failure_preserves_commit_scope_and_allows_retry(tmp_path, monkeypatch):
    root = tmp_path / "memory_archive"
    root.mkdir(mode=0o700)
    leaf = root / "event.json"
    leaf.write_text("{}")
    leaf.chmod(0o644)
    marker = tmp_path / ".memory_archive.permissions-verified.json"
    held = []
    refused = []

    def transition(operation):
        assert not held
        held.append(operation)
        try:
            return operation()
        finally:
            held.pop()

    def deny(fd, mode):
        assert held and mode == 0o600 and os.path.samestat(os.fstat(fd), leaf.stat())
        refused.append(fd)
        raise PermissionError("mock file permission error")

    with monkeypatch.context() as patch:
        patch.setattr(os, "fchmod", deny)
        result = archive_storage.tighten_memory_archive_permissions(root, commit_transition=transition)
    assert result["failure_codes"] == {"permission_denied": 1} and not marker.exists()
    assert len(refused) == 1
    with pytest.raises(OSError) as closed:
        os.fstat(refused[0])
    assert closed.value.errno == errno.EBADF
    result = archive_storage.tighten_memory_archive_permissions(root, commit_transition=transition)
    assert result["tightened_files"] == 1 and marker.exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX mode tightening")
def test_item2c_memory_archive_tighten_tree_uses_direntry_stat(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "owner" / "memory_archive"
    root.mkdir(parents=True, mode=0o755)
    root.chmod(0o755)

    for b in range(4):
        sub = root / f"bucket_{b}"
        sub.mkdir(mode=0o755)
        sub.chmod(0o755)
        for idx in range(8):
            leaf = sub / f"rec_{idx}.json"
            leaf.write_text("{}", encoding="utf-8")
            leaf.chmod(0o644 if idx % 2 == 0 else 0o600)

    orig_path_stat = Path.stat
    path_stats = [0]

    def spy_path_stat(self, *args, **kwargs):
        path_stats[0] += 1
        return orig_path_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", spy_path_stat)
    result = archive_storage.tighten_memory_archive_permissions(root)
    assert result == {
        "tightened_count": 1 + 4 + 16,
        "tightened_files": 16,
        "tightened_directories": 5,
        "failed_count": 0,
        "failure_codes": {},
        "symlink_skipped_count": 0,
    }
    # Only root-level checks (is_dir / _archive_identity / root _tighten_entry) may call Path.stat;
    # all 4 subdirs + 32 files must use DirEntry.stat(follow_symlinks=False).
    print("Path.stat", path_stats[0])
    assert path_stats[0] <= 4, f"expected <= 4 root Path.stat calls (not per-file), got {path_stats[0]}"


@pytest.mark.skipif(os.name == "nt", reason="POSIX 0o600 O_CREAT and fsync semantics")
def test_item3a_json_io_atomic_write_skips_chmod_and_post_replace_unlink(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target_text = tmp_path / "private_state.json"
    target_compact = tmp_path / "private_compact.json"

    orig_chmod = os.chmod
    orig_os_unlink = os.unlink
    orig_fsync = os.fsync
    orig_fchmod = os.fchmod
    counts = {"chmod": 0, "fchmod": 0, "unlink": 0, "fsync": 0}

    def spy_chmod(path, mode, *args, **kwargs):
        counts["chmod"] += 1
        return orig_chmod(path, mode, *args, **kwargs)

    def spy_fchmod(fd, mode):
        counts["fchmod"] += 1
        return orig_fchmod(fd, mode)

    def spy_os_unlink(path, *args, **kwargs):
        counts["unlink"] += 1
        return orig_os_unlink(path, *args, **kwargs)

    def spy_fsync(fd):
        counts["fsync"] += 1
        return orig_fsync(fd)

    # Pre-create parent so ensure_private_dir does not need to mkdir/chmod parent.
    tmp_path.chmod(0o700)
    monkeypatch.setattr(os, "chmod", spy_chmod)
    monkeypatch.setattr(os, "fchmod", spy_fchmod)
    monkeypatch.setattr(os, "unlink", spy_os_unlink)
    monkeypatch.setattr(os, "fsync", spy_fsync)

    for idx in range(5):
        json_io.write_private_text_file_atomic(target_text, f'{{"step": {idx}}}\n', durable=True)
        json_io.write_private_json_file_atomic_no_newline_unlocked(
            target_compact,
            {"step": idx},
            durable=True,
        )

    assert stat.S_IMODE(target_text.stat().st_mode) == 0o600
    assert stat.S_IMODE(target_compact.stat().st_mode) == 0o600
    print("writes/10", counts)
    assert counts["fsync"] == 20, f"expected 20 durable fsyncs (2 per write * 10), got {counts}"
    assert counts["chmod"] == counts["fchmod"] == 0, f"expected 0 redundant chmod after O_CREAT 0o600, got {counts}"
    assert counts["unlink"] == 0, f"expected 0 post-replace ENOENT unlinks, got {counts}"

    # Failure path must still unlink the temporary file so no .tmp leaks.
    def fail_replace(self, destination):
        raise PermissionError("synthetic replace failure")

    monkeypatch.setattr(Path, "replace", fail_replace)
    with pytest.raises(PermissionError):
        json_io.write_private_text_file_atomic_unlocked(target_text, "failed", replace_once=True)
    assert counts["unlink"] == 1
    assert list(tmp_path.glob(".*.tmp")) == []


def test_atomic_publication_retires_temporary_names_without_extra_unlinks(tmp_path, monkeypatch):
    unlinks = []
    original = os.unlink

    def unlink(path, *args, **kwargs):
        unlinks.append(path)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(os, "unlink", unlink)
    json_io.write_text_file_atomic(tmp_path / "one", "1")
    json_io.write_text_file_atomic_unlocked(tmp_path / "two", "2")
    json_io.write_json_file_atomic_unlocked(tmp_path / "three", {"v": 3})
    print("plain unlinks/3", len(unlinks))
    assert not unlinks
    assert (tmp_path / "one").read_text() == "1" and (tmp_path / "two").read_text() == "2"
    assert (tmp_path / "three").read_text() == '{\n  "v": 3\n}\n'


def test_item3b_sqlite_pool_fd_headroom_uses_native_darwin_sampling(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ledger = sqlite_pool._CapacityLedger()
    monkeypatch.setattr(sqlite_pool, "_CAPACITY", ledger)
    monkeypatch.setattr(sqlite_pool, "_fd_soft_limit", lambda: 4096)

    clock = [1000.0]
    monkeypatch.setattr(sqlite_pool, "_now", lambda: clock[0])

    orig_listdir = os.listdir
    listdir_calls = [0]

    def spy_listdir(path="."):
        if str(path) == "/dev/fd":
            listdir_calls[0] += 1
        return orig_listdir(path)

    orig_calibrate = ledger.calibrate
    calibrations = [0]

    def spy_calibrate(stale_before):
        before = ledger.fd_sample
        result = orig_calibrate(stale_before)
        if ledger.fd_sample is not before:
            calibrations[0] += 1
        return result

    monkeypatch.setattr(os, "listdir", spy_listdir)
    monkeypatch.setattr(ledger, "calibrate", spy_calibrate)

    for step in range(9):
        if step in (3, 6):
            clock[0] += 0.3  # 在原有 0.25s 校准间隔外。
        sqlite_pool.reserve_sqlite_connection(tmp_path / f"db_{step}.sqlite").release()

    snapshot = sqlite_pool.connection_budget_snapshot()
    assert isinstance(snapshot["fds"]["total"], int) and snapshot["fds"]["total"] > 0

    print("fd samples/listdir", calibrations[0], listdir_calls[0])
    if sys.platform == "darwin":
        assert listdir_calls[0] == 0, (
            f"expected 0 os.listdir('/dev/fd') calls on Darwin, got {listdir_calls[0]}"
        )
    assert calibrations[0] == 3  # 保持原有采样频率，优化采样本身。
