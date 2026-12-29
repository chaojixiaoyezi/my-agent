"""Ordinary JSON component only: local write errors must surface without changing existing bytes."""
from __future__ import annotations

import json

import pytest

from agent_py_agent.agent.conversation import store_tasks


@pytest.mark.parametrize("blocking", [True, False])
def test_failed_existing_json_update_preserves_bytes_and_can_be_retried(tmp_path, monkeypatch, blocking):
    path = tmp_path / "record.json"
    before = b'{ "id":"fixture", "version":1 }\n'
    path.write_bytes(before)
    reached = []
    injected = OSError("synthetic local write failure")

    def advance(payload):
        return {**payload, "version": payload["version"] + 1}

    def fail(target, _updater, *, require_existing, blocking, commit_scope):
        reached.append((target, require_existing, blocking))
        raise injected

    # 跟随 SA-10 3f8f71131：只在普通 JSON 组件实际查找的名称上注错，不启动任务或调度器。
    with monkeypatch.context() as scope:
        scope.setattr(store_tasks, "update_json_file_atomic", fail)
        with pytest.raises(OSError) as caught:
            store_tasks.update_task_link_file(path, advance, blocking=blocking)
    assert caught.value is injected
    assert reached == [(path, True, blocking)]
    assert path.read_bytes() == before

    assert store_tasks.update_task_link_file(path, advance) == {"id": "fixture", "version": 2}
    assert json.loads(path.read_bytes()) == {"id": "fixture", "version": 2}
