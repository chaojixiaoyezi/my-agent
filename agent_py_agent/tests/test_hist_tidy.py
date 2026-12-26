"""两档合成历史下，已完成的后台工作在重启后仍能休息。"""
from __future__ import annotations

import json
import os
import time
from dataclasses import replace

import pytest

from agent_py_agent.agent import owner_wake_discovery as discovery
from agent_py_agent.agent.common.subprocess_admission import SUBPROCESS_LATE_EXIT_POLL_SECONDS
from agent_py_agent.agent.conversation import process_events
from agent_py_agent.tests import test_hist_commands as commands
from agent_py_agent.tests import test_hist_sweep as wakes
from agent_py_agent.tests.support.slice_clock import slice_clock

# 旧版写的原件和新版库里的行要分开核对。
KEPT_VIEW = False


# 函数用途: 用两档完整历史核对密集规划、到时复核、跨进程退出和重启后的去重。
@pytest.mark.parametrize("kind", ["local", "feishu"])
def test_live_command_visits(tmp_path, monkeypatch, kind):
    clock = slice_clock(monkeypatch, process_events)
    costs, metadata, notices = [], [], []
    for count in (200, 2000):
        scheduler, authority, live = commands._history(tmp_path / str(count), kind, count)
        commands._sweep(scheduler, count)
        reads, looked = [], []
        for _ in range(9):
            clock.now += SUBPROCESS_LATE_EXIT_POLL_SECONDS / 10
            opened, checked = commands._measure(monkeypatch, scheduler, count)
            reads.extend(opened)
            looked.extend(checked)
        clock.now += SUBPROCESS_LATE_EXIT_POLL_SECONDS / 5
        due, _ = commands._measure(monkeypatch, scheduler, count)
        assert due == ["bg-live.json"]
        commands._publish(authority.root, dict(live, status="exited", exit_code=0, finished_at=time.time()))
        scheduler._reconcile_process_completions_step(deadline=float("inf"))
        notices.append(len(scheduler.store.wakes.pending()))
        commands._sweep(scheduler, count)
        assert len(scheduler.store.wakes.pending()) == 1
        restarted = commands._scheduler(scheduler.runtime.agent.home_paths)
        commands._sweep(restarted, count)
        assert len(restarted.store.wakes.pending()) == 1
        costs.append(len(reads))
        metadata.append(len(looked))
    print("命令九次提前规划 读记录/lstat/发布后首拍通知", kind, costs, metadata, notices)
    assert costs == [0, 0]
    assert metadata[1] <= metadata[0] + 1 and notices == [1, 1]


# 函数用途: 清空进程内记录以模拟调度器重建，分别核对未结点查和中途退出后的续扫。
@pytest.mark.parametrize("owner", wakes._OWNERS)
def test_wake_restart(tmp_path, monkeypatch, owner):
    from agent_py_agent.agent.common import cache_freshness
    from agent_py_agent.tests._old_release_trees import child, release_1208
    from agent_py_agent.tests.support.slice_clock import module_clock

    module_clock(monkeypatch, cache_freshness, time=lambda: time.time() + 10)
    costs = []
    for count in (200, 2000):
        home = tmp_path / str(count) / "owners" / owner
        scheduler = wakes._history(home, owner, count)
        agent = scheduler.runtime.agent
        agent.config = replace(agent.config, retention_scan_slice_entries=48)
        links = scheduler.store.storage.tasks_dir
        (links / "broken.json").write_text("{", encoding="utf-8")
        with scheduler.store.tasks.transition_guard("legacy"):
            wakes._files(scheduler, "legacy", "active")
        for directory in (links, links.parent.parent.parent):
            os.utime(directory, (1, 1))
        resumed, opened = [], []
        page, record = discovery.directory_page, discovery._unfinished_task_record

        # 函数用途: 核对续片第一张目录页的起始位置。
        def observed(root, parts, cursor, limit, *, require_dir_fd):
            if parts and parts[-1] == "tasks":
                resumed.append(bool(cursor))
            return page(root, parts, cursor, limit, require_dir_fd=require_dir_fd)

        # 函数用途: 对经过主执行权威确认的已结束任务计数。
        def read(home, path, mode, task_id):
            if task_id.startswith("old-"):
                opened.append(task_id)
            return record(home, path, mode, task_id)

        with monkeypatch.context() as patch, wakes._measure(monkeypatch, home) as (partial, _):
            patch.setattr(discovery, "_unfinished_task_record", read)
            for _ in range(2):
                scheduler._reconcile_wake_queue(now=1000)
        assert partial["task_pages"] >= 1
        assert vars(scheduler).get("_wake_reconcile_scan")
        discovery._WAKE_SWEEPS.pop((os.getpid(), home), None)
        scheduler = wakes._scheduler(home, owner)
        with monkeypatch.context() as patch, wakes._measure(monkeypatch, home) as (_remaining, plans):
            patch.setattr(discovery, "directory_page", observed)
            patch.setattr(discovery, "_unfinished_task_record", read)
            wakes._round(scheduler, 1001, False)
        repo = scheduler.runtime.agent.subagents.runtime_db
        assert {w["root_task_id"] for w in repo.list_pending_wakes()} == {"legacy"}
        discovery._WAKE_SWEEPS.pop((os.getpid(), home), None)
        scheduler = wakes._scheduler(home, owner)
        with wakes._measure(monkeypatch, home) as (repeat, _):
            wakes._round(scheduler, 1301, False)
        wakes._files(scheduler, "fresh", "active")
        wakes._other_writer(home, owner)
        with wakes._measure(monkeypatch, home) as (regular, _):
            wakes._round(scheduler, 1601, False)
        assert {w["root_task_id"] for w in repo.list_pending_wakes()} == {"fresh", "legacy"}
        costs.append((partial["task_pages"], len(resumed), repeat["task_pages"],
                      repeat["total"], regular["total"], resumed[0], len(opened)))
        prior_link, prior_state = wakes._files(scheduler, "old-writer", "completed")
        assert child(release_1208(), """
from agent_py_agent.agent.common.json_io import write_private_json_file_atomic_no_newline
for path, state in zip(map(Path, sys.argv[1:]), ("active", "RUNNING")):
    value = json.loads(path.read_text(encoding="utf-8"))
    write_private_json_file_atomic_no_newline(path, dict(value, status=state))
print(json.dumps(True))
""", prior_link, prior_state)
        discovery._WAKE_SWEEPS.pop((os.getpid(), home), None)
        scheduler = wakes._scheduler(home, owner)
        wakes._round(scheduler, 1901, False)
        assert "old-writer" in {w["root_task_id"] for w in repo.list_pending_wakes()}
    print("唤醒查询计划", sorted(plans))
    print("唤醒 首段页/续段页/重启页/重启调用/五分钟调用", owner, costs)
    assert all(row[2] == 0 and row[5:] == (True, 0) for row in costs)
    assert any("idx_task_runs_task" in plan for plan in plans)
    assert any("idx_agent_runs_task_run" in plan for plan in plans)
    assert costs[1][3] <= costs[0][3] + 10 and costs[1][4] <= costs[0][4] + 10


# 函数用途: 生成有正式顺序链的旧日记和本地投影，叠加另一来源的五千至五万行历史。
def _daily_history(home, count):
    from agent_py_agent.agent.local_storage.store import LocalStore
    from agent_py_agent.agent.memory_store.daily import DailyMemoryEvent, merge_daily_events
    from agent_py_agent.agent.memory_store.daily_index import daily_event_record

    root = home / "memory/daily"
    root.mkdir(parents=True)
    store = LocalStore(home / "local_store/local.db")
    events, _ = merge_daily_events([], [
        DailyMemoryEvent(event_type="todo", summary=f"历史事项 {i}", actor="user", request_id=f"prior-{i}",
                         created_at="2026-12-08T00:00:00+00:00", origin="user_explicit")
        for i in range(count)
    ])
    (root / "2026-12-08.jsonl").write_text(
        "".join(json.dumps(event.to_record()) + "\n" for event in events), encoding="utf-8")
    (root / "2026-12-07.jsonl").write_text("{\n", encoding="utf-8")
    os.utime(root, (1, 1))
    with store._connection() as conn:
        conn.execute("INSERT INTO records(id,source_type,source_id,title,content_path,content_hash,created_at,updated_at) "
                     "WITH RECURSIVE history(i) AS (VALUES(1) UNION ALL SELECT i+1 FROM history WHERE i<?) "
                     "SELECT 'other-'||i,'other',i,'旧条目','','',1,1 FROM history", (count * 25,))
        assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name='sqlite_stat1'").fetchone()
        conn.commit()
    store.upsert_records([daily_event_record(store, event) for event in events])
    return store, root, events


# 函数用途: 每片重建整理器，累计读页和实际 SQL 查询计划，检查坏分片、跨进程替换和次日自愈。
@pytest.mark.parametrize("owner", wakes._OWNERS)
def test_daily_index_restart(tmp_path, monkeypatch, owner):
    from types import SimpleNamespace

    from agent_py_agent.agent.common import cache_freshness
    from agent_py_agent.agent.common.cleanup_calendar import DAY_SECONDS
    from agent_py_agent.agent.memory_store import daily_index
    from agent_py_agent.agent.memory_store.daily_index import (
        DAILY_EVENT_SOURCE_TYPE,
        DailyEventIndex,
    )
    from agent_py_agent.tests._old_release_trees import child, release_1208
    from agent_py_agent.tests.support.slice_clock import module_clock

    module_clock(monkeypatch, cache_freshness, time=lambda: time.time() + 10)
    costs = []
    for count in (200, 2000):
        home = tmp_path / str(count) / "owners" / owner
        store, daily, events = _daily_history(home, count)
        pages, plans = [], set()
        read = store.record_page

        # 函数用途: 记录实际读入的投影行数，单独计量 SQL 读取和打开次数。
        def observed(source_type, *, after_source_id="", limit=64, source_ids=None):
            if source_ids is None:
                rows = read(source_type, after_source_id=after_source_id, limit=limit)
            else:
                rows = read(source_type, after_source_id=after_source_id, limit=limit, source_ids=source_ids)
            pages.append(len(rows))
            return rows

        monkeypatch.setattr(store, "record_page", observed)
        with store._connection() as conn:
            plans.update(row[3] for row in conn.execute(
                "EXPLAIN QUERY PLAN SELECT id,source_id,title,metadata_json,content_hash FROM records "
                "WHERE source_type=? AND source_id>? ORDER BY source_id LIMIT ?", (DAILY_EVENT_SOURCE_TYPE, "", 64)))
            plans.update(row[3] for row in conn.execute(
                "EXPLAIN QUERY PLAN SELECT id,source_id,title,metadata_json,content_hash FROM records "
                "WHERE source_type=? AND source_id IN (SELECT value FROM json_each(?)) LIMIT ?",
                (DAILY_EVENT_SOURCE_TYPE, json.dumps(["2026-12-08:" + events[0].event_id]), 512)))
        assert any("idx_records_source " in plan and "source_id>?" in plan for plan in plans)
        assert any("idx_records_source " in plan and "source_id=?" in plan for plan in plans)
        first = DailyEventIndex(store, daily).maintain(max_rows=count // 2, max_shards=1)
        assert first["unreadable"] >= 1 and first["checked"] == count // 2
        for _ in range(8):
            report = DailyEventIndex(store, daily).maintain(max_rows=count // 2, max_shards=1)
            if report["prune_complete"] and not report["checked"] and report["shards"] == 1:
                break
        pages.clear()
        with wakes._measure(monkeypatch, home) as (calls, _):
            idle = DailyEventIndex(store, daily).maintain(max_rows=count + 1)
        costs.append((calls["total"], len(pages), sum(pages)))
        print("日记", owner, count, costs[-1], plans, idle)
        assert not idle["backfill_complete"] and idle["unreadable"] == 1
        (daily / "2026-12-07.jsonl").write_text("", encoding="utf-8")
        assert DailyEventIndex(store, daily).maintain()["backfill_complete"]
        # 旧版只删除投影而不改日记目录，不能沿用原有完成证明。
        with store._connection() as conn:
            target = conn.execute("SELECT id FROM records WHERE source_type=? AND source_id=?",
                                  (DAILY_EVENT_SOURCE_TYPE, "2026-12-08:" + events[0].event_id)).fetchone()[0]
        assert child(release_1208(), """
from agent_py_agent.agent.local_storage.store import LocalStore
print(json.dumps(LocalStore(Path(sys.argv[1])).delete_record(sys.argv[2])))
""", store.db_path, target)
        assert store.count_records(source_type=DAILY_EVENT_SOURCE_TYPE) == count - 1
        for _ in range(8):
            report = DailyEventIndex(store, daily).maintain(max_rows=count + 1)
            if report["prune_complete"] and report["backfill_complete"]:
                break
        assert store.count_records(source_type=DAILY_EVENT_SOURCE_TYPE) == count
        assert report["prune_complete"] and report["backfill_complete"]
        assert child(release_1208(), """
from agent_py_agent.agent.memory_store.daily import DailyMemoryEvent, DailyMemoryStore
event = DailyMemoryStore(Path(sys.argv[1])).append(DailyMemoryEvent(
    event_type="todo", summary="外部事项", actor="user", origin="user_explicit", created_at="2026-12-09T00:00:00+00:00"))
print(json.dumps(event.event_id))
""", daily)
        for _ in range(8):
            changed = DailyEventIndex(store, daily).maintain(max_rows=count + 2)
            if changed["prune_complete"] and changed["backfill_complete"]:
                break
        assert store.count_records(source_type=DAILY_EVENT_SOURCE_TYPE) == count + 1
        assert changed["prune_complete"] and changed["backfill_complete"]
        with monkeypatch.context() as patch:
            tomorrow = SimpleNamespace(time=lambda: time.time() + DAY_SECONDS + 1)
            patch.setattr(daily_index, "time", tomorrow, raising=False)
            healing = DailyEventIndex(store, daily).maintain(max_rows=count + 2)
            assert healing["checked"] == count + 1
        with store._connection() as conn:
            conn.execute("UPDATE metadata SET value='{' WHERE key='daily_index_progress'")
            conn.commit()
        assert DailyEventIndex(store, daily).maintain(max_rows=64)["checked"] == 64
    assert all(n == rows == 0 for _, n, rows in costs)
    assert costs[1][0] <= costs[0][0] + 4


# 函数用途: 只造两档运行历史，不为每个 SQL 行建工作目录。
def _finished_runs(home, owner, count):
    scheduler = wakes._scheduler(home, owner)
    repo = scheduler.runtime.agent.subagents.runtime_db
    with repo.transaction() as conn:
        conn.execute(
            "INSERT INTO tasks(task_id,owner_id,created_at,updated_at) "
            "WITH RECURSIVE ids(i) AS (VALUES(0) UNION ALL SELECT i+1 FROM ids WHERE i+1<?) "
            "SELECT 'old-'||i,?,1,1 FROM ids", (25 * count, owner))
        conn.execute("INSERT INTO task_runs(task_run_id,task_id,status,created_at,updated_at,closed_at) "
                     "SELECT task_id,task_id,'done',1,2,2 FROM tasks")
        conn.execute("INSERT INTO agent_runs(agent_run_id,task_run_id,run_id,role,status,created_at,updated_at) "
                     "SELECT task_id,task_id,task_id,'main','done',1,2 FROM tasks")
        assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name='sqlite_stat1'").fetchone()
    return scheduler.runtime.agent


# 函数用途: 旧版进程不参与本进程的通知，实际打开同一本库挂入未结执行。
def _old_main_run(home, owner):
    from agent_py_agent.tests._old_release_trees import child, release_1208

    assert child(release_1208(), """
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
created = RuntimeRepository(Path(sys.argv[1]) / "runtime.db").record_run_creation(
    owner_id=sys.argv[2], goal="接手", conversation_task_id="new-1208", run_id="old-writer", role="main")
print(json.dumps(bool(created["agent_run_id"])))
""", home, owner)


# 函数用途: 分开记直接使用系统接口的路径检查，防止把连接降为零误报为不再查文件。
def _watch_metadata(patch, root):
    calls, lstat = [], os.lstat

    # 函数用途: 只数属于本批合成用户的路径。
    def observe(path, *, dir_fd=None):
        if os.fsdecode(path).startswith(os.fspath(root)):
            calls.append(path)
        return lstat(path, dir_fd=dir_fd)

    patch.setattr(os, "lstat", observe)
    return calls


# 函数用途: 维护首拍与续拍核对同户已结历史，再从外部挂入未结执行和过期孤儿。
def test_runtime_cleanup(tmp_path, monkeypatch):
    from agent_py_agent.agent.common import cache_freshness
    from agent_py_agent.agent.user_space import owner_maintenance
    from agent_py_agent.tests.support.slice_clock import module_clock

    module_clock(monkeypatch, cache_freshness, time=lambda: time.time() + 10)
    costs = []
    for count in (200, 2000):
        root = tmp_path / str(count) / "owners"
        agents = [_finished_runs(root / owner, owner, count) for owner in wakes._OWNERS]
        with wakes._measure(monkeypatch, root) as (first, _):
            wakes.loops._cleanup_runtime_repositories(agents)
        restarted = [wakes._scheduler(root / owner, owner).runtime.agent for owner in wakes._OWNERS]
        with monkeypatch.context() as patch, wakes._measure(monkeypatch, root) as (again, _):
            metadata = _watch_metadata(patch, root)
            wakes.loops._cleanup_runtime_repositories(restarted)
        costs.append((first["sqlite3.connect"], again["sqlite3.connect"], len(metadata)))
        for item, owner in zip(restarted, wakes._OWNERS, strict=True):
            repo = item.subagents.runtime_db
            with repo.transaction() as conn:
                conn.execute("UPDATE agent_runs SET status='created' WHERE agent_run_id='old-0'")
            wakes.loops._cleanup_runtime_repositories([item])
            assert repo.get_agent_run("old-0")["status"] == "cancelled"
            wakes.loops._cleanup_runtime_repositories([item])
            _old_main_run(root / owner, owner)
            with wakes._measure(monkeypatch, root) as (_, plans):
                wakes.loops._cleanup_runtime_repositories([item])
            assert any("idx_agent_attempts_open_time" in plan for plan in plans)
    print("运行清理 首拍连接/重建后连接/重建后lstat", costs)
    assert all(item[1] == 0 for item in costs)
    assert costs[1][2] <= costs[0][2] + 4
    with repo.transaction() as conn:
        plans = [row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + owner_maintenance.runtime_cleanup_candidates_sql())]
        print("清理查询计划", plans)
        assert any("idx_agent_runs_created_time" in plan for plan in plans)
        assert any("idx_agent_attempts_open_time" in plan for plan in plans)


# 函数用途: 强制第一片只看一户，重建控制器后检查两本库、坏投影、跨进程变动和每日自愈。
@pytest.mark.parametrize("gateway", [True, False])
def test_cold_orphan_checkpoint(tmp_path, monkeypatch, gateway):
    from agent_py_agent.agent.common import cache_freshness
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
    from agent_py_agent.agent.user_space import kept_files
    from agent_py_agent.tests.support.slice_clock import module_clock
    from agent_py_agent.tests.test_gateway_cold_wake_slices import _context

    loops = wakes.loops
    module_clock(monkeypatch, cache_freshness, time=lambda: time.time() + 10)
    original = loops.owner_needs_orphan_probe
    current = [time.time_ns()]
    monkeypatch.setattr(loops, "_calendar_time_ns", lambda: current[0])
    owners = ("local/other", wakes._OWNERS[1])
    costs = []
    for count in (200, 2000):
        root = tmp_path / str(count)
        context = _context(root)
        if gateway:
            context.paths = gateway_paths_from_root(root / "owners/local/main/workspace/runtime/services/gateway")
            context.paths.processing.mkdir(parents=True)
            with kept_files.transaction(context.paths.root, scope="gateway"):
                pass
        for owner in owners:
            _finished_runs(root / "owners" / owner, owner, count)
        seen = []

        # 函数用途: 同一工作量只数真实冷库核验，限制第一拍在第一户让出。
        def probe(home, *, deadline):
            seen.append(home)
            return original(home, deadline=time.monotonic() + 30)

        monkeypatch.setattr(loops, "owner_needs_orphan_probe", probe)

        # 函数用途: 用新控制对象翻完启动发现页，留下本次进入监督的身份。
        def scan(one):
            controller = loops._GatewayOrphanReconciler(context)
            try:
                controller._journal.last_seq()
                if one:
                    controller._watch_limit = 1
                for tick in range(20):
                    controller._scan_owner_page(float(tick))
                    if one or not controller._backfill:
                        return set(controller._watched)
                pytest.fail("孤儿发现没有到达末页")
            finally:
                controller._shutdown_executors()

        assert not scan(True)
        assert len(seen) == 1
        seen.clear()
        assert not scan(False)
        partial = len(seen)
        seen.clear()
        with monkeypatch.context() as patch, wakes._measure(monkeypatch, root / "owners") as (repeat, _):
            metadata = _watch_metadata(patch, root / "owners")
            assert not scan(False)
        costs.append((partial, len(seen), repeat["total"], len(metadata)))
        current[0] += discovery.DAY_SECONDS * 10**9
        seen.clear()
        assert not scan(False)
        assert len(seen) == 2
        remote = root / "owners" / owners[1]
        projection = remote / "agents/sub/state.json"
        projection.parent.mkdir(parents=True)
        projection.write_text('{"status":"DONE"}', encoding="utf-8")
        assert not scan(False)
        projection.write_text("{", encoding="utf-8")
        assert scan(False) == {("feishu", "user", "ou_sweep")}
        projection.write_text('{"status":"DONE"}', encoding="utf-8")
        _old_main_run(root / "owners" / owners[0], owners[0])
        wakes._other_writer(remote / "data", owners[1])
        assert scan(False) == {("local", "user", "other"), ("feishu", "user", "ou_sweep")}
        if gateway:
            kept_files.close_connections(context.paths.root)
    print("孤儿 续段探测/重启探测/审计与Path/系统lstat", gateway, costs)
    assert all(row[:2] == (1, 0) for row in costs)
    assert costs[1][2] <= costs[0][2] + 8
    assert costs[1][3] <= costs[0][3] + 8


# 函数用途: 两个真实通配层分别走个人和飞书目录。旧版写入、事务回滚和坏件原地修复都必须能被接回。
def test_legacy_leaf_scans(tmp_path, monkeypatch):
    from pathlib import Path

    from agent_py_agent.agent.common import cache_freshness
    from agent_py_agent.agent.user_space import kept_files
    from agent_py_agent.agent.user_space.kept_file_families import FAMILIES
    from agent_py_agent.tests._old_release_trees import child, release_1208
    from agent_py_agent.tests.support.slice_clock import module_clock

    module_clock(monkeypatch, cache_freshness, time=lambda: time.time() + 10)
    costs = []
    scandir = os.scandir
    for count in (200, 2000):
        base = tmp_path / str(count) / "owners"
        places, folders, parents = [], set(), set()
        for owner, name in zip(wakes._OWNERS, ("user_runtime_fact_task", "user_ws_conv_channel_bindings"), strict=True):
            family, root = FAMILIES[name], base / owner
            parents.add(root.joinpath(*family.relative_dir[:family.relative_dir.index("*")]))
            for index in range(count):
                directory = root.joinpath(*(f"w-{index}" if part == "*" else part for part in family.relative_dir))
                directory.mkdir(parents=True)
                (directory / "retired.tmp").touch()
                folders.add(directory)
            places.append((root, family, directory / family.filename_suffix))
        seen, metadata = [], []
        lstat = Path.lstat

        # 函数用途: 防链接的叶目录核验仍按目录数增长，和进入目录的调用分开记录。
        def look(path):
            if path in folders:
                metadata.append(path)
            return lstat(path)

        # 函数用途: 区分一次上层枚举和逐个进入旧目录。
        def observe(path):
            if not isinstance(path, int):
                seen.append(Path(path))
            return scandir(path)

        # 函数用途: 新进程没有本进程启用记录，从本人的库重新接手该类。
        def reopen():
            for root, family, _ in places:
                kept_files.close_connections(root)
                assert kept_files._ensure_family_active(root, family)

        with kept_files.writable_process_scope(), monkeypatch.context() as patch:
            try:
                reopen()
                reopen()
                patch.setattr(os, "scandir", observe)
                patch.setattr(Path, "lstat", look)
                reopen()
                idle = sum(path in folders for path in seen)
                parent_calls = sum(path in parents for path in seen)
                print("旧件 叶目录元数据", count, len(metadata))
                assert len(metadata) == len(folders)
                changed = [path for _, _, path in places]
                receipt = child(release_1208(), """
from agent_py_agent.agent.common.json_io import write_private_json_file_atomic_no_newline
for i, value in enumerate(sys.argv[1:]):
    write_private_json_file_atomic_no_newline(Path(value), {"source": 1208, "owner": i})
print(json.dumps([Path(value).read_text() for value in sys.argv[1:]]))
""", *changed)
                seen.clear()
                for i, (root, family, path) in enumerate(places):
                    kept_files.close_connections(root)
                    with pytest.raises(RuntimeError, match="撤回"):
                        with kept_files.transaction(root, scope="user"):
                            assert kept_files.read(path) == receipt[i].encode()
                            raise RuntimeError("撤回")
                    assert path.is_file()
                reopen()
                for i, path in enumerate(changed):
                    assert not path.exists() and kept_files.read(path) == receipt[i].encode()
                costs.append((parent_calls, idle, len(set(seen) & folders - {path.parent for path in changed})))
                root, family, path = places[0]
                broken = path.parent.parent / "w-0" / family.filename_suffix
                broken.write_bytes(b"\xff")
                os.utime(broken, (1, 1))
                (broken.parent.parent / "foreign").symlink_to(changed[1].parent, target_is_directory=True)
                read = kept_files.OlderFiles.read

                # 函数用途: 只把这一份旧件标为不可读，验证不能把一次拒读记成目录中没有文件。
                def denied(older, path):
                    if path == broken:
                        raise PermissionError(str(path))
                    return read(older, path)

                with monkeypatch.context() as blocked:
                    blocked.setattr(kept_files.OlderFiles, "read", denied)
                    reopen()
                assert broken.exists()
                broken.write_bytes(b'{"fixed": true}')
                reopen()
                assert kept_files.read(broken) == b'{"fixed": true}' and not broken.exists()
            finally:
                for root, _, _ in places:
                    kept_files.close_connections(root)
    print("旧件 上层枚举/重启逐目录枚举/变更时重列无关目录", costs)
    assert costs == [(2, 0, 0), (2, 0, 0)]
    # 破坏一个人的派生记录，不能阻止另一人沿用原证明。
    root = places[0][0]
    with kept_files.writable_process_scope(), monkeypatch.context() as patch:
        try:
            # 上次导入的旧件在提交后才移走。让另一人的下笔真实写入顺带证明该目录已空。
            other, _, target = places[1]
            with kept_files.transaction(other, scope="user"):
                kept_files.write(target, b'{"updated": true}')
            kept_files.close_connections(other)
            with kept_files.transaction(root, scope="user") as conn:
                assert conn.execute("SELECT count(*) FROM kept_legacy_empty").fetchone()[0] == 1
                conn.execute("UPDATE kept_legacy_empty SET digest=X'00',entries=X'FF'")
            seen.clear()
            patch.setattr(os, "scandir", observe)
            reopen()
            assert broken.parent in seen and not any(p in folders and p.is_relative_to(places[1][0]) for p in seen)
        finally:
            for root, _, _ in places:
                kept_files.close_connections(root)
