"""验证两个 owner 的 RuntimeDB 字条经历实际坏文件后可恢复。"""

import pytest

from agent_py_agent.agent.conversation.runtime import (
    BackgroundMainAgentRuntime,
    BackgroundMainAgentScheduler,
)
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.tests.test_gateway_credential_live_entry import _queued_input


@pytest.mark.parametrize("owner", ["local/main", "feishu"])
def test_runtime_wake_defers_one_damaged_source_generation(tmp_path, monkeypatch, caplog, owner):
    if owner == "feishu":
        agent = _queued_input(tmp_path, "user").agent
        channel, user_id, conversation_id = "feishu", "ou_synthetic", "oc_synthetic"
        assert agent.home_paths.owner_id != "local/main"
    else:
        agent = SimpleAgent(AgentConfig(model_backend="echo", my_agent_home=str(tmp_path / "home")), tmp_path)
        channel, user_id, conversation_id = "chat", "local-agent", "session-main"
        assert agent.home_paths.owner_id == owner
    store = agent.conversation_store
    thread = store.threads.get_or_create({
        "canonical_user_id": user_id,
        "channel": channel,
        "owner_id": agent.home_paths.owner_id,
        "channel_conversation_id": conversation_id,
        "channel_user_id": user_id,
    })
    store.tasks.bind({"thread_id": thread.thread_id, "task_id": "sleep-root", "goal": "等待定时唤醒", "status": "active"})
    path = store.storage.thread_path(thread.thread_id)
    saved = path.read_bytes()
    path.write_bytes(b"{")

    repo = agent.subagents.runtime_db
    wake_id = repo.upsert_wake(root_task_id="sleep-root", root_thread_id=thread.thread_id, next_due_at=100)["wake_id"]
    runtime = BackgroundMainAgentRuntime(agent=agent, store=store)
    scheduler = BackgroundMainAgentScheduler({"runtime": runtime, "store": store})
    now = 100
    for attempt, delay in enumerate((30, 60, 120, 240, 300, 300), start=1):
        scheduler._consume_due_wake_queue(now=now)
        row = repo.read_runtime_wake(wake_id)
        assert row["status"] == "pending"
        assert row["next_due_at"] == 100
        assert row["retry_after"] == now + delay
        assert row["attempt_count"] == attempt
        assert "source_read:JSONDecodeError" in row["last_error"]
        scheduler._consume_due_wake_queue(now=now + 5)
        assert repo.read_runtime_wake(wake_id) == row
        assert store.wakes.pending() == []
        now = row["retry_after"]
        # 重建仓库对象后仍使用原库的已持久化退避与来源代次。
        repo = RuntimeRepository(repo.db_path, existing_only=True)
        monkeypatch.setattr(agent.subagents, "runtime_db", repo)

    assert sum("RuntimeDB 唤醒转换延期" in entry.message for entry in caplog.records) == 2
    path.write_bytes(b"{{")
    scheduler._consume_due_wake_queue(now=now)
    changed = repo.read_runtime_wake(wake_id)
    assert changed["attempt_count"] == 1 and changed["retry_after"] == now + 30
    assert changed["last_error"] != row["last_error"]

    path.write_bytes(saved)
    first_recovery = changed["retry_after"]
    with monkeypatch.context() as contention:
        def busy(*_args, **_kwargs):
            raise BlockingIOError()

        contention.setattr(repo, "perform_runtime_wake", busy)
        scheduler._consume_due_wake_queue(now=first_recovery)
        retry = repo.read_runtime_wake(wake_id)
        scheduler._consume_due_wake_queue(now=retry["retry_after"])
    retry = repo.read_runtime_wake(wake_id)
    assert retry["attempt_count"] == 2 and retry["retry_after"] == first_recovery + 10
    scheduler._consume_due_wake_queue(now=retry["retry_after"])
    assert repo.read_runtime_wake(wake_id) is None
    [signal] = store.wakes.pending()
    assert signal.thread_id == thread.thread_id and signal.root_task_id == "sleep-root"
    scheduler._consume_due_wake_queue(now=retry["retry_after"] + 300)
    assert [item.wake_signal_id for item in store.wakes.pending()] == [signal.wake_signal_id]
