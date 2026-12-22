"""提交后提示、原权威扫描与精确行CAS的端到端组件测试。"""
from __future__ import annotations

import json
import threading
import time
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.runtime_db import input_lifecycle
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.scheduler.due_index import SchedulerDueIndex

OWNER = {"provider": "feishu", "kind": "user", "id": "alice"}
KEY = ("feishu", "user", "alice")


def store(due):
    return {"jobs": {"job": {"status": "active", "next_run_at": due}}, "runs": {}}


def test_due_listener_observes_committed_effective_deadline_across_instances(tmp_path):
    index = SchedulerDueIndex(tmp_path / "due.sqlite3")
    assert callable(getattr(index, "add_due_listener", None))
    events = []

    def listener(owner, due, revision):
        assert SchedulerDueIndex(index.path).next_due_at(owner) == due
        events.append((owner, due, revision))

    remove = index.add_due_listener(listener)
    try:
        other = SchedulerDueIndex(index.path)
        other.sync_owner(OWNER, store(200), now=100)
        other.claim_due_owners(now=200, lease_seconds=30)
        other.sync_owner(OWNER, {"jobs": {}, "runs": {}}, now=201)
        assert [item[1] for item in events] == [200, 230, None]
        assert all(left[2] < right[2] for left, right in zip(events, events[1:]))
    finally:
        remove()


def test_runtime_notifications_are_after_commit_and_keep_exact_cas(tmp_path):
    repo = RuntimeRepository(tmp_path / "runtime.db")
    assert callable(getattr(input_lifecycle, "add_wake_listener", None))
    notifications = []

    def listener(path, revision):
        assert path == repo.db_path
        current = RuntimeRepository(path, read_only=True).next_runtime_wake()
        notifications.append((revision, current["next_due_at"], current["status"]))

    remove = input_lifecycle.add_wake_listener(listener)
    try:
        row = dict(repo.upsert_wake(root_task_id="one", next_due_at=100))
        claim = repo.claim_runtime_wake(row, now=101)
        assert claim and repo.next_runtime_wake()["lease_until"] == 401
        assert repo.perform_runtime_wake(claim, lambda: None)
        replacement = dict(repo.upsert_wake(root_task_id="one", next_due_at=500))
        assert replacement["wake_id"] == claim["wake_id"]
        assert not repo.settle_runtime_wake(claim)
        assert repo.read_runtime_wake(claim["wake_id"]) == replacement
        assert notifications == sorted(set(notifications))
        assert [item[1:] for item in notifications] == [
            (100, "pending"), (100, "claimed"), (100, "claimed"), (500, "pending"),
        ]
    finally:
        remove()


def test_release_retry_and_claimed_expiry_use_consumable_time(tmp_path):
    repo = RuntimeRepository(tmp_path / "runtime.db")
    assert callable(getattr(repo, "next_runtime_wake", None))
    row = repo.upsert_wake(root_task_id="one", next_due_at=100)
    repo.pop_due_wakes(now=101)
    assert repo.next_runtime_wake()["lease_until"] == 401
    repo.release_wake(row["wake_id"], retry_after=700)
    assert repo.next_runtime_wake()["retry_after"] == 700
    assert not repo.due_runtime_wakes(now=699)
    assert repo.due_runtime_wakes(now=700)


# LLM: 默认配置只供临时组件；显式覆盖允许将真实线程backstop与计时合同分开。
# 函数用途: 在隔离目录组合真实索引和登记表，不启动完整Agent。
def context_for(tmp_path, **config):
    from agent_py_agent.agent.owner_scoped_pool import ActiveOwnerRegistry

    home = SimpleNamespace(root=tmp_path, owners_dir=tmp_path / "owners", global_index_dir=tmp_path / "global_index",
                           owner_home_dir=tmp_path / "owners/local/main")
    registry = ActiveOwnerRegistry()
    index = SchedulerDueIndex(home.global_index_dir / "scheduler_due.sqlite3")
    settings = {"owner_agent_pool_max_agents": 128, "background_owner_workers": 8,
                "owner_maintenance_scan_interval_seconds": 0.06, **config}
    base = SimpleNamespace(config=SimpleNamespace(**settings), home_paths=home,
        scheduler_repository=SimpleNamespace(due_index=index), _active_owner_registry=registry)
    return SimpleNamespace(agent=base), registry, index


# LLM: 50ms是提示与消费的逻辑边界，不以CI线程调度延迟判定；真实线程另测。
# 函数用途: 用可控时钟推进真实timer和due controller，验证不提前唤醒且50ms内登记。
def test_timer_wakes_real_due_controller_within_fifty_ms(tmp_path, monkeypatch):
    from agent_py_agent.agent.scheduler import timer_service
    from agent_py_agent.cli import gateway_loops as loops

    assert callable(getattr(loops, "_OwnerWakeHints", None))
    wall, mono = [time.time()], [100.0]
    clock = SimpleNamespace(time=lambda: wall[0], monotonic=lambda: mono[0])
    monkeypatch.setattr(loops, "time", clock)
    monkeypatch.setattr(timer_service, "time", clock)
    context, registry, index = context_for(tmp_path)
    hints = loops._OwnerWakeHints(context)
    controller = loops._GatewaySchedulerDueController(context)
    hints.bind_controller("scheduler_due", controller)
    due = wall[0] + 0.3
    due_mono = mono[0] + 0.3
    try:
        index.sync_owner(OWNER, store(due), now=wall[0])
        with hints.timer._condition:
            early = hints.timer._take_due_locked(due_mono - 0.001)
        hints.timer._dispatch(early)
        assert not hints.events["scheduler_due"].is_set()
        assert controller.tick(now=due - 0.001) == 0
        assert registry.snapshot() == []

        wall[0], mono[0] = due + 0.049, due_mono + 0.049
        with hints.timer._condition:
            ready = hints.timer._take_due_locked(mono[0])
        hints.timer._dispatch(ready)
        assert hints.events["scheduler_due"].is_set()
        assert controller.tick(now=wall[0]) == 1
        assert [(owner.provider, owner.owner_kind, owner.owner_id) for owner in registry.snapshot()] == [KEY]
        assert wall[0] <= due + 0.05
    finally:
        hints.close()


# LLM: backstop大于用例超时，成功必须经真实timer事件而非定时轮询；失败也要关闭两条线程。
# 函数用途: 验证真实线程唤醒链和异常路径的finally清理，不把主机负载当50ms性能门。
def test_timer_thread_wakes_due_controller_before_backstop(tmp_path, monkeypatch):
    from agent_py_agent.cli import gateway_loops as loops

    context, registry, index = context_for(tmp_path, owner_maintenance_scan_interval_seconds=600)
    hints = loops._OwnerWakeHints(context)
    controller = loops._GatewaySchedulerDueController(context)
    hints.bind_controller("scheduler_due", controller)
    initial_tick = threading.Event()
    awakened = threading.Event()
    tick = controller.tick

    def observe_tick():
        result = tick()
        initial_tick.set()
        if registry.snapshot():
            awakened.set()
        return result

    monkeypatch.setattr(controller, "tick", observe_tick)
    stop = threading.Event()
    thread = threading.Thread(target=controller.run, args=(stop,))
    try:
        hints.start()
        thread.start()
        initial_tick.wait()
        index.sync_owner(OWNER, store(time.time() + 0.1))
        awakened.wait()  # timer 不叫醒，就要等满十分钟的兜底
        assert [(owner.provider, owner.owner_kind, owner.owner_id) for owner in registry.snapshot()] == [KEY]
    finally:
        stop.set()
        try:
            hints.close()
        finally:
            if thread.ident is not None:
                thread.join(5)
            assert not thread.is_alive(), "due controller leaked after cleanup"
            assert not hints.timer.snapshot()["running"], "timer leaked after cleanup"


@pytest.mark.parametrize("context", [SimpleNamespace(), SimpleNamespace(agent=None)])
def test_missing_base_agent_is_explicitly_rejected(context):
    from agent_py_agent.cli import gateway_loops as loops

    with pytest.raises(RuntimeError, match="缺少已初始化的 agent"):
        loops._gateway_agent_from_context(context)


def test_listener_exception_does_not_undo_commit_and_restart_rebuilds(tmp_path):
    from agent_py_agent.cli import gateway_loops as loops

    assert callable(getattr(loops, "_OwnerWakeHints", None))
    context, registry, index = context_for(tmp_path)

    def failed(*args):
        raise RuntimeError("lost hint")

    remove = index.add_due_listener(failed)
    index.sync_owner(OWNER, store(time.time() - 1))
    remove()
    assert index.listener_failures == 1
    hints = loops._OwnerWakeHints(context)
    controller = loops._GatewaySchedulerDueController(context)
    hints.bind_controller("scheduler_due", controller)
    assert hints.timer.snapshot()["live_keys"] == 0
    controller.tick()
    hints.refresh_scheduler()
    assert registry.snapshot()
    assert hints.timer.snapshot()["live_keys"] > 0
    hints.close()


def test_due_legacy_repair_notifies_after_commit(tmp_path):
    index = SchedulerDueIndex(tmp_path / "due.sqlite3")
    assert callable(getattr(index, "add_due_listener", None))
    home = tmp_path / "owners/providers/feishu/users/alice/data/scheduler"
    home.mkdir(parents=True)
    (home / "store.json").write_text(json.dumps({**store(200), "updated_at": 100}))
    seen = []
    remove = index.add_due_listener(lambda owner, due, revision: seen.append((owner, due)))
    try:
        index.repair_legacy_owner_ledgers(tmp_path / "owners")
        assert seen == [(KEY, 200)]
    finally:
        remove()


def test_idle_controller_queries_once_per_backstop(tmp_path, monkeypatch):
    from agent_py_agent.cli import gateway_loops as loops

    assert callable(getattr(loops, "_OwnerWakeHints", None))
    context, _registry, index = context_for(tmp_path)
    hints = loops._OwnerWakeHints(context)
    controller = loops._GatewaySchedulerDueController(context)
    hints.bind_controller("scheduler_due", controller)
    steps = []
    original = index.claim_due_owners

    def claim(**kwargs):
        steps.append("query")
        return original(**kwargs)

    # 空闲时没人提示，每次等待都等满兜底间隔；这里只记下要等多久，不真等。
    def wait_out(seconds):
        steps.append(seconds)
        if len(steps) == 6:
            stop.set()
        return False

    monkeypatch.setattr(index, "claim_due_owners", claim)
    monkeypatch.setattr(controller._wake_event, "wait", wait_out)
    stop = threading.Event()
    hints.start()
    try:
        controller.run(stop)
        assert steps == ["query", 0.06] * 3
        assert hints.timer.snapshot()["live_keys"] == 0 and not controller._wake_event.is_set()
    finally:
        hints.close()


def test_closed_hint_wait_cannot_lose_shutdown_to_clear(tmp_path):
    from agent_py_agent.cli import gateway_loops as loops
    context, _registry, _index = context_for(tmp_path)
    hints = loops._OwnerWakeHints(context)
    hints.close()
    event = hints.events["scheduler_due"]
    event.clear()  # close发生于消费者clear之前的确定性交错
    proxy = loops._HintedStopWait(threading.Event(), event, 600, hints._closed_event)
    assert proxy.wait(600)  # 停止信号丢了就要等满十分钟


def test_backpressure_does_not_rearm_overdue_deadlines_in_a_hot_loop(tmp_path):
    from agent_py_agent.cli import gateway_loops as loops
    context, _registry, index = context_for(tmp_path)
    hints = loops._OwnerWakeHints(context)
    try:
        index.sync_owner(OWNER, store(time.time() - 10))
        hints.timer.cancel((KEY, "scheduler_due"))
        hints.refresh_scheduler()
        with hints.timer._condition:
            due, _revision = hints.timer._heap.get(("scheduler-backstop", "scheduler_due"))
        assert due > time.time()
        hints._publish(KEY, "maintenance", time.time() - 10)
        before = hints.timer.snapshot()["generation"]
        hints._publish(KEY, "maintenance", time.time() - 9)
        assert hints.timer.snapshot()["generation"] == before
    finally:
        hints.close()


def test_unavailable_priority_index_cannot_prevent_authoritative_tick(tmp_path, monkeypatch):
    from agent_py_agent.cli import gateway_loops as loops
    context, _registry, _index = context_for(tmp_path)
    hints = loops._OwnerWakeHints(context)
    controller = loops._GatewayOwnerMaintenanceController(context)
    hints.bind_controller("maintenance", controller)
    called = []

    def unavailable(**kwargs):
        raise OSError("index unavailable")

    monkeypatch.setattr(hints.index, "priority_owners", unavailable)
    monkeypatch.setattr(controller, "tick", lambda: called.append(True))
    monkeypatch.setattr(loops, "_run_loop_with_backoff", lambda stop, tick, site: tick())
    try:
        controller.run(threading.Event())
        assert called == [True]
    finally:
        hints.close()


def test_gateway_due_commit_arms_earlier_work_while_notice_reader_is_stalled(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    from agent_py_agent.cli import gateway_loops as loops

    context, registry, index = context_for(tmp_path, owner_maintenance_scan_interval_seconds=60)
    hints = loops._OwnerWakeHints(context)
    controller = loops._GatewaySchedulerDueController(context)
    hints.bind_controller("scheduler_due", controller)
    started, release = threading.Event(), threading.Event()
    read = index.next_due_at

    def paused_read(owner=None, **kwargs):
        if owner == KEY:
            started.set()
            release.wait()
        return read(owner, **kwargs)

    monkeypatch.setattr(index, "next_due_at", paused_read)
    hints.start()
    try:
        with ThreadPoolExecutor(max_workers=1) as workers:
            with hints._notice_lock:
                publish = workers.submit(index.publish_due, OWNER, time.time() - 1,
                                         now=time.time(), deadline=time.monotonic() + 600)
                try:
                    assert publish.result() > 0  # 提示锁和读者都还占着，发布照样返回
                    started.wait()
                    hints.events["scheduler_due"].wait()
                    assert controller.tick() == 1
                    assert [(x.provider, x.owner_kind, x.owner_id) for x in registry.snapshot()] == [KEY]
                finally:
                    release.set()
    finally:
        hints.close()


@pytest.mark.parametrize("owner", [("local", "main", "main"), ("feishu", "user", "alice")], ids=["tui", "feishu"])
def test_gateway_heartbeat_keeps_running_while_later_projection_waits_for_sqlite_pool(tmp_path, monkeypatch, owner):
    from contextlib import closing

    from agent_py_agent.agent.io import sqlite_pool
    from agent_py_agent.agent.scheduler.repository import (
        SchedulerJobCreateRequest,
        SchedulerRepository,
    )
    from agent_py_agent.cli import gateway_loops as loops

    context, _, index = context_for(tmp_path)
    provider, kind, identity = owner
    repository = SchedulerRepository(tmp_path / "owners" / provider / identity / "data" / "scheduler",
                                     owner_provider=provider, owner_kind=kind, owner_id=identity, due_index=index)
    repository.create_job(SchedulerJobCreateRequest(
        name="periodic", prompt="isolated run", thread_id="thread", source_task_id="", source_request_id="fixture",
        now=900, schedule={"kind": "every", "every_seconds": 600, "anchor_at": 1000, "timezone": "UTC"},
    ))
    run, = repository.reserve_due_runs(now=1000)
    claim = repository.claim_run(run["run_id"], lease_seconds=30, now=1001)
    assert index.next_due_at(owner) == 1031
    hints = loops._OwnerWakeHints(context)
    monkeypatch.setattr(sqlite_pool, "_APPLIED_LIMITS", sqlite_pool._AppliedSqliteLimits())
    monkeypatch.setattr(sqlite_pool, "SQLITE_CONNECTIONS_PER_DB_COUNT", 1)
    waiting, finished = threading.Event(), threading.Event()
    outcomes = []
    original_wait = sqlite_pool._reserve_waiting
    original_publish = index.publish_later_due

    def reserve(path, reserve, **kwargs):
        if path == index.path and threading.current_thread().name == "gateway-scheduler-projection":
            waiting.set()
        return original_wait(path, reserve, **kwargs)

    def publish(*args, **kwargs):
        try:
            result = original_publish(*args, **kwargs)
            outcomes.append(result)
            return result
        finally:
            finished.set()

    monkeypatch.setattr(sqlite_pool, "_reserve_waiting", reserve)
    monkeypatch.setattr(index, "publish_later_due", publish)
    hints.start()
    try:
        with closing(sqlite_pool.open_budgeted_sqlite(index.path)):
            assert repository.heartbeat_run(run["run_id"], claim["claim_id"], lease_seconds=60, now=1010)
            assert repository.get_active_run(run["run_id"])["claim_expires_at"] == 1070
            waiting.wait()
            assert not finished.wait(0.12)  # 实际连接占用跨过原 75ms 拍。
        finished.wait()
        assert outcomes == [True]
        assert index.next_due_at(owner) == 1070
    finally:
        hints.close()
    assert not hints._due_work_thread.is_alive()


def test_gateway_later_queue_keeps_newest_generation_and_cannot_overwrite_earlier_work(tmp_path, monkeypatch):
    context, _, index = context_for(tmp_path)
    from agent_py_agent.cli import gateway_loops as loops

    hints = loops._OwnerWakeHints(context)
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    original = index.publish_later_due
    seen = []
    results = []

    def held_publish(owner, due, **kwargs):
        seen.append((due, kwargs["confirmed_at"]))
        try:
            if len(seen) == 1:
                entered.set()
                release.wait()
            result = original(owner, due, **kwargs)
            results.append(result)
            return result
        finally:
            if len(seen) == 2:
                finished.set()

    monkeypatch.setattr(index, "publish_later_due", held_publish)
    index.publish_due(OWNER, 100, now=1)
    hints.start()
    try:
        index.publish_covered_later_due(OWNER, 130, confirmed_at=3, deadline=time.monotonic() + 600)
        entered.wait()
        index.publish_covered_later_due(OWNER, 160, confirmed_at=6, deadline=time.monotonic() + 600)
        index.publish_covered_later_due(OWNER, 140, confirmed_at=4, deadline=time.monotonic() + 600)
        index.publish_due(OWNER, 90, now=7)
        release.set()
        finished.wait()
        assert seen == [(130, 3), (160, 6)] and results == [False, False]
        assert index.next_due_at(OWNER) == 90
    finally:
        release.set()
        hints.close()


def test_gateway_later_due_reports_actual_sqlite_busy_and_keeps_covered_row(tmp_path, monkeypatch, caplog):
    import sqlite3
    from contextlib import closing

    from agent_py_agent.agent.io import sqlite_pool
    from agent_py_agent.cli import gateway_loops as loops

    context, _, index = context_for(tmp_path)
    index.publish_due(OWNER, 100, now=1)
    hints = loops._OwnerWakeHints(context)
    monkeypatch.setattr(sqlite_pool, "SQLITE_POOLED_CAPACITY_WAIT_SECONDS", 0.075)
    finished = threading.Event()
    original = hints._perform_later_due_work

    def perform(*args):
        try:
            original(*args)
        finally:
            finished.set()

    monkeypatch.setattr(hints, "_perform_later_due_work", perform)
    hints.start()
    try:
        with closing(sqlite3.connect(index.path, timeout=0, isolation_level=None)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            try:
                index.publish_covered_later_due(OWNER, 200, confirmed_at=2, deadline=time.monotonic() + 600)
                finished.wait()
                assert index.next_due_at(OWNER) == 100
            finally:
                writer.rollback()
        [record] = [row for row in caplog.records if "SCHEDULER_LATER_DUE_WORK_DEFERRED" in row.message]
        assert record.levelname == "WARNING"
        assert "sqlite_errorcode=5" in record.message and "prior_projection=covered" in record.message
        assert hints._due_work_thread.is_alive()
    finally:
        hints.close()


@pytest.mark.parametrize("owner", [OWNER, {"provider": "local", "kind": "main", "id": "main"}])
@pytest.mark.parametrize("leased", [False, True])
def test_committed_heartbeat_hint_survives_exhausted_sqlite_slice(tmp_path, monkeypatch, owner, leased):
    """提交成功即使耗尽写片，也应通知本次生效时间；领取租期优先，旧代次不发。"""
    index = SchedulerDueIndex(tmp_path / "due.sqlite3")
    seen = []
    remove = index.add_due_listener(lambda key, due, revision: seen.append((key, due, revision)))
    try:
        index.publish_due(owner, 1040, now=1010)
        if leased:
            assert len(index.claim_due_owners(now=1040, lease_seconds=20)) == 1
        prior = seen[-1]
        count = len(seen)
        notify = index._notify_due_change
        wall = time.monotonic
        elapsed, slice_seconds = 0.0, 600.0

        def after_commit(*args, **kwargs):
            nonlocal elapsed
            elapsed += 2 * slice_seconds  # 提交之后写片才用完
            return notify(*args, **kwargs)

        monkeypatch.setattr(time, "monotonic", lambda: wall() + elapsed)
        monkeypatch.setattr(index, "_notify_due_change", after_commit)
        confirmed = 1041 if leased else 1011
        assert index.publish_later_due(owner, 1041, confirmed_at=confirmed, deadline=time.monotonic() + slice_seconds)
        expected = 1060 if leased else 1041
        assert index.next_due_at(owner) == expected
        assert seen[-1][1] == expected
        assert len(seen) == count + 1 and seen[-1][0] == prior[0] and seen[-1][2] > prior[2]
        assert not index.publish_later_due(owner, 1070, confirmed_at=confirmed,
                                           deadline=time.monotonic() + slice_seconds)
        assert len(seen) == count + 1
    finally:
        remove()


@pytest.mark.parametrize("newer", [950, 1050, 0])
def test_late_heartbeat_reordered_notification_cannot_supersede_newer_commit(tmp_path, monkeypatch, newer):
    """首次提交后切到另一写者，再恢复首次通知；按修订取最新值必须与权威相符。"""
    index = SchedulerDueIndex(tmp_path / "due.sqlite3")
    other = SchedulerDueIndex(index.path)
    index.publish_due(OWNER, 1040, now=1010)
    seen = []
    remove = index.add_due_listener(lambda key, due, revision: seen.append((revision, due)))
    notify = index._notify_due_change

    def after_second_commit(*args, **kwargs):
        assert other.next_due_at(OWNER) == 1041
        if newer < 1041:
            other.publish_due(OWNER, newer, now=1012)
        else:
            assert other.publish_later_due(OWNER, newer, confirmed_at=1012, deadline=time.monotonic() + 600)
        return notify(*args, **kwargs)

    monkeypatch.setattr(index, "_notify_due_change", after_second_commit)
    try:
        assert index.publish_later_due(OWNER, 1041, confirmed_at=1011, deadline=time.monotonic() + 600)
        assert len(seen) == 2 and seen[0][0] != seen[1][0]
        assert max(seen)[1] == index.next_due_at(OWNER) == (newer or None)
    finally:
        remove()
