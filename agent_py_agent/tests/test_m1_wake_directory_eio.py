"""单个合成提醒目录不可读时，同级队列仍可用，恢复后不遗漏原提醒。"""
import errno
import os
from pathlib import Path

import pytest

from agent_py_agent.agent.conversation import ConversationStore


@pytest.mark.parametrize("warm", [False, True], ids=["cold", "written-after-warm"])
@pytest.mark.parametrize("thread_scoped", [False, True], ids=["all", "thread"])
def test_failed_queue_has_typed_error_and_other_queue_survives(tmp_path, monkeypatch, warm, thread_scoped):
    store = ConversationStore(tmp_path / "conversations")
    thread = store.threads.get_or_create({"canonical_user_id": "u", "channel": "internal",
                                          "channel_conversation_id": "chat", "channel_user_id": "u"})
    queue = store.storage.wake_queue_dir / "urgent"

    def publish(kind):
        return store.wakes.raise_signal({"thread_id": thread.thread_id, "urgency": kind}).wake_signal_id

    def read():
        rows, errors = store.wakes.pending_report(thread_id=thread.thread_id if thread_scoped else "", limit=0)
        return {row.wake_signal_id for row in rows}, errors

    low, first = publish("normal"), publish("urgent")
    if warm:
        assert read() == ({first, low}, [])
    last = publish("urgent")

    def reject_queue(operation):
        def checked(path="."):
            if not isinstance(path, int) and Path(path) == queue:
                raise OSError(errno.EIO, "ordinary queue I/O fault", str(queue))
            return operation(path)
        return checked

    with monkeypatch.context() as fault:
        fault.setattr(os, "listdir", reject_queue(os.listdir))
        fault.setattr(os, "scandir", reject_queue(os.scandir))
        shown, errors = read()
        assert shown == {low}
        assert [(item["path"], item["error_type"], item["errno"]) for item in errors] == [
            (str(queue), "OSError", errno.EIO)]
    assert read() == ({first, last, low}, [])
