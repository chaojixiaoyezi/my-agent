"""合成已结束历史。逻辑钟只制造交错，验收数实际启动的工作。"""
import sqlite3
from collections import OrderedDict
from contextlib import closing
from types import SimpleNamespace

import pytest

from agent_py_agent.agent import owner_wake_discovery as wake
from agent_py_agent.agent.gateway_parts import owner_retention as retire
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.tests.support.slice_clock import product_clock as product_clock


# 函数用途: 在两条路径的真实运行表放入已关闭的任务。
@pytest.fixture(params=[(p, n) for p in ("local/main", "providers/feishu/users/one") for n in (5000, 50000)])
def history(tmp_path, request):
    home = tmp_path / "owners" / request.param[0]
    RuntimeRepository(home / "runtime.db", instance_id="synthetic")
    with closing(sqlite3.connect(home / "runtime.db")) as db, db:
        db.execute("""WITH RECURSIVE past(i) AS (VALUES(1) UNION ALL SELECT i+1 FROM past WHERE i<?)
                      INSERT INTO task_runs(task_run_id,task_id,status,created_at,updated_at,closed_at)
                      SELECT 'r'||i, 't'||i,'completed',i,i,i FROM past""", (request.param[1],))
    return home


# 函数用途: 跨过片末的那一户要能退，下一户下片才开始。
def test_finish_started_owner(history, monkeypatch, product_clock):
    checked = []
    original = wake._runtime_retirement_present

    # 函数用途: 只在已经进了一户之后用完本批时间。
    def visit(home, read):
        checked.append(home)
        product_clock.now += 1
        return original(home, read)

    monkeypatch.setattr(wake, "_runtime_retirement_present", visit)
    agent = SimpleNamespace(home_paths=SimpleNamespace(owner_home_dir=history))
    rows = [retire._OwnerIdleObservation(None, (i,), (i,), agent, agent, 0, 1, False) for i in range(2)]
    expected = list(rows)
    released = []
    for _ in range(2):
        released.extend(retire._verify_owner_retirement(rows, OrderedDict())[0])
    assert (len(checked), len(released)) == (2, 2)
    assert released == expected
    repo = RuntimeRepository(history / "runtime.db")
    repo.upsert_wake(root_task_id="t1", next_due_at=1)
    assert wake.owner_retirement_readiness(history) is wake.OwnerRetirementState.PRESENT


# 函数用途: 损坏的调度记录留在池内，复查越等越久，收到活动立即再核实。
def test_retire_stalled_owner(history, product_clock, capsys):
    ledger = history / "data/scheduler/store.json"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    ledger.write_bytes(b"{")
    agent = SimpleNamespace(home_paths=SimpleNamespace(owner_home_dir=history))
    key = ("local", "main", "main") if history.name == "main" else ("feishu", "user", history.name)
    activity = {key: product_clock.now}
    pool = SimpleNamespace(idle_scan_count=lambda: 1, scan_idle=lambda now: (key, (key, agent, 0)))
    supervisor = SimpleNamespace(_owner_pool=pool, _curator_inflight={}, _active_threads_for_owner=lambda identity: False,
                                 _registry=SimpleNamespace(_activity_at=activity))
    state = retire._OwnerRetireMaintenance(None)

    # 函数用途: 走真实的筛选和取证两步。
    def step():
        rows = retire._scan_owner_retirement(supervisor, state, 60, product_clock.now)
        return len(rows), len(retire._verify_owner_retirement(rows, state.kept_until)[0])

    calls = []
    for tick in range(120):
        product_clock.now += retire._OWNER_RETIRE_PERIOD_SECONDS
        visits, released = step()
        assert not released
        if visits:
            calls.append(tick)
    ledger.unlink()
    activity[key] = product_clock.now
    assert step() == (1, 1)
    with capsys.disabled():
        print("retirement", len(calls))
    assert 2 <= len(calls) <= 24
    assert calls[-1] - calls[-2] > calls[1] - calls[0]


# 函数用途: 用真实用户布局恢复当天的持久续点，重启后也不能丢掉完成集。
@pytest.fixture
def paths(history, tmp_path):
    from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
    from agent_py_agent.agent.user_space.owner_resolver import (
        ensure_owner_home,
        home_paths_with_owner,
        owner_identity_from_owner_id,
    )

    base = ensure_my_agent_home(tmp_path)
    identity = owner_identity_from_owner_id(history.relative_to(base.owners_dir).as_posix())
    return home_paths_with_owner(base, ensure_owner_home(base.root, identity))


# 函数用途: 只剩归档锁续页时，停用的全局索引不能再拉起全部存储通道和配额。
def test_archive_only_continuation(paths):
    from unittest.mock import patch

    from agent_py_agent.agent.memory_store.retention_scan import file_fingerprint
    from agent_py_agent.agent.user_space import owner_maintenance as work

    now = 2_000_000_000
    marker = dict(schema_generation=1, maintenance_epoch=1, last_attempt_at=now, last_daily_cleanup_at=now,
                  apply_outcome="applied", status="success", legal_hold=False, isolated_error_count=0,
                  retention_policy_fingerprint=file_fingerprint(paths.owner_retention_json),
                  retention_scan_partial=False, maintenance_partial=True,
                  daily_archive_locks={"partial": True, "cursor": {}},
                  storage_maintenance=dict(schema_generation=1, maintenance_epoch=1, pass_started_at=now,
                                           partial=True, continuation_pending=False, retention_deletion_safe=True,
                                           pending_kinds=["global_indexes"], errors=[], cursors={}))
    state = paths.owner_data_dir / "maintenance.json"
    work._publish_marker(state, marker, (1, 0))
    with (patch.object(work, "run_owner_storage_maintenance_slice", wraps=work.run_owner_storage_maintenance_slice) as all_stores,
          patch.object(work, "_deferred_quota_reconciliation", wraps=work._deferred_quota_reconciliation) as quota,
          patch.object(work, "_daily_archive_lock_page", wraps=work._daily_archive_lock_page) as page):
        report = work.run_owner_retention_if_due(paths, now=now + 3, include_global_indexes=False)
        assert report.carried
        assert (all_stores.call_count, quota.call_count, page.call_count) == (0, 0, 1)
    assert work.owner_retention_maintenance_at(paths.owner_home_dir, now=now + 6) == now + 86400


# 函数用途: 保留取证还要读下一页，已经走完的本库清理和打包不能重开一轮。
def test_retention_page_keeps_completed_lanes(paths):
    from unittest.mock import patch

    from agent_py_agent.agent import user_space
    from agent_py_agent.agent.memory_store.retention_models import MemoryRetentionReport
    from agent_py_agent.agent.memory_store.retention_scan import file_fingerprint
    from agent_py_agent.agent.user_space import owner_maintenance as work

    now = 2_000_000_000
    fingerprint = file_fingerprint(paths.owner_retention_json)
    retention = MemoryRetentionReport(applied=True, actions=(), scan_partial=True, policy_fingerprint=fingerprint)
    previous = dict(maintenance_partial=True, retention_scan_partial=True, last_attempt_at=now,
                    last_daily_cleanup_at=now, retention_policy_fingerprint=fingerprint, legal_hold=False,
                    storage_maintenance=dict(pass_started_at=now, continuation_pending=False, retention_deletion_safe=False,
                                             pending_kinds=[], preservation_lanes={"pending_kinds": []},
                                             turn_file_pack={"pending": False}, wake_ledger_pack={"pending": False},
                                             task_record_pack={"pending": False}, quota_reconciliation={"complete": True},
                                             deferred_reason="retention_not_safe"))
    with patch.object(user_space, "pack_turn_files_slice", wraps=user_space.pack_turn_files_slice) as pack:
        result = work.run_owner_storage_maintenance_slice(paths, previous, retention, now=now + 5, state_locked=True)
        ran = set(result["preservation_lanes"]["ran"])
        assert (len(ran & {"runtime_history", "local_events"}), pack.call_count) == (0, 0)
    next_day = work.run_owner_storage_maintenance_slice(paths, previous, retention, now=now + 86400, state_locked=True)
    assert {"runtime_history", "local_events"} <= set(next_day["preservation_lanes"]["ran"])


# 函数用途: 两条真实调度路径共用同一个登记表，冷页每轮都能发现本人。
@pytest.fixture
def stores(paths, monkeypatch):
    from agent_py_agent.agent.owner_scoped_pool import ActiveOwnerRegistry
    from agent_py_agent.agent.settings.config import AgentConfig
    from agent_py_agent.agent.user_space.automatic_storage_upgrade import AutomaticStorageUpgrade
    from agent_py_agent.agent.user_space.owner_resolver import owner_identity_from_owner_id
    from agent_py_agent.cli import gateway_loops as loops

    home = paths.owner_home_dir
    registry = ActiveOwnerRegistry(max_owners=64)
    config = AgentConfig(storage_migration_cpu_budget_percent=100, owner_maintenance_scan_interval_seconds=60)
    agent = SimpleNamespace(config=config, home_paths=paths, _active_owner_registry=registry)
    upgrade = AutomaticStorageUpgrade(agent, paths.owners_dir, home, 60)
    migration = loops._GatewayStorageMigrationController(SimpleNamespace(agent=agent))
    page = SimpleNamespace(targets=[SimpleNamespace(home_dir=home)], next_cursor=None)
    monkeypatch.setattr(loops, "discover_owner_home_page", lambda owners, limit, after_cursor: page)
    monkeypatch.setattr(upgrade, "_discover", lambda: home)
    migration._steady = upgrade._steady = True
    return home, upgrade, migration, registry, owner_identity_from_owner_id(paths.owner_id)


# 函数用途: 同一个人每轮都在冷发现页，也不能打断未转换的退避；有新活动立即重新交办。
def test_storage_stalled(stores, product_clock, capsys):
    home, upgrade, migration, registry, identity = stores
    checks = [[], []]
    for i in range(120):
        for owner in upgrade._steady_owners():
            assert owner == home
            checks[0].append(i)
            upgrade._later(home)
        migration._owner = migration._next_steady_owner()
        if migration._owner is not None:
            assert migration._owner == home
            checks[1].append(i)
            migration._incomplete = True
            migration._finish_owner()
        product_clock.now += 60
    with capsys.disabled():
        print("storage stalled", tuple(map(len, checks)))
    registry.note_completed_turn(identity)
    assert list(upgrade._steady_owners()) == [home]
    assert migration._next_steady_owner() == home
    for visits in checks:
        assert 2 <= len(visits) <= 24
        assert visits[-1] - visits[-2] > visits[1] - visits[0]


# 函数用途: 升级完结后冷页不再交办。外部进程写入后，重启要重新拿到这个人。
def test_storage_current(stores, capsys):
    import subprocess
    import sys

    from agent_py_agent.agent.user_space.storage_lane_proof import StorageLaneProofs

    home, upgrade, migration, registry, identity = stores
    policy = upgrade._policy(home)
    proof = upgrade._proofs.begin(home, policy)
    proof.database(home / "runtime.db")
    assert upgrade._proofs.finish(proof, policy)
    migration._owner = home
    migration._finish_owner()
    registry.note_completed_turn(identity)
    checks = sum(len(list(upgrade._steady_owners())) for _ in range(12))
    assert migration._next_steady_owner() is None
    assert StorageLaneProofs("upgrade").begin(home, policy) is None
    subprocess.run([sys.executable, "-I", "-c",
                    "import sqlite3,sys\nwith sqlite3.connect(sys.argv[1]) as db:\n"
                    " db.execute(\"UPDATE task_runs SET closed_at=0 WHERE task_run_id='r1'\")",
                    str(home / "runtime.db")], check=True)
    assert StorageLaneProofs("upgrade").begin(home, policy) is not None
    with capsys.disabled():
        print("current", checks)
    assert checks == 0


# 函数用途: 原有复核节拍上不空转，五分钟对账和新唤醒仍然逐一进入规划。
def test_idle_step(paths, monkeypatch, product_clock, capsys):
    import os
    import time
    from threading import Event
    from unittest.mock import patch

    from agent_py_agent.agent.common import cache_freshness, step_looks
    from agent_py_agent.agent.conversation.models import ConversationThread
    from agent_py_agent.agent.conversation.runtime import BackgroundMainAgentScheduler
    from agent_py_agent.agent.conversation.store import ConversationStore
    from agent_py_agent.agent.settings.config import AgentConfig
    from agent_py_agent.agent.user_space import kept_files
    from agent_py_agent.cli import gateway_loops as loops
    from agent_py_agent.tests.support.slice_clock import module_clock

    home = paths.owner_home_dir
    part = "conversations" if home.name == "main" else "workspace/runtime/workspaces/ws_feishu/conversations"
    start = time.time() + 60
    module_clock(monkeypatch, cache_freshness, time=lambda: start)
    with kept_files.writable_process_scope(True):
        store = ConversationStore(home / part)
        store.threads.write(ConversationThread(thread_id="t", canonical_user_id="u"))
        agent = SimpleNamespace(home_paths=paths, conversation_store=store,
                                subagents=SimpleNamespace(runtime_db=RuntimeRepository(home / "runtime.db")),
                                config=AgentConfig(background_idle_owner_max_backoff_seconds=10))
        scheduler = BackgroundMainAgentScheduler({"runtime": SimpleNamespace(agent=agent), "store": store})
        scheduler._wake_reconcile_last_at = scheduler._orphan_reclaim_last_at = start
        supervisor = object.__new__(loops._BackgroundMainSupervisor)
        supervisor._base_agent = agent
        supervisor._wake_event = Event()
        supervisor._lane_retry = loops.BackgroundLaneRetry()
        key = id(agent)
        supervisor._leftovers_checked = {key: scheduler}
        origin = product_clock.now

        # 函数用途: 每次都走到上一轮规划确定的复查点。
        def step(tick):
            product_clock.now = origin + tick
            with step_looks.one_step():
                return supervisor._plan_owner_threads(key, scheduler, 2, active_threads=set(), active_agents=set(),
                                                      planned_at=start + tick, planned_mono=product_clock.now,
                                                      deadline=product_clock.now + 2)

        try:
            for i in range(6):
                step(i * 10)
            with (patch.object(os, "stat", wraps=os.stat) as stat,
                  patch.object(os, "lstat", wraps=os.lstat) as lstat,
                  patch.object(os, "scandir", wraps=os.scandir) as scan,
                  patch.object(scheduler, "prepare_tick", wraps=scheduler.prepare_tick) as prepare,
                  patch.object(scheduler, "ready_thread_ids", wraps=scheduler.ready_thread_ids) as ready,
                  patch.object(loops, "owner_wake_schedule", wraps=loops.owner_wake_schedule) as schedule):
                for i in range(6, 18):
                    step(i * 10)
                counts = prepare.call_count, ready.call_count, schedule.call_count
                file_calls = stat.call_count + lstat.call_count + scan.call_count
                with capsys.disabled():
                    print("idle", counts, "stat+lstat+scandir", file_calls)
                # 两次原定的整分钟重验保留，其他十拍不重复打开规划。
                assert counts == (2, 2, 2)
                # 十二拍合计，每拍约三十次，跟历史多少无关。目录是否缺失只看上级，会多走几层上级目录。
                assert file_calls <= 400
                assert scheduler.gateway_step_idle(start + 171)
                assert not scheduler.gateway_step_idle(start + 300)
                store.wakes.raise_signal({"thread_id": "t", "urgency": "normal", "reason": "timer_due", "summary": "tick"})
                assert step(173) == ["t"]
        finally:
            supervisor._drop_owner_planner_scope(key)
            scheduler.close_gateway_ready_planning()
