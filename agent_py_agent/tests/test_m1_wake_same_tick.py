"""同一个目录时间片中，自己的写入不能替外进程的新增名字背书。"""
import json
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common import cache_freshness
from agent_py_agent.agent.conversation import (
    ConversationStore,
    store_index,
    store_wakes,
    thread_ready_index,
)


@pytest.mark.parametrize('first_gap', [0, 3])
def test_thread_sees_a_wake_published_during_its_own_write(tmp_path, monkeypatch, first_gap):
    store = ConversationStore(tmp_path / 'conversations')
    thread = store.threads.get_or_create({'canonical_user_id': 'u', 'channel': 'internal',
                                          'channel_conversation_id': 'c', 'channel_user_id': 'u'})
    queue = store.storage.wake_queue_dir / 'urgent'
    tick = 2_000_000_000
    clock = [tick]
    monkeypatch.setattr(cache_freshness, 'time', SimpleNamespace(time=lambda: clock[0]))
    fingerprint = store_index._directory_fingerprint

    def same_tick(directory):
        stamp = fingerprint(directory)
        if directory == queue and stamp is not None:
            return (*stamp[:2], tick * 10**9, tick * 10**9)
        return stamp

    monkeypatch.setattr(store_index, '_directory_fingerprint', same_tick)
    monkeypatch.setattr(thread_ready_index, '_directory_fingerprint', same_tick)

    def send(now):
        return store.wakes.raise_signal({'thread_id': thread.thread_id, 'urgency': 'urgent', 'now': now})

    def ids():
        signals, errors = store.wakes.pending_report(thread_id=thread.thread_id)
        assert not errors
        return {signal.wake_signal_id for signal in signals}

    first = send(1.0)
    assert ids() == {first.wake_signal_id}
    write = store_wakes.write_json_file_atomic

    def publish_both(path, payload, *args, **kwargs):
        write(path, payload, *args, **kwargs)
        if path.parent == queue:
            row = dict(payload, wake_signal_id='wake-external', created_at=3.0)
            staged = tmp_path / 'staged'
            staged.write_text(json.dumps(row), encoding='utf-8')
            staged.replace(queue / 'wake-external.json')

    with monkeypatch.context() as patch:
        patch.setattr(store_wakes, 'write_json_file_atomic', publish_both)
        second = send(2.0)
    clock[0] += first_gap
    assert ids() == {first.wake_signal_id, second.wake_signal_id, 'wake-external'}
