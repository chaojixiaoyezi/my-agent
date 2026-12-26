"""长期运行的同一户，核对孤儿、唤醒发现和固定脚本的实际工作量。"""
from __future__ import annotations

import json

import pytest

from agent_py_agent.agent import owner_wake_discovery as discovery
from agent_py_agent.tests import test_hist_sweep as wakes
from agent_py_agent.tests import test_hist_tidy as tidy
from agent_py_agent.tests.support.slice_clock import slice_clock


# 函数用途: 同样一页关联只算一遍条数和实读字节，读中换代不能挤掉同页的独立任务。
@pytest.mark.parametrize("owner", wakes._OWNERS)
def test_changed_source_slice(tmp_path, monkeypatch, owner):
    slice_clock(monkeypatch, discovery)
    costs = []
    for count in wakes._COUNTS:
        home = tmp_path / str(count) / "owners" / owner
        agent = tidy._finished_runs(home, owner, count)
        scheduler = wakes._scheduler(home, owner)
        for index in range(200):
            task_id = f"old-{index}"
            agent.conversation_store.storage.task_path(task_id).write_text(
                json.dumps({"task_id": task_id, "status": "completed"}))
        _, changing = wakes._files(scheduler, "changing", "active")
        wakes._files(scheduler, "open", "active")
        read = discovery.read_bytes_beneath
        steps = discovery._unfinished_task_scan_steps
        cursors = []

        # 函数用途: 在读取与复核之间发表另一代账本。
        def replace(root, parts, *, max_bytes=None):
            data = read(root, parts, max_bytes=max_bytes)
            if root.joinpath(*parts) == changing:
                new = changing.with_suffix(".new")
                new.write_text('{"task_id":"changing","status":"DONE"}')
                new.replace(changing)
            return data

        # 函数用途: 记录实际扣掉的条数，包含目录分页。
        def observe(cursor, queue):
            cursors.append(cursor)
            return steps(cursor, queue)

        with monkeypatch.context() as patch:
            patch.setattr(discovery, "read_bytes_beneath", replace)
            patch.setattr(discovery, "_unfinished_task_scan_steps", observe)
            scan = discovery.unfinished_task_ids_slice(home, entry_limit=1024, time_budget=5)
        assert scan.cursor is None and scan.stop_reason == "source_changed"
        assert scan.task_ids == ("open",) and scan.deferred_task_ids == ("changing",)
        costs.append(1024 - cursors[0].remaining)
    print(owner, "changed-link-steps", costs)
    assert costs[0] == costs[1] <= 440
