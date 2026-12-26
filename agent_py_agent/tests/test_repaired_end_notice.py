"""维护抢先写好同次终态，正常收尾仍要给父会话交付一次。"""
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.gateway_parts.io import update_json_file_atomic
from agent_py_agent.agent.subagents.runner_completion_wake import RunnerCompletionNotifier
from agent_py_agent.tests.test_fr_monitor_task_record_pack import CHANNELS
from agent_py_agent.tests.test_recovered_task_history import missing_link


def assert_one_notice(env, status, attempt):
    store = env.store
    key = f"subagent-finished:job:{status}:{attempt}"
    assert store.wakes.delivery_receipt(env.thread, key) == "pending"
    assert [wake.dedupe_key for wake in store.wakes.pending(thread_id=env.thread)] == [key]
    assert [obs.source_agent_id for obs in store.observations.recent(env.thread)] == ["job"]


@pytest.mark.parametrize("channel", CHANNELS)
@pytest.mark.parametrize("first", ["retired", "done", "completed", "failed", "foreign", "stale_attempt"])
def test_already_published_end(tmp_path, monkeypatch, channel, first):
    env = missing_link(tmp_path, channel)
    store = env.store
    env.repo.settle_agent_run(agent_run_id=env.run["agent_run_id"], status="done")
    attempt = env.repo.task_link_run("job")["current_attempt_id"]
    task = SimpleNamespace(id="job", status="DONE", attributes={})
    notifier = RunnerCompletionNotifier(store.tasks, store.wakes, None, None)
    read = store.tasks.load
    published = []

    def finish_between_read_and_write(key):
        monkeypatch.setattr(store.tasks, "load", read)
        assert read(key) is None
        if first == "retired":
            report = store.tasks.heal_broken_links(store.threads.require(env.thread))
            assert report["retired_active_task_ids"] == 1
        else:
            row = {"task_id": key, "thread_id": "other" if first == "foreign" else env.thread,
                   "status": first if first in {"completed", "failed"} else "done", "goal": "已写下的目标"}
            update_json_file_atomic(env.link, lambda _: row)
        published.append(env.link.read_bytes())
        return None

    monkeypatch.setattr(store.tasks, "load", finish_between_read_and_write)
    result = SimpleNamespace(status="DONE")
    outcome = notifier.notify_result(task, result, {}, attempt_id="prior" if first == "stale_attempt" else attempt)
    assert published == [env.link.read_bytes()]
    if first in {"failed", "foreign", "stale_attempt"}:
        assert outcome == "skipped" and not store.wakes.pending(thread_id=env.thread)
        return
    assert outcome == "delivered"
    assert not store.threads.require(env.thread).active_task_ids
    assert_one_notice(env, "DONE", attempt)
    assert notifier.notify_result(task, result, {}, attempt_id=attempt) == "delivered"
    assert_one_notice(env, "DONE", attempt)
