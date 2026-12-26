"""磁盘发现、运行库投影和自动升级的同线程合成回归；时间轴不依赖宿主负载。"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from collections import Counter
from contextlib import closing, contextmanager
from types import SimpleNamespace

import pytest

from agent_py_agent.agent import owner_activity_index as activity
from agent_py_agent.agent import owner_wake_discovery as discovery
from agent_py_agent.agent.user_space import owner_directory_index, storage_lane_proof
from agent_py_agent.agent.user_space.automatic_storage_upgrade import AutomaticStorageUpgrade
from agent_py_agent.cli import gateway_loops as loops


@pytest.fixture(autouse=True)
def _inline_empty_process_store(monkeypatch):
    from agent_py_agent.agent.tooling.process_session_store import ProcessSessionStore

    # 只替换空目录的执行器：仍做原有目录读取，计入调用线程；不启动后台读者。
    monkeypatch.setattr(ProcessSessionStore, "_bounded_list_read",
                        lambda self, key, operation, deadline, unavailable: operation())


class _SyntheticChanges(discovery.QuietOwnerRevisions):
    def __init__(self, owners):
        super().__init__(owners, 0, queue=SimpleNamespace(close=lambda: None))

    def begin(self, key, home, *, local_volume):
        self.discard(key)
        self.watched[key] = []
        return True

    def poll(self):
        pass

    def changed(self, key):
        self.dirty[key] = None
        self.storage[key] = None


@contextmanager
def _fixture(root, count):
    paths = SimpleNamespace(root=root, owners_dir=root / "owners", global_index_dir=root / "global_index",
                            owner_home_dir=root / "owners/local/main")
    homes = [paths.owner_home_dir, *(paths.owners_dir / f"providers/feishu/users/u{n:04}" for n in range(count))]
    for home in homes:
        store = home / "data/scheduler/store.json"
        store.parent.mkdir(parents=True)
        store.write_text('{"schema_version":"scheduler_store.v1","jobs":{},"runs":{}}')
    config = SimpleNamespace(owner_agent_pool_max_agents=256, runtime_db_operation_index_budget_ms=30000,
                             local_store_shadow_rebuild_budget_seconds=900)
    agent = SimpleNamespace(home_paths=paths, config=config)
    hints = loops._OwnerWakeHints(SimpleNamespace(agent=agent))
    try:
        hints.discovery.revisions = _SyntheticChanges(paths.owners_dir)
        hints.discovery.source_current = hints._source_current
        hints.due_index.settle_source_owner({"provider": "local", "kind": "main", "id": "main"}, {"jobs": {}})
        hints.due_index.mark_source_discovery_complete()
        worker = AutomaticStorageUpgrade(agent, paths.owners_dir, paths.owner_home_dir, 60)
        yield homes, hints, worker
    finally:
        hints.close()


def _drain(hints):
    # 与投影线程相同的单条领取/处理边界，不启动 Gateway、线程或计时器。
    while hints._runtime_discovered:
        owner, notice = hints._runtime_discovered.popitem(last=False)
        hints._runtime_notice_inflight = (owner, notice.revision)
        assert hints._refresh_runtime(owner, notice, False, 0.5) is None
        hints._runtime_notice_inflight = None


def _upgrade(worker):
    elapsed = 0

    def wait(delay):
        nonlocal elapsed
        elapsed += delay
        return elapsed >= 60

    worker.run(SimpleNamespace(is_set=lambda: elapsed >= 60, wait=wait))


def _counts(patch, worker):
    thread = threading.get_ident()
    totals = {lane: Counter() for lane in ("facts", "runtime", "upgrade")}
    lane = ["facts"]

    def count(module, attr, name):
        original = getattr(module, attr)

        def observed(*args, **kwargs):
            if threading.get_ident() == thread:
                key = "lstat" if name == "stat" and not kwargs.get("follow_symlinks", True) else name
                totals[lane[0]][key] += 1
            return original(*args, **kwargs)

        patch.setattr(module, attr, observed)

    for attr in ("stat", "lstat", "listdir", "scandir"):
        count(os, attr, attr)
    count(json, "loads", "parse")
    count(sqlite3, "connect", "open")
    count(discovery._ActivityDiscovery, "_probe", "probe")
    count(worker, "_advance_owner", "probe")
    count(loops._OwnerWakeHints, "_refresh_runtime", "probe")
    return totals, lane


def _minute(root, count, patch):
    with _fixture(root, count) as (homes, hints, worker):
        now = time.time()
        clock = SimpleNamespace(time=lambda: now, monotonic=lambda: now, perf_counter=time.perf_counter)
        for module in (discovery, activity, owner_directory_index):
            patch.setattr(module, "time", clock)

        def page(cursor):
            return discovery.discover_wake_pending_owner_page(
                hints.home.owners_dir, limit=16, after_cursor=cursor,
            ).next_cursor

        cursor = None
        for _ in range(count + 5):
            cursor = page(cursor)
            _drain(hints)
            if cursor is None:
                break
        if hints.discovery._sweep_failed:
            # 发现器按合同吞掉辅助故障。预热异常必须精确暴露，不能计作空闲读。
            assert discovery._owner_fact_kind(homes[1]) == "none"
            hints.note_owner(("feishu", "user", homes[1].name), homes[1])
            hints.index.note_facts(("feishu", "user", homes[1].name), False, False,
                                   revision=activity.next_hint_revision())
        assert cursor is None and not hints.discovery._sweep_failed
        _upgrade(worker)
        # 选择两条车道同时到期的完整一分钟；一秒提交、一秒收页，未完页续扫。
        now += 180
        totals, lane = _counts(patch, worker)
        for _ in range(30):
            lane[0] = "facts"
            cursor = page(cursor)
            lane[0] = "runtime"
            _drain(hints)
            if cursor is None:
                break
            now += 2
        lane[0] = "upgrade"
        _upgrade(worker)
        return {k: dict(v) for k, v in totals.items()}


def test_idle_minute_is_independent_of_home_count(tmp_path, monkeypatch):
    values = {}
    for count in (20, 200):
        with monkeypatch.context() as patch:
            values[count] = _minute(tmp_path / str(count), count, patch)
    print("idle-minute", values)
    for lane, large in values[200].items():
        small = values[20][lane]
        assert large.get("probe", 0) <= 2
        for key, number in large.items():
            assert number <= small.get(key, 0) + 4


def _refresh(hints, key, path):
    revision = activity.next_hint_revision()
    hints._runtime_notice_inflight = (key, revision)
    try:
        assert hints._refresh_runtime(key, loops._RuntimeWakeNotice(path, revision), False, 1) is None
    finally:
        hints._runtime_notice_inflight = None


@pytest.mark.parametrize("local", [True, False])
def test_runtime_absent_proof_and_independent_writer(tmp_path, monkeypatch, local):
    from agent_py_agent.agent.runtime_db.schema import _BASE_RUNTIME_SQL

    monkeypatch.setattr("socket.gethostname", lambda: "fixture")
    with _fixture(tmp_path, 1) as (homes, hints, _):
        home = homes[0] if local else homes[1]
        path = home / "runtime.db"
        owner = hints._runtime_owner(path)
        calls = []
        original = hints.index.note_deadline

        def note(*args, **kwargs):
            calls.append(args[2])
            return original(*args, **kwargs)

        monkeypatch.setattr(hints.index, "note_deadline", note)
        _refresh(hints, owner, path)
        _refresh(hints, owner, path)
        assert calls == [None]
        due = time.time() + 600
        with closing(sqlite3.connect(path)) as writer:
            writer.execute("PRAGMA journal_mode=WAL")
            for statement in _BASE_RUNTIME_SQL:
                writer.execute(statement)
            with writer:
                writer.execute("INSERT INTO wake_queue(wake_id,root_task_id,next_due_at,created_at,updated_at)"
                               " VALUES('fixture','sample',?,?,?)", (due, due - 10, due - 10))
            assert not hints._runtime_notices
            _refresh(hints, owner, path)
            assert hints.index.row(owner)["next_wake_at"] == due
            with writer:
                writer.execute("UPDATE wake_queue SET next_due_at=? WHERE wake_id='fixture'", (due + 5,))
            _refresh(hints, owner, path)
            assert hints.index.row(owner)["next_wake_at"] == due + 5


@pytest.mark.parametrize("local", [True, False])
@pytest.mark.parametrize("replace", [False, True])
def test_scheduler_without_discovery_hint(tmp_path, monkeypatch, local, replace):
    with _fixture(tmp_path, 4) as (homes, hints, worker):
        now = time.time()
        clock = SimpleNamespace(time=lambda: now, monotonic=lambda: now, perf_counter=time.perf_counter)
        monkeypatch.setattr(discovery, "time", clock)
        home = homes[0] if local else homes[-1]
        owner = hints._runtime_owner(home / "runtime.db")
        page = hints.discovery.page(hints.home.owners_dir, limit=16, after_cursor=None)
        assert page.next_cursor is None and not page.owners
        _drain(hints)
        _upgrade(worker)
        now += 62
        store = home / "data/scheduler/store.json"
        target = store.with_suffix(".next") if replace else store
        target.write_text(json.dumps({"schema_version": "scheduler_store.v1",
                                     "jobs": {"example": {"status": "active", "next_run_at": 1}}, "runs": {}}))
        if replace:
            target.replace(store)
        if not local:
            hints.discovery.revisions.changed(owner)
        page = hints.discovery.page(hints.home.owners_dir, limit=16, after_cursor=None)
        if local:
            # 主身份走原基础车道，不能双重播种。
            assert not page.owners and discovery._has_due_scheduler_fact(home)
        else:
            assert [activity.owner_key(item) for item in page.hard_owners] == [owner]
            assert page.scanned == 1


def _collect(hints):
    cursor, scanned, hard = None, 0, []
    for _ in range(32):
        page = hints.discovery.page(hints.home.owners_dir, limit=16, after_cursor=cursor)
        scanned += page.scanned
        hard.extend(row.owner_id for row in page.hard_owners)
        cursor = page.next_cursor
        if cursor is None:
            return scanned, hard
    pytest.fail("discovery did not finish its bounded page chain")


def test_added_home_after_quiet_sweep(tmp_path):
    with _fixture(tmp_path, 3) as (_, hints, _worker):
        owners = hints.home.owners_dir
        assert _collect(hints) == (3, [])
        home = owners / "providers/feishu/users/new"
        store = home / "data/scheduler/store.json"
        store.parent.mkdir(parents=True)
        store.write_text('{"jobs":{"example":{"status":"active","next_run_at":1}}}')
        hints.discovery.next_sweep_at = 0
        assert _collect(hints) == (1, ["new"])


@pytest.mark.parametrize("local", [True, False])
def test_new_store_after_idle_is_presented_to_upgrade(tmp_path, monkeypatch, local):
    with _fixture(tmp_path, 3) as (homes, hints, worker):
        assert _collect(hints) == (3, [])
        _drain(hints)
        _upgrade(worker)
        target = homes[0] if local else homes[-1]
        (target / "data/local_store.sqlite3").touch()
        if not local:
            hints.discovery.revisions.changed(hints._runtime_owner(target / "runtime.db"))
        selected = []
        original = worker._advance_owner

        def advance(home, is_idle):
            if home != target:
                return original(home, is_idle)
            selected.append(worker._next_store(home, is_idle))
            return True

        monkeypatch.setattr(worker, "_advance_owner", advance)
        monkeypatch.setattr(storage_lane_proof, "OWNER_STORAGE_REVISIT_SECONDS", 0)  # 上次看过已经满一小时
        _upgrade(worker)
        assert len(selected) == 1 and selected[0][0] == target / "data/local_store.sqlite3"


def test_notification_loss_falls_back_to_original_sweep(tmp_path, monkeypatch):
    with _fixture(tmp_path, 4) as (_, hints, _worker):
        assert _collect(hints) == (4, [])
        feed = hints.discovery.revisions
        assert len(feed.watched) == 4

        def lost():
            raise OSError("synthetic stream error")

        monkeypatch.setattr(feed, "poll", lost)
        assert _collect(hints) == (4, [])
        assert hints.discovery.revisions is None and not feed.watched


def test_provider_catalog_invalidates_on_new_provider(tmp_path, monkeypatch):
    bucket = tmp_path / "providers/feishu/users"
    for i in range(6):
        (bucket / f"u{i}").mkdir(parents=True)
    calls = []
    original = os.scandir

    def count(path):
        if path == tmp_path / "providers":
            calls.append(1)
        return original(path)

    monkeypatch.setattr(os, "scandir", count)
    cursor = None
    for _ in range(6):
        cursor = discovery.discover_owner_home_page(tmp_path, limit=1, after_cursor=cursor).next_cursor
    assert cursor is None and len(calls) <= 2
    (tmp_path / "providers/other/groups/added").mkdir(parents=True)
    assert "added" in {row.identity.owner_id for row in discovery.discover_owner_home_page(tmp_path).targets}


def test_independent_positive_activity_row_keeps_its_frontier(tmp_path):
    with _fixture(tmp_path, 4) as (homes, hints, _):
        assert _collect(hints) == (4, [])
        target = hints._runtime_owner(homes[-1] / "runtime.db")
        with closing(sqlite3.connect(hints.index.path)) as writer, writer:
            writer.execute("UPDATE owner_activity SET hard_facts=1,facts_checked_at=1 "
                           "WHERE provider=? AND owner_kind=? AND owner_id=?", target)
        assert _collect(hints) == (1, [])
        assert hints.index.row(target)["hard_facts"] == 0


def test_unobserved_frontier_retains_original_page_width(tmp_path, monkeypatch):
    with _fixture(tmp_path, 17) as (_, hints, _worker):
        now = time.time()
        clock = SimpleNamespace(time=lambda: now, time_ns=lambda: int(now * 1e9),
                                monotonic=lambda: now, perf_counter=time.perf_counter)
        monkeypatch.setattr(discovery, "time", clock)
        monkeypatch.setattr(activity, "time", clock)
        feed = hints.discovery.revisions
        monkeypatch.setattr(feed, "begin", lambda key, home, *, local_volume: False)
        assert _collect(hints) == (17, [])
        assert len(feed.retry) == 17
        now += 61
        first = hints.discovery.page(hints.home.owners_dir, limit=16, after_cursor=None)
        assert first.scanned == 16 and first.next_cursor
        last = hints.discovery.page(hints.home.owners_dir, limit=16, after_cursor=first.next_cursor)
        assert last.scanned == 1 and last.next_cursor is None
