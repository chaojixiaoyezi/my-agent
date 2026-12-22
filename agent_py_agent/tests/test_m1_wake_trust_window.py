"""按线程的调度候选可以等到目录刻度稳定；权威报告不能用未核实名单证明没有工作。"""
import errno
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common import cache_freshness
from agent_py_agent.agent.conversation import (
    ConversationStore,
    store_index,
    store_wakes,
    thread_ready_index,
)

_NS = 1_000_000_000


@pytest.fixture
def wakes(tmp_path, monkeypatch):
    store = ConversationStore(tmp_path / "conversations")
    one, two = [
        store.threads.get_or_create({"canonical_user_id": "u", "channel": "internal",
                                    "channel_conversation_id": name, "channel_user_id": "u"}).thread_id
        for name in ("first", "second")
    ]
    queue = store.storage.wake_queue_dir / "urgent"
    start = 2_000_000_000 * _NS
    clock = SimpleNamespace(now=start - 5 * _NS, stamp=start - 5 * _NS)
    monkeypatch.setattr(cache_freshness, "time", SimpleNamespace(time=lambda: clock.now / _NS))
    fingerprint = store_index._directory_fingerprint

    def coarse(directory):
        stamp = fingerprint(directory)
        return (*stamp[:2], clock.stamp, clock.stamp) if directory == queue and stamp is not None else stamp

    monkeypatch.setattr(store_index, "_directory_fingerprint", coarse)
    monkeypatch.setattr(thread_ready_index, "_directory_fingerprint", coarse)
    write = store_wakes.write_json_file_atomic

    def publish(neighbor=None):
        def atomic(path, data, *args, **kwargs):
            write(path, data, *args, **kwargs)
            if path.parent == queue:
                clock.stamp = clock.now
                if neighbor is not None:
                    signal_id, thread_id = neighbor
                    staged = tmp_path / "staged"
                    staged.write_text(json.dumps(dict(data, wake_signal_id=signal_id, thread_id=thread_id)))
                    staged.replace(queue / (signal_id + ".json"))

        with monkeypatch.context() as change:
            change.setattr(store_wakes, "write_json_file_atomic", atomic)
            return store.wakes.raise_signal({"thread_id": one, "urgency": "urgent"}).wake_signal_id

    def ordinary(thread=one):
        return {row.wake_signal_id for row in store.wakes.pending(thread_id=thread, include_normal=False, limit=0)}

    def report(thread=one):
        rows, errors = store.wakes.pending_report(thread_id=thread, include_normal=False, limit=0)
        return {row.wake_signal_id for row in rows}, errors

    seed = publish()
    clock.now = start
    assert ordinary() == ordinary() == {seed}
    listed, sql = [], []

    def count(original):
        def observe(path="."):
            if not isinstance(path, int) and Path(path) == queue:
                listed.append(clock.now - start)
            return original(path)
        return observe

    monkeypatch.setattr(os, "listdir", count(os.listdir))
    monkeypatch.setattr(os, "scandir", count(os.scandir))
    db = thread_ready_index._active(queue.absolute()).db
    db.set_trace_callback(lambda statement: sql.append(clock.now - start) if statement == "SELECT name FROM files" else None)
    return SimpleNamespace(clock=clock, start=start, one=one, two=two, queue=queue, seed=seed,
                           publish=publish, ordinary=ordinary, report=report, listed=listed, sql=sql)


def test_same_tick_neighbor_visible_on_first_settled_read(wakes):
    owned = wakes.publish(("wake-neighbor", wakes.one))
    wakes.clock.now = wakes.start + 1_999_000_000
    assert {wakes.seed, owned} <= wakes.ordinary()
    assert (wakes.listed, wakes.sql) == ([], [])
    wakes.clock.now = wakes.start + 2 * _NS
    assert wakes.ordinary() == {wakes.seed, owned, "wake-neighbor"}
    assert wakes.listed == wakes.sql == [2 * _NS]
    assert wakes.ordinary() == {wakes.seed, owned, "wake-neighbor"}
    assert wakes.listed == wakes.sql == [2 * _NS]


def test_fifty_immediate_reads_reconcile_two_windows_without_starving(wakes):
    neighbors = {0: ("wake-first", wakes.one), 21: ("wake-second", wakes.one)}
    for i in range(50):
        wakes.clock.now = wakes.start + i * 100_000_000
        own = wakes.publish(neighbors.get(i))
        seen = wakes.ordinary()
        assert own in seen
        if i >= 20:
            assert "wake-first" in seen
        if i >= 40:
            assert "wake-second" in seen
    assert wakes.listed == wakes.sql == [2 * _NS, 4 * _NS]


def test_authoritative_negative_never_hides_another_threads_work(wakes):
    wakes.publish(("wake-other-thread", wakes.two))
    wakes.ordinary(wakes.two)
    assert wakes.report(wakes.two) == ({"wake-other-thread"}, [])


def test_due_authoritative_eio_is_typed_and_recovers(wakes, monkeypatch):
    own = wakes.publish(("wake-neighbor", wakes.one))
    wakes.clock.now = wakes.start + 2 * _NS

    def fault(original):
        def rejected(path="."):
            if not isinstance(path, int) and Path(path) == wakes.queue:
                raise OSError(errno.EIO, "ordinary directory I/O fault", str(wakes.queue))
            return original(path)
        return rejected

    with monkeypatch.context() as io:
        io.setattr(os, "listdir", fault(os.listdir))
        io.setattr(os, "scandir", fault(os.scandir))
        shown, errors = wakes.report()
        assert shown == set()
        assert [(e["path"], e["error_type"], e["errno"]) for e in errors] == [(str(wakes.queue), "OSError", errno.EIO)]
    assert wakes.report() == ({wakes.seed, own, "wake-neighbor"}, [])
