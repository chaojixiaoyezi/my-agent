"""An inherited, healthy offsets index and a new ledger have different setup contracts."""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing

import pytest

from agent_py_agent.agent.common.cache_freshness import cache_stat_signature
from agent_py_agent.agent.conversation import compact_checkpoint_scan as scan
from agent_py_agent.agent.conversation.checkpoint_offset_store import (
    CheckpointOffsetStore,
    validator_identity,
)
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


def _legacy_index(path):
    """Seed only this new test ledger, using 575d517ac's retained writer components."""
    store = CheckpointOffsetStore(path)
    assert not any(p.exists() for p in _files(path))
    # The original writer opened the ledger and a scoped writable store, scanned this
    # same FD, rechecked its stamp, then published. The store creates its real generation lock.
    with path.open('rb', buffering=0) as handle, store.connection(write=True) as conn:
        stamp = cache_stat_signature(os.fstat(handle.fileno()))
        index = scan._scan_index(handle, stamp, None, validate, conn)
        assert cache_stat_signature(os.fstat(handle.fileno())) == stamp
        store.publish(conn, index, validate)


def _files(path):
    db = CheckpointOffsetStore(path).path
    return db, db.with_name(db.name + '.generation.lock')


def _snapshot(path):
    db, lock = _files(path)
    assert db.is_file() and lock.is_file(), 'legacy fixture must supply both index and generation lock'
    # Independent, non-creating observation of what has actually been committed.
    with closing(sqlite3.connect(db.as_uri() + '?mode=ro', uri=True)) as conn:
        ids = [r[0] for r in conn.execute('SELECT identity FROM offsets ORDER BY offset')]
        metadata = json.loads(conn.execute("SELECT value FROM metadata WHERE key='snapshot'").fetchone()[0])
    return ids, metadata


def _keys(rows):
    return [row['checkpoint_id'] for row in rows]


def _assert_current(path, rows):
    ids, meta = _snapshot(path)
    assert ids == _keys(rows)
    assert meta['schema'] == 1 and meta['validator'] == validator_identity(validate)
    assert meta['stamp'] == list(cache_stat_signature(path.stat()))
    assert meta['resume'] == path.stat().st_size


def _assert_lookup(lookup, rows):
    assert [lookup(key) for key in _keys(rows)] == rows
    assert lookup('absent') is None


_COLD_READ = """\
import json, sys
from pathlib import Path
from unittest.mock import patch
from agent_py_agent.agent.conversation.checkpoint_offset_store import CheckpointOffsetStore as Store
from agent_py_agent.agent.conversation.compact_checkpoint import _validate_hot_checkpoint_row as validate
from agent_py_agent.agent.conversation.compact_checkpoint_scan import checkpoint_row_lookup
with patch.object(Store, 'connection', autospec=True, side_effect=Store.connection) as opened, \\
        patch.object(Store, 'lookup', wraps=Store.lookup) as indexed:
    with checkpoint_row_lookup(Path(sys.argv[1]), validator=validate) as lookup:
        rows = [lookup(key) for key in sys.argv[2:]]
print(json.dumps([rows, [c.kwargs['write'] for c in opened.call_args_list],
                  [c.args[1] for c in indexed.call_args_list]]))
"""


def test_inherited_index_used_by_fresh_read_only_process(ledger):
    path, rows = ledger
    _legacy_index(path)
    _assert_current(path, rows)
    db, _lock = _files(path)
    before, mtime = _snapshot(path), db.stat().st_mtime_ns
    keys = [*_keys(rows), 'absent']
    child = subprocess.run([sys.executable, '-X', 'gil=0', '-c', _COLD_READ, str(path), *keys],
                           capture_output=True, text=True, timeout=90)
    assert child.returncode == 0, child.stderr
    assert json.loads(child.stdout) == [[*rows, None], [False], keys]
    assert _snapshot(path) == before and db.stat().st_mtime_ns == mtime


def test_inherited_index_adopts_normal_append_only_on_publication(ledger):
    path, rows = ledger
    _legacy_index(path)
    _assert_current(path, rows)
    before = _snapshot(path)
    files = _files(path)
    identities = [(p.stat().st_dev, p.stat().st_ino) for p in files]
    extra = _row(3)
    with path.open('ab') as handle:
        _write_rows(handle, [extra])
    expected = [*rows, extra]
    with scan.checkpoint_row_lookup(path, validator=validate) as lookup:
        _assert_lookup(lookup, expected)
    assert _snapshot(path) == before
    for _ in range(2):
        with scan.checkpoint_row_lookup(path, validator=validate, publish_projection=True) as lookup:
            _assert_lookup(lookup, expected)
        _assert_current(path, expected)
    assert [(p.stat().st_dev, p.stat().st_ino) for p in files] == identities


def test_new_ledger_reopens_without_creating_index_family(ledger):
    path, rows = ledger
    for publish in (True, False):
        with scan.checkpoint_row_lookup(path, validator=validate, publish_projection=publish) as lookup:
            _assert_lookup(lookup, rows)
            assert set(path.parent.iterdir()) == {path}
        assert set(path.parent.iterdir()) == {path}
