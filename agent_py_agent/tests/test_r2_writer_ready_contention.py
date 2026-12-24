"""真实 ready 规范写入在共享线程锁争用时保留健康 SQLite 租期。"""

import sqlite3
import threading
from contextlib import closing

import pytest

from agent_py_agent.agent.gateway_parts import io, recovery_pending_index, request_ready_index
from agent_py_agent.agent.io import sqlite_pool
from agent_py_agent.agent.user_space import kept_files


@pytest.fixture(autouse=True)
def _isolate_idle_writers():
    """共享进程中为每例清出空闲缓存，保留活跃租期和池的原有容量。"""
    sqlite_pool.retire_idle_connections(now=sqlite_pool._now() + sqlite_pool.SQLITE_POOL_IDLE_TIMEOUT_SECONDS)
    with kept_files.writable_process_scope(False):
        yield
    sqlite_pool.retire_idle_connections(now=sqlite_pool._now() + sqlite_pool.SQLITE_POOL_IDLE_TIMEOUT_SECONDS)


@pytest.fixture
def retains_writer():
    # 旧 sqlite3 不能禁用关闭时的 WAL 检查点，生产路径对这种连接执行逐次物理关闭。
    with closing(sqlite3.connect(":memory:")) as probe:
        return recovery_pending_index._set_projection_close_checkpoint(probe, disabled=True)


def test_ready_busy_competitors_do_not_reopen_healthy_writer(tmp_path, monkeypatch, retains_writer):
    inbox = tmp_path / "requests" / "pending"
    inbox.mkdir(parents=True)
    path = request_ready_index._database(inbox)
    opened = []
    original_open = recovery_pending_index.open_budgeted_sqlite
    original_register = request_ready_index._register_pending_change
    rounds = 60
    registered = threading.Barrier(2)
    refused = threading.Barrier(2)
    finished = []
    writer_errors = []

    def open_writer(database, *args, **options):
        result = original_open(database, *args, **options)
        if database == path:
            opened.append(result)
        return result

    def publish(name, **options):
        before = len(opened)
        io.write_json_file_atomic(inbox / f"{name}.json", {
            "id": name, "kind": "ask", "status": "pending", "user_id": "local-fixture",
            "created_at": 1.0, "not_before_at": 0,
        }, **options)
        if not retains_writer:
            # pending 登记与清 dirty 是两笔独立事务，均应在本次发布返回前关闭。
            assert len(opened) == before + 2
            assert all(sqlite_pool.physical_sqlite_close_confirmed(db) for db in opened[before:])

    def hold_registration(db, request_path, revision, **options):
        result = original_register(db, request_path, revision, **options)
        if request_path.name.startswith("accepted-"):
            # 原 SQL 已进入事务，而 canonical 发布仍在外层，供另一线程确定性试锁。
            assert db.in_transaction
            registered.wait(timeout=10)
            refused.wait(timeout=10)
        return result

    def run_writer():
        try:
            for index in range(rounds):
                publish(f"accepted-{index}")
            finished.append(True)
        except BaseException as error:
            writer_errors.append(error)
            registered.abort()
            refused.abort()

    monkeypatch.setattr(recovery_pending_index, "open_budgeted_sqlite", open_writer)
    monkeypatch.setattr(request_ready_index, "_register_pending_change", hold_registration)

    try:
        for index in range(rounds):
            publish(f"control-{index}")
        control_opens = len(opened)
        assert control_opens == (1 if retains_writer else 2 * rounds)

        writer = threading.Thread(target=run_writer, name="ready-fixture-writer")
        writer.start()
        busy = 0
        try:
            for index in range(rounds):
                registered.wait(timeout=10)
                before_refusal = len(opened)
                with pytest.raises(BlockingIOError, match="共享文件线程锁繁忙"):
                    publish(f"refused-{index}", blocking=False)
                assert len(opened) == before_refusal
                busy += 1
                assert not (inbox / f"refused-{index}.json").exists()
                refused.wait(timeout=10)
        except BaseException:
            registered.abort()
            refused.abort()
            raise
        finally:
            writer.join(timeout=10)
        assert not writer.is_alive() and finished == [True] and not writer_errors, writer_errors

        with closing(sqlite3.connect(path)) as db:
            rows = db.execute("SELECT name, dirty FROM requests").fetchall()
        assert len(rows) == 2 * rounds
        assert all(not dirty and not name.startswith("refused-") for name, dirty in rows)
        assert len(list(inbox.glob("*.json"))) == 2 * rounds
        assert busy == rounds
        reopened = len(opened) - control_opens
        print(f"P-5 ready: control={rounds} writes/{control_opens} opens, "
              f"contended={rounds} writes/{busy} path_busy/{reopened} reopens, durable_rows={len(rows)}")
        assert reopened == (0 if retains_writer else 2 * rounds)
        if not retains_writer:
            assert str(path) not in sqlite_pool.held_connections_by_db()
    finally:
        sqlite_pool.invalidate(path)


def test_scoped_retirement_respects_original_idle_clock_and_active_lease(tmp_path, retains_writer):
    first = tmp_path / "first.sqlite3"
    other = tmp_path / "other.sqlite3"
    connect = recovery_pending_index.private_projection_connection
    with connect(other) as other_db:
        other_db.execute("CREATE TABLE sample(value)")
    try:
        with connect(first) as db:
            db.execute("CREATE TABLE sample(value)")
            assert sqlite_pool.retire_idle_connections(path=first, now=float("inf")) == 0
            assert db.execute("SELECT count(*) FROM sample").fetchone() == (0,)
        assert sqlite_pool.retire_idle_connections(path=first) == 0
        assert sqlite_pool.retire_idle_connections(path=first, now=float("inf")) == int(retains_writer)
        held = sqlite_pool.held_connections_by_db()
        assert str(first) not in held
        if retains_writer:
            assert held[str(other)] == {"in_use": 0, "idle": 1}
        else:
            assert str(other) not in held
            assert sqlite_pool.physical_sqlite_close_confirmed(other_db)
            assert sqlite_pool.physical_sqlite_close_confirmed(db)
    finally:
        sqlite_pool.invalidate(first)
        sqlite_pool.invalidate(other)


def test_independent_file_lock_busy_keeps_idle_writer(tmp_path, retains_writer):
    from agent_py_agent.agent.common import json_io

    if json_io.fcntl is None:
        pytest.skip("requires independent POSIX flock descriptors")
    path = tmp_path / "ready.sqlite3"
    connect = recovery_pending_index.private_projection_connection
    with connect(path) as original:
        original.execute("CREATE TABLE sample(value)")
        original.execute("INSERT INTO sample VALUES (1)")
    try:
        # 模拟独立文件描述符占锁，不占用路径的进程内线程锁。
        with json_io._locked_file_path(path):
            with pytest.raises(BlockingIOError):
                with connect(path, blocking=False):
                    pytest.fail("file lock holder must exclude the ready writer")
        with connect(path) as following:
            assert (following is original) == retains_writer
            assert following.execute("SELECT value FROM sample").fetchall() == [(1,)]
        if not retains_writer:
            assert sqlite_pool.physical_sqlite_close_confirmed(original)
            assert sqlite_pool.physical_sqlite_close_confirmed(following)
    finally:
        sqlite_pool.invalidate(path)
