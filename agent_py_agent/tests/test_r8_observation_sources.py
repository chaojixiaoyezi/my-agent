"""观察源工作量必须随请求页/窗口收费，不随终态历史或旧线程数增长。"""
from __future__ import annotations

import pytest

from agent_py_agent.agent.common.json_io import (
    append_private_jsonl_records_unlocked,
    locked_json_path,
)
from agent_py_agent.agent.conversation.store_usage import _thread_model_usage_event
from agent_py_agent.tests.test_decision_audit_controls import _decision_calls


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('MY_AGENT_HOME', str(tmp_path / 'home'))


def test_usage_source_cookie_progresses_across_more_than_64_owners(tmp_path):
    from agent_py_agent.agent.conversation.store import ConversationStore
    sources = []
    for number in range(66):
        store = ConversationStore(tmp_path / str(number) / 'owners' / 'local' / 'main' / 'conversations')
        thread = store.threads.get_or_create({'canonical_user_id': 'isolated', 'channel': 'internal'})
        event = _thread_model_usage_event({'event_id': 'legacy', 'thread_id': thread.thread_id, 'request_id': 'legacy',
            'model_calls': _decision_calls(finished=1, timed_out=0, input_tokens=1), 'now': 1000})
        path = store.model_usage._path(thread.thread_id)
        with locked_json_path(path):
            append_private_jsonl_records_unlocked(path, [event.to_dict()], sort_keys=True)
        sources.append(store)
    remaining = set(range(len(sources)))
    for _ in range(80):
        for number in tuple(remaining):
            report = sources[number].model_usage.prepare_window_sources(limit=1)
            assert report['sources_examined'] <= 1
            if report['coverage'] == 'complete':
                remaining.remove(number)
        if not remaining:
            break
    assert not remaining, 'owner rotation must not repeatedly lose cold inventory progress'


@pytest.mark.parametrize('relative', ['conversations', 'sessions', 'sessions/conversations',
    'workspace/runtime/workspaces/main/conversations'])
def test_usage_projection_and_intents_are_host_readonly(tmp_path, relative):
    from agent_py_agent.agent.path_access_policy import host_state_for_path
    base = tmp_path / 'home'
    owner = base / 'owners/providers/test/users/u'
    path = owner / relative / '.model_usage_sources/pending/uncreated.json'
    assert host_state_for_path(path, base) is not None
