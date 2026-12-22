"""产品核对、建库和读库头时不另开 SQLite 主库或 -shm。

POSIX 上关闭任一同 inode 描述符，会释放本进程对它的全部记录锁；SQLite 不知道锁没了，别的进程随后可以删 WAL、截短 -shm。
每个用例：本进程先有一条活连接占着锁，再走一遍产品路径，由子进程向内核核对锁还在。
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path

import pytest

from agent_py_agent.tests._sqlite_lock_probe import sqlite_lock_holders

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX record lock 的关闭语义")


def _artifact_locator(root: Path):
    from agent_py_agent.agent.artifacts import registry_locator

    registry_locator.lookup(root, "first")
    return root.joinpath(*registry_locator._PARTS), lambda: registry_locator.lookup(root, "second")


def _token_turn(root: Path):
    from agent_py_agent.agent.memory_archive import tokens

    def finish(turn):
        tokens.append_session_token_usage(root, usage=tokens.TurnTokenUsage(
            session_id="chat", turn_id=turn, input_tokens=1, output_tokens=2, tool_tokens=3, created_at="2026-12-22"))

    finish("first")
    return tokens.token_ledger_dir(root) / "chat.sqlite3", lambda: finish("second")


def _token_export(root: Path):
    from agent_py_agent.agent.memory_archive import tokens

    database, _finish = _token_turn(root)
    return database, lambda: tokens.materialize_session_token_ledger_json(root, "chat")


def _pending_card(root: Path):
    from agent_py_agent.agent.path_access_policy import PRIVATE_INTERACTIONS_OWNER_PARTS
    from agent_py_agent.agent.plugin_host import gateway_pending

    cards = root.joinpath(*PRIVATE_INTERACTIONS_OWNER_PARTS)
    cards.mkdir(parents=True)

    def publish(name):
        gateway_pending.publish_pending_card(cards / name, {
            "kind": "task_credential", "status": "pending", "thread_id": "chat", "expires_at": time.time() + 60})

    publish("first.json")
    return cards / ".plugin-pending" / "index.sqlite3", lambda: publish("second.json")


def _checkpoint_offsets(root: Path):
    from agent_py_agent.agent.conversation.checkpoint_offset_store import CheckpointOffsetStore

    store = CheckpointOffsetStore(root / "checkpoints.jsonl")
    with store.connection():
        pass

    def read():
        with store.connection(write=False):
            pass

    return store.path, read


@pytest.mark.parametrize("product", [_artifact_locator, _token_turn, _token_export, _pending_card, _checkpoint_offsets])
def test_live_locks_survive(tmp_path, product):
    root = tmp_path / "owner"
    root.mkdir(mode=0o700)
    database, run = product(root)
    held = {"main": os.getpid(), "shm": os.getpid()}
    with closing(sqlite3.connect(database, isolation_level=None)) as live:
        # WAL 下一条读过的连接一直占着主库和 -shm 两把锁，写者也不受它阻挡。
        assert live.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        live.execute("SELECT count(*) FROM sqlite_master").fetchone()
        assert sqlite_lock_holders(database) == held
        run()
        assert sqlite_lock_holders(database) == held


def test_read_index_keeps_the_lock_of_another_reader(tmp_path):
    from agent_py_agent.agent.local_storage.owner_read_index import OwnerReadIndex
    from agent_py_agent.tests.test_owner_read_index import PARTS, row, source

    calls = source(tmp_path)
    index = OwnerReadIndex(tmp_path, owner_id="owner")
    view = index.advance("telemetry", PARTS)
    database = tmp_path.joinpath(*index._target(view["source_id"])[1])
    # 这个库只用回滚日志，读事务期间占主库的共享锁。
    with closing(sqlite3.connect(database, isolation_level=None)) as live:
        live.execute("BEGIN")
        live.execute("SELECT count(*) FROM sqlite_master").fetchone()
        held = {"main": os.getpid(), "shm": None}
        assert sqlite_lock_holders(database) == held
        assert index.query(view)["total_count"] == 5
        assert sqlite_lock_holders(database) == held
        with calls.open("a") as stream:
            stream.write(json.dumps(row(5)) + "\n")
        # 有人在读时写不进去，下一轮再来；它也不能动别人的锁。
        assert index.advance("telemetry", PARTS)["reason"] == "sqlite_busy"
        assert sqlite_lock_holders(database) == held
    assert index.query(index.advance("telemetry", PARTS))["total_count"] == 6
