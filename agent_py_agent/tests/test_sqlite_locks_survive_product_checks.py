"""产品核对、建库和读库头时不另开 SQLite 主库或 -shm。

POSIX 上关闭任一同 inode 描述符，会释放本进程对它的全部记录锁；SQLite 不知道锁没了，别的进程随后可以删 WAL、截短 -shm。
每个用例：本进程先有一条活连接占着锁，再走一遍产品路径，由子进程向内核核对锁还在。
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import sys
import threading
import time
from contextlib import closing
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.tests._sqlite_lock_probe import sqlite_lock_holders

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX record lock 的关闭语义")


def _artifact_locator(root: Path):
    from agent_py_agent.agent.artifacts import registry_locator

    def check():
        with registry_locator.connection(root) as db:
            db.execute("SELECT 1 FROM refs LIMIT 1").fetchone()

    check()
    return root.joinpath(*registry_locator._PARTS), check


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


def _plugin_memory(root: Path):
    """插件每次查记忆，都要核对永久删除账前后还是同一份。"""
    from agent_py_agent.agent.memory_store.generation_manifest import MemoryGenerationStore
    from agent_py_agent.agent.memory_store.jsonl import JsonlMemory
    from agent_py_agent.agent.plugin_host.memory import _formal_records
    from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home
    from agent_py_agent.tests.test_plugin_host_v2_observations import memory_row, put_memories

    home = resolve_owner_home(root, OwnerIdentity.local_main())
    put_memories(home, [memory_row("forgotten", "旧"), memory_row("kept", "新", created_at=2.0)])
    JsonlMemory(home.long_term_jsonl).remove("forgotten", expected_version=1)

    def read():
        records, _digest, errors = _formal_records(SimpleNamespace(owner_home=home))
        assert ([row.entry_id for row in records], errors) == (["kept"], [])

    return MemoryGenerationStore(home.long_term_jsonl).tombstones.index.path, read


@pytest.mark.parametrize("product", [
    _artifact_locator, _token_turn, _token_export, _pending_card, _checkpoint_offsets, _plugin_memory])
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


def test_planning_a_conversation_cleanup_keeps_the_locks_of_its_reader(tmp_path):
    from agent_py_agent.agent.conversation.immutable_node_store import ImmutableNodeStore
    from agent_py_agent.agent.memory_store.retention_scan import (
        paths_fingerprint,
        valid_fingerprint,
    )

    store = ImmutableNodeStore(tmp_path, ("archive", "chat", "index"))
    with store.connection(write=True):
        pass
    family = tuple(store.path.with_name(store.path.name + suffix) for suffix in ("", "-wal", "-shm"))
    with closing(sqlite3.connect(store.path, isolation_level=None)) as reader:
        reader.execute("SELECT count(*) FROM nodes").fetchone()
        held = {"main": os.getpid(), "shm": os.getpid()}
        assert sqlite_lock_holders(store.path) == held
        assert valid_fingerprint(paths_fingerprint(family))
        assert sqlite_lock_holders(store.path) == held


def test_content_digest_under_the_replacement_gate_keeps_the_gate(tmp_path):
    from agent_py_agent.agent.io.sqlite_probe import sqlite_connections_locked_out
    from agent_py_agent.agent.memory_store.retention_scan import file_fingerprint

    database = tmp_path / ".chat-usage.sqlite3"
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("CREATE TABLE usage(body TEXT)")
        db.executemany("INSERT INTO usage VALUES (?)", [("x" * 3000,)] * 50)
    content = hashlib.sha256(database.read_bytes()).hexdigest()
    with sqlite_connections_locked_out(database):
        assert sqlite_lock_holders(database)["main"] == os.getpid()
        assert file_fingerprint(database) == content
        assert sqlite_lock_holders(database)["main"] == os.getpid()
    # 搬进回收站以后没有人会连它，自己打开读出的是同一份摘要。
    assert file_fingerprint(database.rename(tmp_path / "trashed.sqlite3")) == content


@pytest.mark.parametrize("suffix", ["", "-shm"])
def test_file_tools_answer_about_a_live_database_without_opening_it(tmp_path, monkeypatch, suffix):
    from agent_py_agent.agent.tooling import _filesystem_search as search
    from agent_py_agent.agent.tooling._filesystem_read import ReadFileTool, execute_read_file

    database = tmp_path / "cache" / "owner_read_index.sqlite3"
    database.parent.mkdir()
    notes = tmp_path / "notes.db"
    notes.write_text("facts are plain text here\n", encoding="utf-8")
    reader = search.SearchTextTool(tmp_path, max_matches=20)
    file_reader = ReadFileTool(tmp_path, max_chars=4096)
    monkeypatch.setattr(search.shutil, "which", lambda name: None)  # 没装 rg 的机器逐个文件自己读
    with closing(sqlite3.connect(database, isolation_level=None)) as live:
        live.execute("PRAGMA journal_mode=WAL")
        live.execute("CREATE TABLE facts(value TEXT)")
        live.execute("SELECT count(*) FROM facts").fetchone()
        held = {"main": os.getpid(), "shm": os.getpid()}
        assert sqlite_lock_holders(database) == held
        answer = execute_read_file(file_reader, {"path": f"cache/{database.name}{suffix}"}, 1000)
        assert (answer.ok, answer.error_code) == (False, "BINARY_CONTENT")
        assert sqlite_lock_holders(database) == held
        found = reader.execute({"query": "facts", "path": "cache"})
        assert "source_decode_error" in found.output
        assert sqlite_lock_holders(database) == held
    # 名字像库、内容是文本的文件照旧能读、能搜。
    assert execute_read_file(file_reader, {"path": "notes.db"}, 1000).ok
    assert "notes.db" in reader.execute({"query": "facts", "path": "notes.db"}).output


def test_plugin_import_takes_a_database_from_the_folder_without_opening_it(tmp_path):
    """用户给错目录时，来源里可能正是宿主自己连着的库。"""
    from agent_py_agent.agent.capability.external_plugin_import import (
        ExternalImportRequest,
        import_claude_plugin,
    )
    from agent_py_agent.tests.test_cpack_w4_import_synthesis import members

    database = tmp_path / "pack" / "data" / "facts.sqlite3"
    database.parent.mkdir(parents=True)
    database.with_name("notes.db").write_text("plain text\n", encoding="utf-8")
    with closing(sqlite3.connect(database, isolation_level=None)) as live:
        live.execute("PRAGMA journal_mode=WAL")
        live.execute("CREATE TABLE facts(value TEXT)")
        live.execute("PRAGMA wal_checkpoint")
        live.execute("SELECT count(*) FROM facts").fetchone()
        held = {"main": os.getpid(), "shm": os.getpid()}
        assert sqlite_lock_holders(database) == held
        result = import_claude_plugin(ExternalImportRequest(tmp_path / "pack"))
        assert sqlite_lock_holders(database) == held
    taken = members(result)
    assert taken["data/facts.sqlite3"] == database.read_bytes()
    assert taken["data/notes.db"] == b"plain text\n"
    # 共享内存只属于正连着的进程：不进包，回执里写明。
    assert "data/facts.sqlite3-wal" in taken and "data/facts.sqlite3-shm" not in taken
    assert [(row["source_path"], row["status"]) for row in result.receipt["components"]
            if row["code"] == "database_shared_memory_ignored"] == [("data/facts.sqlite3-shm", "ignored")]


def _exclusive_generation(database):
    from agent_py_agent.agent.runtime_db.recovery_guard import runtime_db_generation_guard

    return runtime_db_generation_guard(database, exclusive=True, create_intent=False)


def _replacement_gate(database):
    from agent_py_agent.agent.io.sqlite_probe import sqlite_connections_locked_out

    return sqlite_connections_locked_out(database)


@pytest.mark.parametrize("gate", [_exclusive_generation, _replacement_gate])
def test_no_short_reader_can_slip_in_while_a_database_is_being_replaced(tmp_path, gate):
    """不取代次锁的短读在换库期间打开，它的锁会随换库方关描述符一起消失；所以那段时间不让它打开。"""
    from agent_py_agent.agent.io.sqlite_pool import open_budgeted_sqlite
    from agent_py_agent.agent.runtime_db.recovery_guard import RuntimeDatabaseDeferred

    database = tmp_path / "runtime.db"
    with closing(sqlite3.connect(database, isolation_level=None)) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("CREATE TABLE facts(value TEXT)")
    readers, refused, entered, leave = [], [], threading.Event(), threading.Event()

    def read():
        assert entered.wait(10)
        try:
            reader = open_budgeted_sqlite(database, timeout=0, check_same_thread=False)
            reader.execute("SELECT count(*) FROM facts").fetchone()
            readers.append(reader)
        except RuntimeDatabaseDeferred as error:
            refused.append(error.reason)
        leave.set()

    thread = threading.Thread(target=read)
    thread.start()
    with gate(database):
        entered.set()
        assert leave.wait(10)
        # 换库方在独占期间用普通描述符读原库，和换库门自己最后关闭描述符是同一件事。
        os.close(os.open(database, os.O_RDONLY))
    thread.join()
    lost = [reader for reader in readers if sqlite_lock_holders(database)["main"] != os.getpid()]
    for reader in readers:
        reader.close()
    assert not lost
    assert refused == ["generation_busy"]
    with closing(open_budgeted_sqlite(database, timeout=0)) as reader:
        assert reader.execute("SELECT count(*) FROM facts").fetchone() == (0,)


def test_a_reader_that_is_just_opening_stops_the_replacement(tmp_path, monkeypatch):
    from agent_py_agent.agent.io import sqlite_pool

    database = tmp_path / "local.db"
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("CREATE TABLE facts(value TEXT)")
    opening, go = threading.Event(), threading.Event()

    def pause():
        opening.set()
        assert go.wait(10)

    done = []
    reader = threading.Thread(target=lambda: done.append(sqlite_pool.open_budgeted_sqlite(
        database, before_connect=pause, check_same_thread=False)))
    reader.start()
    assert opening.wait(10)
    with pytest.raises(BlockingIOError), _replacement_gate(database):
        pytest.fail("replaced a database that is being opened")
    go.set()
    reader.join()
    with pytest.raises(BlockingIOError), _replacement_gate(database):
        pytest.fail("replaced a database that is open")
    done[0].close()
    with _replacement_gate(database):
        pass


def test_the_owner_of_a_replacement_can_still_open_its_database(tmp_path):
    from agent_py_agent.agent.io.sqlite_pool import open_budgeted_sqlite

    database = tmp_path / "runtime.db"
    with _exclusive_generation(database):
        with closing(open_budgeted_sqlite(database)) as db, db:
            db.execute("CREATE TABLE facts(value TEXT)")
        with _replacement_gate(database):
            pass
        # 内层的换库门退出后，独占仍归这个线程。
        with closing(open_budgeted_sqlite(database)) as db:
            assert db.execute("SELECT count(*) FROM facts").fetchone() == (0,)


def test_resetting_the_memory_index_does_not_break_a_running_search(tmp_path):
    from agent_py_agent.agent.memory_store.read_index import MemoryReadIndex

    index = MemoryReadIndex(tmp_path / "memory.jsonl")
    with closing(index._connect(write=True)) as writer, writer:
        writer.execute("CREATE TABLE body(text TEXT)")
        writer.executemany("INSERT INTO body VALUES (?)", [("x" * 3000,)] * 50)
    with closing(sqlite3.connect(index.path, isolation_level=None)) as search:
        search.execute("PRAGMA cache_size=1")
        search.execute("BEGIN")
        search.execute("SELECT count(*) FROM sqlite_master").fetchone()
        index.invalidate()
        assert os.listdir(tmp_path) == []
        assert search.execute("SELECT count(*), sum(length(text)) FROM body").fetchone() == (50, 150000)


def _claim_clock(root: Path):
    from agent_py_agent.agent.scheduler.due_index import SchedulerClaimClock

    clock = SchedulerClaimClock(root / "claim_clock.sqlite3")
    return clock.path, clock.write_scope


def _memory_index(root: Path):
    from agent_py_agent.agent.memory_store.read_index import MemoryReadIndex

    index = MemoryReadIndex(root / "memory.jsonl")
    return index.path, lambda: closing(index._connect(write=True))


def _runtime_files(root: Path):
    from agent_py_agent.agent.gateway_parts import runtime_file_retention

    (root / "archive").mkdir()
    return (root / "archive" / runtime_file_retention._RUNTIME_LOCATOR,
            lambda: closing(runtime_file_retention._index(SimpleNamespace(root=root), writable=True)))


def _session_list(root: Path):
    from agent_py_agent.agent.conversation.session_list_index import SessionListIndex

    (root / "threads").mkdir()
    index = SessionListIndex(root / "threads", kind="thread", reader=lambda path: ({}, None))
    return index.path, index._connection


def _node_store(root: Path):
    from agent_py_agent.agent.conversation.immutable_node_store import ImmutableNodeStore

    store = ImmutableNodeStore(root, ("archive", "chat", "index"))
    return store.path, partial(store.connection, write=True)


def _offset_store(root: Path):
    from agent_py_agent.agent.conversation.checkpoint_offset_store import CheckpointOffsetStore

    store = CheckpointOffsetStore(root / "checkpoints.jsonl")
    return store.path, store.connection


def _usage_sources(root: Path):
    from agent_py_agent.agent.conversation.usage_index import UsageIndex

    owner_usage = root / "owners" / "local" / "main" / "conversations" / "model_usage"
    owner_usage.mkdir(parents=True)
    index = UsageIndex(owner_usage / "thread-a.jsonl", "thread-a")
    return index.path, index._connection


def _task_locator(root: Path):
    from agent_py_agent.agent.user_space.home_indexes import task_ref_projection

    return root / "cache" / "task_locator.sqlite3", partial(task_ref_projection, root)


def _compact_evidence(root: Path):
    from agent_py_agent.agent.conversation import store_io

    return root / "segments" / "index.sqlite3", partial(store_io._database, root, write=True)


def _subagent_maintenance(root: Path):
    from agent_py_agent.agent.runtime_db.schema import runtime_db_path
    from agent_py_agent.agent.subagents.services.persistence.locator_hygiene import (
        _maintenance_guard,
    )
    from agent_py_agent.tests.test_subagent_locator_hygiene import _projection

    home, run, _now, _state = _projection(root)
    return runtime_db_path(home), partial(_maintenance_guard, home, run)


@pytest.mark.parametrize("product", [
    _claim_clock, _memory_index, _runtime_files, _session_list, _node_store, _offset_store, _usage_sources,
    _task_locator, _compact_evidence, _subagent_maintenance,
])
def test_neighbour_that_connects_during_birth_keeps_its_lock(tmp_path, monkeypatch, product):
    """库名一出现别的线程就可能连上：建库的一方此后关闭自己的描述符，不能把它刚拿到的锁一起放掉。"""
    root = tmp_path / "owner"
    root.mkdir(mode=0o700)
    database, opened = product(root)
    held, close = [], os.close

    def close_next_to_a_neighbour(descriptor):
        if not database.exists() or database.stat().st_size:
            return close(descriptor)
        monkeypatch.setattr(os, "close", close)  # 探测用的子进程自己也要关描述符
        assert database.lstat().st_nlink == 1
        with closing(sqlite3.connect(database, timeout=0, isolation_level=None)) as neighbour:
            neighbour.execute("BEGIN IMMEDIATE")
            close(descriptor)
            held.append(sqlite_lock_holders(database)["main"])
            neighbour.rollback()
        monkeypatch.setattr(os, "close", close_next_to_a_neighbour)

    assert not database.exists()
    monkeypatch.setattr(os, "close", close_next_to_a_neighbour)
    with opened():
        monkeypatch.setattr(os, "close", close)
        assert database.exists()
    # 名字出现之后建库的一方可以一个描述符都不关，那也算过。
    assert set(held) <= {os.getpid()}
