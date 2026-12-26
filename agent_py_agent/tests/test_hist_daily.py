"""大库存量下每人每天的维护开销、旧任务发现和中断接管。"""
from __future__ import annotations

import json
import os
import time
from dataclasses import replace
from pathlib import Path

import pytest

from agent_py_agent.agent import owner_wake_discovery as discovery
from agent_py_agent.agent.common import cache_freshness
from agent_py_agent.agent.common.cleanup_calendar import DAY_SECONDS
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.user_space import owner_maintenance as maintenance
from agent_py_agent.tests import test_hist_sweep as wakes
from agent_py_agent.tests import test_hist_tidy as tidy
from agent_py_agent.tests import test_hist_usage as usage
from agent_py_agent.tests.support.slice_clock import (
    module_clock,
    product_clock,  # noqa: F401
)

# 用真实的盘上布局计数，旧任务目录不经过测试视图。
KEPT_VIEW = False


# 函数用途: 从实际分页次序取末页一个名字，不假定文件系统按创建顺序返回。
def _last(root, parts):
    cursor = {}
    seen = []
    while True:
        names, cursor, complete = discovery.directory_page(root, parts, cursor, 64, require_dir_fd=False)
        seen.extend(names)
        if complete:
            return seen[-1]


# 函数用途: 中间一页暂时读不到，下一轮必须续那一页并保留前面查明的正结果。
@pytest.mark.parametrize("owner", wakes._OWNERS)
def test_retry_missing_page(tmp_path, monkeypatch, owner):
    costs, outcomes = [], []
    for count in wakes._COUNTS:
        home = tmp_path / str(count) / "owners" / owner
        agent = tidy._finished_runs(home, owner, count)
        scheduler = wakes._scheduler(home, owner)
        links = scheduler.store.storage.tasks_dir
        for i in range(count):
            task_id = f"finished-{i}"
            (links / f"{task_id}.json").write_text(json.dumps({"task_id": task_id, "status": "completed"}))
        target = Path(_last(home, links.relative_to(home).parts)).stem
        wakes._files(scheduler, target, "active")
        seen = []
        page = discovery.directory_page

        # 函数用途: 模拟第二页读取时短暂的权限故障，记录下一轮的第一个位置。
        def observe(root, parts, cursor, limit, *, require_dir_fd):
            if Path(root).joinpath(*parts) == links:
                seen.append(dict(cursor))
                if len(seen) == 2:
                    raise PermissionError("第二页暂时不可读")
            return page(root, parts, cursor, limit, require_dir_fd=require_dir_fd)

        with monkeypatch.context() as patch:
            patch.setattr(discovery, "directory_page", observe)
            wakes._round(scheduler, 1000, False)
            assert len(seen) == 2 and seen[1]
            with wakes._measure(monkeypatch, home) as (resumed, _):
                scheduler._reconcile_wake_queue(now=1300)
            wakes._round(scheduler, 1300, False)
        ids = {w["root_task_id"] for w in agent.subagents.runtime_db.list_pending_wakes()}
        outcomes.append((seen[2:3] == seen[1:2], ids == {target}))
        costs.append(resumed["total"])
    print("缺页 下轮首片/续点及发现", owner, costs, outcomes)
    assert outcomes == [(True, True)] * 2
    assert costs[1] <= costs[0] + 20


# 函数用途: 工作区列到末页后新增目录，不应把未覆盖的新目录推迟到次日。
@pytest.mark.parametrize("owner", wakes._OWNERS)
def test_changed_workspaces(tmp_path, monkeypatch, owner):
    costs, found = [], []
    for count in wakes._COUNTS:
        home = tmp_path / str(count) / "owners" / owner
        agent = tidy._finished_runs(home, owner, count)
        scheduler = wakes._scheduler(home, owner)
        root = home.joinpath(*discovery._TASK_DISCOVERY_WORKSPACE)
        link, _ = wakes._files(scheduler, "added", "active")
        body = link.read_bytes()
        link.unlink()
        page = discovery.directory_page

        # 函数用途: 取得旧名单后再提交另一个工作区的有效关联。
        def observe(root_dir, parts, cursor, limit, *, require_dir_fd):
            result = page(root_dir, parts, cursor, limit, require_dir_fd=require_dir_fd)
            if Path(root_dir).joinpath(*parts) == root and result[2]:
                later = root / "late/conversations/tasks"
                later.mkdir(parents=True)
                (later / link.name).write_bytes(body)
            return result

        with monkeypatch.context() as patch:
            patch.setattr(discovery, "directory_page", observe)
            wakes._round(scheduler, 1000, True)
        with wakes._measure(monkeypatch, home) as (calls, _):
            wakes._round(scheduler, 1001, True)
        found.append({w["root_task_id"] for w in agent.subagents.runtime_db.list_pending_wakes()})
        costs.append(calls["total"])
    print("工作区换代 下一拍", owner, costs, found)
    assert found == [{"added"}] * 2
    assert costs[1] <= costs[0] + 10


# 函数用途: 两个超过单片预算的真实 JSON 不能同片读完，也不能永久跳过。
@pytest.mark.parametrize("owner", wakes._OWNERS)
def test_large_task_state(tmp_path, monkeypatch, owner):
    costs, outcomes = [], []
    for count in wakes._COUNTS:
        home = tmp_path / str(count) / "owners" / owner
        agent = tidy._finished_runs(home, owner, count)
        scheduler = wakes._scheduler(home, owner)
        for task_id in ("large-one", "large-two"):
            _, state = wakes._files(scheduler, task_id, "active")
            state.write_text(json.dumps({"task_id": task_id, "status": "RUNNING",
                                         "summary": "a" * discovery.STORAGE_LANE_SLICE_BYTES}))
        with wakes._measure(monkeypatch, home) as (first, _):
            scheduler._reconcile_wake_queue(now=1000)
        wakes._round(scheduler, 1000, False)
        ids = {w["root_task_id"] for w in agent.subagents.runtime_db.list_pending_wakes()}
        outcomes.append((first["ledger"], ids))
        costs.append(first["total"])
    print("超大状态 首片/账本及发现", owner, costs, outcomes)
    assert outcomes == [(1, {"large-one", "large-two"})] * 2
    assert costs[1] <= costs[0] + 10


# 函数用途: 让日扫读到旧版具名目录深处的任务，平日只许按已知位置点查。
@pytest.mark.parametrize("owner", wakes._OWNERS)
def test_old_named_task(tmp_path, monkeypatch, owner):
    costs, found = [], []
    for count in wakes._COUNTS:
        home = tmp_path / str(count) / "owners" / owner
        agent = tidy._finished_runs(home, owner, count)
        scheduler = wakes._scheduler(home, owner)
        day = home / "tasks" / "2026-12-08"
        day.parent.mkdir(exist_ok=True)
        (day.parent / "unrelated.txt").write_bytes(b"unrelated")
        for i in range(count):
            work = day / f"old-name-{i}" / "work"
            work.mkdir(parents=True)
            (work / "state.json").write_text(json.dumps({"task_id": f"old-{i}", "status": "DONE"}))
        target = day / _last(home, ("tasks", day.name)) / "work/state.json"
        target.write_text(json.dumps({"task_id": "forgotten", "owner_id": owner, "status": "RUNNING"}))
        for name, value in (("broken", "{"), ("wrong", '{"owner_id":"wrong","task_id":"wrong","status":"RUNNING"}')):
            work = day / name / "work"
            work.mkdir(parents=True)
            (work / "state.json").write_text(value)
        for name in ("forgotten", "wrong"):
            (scheduler.store.storage.tasks_dir / f"{name}.json").write_text(json.dumps({
                "task_id": name, "status": "active", "thread_id": "thread",
            }))
        with wakes._measure(monkeypatch, home) as (first, _):
            scheduler._reconcile_wake_queue(now=1000)
        repo = agent.subagents.runtime_db
        for _ in range(12):
            with repo._runtime_connection() as conn:
                row = conn.execute("SELECT value FROM metadata WHERE key='wake.reconcile.legacy'").fetchone()
            if row or not vars(scheduler).get("_wake_reconcile_scan"):
                break
            scheduler._reconcile_wake_queue(now=1000)
        resumed = []
        page = discovery.directory_page

        # 函数用途: 重建调度器，核实第一张旧目录页从已提交的位置开始。
        def observe(root, parts, cursor, limit, *, require_dir_fd):
            if Path(root).joinpath(*parts) == day:
                resumed.append(bool(cursor))
            return page(root, parts, cursor, limit, require_dir_fd=require_dir_fd)

        with monkeypatch.context() as patch:
            patch.setattr(discovery, "directory_page", observe)
            wakes._round(wakes._scheduler(home, owner), 1001, False)
        ids = {w["root_task_id"] for w in repo.list_pending_wakes()}
        for row in repo.pop_due_wakes(now=1200):
            assert repo.settle_runtime_wake(row)
        with wakes._measure(monkeypatch, home) as (normal, _):
            wakes._round(wakes._scheduler(home, owner), 1300, False)
        found.append((ids, {w["root_task_id"] for w in repo.list_pending_wakes()}, resumed[:1]))
        costs.append((first["total"], normal["total"], normal["run_pages"]))
    print("旧目录 首片/五分钟/五分钟旧目录页", owner, costs, found)
    assert found == [({"forgotten"}, {"forgotten"}, [True])] * 2
    assert not any(row[2] for row in costs)
    assert all(larger <= smaller + 15 for smaller, larger in zip(*costs))


# 函数用途: 造一整批确实已结、仍在保留期内的任务树，日期与日扫同一时间基准。
def _recent(home, count, now):
    home = maintenance._default_identity_home(home)
    repo = RuntimeRepository(home.owner_home_dir / "runtime.db")
    with repo.transaction() as conn:
        conn.execute("INSERT INTO tasks(task_id,owner_id,created_at,updated_at) "
                     "WITH RECURSIVE ids(i) AS (VALUES(0) UNION ALL SELECT i+1 FROM ids WHERE i+1<?) "
                     "SELECT 'recent-'||i,?,?,? FROM ids", (count, home.owner_id, now - DAY_SECONDS - 1, now - DAY_SECONDS))
        conn.execute("INSERT INTO task_runs(task_run_id,task_id,status,created_at,updated_at,closed_at) "
                     "SELECT task_id,task_id,'done',created_at,updated_at,updated_at FROM tasks")
        conn.execute("INSERT INTO agent_runs(agent_run_id,task_run_id,run_id,role,status,created_at,updated_at) "
                     "SELECT task_id,task_id,task_id,'main','done',created_at,updated_at FROM tasks")
        assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name='sqlite_stat1'").fetchone()
    return repo


# 函数用途: 未到期的已结树不占后续页，检查实际使用的查询和旧树仍能到期。
@pytest.mark.parametrize("provider", ["local", "feishu"])
def test_tree_age(tmp_path, monkeypatch, provider):
    from agent_py_agent.agent.runtime_db.history_retention import maintain_runtime_history_lane
    from agent_py_agent.agent.user_space.storage_lanes import StorageLaneBudget, StorageLaneRequest

    costs = []
    now = time.time()
    for count in (5000, 50000):
        home = usage._home(tmp_path / str(count), provider)
        repo = _recent(home, count, now)
        with repo._runtime_connection() as conn:
            plan = [row[3] for row in conn.execute(
                "EXPLAIN QUERY PLAN SELECT closed_at FROM task_runs WHERE closed_at>0 ORDER BY closed_at LIMIT 1")]
        assert any("idx_task_runs_open_page" in detail and "SEARCH" in detail for detail in plan)
        request = StorageLaneRequest("runtime_history", home, now, {}, StorageLaneBudget(512, None, None),
                                     False, False, None, None)
        with wakes._measure(monkeypatch, home.owner_home_dir) as (calls, _):
            receipt = maintain_runtime_history_lane(request)
        costs.append((calls["total"], receipt["items"], receipt["complete"]))
        with repo.transaction() as conn:
            conn.execute("UPDATE tasks SET created_at=1,updated_at=2 WHERE task_id='recent-0'")
            conn.execute("UPDATE task_runs SET created_at=1,updated_at=2,closed_at=2 WHERE task_id='recent-0'")
            conn.execute("UPDATE agent_runs SET created_at=1,updated_at=2 WHERE task_run_id='recent-0'")
        older = maintain_runtime_history_lane(replace(request, now=now + DAY_SECONDS))
        assert older["retired_task_trees"] == 1
    print("任务树 调用/检查行/已完成", provider, costs, plan)
    assert all(complete and rows < 10 for _, rows, complete in costs)
    assert costs[1][0] <= costs[0][0] + 10


# 函数用途: 计入同一天的首片和全部续片，直至原入口认为不再到期。
def _daily(home, now):
    reports = []
    for _ in range(64):
        result = maintenance.run_owner_retention_if_due(home, now=now, include_global_indexes=False)
        if not result.ran:
            return reports
        reports.append(result)
    pytest.fail("本轮维护未收敛")


# 函数用途: 固定逻辑钟只计工作量，未遇任何遥测目录项时无需为下个目录重排整拍。
@pytest.mark.parametrize("provider", ["local", "feishu"])
@pytest.mark.usefixtures("product_clock")
def test_empty_phases(tmp_path, monkeypatch, provider):
    costs = []
    now = time.time()
    for count in wakes._COUNTS:
        home = usage._home(tmp_path / str(count), provider)
        _recent(home, count, now)
        with wakes._measure(monkeypatch, home.owner_home_dir) as (calls, _):
            initial = maintenance.run_owner_retention_if_due(home, now=now, include_global_indexes=False)
            assert initial.ran
        state = maintenance._maintenance_marker(home.owner_home_dir / "data/maintenance.json", context="test")
        storage = state["storage_maintenance"]
        costs.append((calls["total"], storage["lane_reports"]["task_call_telemetry"]["complete"]))
    print("空阶段 首片调用/遥测已完成", provider, costs)
    assert all(complete for _, complete in costs)
    assert costs[1][0] <= costs[0][0] + 30


# 函数用途: 两个状态域都经过正式迁入，确保测到需要读见证和行版本的维护。
def _activate(root):
    from agent_py_agent.agent.user_space import core_state, owner_state

    for name in ("maintenance.json", "retention_scan_cursor.json"):
        source = root / "data" / name
        source.write_bytes(b"{}")
        source.chmod(0o600)
    for domain in (core_state.MAINTENANCE, core_state.CURSOR):
        assert owner_state.activate(root, domain, ready=True).state == "imported"


# 函数用途: 逐通道查围栏时不重复开状态库，写入仍须走实库，含同日全部续片。
@pytest.mark.parametrize("provider", ["local", "feishu"])
@pytest.mark.usefixtures("product_clock")
def test_moved_readers(tmp_path, monkeypatch, provider):
    from agent_py_agent.tests.test_fc_owner_idle_calls import _count_owner_fs_calls

    module_clock(monkeypatch, cache_freshness, time=lambda: time.time() + 10)
    now = time.time()
    costs = []
    for count in wakes._COUNTS:
        home = usage._home(tmp_path / str(count), provider)
        root = home.owner_home_dir
        repo = _recent(home, count, now)
        _activate(root)
        assert _daily(home, now)
        with _count_owner_fs_calls(root) as daily, wakes._measure(monkeypatch, root) as (quiet, _):
            idle = _daily(home, now + DAY_SECONDS)
        repo.record_run_creation(owner_id=maintenance._default_identity_home(home).owner_id,
                                 goal="接手", conversation_task_id="another",
                                 run_id="other", role="main")
        with _count_owner_fs_calls(root) as work, wakes._measure(monkeypatch, root) as (calls, _):
            changed = _daily(home, now + 2 * DAY_SECONDS)
        assert changed and all(result.status == "success" for result in changed)
        costs.append((len(daily), len(work), quiet["total"], calls["total"], calls["sqlite3.connect"],
                      len(changed), len(idle)))
    print("迁入后 静止/变化/含路径检查两列/连接/变化片/静止片", provider, costs)
    assert all(a <= 15 and b <= 600 and q <= 15 and c <= 23 and d == 1 and not e
               for a, b, q, _, c, d, e in costs)
    # 同一档历史在关 WAL 前后实测相差 92 次路径检查。单列这笔固定差异，开库次数不准增长。
    assert costs[1][4] <= costs[0][4]
    assert all(larger <= smaller + margin
               for (smaller, larger), margin in zip(zip(*costs), (0, 15, 0, 100, 0, 0, 0), strict=True))


# 函数用途: 两档已结束主执行，一天静止，另一天外部写入，同一入口累计整轮文件调用。
@pytest.mark.parametrize("provider", ["local", "feishu"])
@pytest.mark.usefixtures("product_clock")
def test_daily_maintenance(tmp_path, monkeypatch, provider):
    from agent_py_agent.tests.test_fc_owner_idle_calls import _count_owner_fs_calls

    module_clock(monkeypatch, cache_freshness, time=lambda: time.time() + 10)
    costs = []
    now = time.time()
    for count in wakes._COUNTS:
        home = usage._home(tmp_path / str(count), provider)
        root = Path(home.owner_home_dir)
        _recent(home, count, now)
        assert _daily(home, now)
        with _count_owner_fs_calls(root) as quiet, wakes._measure(monkeypatch, root) as (idle, _):
            unchanged = _daily(home, now + DAY_SECONDS)
        tidy._old_main_run(root, maintenance._default_identity_home(home).owner_id)
        with _count_owner_fs_calls(root) as work, wakes._measure(monkeypatch, root) as (change, _):
            changed = _daily(home, now + 2 * DAY_SECONDS)
        costs.append((len(quiet), len(work), idle["total"], change["total"], len(unchanged), len(changed)))
        print("维护调用", provider, count, idle, change, costs[-1])
    assert all(a <= 15 and b <= 600 and i <= 15 and not c and d for a, b, i, _, c, d in costs)
    assert all(larger <= smaller + 20 for smaller, larger in zip(*costs))


# 函数用途: 真实写入后由另一清理轮检查早于七日的缓存截止点；临时文件原地变旧也要立即察觉。
@pytest.mark.parametrize("provider", ["local", "feishu"])
@pytest.mark.usefixtures("product_clock")
def test_age_and_in_place(tmp_path, monkeypatch, provider):
    from agent_py_agent.tests.test_fc_owner_idle_calls import _count_owner_fs_calls

    module_clock(monkeypatch, cache_freshness, time=lambda: time.time() + 10)
    costs = []
    now = time.time()
    for count in wakes._COUNTS:
        home = usage._home(tmp_path / str(count), provider)
        root = home.owner_home_dir
        _recent(home, count, now)
        due = root / "cache" / "near"
        due.write_bytes(b"near")
        stamp = now - 28.5 * DAY_SECONDS
        os.utime(due, (stamp, stamp))
        assert _daily(home, now)
        with _count_owner_fs_calls(root) as quiet:
            first = _daily(home, now + DAY_SECONDS)
        assert due.exists()
        with _count_owner_fs_calls(root) as work:
            second = _daily(home, now + 2 * DAY_SECONDS)
        costs.append((len(quiet), len(work), len(first), len(second)))
        assert not due.exists()
        # 新建一条尚未到期的文件，完成维护后只改文件本身，目录的时间不会变。
        late = root / "tmp" / "late"
        late.write_bytes(b"late")
        assert _daily(home, now + 3 * DAY_SECONDS)
        before = late.parent.stat().st_mtime_ns
        os.utime(late, (stamp, stamp))
        assert before == late.parent.stat().st_mtime_ns
        assert _daily(home, now + 4 * DAY_SECONDS) and not late.exists()
    print("到龄 静止/到龄/两日片", provider, costs)
    assert all(a <= 15 and not c and d for a, _, c, d in costs)
    assert all(larger <= smaller + 20 for smaller, larger in zip(*costs))


# 函数用途: 唤醒续点会改运行库，业务没有变化时仍可省日扫，第七天必须真正全扫。
@pytest.mark.parametrize("provider", ["local", "feishu"])
@pytest.mark.usefixtures("product_clock")
def test_weekly_pass(tmp_path, monkeypatch, provider):
    from agent_py_agent.tests.test_fc_owner_idle_calls import _count_owner_fs_calls

    module_clock(monkeypatch, cache_freshness, time=lambda: time.time() + 10)
    costs = []
    now = time.time()
    for count in wakes._COUNTS:
        home = usage._home(tmp_path / str(count), provider)
        root = home.owner_home_dir
        repo = _recent(home, count, now)
        assert _daily(home, now)
        with repo.transaction() as db:
            db.execute("INSERT INTO metadata(key,value) VALUES('wake.reconcile.links.test','changed')")
        with _count_owner_fs_calls(root) as daily:
            dates = [_daily(home, now + day * DAY_SECONDS) for day in range(1, 8)]
        costs.append((len(daily), [len(rows) for rows in dates]))
        assert dates[-1][-1].status == "success"
        assert maintenance.owner_maintenance_due(root, now=now - DAY_SECONDS)
    print("检查点变化 七日合计/逐日片", provider, costs)
    assert all(not any(days[:6]) and days[-1] for _, days in costs)
    assert costs[1][0] <= costs[0][0] + 20


# 函数用途: 逐户索引的另一端藏着马上到期的记录，重启读持久日期，真正到期时只删那条。
@pytest.mark.parametrize("provider", ["local", "feishu"])
@pytest.mark.usefixtures("product_clock")
def test_model_age(tmp_path, monkeypatch, provider):
    import subprocess
    import sys

    from agent_py_agent.tests.test_fc_owner_idle_calls import _count_owner_fs_calls

    module_clock(monkeypatch, cache_freshness, time=lambda: time.time() + 10)
    now = time.time()
    costs = []
    for count in (5000, 50000):
        home = maintenance._default_identity_home(usage._home(tmp_path / str(count), provider))
        root = home.owner_home_dir
        repo = RuntimeRepository(root / "runtime.db")
        with repo.transaction() as db:
            db.execute("INSERT INTO llm_call_records(record_id,call_id,owner_id,status,started_at,created_at) "
                       "WITH RECURSIVE ids(i) AS (VALUES(0) UNION ALL SELECT i+1 FROM ids WHERE i+1<?) "
                       "SELECT 'model-'||i,'call-'||i,?,'completed',?,? FROM ids", (count, home.owner_id, now, now))
            db.execute("UPDATE llm_call_records SET started_at=?,created_at=? WHERE record_id='model-7'",
                       (now - DAY_SECONDS * 178.5,) * 2)
            assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='sqlite_stat1'").fetchone()
            for order in ("owner_id,created_at DESC,record_id DESC", "owner_id DESC,created_at,record_id"):
                plan = [row[3] for row in db.execute("EXPLAIN QUERY PLAN SELECT owner_id,created_at,record_id "
                                                    "FROM llm_call_records ORDER BY " + order + " LIMIT 1")]
                assert any("idx_llm_records_owner_created" in item for item in plan)
                assert not any("TEMP B-TREE" in item for item in plan)
        assert _daily(home, now)
        with _count_owner_fs_calls(root) as quiet:
            idle = _daily(home, now + DAY_SECONDS)
        restarted = subprocess.run([sys.executable, "-c", """
import sys
from agent_py_agent.agent.user_space.owner_maintenance import owner_maintenance_due
print(owner_maintenance_due(sys.argv[1], now=float(sys.argv[2])))
""", str(root), str(now + DAY_SECONDS)], capture_output=True, text=True, check=True)
        with _count_owner_fs_calls(root) as charged:
            changed = _daily(home, now + 2 * DAY_SECONDS)
        with repo._runtime_connection() as db:
            assert not db.execute("SELECT 1 FROM llm_call_records WHERE record_id='model-7'").fetchone()
            assert db.execute("SELECT 1 FROM llm_call_records WHERE record_id='model-8'").fetchone()
        costs.append((len(quiet), len(charged), len(idle), len(changed), restarted.stdout.strip()))
    print("模型记录 静止/到龄/两日片/新进程首日到期", provider, costs, plan)
    assert all(a <= 15 and not c and d and e == "False" for a, _, c, d, e in costs)
    assert costs[1][1] <= costs[0][1] + 20
