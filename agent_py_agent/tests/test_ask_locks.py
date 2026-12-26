"""合成会话的大库里，数一次读取和整次问答进了几笔 SQLite 读事务。"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from contextlib import closing, contextmanager

import pytest

from agent_py_agent.agent.contracts.optimization_contracts import StoreSchemaNewerError
from agent_py_agent.agent.conversation import ConversationStore, usage_index
from agent_py_agent.agent.io.sqlite_scope import sqlite_connection_scope
from agent_py_agent.agent.runtime_db.schema import one_read_snapshot, runtime_db_path
from agent_py_agent.agent.user_space import kept_files

KEPT_VIEW = False


# 函数用途: 同时覆盖本地与飞书独立工作区，先写一条当前记录再批量加入已归档会话。
@pytest.fixture(params=["local", "feishu"])
def person(tmp_path, request):
    if request.param == "local":
        owner = tmp_path / "owners/local/main"
        root = owner / "conversations"
    else:
        owner = tmp_path / "owners/providers/feishu/users/ou_borrow"
        root = owner / "workspace/runtime/workspaces/blue/conversations"
    owner.mkdir(parents=True)
    store = ConversationStore(root)
    thread = store.threads.create(owner_id="local/main" if request.param == "local" else "feishu/ou_borrow", title="起点")
    path = store.storage.thread_path(thread.thread_id)
    _history(path, 0, 5_000)
    return owner, store, path


# 函数用途: 用本类的键和存储格式加入旧记录，造数不计在测量里。
def _history(path, start, end):
    ref = kept_files.active_ref(path)
    prefix = ref.key.removesuffix(path.name)
    with kept_files.transaction(ref.root, scope=ref.family.scope) as conn:
        conn.executemany(
            "INSERT INTO kept_files(family,key,body,mtime_ns,revision) VALUES(?,?,?,?,?)",
            ((ref.family.name, f"{prefix}old-{i}.json",
              ref.family.stored(json.dumps({"id": f"old-{i}", "status": "done"} if ref.family.scope == "gateway"
                                          else {"thread_id": f"old-{i}", "status": "archived"}).encode()), i, i + 1)
             for i in range(start, end)),
        )
        kept_files._bump_family_changes_in_tx(conn, ref.family.name, end - start)


# 函数用途: 显式读事务只算一次，自动提交的查询和版本核验各算一次，写事务内的读取不另计。
def _reads(statements):
    active = False
    count = 0
    for sql in statements:
        sql = sql.strip().upper()
        if sql.startswith("BEGIN"):
            active = True
            count += int(sql == "BEGIN" or sql == "BEGIN DEFERRED")
        elif sql in ("ROLLBACK", "COMMIT", "END"):
            active = False
        elif not active and sql.startswith(("SELECT", "WITH ", "PRAGMA DATA_VERSION")):
            count += 1
    return count


# 函数用途: 在同一物理连接上跟踪借出前的检查到最后一行，不带出已归还的租约。
@contextmanager
def _trace(owner):
    statements = []
    with kept_files._borrow_read_connection(owner, "user") as conn:
        physical = conn._connection._target
    physical.set_trace_callback(statements.append)
    try:
        yield physical, statements
    finally:
        physical.set_trace_callback(None)


# 函数用途: 记录、目录、用量和运行账本点查都只占一笔读，读取量不随已结会话数增长。
def test_leaf_reads(person):
    owner, _, path = person
    repo = kept_files._user_repo(owner, writable=True)
    samples = []
    with sqlite_connection_scope(True), _trace(owner) as (physical, sql):
        for start, end in ((0, 5_000), (5_000, 50_000)):
            if start:
                _history(path, start, end)
            counts = []
            for look in (
                lambda: kept_files.read(path),
                lambda: kept_files.read_with_stat(path),
                lambda: kept_files.stat_file(path),
                lambda: kept_files.read_within(path, 1024),
                lambda: kept_files.exists(path),
                lambda: kept_files.lookup_version(path),
                lambda: kept_files.change_token(path.parent),
                lambda: kept_files.listing(path.parent, limit=1),
                lambda: usage_index.query_thread_revision(owner, "conversations/model_usage", path.stem),
                lambda: repo.agent_run_for_run_id("absent"),
                lambda: repo.curator_compact_cursor(path.stem),
                lambda: repo.curator_compact_migration_position(),
                lambda: repo.records_since(),
                lambda: repo.open_task_runs_page(limit=1),
                lambda: repo.open_main_wake_page(None, 1),
                lambda: repo.task_id_for_run_id(path.stem),
                lambda: repo.get_agent_run_exec_lock(path.stem),
                lambda: repo.runner_session_exits([(path.stem, path.stem, path.stem)]),
                lambda: repo.runner_attempt_stop_status(path.stem, path.stem),
                lambda: repo.unfinished_child_page(after="", limit=1),
                lambda: repo.current_attempt(path.stem),
                lambda: repo.runner_result_commit_authority(run_id=path.stem, attempt_id=path.stem),
                lambda: repo.get_delegation(path.stem),
                lambda: repo.delegation_for_child(path.stem),
                lambda: repo.get_binding(path.stem),
                lambda: repo.binding_for_run(path.stem),
                lambda: repo.latest_binding_for_run(path.stem),
                lambda: repo.get_claim(path.stem),
                lambda: repo.claim_for_root(str(path.parent)),
                lambda: repo.wakes_need_attention(now=1.0),
                lambda: repo.list_pending_wakes(limit=1),
                lambda: repo.events_for_agent_run(path.stem, limit=1),
                lambda: repo.events_for_attempt(path.stem, limit=1),
            ):
                sql.clear()
                look()
                counts.append(_reads(sql))
                assert not physical.in_transaction
            samples.append(counts)
        with closing(sqlite3.connect(runtime_db_path(owner), timeout=0)) as peer:
            with peer:
                peer.execute("INSERT INTO metadata(key,value) VALUES('proof','ok')")
            assert peer.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone() == (0, 0, 0)
    print("leaf", samples)
    assert samples == [[1] * len(counts)] * 2


# 函数用途: 开着写事务时看到本事务的行，回滚后恢复原值，已有只读快照仍由外层结束。
def test_nested_reads(person):
    owner, _, path = person
    original = kept_files.read(path)
    with sqlite_connection_scope(True):
        with pytest.raises(ValueError, match="撤销"):
            with kept_files.transaction(owner, scope="user") as writer:
                kept_files.write(path, b"uncommitted")
                assert kept_files.read_with_stat(path)[0] == b"uncommitted"
                assert writer.in_transaction
                raise ValueError("撤销")
        assert kept_files.read(path) == original
        with kept_files.readonly_snapshot(owner) as outer:
            with one_read_snapshot(outer):
                assert kept_files.read(path) == original
            assert outer.in_transaction


# 函数用途: 另一进程提高代际，下一次借同一条连接就拒绝，失败路径也不能留下读锁。
def test_generation_fence(person):
    owner, _, path = person
    with sqlite_connection_scope(True), _trace(owner) as (physical, sql):
        assert kept_files.read(path)
        subprocess.run([sys.executable, "-I", "-c",
                        "import sqlite3, sys\nwith sqlite3.connect(sys.argv[1]) as db:\n"
                        "    db.execute(\"INSERT OR REPLACE INTO metadata VALUES('schema_generation','999')\")",
                        str(runtime_db_path(owner))], check=True)
        sql.clear()
        with pytest.raises(StoreSchemaNewerError):
            kept_files.read(path)
        assert not physical.in_transaction
        assert not any("FROM kept_files" in s for s in sql)


# 函数用途: 同一步多处展示只查一次，返回的嵌套对象互不影响，自己写后立即读到。
def test_thread_looks(person):
    from dataclasses import replace

    from agent_py_agent.agent.conversation.store_threads import _clear_cached_threads
    from agent_py_agent.agent.gateway_parts.io import locked_file_transition

    owner, store, path = person
    counts = []
    locked_counts = []
    for start, end in ((0, 5_000), (5_000, 50_000)):
        if start:
            _history(path, start, end)
            store.threads.require(path.stem)
        else:
            _clear_cached_threads()
        with sqlite_connection_scope(True), _trace(owner) as (physical, sql):
            for _ in range(20):
                row = store.threads.require(path.stem)
                assert "private" not in row.metadata
                row.metadata["private"] = True
            assert not physical.in_transaction
            counts.append(_reads(sql))
            with locked_file_transition(path):
                sql.clear()
                store.threads.require(path.stem)
                store.threads.require(path.stem)
                under_lock = _reads(sql)
            store.threads.require(path.stem)
            locked_counts.append((under_lock, _reads(sql)))
            store.threads.update_atomic(path.stem, lambda old: replace(old, title=str(end)))
            assert store.threads.require(path.stem).title == str(end)
    print("thread", counts, "locked", locked_counts)
    assert counts == [1, 1]
    assert locked_counts == [(2, 2), (2, 2)]


# 函数用途: 另一连接的改动在锁下和下一步可见，锁内按最新版本写回，坏行、删行及重建也能读准。
def test_new_and_damaged_records(person):
    from concurrent.futures import ThreadPoolExecutor
    from dataclasses import replace

    from agent_py_agent.agent.gateway_parts.io import locked_file_transition
    from agent_py_agent.agent.runtime_db.recovery_guard import sqlite_wakeup

    owner, store, path = person
    with ThreadPoolExecutor(1) as other, sqlite_connection_scope(True):
        row = store.threads.require(path.stem)
        other.submit(store.threads.write, replace(row, title="并发写")).result()
        with locked_file_transition(path):
            assert store.threads.require(path.stem).title == "并发写"
        store.threads.update_atomic(path.stem, lambda latest: replace(latest, title=latest.title + "后续"))
        assert store.threads.require(path.stem).title == "并发写后续"
        other.submit(store.threads.write, replace(row, title="下一步")).result()
    with sqlite_wakeup():
        assert store.threads.require(path.stem).title == "下一步"
        with sqlite_wakeup(False):
            store.threads.write(replace(row, title="内层写"))
        assert store.threads.require(path.stem).title == "内层写"
    kept_files.close_connections(owner, scope="user")
    reopened = ConversationStore(store.storage.root)
    with sqlite_wakeup():
        assert reopened.threads.require(path.stem).title == "内层写"
        kept_files.write(path, b"{")
        assert reopened.threads.load_report(path.stem)[1]
        kept_files.remove(path)
        assert reopened.threads.load_report(path.stem) == (None, None)
        reopened.threads.write(row)
        assert reopened.threads.require(path.stem).title == "起点"


# 函数用途: 借用刚查过的版本不再查第二次，另一连接提交后仍能看到新引导。
def test_observation_version(person):
    from agent_py_agent.agent.conversation import observation_index as obs

    owner, store, path = person
    scope = obs.resolve_conv_db_scope(store.storage.root)[1]
    store.observations.planning_pending_page(limit=1)
    with sqlite_connection_scope(True), _trace(owner) as (physical, sql):
        before = obs.query_conv_turn_flags(owner, scope, storage=store.storage)
        assert not physical.in_transaction
        checks = sum(s.upper() == "PRAGMA DATA_VERSION" for s in sql)
        with closing(sqlite3.connect(runtime_db_path(owner))) as writer, writer:
            writer.execute(
                "INSERT INTO conversation_guidance_errors(conv_scope,queue_name,byte_offset,error_text,raw_bytes) VALUES(?,?,0,'broken',?)",
                (scope, path.name, b"{"),
            )
        after = obs.query_conv_turn_flags(owner, scope, storage=store.storage)
        assert before != after
        with pytest.raises(ValueError, match="观察回滚"):
            with kept_files.transaction(owner, scope="user") as conn:
                conn.execute("DELETE FROM conversation_guidance_errors WHERE conv_scope=?", (scope,))
                sql.clear()
                assert obs.query_conv_turn_flags(owner, scope, storage=store.storage) == before
                assert any("conversation_guidance_errors" in s for s in sql)
                assert "PRAGMA data_version" not in sql
                raise ValueError("观察回滚")
        assert obs.query_conv_turn_flags(owner, scope, storage=store.storage) == after
        assert checks == 1


# 函数用途: 同一请求的几处去向、正文与版本共读一次，归档后复核、改写和回滚仍看真实行。
def test_gateway_request(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    from agent_py_agent.agent.gateway_parts import io
    from agent_py_agent.agent.gateway_parts.request_binding import gateway_cancel_requested
    from agent_py_agent.agent.runtime_db.recovery_guard import sqlite_wakeup

    root = tmp_path / "gateway"
    path = root / "requests/pending/one.json"
    target = root / "requests/processing/one.json"
    done = root / "requests/done/one.json"
    path.parent.mkdir(parents=True)
    kept_files.enable_gateway_on_startup(root)
    kept_files.write(path, b'{"id":"one"}')
    counts = []
    for start, end in ((0, 5_000), (5_000, 50_000)):
        _history(done, start, end)
        sql = []
        with kept_files.read_connection(root) as physical:
            physical.set_trace_callback(sql.append)
        try:
            with sqlite_wakeup():
                # 挨着问的几处一次查齐，正文总是现读，所以是两次。
                assert io.gateway_record_exists(path)
                assert not io.gateway_record_exists(target)
                assert not io.gateway_record_exists(done)
                report = io.read_json_file_report(path)
                assert report.payload["id"] == "one"
                assert report.kept_stamp[2] > 0
                assert not physical.in_transaction
                counts.append(_reads(sql))
        finally:
            physical.set_trace_callback(None)
    with kept_files.read_connection(root) as conn:
        plan = conn.execute("EXPLAIN QUERY PLAN " + next(s for s in sql if s.startswith("SELECT"))).fetchall()
    print("gateway", counts, plan)
    assert any("SEARCH kept_files" in row[3] and "family=? AND key=?" in row[3] for row in plan)
    with sqlite_wakeup(), ThreadPoolExecutor(1) as other:
        # 刚确认它在，别人就按了停止：第一次读正文就要看到，不能拿确认时的旧内容回答。
        assert io.gateway_record_exists(path)
        other.submit(kept_files.write, path, b'{"id":"one","cancel_requested":true}').result()
        assert gateway_cancel_requested(path, "one")
        # 查去向之后读过别的记录，再问其余几处就要重新查，这段时间它可能已经被领走。
        assert not io.gateway_record_exists(done)
        other.submit(kept_files.move, path, target).result()
        assert not kept_files.read_with_stat(done)
        assert io.gateway_record_exists(target)
        kept_files.move(target, path)
        assert io.gateway_record_exists(path)
        other.submit(kept_files.write, path, b'{"id":"new"}').result()
        with io.locked_file_transition(path):
            assert io.read_json_file(path)["id"] == "new"
            kept_files.write(path, b'{"id":"one"}')
        with pytest.raises(ValueError, match="撤销"):
            with kept_files.transaction(root):
                kept_files.write(path, b'{"id":"two"}')
                assert io.read_json_file(path)["id"] == "two"
                raise ValueError("撤销")
        assert io.read_json_file(path)["id"] == "one"
        assert not io.gateway_record_exists(target)
        other.submit(kept_files.move, path, target).result()
        assert io.gateway_record_exists(target)
        assert io.read_json_file(target)["id"] == "one"
        changed = other.submit(kept_files.write, target, b'{"id":"one","cancel_requested":true}').result()
        assert kept_files.stat_file(target).revision == changed
        assert io.read_json_file(target)["cancel_requested"]
        kept_files.move(target, path)
        assert not io.gateway_record_exists(target)
        assert io.gateway_record_exists(path)
        kept_files.remove(path)
        assert not io.gateway_record_exists(path)
        large = b"x" * (2 * kept_files._GATEWAY_PAGE_BYTES)
        kept_files.write(path, large)
        assert io.gateway_record_exists(path)
        assert kept_files.read_with_stat(path)[0] == large
    assert counts == [2, 2]


# 函数用途: 未迁移的观察标记和引导状态只查一笔，异连接迁入后即刻识别。
def test_unmarked_observations(person):
    from agent_py_agent.agent.conversation import observation_index as obs

    owner, store, _ = person
    scope = obs.resolve_conv_db_scope(store.storage.root)[1]
    marker = obs.observations_table_marker(scope)
    with kept_files.writable_process_scope(), kept_files.working_on(owner), _trace(owner) as (physical, sql):
        before = obs.query_conv_turn_flags(owner, scope, storage=store.storage)
        count = _reads(sql)
        assert before.has_unhandled_observations
        with closing(sqlite3.connect(runtime_db_path(owner))) as peer, peer:
            peer.execute("INSERT INTO kept_families(family,enabled,changes) VALUES(?,1,1)", (marker,))
        assert not obs.query_conv_turn_flags(owner, scope, storage=store.storage).has_unhandled_observations
        assert not physical.in_transaction
        assert count == 1


# 函数用途: 同一临界区的去向核对只批查一次，新的一次加锁、正文和复核从库中重读。
def test_locked_locations(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    from agent_py_agent.agent.gateway_parts import io
    from agent_py_agent.agent.runtime_db.recovery_guard import sqlite_wakeup

    root = tmp_path / "gateway"
    pending = root / "requests/pending/input.json"
    pending.parent.mkdir(parents=True)
    kept_files.enable_gateway_on_startup(root)
    processing = root / "requests/processing/input.json"
    done = root / "requests/done/input.json"
    lock = root / "input_receipts/input.json"
    kept_files.write(pending, b'{"id":"one"}')
    counts = []
    with ThreadPoolExecutor(1) as other:
        for start, end in ((0, 5_000), (5_000, 50_000)):
            _history(done, start, end)
            with sqlite_wakeup():
                assert kept_files.exists(pending)
                other.submit(kept_files.move, pending, processing).result()
                with io.locked_file_transition(lock):
                    sql = []
                    with kept_files.read_connection(root) as physical:
                        physical.set_trace_callback(sql.append)
                    try:
                        assert not kept_files.exists(pending)
                        assert not kept_files.exists(done)
                        assert kept_files.exists(processing)
                        counts.append(_reads(sql))
                    finally:
                        physical.set_trace_callback(None)
                    other.submit(kept_files.write, processing, b'{"id":"changed"}').result()
                    assert io.read_json_file(processing)["id"] == "changed"
                    other.submit(kept_files.move, processing, pending).result()
                    assert kept_files.exists(pending)
                with io.locked_file_transition(lock):
                    assert not kept_files.exists(processing)
                    assert kept_files.exists(pending)
    print("locked locations", counts)
    assert counts == [1, 1]


# 函数用途: 补记一次合成问答前后进程和这个临时家的变化。资源只报数，回归门槛只看读事务。
@contextmanager
def _question_resources(home, channel, size):
    # 函数用途: 范围只有本用例自己建的临时目录，两档历史都存于库内。
    def files():
        return {root / name for root, _, names in home.walk() for name in names}

    # 函数用途: 只在有进程资源统计的系统读取，避免 Windows 导入 Unix 模块。
    def process():
        if sys.platform in ("darwin", "linux") and os.path.isdir("/dev/fd"):
            import resource

            peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
            return len(os.listdir("/dev/fd")) - 1, threading.active_count(), peak
        return (threading.active_count(),)

    before = files()
    start = process()
    begin = time.process_time_ns()
    yield
    cpu_ns = time.process_time_ns() - begin
    finish = process()
    print("resources", channel, size, cpu_ns, start, finish, len(files() - before))


# 函数用途: 经过真实入队、领取、模型、会话和终态回读，对个人库和网关库的每次借用计数。
@pytest.mark.parametrize("channel", ["chat", "feishu"])
def test_question(tmp_path, monkeypatch, channel):
    from agent_py_agent.agent.backends import get_backend
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.gateway_parts import io, request_worker
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths
    from agent_py_agent.agent.gateway_parts.queue_service import ensure_gateway_folders
    from agent_py_agent.agent.gateway_parts.request_client import (
        GatewayAskParams,
        submit_gateway_ask,
    )
    from agent_py_agent.agent.runtime_db import schema
    from agent_py_agent.agent.settings import AgentConfig
    from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home

    logs = {"runtime": [], "gateway": []}
    borrow = schema.scoped_guarded_connection
    gateway_connect = kept_files._checkout_gateway_connection

    # 函数用途: 每条物理连接各记自己的事务边界，避免多线程把两笔算成一笔。
    def trace(conn, db):
        statements = []
        logs[db].append(statements)
        conn.set_trace_callback(statements.append)
        return conn

    # 函数用途: 停放会清掉跟踪回调，每次借回都重新挂上。
    @contextmanager
    def borrowed(path, read_only, connect, *, shared, park_new, verified_identity):
        with borrow(path, read_only, connect, shared=shared, park_new=park_new,
                    verified_identity=verified_identity) as conn:
            try:
                yield trace(conn, "runtime")
            finally:
                conn.set_trace_callback(None)

    # 函数用途: 网关连接只在从空闲池取出或新开时挂回调，外层事务内继续用原记录。
    def gateway_opened(db_path, *, initialize):
        conn, owned = gateway_connect(db_path, initialize=initialize)
        if owned:
            trace(conn, "gateway")
        return conn, owned

    monkeypatch.setattr(schema, "scoped_guarded_connection", borrowed)
    monkeypatch.setattr(kept_files, "_checkout_gateway_connection", gateway_opened)
    cfg = AgentConfig(my_agent_home=str(tmp_path), model_backend="echo", enable_plugins=False,
                      gateway_per_user_owner_scoping=True)
    agent = SimpleAgent(cfg, resolve_owner_home(tmp_path, OwnerIdentity.local_main()).home_dir)
    paths = gateway_paths(agent)
    ensure_gateway_folders(paths)
    kept_files.enable_gateway_on_startup(paths.root)
    user = "local-agent" if channel == "chat" else "ou_borrow"
    params = GatewayAskParams(prompt="确认", chat_session_id="history", channel=channel,
                              channel_user_id=user, canonical_user_id=user, channel_chat_type="p2p",
                              channel_chat_id=user, tui_streaming=channel == "chat")

    # 函数用途: 预热和实测都走相同的请求入口，核实成功终态和确切请求标识。
    def ask():
        rid, path, reply = submit_gateway_ask(paths, params=params)
        scoped = request_worker._resolve_request_agent(agent, io.read_json_file(path))
        scoped.backend = get_backend("echo", scoped.config)
        assert request_worker._process_gateway_request_path(agent, paths, path, "worker")
        response = io.read_json_file(reply)
        assert response["id"] == rid and response["ok"] and response["status"] == "done", response
        return scoped

    selected = ask()
    owner = selected.home_paths.owner_home_dir
    assert owner.relative_to(tmp_path).as_posix() == (
        "owners/local/main" if channel == "chat" else "owners/providers/feishu/users/ou_borrow"
    )
    path = selected.conversation_store.storage.thread_path("history")
    counts = []
    for start, end in ((0, 5_000), (5_000, 50_000)):
        _history(path, start, end)
        _history(paths.done / "history.json", start, end)
        for loans in logs.values():
            loans.clear()
        with _question_resources(tmp_path, channel, end):
            assert ask().home_paths.owner_home_dir == owner
        totals = {db: sum(_reads(log) for log in loans) for db, loans in logs.items()}
        print(channel, end, totals)
        assert all(totals.values())
        counts.append(sum(totals.values()))
    print("question", channel, counts)
    assert 0 < counts[1] <= counts[0] + 8
    # 起点每次至少 354 笔，这两个库的借用读应减半。全线程系统锁另由整机测量。
    assert max(counts) <= 175


# 函数用途: 用原版 1208 进程在同一个合成用户目录改写会话，重新接管后不沿用回退前的版本。
def test_reopen_after_1208_write(person):
    from queue import SimpleQueue

    from agent_py_agent.tests._old_release_trees import release_1208

    owner, store, path = person
    release = release_1208()
    with sqlite_connection_scope(True):
        assert store.threads.require(path.stem).title == "起点"
    kept_files.close_connections(owner, scope="user")
    assert path in kept_files.export_all(owner, scope="user")
    kept_files.close_connections(owner, scope="user")
    change = """
import sys
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, sys.argv[1])
from agent_py_agent.agent.conversation.store import ConversationStore

old = ConversationStore(Path(sys.argv[2]), initialize=False)
current = old.threads.require(sys.argv[3])
assert current.title == "起点"
old.threads.write(replace(current, title="旧版写入"))
assert old.threads.require(current.thread_id).title == "旧版写入"
"""
    subprocess.run([sys.executable, "-I", "-c", change, str(release), str(store.storage.root), path.stem], check=True)
    reopened = ConversationStore(store.storage.root)
    with sqlite_connection_scope(True):
        assert reopened.threads.require(path.stem).title == "旧版写入"
        assert json.loads(kept_files.read(path))["title"] == "旧版写入"
    # 大批原件由同一个后台队列在提交后收走，接管成功时尚未删完。
    finished = SimpleQueue()
    kept_files._OLDER_REMOVER.later(lambda: finished.put(True))
    assert finished.get()
    assert not path.exists()


# 函数用途: 同一步访问两个用户的同名会话和两个网关的同名请求，版本和正文都按根目录隔离。
def test_same_key_different_roots(person, tmp_path):
    from dataclasses import replace

    owner, store, path = person
    other_owner = owner.with_name("another")
    other_owner.mkdir()
    other = ConversationStore(other_owner / store.storage.root.relative_to(owner))
    row = store.threads.require(path.stem)
    other.threads.write(replace(row, owner_id="another", owner_home=str(other_owner), title="另一个人"))
    second_path = other.storage.thread_path(path.stem)
    _history(second_path, 0, 5_000)
    assert kept_files.active_ref(path).key == kept_files.active_ref(second_path).key
    first = tmp_path / "one/requests/pending/same.json"
    second = tmp_path / "two/requests/pending/same.json"
    for index, request in enumerate((first, second)):
        request.parent.mkdir(parents=True)
        kept_files.write(request, json.dumps({"id": "same", "value": index}).encode())
        _history(request.parent.parent / "done/old.json", 0, 5_000)
    with sqlite_connection_scope(True), _trace(owner) as (_, one), _trace(other_owner) as (_, two):
        assert store.threads.require(path.stem).title == "起点"
        assert other.threads.require(path.stem).title == "另一个人"
        assert _reads(one) and _reads(two)
        assert kept_files.exists(first)
        assert json.loads(kept_files.read_with_stat(second)[0])["value"] == 1
        assert json.loads(kept_files.read_with_stat(first)[0])["value"] == 0
