"""网关库在一次唤醒里只核对一次有没有被换掉；统计线程在库里数完就按心跳的间隔等，不再每 0.1 秒问一次。"""
from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.gateway_parts import io
from agent_py_agent.agent.runtime_db.recovery_guard import sqlite_wakeup
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.cli import gateway_loops


@pytest.fixture
def paths(tmp_path):
    root = tmp_path / "gateway"
    found = SimpleNamespace(root=root, inbox=root / "requests" / "pending", processing=root / "requests" / "processing")
    found.inbox.mkdir(parents=True)
    found.processing.mkdir()
    return found


def _put(directory, name):
    kept_files.write(directory / name, b"{}")


def test_identity_of_the_gateway_database_is_checked_once_per_wakeup(paths, monkeypatch):
    _put(paths.inbox, "a.json")
    checks = []
    real = kept_files._stat_db_identity
    monkeypatch.setattr(kept_files, "_stat_db_identity", lambda path: checks.append(path) or real(path))
    for _ in range(3):
        with sqlite_wakeup():
            for _again in range(5):
                _put(paths.inbox, "a.json")
                assert kept_files.exists(paths.inbox / "a.json")
    assert len(checks) == 3


def _three_wakeups_that_only_read(paths, monkeypatch):
    checks = []
    real = kept_files._stat_db_identity
    monkeypatch.setattr(kept_files, "_stat_db_identity", lambda path: checks.append(path) or real(path))
    for _ in range(3):
        with sqlite_wakeup():
            for _again in range(5):
                assert kept_files.exists(paths.inbox / "a.json")
    return len(checks)


def test_threads_that_only_read_share_the_latest_check(paths, monkeypatch):
    _put(paths.inbox, "a.json")
    assert _three_wakeups_that_only_read(paths, monkeypatch) <= 1


def test_a_reader_checks_again_after_the_trusted_time(paths, monkeypatch):
    _put(paths.inbox, "a.json")
    monkeypatch.setattr(kept_files, "CACHE_TRUST_AGE_SECONDS", 0)
    assert _three_wakeups_that_only_read(paths, monkeypatch) == 3


def test_a_writer_notices_a_replaced_database_at_once(paths, monkeypatch):
    """只读的刚核对过，也不能让要写的接着写进已经被换掉的旧库。"""
    _put(paths.inbox, "a.json")
    assert kept_files.exists(paths.inbox / "a.json")
    db = paths.root / "gateway_state.sqlite3"
    kept_files.close_connections(paths.root, scope="gateway")
    assert kept_files.exists(paths.inbox / "a.json")
    old = db.with_name("old.sqlite3")
    db.rename(old)
    for suffix in ("-wal", "-shm"):
        db.with_name(db.name + suffix).unlink(missing_ok=True)
    _put(paths.inbox, "b.json")
    assert db.exists() and kept_files.exists(paths.inbox / "b.json")


def test_statistics_from_the_database_wait_for_the_heartbeat_interval(paths, monkeypatch):
    _put(paths.inbox, "a.json")
    waits, done = [], threading.Event()

    def ticks(stop_event, tick, site, success_wait, **kwargs):
        if site.loop != "heartbeat-queue-stats":
            assert done.wait(10)
            return
        tick()
        waits.append(success_wait(None))
        done.set()

    monkeypatch.setattr(gateway_loops, "_run_periodic_ticks", ticks)
    gateway_loops._gateway_heartbeat_loop(SimpleNamespace(paths=paths), threading.Event())
    assert waits == [gateway_loops.GATEWAY_HEARTBEAT_INTERVAL_SECONDS]


def test_statistics_from_the_database_follow_the_rows(paths):
    _put(paths.inbox, "a.json")
    _put(paths.inbox, "b.json")
    census = io.GatewayQueueCensus(paths, page=1)
    try:
        assert census.sample().counts() == {"pending": 2, "processing": 0}
        kept_files.move(paths.inbox / "a.json", paths.processing / "a.json")
        assert census.sample().counts() == {"pending": 1, "processing": 1}
    finally:
        census.close()
