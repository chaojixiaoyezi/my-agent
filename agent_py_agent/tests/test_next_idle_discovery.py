"""发现器安静时逐户计费，外部写回仍由原判据发现。"""
from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import time
from contextlib import closing, contextmanager
from types import SimpleNamespace

import pytest

from agent_py_agent.agent import owner_activity_index as activity
from agent_py_agent.agent import owner_wake_discovery as discovery
from agent_py_agent.agent.common import cache_freshness, settled_files
from agent_py_agent.agent.user_space import owner_directory_index
from agent_py_agent.tests.test_hist_people import _gateway, _history, _measure
from agent_py_agent.tests.test_quiet_owner_probe import _Rig

KEPT_VIEW = False


@pytest.mark.parametrize("kind", ("main", "user"))
@pytest.mark.parametrize("history", (45_000, 450_000))
def test_quiet_sources_and_independent_writers(tmp_path, monkeypatch, kind, history, capsys):
    rig = _Rig(tmp_path, kind, monkeypatch)
    try:
        _history(rig.home, history)
        rig.curated()
        schedule = rig.home / "data/scheduler/store.json"
        schedule.parent.mkdir(parents=True, exist_ok=True)
        schedule.write_text('{"jobs":{},"runs":{}}')
        rig.settle("none")
        result, paths, calls = _measure(monkeypatch, rig.home, rig.look)
        assert result == ("none", True)
        inspected = []
        for name in ("_owner_has_hard_facts", "_owner_has_soft_facts", "_has_due_scheduler_fact"):
            original = getattr(discovery, name)

            def record(*args, _fn=original, **kwargs):
                inspected.append(_fn.__name__)
                return _fn(*args, **kwargs)

            monkeypatch.setattr(discovery, name, record)
        raw, reads = type(schedule).read_text, []

        def observe(path, *args, **kwargs):
            if path == rig.home / "memory/curator/state.json":
                reads.append(path)
            return raw(path, *args, **kwargs)

        monkeypatch.setattr(type(schedule), "read_text", observe)
        # 另一个进程在原文件就地写入。不能只看上级目录或本进程序号。
        subprocess.run([sys.executable, "-I", "-c", """
import sys
from pathlib import Path
Path(sys.argv[1]).write_text('{"runs":{"new":{"status":"queued"}},"jobs":{}}')
""", str(schedule)], check=True)
        assert rig.look() == ("hard", False)
        with capsys.disabled():
            print("quiet", kind, history, "owner", len(paths), "all", dict(calls), "changed", inspected, "curator", len(reads), flush=True)
        if sys.platform == "darwin":
            assert len(paths) <= 5
        assert inspected == ["_has_due_scheduler_fact"]
        assert not reads
        schedule.write_text('{"jobs":{},"runs":{}}')
        rig.settle("none")
        db = rig.home / "runtime.db"
        with closing(sqlite3.connect(db)) as connection:
            connection.execute("BEGIN")
            connection.execute("SELECT 1 FROM wake_queue LIMIT 1").fetchone()
            before = db.stat().st_mtime_ns
            subprocess.run([sys.executable, "-I", "-c", """
import sqlite3,sys
db=sqlite3.connect(sys.argv[1])
with db:
    db.execute("INSERT INTO wake_queue(wake_id,root_task_id,next_due_at,created_at,updated_at) VALUES('new','new',1,1,1)")
db.close()
""", str(db)], check=True)
            assert db.stat().st_mtime_ns == before
            assert rig.look() == ("hard", False)
    finally:
        rig.hints.close()


@pytest.mark.skipif(sys.platform != "darwin", reason="本机目录通知")
@pytest.mark.parametrize("history", (45_000, 450_000))
def test_subscribed_ancestor_change_and_descriptor_return(tmp_path, monkeypatch, history):
    rig = _Rig(tmp_path, "user", monkeypatch)
    try:
        _history(rig.home, history)
        rig.curated()
        folder = rig.home / "agents/old"
        folder.mkdir(parents=True)
        state = folder / "state.json"
        state.write_text('{"run_id":"old","status":"DONE"}')
        rig.settle("none")
        feed = rig.hints.discovery._settled[rig.key].watched.subscription.feed
        assert 0 < len(feed.handles) <= feed.capacity
        stamp = time.time() - 60
        folder.rename(rig.home / "previous")
        folder.mkdir()
        state.write_text('{"run_id":"old","status":"DONE","runtime_closeout_pending":true}')
        os.utime(folder, (stamp, stamp))
        assert rig.look() == ("hard", False)
        assert not feed.handles
    finally:
        rig.hints.close()
    assert feed.queue.closed


@contextmanager
def _subscribed_page(tmp_path, monkeypatch, directories, history):
    with _gateway(tmp_path, history, 100) as (hints, owners, _):
        probe = hints.discovery
        if directories:
            probe.activate_revisions(hints._source_current)
        stores = {}
        for key in owners[:2]:
            home = hints.home.owners_dir / "providers/feishu/users" / key[-1]
            store = stores[key] = home / "data/scheduler/store.json"
            store.parent.mkdir(parents=True)
            store.write_text('{"jobs":{},"runs":{}}')
            # 多个旧任务使调度账本处在订阅范围，排除每户仍逐项现查的路径。
            for n in range(5):
                folder = home / "agents" / f"old-{n}"
                folder.mkdir(parents=True)
                (folder / "state.json").write_text('{"status":"DONE"}')
        clock = SimpleNamespace(now=time.time(), tick=time.monotonic(), perf_counter=time.perf_counter)
        clock.time = lambda: clock.now
        clock.time_ns = lambda: int(clock.now * 1e9)
        clock.monotonic = lambda: clock.tick
        for module in (discovery, activity, cache_freshness, settled_files, owner_directory_index):
            monkeypatch.setattr(module, "time", clock)

        def page(limit=16):
            return probe.page(hints.home.owners_dir, limit=limit, after_cursor=None)

        for _ in range(4):
            clock.now += 121
            clock.tick += 121
            for _ in range(32):
                if page().next_cursor is None:
                    break
            else:
                pytest.fail("预热未完成")
        feed = probe.revisions if directories else probe._source_feed
        assert feed is not None and not feed.dirty
        for key in stores:
            watch = probe._settled[key].watched
            assert watch.subscription.feed is feed and watch.subscription.valid
            assert "data/scheduler/store.json" in watch.paths
            assert "data/scheduler/store.json" not in watch.subscription.paths
        clock.now += 121
        clock.tick += 121
        yield probe, feed, stores, page


@pytest.mark.skipif(sys.platform != "darwin", reason="本机文件通知")
@pytest.mark.parametrize("directories", (False, True))
@pytest.mark.parametrize("history,limit,phase", ((45_000, 16, "end"), (450_000, 128, "end"),
                                                (45_000, 128, "visit"), (45_000, 16, "start")))
def test_incomplete_notices_continue_search(tmp_path, monkeypatch, directories, history, limit, phase):
    with _subscribed_page(tmp_path, monkeypatch, directories, history) as (probe, feed, stores, page):
        # 目录整体可观察时也要触发本轮磁盘分页，分别让故障落在首片和末片。
        (feed.owners / "providers/feishu/users/new").mkdir()
        first, second = stores
        visit, note, publish = probe._look, probe._note_quiet_facts, probe.index.note_facts_page
        published, completed = [], []

        def change():
            feed.batch = 1
            stores[first].write_text('{"jobs":{},"runs":{"late":{"status":"queued"}}}')

        def between(key, target, looks):
            if key == second:
                assert first in looks.rows
                change()
            return visit(key, target, looks)

        def late_change(looks):
            assert stores.keys() <= looks.rows.keys()
            change()
            note(looks)

        def record(rows, *, revision):
            published.extend(key for key, _, _ in rows)
            return publish(rows, revision=revision)

        with monkeypatch.context() as patch:
            if phase == "end":
                patch.setattr(probe, "_note_quiet_facts", late_change)
            elif phase == "visit":
                patch.setattr(probe, "_look", between)
            else:
                change()
            patch.setattr(probe.index, "note_facts_page", record)
            patch.setattr(probe, "on_sweep_complete", completed.append)
            current = page(limit)
        assert feed.queue.closed and not feed.handles
        assert not published and True not in completed
        assert current.next_cursor is not None and probe.next_sweep_at <= discovery.time.monotonic()
        # 无需等下一次常规发现，在本轮续扫里看见原地改写的调度。
        found = []
        for _ in range(16):
            follow = page(limit)
            found.extend(owner.owner_id for owner in follow.hard_owners)
            if follow.next_cursor is None:
                break
        assert first[-1] in found and follow.next_cursor is None
        assert probe.next_sweep_at > discovery.time.monotonic()


@pytest.mark.skipif(sys.platform != "darwin", reason="本机文件通知")
@pytest.mark.parametrize("directories", (False, True))
@pytest.mark.parametrize("history", (45_000, 450_000))
@pytest.mark.parametrize("after_last", (False, True))
def test_notices_between_two_owners_on_one_page(tmp_path, monkeypatch, directories, history, after_last):
    with _subscribed_page(tmp_path, monkeypatch, directories, history) as (probe, feed, stores, page):
        original, visits = probe._look, []
        publish, published = probe.index.note_facts_page, []

        def record(rows, *, revision):
            published.extend(key for key, _, _ in rows)
            return publish(rows, revision=revision)

        def interleave(key, target, looks):
            if key in stores:
                visits.append(key)
            if key not in stores or len(visits) != 2:
                return original(key, target, looks)
            # 第一户已核过，第二户正要核或刚核完。外部写者不登记进程内提示。
            if after_last:
                kind = original(key, target, looks)
            subprocess.run([sys.executable, "-I", "-c", """
import sys
from pathlib import Path
for path in sys.argv[1:]:
    Path(path).write_text('{"jobs":{},"runs":{"new":{"status":"queued"}}}')
""", *stores.values()], check=True)
            return kind if after_last else original(key, target, looks)

        monkeypatch.setattr(probe, "_look", interleave)
        monkeypatch.setattr(probe.index, "note_facts_page", record)
        current = page()
        assert len(visits) == 2
        previous, following = visits
        assert [owner.owner_id for owner in current.hard_owners] == ([] if after_last else [following[-1]])
        pending = set(visits) if after_last else {previous}
        assert set(feed.dirty) == pending
        assert pending.isdisjoint(published)
        assert current.next_cursor is not None
        assert {key[-1] for key in pending} <= {owner.owner_id for owner in page().hard_owners}


@pytest.mark.skipif(sys.platform != "darwin", reason="本机目录通知")
@pytest.mark.parametrize("kind", ("main", "user"))
@pytest.mark.parametrize("history,spare", ((45_000, 3), (450_000, 4)))
def test_wake_subscriptions_reclaim_optional_handles(tmp_path, monkeypatch, kind, history, spare):
    from agent_py_agent.agent.user_space.admin_binding_publication import _darwin_local_volume

    rig = _Rig(tmp_path, kind, monkeypatch)
    try:
        _history(rig.home, history)
        rig.curated()
        probe = rig.hints.discovery
        probe.activate_revisions(rig.hints._source_current)
        feed = probe.revisions

        def light(name):
            home = feed.owners / "providers/feishu/users" / name
            store = home / "data/scheduler/store.json"
            store.parent.mkdir(parents=True)
            store.write_text('{"jobs":{},"runs":{}}')
            return ("feishu", "user", name), home, store

        first, existing, _ = light("first")
        assert feed.begin(first, existing, local_volume=_darwin_local_volume)
        feed.finish(first, True, 0)
        previous = tuple(feed.watched[first])
        schedule = rig.home / "data/scheduler/store.json"
        schedule.parent.mkdir(parents=True, exist_ok=True)
        schedule.write_text('{"jobs":{},"runs":{}}')
        rig.settle("none")
        extra = probe._settled[rig.key].watched.subscription
        assert extra.feed is feed and extra.valid and extra.descriptors
        key, home, store = light("new")
        if spare == 4:
            (home / "memory").mkdir()  # 还要给布局内的额外目录让位。
            # 归还句柄前刚写入的变化不能随旧注册被关闭而消失。
            assert "data/scheduler/store.json" not in extra.paths
            schedule.write_text('{"jobs":{},"runs":{"late":{"status":"queued"}}}')
        feed.capacity = capacity = len(feed.handles) + spare
        assert feed.begin(key, home, local_volume=_darwin_local_volume)
        feed.finish(key, True, 0)
        assert not extra.valid and not extra.descriptors
        assert tuple(feed.watched[first]) == previous
        assert len(feed.handles) <= feed.capacity == capacity
        assert key in feed.watched and key not in feed.retry
        # 失去订阅的只有这一户。即使没有变化，也须补核一次，不能挤掉新订阅。
        assert feed.take(time.monotonic(), 16, time.time()) == [rig.key]
        if spare == 3:
            assert rig.look() == ("none", True)
            assert probe._settled[rig.key].watched.subscription is None
        store.write_text('{"jobs":{},"runs":{"new":{"status":"queued"}}}')
        feed.poll()
        assert feed.take(time.monotonic(), 1, time.time()) == [key]
        if spare == 3:
            schedule.write_text('{"jobs":{},"runs":{"late":{"status":"queued"}}}')
        assert rig.look() == ("hard", False)
    finally:
        rig.hints.close()
    assert feed.queue.closed and not feed.handles


@pytest.mark.skipif(sys.platform != "darwin", reason="本机文件通知")
@pytest.mark.parametrize("history", (45_000, 450_000))
def test_due_rechecks_precede_full_page_of_file_notices(tmp_path, monkeypatch, history):
    with _subscribed_page(tmp_path, monkeypatch, True, history) as (_, feed, stores, _):
        now, wall = discovery.time.monotonic(), discovery.time.time()
        # 两个可选订阅户先完成上一轮复查。另一户的原定复查和调度即将同时到期。
        assert set(feed.take(now, 2, wall)) == stores.keys()
        watched = iter(feed.watched)
        timer, review = next(watched), next(watched)
        assert feed.remember_due(timer, "epoch", wall + 1)
        feed.finish(review, False, now + 1)
        for key, store in stores.items():
            feed.finish(key, False, now + (60 if key == next(iter(stores)) else 120))
            store.write_text('{"jobs":{},"runs":{"late":{"status":"queued"}}}')
        feed.poll()
        notices = list(feed.dirty)
        assert set(notices) == stores.keys()
        assert feed.take(now + 1, 2, wall + 1) == [timer, review]
        assert feed.take(now + 1, 1, wall + 1) == notices[:1]
        assert feed.take(now + 1, 1, wall + 1) == notices[1:]
        assert not feed.pending(now + 1, wall + 1)
        # 同一户的复查和文件通知只占一个名额，另一户的通知可以填满余位。
        for store in stores.values():
            store.write_text('{"jobs":{},"runs":{}}')
        feed.poll()
        assert set(feed.take(now + 60, 2, wall + 60)) == stores.keys()
        assert not feed.pending(now + 60, wall + 60)


@pytest.mark.skipif(sys.platform != "darwin", reason="本机文件通知")
@pytest.mark.parametrize("people", (100, 1000))
@pytest.mark.parametrize("local", (False, True))
def test_insufficient_wake_slots_preserve_existing_subscriptions(tmp_path, people, local, capsys):
    from agent_py_agent.agent.common import step_looks
    from agent_py_agent.agent.user_space.admin_binding_publication import _darwin_local_volume

    with _gateway(tmp_path, 450 * people, people) as (hints, owners, _):
        hints.discovery.activate_revisions(hints._source_current)
        feed = hints.discovery.revisions
        users = feed.owners / "providers/feishu/users"
        for key in owners[:-2]:
            assert feed.begin(key, users / key[-1], local_volume=_darwin_local_volume)
            feed.finish(key, True, 0)
        donor, new = owners[-2:]
        if local:
            donor = ("local", "main", "main")
        home = feed.owners / "local/main" if local else users / donor[-1]
        relative = "data/scheduler/store.json"
        store = home / relative
        for path in (store, users / new[-1] / relative):
            path.parent.mkdir(parents=True)
            path.write_text('{"jobs":{},"runs":{}}')
        watch = feed.cover(donor, home, [relative], (), discovery._stamps_digest(()),
                           local_volume=_darwin_local_volume, entry=step_looks.entry)
        assert len(watch.descriptors) == 3
        # 即使让出这三个句柄也不能装下新户的四级路径。
        before = tuple(watch.descriptors)
        feed.capacity = len(feed.handles)
        assert not feed.begin(new, users / new[-1], local_volume=_darwin_local_volume)
        feed.finish(new, False, time.monotonic() + 60)
        with capsys.disabled():
            print("slots", people, donor[0], "closed", len(before) - len(watch.descriptors),
                  "extra", len(feed.dirty), flush=True)
        assert watch.valid and tuple(watch.descriptors) == before
        assert not feed.dirty and new in feed.retry and len(feed.handles) == feed.capacity
        store.write_text('{"jobs":{},"runs":{"late":{"status":"queued"}}}')
        feed.poll()
        assert feed.take(time.monotonic(), 1, time.time()) == [donor]
    assert feed.queue.closed and not feed.handles


@pytest.mark.skipif(sys.platform != "darwin", reason="本机文件通知")
@pytest.mark.parametrize("history", (45_000, 450_000))
def test_empty_source_queue_keeps_pending_notices_without_polling(tmp_path, monkeypatch, history, capsys):
    with _subscribed_page(tmp_path, monkeypatch, False, history) as (probe, feed, stores, page):
        for store in stores.values():
            store.write_text('{"jobs":{},"runs":{"late":{"status":"queued"}}}')
        feed.poll()
        assert set(feed.dirty) == stores.keys()
        for key in stores:
            probe._settled[key].watched.subscription.close()
        assert not feed.handles
        queue, take = feed.queue, feed.take
        reads, picked = [], []

        def control(changes, limit, timeout):
            if changes is None:
                reads.append(len(feed.handles))
            return queue.control(changes, limit, timeout)

        def consume(now, limit, wall):
            keys = take(now, limit, wall)
            picked.extend(keys)
            return keys

        with monkeypatch.context() as patch:
            patch.setattr(feed, "queue", SimpleNamespace(control=control, close=queue.close))
            patch.setattr(feed, "take", consume)
            current = page()
            assert set(picked) == stores.keys() and not feed.dirty
            assert {owner.owner_id for owner in current.hard_owners} == {key[-1] for key in stores}
            for _ in range(16):
                if current.next_cursor is None:
                    break
                current = page()
        with capsys.disabled():
            print("no-handles", history, "reads", len(reads), "picked", len(picked), flush=True)
        assert current.next_cursor is None and not feed.handles
        assert not reads
