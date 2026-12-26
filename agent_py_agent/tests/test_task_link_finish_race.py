"""用真实运行交错补链、收尾与执行代次变更。"""
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation import runtime_reconciliation
from agent_py_agent.agent.subagents.runner_completion_wake import RunnerCompletionNotifier
from agent_py_agent.tests.test_fr_monitor_task_record_pack import CHANNELS
from agent_py_agent.tests.test_recovered_task_history import missing_link


@pytest.mark.parametrize("channel", CHANNELS)
@pytest.mark.parametrize("action", ["finish", "new_attempt", "new_file", "settled"])
def test_stale_repair_never_wins(tmp_path, monkeypatch, channel, action):
    env = missing_link(tmp_path, channel)
    original = runtime_reconciliation.link_from_run
    endings = []

    def interrupt(tasks, thread, run_id, remaining, costs):
        proof = original(tasks, thread, run_id, remaining, costs)
        assert proof.status == "active"
        monkeypatch.setattr(runtime_reconciliation, "link_from_run", original)
        if action == "finish":
            env.repo.settle_agent_run(agent_run_id=env.run["agent_run_id"], status="done")
            endings.append(tasks.update_status({"task_id": run_id, "status": "done"}))
        elif action == "new_attempt":
            env.repo.create_attempt(env.run["agent_run_id"])
        elif action == "settled":
            env.repo.settle_agent_run(agent_run_id=env.run["agent_run_id"], status="done")
        else:
            env.link.write_bytes(b"")
        return proof

    monkeypatch.setattr(runtime_reconciliation, "link_from_run", interrupt)
    store = env.store
    report = store.tasks.heal_broken_links(store.threads.require(env.thread))
    if action == "finish":
        assert store.tasks.load("job").status == "done"
        assert endings and endings[0].status == "done"
        assert not store.threads.require(env.thread).active_task_ids
    else:
        assert report["unresolved_task_links"] == 1
        assert store.tasks.load("job") is None
        assert store.threads.require(env.thread).active_task_ids == ("job",)
    assert report["rebuilt_task_links"] == 0


@pytest.mark.parametrize("channel", CHANNELS)
def test_normal_completion_notifier_without_link(tmp_path, channel):
    env = missing_link(tmp_path, channel)
    tasks = env.store.tasks
    assert tasks.update_status({"task_id": "job", "status": "done"}) is None
    env.repo.settle_agent_run(agent_run_id=env.run["agent_run_id"], status="done")
    assert tasks.update_status({"task_id": "job", "status": "failed"}) is None
    assert tasks.update_status({"task_id": "job", "status": "done", "thread_id": "other"}) is None
    assert tasks.update_status({"task_id": "job", "status": "done", "expected_status": "blocked"}) is None
    assert not env.link.exists()
    notifier = RunnerCompletionNotifier(tasks, env.store.wakes, None, None)
    task = SimpleNamespace(id="job", status="DONE", attributes={})
    assert notifier.notify_result(task, SimpleNamespace(status="DONE"), {}) == "delivered"
    assert tasks.load("job").status == "done"
    assert not env.store.threads.require(env.thread).active_task_ids
