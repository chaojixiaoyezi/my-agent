"""调度器收到根目录变化时，另一连接应当已经看得到唤醒。"""

import sqlite3
from contextlib import closing

import pytest

from agent_py_agent.agent.conversation import ConversationStore
from agent_py_agent.agent.local_storage import owner_read_index
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.home_layout import home_paths


@pytest.fixture
def conversation(tmp_path):
    owner = home_paths(tmp_path).owner_home_dir
    with kept_files.writable_process_scope(True):
        store = ConversationStore(owner / "conversations")
        try:
            thread = store.threads.create(owner_id="local/main")
            yield owner, store, {"thread_id": thread.thread_id, "summary": "开始", "reason": "scheduled_job_due"}
        finally:
            kept_files.close_connections(owner, scope="user")


def test_dirty_hint_can_see_the_task_and_the_dedupe_receipt(conversation, monkeypatch):
    owner, store, request = conversation
    original = owner_read_index.note_pending_projection_dirty
    seen = []
    with closing(sqlite3.connect(kept_files.db_path_for_root(owner, "user"))) as other:
        def observe(home, domain, reference=""):
            if domain == "schedule":
                seen.append(other.execute(
                    "SELECT count(*) FROM kept_files WHERE family LIKE '%wake%normal' OR family LIKE '%wake%dedupe'"
                ).fetchone()[0])
            original(home, domain, reference)

        monkeypatch.setattr(owner_read_index, "note_pending_projection_dirty", observe)
        store.wakes.raise_signal({**request, "dedupe_key": "once", "root_task_id": "run", "urgency": "normal"})
        assert seen == [2]


@pytest.mark.parametrize("key", ["", "once"])
def test_failed_wake_does_not_consume_the_schedule_hint(conversation, key):
    owner, store, request = conversation
    before = owner_read_index.pending_schedule_stamp(store.storage.root)
    with pytest.raises(OSError, match="回滚"):
        with kept_files.transaction(owner, scope="user"):
            store.wakes.raise_signal({**request, "dedupe_key": key})
            raise OSError("回滚")
    assert owner_read_index.pending_schedule_stamp(store.storage.root) == before
    assert not store.wakes.pending()
