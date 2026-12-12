"""验证工作流提交代次、状态页与正式 SDK 的真实运行时合同。"""
import sqlite3
from contextlib import closing

import pytest

from agent_py_agent import runtime_sdk
from agent_py_agent.agent.assets.datasource_store import DatasourceStore
from agent_py_agent.agent.assets.descriptor import DataSourceSpec
from agent_py_agent.agent.workflows.datasource_runtime import bind_runtime_datasources


@pytest.fixture
def datasource(tmp_path):
    store = DatasourceStore(tmp_path / 'owner')
    store.owner_home.mkdir()
    path = store.owner_home / 'values.sqlite3'
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute('CREATE TABLE data(id INTEGER PRIMARY KEY, value BLOB)')
        conn.executemany('INSERT INTO data VALUES (?,?)', ((i, b'a' * 300) for i in range(1500)))
    store.save_datasource({'datasource_id': 'data', 'kind': 'sqlite', 'title': '数据', 'database_path': str(path)})
    return store, path


def test_sdk_pages_bound_bytes_and_release_reader_after_early_close(datasource):
    store, path = datasource
    spec = DataSourceSpec('data', 'sqlite', query_scope={'access': 'read_write'})
    with bind_runtime_datasources(store, [spec]):
        assert runtime_sdk.query_sql('data', 'SELECT id FROM data WHERE id=?', [1]) == [{'id': 1}]
        with runtime_sdk.query_sql_pages('data', 'SELECT * FROM data ORDER BY id', max_rows=5, max_bytes=1000) as pages:
            page = next(pages)
            assert [row['id'] for row in page.rows] == [0, 1, 2] and page.bytes_read <= 1000
            assert [row['id'] for row in next(pages).rows] == [3, 4, 5]
        with pytest.raises(StopIteration):
            next(pages)
        with closing(sqlite3.connect(path, timeout=0)) as writer, writer:
            writer.execute('BEGIN EXCLUSIVE')
            writer.execute('DELETE FROM data WHERE id=0')
        with pytest.raises(PermissionError, match='READ_ONLY'):
            with runtime_sdk.query_sql_pages('data', 'DELETE FROM data'):
                pytest.fail('分页入口不能写入')


def test_sdk_one_shot_overflow_rollback_and_readonly_continuation(datasource):
    store, path = datasource
    read = DataSourceSpec('data', 'sqlite', query_scope={'access': 'read'})
    write = DataSourceSpec('data', 'sqlite', query_scope={'access': 'read_write'})
    with bind_runtime_datasources(store, [read]):
        with pytest.raises(runtime_sdk.SqlQueryLimitExceeded) as error:
            runtime_sdk.query_sql('data', 'SELECT id FROM data ORDER BY id')
        assert error.value.reason == 'rows' and error.value.continuation['method'] == 'query_sql_pages'
        with runtime_sdk.query_sql_pages('data', 'SELECT id FROM data ORDER BY id') as pages:
            assert sum(len(page.rows) for page in pages) == 1500
        with pytest.raises(runtime_sdk.SqlQueryLimitExceeded, match='row_bytes'):
            with runtime_sdk.query_sql_pages('data', 'SELECT value FROM data', max_bytes=100) as pages:
                next(pages)
    with bind_runtime_datasources(store, [write]):
        with pytest.raises(runtime_sdk.SqlQueryLimitExceeded) as reader_error:
            runtime_sdk.query_sql('data', 'SELECT id FROM data ORDER BY id')
        assert reader_error.value.continuation['method'] == 'query_sql_pages'
        with pytest.raises(runtime_sdk.SqlQueryLimitExceeded) as error:
            runtime_sdk.query_sql('data', "UPDATE data SET value=X'02' RETURNING id")
        assert error.value.outcome == 'rolled_back'
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute('SELECT count(*) FROM data WHERE length(value)=300').fetchone() == (1500,)

def test_sdk_page_deadline_interrupts_sql_and_connection_closes(datasource):
    store, path = datasource
    spec = DataSourceSpec('data', 'sqlite', query_scope={'access': 'read'})
    sql = ('WITH RECURSIVE seq(n) AS (VALUES(1) UNION ALL SELECT n+1 FROM seq WHERE n<100000000) '
           'SELECT sum(n) FROM seq')
    with bind_runtime_datasources(store, [spec]):
        with pytest.raises(runtime_sdk.SqlQueryLimitExceeded, match='timeout'):
            with runtime_sdk.query_sql_pages('data', sql, timeout=0.01) as pages:
                next(pages)
        assert runtime_sdk.query_sql('data', 'SELECT id FROM data WHERE id=1') == [{'id': 1}]
    with closing(sqlite3.connect(path, timeout=0)) as conn:
        conn.execute('BEGIN EXCLUSIVE')
