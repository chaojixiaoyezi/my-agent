"""新账本反复打开也不生成偏移库。"""
from __future__ import annotations

import hashlib
import json

import pytest

from agent_py_agent.agent.conversation import compact_checkpoint_scan as scan
from agent_py_agent.agent.conversation.compact_checkpoint import (
    _validate_hot_checkpoint_row as validate,
)


def _row(n):
    summary = f'Synthetic summary {n}'
    return {
        'schema': 'conversation_compact_checkpoint.v1', 'thread_id': 'fixture', 'generation': n,
        'checkpoint_id': f'cp-{n}', 'previous_checkpoint_id': f'cp-{n - 1}' if n > 1 else '',
        'summary': summary, 'summary_sha256': hashlib.sha256(summary.encode()).hexdigest(),
    }


def _write_rows(handle, rows):
    for row in rows:
        handle.write((json.dumps(row, sort_keys=True) + '\n').encode())


@pytest.fixture(params=('local/main', 'providers/feishu/users/fixture'), ids=('local', 'feishu'))
def ledger(tmp_path, request):
    path = tmp_path / 'owners' / request.param / 'compact' / 'conversations' / 'fixture.jsonl'
    path.parent.mkdir(parents=True)
    rows = [_row(1), _row(2)]
    with path.open('xb') as handle:
        _write_rows(handle, rows)
    return path, rows


def _keys(rows):
    return [row['checkpoint_id'] for row in rows]


def _assert_lookup(lookup, rows):
    assert [lookup(key) for key in _keys(rows)] == rows
    assert lookup('absent') is None


def test_new_ledger_reopens_without_creating_index_family(ledger):
    path, rows = ledger
    for _ in range(2):
        with scan.checkpoint_row_lookup(path, validator=validate) as lookup:
            _assert_lookup(lookup, rows)
            assert set(path.parent.iterdir()) == {path}
        assert set(path.parent.iterdir()) == {path}
