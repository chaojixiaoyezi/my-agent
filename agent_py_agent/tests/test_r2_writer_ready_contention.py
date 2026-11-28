"""真实 ready 规范写入在共享线程锁争用时保留健康 SQLite 租期。"""

import sqlite3
import threading
from contextlib import closing

import pytest

from agent_py_agent.agent.gateway_parts import io, recovery_pending_index, request_ready_index
from agent_py_agent.agent.io import sqlite_pool


def test_ready_busy_competitors_do_not_reopen_healthy_writer(tmp_path, monkeypatch):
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
        io.write_json_file_atomic(inbox / f"{name}.json", {
            "id": name, "kind": "ask", "status": "pending", "user_id": "local-fixture",
            "created_at": 1.0, "not_before_at": 0,
        }, **options)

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
        assert control_opens == 1

        writer = threading.Thread(target=run_writer, name="ready-fixture-writer")
        writer.start()
        busy = 0
        try:
            for index in range(rounds):
                registered.wait(timeout=10)
                with pytest.raises(BlockingIOError, match="共享文件线程锁繁忙"):
                    publish(f"refused-{index}", blocking=False)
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
        assert reopened == 0
    finally:
        sqlite_pool.invalidate(path)


def test_scoped_retirement_respects_original_idle_clock_and_active_lease(tmp_path):
    first = tmp_path / "first.sqlite3"
    other = tmp_path / "other.sqlite3"
    connect = recovery_pending_index.private_projection_connection
    with connect(other) as db:
        db.execute("CREATE TABLE sample(value)")
    try:
        with connect(first) as db:
            db.execute("CREATE TABLE sample(value)")
            assert sqlite_pool.retire_idle_connections(path=first, now=float("inf")) == 0
            assert db.execute("SELECT count(*) FROM sample").fetchone() == (0,)
        assert sqlite_pool.retire_idle_connections(path=first) == 0
        assert sqlite_pool.retire_idle_connections(path=first, now=float("inf")) == 1
        held = sqlite_pool.held_connections_by_db()
        assert str(first) not in held
        assert held[str(other)] == {"in_use": 0, "idle": 1}
    finally:
        sqlite_pool.invalidate(first)
        sqlite_pool.invalidate(other)


def test_independent_file_lock_busy_keeps_idle_writer(tmp_path):
    from agent_py_agent.agent.common import json_io

    if json_io.fcntl is None:
        pytest.skip("requires independent POSIX flock descriptors")
    path = tmp_path / "ready.sqlite3"
    connect = recovery_pending_index.private_projection_connection
    with connect(path) as original:
        original.execute("CREATE TABLE sample(value)")
    try:
        # 模拟独立文件描述符占锁，不占用路径的进程内线程锁。
        with json_io._locked_file_path(path):
            with pytest.raises(BlockingIOError):
                with connect(path, blocking=False):
                    pytest.fail("file lock holder must exclude the ready writer")
        with connect(path) as following:
            assert following is original
    finally:
        sqlite_pool.invalidate(path)
