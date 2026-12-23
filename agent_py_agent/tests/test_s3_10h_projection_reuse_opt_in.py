"""S3-10h：自有作用域里复用投影连接，只对声明 reusable 的开启方生效。

S3-10e 让自有作用域里的投影连接改用可跟踪游标的连接类，归还后留在作用域里复用。作用域缓存命中时不再调用开启方的
工厂，工厂里每次借用的工作就被跳过了：
- 观测、插话与 usage 索引的只读快路在工厂里 BEGIN、按 blocking 与期限设 busy_timeout、探 meta。同一作用域里第二次
  快路读不在读事务里，多条 SELECT 各是一个自动提交快照，忙等上限沿用第一次借用的；
- 插话索引的写路径按 blocking 与期限设 busy_timeout；
- 列表投影按调用切换日志模式（projection_page），并保持“打开即进入写事务、首条语句即发现损坏”的合同（打开前的结构错误
  才会走可重建投影的自动恢复）。

锁定：
- 未声明的开启方在自有作用域里每次借用都调用工厂：快路每次借用都在自己的读事务里，busy_timeout 按本次的 blocking；
  插话写路径的 busy_timeout 按本次的 blocking；列表投影每次借用都执行打开；
  （S3-11b 起快路与插话写路径的逐次工作移进 prepare 并已声明，这两条照样成立，复用见 test_s3_11b_prepared_projection_reuse。）
- 声明了的开启方（观测写路径）仍在自有作用域里只用一条物理连接（S3-11a 起可能是先前停放的那条）。
"""
from __future__ import annotations

import sqlite3

import pytest

from agent_py_agent.agent.conversation import ConversationStore
from agent_py_agent.agent.conversation.session_list_index import SessionListIndex
from agent_py_agent.agent.io import sqlite_scope
from agent_py_agent.tests.support.sqlite_lease_assertions import (
    sqlite_cache_room as sqlite_cache_room,
)

pytestmark = pytest.mark.usefixtures("sqlite_cache_room")


def _index(store, kind):
    return store.observations._index if kind == "observation" else store.guidance.ledger.pending_index()


def _query(index, kind):
    return index.pending(20) if kind == "observation" else index.rows("thread", "target", 20, False)[0]


@pytest.mark.parametrize("kind", ["observation", "guidance"])
def test_fast_path_reads_in_one_scope_each_run_their_own_read_transaction(tmp_path, kind):
    store = ConversationStore(tmp_path / "conversations")
    if kind == "observation":
        (store.storage.observations_dir / "seed.jsonl").touch()
    else:
        store.storage.guidance_path("thread", "target").touch()
    index = _index(store, kind)
    assert _query(index, kind) == []
    seen = []
    # 外部连接让 -wal/-shm 留在盘上，快路才走只读连接（与 test_observation_index_read_path 相同）。
    keeper = sqlite3.connect(index.path)
    try:
        keeper.execute("SELECT 1 FROM meta").fetchone()
        with sqlite_scope.sqlite_connection_scope(True):
            for blocking in (True, False, True):
                with index._read_connection(blocking=blocking) as conn:
                    assert conn is not None
                    seen.append((conn.in_transaction, conn.execute("PRAGMA busy_timeout").fetchone()[0]))
    finally:
        keeper.close()
    assert seen == [(True, 5000), (True, 0), (True, 5000)], "每次快路借用都在自己的读事务里，忙等上限按本次 blocking"


def test_guidance_write_borrows_keep_their_own_busy_timeout(tmp_path):
    index = _index(ConversationStore(tmp_path / "conversations"), "guidance")
    assert _query(index, "guidance") == []
    seen = []
    with sqlite_scope.sqlite_connection_scope(True):
        for blocking in (True, False, True):
            with index._connection(blocking=blocking) as conn:
                seen.append(conn.execute("PRAGMA busy_timeout").fetchone()[0])
    assert seen == [5000, 0, 5000]


def test_list_projection_opens_on_every_borrow_in_one_scope(tmp_path, monkeypatch):
    root = tmp_path / "threads"
    root.mkdir()
    index = SessionListIndex(root, kind="thread", reader=lambda path: ({}, None))
    opened = []
    original = SessionListIndex._open_projection

    def counting(self, **kwargs):
        opened.append(kwargs.get("projection_page", False))
        return original(self, **kwargs)

    monkeypatch.setattr(SessionListIndex, "_open_projection", counting)
    with sqlite_scope.sqlite_connection_scope(True):
        for page in (False, False, True):
            with index._connection(projection_page=page) as conn:
                conn.execute("SELECT 1").fetchone()
    assert opened == [False, False, True], "列表投影每次借用都执行打开（日志模式与打开即写事务的合同）"


def test_declared_opener_still_reuses_one_connection_per_scope(tmp_path, monkeypatch):
    index = ConversationStore(tmp_path / "conversations").observations._index
    assert index.pending(20) == []
    connects = []
    real_connect = sqlite3.connect

    def counting(*args, **kwargs):
        connects.append(str(args[0]))
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", counting)
    physical = set()
    with sqlite_scope.sqlite_connection_scope(True):
        for _ in range(3):
            with index._connection() as conn:
                conn.execute("SELECT 1 FROM meta").fetchone()
                physical.add(id(object.__getattribute__(conn, "_target")))
    # S3-11a：pending() 归还时停放的连接可被这里借出，所以作用域里至多新开一条；三次借用用的是同一条物理连接。
    assert len([address for address in connects if index.path.name in address]) <= 1
    assert len(physical) == 1
