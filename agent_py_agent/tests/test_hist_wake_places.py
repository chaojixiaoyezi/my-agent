"""核对每日唤醒发现的目录续点，保留本轮已核清的任务。"""
from __future__ import annotations

import hashlib
import json
import os
import time

import pytest

from agent_py_agent.agent import owner_wake_discovery as discovery
from agent_py_agent.agent.common import cache_freshness
from agent_py_agent.tests import test_hist_sweep as wakes
from agent_py_agent.tests import test_hist_tidy as tidy
from agent_py_agent.tests._old_release_trees import child, release_1208
from agent_py_agent.tests.support.slice_clock import module_clock

# 直接使用磁盘上的关联文件和运行库。
KEPT_VIEW = False


# 函数用途: 在 5000 或 50000 棵已结树外放置对应的两档关联历史，目录先移出粗时间窗口。
def _history(tmp_path, owner, count):
    home = tmp_path / str(count) / "owners" / owner
    agent = tidy._finished_runs(home, owner, count)
    links = agent.conversation_store.storage.tasks_dir
    for i in range(count):
        task_id = f"old-{i}"
        (links / f"{task_id}.json").write_text(json.dumps({"task_id": task_id, "status": "completed"}))
    return home, wakes._scheduler(home, owner), agent.subagents.runtime_db


# 函数用途: 从实际持久化的目录位置读取任务号，检查续点和正文同时提交。
def _place(repo, folder):
    key = "wake.reconcile.links." + hashlib.sha256(os.fsencode(folder.absolute())).hexdigest()
    with repo._runtime_connection() as conn:
        row = conn.execute("SELECT value FROM metadata WHERE key=?", (key,)).fetchone()
    body, checksum = json.loads(row[0])
    assert hashlib.sha256(body.encode()).hexdigest() == checksum
    return json.loads(body)


# 函数用途: 移除进程内提示并重建调度器，保留磁盘上同一户的进度。
def _restart(home, owner):
    discovery._WAKE_SWEEPS.pop((os.getpid(), home), None)
    return wakes._scheduler(home, owner)


# 函数用途: 旧版只恢复账本不碰关联，普通轮和重启都要找回，已核清的旧任务不用重读。
@pytest.mark.parametrize("owner", wakes._OWNERS)
@pytest.mark.parametrize("restart", [False, True], ids=["regular", "restart"])
def test_unreadable_active_state(tmp_path, monkeypatch, owner, restart):
    module_clock(monkeypatch, cache_freshness, time=lambda: time.time() + 10)
    costs, results = [], []
    for count in wakes._COUNTS:
        home, scheduler, repo = _history(tmp_path, owner, count)
        links = scheduler.store.storage.tasks_dir
        states = {key: wakes._files(scheduler, key, "active")[1] for key in ("missing", "denied", "broken")}
        states["missing"].unlink()
        states["broken"].write_text("{")
        _, done = wakes._files(scheduler, "settled", "active")
        done.write_text('{"task_id":"settled","status":"DONE"}')
        (links / "damaged.json").write_text("{")
        read = discovery._unfinished_task_record

        # 函数用途: 关联有效，只有读取运行账本时发生一次权限错误。
        def unavailable(root, path, mode, task_id):
            if path == states["denied"]:
                raise PermissionError(path)
            return read(root, path, mode, task_id)

        with monkeypatch.context() as patch:
            patch.setattr(discovery, "_unfinished_task_record", unavailable)
            wakes._round(scheduler, 1000, restart)
        assert not repo.list_pending_wakes()
        place = _place(repo, links)
        generation = discovery._unfinished_task_dir_fp(links)
        assert child(release_1208(), """
from agent_py_agent.agent.common.json_io import write_private_json_file_atomic_no_newline
for key, path in json.loads(sys.argv[1]).items():
    write_private_json_file_atomic_no_newline(Path(path), {"task_id": key, "status": "RUNNING"})
print(json.dumps(True))
""", json.dumps({key: str(path) for key, path in states.items()}))
        assert discovery._unfinished_task_dir_fp(links) == generation
        if restart:
            scheduler = _restart(home, owner)
        with wakes._measure(monkeypatch, home) as (calls, _):
            wakes._round(scheduler, 1300, restart)
        ids = sorted(w["root_task_id"] for w in repo.list_pending_wakes())
        results.append((place["active"], ids, calls["ledger"], calls["task_pages"]))
        costs.append(calls["total"])
    print("账本恢复 保存/找回/账本/目录页", owner, restart, results, costs)
    assert results == [(sorted(states), sorted(states), len(states), 0)] * 2
    assert costs[1] <= costs[0] + 12


# 函数用途: 第一页已核实一个任务后，在指定的续点或批查处制造一次真实 SQLite 锁竞争。
@pytest.mark.parametrize("owner", wakes._OWNERS)
@pytest.mark.parametrize("stage", ["load", "inspect", "save", "legacy_load", "legacy_save"])
def test_busy_page(tmp_path, monkeypatch, owner, stage):
    import sqlite3
    from contextlib import closing
    from pathlib import Path

    from agent_py_agent.agent.conversation.store import ConversationStore
    from agent_py_agent.agent.runtime_db.schema import RuntimeWriteFence

    module_clock(monkeypatch, cache_freshness, time=lambda: time.time() + 10)
    costs, results = [], []
    for count in wakes._COUNTS:
        home, scheduler, repo = _history(tmp_path, owner, count)
        agent = scheduler.runtime.agent
        links = agent.conversation_store.storage.tasks_dir
        good, _ = wakes._files(scheduler, "good", "active")
        repo.record_run_creation(owner_id=owner, goal="继续", conversation_task_id="good", run_id="good", role="main")
        retired, _ = wakes._files(scheduler, "retired", "completed")
        original = dict(repo.upsert_wake(root_task_id="retired", root_thread_id="thread", next_due_at=5000))
        if stage == "load":
            # 配置目录在默认目录之后，先前目录的正向证据须能单独交付。
            configured = ConversationStore(home / "configured/conversations", initialize=False)
            configured.storage.tasks_dir.mkdir(parents=True)
            for path in (good, retired):
                (configured.storage.tasks_dir / path.name).write_bytes(path.read_bytes())
            agent.conversation_store = configured
        if stage.startswith("legacy"):
            _, state = wakes._files(scheduler, "named", "active", address=False)
            location = home / "tasks/2026-12-08/old-name/work/state.json"
            location.parent.mkdir(parents=True)
            state.rename(location)
        execute, page = RuntimeWriteFence.execute, discovery.directory_page
        queries, failures, pages, receipts = [], [], [], []
        accept = scheduler._wake_reconcile_result

        # 函数用途: 记录完整回执和下一拍实际接手的目录页。
        def receive(work, receipt, now):
            receipts.append((receipt.stop_reason, receipt.complete, sorted(receipt.task_ids)))
            return accept(work, receipt, now)

        # 函数用途: 保留每次翻页前的原始位置，检查下拍没有跨过忙页。
        def observe(root, parts, cursor, limit, *, require_dir_fd):
            if Path(root).joinpath(*parts) == links:
                pages.append(dict(cursor))
            return page(root, parts, cursor, limit, require_dir_fd=require_dir_fd)

        # 函数用途: 写路径让原语句与写者竞争，读路径在同一查询位置抛出真实的忙异常。
        def contend(conn, sql, parameters=()):
            key = parameters[1] if sql.startswith("UPDATE metadata SET value=? WHERE key=?") else (
                parameters[0] if parameters else None
            )
            if sql.startswith("SELECT j.value FROM json_each"):
                operation = "inspect"
            elif isinstance(key, str) and key.startswith("wake.reconcile."):
                operation = ("legacy_" if key == "wake.reconcile.legacy" else "") + (
                    "load" if sql.startswith("SELECT") else "save"
                )
            else:
                return execute(conn, sql, parameters)
            if operation == stage:
                queries.append(key)
                if len(queries) == (1 if stage.startswith("legacy") else 2):
                    with closing(sqlite3.connect(repo.db_path, timeout=0)) as writer:
                        writer.execute("BEGIN IMMEDIATE")
                        try:
                            if stage.endswith("save"):
                                return execute(conn, sql, parameters)
                            with closing(sqlite3.connect(repo.db_path, timeout=0)) as contender:
                                contender.execute("BEGIN IMMEDIATE")
                        except sqlite3.OperationalError as exc:
                            failures.append(exc.sqlite_errorcode)
                            raise
            return execute(conn, sql, parameters)

        with monkeypatch.context() as patch:
            patch.setattr(RuntimeWriteFence, "execute", contend)
            patch.setattr(discovery, "directory_page", observe)
            patch.setattr(scheduler, "_wake_reconcile_result", receive)
            wakes._round(scheduler, 1000, True)
        assert failures == [sqlite3.SQLITE_BUSY]
        assert len(receipts) == 1
        notes = {w["root_task_id"]: dict(w) for w in repo.list_pending_wakes()}
        retry = scheduler.gateway_ready_planning_incomplete()
        resumed = stage not in ("inspect", "save") or len(pages) == 2 and _place(repo, links)["page"] == pages[1]
        before = len(pages)
        with monkeypatch.context() as patch:
            patch.setattr(discovery, "directory_page", observe)
            with wakes._measure(monkeypatch, home) as (calls, _):
                scheduler._reconcile_wake_queue(now=1001)
            if vars(scheduler).get("_wake_reconcile_scan"):
                wakes._round(scheduler, 1001, False)
        if stage in ("inspect", "save"):
            resumed = resumed and pages[before:before + 1] == pages[1:2]
        after = {w["root_task_id"] for w in repo.list_pending_wakes()}
        costs.append(calls["total"])
        results.append((receipts[0], "good" in notes, notes.get("retired") == original, retry, resumed, sorted(after)))
    print("库忙 回执/正向交付/原字条/重排/续点/下轮", owner, stage, results, costs)
    found = ["good", "named"] if stage == "legacy_save" else ["good"]
    final = ["good", "named"] if stage.startswith("legacy") else ["good"]
    assert results == [(("runtime_db_busy", False, found), True, True, True, True, final)] * 2
    assert costs[1] <= costs[0] + 15


# 函数用途: 取到调度器接收的真实候选后停下，不创建会改变下轮查找范围的新字条。
def _discovery_round(scheduler, now):
    from agent_py_agent.agent.conversation.runtime import _scan_wake_reconcile

    work = scheduler._wake_reconcile_start(scheduler._wake_reconcile_context(), now)
    cursor = None
    for _ in range(4096):
        receipt = _scan_wake_reconcile(work, cursor)
        cursor = receipt.cursor
        if cursor is None:
            assert receipt.complete
            return scheduler._wake_reconcile_result(work, receipt, now).unfinished
    pytest.fail("工作区对账没有结束")


# 函数用途: 每个目录有独立的旧任务，核对重启、常规轮和次日日扫的实际点查及落盘范围。
@pytest.mark.parametrize("owner", wakes._OWNERS)
@pytest.mark.parametrize("width", [20, 200])
def test_workspace_local_places(tmp_path, monkeypatch, owner, width):
    module_clock(monkeypatch, cache_freshness, time=lambda: time.time() + 10)
    costs, results = [], []
    for count in wakes._COUNTS:
        home, scheduler, repo = _history(tmp_path, owner, count)
        root = home.joinpath(*discovery._TASK_DISCOVERY_WORKSPACE)
        expected = {}
        for index in range(width):
            task_id = f"open-{index}"
            path, _ = wakes._files(scheduler, task_id, "active")
            folder = path.parent if index == 0 else root / f"space-{index}/conversations/tasks"
            if index:
                folder.mkdir(parents=True)
                path.rename(folder / path.name)
            expected[folder] = {task_id}
        active = set().union(*expected.values())
        assert _discovery_round(scheduler, 1000) == active
        assert not repo.list_pending_wakes()
        scheduler = _restart(home, owner)
        reads = []
        read = discovery._unfinished_task_record

        # 函数用途: 连未命中也计入，不能用只数成功打开的办法漏掉跨目录探测。
        def observe(root, path, mode, task_id):
            if mode == "link":
                reads.append((path.parent, task_id))
            return read(root, path, mode, task_id)

        with monkeypatch.context() as patch:
            patch.setattr(discovery, "_unfinished_task_record", observe)
            with wakes._measure(monkeypatch, home) as (restart, _):
                assert _discovery_round(scheduler, 1300) == active
            cold = len(reads)
            reads.clear()
            with wakes._measure(monkeypatch, home) as (regular, _):
                assert _discovery_round(scheduler, 1600) == active
            hot = len(reads)
            reads.clear()
            # 没有目录提示的字条仍要找遍各处，只有确实看到关联的目录能保存这个名字。
            link, _ = wakes._files(scheduler, "new", "active")
            link.rename(folder / link.name)
            expected[folder].add("new")
            repo.upsert_wake(root_task_id="new", root_thread_id="thread", next_due_at=100000)
            assert _discovery_round(scheduler, 88000) == active | {"new"}
            across = {directory for directory, key in reads if key == "new"}
            assert across == expected.keys()
        saved = {directory: set(_place(repo, directory)["active"]) for directory in expected}
        costs.append((restart["total"], regular["total"]))
        results.append((cold, hot, len(reads), sum(map(len, saved.values())), saved == expected))
        assert not restart["task_pages"] and not regular["task_pages"]
    print("工作区 重启/常规/次日含一条全局待办/落盘数/归属", owner, width, results, costs)
    assert results == [(width, width, 2 * width, width + 1, True)] * 2
    assert all(larger <= smaller + 12 for smaller, larger in zip(*costs))


# 函数用途: 旧版换了关联目录后，失去原位置的编号应在本轮转为未定位任务，其余目录仍按名查。
@pytest.mark.parametrize("owner", wakes._OWNERS)
def test_lost_workspace_location(tmp_path, monkeypatch, owner):
    costs, results = [], []
    for count in wakes._COUNTS:
        home, scheduler, _ = _history(tmp_path, owner, count)
        links = scheduler.store.storage.tasks_dir
        target = links.parents[2] / "next/conversations/tasks"
        target.mkdir(parents=True)
        live, _ = wakes._files(scheduler, "moved", "active")
        missing, state = wakes._files(scheduler, "repair", "active")
        state.unlink()
        assert _discovery_round(scheduler, 1000) == {"moved"}
        assert child(release_1208(), """
from agent_py_agent.agent.common.json_io import write_private_json_file_atomic_no_newline
state, folder, *links = map(Path, sys.argv[1:])
write_private_json_file_atomic_no_newline(state, {"task_id": "repair", "status": "RUNNING"})
for link in links:
    write_private_json_file_atomic_no_newline(folder / link.name, json.loads(link.read_text()))
    link.unlink()
print(json.dumps(True))
""", state, target, live, missing)
        with wakes._measure(monkeypatch, home) as (moved, _):
            found = _discovery_round(scheduler, 1300)
        with wakes._measure(monkeypatch, home) as (again, _):
            stable = _discovery_round(scheduler, 1600)
        results.append((sorted(found), sorted(stable), moved["task_pages"], again["task_pages"]))
        costs.append((moved["total"], again["total"]))
    print("旧版移位 找回/再查/关联页", owner, results, costs)
    assert results == [(["moved", "repair"], ["moved", "repair"], 0, 0)] * 2
    assert all(larger <= smaller + 12 for smaller, larger in zip(*costs))
