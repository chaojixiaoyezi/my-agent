"""Darwin 本地文件修订源；只读信号，不启动 Gateway、工作线程或外部程序。"""
from __future__ import annotations

import sys

import pytest

from agent_py_agent.agent import owner_wake_discovery as discovery
from agent_py_agent.tests import test_idle_discovery_revisions as support
from agent_py_agent.tests.test_idle_discovery_revisions import (
    _inline_empty_process_store as _inline_empty_process_store,
)

pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="Darwin vnode observation")


@pytest.fixture(autouse=True)
def _real_changes(monkeypatch, tmp_path):
    def create(owners):
        assert owners.resolve().is_relative_to(tmp_path.resolve())
        result = discovery.QuietOwnerRevisions.create(owners)
        assert result is not None
        return result

    monkeypatch.setattr(support, "_SyntheticChanges", create)


def test_real_notification_and_absent_storage_without_hints(tmp_path, monkeypatch):
    with support._fixture(tmp_path, 5) as (homes, hints, worker):
        assert support._collect(hints) == (5, [])
        support._drain(hints)
        feed = hints.discovery.revisions
        assert len(feed.watched) == 5 and len(feed.handles) == 20
        # 改写原 inode 而不是所属目录，且不调用网关提示。
        home = homes[-1]
        store = home / "data/scheduler/store.json"
        store.write_text('{"jobs":{"scheduled":{"status":"active","next_run_at":1}}}')
        assert support._collect(hints) == (1, [home.name])
        other = homes[1]
        (other / "data/local_store.sqlite3").touch()
        selected = []
        monkeypatch.setattr(worker, "_advance_owner", lambda owner, _idle: selected.append(owner) or True)
        support._upgrade(worker)
        assert other in selected
        assert homes[2] not in selected
    assert feed.queue.closed and not feed.handles


def test_real_capacity_returns_to_ordinary_cadence(tmp_path, monkeypatch):
    with support._fixture(tmp_path, 2) as (homes, hints, _):
        feed = hints.discovery.revisions
        feed.capacity = 4
        assert support._collect(hints) == (2, [])
        assert len(feed.watched) == 1 and len(feed.retry) == 1 and len(feed.handles) == 4
        store = homes[-1] / "data/scheduler/store.json"
        store.write_text('{"runs":{"example":{"status":"queued"}}}')
        from types import SimpleNamespace

        now = discovery.time.time() + 61
        later = discovery.time.monotonic() + 61
        clock = SimpleNamespace(time=lambda: now, time_ns=lambda: int(now * 1e9),
                                monotonic=lambda: later, perf_counter=discovery.time.perf_counter)
        monkeypatch.setattr(discovery, "time", clock)
        assert support._collect(hints) == (1, [homes[-1].name])


def test_idle_minute_with_real_local_events(tmp_path, monkeypatch):
    observations = {}
    for size in (20, 200):
        with monkeypatch.context() as patch:
            observations[size] = support._minute(tmp_path / str(size), size, patch)
    print("local-minute", observations)
    for lane, large in observations[200].items():
        assert large.get("probe", 0) <= 2
        for key, number in large.items():
            assert number <= observations[20][lane].get(key, 0) + 4


def test_full_native_batch_drops_all_tickets(tmp_path):
    with support._fixture(tmp_path, 3) as (homes, hints, _):
        assert support._collect(hints) == (3, [])
        feed = hints.discovery.revisions
        feed.batch = 1
        (homes[1] / "data/scheduler/store.json").write_text('{"runs":{"sample":{"status":"queued"}}}')
        assert support._collect(hints) == (3, [homes[1].name])
        assert not feed.handles and feed.queue.closed and hints.discovery.revisions is None


def test_replacing_binding_retires_borrowed_descriptors(tmp_path):
    with support._fixture(tmp_path, 3) as (_, hints, _):
        assert support._collect(hints) == (3, [])
        old = hints.discovery.revisions
        assert len(old.handles) == 12
        replacement = discovery.bind_owner_activity_index(hints.home.owners_dir, hints.index,
                                                          sweep_seconds=120, freshness_seconds=60)
        try:
            assert old.queue.closed and not old.handles
        finally:
            replacement.close()
