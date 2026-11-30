"""Owner 库存维护使用真实 SQLite 事务与确定性工作者交错。"""

import os
import sqlite3
import subprocess
import sys
import threading
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation.agent_activity import maintain_registered_creation_roots
from agent_py_agent.agent.subagents.services.persistence import owner_capacity as oc
from agent_py_agent.agent.subagents.services.persistence.run_index import (
    SubagentRunIndexUnavailable,
)
from agent_py_agent.tests.test_sqlite_scope_checkpoint_reset import (
    isolated_sqlite_cache as isolated_sqlite_cache,
)


def test_unavailable_registration_keeps_cursor_without_an_owner_loop_error(tmp_path, monkeypatch):
    def read_busy(_home, **scope):
        raise SubagentRunIndexUnavailable("SQLITE_BUSY_RECOVERY")

    monkeypatch.setattr(oc, "registered_owner_creation_workspaces", read_busy)
    state = maintain_registered_creation_roots(
        SimpleNamespace(owner_home_dir=tmp_path), "previous", now=0, deadline=0, limit=24,
    )
    assert state == {"after_project": "previous", "examined": 0, "retired": 0,
                     "registration_unavailable": True}


def test_owner_maintenance_reads_registration_before_writing(tmp_path, monkeypatch):
    from agent_py_agent.agent.user_space import owner_maintenance
    from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home

    home = ensure_my_agent_home(tmp_path / "home")
    calls = []

    def read_busy(_home, **scope):
        calls.append("read")
        raise SubagentRunIndexUnavailable("SQLITE_BUSY_RECOVERY")

    def schedule(_home):
        calls.append("schedule")

    monkeypatch.setattr(oc, "registered_owner_creation_workspaces", read_busy)
    monkeypatch.setattr(oc, "maintain_owner_capacity", schedule)
    retention = SimpleNamespace(applied=False, legal_hold=False, load_errors=[])
    result = owner_maintenance.run_owner_storage_maintenance_slice(
        home, {}, retention, now=200_000, state_locked=True,
    )
    assert calls == ["read", "schedule"]
    assert result["creation_root_retirement"]["registration_unavailable"] is True


def test_unchanged_project_reuses_deferral_without_wal_write(tmp_path, monkeypatch, isolated_sqlite_cache):
    directory = tmp_path / "capacity"
    directory.mkdir(mode=0o700)
    projection = oc._capacity_index(directory)
    project = tmp_path / "project"
    project.mkdir()
    with projection.connect(write=True) as db:
        oc._register_project(db, str(project), "generation")

    attempts = []

    def unavailable(_directory, project):
        attempts.append(project)
        raise oc.OwnerCapacityUnavailable("unverified source")

    monkeypatch.setattr(oc, "_legacy_project_service", unavailable)
    oc._maintenance_pass(projection, "")
    with projection.committed() as db:
        assert db.execute("SELECT complete,issue FROM projects").fetchone() == (0, "OwnerCapacityUnavailable")
    wal = directory / "capacity.sqlite3-wal"
    before = wal.stat()
    with projection.connect() as db:
        changed = db.total_changes
    oc._maintenance_pass(projection, "")
    with projection.connect() as db:
        assert db.total_changes == changed
    after = wal.stat()
    assert (after.st_size, after.st_mtime_ns) == (before.st_size, before.st_mtime_ns)
    assert attempts == [str(project)]

    (project / "changed").touch()
    oc._maintenance_pass(projection, "")
    assert attempts == [str(project), str(project)]


def test_directory_recreation_rotates_capacity_indexes(tmp_path):
    directory = tmp_path / "capacity"
    directory.mkdir(mode=0o700)
    writer = oc._capacity_index(directory)
    reader = oc._capacity_index(directory, read_only=True)
    with writer.connect(write=True) as db:
        oc._register_project(db, "old", "generation")
    with reader.committed() as db:
        assert db.execute("SELECT path FROM projects").fetchall() == [("old",)]
    assert writer is oc._capacity_index(directory)
    assert reader is oc._capacity_index(directory, read_only=True)

    directory.rename(tmp_path / "retired")
    directory.mkdir(mode=0o700)
    new_writer = oc._capacity_index(directory)
    new_reader = oc._capacity_index(directory, read_only=True)
    assert new_writer is not writer and new_reader is not reader
    with pytest.raises(SubagentRunIndexUnavailable), writer.connect(write=True):
        pytest.fail("旧写者借用了新代连接")
    with pytest.raises(SubagentRunIndexUnavailable), reader.committed():
        pytest.fail("旧读者借用了新代连接")
    with new_writer.connect(write=True) as db:
        oc._register_project(db, "new", "generation")
    with new_reader.committed() as db:
        assert db.execute("SELECT path FROM projects").fetchall() == [("new",)]


def test_single_worker_reuses_deduplicates_and_scope_shutdown(tmp_path, monkeypatch):
    assert oc.shutdown_owner_capacity_maintenance()
    first = tmp_path / "one" / "capacity"
    second = tmp_path / "two" / "capacity"
    entered, release, ran_second = threading.Event(), threading.Event(), threading.Event()
    seen = []

    def maintain(directory, *, page_limit):
        seen.append((directory, threading.current_thread()))
        if directory == first:
            entered.set()
            assert release.wait(5)
        else:
            ran_second.set()
        return False

    monkeypatch.setattr(oc, "_run_owner_capacity_maintenance", maintain)
    try:
        oc._start_owner_capacity_maintenance(first)
        assert entered.wait(5)
        oc._start_owner_capacity_maintenance(first)
        oc._start_owner_capacity_maintenance(second)
        assert not oc.shutdown_owner_capacity_maintenance(first.parent, timeout=0)
        release.set()
        assert ran_second.wait(5)
        assert oc.shutdown_owner_capacity_maintenance(second.parent)
        assert [path for path, _ in seen] == [first, second]
        assert seen[0][1] is seen[1][1] and not seen[0][1].is_alive()
    finally:
        release.set()
        assert oc.shutdown_owner_capacity_maintenance()


def test_passive_checkpoint_only_above_existing_journal_limit(tmp_path, monkeypatch):
    directory = tmp_path / "capacity"
    directory.mkdir(mode=0o700)
    projection = oc._capacity_index(directory)
    with projection.connect() as db:
        assert db.execute("PRAGMA journal_size_limit").fetchone() == (oc._OWNER_CAPACITY_JOURNAL_SIZE_LIMIT_BYTES,)
        db.execute("PRAGMA wal_autocheckpoint=0")
        db.execute("CREATE TABLE checkpoint_test(value BLOB)")
    calls = []
    connect = projection.connect

    # S3-7：池连接归还时清空回调，下一个借用者不继承；每次借用各自挂上跟踪。
    @contextmanager
    def traced(*, write=False):
        with connect(write=write) as db:
            db.set_trace_callback(calls.append)
            yield db

    monkeypatch.setattr(projection, "connect", traced)
    projection.checkpoint_oversized_wal()
    assert not calls
    with projection.committed() as reader:
        reader.execute("BEGIN")
        assert reader.execute("SELECT COUNT(*) FROM checkpoint_test").fetchone() == (0,)
        with projection.connect(write=True) as db:
            db.execute("INSERT INTO checkpoint_test VALUES (zeroblob(?))",
                       (oc._OWNER_CAPACITY_JOURNAL_SIZE_LIMIT_BYTES + 4096,))
        projection.checkpoint_oversized_wal()
        assert reader.execute("SELECT COUNT(*) FROM checkpoint_test").fetchone() == (0,)
    assert calls.count("PRAGMA wal_checkpoint(PASSIVE)") == 1


def test_fork_does_not_inherit_worker_or_queued_owner(tmp_path):
    if not hasattr(os, "fork") or getattr(sys, "_is_gil_enabled", lambda: True)() is False:
        # 3.14t forbids os.fork with more than one live thread.
        pytest.skip("interpreter disallows forking with a live maintenance worker")
    code = """
import os
import threading
import sys
from pathlib import Path
from agent_py_agent.agent.subagents.services.persistence import owner_capacity as oc
entered, release = threading.Event(), threading.Event()
def maintain(directory, *, page_limit):
    entered.set()
    assert release.wait(10)
    return False
oc._run_owner_capacity_maintenance = maintain
directory = Path(sys.argv[1]) / 'owner' / 'capacity'
oc._start_owner_capacity_maintenance(directory)
assert entered.wait(5)
pid = os.fork()
if pid == 0:
    assert oc._MIGRATION_THREAD is None
    assert not oc._MIGRATION_ACTIVE
    oc._run_owner_capacity_maintenance = lambda directory, **options: False
    oc._start_owner_capacity_maintenance(directory)
    assert oc.shutdown_owner_capacity_maintenance(timeout=5)
    os._exit(0)
release.set()
assert os.waitpid(pid, 0)[1] == 0
assert oc.shutdown_owner_capacity_maintenance(timeout=5)
"""
    result = subprocess.run([sys.executable, "-W", "ignore::DeprecationWarning", "-c", code, str(tmp_path)],
                            capture_output=True, text=True, timeout=30, check=False)
    assert result.returncode == 0, result.stderr


def test_capacity_queue_pressure_preserves_owner_continuation(tmp_path, monkeypatch):
    from agent_py_agent.agent.user_space import owner_maintenance
    from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home

    assert oc.shutdown_owner_capacity_maintenance()
    home = ensure_my_agent_home(tmp_path / "home")
    directory = oc.owner_capacity_dir(home)
    directory.mkdir(mode=0o700, parents=True)
    first = tmp_path / "waiting"
    entered, release, second = threading.Event(), threading.Event(), threading.Event()

    def maintain(candidate, *, page_limit):
        if candidate == first:
            entered.set()
            assert release.wait(5)
        elif candidate == directory:
            second.set()
        return False

    monkeypatch.setattr(oc, "_MIGRATION_PAGE", 1)
    monkeypatch.setattr(oc, "_run_owner_capacity_maintenance", maintain)
    options = dict(now=200_000, state_locked=True)
    retention = SimpleNamespace(applied=False, legal_hold=False, load_errors=[])
    try:
        assert oc._start_owner_capacity_maintenance(first)
        assert entered.wait(5)
        deferred = owner_maintenance.run_owner_storage_maintenance_slice(home, {}, retention, **options)
        assert deferred["capacity_maintenance_deferred"] and deferred["continuation_pending"]
        release.set()
        with oc._MIGRATION_LOCK:
            assert oc._MIGRATION_LOCK.wait_for(lambda: first not in oc._MIGRATION_ACTIVE, timeout=5)
        retried = owner_maintenance.run_owner_storage_maintenance_slice(
            home, {"storage_maintenance": deferred}, retention, **options,
        )
        assert not retried.get("capacity_maintenance_deferred")
        assert second.wait(5)
    finally:
        release.set()
        assert oc.shutdown_owner_capacity_maintenance()


def test_scoped_stop_rejects_retired_host_until_next_generation(tmp_path, monkeypatch):
    scope = tmp_path / "home"
    directory = scope / "capacity"
    finished = threading.Event()

    def maintain(_directory, *, page_limit):
        finished.set()
        return False

    monkeypatch.setattr(oc, "_run_owner_capacity_maintenance", maintain)
    try:
        retired = oc.resume_owner_capacity_maintenance(scope)
        assert oc.shutdown_owner_capacity_maintenance(scope, host=retired, fence=True)
        assert oc._start_owner_capacity_maintenance(directory)
        with oc._MIGRATION_LOCK:
            assert directory not in oc._MIGRATION_ACTIVE
        renewed = oc.resume_owner_capacity_maintenance(scope)
        assert renewed is not retired
        assert oc.shutdown_owner_capacity_maintenance(scope, host=retired, fence=True)
        assert oc._start_owner_capacity_maintenance(directory)
        assert finished.wait(5)
    finally:
        assert oc.shutdown_owner_capacity_maintenance(scope)


def test_durable_cursor_reaches_tail_after_page_budget(tmp_path, monkeypatch):
    directory = tmp_path / "capacity"
    directory.mkdir(mode=0o700)
    projection = oc._capacity_index(directory)
    page = oc._MIGRATION_PAGE
    tail = page * page + 1
    visited = []
    with projection.connect(write=True) as db:
        db.execute("UPDATE coverage SET complete=1")

    def batch(_projection, previous):
        first = int(previous or 0)
        last = min(tail, first + page)
        visited.extend(range(first + 1, last + 1))
        return (str(last) if last < tail else ""), False

    monkeypatch.setattr(oc, "_maintenance_pass", batch)
    assert oc._maintain_capacity_slice(projection)
    with projection.committed() as db:
        assert db.execute("SELECT after_project FROM capacity_maintenance_progress").fetchone() == (str(tail - 1),)
    assert not oc._maintain_capacity_slice(oc._capacity_index(directory))
    assert visited == list(range(1, tail + 1))


@pytest.mark.parametrize("fault", [False, True])
def test_whole_unchanged_owner_tick_is_wal_idle(tmp_path, monkeypatch, fault, isolated_sqlite_cache):
    workspace = tmp_path / "workspace"
    directory = workspace / "runtime" / "services" / "subagent_capacity"
    directory.mkdir(mode=0o700, parents=True)
    project = workspace / "runtime" / "workspaces" / "project"
    project.mkdir(parents=True)
    index = project / oc.SubagentRunIndex.filename
    index.touch()
    generation = oc._index_generation(SimpleNamespace(path=index))
    projection = oc._capacity_index(directory)
    with projection.connect(write=True) as db:
        db.execute("UPDATE coverage SET complete=1")
        oc._register_project(db, str(project), generation)
        if not fault:
            db.execute("UPDATE projects SET complete=1")

    def unavailable(_directory, _path):
        raise oc.OwnerCapacityUnavailable("unverified project source")

    monkeypatch.setattr(oc, "_legacy_project_service", unavailable)
    assert not oc._run_owner_capacity_maintenance(directory)
    wal = directory / "capacity.sqlite3-wal"
    before = wal.stat()
    with projection.connect() as db:
        changes = db.total_changes
    assert not oc._run_owner_capacity_maintenance(directory)
    with projection.connect() as db:
        assert db.total_changes == changes
    after = wal.stat()
    assert (after.st_size, after.st_mtime_ns) == (before.st_size, before.st_mtime_ns)


def test_durable_work_arriving_during_last_page_requests_one_followup(tmp_path, monkeypatch):
    assert oc.shutdown_owner_capacity_maintenance()
    directory = tmp_path / "capacity"
    entered, release, following = threading.Event(), threading.Event(), threading.Event()
    calls = []

    def maintain(path, *, page_limit):
        calls.append(path)
        if len(calls) == 1:
            entered.set()
            assert release.wait(5)
        else:
            following.set()
        return False

    monkeypatch.setattr(oc, "_run_owner_capacity_maintenance", maintain)
    try:
        assert oc._start_owner_capacity_maintenance(directory)
        assert entered.wait(5)
        for _ in range(3):
            assert oc._start_owner_capacity_maintenance(directory, ensure_followup=True)
        release.set()
        assert following.wait(5)
        assert oc.shutdown_owner_capacity_maintenance()
        assert calls == [directory, directory]
    finally:
        release.set()
        assert oc.shutdown_owner_capacity_maintenance()


@pytest.mark.parametrize("sqlite_code", ["SQLITE_BUSY_RECOVERY", "SQLITE_BUSY", "SQLITE_CORRUPT"])
def test_maintenance_reopens_writer_once_only_for_native_recovery(tmp_path, monkeypatch, sqlite_code):
    directory = tmp_path / "capacity"
    directory.mkdir(mode=0o700)
    projection = oc._capacity_index(directory)
    with projection.connect(write=True) as db:
        db.execute("UPDATE coverage SET complete=1")
    raw_read, raw_write = projection.committed, projection.connect
    events = []

    @contextmanager
    def reader():
        events.append("read")
        if len(events) == 1:
            cause = sqlite3.OperationalError("native SQLite result")
            cause.sqlite_errorname = sqlite_code
            raise SubagentRunIndexUnavailable("committed snapshot unavailable") from cause
        with raw_read() as db:
            yield db

    @contextmanager
    def writer(*, write=False):
        assert not write
        events.append("writer")
        with raw_write() as db:
            yield db

    monkeypatch.setattr(projection, "committed", reader)
    monkeypatch.setattr(projection, "connect", writer)
    if sqlite_code == "SQLITE_BUSY_RECOVERY":
        assert oc._read_capacity_discovery(projection)
        assert events == ["read", "writer", "read"]
    else:
        with pytest.raises(SubagentRunIndexUnavailable):
            oc._read_capacity_discovery(projection)
        assert events == ["read"]


def test_registration_cursor_keeps_scope_and_wrap_with_bounded_pages(tmp_path):
    scope = tmp_path / "owner"
    home = SimpleNamespace(owner_home_dir=scope)
    directory = oc.owner_capacity_dir(home)
    directory.mkdir(mode=0o700, parents=True)
    projection = oc._capacity_index(directory)
    project_paths = [scope / f"p{index:04d}" for index in range(100)]
    with projection.connect(write=True) as db:
        for project in [scope, *project_paths, tmp_path / "owner-other" / "project"]:
            oc._register_project(db, str(project), "generation")
            db.execute("UPDATE projects SET retirement_registered=1 WHERE path=?", (str(project),))
        db.execute("UPDATE projects SET retirement_registered=0 WHERE path=?", (str(project_paths[99]),))
    assert oc.registered_owner_creation_workspaces(
        home, after_project=str(project_paths[97]), limit=4, owner_scope=scope,
    ) == (project_paths[98], scope, project_paths[0], project_paths[1])
    assert oc.registered_owner_creation_workspaces(
        home, after_project=str(project_paths[5]), limit=2, owner_scope=scope,
    ) == tuple(project_paths[6:8])
    assert oc.registered_owner_creation_workspaces(home, limit=1) == (scope,)
    assert len(oc.registered_owner_creation_workspaces(home)) == 101


def test_sequential_gateway_generations_release_retired_root_entries(tmp_path):
    for index in range(oc._MIGRATION_PAGE + 2):
        root = tmp_path / str(index)
        host = oc.resume_owner_capacity_maintenance(root)
        assert oc.shutdown_owner_capacity_maintenance(root, host=host, fence=True)
        del host
    with oc._MIGRATION_LOCK:
        assert not any(path.is_relative_to(tmp_path) for path in oc._MIGRATION_GATEWAY_ROOTS)


def test_real_maintenance_ticks_keep_one_warm_writer_connection(tmp_path, monkeypatch, isolated_sqlite_cache):
    assert oc.shutdown_owner_capacity_maintenance()
    directory = tmp_path / "workspace" / "runtime" / "services" / "subagent_capacity"
    directory.mkdir(mode=0o700, parents=True)
    projection = oc._capacity_index(directory)
    with projection.connect(write=True) as db:
        db.execute("UPDATE coverage SET complete=1")
        # 三页验证工作迫使每次维护实际借用写者；无项目的空拍可以完全只读。
        db.executemany("INSERT INTO projects(path,generation,complete) VALUES (?, '', 1)",
                       ((str(tmp_path / f"p{index:04d}"),) for index in range(oc._MIGRATION_PAGE * 2 + 1)))
    checkouts = []
    connect = oc._CapacityIndex.connect

    @contextmanager
    def observe(self, *, write=False):
        with connect(self, write=write) as db:
            if write and self.workspace == directory:
                checkouts.append((threading.current_thread(), db))
            yield db

    monkeypatch.setattr(oc._CapacityIndex, "connect", observe)
    try:
        for _ in range(3):
            assert oc._start_owner_capacity_maintenance(directory)
            with oc._MIGRATION_LOCK:
                assert oc._MIGRATION_LOCK.wait_for(lambda: directory not in oc._MIGRATION_ACTIVE, timeout=5)
        assert len(checkouts) == 3
        thread, writer = checkouts[0]
        assert thread is oc._MIGRATION_THREAD
        assert all(worker is thread and connection is writer for worker, connection in checkouts)
    finally:
        assert oc.shutdown_owner_capacity_maintenance(tmp_path)
