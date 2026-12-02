# LLM: 真实存储多线程并发追加（登记代次）与并发暖读；不打补丁、不放宽任何校验，只核对结果精确与重放逐行SHA通过。
# 模块用途: 回归代次链在自由线程下的并发安全：并发追加期间的每次选择都是最终历史的有序前缀，且不误报来源改写。
from __future__ import annotations

import threading
from collections import OrderedDict

import pytest

from agent_py_agent.agent.conversation import ConversationStore, transcript_generation
from agent_py_agent.agent.conversation import message_selection as selection


# 函数用途: 每个用例都从空的进程内位置缓存与代次链开始。
@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    monkeypatch.setattr(selection, "_POSITION_CACHE", OrderedDict())
    monkeypatch.setattr(transcript_generation, "_RUNS", OrderedDict())


# 函数用途: 走真实选择入口并重放（逐行SHA校验），返回所选消息ID序列。
def _selected_ids(store, thread_id, interrupt):
    snapshot = selection.select_message_snapshot(
        store.messages, thread_id, selector_factory=lambda _positions: lambda row: row.role == "user",
        interrupt_check=(lambda: False) if interrupt else None)
    return [row.message_id for row in snapshot]


# LLM: 3个写线程各追加15条、3个读线程在追加期间持续暖读（含interrupt_check路径）；任一异常或非前缀结果都判失败。
# 函数用途: 锁定并发登记追加与并发暖读的精确性与无误报。
def test_concurrent_published_appends_and_warm_loads_stay_exact(tmp_path):
    store = ConversationStore(tmp_path / "conversations")
    thread_id = store.threads.get_or_create({"canonical_user_id": "owner", "now": 1.0}).thread_id
    for number in range(20):
        store.messages.append({"thread_id": thread_id, "role": "user" if number % 2 == 0 else "assistant",
                               "content": f"seed {number}", "now": 1.0 + number})
    done, failures, observed = threading.Event(), [], []

    # 函数用途: 并发追加一批交替角色的消息。
    def writer(worker):
        try:
            for number in range(15):
                store.messages.append({"thread_id": thread_id, "role": "user" if number % 2 == 0 else "assistant",
                                       "content": f"w{worker}-{number}", "now": 100.0 + number})
        except Exception as exc:  # noqa: BLE001 - 汇总到主线程断言
            failures.append(exc)

    # 函数用途: 追加期间反复暖读并记录每次选择结果。
    def reader(worker):
        try:
            while not done.is_set():
                observed.append(_selected_ids(store, thread_id, interrupt=worker % 2 == 0))
        except Exception as exc:  # noqa: BLE001 - 汇总到主线程断言
            failures.append(exc)

    readers = [threading.Thread(target=reader, args=(worker,)) for worker in range(3)]
    writers = [threading.Thread(target=writer, args=(worker,)) for worker in range(3)]
    for thread in (*readers, *writers):
        thread.start()
    for thread in writers:
        thread.join(timeout=50)
    done.set()
    for thread in readers:
        thread.join(timeout=50)
    assert failures == [] and observed
    final = _selected_ids(store, thread_id, interrupt=False)
    assert len(final) == 10 + 3 * 8
    assert all(ids == final[:len(ids)] for ids in observed)
    selection._POSITION_CACHE.clear()
    transcript_generation._RUNS.clear()
    assert _selected_ids(store, thread_id, interrupt=True) == final
