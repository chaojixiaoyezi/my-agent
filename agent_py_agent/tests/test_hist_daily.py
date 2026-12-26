"""大库存量下每人每天的维护开销、旧任务发现和中断接管。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from agent_py_agent.agent import owner_wake_discovery as discovery
from agent_py_agent.tests import test_hist_sweep as wakes
from agent_py_agent.tests import test_hist_tidy as tidy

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
