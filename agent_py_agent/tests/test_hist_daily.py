"""大库存量下每人每天的维护开销、旧任务发现和中断接管。"""
from __future__ import annotations

import json

import pytest

from agent_py_agent.agent import owner_wake_discovery as discovery
from agent_py_agent.tests import test_hist_sweep as wakes
from agent_py_agent.tests import test_hist_tidy as tidy

# 用真实的盘上布局计数，旧任务目录不经过测试视图。
KEPT_VIEW = False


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
