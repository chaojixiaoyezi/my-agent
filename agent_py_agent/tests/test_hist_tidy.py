"""两档合成历史下，已完成的后台工作在重启后仍能休息。"""
from __future__ import annotations

import time

import pytest

from agent_py_agent.agent.common.subprocess_admission import SUBPROCESS_LATE_EXIT_POLL_SECONDS
from agent_py_agent.agent.conversation import process_events
from agent_py_agent.tests import test_hist_commands as commands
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
