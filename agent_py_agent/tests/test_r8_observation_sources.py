"""观察源工作量必须随请求页/窗口收费，不随终态历史或旧线程数增长。"""
from __future__ import annotations

import json
import threading
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common.json_io import (
    append_private_jsonl_records_unlocked,
    locked_json_path,
)
from agent_py_agent.agent.conversation.business_access import BusinessError
from agent_py_agent.agent.conversation.store_usage import _thread_model_usage_event
from agent_py_agent.agent.conversation.usage_index import UsageIndex
from agent_py_agent.tests import test_mega_business_api_actions as business_actions
from agent_py_agent.tests.test_decision_audit_controls import _decision_calls

background_http = business_actions.background_http


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('MY_AGENT_HOME', str(tmp_path / 'home'))


def _attempt_history(case, count):
    with case.runtime._runtime_connection() as conn:
        template = dict(conn.execute('SELECT * FROM agent_attempts WHERE attempt_id=?', (case.root['attempt_id'],)).fetchone())
        columns = list(template)
        rows = []
        for number in range(count):
            row = dict(template, attempt_id=f'r8-attempt-{number:08}', attempt_generation=number + 10)
            rows.append(tuple(row[key] for key in columns))
        conn.executemany('INSERT INTO agent_attempts(' + ','.join(columns) + ') VALUES(' + ','.join('?' for _ in columns) + ')', rows)
        conn.commit()
        return conn.execute('SELECT max(rowid) FROM agent_attempts').fetchone()[0]


@contextmanager
def _sql_work(repo, monkeypatch):
    total = [0]
    original = repo._runtime_connection
    @contextmanager
    def measured():
        with original() as conn:
            def tick():
                total[0] += 1
                return 0
            conn.set_progress_handler(tick, 1)
            try:
                yield conn
            finally:
                conn.set_progress_handler(None, 0)
    with monkeypatch.context() as patch:
        patch.setattr(repo, '_runtime_connection', measured)
        yield total






def _legacy_usage(case, count, *, stamp=1000):
    store = case.store.model_usage
    rows = [_thread_model_usage_event({'event_id': f'r8-usage-{number}', 'thread_id': case.task.target_thread_id,
            'request_id': f'r8-request-{number}', 'run_id': 'root-run', 'task_id': case.task.task_id,
            'source': 'test', 'model_calls': _decision_calls(finished=1, timed_out=0, input_tokens=1),
            'now': stamp}) for number in range(count)]
    path = store._path(case.task.target_thread_id)
    with locked_json_path(path):
        append_private_jsonl_records_unlocked(path, [row.to_dict() for row in rows], sort_keys=True)
    return rows


def _finish_prepare(store, *, limit=4, maximum=1024):
    # 本进程的来源投影排空者也是维护参与者；先等它退役，随后的有界维护与断言不与它并发。
    assert store.wait_window_sources(5)
    reports = []
    for _ in range(maximum):
        report = store.prepare_window_sources(limit=limit)
        assert report['sources_examined'] <= limit
        reports.append(report)
        if report['coverage'] == 'complete':
            return reports
    pytest.fail('usage source projection did not converge under bounded maintenance')










def _append_in_child(root, thread_id, arrived, release):
    from agent_py_agent.agent.conversation.store import ConversationStore
    store = ConversationStore(Path(root))
    usage = store.model_usage
    original = usage._refresh_usage_source
    def paused(identifier, before, token, *writer_stamp):
        arrived.set()
        if not release.wait(10):
            raise RuntimeError('parent did not release usage writer')
        return original(identifier, before, token, *writer_stamp)
    usage._refresh_usage_source = paused
    usage.append_once({'event_id': 'child-event', 'thread_id': thread_id, 'request_id': 'child-request',
                       'model_calls': _decision_calls(finished=1, timed_out=0, input_tokens=1), 'now': 2000})




def test_usage_source_cookie_progresses_across_more_than_64_owners(tmp_path):
    from agent_py_agent.agent.conversation.store import ConversationStore
    sources = []
    for number in range(66):
        store = ConversationStore(tmp_path / 'home' / 'owners' / 'providers' / 'test' / 'users' / f'u{number}' / 'conversations')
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






@pytest.mark.parametrize('kind', ['events', 'sources'])
def test_usage_factory_close_failure_keeps_primary_and_unclosed_proof(tmp_path, monkeypatch, kind):
    import sqlite3

    from agent_py_agent.agent.conversation import usage_index, usage_sources
    primary = sqlite3.DatabaseError('factory schema failure')
    cleanup = OSError('close not proved')
    original = sqlite3.connect
    opened = []
    class Connection(sqlite3.Connection):
        def execute(self, *_args, **_kwargs):
            raise primary
        def close(self):
            raise cleanup
    def connect(*_args, **_kwargs):
        connection = original(':memory:', factory=Connection)
        opened.append(connection)
        return connection
    module = usage_index if kind == 'events' else usage_sources
    instance = (usage_index.UsageIndex(tmp_path / 'usage/thread.jsonl', 'thread') if kind == 'events'
                else usage_sources.UsageSourceIndex(tmp_path / 'model_usage'))
    instance.path.parent.mkdir(parents=True, exist_ok=True)
    instance.path.touch()
    monkeypatch.setattr(module.sqlite3, 'connect', connect)
    try:
        with pytest.raises(sqlite3.DatabaseError) as caught:
            instance._open()
        assert caught.value is primary and primary.sqlite_cleanup_error is cleanup
        assert primary.sqlite_unclosed_factory_connection is opened[0]
    finally:
        for connection in opened:
            sqlite3.Connection.close(connection)


def test_usage_projection_rebuild_proof_requires_existing_canonical_directory(tmp_path):
    import os

    from agent_py_agent.agent.conversation.usage_sources import UsageSourceIndex
    directory = tmp_path / 'model_usage'
    index = UsageSourceIndex(directory)
    assert index._projection_rebuild_proof() is None
    directory.mkdir()
    before = index._projection_rebuild_proof()
    assert before['directory'] and before['archive'] is None
    (directory / 'canonical.jsonl').write_text('record')
    # 同一 Linux 文件系统时间刻度内 mkdir/write 可能保留相同目录时间；
    # 此证明只准许从现存 canonical 重建空投影，随后仍须 prepare；
    # 它不保证辨认每次叶内容更新。这里显式推进测试中的结构化来源快照。
    os.utime(directory, ns=(directory.stat().st_atime_ns, before['directory'][2] + 2_000_000_000))
    assert index._projection_rebuild_proof() != before


def test_usage_projection_rebuild_proof_rejects_replaced_directory_with_same_mtime(tmp_path):
    import os

    from agent_py_agent.agent.conversation.usage_sources import UsageSourceIndex
    directory = tmp_path / 'model_usage'
    directory.mkdir()
    index = UsageSourceIndex(directory)
    before = index._projection_rebuild_proof()
    # 保留旧目录的 inode，排除文件系统立即复用 inode 对本断言的干扰。
    directory.rename(tmp_path / 'removed_model_usage')
    assert index._projection_rebuild_proof() is None
    directory.mkdir()
    os.utime(directory, ns=(directory.stat().st_atime_ns, before['directory'][2]))
    after = index._projection_rebuild_proof()
    assert after['directory'][2] == before['directory'][2]
    assert after['directory'][:2] != before['directory'][:2]
    assert after != before


def test_usage_rebuild_proof_retains_cold_manifest_when_active_leaf_is_deleted(tmp_path):
    from agent_py_agent.agent.conversation.thread_ledger_segments import archive_dir_for
    active = tmp_path / 'model_usage/thread.jsonl'
    index = UsageIndex(active, 'thread')
    assert index._projection_rebuild_proof() is None
    archive = archive_dir_for(active)
    archive.mkdir(parents=True)
    (archive / 'manifest.json').write_text('{}')
    proof = index._projection_rebuild_proof()
    assert proof['active'] is None and proof['archive'][1] is not None
