"""丢链接后，等待中的执行轮仍交付父级且允许后续授权接续。"""
import json
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.subagents.runner_completion_wake import RunnerCompletionNotifier
from agent_py_agent.tests.test_fr_monitor_task_record_pack import CHANNELS
from agent_py_agent.tests.test_recovered_task_history import missing_link
from agent_py_agent.tests.test_repaired_end_notice import assert_one_notice


@pytest.mark.parametrize("channel", CHANNELS)
@pytest.mark.parametrize("action", ["blocked", "grant", "stop", "foreign", "different_status"])
def test_missing_blocked_notice(tmp_path, channel, action):
    env = missing_link(tmp_path, channel)
    store = env.store
    attempt = env.repo.task_link_run("job")["current_attempt_id"]
    path = env.root / "agents/job/state.json"
    path.parent.mkdir(parents=True)
    row = {"id": "job", "owner": "other" if action == "foreign" else env.home.owner_id,
           "attributes": {"conversation_thread_id": env.thread}, "runner_active_attempt_id": "",
           "status": "RUNNING" if action == "different_status" else "BLOCKED"}
    path.write_text(json.dumps(row))
    task = SimpleNamespace(**row)

    def load(key):
        assert key == "job"
        assert store.tasks.load(key).status.lower() == "blocked"
        if action in {"grant", "stop"}:
            row.update(status="RUNNING" if action == "grant" else "CANCELLED")
            path.write_text(json.dumps(row))
        return SimpleNamespace(**json.loads(path.read_bytes()))

    notifier = RunnerCompletionNotifier(store.tasks, store.wakes, load, None)
    result = SimpleNamespace(status="BLOCKED")
    outcome = notifier.notify_result(task, result, {}, attempt_id=attempt)
    if action in {"foreign", "different_status"}:
        assert outcome == "skipped" and not env.link.exists()
        assert not store.wakes.pending(thread_id=env.thread)
        return
    assert outcome == "delivered"
    assert_one_notice(env, "BLOCKED", attempt)
    state = {"grant": "active", "stop": "cancelled", "blocked": "blocked"}[action]
    assert store.tasks.load("job").status.lower() == state
    assert store.threads.require(env.thread).active_task_ids == (() if action == "stop" else ("job",))
    if action == "blocked":
        assert notifier.notify_result(task, result, {}, attempt_id=attempt) == "delivered"
        assert_one_notice(env, "BLOCKED", attempt)
