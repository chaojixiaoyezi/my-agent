"""读投影在实际物理容量与代次门下的阶段边界。"""

from __future__ import annotations

import multiprocessing
import os
import sqlite3
import threading
import time
from contextlib import closing

import pytest

from agent_py_agent.agent.io import sqlite_pool
from agent_py_agent.agent.io.readonly_sqlite import (
    ProjectionReadUnavailableError,
    readonly_sqlite_connection,
)
from agent_py_agent.agent.io.sqlite_lease import SQLiteLeaseExpiredError
from agent_py_agent.agent.io.sqlite_scope import sqlite_connection_scope
from agent_py_agent.agent.runtime_db.recovery_guard import (
    RuntimeDatabaseDeferred,
    classify_sqlite_operational_error,
    close_runtime_connection,
    guarded_runtime_connect,
    is_retryable_projection_read,
    runtime_db_generation_guard,
)
from agent_py_agent.agent.runtime_errors import fallback_error_code, runtime_error_report


def _open(path):
    return guarded_runtime_connect(path, lambda: sqlite3.connect(path))


def _prepare(path):
    conn = _open(path)
    try:
        conn.execute("CREATE TABLE proof(value INTEGER)")
        conn.execute("INSERT INTO proof VALUES (17)")
        conn.commit()
    finally:
        close_runtime_connection(conn)


def _in_fresh_process(check, *args):
    """进程配额的分母包括所有数据库，所以这个场景使用自己的真实进程。"""
    child = multiprocessing.get_context("spawn").Process(target=check, args=args)
    child.start()
    try:
        child.join(30)
        assert child.exitcode == 0, f"SQLite process capacity check exited with {child.exitcode}"
    finally:
        if child.is_alive():
            child.kill()
            child.join()
        child.close()


@pytest.mark.parametrize("journal", ["delete", "wal"])
def test_stable_projection_uses_committed_pages_in_both_journal_modes(tmp_path, journal):
    path = tmp_path / "records.db"
    _prepare(path)
    with closing(sqlite3.connect(path)) as writer:
        assert writer.execute(f"PRAGMA journal_mode={journal}").fetchone()[0] == journal
    leaves = {item.name for item in tmp_path.iterdir()}
    with readonly_sqlite_connection(path, blocking=False, stable_wal_snapshot=True) as reader:
        reader.execute("BEGIN")
        assert reader.execute("SELECT value FROM proof").fetchone() == (17,)
    assert {item.name for item in tmp_path.iterdir()} == leaves

    if journal == "delete":
        with closing(sqlite3.connect(path)) as writer:
            writer.execute("BEGIN EXCLUSIVE")
            with pytest.raises(sqlite3.OperationalError) as busy:
                with readonly_sqlite_connection(path, blocking=False, stable_wal_snapshot=True) as reader:
                    reader.execute("SELECT value FROM proof").fetchone()
            assert busy.value.sqlite_errorcode == sqlite3.SQLITE_BUSY
            writer.rollback()
        with readonly_sqlite_connection(path, blocking=False, stable_wal_snapshot=True) as reader:
            assert reader.execute("SELECT value FROM proof").fetchone() == (17,)


@pytest.mark.parametrize(
    ("setting", "blocked_db", "reason"),
    [
        ("SQLITE_CONNECTIONS_PER_DB_COUNT", "same", "sqlite_connection_capacity_database"),
        ("SQLITE_CONNECTIONS_PER_PROCESS_COUNT", "other", "sqlite_connection_capacity_process"),
    ],
)
def test_active_limit_reports_which_physical_budget_refused(tmp_path, monkeypatch, setting, blocked_db, reason):
    first, second = tmp_path / "first.db", tmp_path / "second.db"
    _prepare(first)
    _prepare(second)
    target = first if blocked_db == "same" else second
    if setting == "SQLITE_CONNECTIONS_PER_PROCESS_COUNT":
        _in_fresh_process(_check_active_process_capacity, first, target, reason)
        return
    monkeypatch.setattr(sqlite_pool, setting, 1)
    _check_active_refusal(first, target, reason)


def _check_active_process_capacity(first, target, reason):
    sqlite_pool.SQLITE_CONNECTIONS_PER_PROCESS_COUNT = 1
    _check_active_refusal(first, target, reason)


def _check_active_refusal(first, target, reason):
    conn = _open(first)
    try:
        with pytest.raises(ProjectionReadUnavailableError) as refused:
            with readonly_sqlite_connection(target, blocking=False):
                pytest.fail("physical budget exceeded")
        error = refused.value
        assert error.reason == reason
        assert is_retryable_projection_read(error)
        assert fallback_error_code(error) == "PROJECTION_READ_UNAVAILABLE"
        report = runtime_error_report(error)
        assert report["retryable"] and report["effect_scope"] == "projection_read"
        assert report["effect_outcome"] == "not_started"
    finally:
        close_runtime_connection(conn)


def test_fd_and_source_overload_are_separate(tmp_path, monkeypatch):
    path = tmp_path / "projection.db"
    _prepare(path)
    monkeypatch.setattr(sqlite_pool, "_fd_soft_limit", lambda: 1)
    with pytest.raises(ProjectionReadUnavailableError) as refused:
        with readonly_sqlite_connection(path, blocking=False):
            pytest.fail("descriptor budget exceeded")
    assert refused.value.reason == "fd_reserve_exhausted"
    assert is_retryable_projection_read(refused.value)
    ticket = sqlite_pool.reserve_connection(
        "test", path, db_limit=5, process_limit=5, fds=0, source=path, source_limit=1,
    )
    try:
        with pytest.raises(RuntimeDatabaseDeferred) as blocked:
            sqlite_pool.reserve_connection(
                "test", path, db_limit=5, process_limit=5, fds=0, source=path, source_limit=1,
            )
        assert blocked.value.reason == "test_pool_capacity"
        assert not is_retryable_projection_read(blocked.value)
    finally:
        ticket.release()


def test_read_waiter_resumes_only_after_actual_release(tmp_path, monkeypatch):
    path = tmp_path / "projection.db"
    _prepare(path)
    monkeypatch.setattr(sqlite_pool, "SQLITE_CONNECTIONS_PER_DB_COUNT", 1)
    ledger = sqlite_pool._CAPACITY
    entered, read = threading.Event(), threading.Event()
    wait_for_progress = ledger.wait_for_progress

    def observe_wait(previous, timeout):
        entered.set()
        return wait_for_progress(previous, timeout)

    monkeypatch.setattr(ledger, "wait_for_progress", observe_wait)
    conn = _open(path)
    errors = []

    def reader():
        try:
            with readonly_sqlite_connection(path) as lease:
                assert lease.execute("SELECT value FROM proof").fetchone() == (17,)
                read.set()
        except BaseException as error:
            errors.append(error)

    worker = threading.Thread(target=reader)
    worker.start()
    try:
        assert entered.wait(2)
        assert not read.is_set()
    finally:
        close_runtime_connection(conn)
        worker.join(3)
    assert not worker.is_alive()
    assert not errors and read.is_set()


@pytest.mark.skipif(os.name == "nt", reason="POSIX sidecar generation lock contract")
def test_scoped_lease_reuses_physical_reader_and_retains_fence(tmp_path, monkeypatch):
    path = tmp_path / "projection.db"
    _prepare(path)
    original = sqlite3.connect
    opens = []

    def observe_open(*args, **kwargs):
        conn = original(*args, **kwargs)
        opens.append(conn)
        return conn

    monkeypatch.setattr(sqlite3, "connect", observe_open)
    with sqlite_connection_scope(True):
        with readonly_sqlite_connection(path, blocking=False) as first:
            cursor = first.execute("SELECT value FROM proof")
            assert cursor.fetchone() == (17,)
        with pytest.raises(SQLiteLeaseExpiredError):
            cursor.fetchone()
        with readonly_sqlite_connection(path, blocking=False) as second:
            assert second.execute("SELECT value FROM proof").fetchone() == (17,)
            with pytest.raises(RuntimeDatabaseDeferred, match="generation_busy"):
                with runtime_db_generation_guard(path, exclusive=True, create_intent=False):
                    pytest.fail("active SH lease lost its generation fence")
        assert len(opens) == 1
    assert sqlite_pool.physical_sqlite_close_confirmed(opens[0])
    with runtime_db_generation_guard(path, exclusive=True, create_intent=False):
        pass


@pytest.mark.skipif(os.name == "nt", reason="POSIX replacement of open sidecar")
def test_generation_replacement_discards_old_lease(tmp_path):
    path = tmp_path / "projection.db"
    lock = path.with_name(path.name + ".generation.lock")
    _prepare(path)
    with sqlite_connection_scope(True):
        with pytest.raises(ProjectionReadUnavailableError) as replaced:
            with readonly_sqlite_connection(path) as conn:
                assert conn.execute("SELECT value FROM proof").fetchone() == (17,)
                os.replace(lock, tmp_path / "original-generation")
                lock.touch(mode=0o600)
        assert replaced.value.effect_outcome == "started"
        assert not is_retryable_projection_read(replaced.value)
        with readonly_sqlite_connection(path) as fresh:
            assert fresh.execute("SELECT value FROM proof").fetchone() == (17,)
    assert str(path) not in sqlite_pool.connection_budget_snapshot()["sqlite"]["by_db"]


def test_cancellation_and_native_corruption_never_defer(tmp_path):
    path = tmp_path / "projection.db"
    _prepare(path)
    with sqlite_connection_scope(True):
        with pytest.raises(KeyboardInterrupt):
            with readonly_sqlite_connection(path):
                raise KeyboardInterrupt
        assert str(path) not in sqlite_pool.connection_budget_snapshot()["sqlite"]["by_db"]

    path.write_bytes(b"not sqlite" * 512)
    with pytest.raises(sqlite3.DatabaseError) as corrupted:
        with readonly_sqlite_connection(path) as conn:
            conn.execute("SELECT value FROM proof").fetchone()
    assert classify_sqlite_operational_error(corrupted.value) == "integrity_review"
    assert not is_retryable_projection_read(corrupted.value)


def test_deadline_after_read_never_claims_read_unstarted(tmp_path):
    path = tmp_path / "projection.db"
    with closing(sqlite3.connect(path)) as setup:
        setup.execute("CREATE TABLE proof(value INTEGER)")
    with pytest.raises(ProjectionReadUnavailableError) as expired:
        with readonly_sqlite_connection(path, deadline=time.monotonic() + 0.1):
            time.sleep(0.12)
    assert expired.value.effect_outcome == "started"
    assert not is_retryable_projection_read(expired.value)
    assert not path.with_name(path.name + ".generation.lock").exists()


def test_cancelled_budget_wait_does_not_claim_active_connection(tmp_path, monkeypatch):
    from agent_py_agent.agent.common.cancellation import (
        CancellationToken,
        ToolCancelled,
        bind_cancellation_token,
    )

    path = tmp_path / "projection.db"
    _prepare(path)
    monkeypatch.setattr(sqlite_pool, "SQLITE_CONNECTIONS_PER_DB_COUNT", 1)
    monkeypatch.setattr(sqlite_pool, "SQLITE_POOLED_CAPACITY_WAIT_SECONDS", 5)
    ledger = sqlite_pool._CAPACITY
    entered = threading.Event()
    original_wait = ledger.wait_for_progress

    def observe_wait(previous, timeout):
        entered.set()
        return original_wait(previous, timeout)

    monkeypatch.setattr(ledger, "wait_for_progress", observe_wait)
    token = CancellationToken()
    retained = _open(path)
    errors = []

    def reader():
        with bind_cancellation_token(token):
            try:
                with readonly_sqlite_connection(path):
                    pytest.fail("cancelled reader acquired active connection")
            except BaseException as error:
                errors.append(error)

    worker = threading.Thread(target=reader)
    worker.start()
    try:
        assert entered.wait(2)
        token.cancel("stop projection read")
        worker.join(2)
        assert not worker.is_alive() and len(errors) == 1
        assert isinstance(errors[0], ToolCancelled)
        assert retained.execute("SELECT value FROM proof").fetchone() == (17,)
    finally:
        close_runtime_connection(retained)
        worker.join(5)
    assert str(path) not in sqlite_pool.connection_budget_snapshot()["sqlite"]["by_db"]


def test_process_pressure_can_reuse_budget_from_idle_projection_scope(tmp_path):
    first, second = tmp_path / "first.db", tmp_path / "second.db"
    _prepare(first)
    _prepare(second)
    _in_fresh_process(_check_idle_process_capacity, first, second)


def _check_idle_process_capacity(first, second):
    sqlite_pool.SQLITE_CONNECTIONS_PER_PROCESS_COUNT = 1
    with sqlite_connection_scope(True):
        with readonly_sqlite_connection(first, blocking=False) as reader:
            assert reader.execute("SELECT value FROM proof").fetchone() == (17,)
        assert str(first) in sqlite_pool.connection_budget_snapshot()["sqlite"]["by_db"]
        with readonly_sqlite_connection(second, blocking=False) as reader:
            assert reader.execute("SELECT value FROM proof").fetchone() == (17,)
        assert str(first) not in sqlite_pool.connection_budget_snapshot()["sqlite"]["by_db"]
    assert str(second) not in sqlite_pool.connection_budget_snapshot()["sqlite"]["by_db"]


@pytest.mark.skipif(os.name == "nt", reason="POSIX generation fence")
def test_projection_failed_close_keeps_original_ticket_and_fence(tmp_path, monkeypatch):
    from agent_py_agent.agent.io import readonly_sqlite as reader

    path = tmp_path / "projection.db"
    _prepare(path)
    original_factory = reader._ProjectionSQLiteConnection
    may_close = threading.Event()
    originals = []

    class FailingClose(original_factory):
        def close(self):
            if not may_close.is_set():
                originals.append(self)
                raise sqlite3.OperationalError("controlled projection close failure")
            super().close()

    monkeypatch.setattr(reader, "_ProjectionSQLiteConnection", FailingClose)
    monkeypatch.setattr(sqlite_pool, "SQLITE_CONNECTIONS_PER_DB_COUNT", 1)
    try:
        with pytest.raises(ProjectionReadUnavailableError) as failed:
            with readonly_sqlite_connection(path, blocking=False):
                pass
        assert failed.value.effect_outcome == "started"
        assert not is_retryable_projection_read(failed.value)
        assert str(path) in sqlite_pool.connection_budget_snapshot()["sqlite"]["by_db"]
        with pytest.raises(RuntimeDatabaseDeferred, match="generation_busy"):
            with runtime_db_generation_guard(path, exclusive=True, create_intent=False):
                pytest.fail("unconfirmed physical close released a live fence")
    finally:
        may_close.set()
        for original in set(originals):
            close_runtime_connection(original)
    # 排空主动重试 close，但观测到的每次尝试都指向同一物理对象。
    assert len(set(originals)) == 1
    with runtime_db_generation_guard(path, exclusive=True, create_intent=False):
        pass


def test_structural_cause_disallows_localized_deferral():
    error = RuntimeDatabaseDeferred(
        "projection_busy", effect_scope="projection_read", effect_outcome="not_started",
    )
    structural = sqlite3.DatabaseError("unexpected content")
    structural.sqlite_errorcode = sqlite3.SQLITE_NOTADB
    error.__cause__ = structural
    assert not is_retryable_projection_read(error)
    assert classify_sqlite_operational_error(error) == "integrity_review"


def test_tool_promotion_propagates_typed_read_refusal(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from agent_py_agent.agent.agent_core.tool_call_runtime import (
        ToolCallRuntimeRequest,
        _promote_conversation_task_for_work_tool,
    )
    from agent_py_agent.agent.agent_core.tool_loop.round_execution import ToolCallExecuteParams
    from agent_py_agent.agent.conversation import task_promotion
    from agent_py_agent.agent.tooling.models import EffectResolverPolicy, ToolRuntimePolicy
    from agent_py_agent.agent.tooling.runtime_contracts import ToolCall

    path = tmp_path / "projection.db"
    _prepare(path)
    monkeypatch.setattr(sqlite_pool, "SQLITE_CONNECTIONS_PER_DB_COUNT", 1)
    retained = _open(path)

    def promote(*_):
        with readonly_sqlite_connection(path, blocking=False):
            pytest.fail("promotion entered a capacity-blocked projection")

    monkeypatch.setattr(task_promotion, "promote_conversation_task_for_run", promote)
    runtime = SimpleNamespace(
        handler=object(),
        runtime_policy=ToolRuntimePolicy(EffectResolverPolicy(default_effect="mutating"), promotes_task=True),
    )
    params = SimpleNamespace(
        task_attributes={"conversation_thread_id": "thread-1"},
        tool_runtime_snapshot=SimpleNamespace(runtime={"workflow": runtime}.get),
    )
    call = ToolCall(
        call_id="call-1",
        tool_name="workflow",
        arguments={},
        source_protocol="native",
        schema_hash="sha256:workflow",
        run_id="run-1",
        turn_id="turn-1",
        attempt_id="attempt-1",
    )
    request = ToolCallRuntimeRequest(
        agent=SimpleNamespace(_current_run_params=params),
        call=call,
        request=ToolCallExecuteParams(params=params, tool_rounds=1, idx=0, call=call),
    )
    try:
        with pytest.raises(ProjectionReadUnavailableError) as rejected:
            _promote_conversation_task_for_work_tool(request)
        assert rejected.value.reason == "sqlite_connection_capacity_database"
        assert is_retryable_projection_read(rejected.value)
    finally:
        close_runtime_connection(retained)


def test_thread_with_copied_scope_gets_its_own_projection_lease(tmp_path):
    from contextvars import copy_context

    path = tmp_path / "projection.db"
    _prepare(path)
    errors = []

    with sqlite_connection_scope(True):
        with readonly_sqlite_connection(path) as owner:
            def other_thread():
                try:
                    with pytest.raises(SQLiteLeaseExpiredError):
                        owner.execute("SELECT value FROM proof")
                    with readonly_sqlite_connection(path) as separate:
                        assert separate.execute("SELECT value FROM proof").fetchone() == (17,)
                except BaseException as error:
                    errors.append(error)

            context = copy_context()
            thread = threading.Thread(target=context.run, args=(other_thread,))
            thread.start()
            thread.join(5)
            assert not thread.is_alive()
            assert not errors
        assert sqlite_pool.connection_budget_snapshot()["sqlite"]["by_db"][str(path)] == {"in_use": 0, "idle": 1}
    assert str(path) not in sqlite_pool.connection_budget_snapshot()["sqlite"]["by_db"]


@pytest.mark.skipif(not hasattr(os, "fork"), reason="fork-specific SQLite scope ownership")
def test_fork_never_reuses_parent_projection_connection(tmp_path):
    import subprocess
    import sys

    path = tmp_path / "projection.db"
    _prepare(path)
    source = """
import os
import sys
from pathlib import Path
from agent_py_agent.agent.io.readonly_sqlite import readonly_sqlite_connection
from agent_py_agent.agent.io.sqlite_lease import SQLiteLeaseExpiredError
from agent_py_agent.agent.io.sqlite_scope import sqlite_connection_scope

path = Path(sys.argv[1])
with sqlite_connection_scope(True), readonly_sqlite_connection(path) as parent:
    assert parent.execute('SELECT value FROM proof').fetchone() == (17,)
    child = os.fork()
    if child == 0:
        try:
            try:
                parent.execute('SELECT value FROM proof')
            except SQLiteLeaseExpiredError:
                pass
            else:
                raise AssertionError('child borrowed parent SQLite connection')
            with readonly_sqlite_connection(path) as own:
                assert own.execute('SELECT value FROM proof').fetchone() == (17,)
        except BaseException:
            import traceback
            traceback.print_exc()
            os._exit(1)
        os._exit(0)
    assert os.waitstatus_to_exitcode(os.waitpid(child, 0)[1]) == 0
    assert parent.execute('SELECT value FROM proof').fetchone() == (17,)
"""
    result = subprocess.run([sys.executable, "-c", source, str(path)], capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr


@pytest.mark.skipif(os.name == "nt", reason="POSIX unlinked descriptor remains observable")
@pytest.mark.parametrize("sample", ["sidefile_preflight", "wal_recheck", "main_file"])
def test_unlinked_regular_observation_is_only_retryable_for_sidefiles(tmp_path, monkeypatch, sample):
    from pathlib import Path

    from agent_py_agent.agent.io import readonly_sqlite as reader

    path = tmp_path / "projection.db"
    _prepare(path)
    wal = path.with_name(path.name + "-wal")
    shm = path.with_name(path.name + "-shm")
    if sample != "main_file":
        wal.touch(mode=0o600)
        shm.touch(mode=0o600)

    target = path if sample == "main_file" else wal
    expected_sample = 2 if sample == "wal_recheck" else 1
    original = Path.lstat
    samples = 0
    with target.open("rb") as handle:
        def observe(leaf, *args, **kwargs):
            nonlocal samples
            if leaf == target:
                samples += 1
                if samples == expected_sample:
                    target.unlink()
                    info = os.fstat(handle.fileno())
                    assert info.st_nlink == 0
                    return info
            return original(leaf, *args, **kwargs)

        monkeypatch.setattr(Path, "lstat", observe)
        if sample == "wal_recheck":
            with pytest.raises(BlockingIOError):
                reader._read_wal_generation(path)
        else:
            with pytest.raises(ProjectionReadUnavailableError) as failed:
                with readonly_sqlite_connection(path, blocking=False):
                    pytest.fail("unlinked descriptor observation authorized an SQLite read")
            assert is_retryable_projection_read(failed.value) is (sample == "sidefile_preflight")
            assert failed.value.reason == (
                "projection_generation_changed" if sample == "sidefile_preflight" else "projection_path_unverified"
            )


@pytest.mark.skipif(os.name == "nt", reason="POSIX links")
@pytest.mark.parametrize("kind", ["hardlink", "symlink"])
def test_existing_sidecar_links_stay_permanent(tmp_path, kind):
    path = tmp_path / "projection.db"
    _prepare(path)
    protected = tmp_path / "protected"
    protected.write_bytes(b"unchanged")
    journal = path.with_name(path.name + "-journal")
    if kind == "hardlink":
        os.link(protected, journal)
    else:
        journal.symlink_to(protected)
    with pytest.raises(ProjectionReadUnavailableError) as failed:
        with readonly_sqlite_connection(path, blocking=False):
            pytest.fail("linked sidecar authorized an SQLite read")
    assert failed.value.reason == "projection_path_unverified"
    assert not is_retryable_projection_read(failed.value)
    assert protected.read_bytes() == b"unchanged"
