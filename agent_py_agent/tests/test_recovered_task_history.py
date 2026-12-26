"""修补完成的任务要经得起下一页幽灵清理和重新开库。"""
import json

import pytest

from agent_py_agent.agent.conversation import ConversationStore
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.tests.test_fr_monitor_task_record_pack import CHANNELS, _home


def missing_link(tmp_path, channel):
    env = _home(tmp_path, channel, "workspace")
    env.repo = RuntimeRepository(env.root / "runtime.db")
    env.run = env.repo.record_run_creation(
        owner_id=env.home.owner_id, goal="原账目标", thread_id=env.thread,
        run_id="job", conversation_task_id="job", role="general",
    )
    env.store.tasks.bind({"thread_id": env.thread, "task_id": "job", "goal": "旧登记"})
    env.link = env.store.storage.task_path("job")
    env.link.unlink()
    return env


@pytest.mark.parametrize("channel", CHANNELS)
def test_finished_link_keeps_real_history(tmp_path, channel):
    env = missing_link(tmp_path, channel)
    env.repo.settle_agent_run(agent_run_id=env.run["agent_run_id"], status="done")
    first = env.store.tasks.heal_broken_links(env.store.threads.require(env.thread))
    assert first["retired_active_task_ids"] == 1
    store = ConversationStore(env.root / env.store_rel, initialize=False)
    thread = store.threads.require(env.thread)
    assert not thread.active_task_ids
    store.tasks.heal_broken_links(thread)
    assert store.tasks.task_ids_page(env.thread) == (("job",), None)
    links, errors = store.tasks.list_report(env.thread)
    assert not errors and [(item.task_id, item.status) for item in links] == [("job", "done")]
    assert json.loads(env.link.read_bytes()) == {
        "task_id": "job", "thread_id": env.thread, "goal": "原账目标", "status": "done",
        "created_at": env.repo.task_link_run("job")["created_at"],
    }
