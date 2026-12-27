"""在一倍、十倍历史上核对调度每轮实际读取的位置和外部写入。"""
from dataclasses import replace

import pytest

from agent_py_agent.agent.conversation import task_history
from agent_py_agent.agent.conversation.models import ConversationThread

OWNERS = ("local/main", "providers/feishu/users/ou_monitor")


@pytest.mark.parametrize("owner", OWNERS)
def test_recent_window_reads_only_changed_member(tmp_path, monkeypatch, owner):
    reads = []
    original = task_history._read

    def read(root, parts, *, once_per_step=False):
        reads.append(parts[0])
        return original(root, parts, once_per_step=once_per_step)

    counts = []
    for n in (1000, 10000):
        ids = tuple(f"old-{i}" for i in range(n))
        path = tmp_path / owner / "conversations/threads" / f"chat-{n}.json"
        thread = ConversationThread(path.stem, owner, task_ids=ids)
        task_history.initialize(path, thread)
        current = replace(thread, task_history_version=1, task_ids=ids[-128:])
        reads.clear()
        with monkeypatch.context() as patch:
            patch.setattr(task_history, "_read", read)
            for _ in range(2):
                recent, version = task_history.add_and_recent(path, current, "now", None)
                assert version == 1 and recent == (*ids[-127:], "now")
                current = replace(current, task_ids=recent)
        counts.append((reads.count("members"), len(reads)))
        # 清理在同一线程锁内摘掉展示编号。另一个写者在索引发表后、窗口更新前中断。
        task_history.remove(path, current, ids[-2])
        current = replace(current, task_ids=tuple(key for key in recent if key != ids[-2]))
        task_history.add(path, current, "interrupted")
        recent, _ = task_history.add_and_recent(path, current, "last", None)
        assert recent == task_history.recent(path, current)
        assert ids[-2] not in recent and recent[-3:] == ("now", "interrupted", "last")
        assert task_history.selected_members(path, current, (ids[-2], "last")) == ("last",)
    assert counts == [(2, 8), (2, 8)]
