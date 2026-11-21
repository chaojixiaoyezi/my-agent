"""真实 SQLite 事务与目录 FD 的数据源回归。"""

import os
import sqlite3
import subprocess
import sys
from contextlib import closing

import pytest

from agent_py_agent.agent.assets import datasource_store

pytestmark = pytest.mark.skipif(os.name != 'posix', reason='需要 POSIX 文件锁与目录 FD')


_INCREMENT = """
import sqlite3
import sys
from contextlib import closing

with closing(sqlite3.connect(sys.argv[1], timeout=0)) as conn:
    try:
        conn.execute('BEGIN IMMEDIATE')
        value = conn.execute('SELECT value FROM counter').fetchone()[0]
        conn.execute('UPDATE counter SET value = ?', (value + 1,))
        conn.commit()
    except sqlite3.OperationalError as exc:
        if exc.sqlite_errorcode != sqlite3.SQLITE_BUSY:
            raise
        print(exc.sqlite_errorname)
    else:
        print('SQLITE_OK')
"""


@pytest.fixture
def counter(tmp_path):
    path = tmp_path.resolve() / 'counter.sqlite'
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute('PRAGMA journal_mode=DELETE').fetchone() == ('delete',)
        conn.execute('CREATE TABLE counter(value INTEGER NOT NULL)')
        conn.execute('INSERT INTO counter VALUES (0)')
        conn.commit()
    return datasource_store.DatasourceConnectionSpec('counter', 'sqlite', 'Counter', database_path=str(path))


def _independent_increment(spec):
    result = subprocess.run(
        [sys.executable, '-c', _INCREMENT, spec.database_path],
        check=True, capture_output=True, text=True, timeout=15,
    )
    return result.stdout.strip()


def test_read_only_open_preserves_reserved_lock(counter):
    with closing(datasource_store.open_sqlite(counter)) as writer:
        writer.execute('BEGIN IMMEDIATE')
        assert _independent_increment(counter) == 'SQLITE_BUSY'
        with closing(datasource_store.open_sqlite(counter, read_only=True)) as reader:
            assert reader.execute('SELECT value FROM counter').fetchone() == (0,)
            assert _independent_increment(counter) == 'SQLITE_BUSY'
        assert writer.in_transaction
        assert _independent_increment(counter) == 'SQLITE_BUSY'
        writer.rollback()
    assert _independent_increment(counter) == 'SQLITE_OK'


def test_interleaved_increments_keep_both_updates(counter):
    with closing(datasource_store.open_sqlite(counter)) as first:
        first.execute('BEGIN IMMEDIATE')
        value = first.execute('SELECT value FROM counter').fetchone()[0]
        with closing(datasource_store.open_sqlite(counter, read_only=True)):
            pass
        second = _independent_increment(counter)
        first.execute('UPDATE counter SET value = ?', (value + 1,))
        first.commit()
    if second == 'SQLITE_BUSY':
        assert _independent_increment(counter) == 'SQLITE_OK'
    else:
        assert second == 'SQLITE_OK'
    with closing(datasource_store.open_sqlite(counter, read_only=True)) as reader:
        assert reader.execute('SELECT value FROM counter').fetchone() == (2,)


@pytest.mark.parametrize('kind', ['symlink', 'hardlink', 'directory'])
def test_unsafe_leaf_is_rejected_before_sqlite(counter, monkeypatch, kind):
    path = counter.database_path
    original = path + '.original'
    os.rename(path, original)
    if kind == 'symlink':
        os.symlink(original, path)
    elif kind == 'hardlink':
        os.link(original, path)
    else:
        os.mkdir(path)

    def forbid_connect(*args, **kwargs):
        pytest.fail('unsafe directory entry reached SQLite')

    monkeypatch.setattr(sqlite3, 'connect', forbid_connect)
    with pytest.raises(OSError, match='DATASOURCE_UNSAFE_DATABASE_PATH'):
        datasource_store.open_sqlite(counter, read_only=True)
