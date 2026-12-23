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
                assert kept_files.exists(paths.inbox / "a.json")
    assert len(checks) == 3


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
