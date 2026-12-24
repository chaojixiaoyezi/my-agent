"""普通最近记录的次序与正常归档后的历史回读。"""
from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from agent_py_agent.agent import run_intent_index as intents
from agent_py_agent.agent.conversation.history_seed import (
    ConversationHistorySource,
    history_source_text_messages,
)
from agent_py_agent.agent.conversation.message_selection import select_message_snapshot
from agent_py_agent.agent.conversation.native_history import (
    iter_provider_history_messages_from_rows,
    provider_history_messages_from_rows,
)
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.tests.kept_helpers import put_kept
from agent_py_agent.tests.test_compact_scoped_checkpoint import build_compact_case
from agent_py_agent.tests.test_transcript_cold_rotation import _commit_rotation


def test_equal_times_keep_the_most_recent_publications_in_reads_and_export(tmp_path):
    owner = tmp_path / 'owners/local/main'
    facts = owner / 'memory_archive/runtime_facts'
    for directory in ('zebra', 'birch', 'alder'):
        payload = {'request_id': directory, 'run_id': directory}
        put_kept(facts / directory / 'task.json', payload, mtime_ns=100)
        intents.update_locator(facts, directory, payload, limit=2, updated_at_ns=100)
    rows, errors = intents.read_locator(facts, limit=2)
    assert not errors
    assert [row['directory'] for row in rows] == ['alder', 'birch']
    (page,) = intents.export_runtime_fact_locators(owner)
    assert json.loads(page.read_text())['entries'] == rows


def test_equal_times_are_stable_when_a_legacy_page_is_adopted(tmp_path):
    owner = tmp_path / 'owners/local/main'
    facts = owner / 'memory_archive/runtime_facts'
    entries = [{'directory': name, 'request_id': name, 'run_id': name, 'updated_at_ns': 51}
               for name in ('alder', 'zebra', 'birch')]
    for entry in entries:
        put_kept(facts / entry['directory'] / 'task.json', entry, mtime_ns=51)
    page = intents._locator_path(facts)
    page.parent.mkdir(parents=True, exist_ok=True)
    page.write_text(json.dumps({'schema_version': 'run_intent_locator.v1', 'entries': entries}))
    rows, errors = intents.read_locator(facts, limit=3)
    assert not errors
    assert rows == entries
    (written,) = intents.export_runtime_fact_locators(owner)
    assert json.loads(written.read_text())['entries'] == entries


def test_cold_old_four_column_page_can_be_read_without_upgrading_it(tmp_path):
    owner = tmp_path / 'owners/local/main'
    owner.mkdir(parents=True)
    db_path = kept_files.db_path_for_root(owner, 'user')
    with closing(sqlite3.connect(db_path)) as old:
        old.execute('CREATE TABLE runtime_fact_locators(directory TEXT PRIMARY KEY, request_id TEXT NOT NULL, '
                    'run_id TEXT NOT NULL, updated_at_ns INTEGER NOT NULL) WITHOUT ROWID')
        old.executemany('INSERT INTO runtime_fact_locators VALUES (?,?,?,?)',
                        [('birch', 'b', 'b', 100), ('zebra', 'z', 'z', 100)])
        old.commit()
    with kept_files.writable_process_scope(False):
        rows, errors = intents._read_db_locator(owner, owner / 'memory_archive/runtime_facts', limit=2)
    assert not errors
    assert [row['directory'] for row in rows] == ['zebra', 'birch']
    with closing(sqlite3.connect(db_path)) as old:
        assert len(old.execute('PRAGMA table_info(runtime_fact_locators)').fetchall()) == 4


@pytest.mark.parametrize("mode", ["text", "native"])
def test_ordinary_archived_history_replays_the_frozen_prefix(tmp_path, monkeypatch, mode):
    case = build_compact_case(tmp_path, monkeypatch)
    thread, messages, _, path = _commit_rotation(case, monkeypatch)
    frozen = select_message_snapshot(case.store.messages, thread.thread_id)
    assert frozen.hot_base > 0 and frozen.through > path.stat().st_size
    case.store.messages.append({'thread_id': thread.thread_id, 'role': 'user', 'content': 'new after selection'})
    expected = tuple(('user', msg.content) for msg in messages)
    if mode == 'text':
        source = ConversationHistorySource(frozen, lambda row, *, current_epoch: row)
        assert history_source_text_messages(source) == expected
    else:
        result = provider_history_messages_from_rows(frozen)
        assert result == tuple({'role': role, 'content': [{'type': 'text', 'text': text}]} for role, text in expected)


def test_closing_hot_replay_after_one_message_closes_its_only_input(tmp_path, monkeypatch):
    case = build_compact_case(tmp_path, monkeypatch)
    for text in ('first', 'second'):
        case.store.messages.append({'thread_id': case.thread_id, 'role': 'user', 'content': text})
    frozen = select_message_snapshot(case.store.messages, case.thread_id)
    opened, closed = [], []
    open_file, close_file = os.open, os.close

    def record(path, flags, *args, **kwargs):
        descriptor = open_file(path, flags, *args, **kwargs)
        if os.fspath(path) == os.fspath(frozen.path):
            opened.append(descriptor)
        return descriptor

    def recorded_close(descriptor):
        if descriptor in opened:
            closed.append(descriptor)
        close_file(descriptor)

    with monkeypatch.context() as probe:
        probe.setattr(os, 'open', record)
        probe.setattr(os, 'close', recorded_close)
        with closing(iter_provider_history_messages_from_rows(frozen)) as stream:
            assert next(stream)['content'] == [{'type': 'text', 'text': 'first'}]
            assert len(opened) == 1 and not closed
        assert closed == opened
