"""H1-04：发布时只检查有无旧账，由消费或显式恢复重建责任索引。"""

import errno
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from agent_py_agent.agent.conversation import store_wake_publication as publication
from agent_py_agent.agent.conversation.store import ConversationStore

pytestmark = pytest.mark.parametrize(
    "owner_id",
    ["local/main", "providers/feishu/users/ou_wake_owner"],
    ids=["local", "feishu"],
)


def _store(tmp_path, owner_id, *, initialize=True):
    root = tmp_path / "owners" / owner_id / "workspace/runtime/workspaces/wake-tests"
    root.mkdir(parents=True)
    store = ConversationStore(root, initialize=initialize)
    thread = store.threads.create(owner_id=owner_id, title="唤醒责任索引")
    return store, thread.thread_id


def _publish(store, thread_id, task_id, *, blocking):
    return store.wakes.raise_signal({
        "thread_id": thread_id,
        "reason": "session_task",
        "urgency": "normal",
        "dedupe_key": f"session_task:{task_id}:dispatch",
        "retain_handled": True,
        "metadata": {"session_task_id": task_id},
    }, blocking=blocking)


def _unbuilt(store):
    """责任索引像建到一半断电那样：没有任何行，覆盖记为未知。"""
    owner_root, root_key = publication._wake_runtime_owner(store.storage)
    with closing(sqlite3.connect(owner_root / "runtime.db")) as conn, conn:
        conn.execute("DELETE FROM wake_locators WHERE root_key=?", (root_key,))
        conn.execute("UPDATE wake_meta SET value='unknown' WHERE root_key=? AND key='coverage'", (root_key,))


def _coverage(store):
    owner_root, root_key = publication._wake_runtime_owner(store.storage)
    with closing(sqlite3.connect(owner_root / "runtime.db")) as conn:
        return conn.execute("SELECT value FROM wake_meta WHERE root_key=? AND key='coverage'", (root_key,)).fetchone()[0]


def test_nonblocking_publication_defers_legacy_rebuild_until_consumption(tmp_path, owner_id, monkeypatch):
    store, thread_id = _store(tmp_path, owner_id)
    old = _publish(store, thread_id, "stask-old", blocking=True)
    assert _coverage(store) == "complete"
    _unbuilt(store)
    original_glob = Path.glob

    def reject_source_listing(path, *args, **kwargs):
        if path in (store.storage.wake_dedupe_dir, store.storage.wake_queue_dir / "urgent",
                    store.storage.wake_queue_dir / "normal"):
            pytest.fail(f"非阻塞入口枚举规范目录 {path}")
        return original_glob(path, *args, **kwargs)

    def reject_rebuild(*args, **kwargs):
        pytest.fail("非阻塞入口触发整库重建")

    with monkeypatch.context() as patch:
        patch.setattr(Path, "glob", reject_source_listing)
        patch.setattr(publication, "_task_projection_sources", reject_rebuild)
        new = _publish(store, thread_id, "stask-new", blocking=False)
        repeated = _publish(store, thread_id, "stask-new", blocking=False)
        assert repeated.wake_signal_id == new.wake_signal_id
        with pytest.raises(BlockingIOError) as caught:
            store.wakes.recover_task_responsibility_index(blocking=False)
        assert caught.value.errno == errno.EAGAIN
        assert _coverage(store) == "unknown"
        assert store.wakes.task_responsibility_report(thread_id, "stask-new")[1] is not None

    assert store.wakes.pending_one(old.wake_signal_id) == old
    assert store.wakes.pending_one(new.wake_signal_id) == new
    store.wakes.recover_task_responsibility_index()
    assert _coverage(store) == "complete"
    assert store.wakes.mark_handled(old.wake_signal_id).status == "handled"
    assert store.wakes.task_responsibility_report(thread_id, "stask-old") == ([], None)
    assert store.wakes.task_responsibility_report(thread_id, "stask-new") == (
        [{"wake_signal_id": new.wake_signal_id, "phase": "published"}], None,
    )
    assert store.wakes.mark_handled(new.wake_signal_id).status == "handled"
    assert store.wakes.task_responsibility_report(thread_id, "stask-new") == ([], None)


def test_empty_owner_still_initializes_index_on_nonblocking_publication(tmp_path, owner_id):
    store, thread_id = _store(tmp_path, owner_id, initialize=False)
    assert not store.storage.wake_task_index_path.exists()
    wake = _publish(store, thread_id, "stask-first", blocking=False)
    assert store.wakes.task_responsibility_report(thread_id, "stask-first") == (
        [{"wake_signal_id": wake.wake_signal_id, "phase": "published"}], None,
    )
