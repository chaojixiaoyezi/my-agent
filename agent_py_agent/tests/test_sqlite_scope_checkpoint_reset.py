"""S2-8：作用域连接归还不做 checkpoint，读者停在最新帧时写连接照常复用；WAL 交给 SQLite 自动检查点与维护连接。

旧帧不会重放到替换库：换库路径（salvage 发布、投影恢复）先取代次 EX——EX 先退役本进程闲置连接、
任何仍持 SH 的连接都让它失败——再在排空证明下删 -wal/-shm 后换名。
"""

import sqlite3

from agent_py_agent.agent.io.sqlite_scope import sqlite_connection_scope
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.runtime_db.schema import RuntimeWriteFence
from agent_py_agent.tests.support import sqlite_lease_assertions


# RuntimeDB 写借用外包 RuntimeWriteFence；租期与物理连接身份观察取栅栏内层借用。
def _lease_layer(conn):
    return conn._connection if isinstance(conn, RuntimeWriteFence) else conn


def assert_reused_lease(current, previous):
    sqlite_lease_assertions.assert_reused_lease(_lease_layer(current), _lease_layer(previous))


def test_return_runs_no_checkpoint_and_keeps_business_busy_timeout(tmp_path):
    path = tmp_path / 'reset.db'
    with sqlite_connection_scope(True):
        repo = RuntimeRepository(path)
        statements = []
        with repo._runtime_connection() as writer:
            writer.set_trace_callback(statements.append)
            writer.execute("INSERT INTO metadata VALUES('saved', 'new')")
            writer.commit()
        assert not [statement for statement in statements if 'wal_checkpoint' in statement or 'busy_timeout' in statement]
        assert path.with_name('reset.db-wal').stat().st_size > 0
        with repo._runtime_connection() as next_borrow:
            assert_reused_lease(next_borrow, writer)
            assert next_borrow.execute('PRAGMA busy_timeout').fetchone()[0] == 30000
            assert next_borrow.execute("SELECT value FROM metadata WHERE key='saved'").fetchone()[0] == 'new'


def test_reader_at_latest_frame_no_longer_retires_the_writer(tmp_path):
    path = tmp_path / 'reader.db'
    repo = RuntimeRepository(path)
    reader = sqlite3.connect(path)
    try:
        with sqlite_connection_scope(True):
            with repo._runtime_connection() as writer:
                # RuntimeDB 借用拒绝隐式提交脚本；建表与写入经代际栅栏后显式提交，读者随后停在最新帧。
                writer.execute('CREATE TABLE latest_rows(value)')
                writer.execute('INSERT INTO latest_rows VALUES(1),(2),(3)')
                writer.commit()
                cursor = reader.execute('SELECT value FROM latest_rows ORDER BY value')
                assert cursor.fetchone()[0] == 1
            with repo._runtime_connection() as again:
                assert_reused_lease(again, writer)
                again.execute('INSERT INTO latest_rows VALUES(4)')
                again.commit()
            # 读者的快照不受后来提交影响。
            assert [row[0] for row in cursor.fetchall()] == [2, 3]
            cursor.close()
    finally:
        reader.close()
    with repo._runtime_connection() as final:
        assert [row[0] for row in final.execute('SELECT value FROM latest_rows ORDER BY value')] == [1, 2, 3, 4]
