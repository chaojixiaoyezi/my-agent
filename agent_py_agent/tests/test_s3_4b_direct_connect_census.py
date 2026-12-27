"""S3-4b：直接 sqlite3.connect 的普查收口。

锁定：
- 生产代码里剩下的 sqlite3.connect 只在登记的位置：预算、代次门、作用域、连接池这些包装内部（外层已预约额度），
  或者 :memory:、匿名临时库、进程私有缓存这类不与他人共用库文件的连接。其余一律经 open_budgeted_sqlite 计入统一额度。
  新增直连要么改走预算，要么在 _REGISTERED 里登记理由。
- open_budgeted_sqlite 接受调用方自己的 sqlite3.Connection 子类并保留其行为（例如退出 with 即关闭），关闭时归还额度；
  非 sqlite3.Connection 子类仍拒绝。
- 本线程经预算打开的连接处在事务中时，容量不足的普通预约立即拒绝（skipped_in_transaction），不进入等待；
  事务结束后照常有界等待。
- 预算连接没有关闭就被回收时，额度由回收归还并计数（budgeted_collected_unclosed）。
- 每个线程记下的预算连接只保留未关闭的，反复开关不会让记录无限增长。
- 改走预算的位点确实经过预约：活动索引建库、作用域外直接打开的投影连接。
"""
from __future__ import annotations

import ast
import gc
import sqlite3
import threading
import time
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.io import sqlite_pool
from agent_py_agent.agent.io.sqlite_scope import connect_projection_sqlite
from agent_py_agent.agent.observability import health_metrics
from agent_py_agent.agent.runtime_db.recovery_guard import RuntimeDatabaseDeferred

_PACKAGE = Path(__file__).resolve().parents[1]

# (文件, 所在函数) -> (调用次数, 为什么不经 open_budgeted_sqlite)
_REGISTERED = {
    ("agent/io/sqlite_pool.py", "open_budgeted_sqlite"): (1, "预算入口本身"),
    ("agent/io/readonly_sqlite.py", "connect"): (2, "只读投影：guarded_runtime_connect 按只读车道预约"),
    ("agent/io/sqlite_scope.py", "connect_projection_sqlite"): (1, "作用域/代次门工厂；直接调用方传 budgeted=True"),
    ("agent/io/sqlite_recovery.py", "_candidate_connection"): (1, "guarded_runtime_connect 内"),
    ("agent/runtime_db/salvage.py", "_source_pinned_connection"): (1, "guarded_runtime_connect 内"),
    ("agent/runtime_db/salvage.py", "_recovery_connection"): (1, "guarded_runtime_connect 内"),
    # 2026-11-27：_runtime_connect 的原生打开移入内嵌开启方 open_native（停放打开前先取库与代次锁身份），仍由 guarded_runtime_connect 调用。
    ("agent/runtime_db/schema.py", "open_native"): (1, "guarded_runtime_connect 内"),
    ("agent/subagents/services/persistence/run_index.py", "_open_verified"): (1, "PooledSqlite 打开时预约"),
    ("agent/conversation/checkpoint_offset_store.py", "connect"): (1, "scoped_connection 工厂"),
    ("agent/conversation/immutable_node_store.py", "connect"): (1, "scoped_connection 工厂"),
    ("agent/gateway_parts/history_ledger.py", "connect"): (1, "scoped_connection 工厂"),
    ("agent/owner_snapshot_cache.py", "connect"): (1, "scoped_connection 工厂"),
    ("agent/local_storage/schema.py", "_connect"): (2, "scoped_connection 工厂（常规连接与只读回退分支）"),
    ("agent/local_storage/schema.py", "connect"): (1, "guarded_runtime_connect 内：后台把日志折进检索库"),
    ("agent/common/runtime_manifest.py", "_static_manifest"): (1, ":memory: 读 SQLite 版本"),
    ("agent/common/native_repairs.py", "loaded_sqlite_source_id"): (1, ":memory: 读 SQLite 源码标识"),
    ("agent/subagents/services/persistence/run_index.py", "_no_runs_yet"): (1, ":memory: 空工作区只读空索引，不落盘不共用"),
    ("agent/runtime_db/schema.py", "nobody_connection"): (1, ":memory: 不存在用户的空库视图，不落盘不共用"),
    ("agent/user_space/storage_export.py", "_scratch"): (1, ":memory: 仅反序列化并只读核验独立的导回页像，不打开共享库"),
    ("agent/user_space/owner_directory_index.py", "__init__"): (1, "匿名临时库，SQLite 自建自删，不落 owner 目录"),
    ("agent/conversation/thread_ready_index.py", "put"): (1, "空文件名的 SQLite 匿名临时库，连接关闭即删除"),
    ("agent/conversation/claim_activity_projection.py", "_connection"): (1, "进程私有临时目录里的单条缓存连接，无人共用"),
    # 2026-12-23 fc 合并存储：一次性只读搬迁旧小库与退回 1208 离线导回旧文件，不走运行时共享池。
    ("agent/user_space/kept_files.py", "database"): (1, "一次性只读打开待退役的旧小库完成搬迁"),
    # 2026-12-25：网关主库坏了自己换新。两处都在单实例启动锁里、连接池还没有打开这个库之前，用完即关。
    ("agent/user_space/gateway_db_rescue.py", "_intact"): (1, "启动时整库查一遍，关上时不许把 WAL 并进坏库"),
    ("agent/user_space/gateway_db_rescue.py", "_readable_rows"): (1, "启动时只读打开已改名留在旁边的坏库，读出还看得见的记录"),
    ("agent/adapter/ingress_index.py", "open_retired_sqlite"): (1, "一次性打开待退役的旧入站索引库完成搬迁"),
    ("agent/gateway_parts/runtime_file_retention.py", "_migrate_legacy_segment_index"): (1, "一次性只读打开旧段索引库完成搬迁"),
    ("agent/gateway_parts/runtime_file_retention.py", "export_terminal_segments_to_legacy"): (1, "退回 1208 离线导出旧段索引库"),
    ("agent/conversation/guidance_pending_index.py", "export_guidance_to_files"): (1, "退回 1208 离线导出旧插话索引库"),
    ("agent/conversation/session_list_index.py", "export_session_task_list_projections"): (1, "退回 1208 离线导出旧会话列表投影库"),
    ("agent/gateway_parts/history_ledger.py", "export_gateway_history_for_1208"): (1, "退回 1208 离线导出旧网关历史账本库"),
    ("agent/observability/task_call_retention.py", "export_task_calls_sqlite_for_rollback"): (1, "退回 1208 离线导出旧工具调用库"),
    ("agent/owner_activity_index.py", "_export_owner_activity"): (1, "退回 1208 离线导出旧活跃索引库"),
    ("agent/user_space/fr_export_fc_e.py", "_database_is_there"): (1, "退回 1208 离线只读核验已有导回库"),
    ("agent/user_space/fr_export_state.py", "_forget_ledger_positions"): (1, "退回 1208 离线清空旧用量索引里的账本位置"),
    ("agent/user_space/fr_export_state.py", "_verify_existing_retirement_sqlite"): (1, "退回 1208 离线只读核对原来的退役记录"),
    ("agent/user_space/fr_export_state.py", "_build_legacy_owner_usage_sqlite"): (1, "退回 1208 离线写出旧用量索引"),
    ("agent/user_space/fr_export_fc_e.py", "_write_legacy_session_sqlite"): (1, "退回 1208 离线写出旧会话 SQLite"),
}


def _direct_connects():
    found = Counter()
    for path in sorted(_PACKAGE.rglob("*.py")):
        relative = path.relative_to(_PACKAGE).as_posix()
        if relative.startswith("tests/"):
            continue
        source = path.read_text(encoding="utf-8")
        if "sqlite3.connect(" not in source:
            continue
        tree = ast.parse(source)
        functions = [node for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))]
        for node in ast.walk(tree):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "connect"
                    and isinstance(node.func.value, ast.Name) and node.func.value.id == "sqlite3"):
                owners = [f for f in functions if f.lineno <= node.lineno <= f.end_lineno]
                owner = min(owners, key=lambda f: f.end_lineno - f.lineno).name if owners else "<module>"
                if (relative, owner) == ("agent/conversation/thread_ready_index.py", "put"):
                    # 这项登记只覆盖匿名临时库；改成持久路径就必须重新走预算审查。
                    assert node.args and isinstance(node.args[0], ast.Constant) and node.args[0].value == ""
                if (relative, owner) in {
                    ("agent/user_space/storage_export.py", "_scratch"),
                    ("agent/subagents/services/persistence/run_index.py", "_no_runs_yet"),
                    ("agent/runtime_db/schema.py", "nobody_connection"),
                }:
                    assert node.args and isinstance(node.args[0], ast.Constant) and node.args[0].value == ":memory:"
                found[(relative, owner)] += 1
    return found


def test_every_remaining_direct_connect_is_registered():
    found = _direct_connects()
    expected = Counter({site: count for site, (count, _) in _REGISTERED.items()})
    unregistered = {site: count for site, count in found.items() if expected.get(site) != count}
    stale = {site: count for site, count in expected.items() if found.get(site) != count}
    assert not unregistered and not stale, (
        f"新增或变化的直接 sqlite3.connect：{unregistered}；登记里已不存在的：{stale}。"
        "改走 open_budgeted_sqlite，或者在 _REGISTERED 登记它为什么已在额度之内")


# 函数用途: 独立账本，FD 软限放宽，便于只看每库计数。
@pytest.fixture
def ledger(monkeypatch):
    fresh = sqlite_pool._CapacityLedger()
    monkeypatch.setattr(sqlite_pool, "_CAPACITY", fresh)
    monkeypatch.setattr(sqlite_pool, "_fd_soft_limit", lambda: 100_000)
    return fresh


def _booked(ledger, path):
    return ledger.by_db.get(("sqlite", sqlite_pool._absolute(path), sqlite_pool.capacity_class()), 0)


class _ClosingOnExit(sqlite3.Connection):
    def __exit__(self, exc_type, exc_value, traceback):
        try:
            return super().__exit__(exc_type, exc_value, traceback)
        finally:
            self.close()


def test_a_callers_connection_class_keeps_its_behaviour_and_returns_capacity(tmp_path, ledger):
    path = tmp_path / "closing.db"
    with sqlite_pool.open_budgeted_sqlite(path, factory=_ClosingOnExit) as conn:
        assert isinstance(conn, _ClosingOnExit)
        conn.execute("CREATE TABLE proof(value INTEGER)")
        assert _booked(ledger, path) == 1
    assert sqlite_pool.physical_sqlite_close_confirmed(conn) and _booked(ledger, path) == 0
    with pytest.raises(TypeError):
        sqlite_pool.open_budgeted_sqlite(path, factory=object)
    assert _booked(ledger, path) == 0


def test_a_budgeted_transaction_refuses_instead_of_waiting(tmp_path, monkeypatch, ledger):
    monkeypatch.setattr(sqlite_pool, "SQLITE_CONNECTIONS_PER_DB_COUNT", 1)
    monkeypatch.setattr(sqlite_pool, "_APPLIED_LIMITS", sqlite_pool._AppliedSqliteLimits())
    busy, other = tmp_path / "busy.db", tmp_path / "other.db"
    holder = sqlite_pool.open_budgeted_sqlite(busy, check_same_thread=False)
    writer = sqlite_pool.open_budgeted_sqlite(other)
    try:
        writer.execute("BEGIN IMMEDIATE")
        assert sqlite_pool.thread_holds_sqlite_transaction()
        started = time.monotonic()
        with pytest.raises(RuntimeDatabaseDeferred) as refused:
            sqlite_pool.open_budgeted_sqlite(busy, timeout=5)
        assert time.monotonic() - started < sqlite_pool.SQLITE_POOLED_CAPACITY_WAIT_SECONDS / 2
        assert refused.value.admission_wait == "skipped_in_transaction"
        writer.rollback()
        assert not sqlite_pool.thread_holds_sqlite_transaction()
        # 事务结束后照常排队：另一线程稍后归还，本线程在等待上限内拿到。
        timer = threading.Timer(0.05, holder.close)
        timer.start()
        sqlite_pool.open_budgeted_sqlite(busy, timeout=5).close()
        timer.join()
    finally:
        holder.close()
        writer.close()
    assert _booked(ledger, busy) == 0 and _booked(ledger, other) == 0


def test_an_unclosed_budgeted_connection_returns_its_capacity_when_collected(tmp_path, ledger):
    path = tmp_path / "leaked.db"
    before = health_metrics.SQLITE_ADMISSION.snapshot().get("budgeted_collected_unclosed", 0)
    conn = sqlite_pool.open_budgeted_sqlite(path)
    conn.execute("CREATE TABLE proof(value INTEGER)")
    assert _booked(ledger, path) == 1
    del conn
    gc.collect()
    # S3 复审 D-P1-1：回收现场只排队，额度由下一次预约、闲置退役或快照在账本锁外归还。
    sqlite_pool.drain_collected_releases()
    assert _booked(ledger, path) == 0
    assert health_metrics.SQLITE_ADMISSION.snapshot().get("budgeted_collected_unclosed", 0) - before == 1
    sqlite_pool.open_budgeted_sqlite(path).close()  # 正常关闭不计数
    assert health_metrics.SQLITE_ADMISSION.snapshot().get("budgeted_collected_unclosed", 0) - before == 1



def test_the_per_thread_record_of_budgeted_connections_stays_bounded(tmp_path, ledger):
    path = tmp_path / "many.db"
    for _ in range(3 * sqlite_pool._BUDGETED_PRUNE_AT_COUNT):
        sqlite_pool.open_budgeted_sqlite(path).close()
    assert len(sqlite_pool._BUDGETED_OPENED.refs) <= sqlite_pool._BUDGETED_PRUNE_AT_COUNT

def _record_reservations(monkeypatch):
    reserved = []
    real = sqlite_pool.reserve_sqlite_connection

    def recording(path, **options):
        reserved.append(sqlite_pool._absolute(path))
        return real(path, **options)

    monkeypatch.setattr(sqlite_pool, "reserve_sqlite_connection", recording)
    return reserved


def test_the_activity_index_opens_through_the_budget(tmp_path, monkeypatch, ledger):
    from agent_py_agent.agent.owner_activity_index import OwnerActivityIndex

    path = tmp_path / "activity.sqlite"
    reserved = _record_reservations(monkeypatch)
    OwnerActivityIndex(path)
    assert reserved == [sqlite_pool._absolute(path)] and _booked(ledger, path) == 0


@pytest.mark.parametrize("budgeted", [True, False])
def test_a_direct_projection_open_is_budgeted_only_when_asked(tmp_path, monkeypatch, ledger, budgeted):
    path = tmp_path / "projection.sqlite"
    with sqlite3.connect(path) as seed:
        seed.execute("CREATE TABLE proof(value INTEGER)")
    seed.close()
    reserved = _record_reservations(monkeypatch)
    conn = connect_projection_sqlite(path, read_only=True, timeout=0, budgeted=budgeted)
    try:
        assert _booked(ledger, path) == (1 if budgeted else 0)
    finally:
        conn.close()
    assert reserved == ([sqlite_pool._absolute(path)] if budgeted else []) and _booked(ledger, path) == 0


def test_migration_backup_archive_charges_the_file_for_both_uri_modes(tmp_path, ledger):
    from agent_py_agent.agent.memory_store.migration import open_migration_backup_database
    from agent_py_agent.agent.memory_store.migration_backup_archive import ROOT

    parent = tmp_path.joinpath(*ROOT)
    parent.mkdir(parents=True)
    path = parent / "synthetic.mbak"
    with open_migration_backup_database(tmp_path, path.name, writable=True, create=True) as db:
        assert _booked(ledger, path) == 1
        assert db.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
        assert db.execute("PRAGMA trusted_schema").fetchone()[0] == 0
        db.execute("CREATE TABLE proof(value INTEGER)")
        db.execute("INSERT INTO proof VALUES (7)")
    assert _booked(ledger, path) == 0

    with open_migration_backup_database(tmp_path, path.name) as db:
        assert _booked(ledger, path) == 1
        assert db.execute("PRAGMA query_only").fetchone()[0] == 1
        assert db.execute("SELECT value FROM proof").fetchone()[0] == 7
    assert _booked(ledger, path) == 0


def test_migration_archive_refused_by_budget_does_not_create_a_stage(tmp_path, monkeypatch, ledger):
    from agent_py_agent.agent.memory_store.migration import open_migration_backup_database
    from agent_py_agent.agent.memory_store.migration_backup_archive import ROOT

    monkeypatch.setattr(sqlite_pool, "SQLITE_CONNECTIONS_PER_DB_COUNT", 1)
    monkeypatch.setattr(sqlite_pool, "_APPLIED_LIMITS", sqlite_pool._AppliedSqliteLimits())
    parent = tmp_path.joinpath(*ROOT)
    parent.mkdir(parents=True)
    path = parent / "synthetic-stage"
    ticket = sqlite_pool.reserve_sqlite_connection(path)
    try:
        with pytest.raises(RuntimeDatabaseDeferred) as refused:
            with open_migration_backup_database(tmp_path, path.name, writable=True, create=True):
                pass
        assert refused.value.effect_outcome == "not_started"
        assert not path.exists()
    finally:
        ticket.release()
    assert _booked(ledger, path) == 0


def test_migration_budget_refusal_retains_existing_stage_and_cursor(tmp_path, monkeypatch, ledger):
    from agent_py_agent.agent.memory_store import migration_backup_pack as pack
    from agent_py_agent.agent.memory_store.migration import open_migration_backup_database
    from agent_py_agent.agent.memory_store.migration_backup_archive import ROOT
    from agent_py_agent.agent.memory_store.retention_scan_budget import RetentionScanBudget
    from agent_py_agent.agent.user_space.owner_maintenance import run_memory_backup_page

    monkeypatch.setattr(sqlite_pool, "SQLITE_CONNECTIONS_PER_DB_COUNT", 1)
    monkeypatch.setattr(sqlite_pool, "_APPLIED_LIMITS", sqlite_pool._AppliedSqliteLimits())
    active = {"run": "memory-v2-20270101T000000000000Z-aaaaaaaaaaaa", "token": "b" * 24, "step": "build"}
    _, stage, _, _ = pack._names(active)
    parent = tmp_path.joinpath(*ROOT)
    parent.mkdir(parents=True)
    path = parent / stage
    with open_migration_backup_database(tmp_path, stage, writable=True, create=True) as db:
        db.execute("CREATE TABLE proof(value INTEGER)")
        db.execute("INSERT INTO proof VALUES (7)")
    original = path.read_bytes()
    cursor = {"phase": "stock", "active": dict(active), "pending": []}

    def reach_existing_stage(root, current, _now, _pending, _budget, _owner_id, open_archive):
        assert current == active
        with open_archive(root, stage, writable=True):
            pytest.fail("a refused connection cannot reach the archive transaction")

    monkeypatch.setattr(pack, "_advance_active", reach_existing_stage)
    ticket = sqlite_pool.reserve_sqlite_connection(path)
    try:
        budget = RetentionScanBudget(2, 4096, time.monotonic() + 30)
        with pytest.raises(RuntimeDatabaseDeferred) as refused:
            run_memory_backup_page(SimpleNamespace(root=tmp_path), cursor, 10, budget)
        assert refused.value.reason == "sqlite_connection_capacity_database"
        assert path.read_bytes() == original
        assert cursor == {"phase": "stock", "active": active, "pending": []}
    finally:
        ticket.release()
    assert _booked(ledger, path) == 0
