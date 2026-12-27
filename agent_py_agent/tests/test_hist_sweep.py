"""五分钟唤醒对账只随未结任务增长，启动和每日自愈不催规划线程。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import date
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest

from agent_py_agent.agent import owner_wake_discovery as discovery
from agent_py_agent.agent.common.home_paths import owner_run_storage_key
from agent_py_agent.agent.conversation import runtime
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.runtime_db.schema import RuntimeWriteFence
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.cli import gateway_loops as loops
from agent_py_agent.cli.gateway_lane_retry import BackgroundLaneRetry

_OWNERS = ("local/main", "providers/feishu/users/ou_sweep")
_COUNTS = (200, 2000)
_ACTIVE = []


# 函数用途: 记录真实打开、列目录和 SQLite 连接，含相对目录句柄打开的账本。
def _audit(event, args):
    if not _ACTIVE or event not in ("open", "os.listdir", "os.scandir", "sqlite3.connect"):
        return
    home, calls = _ACTIVE[-1]
    if isinstance(args[0], int):
        return
    name = os.fsdecode(args[0])
    if not os.path.isabs(name) or name.startswith(home):
        calls[event] += 1
        if os.path.basename(name) == "state.json":
            calls["ledger"] += 1


sys.addaudithook(_audit)


# 函数用途: 补计 CPython 不上报的 Path.stat、Path.lstat 和原生目录页，收集实际查询的执行计划。
@contextmanager
def _measure(monkeypatch, home):
    calls, plans = Counter(), set()
    original, page, execute = Path.stat, discovery.directory_page, RuntimeWriteFence.execute
    original_lstat = Path.lstat

    # 函数用途: 只计这一户的元数据调用。
    def stat(path, *, follow_symlinks=True):
        if path.is_relative_to(home):
            calls["stat"] += 1
        return original(path, follow_symlinks=follow_symlinks)

    # 函数用途: Python 3.14 直接调用 os.lstat，不经过 Path.stat。
    def lstat(path):
        if path.is_relative_to(home):
            calls["lstat"] += 1
        return original_lstat(path)

    # 函数用途: 区分工作区枚举与任务历史枚举。
    def read_page(root, parts, cursor, limit, *, require_dir_fd):
        folder = Path(root).joinpath(*parts)
        calls["page"] += 1
        if folder.is_relative_to(home / "runs") or folder.is_relative_to(home / "tasks"):
            calls["run_pages"] += 1
        if folder.name == "tasks":
            calls["task_pages"] += 1
        return page(root, parts, cursor, limit, require_dir_fd=require_dir_fd)

    # 函数用途: 用实际绑定参数查询优化器，不靠耗时判断有没有遍历历史。
    def explained(connection, sql, parameters=()):
        if sql.lstrip().startswith("SELECT") and any(
            table in sql for table in ("agent_runs", "wake_queue", "task_runs")
        ):
            plans.update(row[3] for row in execute(connection, "EXPLAIN QUERY PLAN " + sql, parameters))
        return execute(connection, sql, parameters)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "stat", stat)
        patch.setattr(Path, "lstat", lstat)
        patch.setattr(discovery, "directory_page", read_page)
        patch.setattr(RuntimeWriteFence, "execute", explained)
        _ACTIVE.append((str(home), calls))
        try:
            yield calls, plans
        finally:
            _ACTIVE.pop()
    calls["total"] = sum(calls[key] for key in (
        "open", "sqlite3.connect", "os.scandir", "os.listdir", "stat", "lstat", "page",
    ))


# 函数用途: 按写入器的本地日期和目录键放入同户关联和运行状态。
def _files(scheduler, task_id, status, *, address=True):
    agent = scheduler.runtime.agent
    home = agent.home_paths.owner_home_dir
    relative = Path("runs", date.today().isoformat(), owner_run_storage_key(task_id))
    work = home / relative / "work"
    work.mkdir(parents=True, exist_ok=True)
    active = status == "active"
    body = {"task_id": task_id, "thread_id": "thread", "status": status}
    if address:
        body["task_path"] = str(relative)
    path = agent.conversation_store.storage.task_path(task_id)
    path.write_text(json.dumps(body), encoding="utf-8")
    state = work / "state.json"
    state.write_text(json.dumps({"task_id": task_id, "status": "RUNNING" if active else "DONE"}), encoding="utf-8")
    return path, state


# 函数用途: 重建调度器和数据库入口，继续用同户已落盘的事实。
def _scheduler(home, owner):
    store = ConversationStore(home / "workspace/runtime/workspaces/main/conversations", initialize=False)
    store.storage.tasks_dir.mkdir(parents=True, exist_ok=True)
    agent = SimpleNamespace(
        home_paths=SimpleNamespace(owner_home_dir=home, owner_id=owner),
        subagents=SimpleNamespace(runtime_db=RuntimeRepository(home / "runtime.db")),
        conversation_store=store,
        config=AgentConfig(retention_scan_slice_entries=128, retention_scan_slice_ms=1000,
                           background_idle_owner_max_backoff_seconds=10),
    )
    scheduler = runtime.BackgroundMainAgentScheduler({"runtime": SimpleNamespace(agent=agent), "store": store})
    scheduler._task_has_active_goal = lambda task_id: True
    return scheduler


# 函数用途: 两档散件历史同时配 5000 和 50000 条已关主执行，库中不生成统计信息。
def _history(home, owner, count):
    scheduler = _scheduler(home, owner)
    for index in range(count):
        _files(scheduler, f"old-{index}", "completed")
    repo = scheduler.runtime.agent.subagents.runtime_db
    with repo.transaction() as conn:
        conn.execute(
            "INSERT INTO tasks(task_id, owner_id, created_at, updated_at) "
            "WITH RECURSIVE ids(i) AS (VALUES(0) UNION ALL SELECT i+1 FROM ids WHERE i+1<?) "
            "SELECT 'old-'||i, ?, 1, 1 FROM ids", (25 * count, owner),
        )
        conn.execute("INSERT INTO task_runs(task_run_id,task_id,status,created_at,updated_at,closed_at) "
                     "SELECT task_id,task_id,'done',1,2,2 FROM tasks")
        conn.execute("INSERT INTO agent_runs(agent_run_id,task_run_id,run_id,role,status,created_at,updated_at) "
                     "SELECT task_id,task_id,task_id,'main','done',1,2 FROM tasks")
        assert conn.execute("SELECT count(*) FROM agent_runs").fetchone()[0] == 25 * count
        assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name='sqlite_stat1'").fetchone()
    return scheduler


# 函数用途: 沿真实调度口走到本轮结束，不用休眠等待切片。
def _round(scheduler, now, gateway):
    for _ in range(1024):
        if gateway:
            scheduler._advance_wake_reconcile(now=now, deadline=float("inf"))
            job = vars(scheduler).get("_wake_reconcile_job")
            if job is None:
                return
            job.future.result(timeout=20)
        else:
            scheduler._reconcile_wake_queue(now=now)
            if not vars(scheduler).get("_wake_reconcile_scan"):
                return
    pytest.fail("本轮对账未结束")


# 函数用途: 模拟另一个进程登记没有字条的主任务，关联未带路径。
def _other_writer(home, owner):
    subprocess.run(
        [sys.executable, "-c",
         "import sys\n"
         "from agent_py_agent.agent.runtime_db.repository import RuntimeRepository\n"
         "RuntimeRepository(sys.argv[1]).record_run_creation(owner_id=sys.argv[2], goal='检查', "
         "conversation_task_id='fresh', run_id='different', role='main')",
         str(home / "runtime.db"), owner], check=True, timeout=20,
    )


# 函数用途: 实跑五分钟的两个入口，核对外部新写、终态清理、缺失保护和孤儿补关。
@pytest.mark.parametrize("owner", _OWNERS)
@pytest.mark.parametrize("gateway", (False, True), ids=("direct", "gateway"))
def test_five_minutes_follow_only_open_work(tmp_path, monkeypatch, owner, gateway):
    costs, plans = [], []
    for count in _COUNTS:
        home = tmp_path / str(count) / "owners" / owner
        scheduler = _history(home, owner, count)
        repo = scheduler.runtime.agent.subagents.runtime_db
        _round(scheduler, 1000, gateway)
        _files(scheduler, "fresh", "active", address=False)
        _other_writer(home, owner)
        _files(scheduler, "sleep", "active")
        for task_id in ("old-1", "missing", "sleep"):
            repo.upsert_wake(root_task_id=task_id, root_thread_id="thread", next_due_at=5000)
        run = repo.record_run_creation(owner_id=owner, goal="检查", conversation_task_id="closed",
                                       run_id="closed", role="main")
        repo.settle_agent_run(agent_run_id=run["agent_run_id"], status="done", attempt_id=run["attempt_id"])
        with _measure(monkeypatch, home) as (calls, explained):
            _round(scheduler, 1300, gateway)
        plans.append(explained)
        costs.append(calls)
        notes = {row["root_task_id"]: row for row in repo.list_pending_wakes()}
        assert notes.keys() == {"missing", "fresh", "sleep"}
        assert notes["fresh"]["kind"] == "goal_tick" and notes["sleep"]["next_due_at"] == 5000
        assert repo.get_task_run(run["task_run_id"])["closed_at"] > 0
    print("五分钟", owner, gateway, costs, sorted(plans[-1]))
    assert costs[1]["total"] <= costs[0]["total"] + 12
    assert max(cost["total"] for cost in costs) < 800
    assert all(not cost["task_pages"] and not cost["run_pages"] for cost in costs)
    assert all(cost["ledger"] == 2 for cost in costs)
    for plan in plans:
        assert any("idx_agent_runs_current_run" in row for row in plan)
        assert any("idx_task_runs_open_page" in row for row in plan)
        assert any("idx_wake_queue_due" in row for row in plan)
        assert not any(row.startswith(("SCAN agent_runs", "SCAN task_runs", "SCAN wake_queue"))
                       and "INDEX" not in row for row in plan)


# 函数用途: 同时到期的末页、同名执行的末页都要处理，损坏或越界的关联只保护它自己的字条。
@pytest.mark.parametrize("owner", _OWNERS)
def test_independent_notes_across_equal_due_pages(tmp_path, monkeypatch, owner):
    costs = []
    for count in _COUNTS:
        home = tmp_path / str(count) / "owners" / owner
        scheduler = _history(home, owner, count)
        repo = scheduler.runtime.agent.subagents.runtime_db
        _round(scheduler, 1000, True)
        scheduler = _scheduler(home, owner)
        links = scheduler.store.storage.tasks_dir
        (links / "broken.json").write_text("{", encoding="utf-8")
        other = home.parent / "other.json"
        other.write_text('{"task_id":"alias","status":"completed","thread_id":"thread"}', encoding="utf-8")
        (links / "alias.json").symlink_to(other)
        (links / "foreign.json").write_text(json.dumps({
            "task_id": "foreign", "owner_id": "another-owner", "status": "completed", "thread_id": "thread",
        }), encoding="utf-8")
        _files(scheduler, "open-129", "active")
        with repo.transaction() as conn:
            conn.executemany(
                "INSERT INTO tasks(task_id,owner_id,created_at,updated_at) VALUES(?,?,1,1)",
                [(f"open-{index:03d}", owner) for index in range(130)],
            )
            conn.execute("INSERT INTO task_runs(task_run_id,task_id,status,created_at,updated_at) "
                         "SELECT task_id,task_id,'running',1,1 FROM tasks WHERE task_id LIKE 'open-%'")
            conn.execute("INSERT INTO agent_runs(agent_run_id,task_run_id,run_id,role,status,created_at,updated_at) "
                         "SELECT task_id,task_id,'','main','running',1,1 FROM tasks WHERE task_id LIKE 'open-%'")
            tasks = ["broken", "alias", "foreign", "old-1", *(f"absent-{i}" for i in range(1001)), "old-2"]
            conn.executemany(
                "INSERT INTO wake_queue(wake_id,root_task_id,next_due_at,created_at,updated_at) VALUES(?,?,5000,1,1)",
                [(task_id, task_id) for task_id in tasks],
            )
        with _measure(monkeypatch, home) as (calls, plans):
            _round(scheduler, 1300, True)
        costs.append(calls)
        notes = {row["root_task_id"] for row in repo.list_pending_wakes(limit=2000)}
        assert notes == (set(tasks) - {"old-1", "old-2"}) | {"open-129"}
        assert not calls["task_pages"] and not calls["run_pages"] and calls["ledger"] == 1
        assert any("idx_wake_queue_due" in row and "rowid>?" in row for row in plans)
        # 3.55 的说明文字不再写出 rowid，续读仍从同一索引的上一页末尾开始。
        assert any("idx_agent_runs_current_run" in row and ">(" in row for row in plans)
    print("同刻跨页", owner, costs, sorted(plans))
    assert costs[1]["total"] <= costs[0]["total"] + 12


# 函数用途: 重启和次日均能自愈无库旧任务，坏记录和并发写入不反复触发历史扫描。
@pytest.mark.parametrize("owner", _OWNERS)
def test_daily_repair_finishes_on_busy_home(tmp_path, monkeypatch, owner):
    costs = []
    for count in _COUNTS:
        home = tmp_path / str(count) / "owners" / owner
        old = _history(home, owner, count)
        _files(old, "legacy", "active")
        links = old.store.storage.tasks_dir
        (links / "broken.json").write_text("{", encoding="utf-8")
        scheduler = _scheduler(home, owner)
        repo = scheduler.runtime.agent.subagents.runtime_db
        with _measure(monkeypatch, home) as (start, _), monkeypatch.context() as patch:
            page = discovery.directory_page
            changed = []

            # 函数用途: 保证目录变动发生在第一页之后、末页之前。
            def during_scan(root, parts, cursor, limit, *, require_dir_fd):
                result = page(root, parts, cursor, limit, require_dir_fd=require_dir_fd)
                if not changed and Path(root).joinpath(*parts) == links and not result[2]:
                    (links / "changed.json").write_text('{"task_id":"changed","status":"completed"}', encoding="utf-8")
                    changed.append(True)
                return result

            patch.setattr(discovery, "directory_page", during_scan)
            _round(scheduler, 1000, True)
        assert changed
        assert {row["root_task_id"] for row in repo.list_pending_wakes()} == {"legacy"}
        _files(scheduler, "tomorrow", "active")
        assert not scheduler.gateway_ready_planning_incomplete()
        [wake] = repo.list_pending_wakes()
        [claimed] = repo.pop_due_wakes(now=wake["next_due_at"])
        assert repo.settle_runtime_wake(claimed)
        assert not repo.list_pending_wakes()
        rebuilt = _scheduler(home, owner)
        with _measure(monkeypatch, home) as (normal, _):
            _round(rebuilt, wake["next_due_at"] + 1, True)
        assert {row["root_task_id"] for row in repo.list_pending_wakes()} == {"legacy"}
        with _measure(monkeypatch, home) as (daily, _):
            _round(rebuilt, 88000, True)
        assert {row["root_task_id"] for row in repo.list_pending_wakes()} == {"legacy", "tomorrow"}
        costs.append((start, normal, daily))
    print("自愈", owner, costs)
    for start, normal, daily in costs:
        assert start["ledger"] == 1 and daily["ledger"] == 2
        assert not start["run_pages"] and not normal["task_pages"] and not daily["run_pages"]
    assert costs[1][1]["total"] <= costs[0][1]["total"] + 12


# 函数用途: 同户旧任务由新进程重新接管。仅补关页里出现的软链接和异户记录也不能作为终态证明。
@pytest.mark.parametrize("owner", _OWNERS)
def test_restart_repairs_cancelled_without_trusting_other_owners(tmp_path, monkeypatch, owner):
    costs = []
    for count in _COUNTS:
        home = tmp_path / str(count) / "owners" / owner
        scheduler = _history(home, owner, count)
        repo = scheduler.runtime.agent.subagents.runtime_db
        _round(scheduler, 1000, True)
        links = scheduler.store.storage.tasks_dir
        outside = home.parent / "other.json"
        outside.write_text('{"task_id":"alias","status":"completed","thread_id":"thread"}', encoding="utf-8")
        (links / "alias.json").symlink_to(outside)
        (links / "foreign.json").write_text(json.dumps({
            "task_id": "foreign", "owner_id": "another-owner", "status": "completed", "thread_id": "thread",
        }), encoding="utf-8")
        _files(scheduler, "legacy", "active")
        link, state = _files(scheduler, "cancelled", "active", address=False)
        state.with_name("run_workspace.json").write_text(json.dumps({
            "task_id": "cancelled", "run_id": "cancelled", "request_id": "cancelled",
        }), encoding="utf-8")
        runs = {}
        for task_id in ("cancelled", "alias", "foreign"):
            run = repo.record_run_creation(owner_id=owner, goal="检查", conversation_task_id=task_id,
                                           run_id=task_id, role="main")
            repo.settle_agent_run(agent_run_id=run["agent_run_id"], attempt_id=run["attempt_id"],
                                  status="cancelled" if task_id == "cancelled" else "done")
            runs[task_id] = run["task_run_id"]
        with _measure(monkeypatch, home) as (calls, _):
            _round(scheduler, 1300, True)
        costs.append(calls)
        assert all(repo.get_task_run(run_id)["closed_at"] == 0 for run_id in runs.values())
        assert not repo.list_pending_wakes()
        subprocess.run(
            [sys.executable, "-c",
             "import sys, pathlib\n"
             "from agent_py_agent.tests.test_hist_sweep import _round, _scheduler\n"
             "_round(_scheduler(pathlib.Path(sys.argv[1]), sys.argv[2]), 1301, False)",
             str(home), owner], check=True, timeout=30,
        )
        assert json.loads(link.read_text())["status"] == "cancelled"
        assert json.loads(state.read_text())["status"] == "CANCELLED"
        assert repo.get_task_run(runs["cancelled"])["closed_at"] > 0
        assert all(repo.get_task_run(runs[key])["closed_at"] == 0 for key in ("alias", "foreign"))
        assert [row["root_task_id"] for row in repo.list_pending_wakes()] == ["legacy"]
        # 把已有大库交给另一户的调度器，连第一页字条都不能读。
        foreign_reads = []
        read = repo.pending_wakes_reconcile_page

        # 函数用途: 记录误接的仓库是否收到任何字条查询。
        def count_reads(after, limit):
            foreign_reads.append(after)
            return read(after, limit)

        with monkeypatch.context() as patch:
            patch.setattr(scheduler.runtime.agent.home_paths, "owner_home_dir", home.parent / "another")
            patch.setattr(repo, "pending_wakes_reconcile_page", count_reads)
            _round(scheduler, 1600, False)
        assert not foreign_reads
    print("补关", owner, costs)
    assert costs[1]["total"] <= costs[0]["total"] + 12
    assert all(not cost["task_pages"] and not cost["run_pages"] for cost in costs)


# 函数用途: 在相同的模拟时钟上比较真实规划器看望空闲户和后台读盘户的次数。
def _visits(scheduler, clock, *, discovery_running):
    supervisor = object.__new__(loops._BackgroundMainSupervisor)
    supervisor._base_agent = scheduler.runtime.agent
    supervisor._lane_retry = BackgroundLaneRetry()
    supervisor._owner_planner_signature = lambda target: loops._PlannerSignature((), 0.0)
    key = scheduler.runtime.agent.home_paths.owner_id
    supervisor._leftovers_checked = {key: scheduler}
    visits = []

    # 函数用途: 只保留本次验证的规划步骤，排除其它维护任务的到期时刻。
    def prepare(*, now, include_orphan_supervision, deadline):
        visits.append(now)
        if discovery_running:
            scheduler._advance_wake_reconcile(now=now, deadline=deadline)

    # 函数用途: 让规划器面对相同的空车道。
    def ready(*, now, limit, deadline, active_threads=()):
        return ()

    scheduler.prepare_tick = prepare
    scheduler.ready_thread_ids = ready
    try:
        for tick in range(400):
            clock[0] = 1000 + tick / 20
            supervisor._plan_owner_threads(
                key, scheduler, 1, active_threads=set(), active_agents=set(), planned_at=clock[0],
                planned_mono=clock[0], deadline=clock[0] + 1,
            )
        return visits
    finally:
        supervisor._retain_owner_planner_scopes(set())


# 函数用途: 阻塞首片后核对空闲退避、片间让行、无人规划时走到末页及下一拍落字条。
@pytest.mark.parametrize("owner", _OWNERS)
def test_reading_does_not_keep_planner_awake(tmp_path, monkeypatch, owner):
    costs = []
    completed = []
    clock = [1000.0]
    monkeypatch.setattr(loops, "time", SimpleNamespace(monotonic=lambda: clock[0], time=lambda: clock[0]))
    monkeypatch.setattr(loops, "owner_wake_schedule", lambda home, owner_id, root, planner_deadline: (True, False, None))
    for count in _COUNTS:
        home = tmp_path / str(count) / "owners" / owner
        scheduler = _history(home, owner, count)
        _files(scheduler, "legacy", "active")
        repo = scheduler.runtime.agent.subagents.runtime_db
        idle = _visits(scheduler, clock, discovery_running=False)
        assert idle == [1000, 1001, 1005, 1015]
        entered, release = Event(), Event()
        steps = []
        scan = runtime._scan_wake_reconcile

        # 函数用途: 在维护线程内暂停首片，记录各片与队列中另一件工作的顺序。
        def blocked(context, cursor):
            steps.append("scan")
            if cursor is None:
                entered.set()
                assert release.wait(20)
            return scan(context, cursor)

        with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=1) as pool:
            patch.setattr(runtime, "_wake_reconcile_discovery_executor", lambda: pool)
            patch.setattr(runtime, "_scan_wake_reconcile", blocked)
            scheduler._advance_wake_reconcile(now=1000, deadline=float("inf"))
            future = scheduler._wake_reconcile_job.future
            try:
                assert entered.wait(10)
                other = pool.submit(steps.append, "other")
                with _measure(monkeypatch, home) as (calls, _):
                    reading = _visits(scheduler, clock, discovery_running=True)
                costs.append((len(reading), calls["total"]))
            finally:
                release.set()
            receipt = future.result(timeout=20)
            other.result(timeout=5)
            completed.append(receipt.cursor is None)
            if completed[-1]:
                assert steps[:3] == ["scan", "other", "scan"]
                assert scheduler.gateway_ready_planning_incomplete()
                assert not repo.list_pending_wakes()
                scheduler._advance_wake_reconcile(now=1020, deadline=float("inf"))
                assert {row["root_task_id"] for row in repo.list_pending_wakes()} == {"legacy"}
                assert not scheduler.gateway_ready_planning_incomplete()
        assert not scheduler.__dict__.get("_wake_reconcile_retry")
    print("规划", owner, costs)
    assert [visits for visits, _ in costs] == [len(idle), len(idle)]
    assert costs[1][1] <= costs[0][1] + 4
    assert all(completed)
