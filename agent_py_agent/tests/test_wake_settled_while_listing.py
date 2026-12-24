"""同一个人的几个窗口同时写完子代理报告：一条唤醒在列目录之后、读文件之前被自己的那一轮结案，不能算"读不出来"。

12-23 故障测试实见：六个窗口的报告在 60 毫秒内一起写完，其中一份因为邻居的唤醒文件刚被移走，被当成
"还有没读的消息"压下不发，也不再补。旧版 1208 的判断相同。
"""
from __future__ import annotations

import pytest

from agent_py_agent.agent.conversation import store_wakes
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.conversation.task_promotion import (
    conversation_task_has_unseen_lifecycle_wakes,
)


def _store_with_two_windows(tmp_path):
    store = ConversationStore(tmp_path / "conversations")
    wakes = []
    for name in ("window-a", "window-b"):
        thread = store.threads.get_or_create({"canonical_user_id": "user-1", "channel": "internal",
            "channel_conversation_id": name, "channel_user_id": "user-1", "now": 10.0})
        wakes.append(store.wakes.raise_signal({"thread_id": thread.thread_id, "root_task_id": f"task-{name}",
            "reason": "subagent_runner_finished", "urgency": "normal", "now": 20.0}))
    return store, wakes


def _settle_the_neighbour_after_listing(monkeypatch, store, neighbour):
    """名单已经列好，第一份文件正要读：这时邻居的那一轮把自己的唤醒结案。"""
    real, settled = store_wakes._read_wake_signal_entry, []

    def read(path):
        if not settled:
            settled.append(True)
            assert store.wakes.mark_handled(neighbour.wake_signal_id, now=30.0) is not None
        return real(path)

    monkeypatch.setattr(store_wakes, "_read_wake_signal_entry", read)
    return settled


@pytest.mark.parametrize("limit", [0, 20])
def test_a_wake_settled_after_the_listing_is_not_an_unreadable_one(tmp_path, monkeypatch, limit):
    store, (mine, neighbour) = _store_with_two_windows(tmp_path)
    settled = _settle_the_neighbour_after_listing(monkeypatch, store, neighbour)

    signals, errors = store.wakes.pending_report(limit=limit)

    assert settled and errors == []
    assert [item.wake_signal_id for item in signals] == [mine.wake_signal_id]


def test_the_report_of_one_window_is_not_held_back_by_the_other_window(tmp_path, monkeypatch):
    store, (mine, neighbour) = _store_with_two_windows(tmp_path)
    settled = _settle_the_neighbour_after_listing(monkeypatch, store, neighbour)

    held_back = conversation_task_has_unseen_lifecycle_wakes(
        store, mine.root_task_id, active_wake_signal_ids=(mine.wake_signal_id,),
    )

    assert settled and held_back is False


def test_a_second_wake_of_the_same_task_and_a_damaged_file_still_hold_it_back(tmp_path):
    store, (mine, _neighbour) = _store_with_two_windows(tmp_path)
    active = (mine.wake_signal_id,)
    second = store.wakes.raise_signal({"thread_id": mine.thread_id, "root_task_id": mine.root_task_id,
        "reason": "subagent_runner_finished", "urgency": "normal", "now": 21.0})
    assert conversation_task_has_unseen_lifecycle_wakes(store, mine.root_task_id, active_wake_signal_ids=active) is True
    assert store.wakes.mark_handled(second.wake_signal_id, now=30.0) is not None
    assert conversation_task_has_unseen_lifecycle_wakes(store, mine.root_task_id, active_wake_signal_ids=active) is False

    (store.storage.wake_queue_dir / "normal" / "wake-broken.json").write_text("{not json", encoding="utf-8")

    assert conversation_task_has_unseen_lifecycle_wakes(store, mine.root_task_id, active_wake_signal_ids=active) is True


def test_a_dangling_link_is_still_an_unreadable_entry(tmp_path):
    store, (mine, neighbour) = _store_with_two_windows(tmp_path)
    queue = store.storage.wake_queue_dir / "normal"
    (queue / "wake-ghost.json").symlink_to(queue / "never-existed.json")

    signals, errors = store.wakes.pending_report(limit=0)

    assert {item.wake_signal_id for item in signals} == {mine.wake_signal_id, neighbour.wake_signal_id}
    assert [error["path"].rsplit("/", 1)[-1] for error in errors] == ["wake-ghost.json"]
