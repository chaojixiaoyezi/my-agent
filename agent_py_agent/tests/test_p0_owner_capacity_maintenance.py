"""Owner 库存维护使用真实 SQLite 事务与确定性工作者交错。"""

import os
import subprocess
import sys
import threading
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation.agent_activity import maintain_registered_creation_roots
from agent_py_agent.agent.subagents.services.persistence import owner_capacity as oc
from agent_py_agent.agent.subagents.services.persistence.run_index import (
    SubagentRunIndexUnavailable,
)


def test_unavailable_registration_keeps_cursor_without_an_owner_loop_error(tmp_path, monkeypatch):
    def read_busy(_home):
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

    def read_busy(_home):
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


def test_unchanged_project_reuses_deferral_without_wal_write(tmp_path, monkeypatch):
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

    def maintain(directory):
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


def test_passive_checkpoint_only_above_existing_journal_limit(tmp_path):
    directory = tmp_path / "capacity"
    directory.mkdir(mode=0o700)
    projection = oc._capacity_index(directory)
    with projection.connect() as db:
        assert db.execute("PRAGMA journal_size_limit").fetchone() == (oc._OWNER_CAPACITY_JOURNAL_SIZE_LIMIT,)
        db.execute("PRAGMA wal_autocheckpoint=0")
        db.execute("CREATE TABLE checkpoint_test(value BLOB)")
    calls = []
    with projection.connect() as db:
        db.set_trace_callback(calls.append)
    try:
        projection.checkpoint_oversized_wal()
        assert not calls
        with projection.committed() as reader:
            reader.execute("BEGIN")
            assert reader.execute("SELECT COUNT(*) FROM checkpoint_test").fetchone() == (0,)
            with projection.connect(write=True) as db:
                db.execute("INSERT INTO checkpoint_test VALUES (zeroblob(?))",
                           (oc._OWNER_CAPACITY_JOURNAL_SIZE_LIMIT + 4096,))
            projection.checkpoint_oversized_wal()
            assert reader.execute("SELECT COUNT(*) FROM checkpoint_test").fetchone() == (0,)
        assert calls.count("PRAGMA wal_checkpoint(PASSIVE)") == 1
    finally:
        with projection.connect() as db:
            db.set_trace_callback(None)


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
def maintain(directory):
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
    oc._run_owner_capacity_maintenance = lambda directory: False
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
