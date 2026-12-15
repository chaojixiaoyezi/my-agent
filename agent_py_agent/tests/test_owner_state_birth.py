"""合成户的创建态观测。只注入单次观测结果，不改变文件、旁锁或进程。"""
from __future__ import annotations

import json
import os
import select
import sqlite3
import stat
import subprocess
import sys
import time
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.io.sqlite_scope import ensure_private_sqlite_birth
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.user_space import owner_state as state
from agent_py_agent.tests.test_owner_state_import import (
    RUNTIME,
    STATE,
    A,
    _activate,
    _marks,
    _query,
    _rows,
    _sources,
)
from agent_py_agent.tests.test_owner_state_retire import KINDS, MOVED, _make


@pytest.fixture(params=KINDS)
def root(tmp_path, request):
    return _make(tmp_path.resolve() / "owners" / request.param)


def _prepared(root):
    with state._owner(root) as owner:
        ticket = state._admit(owner, create=True)
    assert not ticket.published and _marks(root) == {"owner_state_preparing": ticket.epoch}
    return ticket


def _observation(**changes):
    fields = dict(st_mode=stat.S_IFREG | 0o600, st_uid=os.geteuid(), st_nlink=0)
    return SimpleNamespace(**(fields | changes))


@pytest.mark.parametrize("stage", ["admission", "state_lease"])
def test_retiring_birth_journal_defers_then_recovers(root, stage, monkeypatch, caplog):
    ticket = _prepared(root)
    source = (root / A).read_bytes()
    admit = state._admit
    armed = stage == "admission"

    def admitted(*args, **kwargs):
        nonlocal armed
        result = admit(*args, **kwargs)
        armed = True
        return result

    with monkeypatch.context() as patch:
        patch.setattr(state, "_admit", admitted)
        patch.setattr(state._Owner, "_birth_journal", lambda self: _observation() if armed else None)
        assert state.activate(root, MOVED, ready=True) == state.Result("busy")
        with pytest.raises(state.OwnerStateError, match="OWNER_STATE_READ_BUSY"):
            state.domain_moved(root, MOVED)
    assert "OWNER_STATE_MISSING_WITH_WITNESS" not in caplog.text
    assert _marks(root) == {"owner_state_preparing": ticket.epoch}
    assert (root / A).read_bytes() == source and (root / STATE).stat().st_size == 0
    assert state.activate(root, MOVED, ready=True) == state.Result("imported", 1, True, 1)
    assert state.activate(root, MOVED, ready=True) == state.Result("imported", 1, False, 1)
    assert _marks(root) == {"owner_state_epoch": ticket.epoch}
    assert _rows(root) == [("alpha", 1, b"value1")]


@pytest.mark.parametrize("changes", [
    {"st_nlink": 2}, {"st_mode": stat.S_IFREG | 0o640}, {"st_mode": stat.S_IFDIR | 0o600},
    {"st_uid": os.geteuid() + 1},
])
def test_unknown_birth_observation_is_not_busy(root, monkeypatch, changes):
    ticket = _prepared(root)
    monkeypatch.setattr(state._Owner, "_birth_journal", lambda self: _observation(**changes))
    with pytest.raises(state.OwnerStateError, match="OWNER_STATE_MISSING_WITH_WITNESS"):
        state.activate(root, MOVED, ready=True)
    with pytest.raises(state.OwnerStateError, match="OWNER_STATE_MISSING_WITH_WITNESS"):
        state.domain_moved(root, MOVED)
    assert _marks(root) == {"owner_state_preparing": ticket.epoch}


@pytest.mark.parametrize("missing", [True, False])
def test_positive_writer_check_cannot_outlive_exact_state_binding(root, monkeypatch, missing):
    assert state.activate(root, MOVED, ready=True).changed
    assert state.domain_moved(root, MOVED)
    regular = state._regular_file_stat
    other = (root / A).stat()

    def observe(path, **options):
        if path == root / STATE:
            return None if missing else other
        return regular(path, **options)

    with monkeypatch.context() as patch:
        patch.setattr(state, "_regular_file_stat", observe)
        with pytest.raises(state.OwnerStateError, match="OWNER_STATE_MISSING_WITH_WITNESS"):
            state.domain_moved(root, MOVED)
        with pytest.raises(state.OwnerStateError, match="OWNER_STATE_MISSING_WITH_WITNESS"):
            state.activate(root, MOVED, ready=True)
    assert state.domain_moved(root, MOVED) and _rows(root) == [("alpha", 1, b"value1")]


def _sql_error(code):
    error = sqlite3.OperationalError("database is locked")
    error.sqlite_errorcode = code
    return error


def _projection(code, **values):
    options = dict(reason="sqlite_read_busy", retryable=True, database=RUNTIME, operation="open")
    return state.ProjectionReadUnavailableError("read", sqlite_errorcode=code, **(options | values))


@pytest.mark.parametrize("code", [sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED,
                                  sqlite3.SQLITE_BUSY_SNAPSHOT, sqlite3.SQLITE_LOCKED_SHAREDCACHE])
@pytest.mark.parametrize("failure", [_sql_error, _projection])
def test_busy_ticket_is_never_permission_to_write(root, code, failure, monkeypatch):
    def unavailable(repo):
        assert repo.read_only and repo.existing_only
        raise failure(code)

    with monkeypatch.context() as patch:
        patch.setattr(RuntimeRepository, "_runtime_connection", unavailable)
        assert state.activate(root, MOVED, ready=True) == state.Result("busy")
        with pytest.raises(state.OwnerStateError, match="OWNER_STATE_READ_BUSY"):
            state.domain_moved(root, MOVED)
    assert not _marks(root) and not (root / STATE).exists()
    assert state.activate(root, MOVED, ready=True) == state.Result("imported", 1, True, 1)


@pytest.mark.parametrize("failure", [
    _sql_error(None), _sql_error(sqlite3.SQLITE_PERM), _sql_error(sqlite3.SQLITE_CORRUPT),
    _projection(sqlite3.SQLITE_BUSY, retryable=False), _projection(sqlite3.SQLITE_NOTADB),
    _projection(sqlite3.SQLITE_BUSY, reason="projection_path_unverified"),
])
def test_unverified_ticket_is_not_busy(root, failure, monkeypatch):
    def unavailable(repo):
        raise failure

    monkeypatch.setattr(RuntimeRepository, "_runtime_connection", unavailable)
    with pytest.raises(type(failure)) as caught:
        state.activate(root, MOVED, ready=True)
    assert caught.value is failure and not (root / STATE).exists()


@pytest.mark.parametrize("stage", ["admit", "cleanup", "after_admit"])
def test_only_before_admission_may_defer(root, stage, monkeypatch):
    runtime = state._runtime
    error = _sql_error(sqlite3.SQLITE_BUSY)

    @contextmanager
    def simulated(owner):
        if stage == "cleanup":
            error.sqlite_cleanup_error = _sql_error(sqlite3.SQLITE_CORRUPT)
        if stage != "after_admit":
            raise error
        with runtime(owner) as db:
            yield db
            raise error

    monkeypatch.setattr(state, "_runtime", simulated)
    if stage == "admit":
        assert state.activate(root, MOVED, ready=True) == state.Result("busy")
    else:
        with pytest.raises(sqlite3.OperationalError) as caught:
            state.activate(root, MOVED, ready=True)
        assert caught.value is error
    assert not _marks(root) and not (root / STATE).exists()


def _activate_until(home, deadline):
    deferred = 0
    while deferred < 64 and time.monotonic() < deadline:
        result = _activate(home)
        if result.state != "busy":
            return result, deferred
        assert result == state.Result("busy")
        deferred += 1
        time.sleep(max(0, min(0.01, deadline - time.monotonic())))
    raise TimeoutError("owner-state import deadline")


def test_caller_retries_only_busy_within_deadline(tmp_path, monkeypatch):
    root = tmp_path.resolve() / "owners" / KINDS[0]
    _fixture(root)
    connection = RuntimeRepository._runtime_connection
    reads = 0

    def once(repo, *args, **kwargs):
        nonlocal reads
        reads += 1
        if reads == 1:
            raise _sql_error(sqlite3.SQLITE_BUSY)
        return connection(repo, *args, **kwargs)

    monkeypatch.setattr(RuntimeRepository, "_runtime_connection", once)
    with pytest.raises(TimeoutError):
        _activate_until(root, time.monotonic())
    assert reads == 0
    assert _activate_until(root, time.monotonic() + 15) == (state.Result("imported", 1, True, 3), 1)
    assert _query(root / STATE, "SELECT committed_rev FROM owner_header") == [(1,)]


def _caller(home):
    print("ready", flush=True)
    assert sys.stdin.readline().strip() == "start"
    result, deferred = _activate_until(home, time.monotonic() + 15)
    print(json.dumps([result.state, result.rev, result.changed, result.retained, deferred]))


def _fixture(home):
    home.mkdir(mode=0o700, parents=True)
    ensure_private_sqlite_birth(home / RUNTIME)
    RuntimeRepository(home / RUNTIME)
    _sources(home)


def _normal_pair(home):
    # 原 281 三份合成源；每轮两个新解释器，两个调用端各自遵循忙时重试协议。
    _fixture(home)
    command = [sys.executable, "-X", "gil=0", "-c",
               "import sys; from pathlib import Path; "
               "from agent_py_agent.tests.test_owner_state_birth import _caller; _caller(Path(sys.argv[1]))",
               str(home)]
    deadline = time.monotonic() + 45
    children = []
    try:
        for _ in range(2):
            children.append(subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True))
        for child in children:
            assert select.select([child.stdout], [], [], max(0, deadline - time.monotonic()))[0]
            assert child.stdout.readline().strip() == "ready"
        for child in children:
            child.stdin.write("start\n")
            child.stdin.close()
        results = []
        for child in children:
            assert child.wait(timeout=max(0, deadline - time.monotonic())) == 0
            results.append(json.loads(child.stdout.read()))
    finally:
        for child in children:
            child.stdin.close()
            child.stdout.close()
        for child in children:
            child.wait(timeout=5)
    assert sorted(r[:4] for r in results) == [["imported", 1, False, 3], ["imported", 1, True, 3]]
    assert _activate(home) == state.Result("imported", 1, False, 3)
    assert _query(home / STATE, "SELECT committed_rev FROM owner_header") == [(1,)]
    assert _query(home / STATE, "SELECT rev FROM meta") == [(1,)]
    assert _rows(home) == [(key, 1, b"value1") for key in ("alpha", "beta", "gamma")]
    assert list(_marks(home)) == ["owner_state_epoch"]
    return sum(r[4] for r in results)


@pytest.mark.parametrize("kind", KINDS)
def test_two_normal_importers_retry_busy(tmp_path, kind):
    _normal_pair(tmp_path.resolve() / "owners" / kind)
