"""两档合成历史下，已完成的后台工作在重启后仍能休息。"""
from __future__ import annotations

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
