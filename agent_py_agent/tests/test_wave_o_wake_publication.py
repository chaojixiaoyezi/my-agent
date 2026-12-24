"""H1-04：发布时只检查有无旧账，由消费或显式恢复重建责任索引。"""

import errno
from pathlib import Path

import pytest

from agent_py_agent.agent.conversation import store_wake_publication as publication
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.user_space import kept_files

KEPT_VIEW = False


@pytest.fixture(autouse=True)
def _legacy_loose_wake_files():
    with kept_files.writable_process_scope(False):
        yield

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


def test_nonblocking_publication_defers_legacy_rebuild_until_consumption(tmp_path, owner_id, monkeypatch):
    store, thread_id = _store(tmp_path, owner_id)
    old = _publish(store, thread_id, "stask-old", blocking=True)
    index = store.storage.wake_task_index_path
    index.unlink()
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
        assert not index.exists()
        assert store.wakes.task_responsibility_report(thread_id, "stask-new")[1] is not None

    assert store.wakes.pending_one(old.wake_signal_id) == old
    assert store.wakes.pending_one(new.wake_signal_id) == new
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
