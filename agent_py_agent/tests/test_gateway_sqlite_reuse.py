"""E2：经真实 claim/worker/归档入口验证常开复用、关闭语义与 owner 拒绝路径。"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.contracts.optimization_contracts import StoreSchemaNewerError
from agent_py_agent.agent.conversation.session_list_index import SessionListIndex
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts import request_worker
from agent_py_agent.agent.gateway_parts.history_ledger import GatewayHistoryLedger
from agent_py_agent.agent.gateway_parts.paths import gateway_paths
from agent_py_agent.agent.gateway_parts.queue_service import ensure_gateway_folders
from agent_py_agent.agent.io import sqlite_pool
from agent_py_agent.agent.io.sqlite_scope import (
    release_idle_scope_connections,
    sqlite_connection_scope,
)
from agent_py_agent.agent.local_storage.store import LocalStore
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.runtime_db.schema import parked_runtime_connection_reuse
from agent_py_agent.agent.settings.config import AgentConfig, load_config
from agent_py_agent.agent.subagents.services.persistence import run_index
from agent_py_agent.agent.subagents.services.persistence.run_index import SubagentRunIndex
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home
from agent_py_agent.tests.support.sqlite_cache import (
    isolated_sqlite_cache as isolated_sqlite_cache,
)


def _observe_opens(repo, monkeypatch):
    opened = []
    connect = repo._runtime_connect

    def observe():
        conn = connect()
        opened.append(conn)
        return conn

    monkeypatch.setattr(repo, "_runtime_connect", observe)
    return opened


def _save_record(repo, index):
    with repo._runtime_connection() as conn:
        conn.execute("INSERT INTO metadata(key,value) VALUES(?,?)", (str(index), "saved"))
        conn.commit()
    return conn


# LLM: 原配置不再选择慢路径；真实claim/worker在四次借用中只打开一条物理连接。
# 函数用途: 验证无复用开关配置也始终复用本请求的连接。
def test_claimed_worker_always_reuses_connections(tmp_path, monkeypatch, isolated_sqlite_cache):
    config_path = tmp_path / "config.yaml"
    config_path.write_text("model_backend: echo\n", encoding="utf-8")
    config = load_config(config_path)
    agent = SimpleAgent(config, tmp_path)
    paths = gateway_paths(agent)
    ensure_gateway_folders(paths)
    repo = RuntimeRepository(tmp_path / "test-runtime.db")
    from agent_py_agent.agent.user_space import kept_files
    from agent_py_agent.tests.kept_helpers import kept_exists, put_kept

    request_id = "sqlite-config-request"
    try:
        put_kept(paths.inbox / f"{request_id}.json", {
            "id": request_id, "kind": "ask", "prompt": "本地回合", "created_at": 1,
        })
        connections = []
        opened = _observe_opens(repo, monkeypatch)

        def handle(actual_agent, path, **_kwargs):
            assert actual_agent is agent
            assert path.parent == paths.processing
            for index in range(4):
                connections.append(_save_record(repo, index))
            return {"id": request_id, "kind": "ask", "status": "ok", "response": "记录已保存"}

        monkeypatch.setattr(request_worker, "_handle_gateway_request", handle)
        assert request_worker._process_gateway_requests(agent, paths) == 1
        assert len(opened) == 1
        assert sqlite_pool.physical_sqlite_close_confirmed(opened[0])
        assert kept_exists(paths.terminal / f"{request_id}.json")
        assert not kept_exists(paths.processing / f"{request_id}.json")
        for conn in connections:
            with pytest.raises(sqlite3.ProgrammingError) as caught:
                conn.execute("SELECT 1")
            assert caught.value.code == "SQLITE_LEASE_EXPIRED"
        with repo._runtime_connection() as conn:
            assert conn.execute("SELECT count(*) FROM metadata WHERE value='saved'").fetchone()[0] == 4
    finally:
        kept_files.close_connections(paths.root, scope="gateway")


def test_reuse_does_not_bypass_owner_resolution_failure(tmp_path, monkeypatch):
    config = AgentConfig(model_backend="echo")
    agent = SimpleAgent(config, tmp_path)
    paths = gateway_paths(agent)
    ensure_gateway_folders(paths)
    from agent_py_agent.agent.user_space import kept_files
    from agent_py_agent.tests.kept_helpers import kept_json, put_kept

    request_id = "owner-rejected"
    try:
        put_kept(paths.inbox / f"{request_id}.json", {
            "id": request_id, "kind": "ask", "prompt": "隔离拒绝", "created_at": 1,
        })

        def reject(*_args):
            raise request_worker.OwnerScopeUnavailableError("身份不可用")

        def forbidden(*_args, **_kwargs):
            pytest.fail("owner 解析拒绝后不能执行回合")

        monkeypatch.setattr(request_worker, "_resolve_request_agent", reject)
        monkeypatch.setattr(request_worker, "_handle_gateway_request", forbidden)
        assert request_worker._process_gateway_requests(agent, paths) == 1
        response = kept_json(paths.terminal / f"{request_id}.json")
        assert response["error_code"] == "OWNER_SCOPE_UNAVAILABLE"
    finally:
        kept_files.close_connections(paths.root, scope="gateway")


@pytest.mark.parametrize("status", ["ok", "error", "cancelled"])
def test_worker_terminal_paths_release_reused_connections_without_delaying_commits(
    tmp_path, monkeypatch, status, isolated_sqlite_cache,
):
    config = AgentConfig(model_backend="echo")
    agent = SimpleAgent(config, tmp_path)
    paths = gateway_paths(agent)
    ensure_gateway_folders(paths)
    repo = RuntimeRepository(tmp_path / "worker-probe.db")
    borrowed = []
    opened = _observe_opens(repo, monkeypatch)

    from agent_py_agent.agent.user_space import kept_files
    from agent_py_agent.tests.kept_helpers import kept_exists, kept_json, put_kept

    request_id = f"terminal-{status}"
    try:
        put_kept(paths.inbox / f"{request_id}.json", {
            "id": request_id, "kind": "ask", "prompt": "保存当前事实", "created_at": 1,
        })

        def handle(_actual_agent, _path, **_kwargs):
            for index in range(2):
                borrowed.append(_save_record(repo, index))
                with closing(sqlite3.connect(repo.db_path)) as observer:
                    assert observer.execute("SELECT count(*) FROM metadata WHERE value='saved'").fetchone()[0] == index + 1
            with repo._runtime_connection() as conn:
                borrowed.append(conn)
                conn.execute("INSERT INTO metadata VALUES('uncommitted', 'discard')")
            return {"id": request_id, "kind": "ask", "status": status, "response": "当前回合事实"}

        monkeypatch.setattr(request_worker, "_handle_gateway_request", handle)
        assert request_worker._process_gateway_requests(agent, paths) == 1
        assert len(opened) == 1
        assert sqlite_pool.physical_sqlite_close_confirmed(opened[0])
        terminal = kept_json(paths.terminal / f"{request_id}.json")
        assert terminal["status"] == status
        assert not kept_exists(paths.processing / f"{request_id}.json")
        for conn in borrowed:
            with pytest.raises(sqlite3.ProgrammingError) as caught:
                conn.execute("SELECT 1")
            assert caught.value.code == "SQLITE_LEASE_EXPIRED"
        with closing(sqlite3.connect(repo.db_path)) as observer:
            assert observer.execute("SELECT count(*) FROM metadata WHERE value='saved'").fetchone()[0] == 2
            assert observer.execute("SELECT 1 FROM metadata WHERE key='uncommitted'").fetchone() is None
    finally:
        kept_files.close_connections(paths.root, scope="gateway")


_OWNERS = (OwnerIdentity.local_main(), OwnerIdentity.provider_user("feishu", "ou_sqlite"))


@pytest.fixture(params=_OWNERS, ids=("tui", "feishu"))
def home(tmp_path, request):
    directory = resolve_owner_home(tmp_path, request.param).home_dir
    directory.mkdir(mode=0o700, parents=True)
    return directory


def _cache_limit(monkeypatch, limit):
    monkeypatch.setattr(sqlite_pool, "SQLITE_CACHE_PER_PROCESS_COUNT", limit)
    monkeypatch.setattr(sqlite_pool, "_APPLIED_LIMITS", sqlite_pool._AppliedSqliteLimits())


def _warm_index(directory):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    index = SubagentRunIndex(directory)
    with index.connect():
        pass
    return index


def test_turn_reuses_sibling_projections_under_idle_pressure(home, monkeypatch, isolated_sqlite_cache):
    repo = RuntimeRepository(home / "runtime.db")
    local = LocalStore(home / "local.db")
    # 两个已归还的池连接占满缓存，但物理连接和文件描述符仍有余量。
    _cache_limit(monkeypatch, 2)
    for name in ("prior", "other"):
        _warm_index(home / name)
    assert sqlite_pool._CAPACITY.cache_total == 2
    runtime_opens = _observe_opens(repo, monkeypatch)
    local_opens = []
    original = local._connect

    def observed_local():
        conn = original()
        local_opens.append(conn)
        return conn

    monkeypatch.setattr(local, "_connect", observed_local)
    with sqlite_connection_scope(True):
        # 首次同时借出，两个槽位都不可抢占。归还后再逐项借用。
        with repo._runtime_connection() as runtime, local._connection() as projection:
            assert runtime.execute("SELECT 1 FROM metadata LIMIT 1").fetchone()
            assert projection.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        for _ in range(3):
            with repo._runtime_connection() as db:
                assert db.execute("SELECT 1 FROM metadata LIMIT 1").fetchone()
            with local._connection() as db:
                assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert (len(runtime_opens), len(local_opens)) == (1, 1)
    assert all(sqlite_pool.physical_sqlite_close_confirmed(db) for db in runtime_opens + local_opens)


def _set_future_generation(path):
    with closing(sqlite3.connect(path)) as other:
        other.execute("INSERT OR REPLACE INTO metadata VALUES('schema_generation', '4')")
        other.commit()


def test_verified_runtime_generation_expires_on_commit_and_replacement(home, monkeypatch, isolated_sqlite_cache):
    repo = RuntimeRepository(home / "runtime.db")
    replacement = RuntimeRepository(home / "replacement.db")
    _set_future_generation(replacement.db_path)
    trace = []
    connect = repo._runtime_connect

    def traced():
        db = connect()
        db.set_trace_callback(trace.append)
        return db

    monkeypatch.setattr(repo, "_runtime_connect", traced)
    with sqlite_connection_scope(True):
        for _ in range(4):
            with repo._runtime_connection() as db:
                assert db.execute("SELECT 1").fetchone()[0] == 1
        repeated = sum("FROM metadata WHERE key='schema_generation'" in sql for sql in trace)
        _set_future_generation(repo.db_path)
        with pytest.raises(StoreSchemaNewerError), repo._runtime_connection():
            pytest.fail("借用旧连接时必须复核外部提交")
        with closing(sqlite3.connect(repo.db_path)) as other:
            other.execute("UPDATE metadata SET value='2' WHERE key='schema_generation'")
            other.commit()
        with repo._runtime_connection() as db:
            assert db.execute("SELECT 1").fetchone()[0] == 1
        # 先退役原连接并结清侧车，避免把旧 WAL 带到同路径的新库。
        assert release_idle_scope_connections() == 1
        for path in (repo.db_path, replacement.db_path):
            with closing(sqlite3.connect(path)) as other:
                assert other.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",)
        old = repo.db_path.stat()
        replacement.db_path.replace(repo.db_path)
        assert old.st_ino != repo.db_path.stat().st_ino
        with pytest.raises(StoreSchemaNewerError), repo._runtime_connection():
            pytest.fail("同路径换库后必须拒绝较新代际")
    assert repeated <= 1


def test_write_generation_read_once_per_transaction(home, isolated_sqlite_cache):
    repo = RuntimeRepository(home / "runtime.db")
    trace = []
    with sqlite_connection_scope(True), repo._runtime_connection() as db:
        db.set_trace_callback(trace.append)
        db.execute("BEGIN IMMEDIATE")
        db.rollback()
        _set_future_generation(repo.db_path)
        with pytest.raises(StoreSchemaNewerError):
            db.execute("BEGIN IMMEDIATE")
        assert not db.in_transaction
    assert sum("FROM metadata WHERE key='schema_generation'" in sql for sql in trace) == 2


def test_run_index_rechecks_changed_generation(home, monkeypatch, isolated_sqlite_cache):
    index = SubagentRunIndex(home)
    calls = []
    original = run_index._schema_generation

    def read(db):
        calls.append(db)
        return original(db)

    monkeypatch.setattr(run_index, "_schema_generation", read)
    for _ in range(4):
        with index.committed() as db:
            assert db.execute("SELECT 1").fetchone() == (1,)
    stable = len(calls)
    with closing(sqlite3.connect(index.path)) as other:
        other.execute("UPDATE meta SET value=value+1 WHERE key='schema'")
        other.commit()
    with pytest.raises(run_index.SubagentRunIndexUnavailable), index.committed():
        pytest.fail("已升代的索引不能再借出")
    assert len(calls) > stable
    assert stable <= 2


def test_local_sibling_preserves_maintenance_deadline(home, isolated_sqlite_cache):
    from time import monotonic

    from agent_py_agent.agent.local_storage.events import event_maintenance_slice

    local = LocalStore(home / "local.db")
    with sqlite_connection_scope(True):
        with local._connection() as db:
            assert db.execute("PRAGMA busy_timeout").fetchone()[0] == 30000
        with event_maintenance_slice(monotonic() + 1), local._connection() as db:
            assert db.execute("PRAGMA busy_timeout").fetchone()[0] == 0
        with local._connection() as db:
            assert db.execute("PRAGMA busy_timeout").fetchone()[0] == 30000


@pytest.mark.parametrize("opener", ["page", "locked", "publish", "ledger_birth", "ledger_repair"])
def test_short_or_locked_open_does_not_reclaim(home, monkeypatch, isolated_sqlite_cache, opener):
    _cache_limit(monkeypatch, 1)
    index = _warm_index(home / "workspace")
    old, = sqlite_pool._REGISTRY.entries[index.path]
    if opener.startswith("ledger"):
        ledger = GatewayHistoryLedger(SimpleNamespace(storage=SimpleNamespace(root=home / "threads")))
        if opener == "ledger_repair":
            with ledger.connection():
                pass
            borrow = ledger.connection(blocking=False, sqlite_timeout=0.02, repair_thread="repair")
        else:
            borrow = ledger.connection()
    else:
        kind = "thread" if opener == "page" else "session_task"
        projection = SessionListIndex(home / "sessions", kind=kind, reader=lambda path: ({}, None))
        borrow = (projection._scoped_write_connection() if opener == "publish"
                  else projection._connection(projection_page=opener == "page"))
    with sqlite_connection_scope(True), borrow as db:
        expected = 0 if opener in {"page", "ledger_repair"} else 5000
        assert db.execute("PRAGMA busy_timeout").fetchone()[0] == expected
        assert not sqlite_pool.physical_sqlite_close_confirmed(old.conn)
        assert sqlite_pool._CAPACITY.cache_total == 1


@pytest.fixture
def peer(tmp_path, home):
    return next(path for owner in _OWNERS if (path := resolve_owner_home(tmp_path, owner).home_dir) != home)


def test_scope_reclaims_own_oldest_idle_before_peer(home, peer, monkeypatch, isolated_sqlite_cache):
    _cache_limit(monkeypatch, 3)
    repo = RuntimeRepository(home / "runtime.db")
    local = LocalStore(home / "local.db")
    other = RuntimeRepository(home / "other.db")
    index = _warm_index(peer / "workspace")
    warm, = sqlite_pool._REGISTRY.entries[index.path]
    opened = _observe_opens(repo, monkeypatch)
    with sqlite_connection_scope(True):
        with repo._runtime_connection():
            pass
        with local._connection():
            pass
        with repo._runtime_connection():
            pass
        assert len(opened) == 1
        with other._runtime_connection():
            assert sqlite_pool._CAPACITY.cache_total == 3
            assert not sqlite_pool.physical_sqlite_close_confirmed(warm.conn)
            assert not sqlite_pool.physical_sqlite_close_confirmed(opened[0])
            assert not sqlite_pool._CAPACITY.cached[local.db_path]
            assert sqlite_pool._CAPACITY.cached[other.db_path] == 1


def test_scope_uses_oldest_idle_across_pool_stacks(home, peer, monkeypatch, isolated_sqlite_cache):
    _cache_limit(monkeypatch, 3)
    # 归还时刻用整秒逻辑钟：真实单调钟是小数，加 60 再减回来可能差一个舍入误差而不满 60 秒。
    now = [1000.0]
    monkeypatch.setattr(sqlite_pool, "_now", lambda: now[0])
    repo = RuntimeRepository(home / "runtime.db")
    warm = _warm_index(peer / "workspace")
    registry = sqlite_pool._REGISTRY
    # 较早创建的栈先归还两条，中间另一库也归还一条。仅退役第一条后，最老空闲项在第二个栈。
    with warm.connect():
        with warm.connect():
            pass
        oldest = next(entry for entry in registry.entries[warm.path] if not entry.leased)
        now[0] += 1
        cold = _warm_index(home / "workspace")
        now[0] += 1
    assert registry.retire_idle(oldest.idle_since + sqlite_pool.SQLITE_POOL_IDLE_TIMEOUT_SECONDS, path=warm.path) == 1
    _cache_limit(monkeypatch, 2)
    with sqlite_connection_scope(True), repo._runtime_connection():
        assert warm.path in registry.entries
        assert cold.path not in registry.entries
        assert sqlite_pool._CAPACITY.cached[repo.db_path] == 1


@pytest.mark.parametrize("park_first", [True, False])
def test_scope_compares_parked_and_pooled_idle_times(home, peer, monkeypatch, isolated_sqlite_cache, park_first):
    _cache_limit(monkeypatch, 2)
    repo = RuntimeRepository(home / "runtime.db")
    parked = RuntimeRepository(peer / "runtime.db")
    if not park_first:
        index = _warm_index(home / "workspace")
    with parked_runtime_connection_reuse("lease-test"), parked._runtime_connection():
        pass
    if park_first:
        index = _warm_index(home / "workspace")
    assert sqlite_pool._CAPACITY.cache_total == 2
    with sqlite_connection_scope(True), repo._runtime_connection():
        assert sqlite_pool._CAPACITY.cached[parked.db_path] == int(not park_first)
        assert sqlite_pool._CAPACITY.cached[index.path] == int(park_first)
        assert sqlite_pool._CAPACITY.cached[repo.db_path] == 1
