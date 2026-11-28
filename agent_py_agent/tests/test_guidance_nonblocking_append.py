"""真实回执、队列和投影的文件争用，及失败后的幂等修复。"""
import time
from pathlib import Path
from unittest.mock import Mock

import pytest

from agent_py_agent.agent.common import json_io
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.gateway_parts.io import (
    _locked_json_path,
    locked_file_transition,
    write_json_file_atomic,
)
from agent_py_agent.tests.support.gateway_lock import held_lock


@pytest.fixture
def message(tmp_path):
    store = ConversationStore(tmp_path / 'conversation')
    payload = {'message': '补充输入', 'sender': 'local-agent', 'target_type': 'request', 'target_id': 'turn',
               'metadata': {'expected_turn_id': 'turn', 'channel_message_id': 'key', 'gateway_input_request_id': 'input'}}
    return store, payload


@pytest.mark.parametrize('resource', ['dedupe', 'canonical_read', 'canonical_write', 'delivered',
                                      'turn_read', 'turn_write', 'input_read', 'input_write', 'queue'])
def test_nonblocking_append_releases_its_locks_and_repairs_original_entry(message, resource):
    store, payload = message
    storage = store.storage
    canonical = storage.guidance_dedupe_path('key')
    turn = storage.guidance_turn_index_path('turn', 'key')
    input_ref = storage.guidance_input_index_path('input')
    lock_path = {'dedupe': canonical.with_name('.' + canonical.name + '.transition'),
                 'canonical_read': canonical, 'canonical_write': canonical, 'delivered': storage.guidance_delivered_path,
                 'turn_read': turn, 'turn_write': turn, 'input_read': input_ref, 'input_write': input_ref,
                 'queue': storage.guidance_path('request', 'turn')}[resource]
    if resource in {'canonical_read', 'delivered', 'turn_read', 'input_read'}:
        store.guidance.append_once(payload, dedupe_key='key')
    if resource == 'delivered':
        write_json_file_atomic(lock_path, {})
    if resource == 'dedupe':
        lock = locked_file_transition(lock_path)
    elif resource.endswith('_write') or resource == 'queue':
        lock = json_io.locked_json_path(lock_path)
    else:
        lock = _locked_json_path(lock_path)
    with held_lock(lock) as release:
        with pytest.raises(BlockingIOError):
            store.guidance.append_once(payload, dedupe_key='key', blocking=False)
        assert not release.is_set()
    before = store.guidance.receipt('key')
    entry = store.guidance.append_once(payload, dedupe_key='key')
    assert before is None or before.entry.guidance_id == entry.guidance_id
    assert store.guidance.append_once(payload, dedupe_key='key').guidance_id == entry.guidance_id
    assert [e.guidance_id for e in store.guidance.pending('request', 'turn')] == [entry.guidance_id]


def test_serialization_expiry_cannot_commit_guidance_after_original_budget(message, monkeypatch):
    store, payload = message
    serialize = json_io.serialize_private_json_no_newline
    deadline = time.monotonic() + 60
    clock = Mock(wraps=time)
    clock.monotonic.return_value = deadline - 1
    monkeypatch.setattr(json_io, "time", clock)
    delayed = []

    def slow(record, **options):
        result = serialize(record, **options)
        if record.get('schema_version') == 'conversation_guidance_once.v4':
            delayed.append(True)
            clock.monotonic.return_value = deadline
        return result

    monkeypatch.setattr(json_io, 'serialize_private_json_no_newline', slow)
    with pytest.raises(BlockingIOError):
        store.guidance.append_once(payload, dedupe_key='key', blocking=False, deadline=deadline)
    assert delayed and store.guidance.receipt('key') is None


def test_bounded_replace_permission_error_is_same_object_without_internal_sleep(message, monkeypatch):
    store, payload = message
    target = store.storage.guidance_input_index_path('input')
    original_replace = Path.replace
    error = PermissionError('synthetic projection failure')
    attempts = []

    def replace(path, destination):
        if destination == target:
            attempts.append(path)
            raise error
        return original_replace(path, destination)

    with monkeypatch.context() as m:
        m.setattr(Path, 'replace', replace)
        with pytest.raises(PermissionError) as caught:
            store.guidance.append_once(payload, dedupe_key='key', blocking=False, deadline=time.monotonic() + 60)
    assert caught.value is error and len(attempts) == 1
    partial = store.guidance.receipt('key')
    assert partial is not None and partial.status == 'pending'
    entry = store.guidance.append_once(payload, dedupe_key='key')
    assert entry.guidance_id == partial.entry.guidance_id
    assert store.guidance.receipt_for_input('input')[0].entry.guidance_id == entry.guidance_id
