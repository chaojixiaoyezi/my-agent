"""复核退役分页和归档切片，共用原来的双渠道隔离样本。"""
from __future__ import annotations

import json
import time
from types import SimpleNamespace

import pytest

from agent_py_agent.agent import owner_wake_discovery as wake
from agent_py_agent.agent.common import cache_freshness
from agent_py_agent.tests import test_cxn6_warm as warm
from agent_py_agent.tests.test_hist_people import _finish_links, _links

home = warm.home


@pytest.mark.parametrize("size", [100, wake.STORAGE_LANE_SLICE_ENTRIES])
def test_shared_retirement_budget_preserves_in_place_recovery(home, monkeypatch, size):
    clock = SimpleNamespace(time=lambda: time.time() + 10, time_ns=lambda: time.time_ns() + 10**10,
                            monotonic=time.monotonic)
    for module in (wake, cache_freshness):
        monkeypatch.setattr(module, "time", clock)
    legacy = home / "conversations/tasks"
    legacy.mkdir(parents=True)
    for index in range(1_000):
        key = f"past_{index:05}"
        (legacy / f"{key}.json").write_text(json.dumps({"task_id": key, "status": "completed"}))
    folder = _links(home, size)
    states = wake.OwnerRetirementState

    def finish():
        for _ in range(16):
            state = wake.owner_retirement_readiness(home, current_store=folder.parent)
            if state is not states.UNKNOWN:
                return state
        pytest.fail("退役检查未能走完全部目录")

    assert finish() is states.SETTLED
    stamp = wake._directory_metadata(folder.lstat())
    receipt = wake._closed_links(home, folder, folder.lstat())
    task = "tasks/2026-12-24/srun_00000"
    source = home / task / "work/state.json"
    source.parent.mkdir(parents=True)
    source.write_text('{"task_id":"srun_00000","status":"RUNNING"}')
    (folder / "srun_00000.json").write_text(json.dumps(
        {"task_id": "srun_00000", "status": "active", "task_path": task}))
    assert wake._directory_metadata(folder.lstat()) == stamp
    result = finish(), _finish_links(home)
    print(home.name, size, "已签目录", receipt.complete, "原地恢复", result)
    assert result == (states.PRESENT, True)
    assert not receipt.complete and not receipt.cursor

    # 相同的首片余量，目录真正跨页时仍须保留全终态的核验进度。
    source.write_text('{"task_id":"srun_00000","status":"DONE"}')
    _links(home, wake.STORAGE_LANE_SLICE_ENTRIES + 1)
    assert finish() is states.SETTLED
    assert wake._closed_links(home, folder, folder.lstat()).complete
