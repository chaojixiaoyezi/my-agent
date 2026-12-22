"""隔离的冷启动组合测试：两条发现车道、同一登记表和真实调度账本；不启服务。"""
from __future__ import annotations

import json
import time
from concurrent.futures import Future
from types import SimpleNamespace

import pytest

from agent_py_agent.agent import owner_wake_discovery as discovery
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.owner_scoped_pool import ActiveOwnerRegistry
from agent_py_agent.agent.scheduler import (
    SchedulerDueIndex,
    SchedulerJobCreateRequest,
    SchedulerRepository,
)
from agent_py_agent.agent.scheduler.service import SchedulerService
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity
from agent_py_agent.cli import gateway_loops as loops


def _context(root):
    home = SimpleNamespace(root=root, owners_dir=root / "owners", global_index_dir=root / "global_index",
                           owner_home_dir=root / "owners/local/main")
    index = SchedulerDueIndex(home.global_index_dir / "scheduler_due.sqlite3")
    config = SimpleNamespace(owner_agent_pool_max_agents=256, background_owner_workers=8, orphan_supervision_interval_seconds=60)
    return SimpleNamespace(agent=SimpleNamespace(
        home_paths=home, config=config, _active_owner_registry=ActiveOwnerRegistry(),
        scheduler_repository=SimpleNamespace(due_index=index),
    ))


def _homes(root, count):
    bucket = root / "owners/providers/feishu/users"
    for n in range(count):
        home = bucket / f"u{n:03}"
        home.mkdir(parents=True)
        yield home


def test_cold_wake_sweep_visits_each_owner_once_in_slices(tmp_path, monkeypatch):
    homes = list(_homes(tmp_path, 37))
    context = _context(tmp_path)
    hints = loops._OwnerWakeHints(context)
    visited, completed = [], []
    hints.discovery.note_owner = lambda owner, home: visited.append(home)
    hints.discovery.on_sweep_complete = completed.append
    # 保留真实提交与回收顺序，只把执行器换成内联执行，避免依赖线程调度。
    def submit(fn, *args, **kwargs):
        result = fn(*args, **kwargs)
        finished = Future()
        finished.set_result(result)
        return finished

    monkeypatch.setattr(loops, "_owner_discovery_executor", lambda: SimpleNamespace(submit=submit))
    supervisor = object.__new__(loops._BackgroundMainSupervisor)
    supervisor._base_agent = context.agent
    supervisor._registry = context.agent._active_owner_registry
    supervisor._wake_rescan_interval = 120.0
    supervisor._next_wake_rescan_at = 0.0
    supervisor._wake_discovery_cursor = None
    supervisor._owner_schedulers = {}
    supervisor._ensure_owner_pool = lambda: pytest.fail("idle owner reached the pool")
    hints.bind_controller("runtime_wake", supervisor)
    # 孤儿车道改读持久变更账，不再消费共享唤醒发现；这里只剩唤醒车道一个冷消费者。
    try:
        for _ in range(100):
            before = len(visited)
            supervisor._maybe_seed_wake_pending_owners()
            assert len(visited) - before <= loops._OWNER_SYNC_SLICE_COUNT
            supervisor._maybe_seed_wake_pending_owners()
            supervisor._sync_owner_schedulers()
            if completed and supervisor._wake_discovery_cursor is None:
                break
        assert visited == homes
        assert completed == [True]
    finally:
        hints.close()


def test_slow_owner_yields_and_an_inbound_turn_does_not_need_the_sweep(tmp_path, monkeypatch):
    homes = list(_homes(tmp_path, 9))
    context = _context(tmp_path)
    hints = loops._OwnerWakeHints(context)
    registry = context.agent._active_owner_registry
    seen, completed = [], []
    clock = SimpleNamespace(time=time.time, perf_counter=time.perf_counter, monotonic=lambda: float(len(seen)))
    monkeypatch.setattr(discovery, "time", clock)
    hints.discovery.note_owner = lambda owner, home: seen.append(home)
    hints.discovery.on_sweep_complete = completed.append
    try:
        first = discovery.discover_wake_pending_owner_page(context.agent.home_paths.owners_dir, limit=64)
        assert seen == homes[:1] and first.next_cursor and not completed
        incoming = OwnerIdentity.provider_user("feishu", homes[-1].name)
        assert registry.record(incoming)
        assert registry.hard_snapshot() == [incoming]
        cursor = first.next_cursor
        for _ in homes:
            page = discovery.seed_registry_page_from_disk(
                registry, context.agent.home_paths.owners_dir, limit=64, after_cursor=cursor,
            )
            cursor = page.next_cursor
            if cursor is None:
                break
        assert seen == homes and completed == [True]
        assert registry.hard_snapshot() == [incoming]
    finally:
        hints.close()


def test_cold_probe_count_is_not_sized_by_the_agent_pool(tmp_path, monkeypatch):
    homes = list(_homes(tmp_path, 65))
    context = _context(tmp_path)
    hints = loops._OwnerWakeHints(context)
    visited, probed = [], []
    hints.discovery.note_owner = lambda owner, home: visited.append(home)
    hints.discovery.on_sweep_complete = lambda ok: None
    monkeypatch.setattr(loops, "owner_needs_orphan_probe", lambda home, **_: probed.append(home) and False)
    try:
        reconciler = loops._GatewayOrphanReconciler(context)
        reconciler._scan_owner_page(0.0)
        # 孤儿补齐页按自身 64 上限分页，不按 256 的池容量，也不重放共享唤醒发现。
        assert not visited
        assert 0 < len(probed) <= 64 < len(homes)
        assert reconciler._discovery_cursor
    finally:
        hints.close()


def test_shared_sweep_failure_is_not_lost_when_other_lane_starts(tmp_path):
    homes = list(_homes(tmp_path, 7))
    bad = homes[0] / "data/scheduler/store.json"
    bad.parent.mkdir(parents=True)
    bad.write_text(json.dumps([]))
    context = _context(tmp_path)
    hints = loops._OwnerWakeHints(context)
    completed = []
    hints.discovery.note_owner = None
    hints.discovery.on_sweep_complete = completed.append
    try:
        for _ in range(12):
            page = discovery.discover_wake_pending_owner_page(context.agent.home_paths.owners_dir, limit=2)
            if not page.next_cursor:
                break
        assert completed == [False]
        assert hints.index.row(("feishu", "user", homes[0].name))["hard_facts"] is None
    finally:
        hints.close()


@pytest.mark.parametrize("identity", [OwnerIdentity.local_main(), OwnerIdentity.provider_user("feishu", "z-last")])
def test_cold_indexed_monitor_runs_before_discovery_reaches_it(tmp_path, identity):
    provider, kind, uid = identity.provider, identity.owner_kind, identity.owner_id
    home = tmp_path / "owners" / ("local/main" if provider == "local" else "providers/feishu/users/z-last")
    store = ConversationStore(home / "conversations")
    thread = store.threads.get_or_create({"canonical_user_id": uid, "channel": "internal", "now": 900})
    index_path = tmp_path / "global_index/scheduler_due.sqlite3"

    def repository(index):
        return SchedulerRepository(home / "data/scheduler", owner_provider=provider, owner_kind=kind,
                                   owner_id=uid, due_owner_id=uid, due_index=index)

    schedule = {"kind": "every", "every_seconds": 600, "anchor_at": 1000, "timezone": "UTC"}
    job, _ = repository(SchedulerDueIndex(index_path)).create_job(SchedulerJobCreateRequest(
        name="probe", prompt="isolated", thread_id=thread.thread_id, schedule=schedule, now=900,
        rules=[{"id": "check", "name": "check", "prompt": "isolated", "schedule": schedule, "use_llm": True}],
    ))
    list(_homes(tmp_path, 5))
    context = _context(tmp_path)
    registry = context.agent._active_owner_registry
    hints = loops._OwnerWakeHints(context)
    visited = []
    hints.discovery.note_owner = lambda owner, path: visited.append(path)
    try:
        page = discovery.discover_wake_pending_owner_page(context.agent.home_paths.owners_dir, limit=1)
        assert page.next_cursor and home not in visited and not registry.snapshot()
        controller = loops._GatewaySchedulerDueController(context)
        assert controller.tick(now=999) == 0 and not registry.snapshot()
        controller.tick(now=1000)
        # local/main 由原 base 车道驱动，不能重复放入 scoped 车道。
        assert registry.hard_snapshot() == ([] if provider == "local" else [identity])
        repo = repository(context.agent.scheduler_repository.due_index)
        service = SchedulerService(repo, conversation_store=ConversationStore(home / "conversations"),
                                   monitor_jitter_window_seconds=0)
        (wake_id,) = service.enqueue_ready_runs(now=1000)
        (signal,) = service.conversation_store.wakes.pending()
        assert signal.wake_signal_id == wake_id
        result = service.claim_wake(signal, now=1000)
        assert result.status == "claimed"
        claim = result.claim
        assert claim.run["job_id"] == job["job_id"] and claim.run["rule_id"] == "check"
        repo.mark_run_running(claim.run_id, claim.claim_id, now=1000)
        # 模型边界换成确定性业务；原调度、Wake、claim 和完成提交均使用产品实现。
        response = str(sum([2, 3]))
        terminal = service.finish(claim, status="done", response=response, now=1000)
        assert terminal["started_at"] == 1000 and terminal["response"] == "5"
        assert home not in visited
    finally:
        hints.close()


def test_due_maintenance_is_not_a_wake_but_stays_visible_to_retention(tmp_path):
    homes = list(_homes(tmp_path, 3))
    context = _context(tmp_path)
    hints = loops._OwnerWakeHints(context)
    targets = []
    hints.discovery.note_owner = lambda owner, home: targets.append(home)
    hints.discovery.next_sweep_at = float("inf")
    keys = [("feishu", "user", home.name) for home in homes]
    try:
        for key, kind in zip(keys, ("maintenance", "runtime_wake", "scheduler_due"), strict=True):
            hints.index.note_facts(key, False, False, revision=1)
            hints.index.note_deadline(key, kind, time.time() - 10, revision=2)
        cursor = None
        for _ in homes:
            page = discovery.discover_wake_pending_owner_page(
                context.agent.home_paths.owners_dir, limit=8, after_cursor=cursor,
            )
            cursor = page.next_cursor
            if cursor is None:
                break
        assert set(targets) == set(homes[1:])
        assert set(hints.index.priority_owners(now=time.time(), facts_before=0, limit=8)) == set(keys)
    finally:
        hints.close()


def test_priority_tail_rechecks_current_homes_without_starting_another_sweep(tmp_path, monkeypatch):
    homes = list(_homes(tmp_path, 5))
    context = _context(tmp_path)
    hints = loops._OwnerWakeHints(context)
    targets, completed = [], []
    clock = SimpleNamespace(time=time.time, perf_counter=time.perf_counter, monotonic=lambda: float(len(targets)))
    monkeypatch.setattr(discovery, "time", clock)
    hints.discovery.note_owner = lambda owner, home: targets.append(home)
    hints.discovery.next_sweep_at = float("inf")
    hints.discovery.on_sweep_complete = completed.append
    try:
        for home in homes:
            key = ("feishu", "user", home.name)
            hints.index.note_facts(key, False, False, revision=1)
            hints.index.note_deadline(key, "runtime_wake", 1 + int(home.name[1:]), revision=2)
        page = discovery.discover_wake_pending_owner_page(context.agent.home_paths.owners_dir, limit=8)
        assert page.next_cursor and targets == homes[:1]
        homes[1].rmdir()
        for _ in homes:
            page = discovery.discover_wake_pending_owner_page(
                context.agent.home_paths.owners_dir, limit=8, after_cursor=page.next_cursor,
            )
            if not page.next_cursor:
                break
        assert not page.next_cursor and not completed
        assert targets == [homes[0], *homes[2:]]
        assert hints.index.row(("feishu", "user", homes[1].name)) is None
    finally:
        hints.close()


@pytest.mark.parametrize("queue", ["urgent", "normal"])
def test_sticky_priority_cannot_hide_unindexed_wake_at_disk_tail(tmp_path, queue):
    homes = list(_homes(tmp_path, 7))
    wake = homes[-1] / "conversations/wake_queue" / queue / "work.json"
    wake.parent.mkdir(parents=True)
    wake.write_text(json.dumps({"status": "pending", "root_task_id": "synthetic"}))
    context = _context(tmp_path)
    hints = loops._OwnerWakeHints(context)
    registry = context.agent._active_owner_registry
    hints.discovery.note_owner = None
    hints.discovery.on_sweep_complete = None
    key = ("feishu", "user", homes[0].name)
    try:
        hints.index.note_facts(key, False, False, revision=1)
        hints.index.note_deadline(key, "runtime_wake", 1, revision=2)
        cursor = None
        for _ in homes:
            page = discovery.seed_registry_page_from_disk(
                registry, context.agent.home_paths.owners_dir, limit=1, after_cursor=cursor,
            )
            cursor = page.next_cursor
            if cursor is None:
                break
        assert cursor is None
        assert registry.hard_snapshot() == [OwnerIdentity.provider_user("feishu", homes[-1].name)]
        assert wake.exists()  # 发现不是消费；原唤醒仍须由权威车道领取。
    finally:
        hints.close()
