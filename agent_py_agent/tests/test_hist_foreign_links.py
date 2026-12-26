"""子代理等关联指向的不是运行目录：不算读不出，也不挡住同一遍里其它任务。"""
from __future__ import annotations

import json
import time

import pytest

from agent_py_agent.tests.test_hist_sweep import _OWNERS, _files, _round, _scheduler


# 函数用途: 把关联改成指向子代理目录，和旧版写下的一样。
def _point_elsewhere(path, task_id):
    body = json.loads(path.read_text(encoding="utf-8"))
    body["task_path"] = f"workspace/runtime/workspaces/main/subagents/{task_id}"
    body["created_at"] = time.time()
    path.write_text(json.dumps(body), encoding="utf-8")


@pytest.mark.parametrize("owner", _OWNERS)
@pytest.mark.parametrize("gateway", (False, True), ids=("direct", "gateway"))
def test_foreign_links_are_skipped_and_the_ledger_still_decides(tmp_path, caplog, owner, gateway):
    home = tmp_path / "owners" / owner
    scheduler = _scheduler(home, owner)
    repo = scheduler.runtime.agent.subagents.runtime_db
    for number in range(20):
        task_id = f"child-{number}"
        path, state = _files(scheduler, task_id, "active")
        _point_elsewhere(path, task_id)
        state.unlink()
    path, _state = _files(scheduler, "kept", "active")
    _point_elsewhere(path, "kept")
    with caplog.at_level("WARNING", logger="agent_py_agent.agent.owner_wake_discovery"):
        _round(scheduler, 1000, gateway)
    assert "WAKE_TASK_UNREADABLE" not in caplog.text
    assert [row["root_task_id"] for row in repo.list_pending_wakes()] == ["kept"]
