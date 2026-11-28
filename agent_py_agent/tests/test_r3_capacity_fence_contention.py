import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, contextmanager, nullcontext

import pytest

from agent_py_agent.agent.common.json_io import locked_json_path
from agent_py_agent.agent.io import sqlite_pool
from agent_py_agent.agent.runtime_db.recovery_guard import RuntimeDatabaseDeferred
from agent_py_agent.agent.subagents.services.persistence import owner_capacity
from agent_py_agent.agent.subagents.services.persistence.run_index import SubagentRunIndex
from agent_py_agent.tests.test_s3_7_pooled_sqlite_shared_idle import pool as isolated_sqlite_pool

shared_pool = isolated_sqlite_pool


@contextmanager
def _foreign_sqlite_writer(path):
    with closing(sqlite3.connect(path)) as db:
        db.execute("BEGIN IMMEDIATE")
        yield


@pytest.mark.parametrize("contended", ["writer", "cold_file_guard", "sqlite"])
def test_short_commit_refuses_while_holder_is_still_active(tmp_path, contended):
    index = SubagentRunIndex(tmp_path)
    if contended == "cold_file_guard":
        index._pool.bump_generation()
        holder = locked_json_path(tmp_path / ".run-index-access.guard")
    elif contended == "writer":
        holder = index._pool._state()[1].writer
    else:
        holder = _foreign_sqlite_writer(index.path)

    def attempt():
        with sqlite_pool.nonblocking_sqlite_checkout(), index.connect(write=True):
            pytest.fail("短提交进入了仍由其他执行者持有的写事务")

    with ThreadPoolExecutor(max_workers=1) as workers:
        with holder:
            future = workers.submit(attempt)
            expected = sqlite3.OperationalError if contended == "sqlite" else BlockingIOError
            with pytest.raises(expected) as refused:
                future.result(timeout=2)
            if contended == "sqlite":
                assert refused.value.sqlite_errorcode == sqlite3.SQLITE_BUSY
    with index.connect(write=True) as db:
        assert db.execute("PRAGMA busy_timeout").fetchone() == (5000,)


def test_short_borrow_restores_shared_connection_and_nested_policy(shared_pool):
    with shared_pool.checkout() as db:
        db.execute("PRAGMA busy_timeout=1234").close()
    with sqlite_pool.nonblocking_sqlite_checkout():
        with sqlite_pool.nonblocking_sqlite_checkout(), shared_pool.checkout() as borrowed:
            assert borrowed is db
            assert borrowed.execute("PRAGMA busy_timeout").fetchone() == (0,)
        assert not sqlite_pool.sqlite_checkout_may_wait()
        with ThreadPoolExecutor(max_workers=1) as workers:
            assert workers.submit(sqlite_pool.sqlite_checkout_may_wait).result(timeout=2)
    with shared_pool.checkout() as borrowed:
        assert borrowed is db
        assert borrowed.execute("PRAGMA busy_timeout").fetchone() == (1234,)


def test_short_commit_does_not_enter_capacity_wait_queue(tmp_path, monkeypatch):
    index = SubagentRunIndex(tmp_path)
    index._pool.bump_generation()
    with ExitStack() as tickets:
        with pytest.raises(RuntimeDatabaseDeferred) as ordinary:
            for _ in range(sqlite_pool.sqlite_capacity_limits()["per_db"] + 1):
                tickets.callback(sqlite_pool.reserve_sqlite_connection(index.path).release)
        monkeypatch.setattr(sqlite_pool._CAPACITY, "fifo_turn",
                            lambda *_: pytest.fail("短提交进入了容量等待队列"))
        with pytest.raises(RuntimeDatabaseDeferred) as refused:
            with sqlite_pool.nonblocking_sqlite_checkout(), index.connect(write=True):
                pytest.fail("短提交越过容量上限")
        assert refused.value.reason == ordinary.value.reason


@pytest.mark.parametrize("short", [True, False])
def test_settle_failure_keeps_durable_intent_and_respects_synchronous_scope(tmp_path, monkeypatch, short):
    index = SubagentRunIndex(tmp_path, capacity_directory=tmp_path)
    with index.connect(write=True) as local:
        intent = owner_capacity.stage_capacity_changes(index, local, {"worker": (1,)})
    projection, project, generation, token, _ = intent
    scheduled = []

    def fail_write(*args):
        raise sqlite3.OperationalError("simulated settlement interruption")

    def note_followup(directory, *, ensure_followup):
        scheduled.append((directory, ensure_followup))

    with monkeypatch.context() as patch:
        patch.setattr(owner_capacity, "_settle_run_intent", fail_write)
        patch.setattr(owner_capacity, "_start_owner_capacity_maintenance", note_followup)
        with sqlite_pool.nonblocking_sqlite_checkout() if short else nullcontext():
            owner_capacity.settle_capacity_changes(intent)
    assert scheduled == ([] if short else [(projection.workspace, True)])
    with projection.committed() as db:
        assert db.execute("SELECT active,generation,intent FROM occupancy WHERE project=? AND run_id='worker'",
                          (project,)).fetchone() == (1, generation, token)
    owner_capacity.settle_capacity_changes(intent)
    with projection.committed() as db:
        assert db.execute("SELECT active,intent FROM occupancy WHERE project=? AND run_id='worker'",
                          (project,)).fetchone() == (1, None)
