"""活动集合里也可能是等待中的任务，原账不明确时不猜状态。"""
import json

import pytest

from agent_py_agent.tests.test_fr_monitor_task_record_pack import CHANNELS, _home


@pytest.mark.parametrize("channel", CHANNELS)
@pytest.mark.parametrize("status, expected", [("BLOCKED", "blocked"), ("PAUSED", None), ("RUNNING", "active")])
def test_link_from_precise_status(tmp_path, channel, status, expected):
    env = _home(tmp_path, channel, "workspace")
    store = env.store
    store.tasks.bind({"thread_id": env.thread, "task_id": "job", "goal": "等待核对"})
    path = store.storage.task_path("job")
    path.write_bytes(b"")
    record = env.root / "agents/job/state.json"
    record.parent.mkdir(parents=True)
    record.write_text(json.dumps({
        "id": "job", "owner": env.home.owner_id, "attributes": {"conversation_thread_id": env.thread},
        "status": status, "runner_active_attempt_id": "attempt" if status == "RUNNING" else "",
    }))
    report = store.tasks.heal_broken_links(store.threads.require(env.thread))
    assert store.threads.require(env.thread).active_task_ids == ("job",)
    link = store.tasks.load("job")
    assert (link.status if link else None) == expected
    assert report["unresolved_task_links"] == int(expected is None)
    assert report["rebuilt_task_links"] == int(expected is not None)
