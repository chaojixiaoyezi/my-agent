"""合成大历史下，空闲车道只核对仍可能变化的来源。"""
from __future__ import annotations

import json
import math
import os
import sqlite3
import subprocess
import sys
import threading
import time
from contextlib import closing
from dataclasses import replace
from functools import partial
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agent_py_agent.agent import owner_activity_index
from agent_py_agent.agent.conversation import ConversationStore
from agent_py_agent.agent.conversation.models import ConversationThread
from agent_py_agent.agent.conversation.session_tasks import SessionTaskDraft
from agent_py_agent.agent.gateway_parts import control_operation_service as ops
from agent_py_agent.agent.gateway_parts import control_service, kept_archive
from agent_py_agent.agent.gateway_parts import stop_convergence as stops
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.io import sqlite_pool
from agent_py_agent.agent.memory_store import retention_scan
from agent_py_agent.agent.memory_store.retention_models import MemoryRetentionPolicy
from agent_py_agent.agent.runtime_db.recovery_guard import (
    retire_idle_runtime_connections,
    retire_parked_runtime_connections,
)
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.runtime_db.schema import park_runtime_connections
from agent_py_agent.agent.settings.config import AgentConfig
from agent_py_agent.agent.subagents import cancellation
from agent_py_agent.agent.subagents.services.persistence.service import SubAgentPersistenceService
from agent_py_agent.agent.user_space import automatic_storage_upgrade as upgrade
from agent_py_agent.agent.user_space import kept_files, storage_migration
from agent_py_agent.agent.user_space.owner_resolver import (
    owner_identity_from_owner_id,
    resolve_owner_home_location,
)
from agent_py_agent.agent.user_space.runtime_paths import runtime_paths_for_agent
from agent_py_agent.agent.user_space.storage_lanes import StorageLaneBudget
from agent_py_agent.cli import gateway_loops as loops
from agent_py_agent.tests import test_hist_receipts as receipts
from agent_py_agent.tests.test_s2w4_due_wakeup import context_for

KEPT_VIEW = False
HISTORY = pytest.mark.parametrize("finished", [5000, 50000])
OWNERS = pytest.mark.parametrize("relative", ["local/main", "providers/feishu/users/person"])


# 函数用途: 在前后两次整文件验收里留下同口径的原始计数。
def _record(capsys, lane, size, values):
    with capsys.disabled():
        print("measure", lane, size, values, flush=True)


# 函数用途: 每页只读一次本人的策略，片内仍随时礼让前台，下一页立即遵守新的保留要求。
@OWNERS
@pytest.mark.parametrize("finished", [1000, 10000])
def test_backup_policy_once_per_page(tmp_path, relative, finished, capsys):
    owners = tmp_path / "owners"
    home = owners / relative
    db = home / "data/local_store/local.db"
    db.parent.mkdir(parents=True)
    policy = home / "retention.json"
    allow = MemoryRetentionPolicy().to_dict()
    policy.write_text(json.dumps(allow))
    for number in range(finished):
        db.with_name(f"local.db.bak-1-{number:032x}").touch()
    worker = upgrade.AutomaticStorageUpgrade(None, owners, None, 60)
    # 只按生产条数切页，排除机器负载造成的提前结束。
    budget = StorageLaneBudget(upgrade.STORAGE_LANE_SLICE_ENTRIES, None, None)
    with (patch.object(retention_scan, "_load_policy", wraps=retention_scan._load_policy) as load,
          patch.object(upgrade, "_local_page_budget", return_value=budget)):
        cursor = worker._advance_backup_expiration(home, db, {}, lambda: True)
        assert cursor and cursor["last_scanned"]
        reads = load.call_count
        _record(capsys, "policy", finished, (relative, reads))
        visits = 0

        # 函数用途: 在第二片中途打开保护，并让前台随即接管。
        def available():
            nonlocal visits
            visits += 1
            if visits == 3:
                policy.write_text(json.dumps({**allow, "legal_hold": True}))
            return visits < 5

        worker._advance_backup_expiration(home, db, cursor, available)
        with patch("agent_py_agent.agent.local_storage.shadow_rebuild.prune_expired_shadow_backups") as prune:
            assert worker._advance_backup_expiration(home, db, cursor, lambda: True) is None
            policy.write_text("{")
            assert worker._advance_backup_expiration(home, db, cursor, lambda: True) is None
            prune.assert_not_called()
        assert reads == 1
        assert visits == 5 and load.call_count == 4


# 函数用途: 在本户的正式运行库中放入已经结束的任务轮。
def _history(home, finished):
    path = home / "runtime.db"
    RuntimeRepository(path)
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute(
            "INSERT INTO task_runs(task_run_id,task_id,status,created_at,updated_at,closed_at) "
            "WITH RECURSIVE past(n) AS (VALUES(1) UNION ALL SELECT n+1 FROM past WHERE n<?) "
            "SELECT 'run-'||n,'task-'||n,'completed',1,2,2 FROM past", (finished,))
    return path


# 函数用途: 模拟一次磁盘发现送来的本人到期核对，仍由原库和原布防入口处理。
def _look(hints, path):
    key = hints._runtime_owner(path)
    revision = owner_activity_index.next_hint_revision()
    hints._runtime_notice_inflight = key, revision
    try:
        assert hints._refresh_runtime(key, loops._RuntimeWakeNotice(path, revision), False, 1) is None
    finally:
        hints._runtime_notice_inflight = None
    return key


# 函数用途: 冷户的空证明不能随着活跃实例池轮转而丢失，旧进程只写日志也要准时布防。
@OWNERS
@HISTORY
def test_wake_proof_outlives_live_pool(tmp_path, relative, finished, capsys):
    context, _, _ = context_for(tmp_path, owner_agent_pool_max_agents=1)
    home = tmp_path / "owners" / relative
    path = _history(home, finished)
    other = tmp_path / "owners/providers/feishu/users/other/runtime.db"
    hints = loops._OwnerWakeHints(context)
    try:
        with patch("agent_py_agent.agent.common.cache_freshness.cache_entry_trustworthy", return_value=True):
            key = _look(hints, path)
            _look(hints, other)
            with (patch.object(os, "stat", wraps=os.stat) as stats,
                  patch.object(os, "lstat", wraps=os.lstat) as links,
                  patch.object(sqlite3, "connect", wraps=sqlite3.connect) as opens):
                _look(hints, path)
            counts = (opens.call_count, stats.call_count + links.call_count)
            _record(capsys, "wake", finished, (relative, counts))
        due = time.time() + 600
        with closing(sqlite3.connect(path)) as reader:
            reader.execute("BEGIN")
            reader.execute("SELECT 1 FROM wake_queue LIMIT 1").fetchone()
            subprocess.run([sys.executable, "-I", "-c", """
import sqlite3, sys
conn = sqlite3.connect(sys.argv[1])
with conn:
    conn.execute("INSERT INTO wake_queue(wake_id,root_task_id,next_due_at,created_at,updated_at)"
                 " VALUES('next','waiting',?,1,1)", (float(sys.argv[2]),))
conn.close()
""", str(path), str(due)], check=True)
            _look(hints, path)
            assert hints.index.row(key)["next_wake_at"] == due
        with patch("agent_py_agent.agent.common.cache_freshness.cache_entry_trustworthy", return_value=False):
            recent = _look(hints, path)
            assert recent not in hints._runtime_verified
        with patch("agent_py_agent.agent.common.cache_freshness.cache_entry_trustworthy", return_value=True):
            _look(hints, path)
            with patch.object(sqlite3, "connect", wraps=sqlite3.connect) as opens:
                _look(hints, path)
            _record(capsys, "wake-future", finished, (relative, opens.call_count))
            assert opens.call_count == 0
        assert counts == (0, 2)
    finally:
        hints.close()


# 函数用途: 真名单和运行库稳定后，冷访不建会话库、不查表结构，发布失败或库有变化则重新核对。
@OWNERS
@HISTORY
@pytest.mark.parametrize("has_tasks", [False, True])
def test_view_rotation_quiet_until_publication(tmp_path, relative, finished, has_tasks, capsys):
    identity = owner_identity_from_owner_id(relative)
    owner = resolve_owner_home_location(tmp_path, identity)
    home = owner.owner_home_dir
    database = _history(home, finished)
    context, _, _ = context_for(tmp_path)
    context.agent.home_paths.owner_id = relative
    store = ConversationStore(runtime_paths_for_agent(None, home, owner)["conversation_workspace"])
    if relative == "local/main":
        context.agent.conversation_store = store
    stop = threading.Event()
    paths = gateway_paths_from_root(tmp_path / "gateway")
    views = loops._GatewayViewMaintenance(context, paths)
    try:
        if has_tasks:
            store.session_tasks.create(SessionTaskDraft("source", "target", "first"))
        with patch("agent_py_agent.agent.common.cache_freshness.cache_entry_trustworthy", return_value=True):
            assert any(views._visit(identity, stop) for _ in range(8))
            kept_files.close_connections(home, scope="user")
            assert any(views._visit(identity, stop) for _ in range(8))
            kept_files.close_connections(home, scope="user")
            retire_idle_runtime_connections(database)
            with (park_runtime_connections(), patch.object(os, "stat", wraps=os.stat) as stats,
                  patch.object(os, "lstat", wraps=os.lstat) as links,
                  patch.object(sqlite3, "connect", wraps=sqlite3.connect) as opens,
                  patch.object(RuntimeRepository, "_init_runtime_schema", autospec=True,
                               side_effect=RuntimeRepository._init_runtime_schema) as installs):
                assert views._visit(identity, stop)
            counts = (opens.call_count, installs.call_count, stats.call_count + links.call_count)
            closed = retire_parked_runtime_connections(database)
            _record(capsys, "view", finished, (relative, has_tasks, counts, closed))
            store.session_tasks.create(SessionTaskDraft("source", "target", "second"))
            assert not views._visit(identity, stop)
            assert any(views._visit(identity, stop) for _ in range(8))
            kept_files.close_connections(home, scope="user")
            retire_idle_runtime_connections(database)
            restarted = loops._GatewayViewMaintenance(context, paths)
            with patch.object(RuntimeRepository, "_init_runtime_schema", autospec=True,
                               side_effect=RuntimeRepository._init_runtime_schema) as installs:
                assert any(restarted._visit(identity, stop) for _ in range(8))
            assert counts == (0, 0, 2)
            assert closed == 0
            assert not installs.called
            # 旧库已经接过任务正文，名单结构还没装齐。只读快查不能挡住原来的建表入口。
            kept_files.close_connections(home, scope="user")
            retire_idle_runtime_connections(database)
            with closing(sqlite3.connect(database)) as older, older:
                older.execute("DELETE FROM metadata WHERE key='sqlite_schema_fingerprint'")
                older.execute("DROP TABLE sessiontasklist_publications")
            repair = loops._GatewayViewMaintenance(context, paths)
            assert any(repair._visit(identity, stop) for _ in range(8))
            with closing(sqlite3.connect(database)) as restored:
                assert restored.execute("SELECT count(*) FROM task_runs").fetchone()[0] == finished
                restored.execute("SELECT 1 FROM sessiontasklist_publications LIMIT 1")
    finally:
        kept_files.close_connections(home, scope="user")


# 函数用途: 走真实的子代理定位文件和规范正文，让原轮在停止退避期间转入历史。
@OWNERS
@HISTORY
def test_finished_runner_after_first_proof_check(tmp_path, relative, finished, monkeypatch, capsys):
    home = tmp_path / "owners" / relative
    _history(home, finished)
    paths = gateway_paths_from_root(home / "workspace/runtime/services/gateway")
    for folder in ("control_operations", "stop_obligations"):
        (paths.root / folder).mkdir(parents=True)
    clock = SimpleNamespace(now=receipts._NOW, monotonic=time.monotonic)
    clock.time = lambda: clock.now
    monkeypatch.setattr(ops, "time", clock)
    monkeypatch.setattr(stops, "time", clock)
    monkeypatch.setattr(stops, "_INDEXES", {})
    monkeypatch.setattr(control_service, "_request_agent_for_scope", lambda agent, scope: agent)
    number = finished + int(relative != "local/main")
    receipt = receipts._waiting(paths, number)
    run = f"run-{number}"
    manager = SimpleNamespace(workspace=home / "workspace/subagents")
    manager.persistence = SubAgentPersistenceService(manager, read_only=True)
    manager.load = manager.persistence.load
    manager.lifecycle = SimpleNamespace(checkpoint_stopped_runner=partial(cancellation.checkpoint_stopped_runner, manager))
    agent = SimpleNamespace(subagents=manager)
    locator = manager.workspace / run / "task.json"
    canonical = home / "runs/task/work/agents" / run / "canonical_state.json"
    locator.parent.mkdir(parents=True)
    canonical.parent.mkdir(parents=True)
    locator.write_text(json.dumps(dict(schema_version="subagent-state-locator.v1", run_id=run,
                                       task_workspace_dir=str(home / "runs/task"),
                                       agent_run_workspace_dir=str(canonical.parent))))
    session = dict(schema_version="runner_session_pool.v1", run_id=run, attempt_id="attempt",
                   session_id="session", started_at=10, status="running")
    task = dict(id=run, goal="工作", thought="", plan=[], status="CANCELLED", attributes={"runner_session": session})
    canonical.write_text(json.dumps(task))
    for item in (canonical, locator):
        os.utime(item, (30, 30))
    assert receipts._drain(agent, paths) == stops._STOP_CHECK_BASE_SECONDS
    clock.now += stops._STOP_CHECK_BASE_SECONDS
    with patch.object(manager.persistence, "load", wraps=manager.persistence.load) as read:
        with patch.object(manager, "load", read):
            assert receipts._drain(agent, paths) == 2 * stops._STOP_CHECK_BASE_SECONDS
        repeated = read.call_count
    # 坏记录和已经退出的后继会话都不能证明原代退出。
    canonical.write_text("{")
    clock.now += 2 * stops._STOP_CHECK_BASE_SECONDS
    assert receipts._drain(agent, paths) == 4 * stops._STOP_CHECK_BASE_SECONDS
    task["attributes"] = dict(runner_session=dict(session, attempt_id="next", status="completed", ended_at=20))
    canonical.write_text(json.dumps(task))
    clock.now += 4 * stops._STOP_CHECK_BASE_SECONDS
    assert receipts._drain(agent, paths) == 8 * stops._STOP_CHECK_BASE_SECONDS
    # 只有原会话的物证有效，不能借后继会话结清。
    task["attributes"] = dict(runner_session=dict(session, attempt_id="next", session_id="new"),
                              runner_session_history=[dict(session, status="completed", ended_at=20)])
    staged = canonical.with_suffix(".next")
    staged.write_text(json.dumps(task))
    subprocess.run([sys.executable, "-I", "-c", "import os,sys; os.replace(sys.argv[1],sys.argv[2])",
                    staged, canonical], check=True)
    clock.now += 8 * stops._STOP_CHECK_BASE_SECONDS
    with patch.object(cancellation, "runner_attempt_occupies_slot", return_value=True):
        assert receipts._drain(agent, paths) == 16 * stops._STOP_CHECK_BASE_SECONDS
    clock.now += 16 * stops._STOP_CHECK_BASE_SECONDS
    remaining = receipts._drain(agent, paths)
    _record(capsys, "stop", finished, (relative, repeated, remaining))
    saved = ops.read_gateway_control_operation(paths, receipt.operation_id)
    assert remaining is None and saved.result["details"]["convergence"]["identity_observation_closed"]
    assert saved.state == "physical_exit_unconfirmed"
    assert repeated == 0
    stops._INDEXES.clear()
    clock.now += stops._STOP_QUIET_MAX_SECONDS
    assert receipts._drain(agent, paths) is None


# 函数用途: 在新控制器上走完指定用户的四域，统计实际进入归档入口的次数。
def _archive_pass(context, home):
    controller = loops._GatewayStorageMigrationController(context)
    controller._owner = home
    with patch.object(storage_migration, "run_storage_migration_slice",
                      wraps=storage_migration.run_storage_migration_slice) as run:
        for _ in storage_migration.DOMAIN_ORDER:
            controller.tick()
            if controller._owner is None:
                break
        assert controller._owner is None and not controller._retry and not controller._backlog
        return run.call_count


# 函数用途: 真实 SQLite 开关空日志不重做四域，另一进程提交和损坏的完结票仍须实查。
@OWNERS
@HISTORY
def test_migration_restart_with_empty_wal(tmp_path, relative, finished, capsys):
    home = tmp_path / "owners" / relative
    path = _history(home, finished)
    retire_idle_runtime_connections(path)
    context, _, _ = context_for(tmp_path)
    config = AgentConfig(storage_migration_cpu_budget_percent=100, retention_scan_slice_entries=128,
                         retention_scan_slice_ms=75)
    context.agent.config = config
    budget = storage_migration.storage_migration_slice_budget(config)
    domains = len(storage_migration.DOMAIN_ORDER)
    for _ in range(3 * domains):
        storage_migration.run_storage_migration_slice(home, **{**budget, "slice_seconds": 30})
    retire_idle_runtime_connections(path)
    wal = home / "runtime.db-wal"
    with closing(sqlite3.connect(path)) as reader:
        assert reader.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone() == (0, 0, 0)
        assert wal.stat().st_size == 0
        assert _archive_pass(context, home) == domains
    assert not wal.exists()
    removed = _archive_pass(context, home)
    with closing(sqlite3.connect(path)) as reader:
        reader.execute("BEGIN")
        reader.execute("SELECT 1 FROM task_runs LIMIT 1").fetchone()
        assert wal.stat().st_size == 0
        created = _archive_pass(context, home)
        subprocess.run([sys.executable, "-I", "-c", """
import sqlite3, sys
conn = sqlite3.connect(sys.argv[1])
with conn:
    conn.execute("UPDATE task_runs SET updated_at=3 WHERE task_run_id='run-1'")
conn.close()
""", str(path)], check=True)
        assert wal.stat().st_size > 0
        assert _archive_pass(context, home) == domains
    assert _archive_pass(context, home) == domains
    mark = home / "data/storage-migration/migration-idle.json"
    mark.write_text("{")
    assert _archive_pass(context, home) == domains
    assert _archive_pass(context, home) == 0
    _record(capsys, "migration", finished, (relative, removed, created))
    assert (removed, created) == (0, 0)


# 函数用途: 合包目录的存在性只查一次，不能跟随换入的链接。
@OWNERS
@HISTORY
def test_pack_directory_probe(tmp_path, relative, finished, capsys):
    home = tmp_path / "owners" / relative
    path = _history(home, finished)
    linked = home / "linked"
    linked.symlink_to(home, target_is_directory=True)
    probe = loops._GatewayStorageMigrationController._pack_source_present
    assert not probe(linked) and not probe(path) and not probe(home / "missing")
    with patch.object(os, "stat", wraps=os.stat) as stats, patch.object(os, "lstat", wraps=os.lstat) as links:
        assert probe(home)
    _record(capsys, "directory", finished, (relative, stats.call_count + links.call_count))
    assert stats.call_count + links.call_count == (2 if os.name == "nt" else 1)


# 函数用途: 退役时只需核对目录和未结登记或损坏原件，登记消失或原地修好时立即交还原扫描。
@pytest.mark.parametrize("finished", [1000, 10000])
@pytest.mark.parametrize("registered", [False, True])
def test_control_proof_checks_each_source_once(tmp_path, finished, registered, monkeypatch, capsys):
    paths = gateway_paths_from_root(tmp_path / "gateway")
    for folder in ("control_operations", "stop_obligations"):
        (paths.root / folder).mkdir(parents=True)
    for number in range(finished):
        receipts._store(paths, receipts._receipt(number))
    clock = SimpleNamespace(time=lambda: receipts._NOW, monotonic=time.monotonic)
    for module in (ops, stops, loops):
        monkeypatch.setattr(module, "time", clock)
    monkeypatch.setattr(stops, "_INDEXES", {})
    if registered:
        waiting = receipts._waiting(paths, finished)
        name = waiting.operation_id
        assert stops.due_stop_obligations(paths)[0]
        stops.mark_stop_obligation_state(paths, name, receipts._NOW - receipts.DAY, manifest=waiting.stop_manifest)
        stops.defer_stop_obligation(paths, name, now=receipts._NOW, quiet_until=math.inf)
        changed = paths.root / "stop_obligations" / (name + ".json")
        os.utime(changed.parent, (30, 30))
    else:
        broken = replace(receipts._receipt(finished), updated_at=receipts._NOW - 9 * receipts.DAY)
        changed = receipts._store(paths, broken)
        changed.write_text("{")
        os.utime(changed, (30, 30))
    receipts._settle_directory(paths)
    assert receipts._pass(paths) == 0
    proof = ops._CONTROL_RETENTION_PROOFS[paths.root]
    assert bool(proof.registration_stamp) == registered and bool(proof.recheck) != registered
    dispatcher = object.__new__(loops._RequestDispatcher)
    dispatcher.paths = paths
    dispatcher.bootstrap_agent = SimpleNamespace(config=AgentConfig(
        gateway_control_operation_retention_days=7, retention_scan_slice_entries=128, retention_scan_slice_ms=75))
    dispatcher._log_connection_budget = lambda background: None
    with patch.object(sqlite_pool, "schedule_idle_retirement", return_value=False) as retire:
        with receipts._fs_calls() as counts:
            assert not dispatcher._retain_control_operations_once()["budget_exhausted"]
        if registered:
            changed.unlink()
        else:
            changed.write_text(json.dumps(broken.to_dict()))
        with patch.object(ops, "_scan_control_receipts", wraps=ops._scan_control_receipts) as scan:
            dispatcher._retain_control_operations_once()
            assert scan.called
        assert retire.call_count == 2
        if not registered:
            assert not changed.exists()
    receipts._cold(paths)
    _record(capsys, "control", finished, (registered, counts.total()))
    assert counts.total() == 2, counts


# 函数用途: 验证网关本身的归档在两轮之间不走目录和策略，到了原来的时刻照常进入。
@HISTORY
def test_host_pack_keeps_the_original_due_time(tmp_path, finished, monkeypatch, capsys):
    context, _, _ = context_for(tmp_path)
    context.agent.config = AgentConfig(storage_migration_cpu_budget_percent=100)
    paths = gateway_paths_from_root(context.agent.home_paths.owner_home_dir / "workspace/runtime/services/gateway")
    paths.terminal.mkdir(parents=True)
    monkeypatch.setattr(kept_archive, "_ROUNDS", {})
    kept_files.enable_gateway_on_startup(paths.root)
    try:
        with kept_files.transaction(paths.root) as conn:
            conn.execute(
                "INSERT INTO kept_files(family,key,body,mtime_ns,revision) "
                "WITH RECURSIVE past(n) AS (VALUES(1) UNION ALL SELECT n+1 FROM past WHERE n<?) "
                "SELECT 'gateway_request_terminal','r-'||n||'.json',"
                "cast(json_object('request_id','r-'||n,'state','completed') as blob),?,1 FROM past",
                (finished, time.time_ns()))
        controller = loops._GatewayStorageMigrationController(context)
        controller._pack_paths = paths
        now = time.time()
        assert kept_archive.kept_round_due(paths, now)
        kept_archive.finish_kept_round(paths, now)
        with receipts._fs_calls() as calls, patch.object(controller, "_pack_slice", wraps=controller._pack_slice) as pack:
            controller._host_pack_turn()
        due = now + kept_archive._ROUND_INTERVAL_SECONDS
        clock = SimpleNamespace(time=lambda: due, monotonic=time.monotonic)
        with patch.object(loops, "time", clock), patch.object(controller, "_pack_slice", return_value=True) as expired:
            assert controller._host_pack_turn()
            expired.assert_called_once_with("gateway_terminal", paths)
            assert controller._host_pending
        _record(capsys, "host", finished, (calls.total(), pack.call_count))
        assert (calls.total(), pack.call_count) == (0, 0)
    finally:
        kept_files.close_connections(paths.root, scope="gateway")


# 函数用途: 通过到期索引的真实提交通知核实期限，只有上次已经发表的未来期限可以免重写。
@HISTORY
@OWNERS
def test_scheduler_same_future_due(tmp_path, relative, finished, capsys):
    context, _, index = context_for(tmp_path)
    path = _history(tmp_path / "owners" / relative, finished)
    hints = loops._OwnerWakeHints(context)
    owner = hints._runtime_owner(path)
    identity = dict(zip(("provider", "kind", "id"), owner, strict=True))

    # 函数用途: 按投影工位领取本次通知，不论一轮里发了几次都只有最新一项。
    def deliver():
        notice = hints._due_notices.popitem(last=False)
        hints._due_notice_inflight = notice
        hints._refresh_due_notice(*notice, 1)

    future = time.time() + 600
    try:
        index.publish_due(identity, future, now=1)
        deliver()
        assert hints.index.row(owner)["next_job_due_at"] == future
        index.publish_due(identity, future, now=2)
        with patch.object(hints.index, "note_deadline", wraps=hints.index.note_deadline) as write:
            deliver()
        earlier = future - 60
        index.publish_due(identity, earlier, now=3)
        with patch.object(hints.index, "note_deadline", side_effect=BlockingIOError("busy")):
            deliver()
        assert hints._hint_failures == 1
        index.publish_due(identity, earlier, now=4)
        deliver()
        assert hints.index.row(owner)["next_job_due_at"] == earlier
        index.publish_due(identity, 0, now=5)
        deliver()
        assert hints.index.row(owner)["next_job_due_at"] is None
        _record(capsys, "scheduler", finished, (relative, write.call_count))
        assert write.call_count == 0
    finally:
        hints.close()


# 函数用途: 给实际飞书工作区写入同格式的历史会话，避免拿大量空目录充当冷户。
def _past_threads(owner, count):
    home = owner.owner_home_dir
    root = runtime_paths_for_agent(None, home, owner)["conversation_workspace"]
    store = ConversationStore(root)
    directory = store.storage.threads_dir
    kept_files.active_dir(directory)
    target = kept_files.resolve_kept_dir_ref(directory)
    owner_id = home.relative_to(owner.root / "owners").as_posix()
    thread = ConversationThread(thread_id="thread", canonical_user_id=owner.identity.owner_id, owner_id=owner_id)
    payload = thread.to_dict()
    with kept_files.transaction(home, scope="user") as conn:
        for number in range(count):
            key = f"thread-{number}"
            payload["thread_id"] = key
            kept_files._save_user_row(conn, target.family, target.key_prefix + key + ".json",
                                      json.dumps(payload).encode(), number + 1)
    assert store.threads.require(f"thread-{count - 1}").owner_id == owner_id
    kept_files.close_connections(home, scope="user")
    retire_idle_runtime_connections(home / "runtime.db")


# 函数用途: 一整轮 1144 人，每人有独立运行库，一人有长会话史。观察第二圈的全部文件调用。
@pytest.mark.parametrize(("finished", "threads"), [(1000, 4500), (10000, 45000)])
def test_runtime_projection_full_rotation(tmp_path, finished, threads, capsys):
    context, _, _ = context_for(tmp_path)
    people = tmp_path / "owners"
    paths = [_history(people / "local/main", finished)]
    retire_idle_runtime_connections(paths[0])
    with closing(sqlite3.connect(paths[0])) as source:
        for number in range(1143):
            home = people / "providers/feishu/users" / f"person-{number}"
            home.mkdir(parents=True)
            path = home / "runtime.db"
            with closing(sqlite3.connect(path)) as dest:
                source.backup(dest)
            paths.append(path)
    identity = owner_identity_from_owner_id("providers/feishu/users/person-0")
    _past_threads(resolve_owner_home_location(tmp_path, identity), threads)
    hints = loops._OwnerWakeHints(context)
    try:
        with patch("agent_py_agent.agent.common.cache_freshness.cache_entry_trustworthy", return_value=True):
            for path in paths:
                _look(hints, path)
            with receipts._fs_calls() as calls, patch.object(sqlite3, "connect", wraps=sqlite3.connect) as opens:
                for path in paths:
                    _look(hints, path)
            _record(capsys, "rotation", finished, (threads, opens.call_count, calls.total()))
            assert opens.call_count == 0 and calls.total() <= 2 * len(paths)
    finally:
        hints.close()


# 函数用途: 只有上次已核实为空的库才能在冷起免读，坏页和外部进程的新唤醒都要回到真实查询。
@HISTORY
@OWNERS
def test_cold_empty_wake_after_restart(tmp_path, relative, finished):
    context, _, _ = context_for(tmp_path)
    path = _history(tmp_path / "owners" / relative, finished)
    context.paths = gateway_paths_from_root(tmp_path / "gateway")
    context.paths.root.mkdir()
    kept_files.enable_gateway_on_startup(context.paths.root)

    # 函数用途: 每次都重建投影工位，并把本次实际进入的运行库查询记下来。
    def boot():
        hints = loops._OwnerWakeHints(context)
        try:
            with (patch("agent_py_agent.agent.common.cache_freshness.cache_entry_trustworthy", return_value=True),
                  patch.object(RuntimeRepository, "runtime_wake_page", autospec=True,
                               side_effect=RuntimeRepository.runtime_wake_page) as read):
                key = _look(hints, path)
            return read.call_count, hints._runtime_armed.get(key)
        finally:
            hints.close()

    assert boot() == (1, None)
    assert boot() == (0, None)
    cache = context.paths.root / "projection_state/runtime_wake_empty.bin"
    cache.write_bytes(b"truncated")
    assert boot() == (1, None)
    assert boot() == (0, None)
    due = time.time() + 90
    subprocess.run([sys.executable, "-I", "-c", """
import sqlite3,sys
conn = sqlite3.connect(sys.argv[1])
with conn:
    conn.execute("INSERT INTO wake_queue(wake_id,root_task_id,next_due_at,created_at,updated_at)"
                 " VALUES('soon','task-1',?,1,1)", (float(sys.argv[2]),))
conn.close()
""", str(path), str(due)], check=True)
    assert boot() == (1, due)
    assert boot() == (1, due)
