"""停服时损坏一份派生库，下一拍仍按主账办事。"""
from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from agent_py_agent.agent.conversation import (
    BackgroundMainAgentRuntime,
    BackgroundMainAgentScheduler,
)
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts.paths import gateway_paths
from agent_py_agent.agent.io import sqlite_pool, sqlite_recovery, sqlite_scope
from agent_py_agent.agent.io.sqlite_scope import sqlite_owner_lane
from agent_py_agent.agent.runtime_db.recovery_guard import (
    RuntimeDatabaseDeferred,
    RuntimeDatabaseRecoveryRequired,
)
from agent_py_agent.agent.scheduler import due_index
from agent_py_agent.agent.scheduler.dispatch import SchedulerTickPage
from agent_py_agent.agent.scheduler.due_index import SchedulerClaimClock, SchedulerDueIndexError
from agent_py_agent.agent.scheduler.repository import SchedulerRunFinish
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space import storage_activation as activation
from agent_py_agent.agent.user_space import storage_control as control
from agent_py_agent.agent.user_space.owner_quota import OwnerQuotaAdmission
from agent_py_agent.tests.support.sqlite_cache import (
    isolated_sqlite_cache as isolated_sqlite_cache,
)
from agent_py_agent.tests.test_scheduler_runtime import _Backend, _create_job, _RetryDelivery

pytestmark = pytest.mark.usefixtures("isolated_sqlite_cache")
DAMAGE = pytest.mark.parametrize("damage", ["half", "header", "index", "wal"])
OWNERS = ("local/main", "providers/feishu/users/ou_clock")


# 函数用途: 在普通终端和飞书各建一个真正的到期任务，只有模型和收件端在内存中。
@pytest.fixture(params=["tui", "feishu"])
def monitor(tmp_path, request):
    local = request.param == "tui"
    actor = "local" if local else "ou_clock"
    agent = SimpleAgent(AgentConfig(
        my_agent_home=str(tmp_path / "home"), my_agent_owner_provider="local" if local else "feishu",
        my_agent_owner_kind="main" if local else "user", my_agent_owner_id="main" if local else actor,
        model_backend="echo", enable_tools=False, enable_plugins=False, orphan_supervision_interval_seconds=0,
    ), tmp_path)
    try:
        agent.backend = _Backend()
        agent.delivery_service = _RetryDelivery()
        agent.delivery_service.status = "not_applicable" if local else "sent"
        agent.scheduler_service.monitor_jitter_window_seconds = 0
        store = agent.conversation_store
        thread = store.threads.get_or_create({
            "channel": request.param, "channel_conversation_id": "local" if local else "oc_clock",
            "channel_user_id": actor, "canonical_user_id": actor, "owner_id": agent.home_paths.owner_id,
            "owner_home": str(agent.home_paths.owner_home_dir), "workspace_root": str(tmp_path), "now": 900,
        })
        _create_job(agent, thread.thread_id, "时钟检查")
        runtime = BackgroundMainAgentRuntime(agent=agent, store=store, channels=agent.delivery_service)
        scheduler = BackgroundMainAgentScheduler({
            "runtime": runtime, "store": store, "scheduler_service": agent.scheduler_service,
        })
        yield SimpleNamespace(agent=agent, repo=agent.scheduler_repository, scheduler=scheduler, local=local,
                              thread=thread.thread_id)
    finally:
        agent.scheduler_service.monitor_pool.shutdown()
        kept_files.close_connections(gateway_paths(agent).root, scope="gateway")


# 函数用途: 在关库后截断、涂掉库头、清零真实索引根页，或破坏未并回的日志。
def _break(path, damage, index):
    with closing(sqlite_pool.open_budgeted_sqlite(path, isolation_level=None)) as db:
        size, = db.execute("PRAGMA page_size").fetchone()
        page, = db.execute("SELECT rootpage FROM sqlite_schema WHERE name=? AND type='index'", (index,)).fetchone()
        if damage == "wal":
            assert db.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
            db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            db.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
            db.execute("REINDEX")
    if damage == "wal":
        wal = Path(f"{path}-wal")
        content = bytearray(wal.read_bytes())
        assert len(content) > size * 2
        # 只破坏中间一帧的页头，避免写在本来就全空的页尾。
        frames = (len(content) - 32) // (size + 24)
        middle = 32 + (frames // 2) * (size + 24) + 24
        assert any(content[middle:middle + 64])
        content[middle:middle + 64] = bytes(64)
        wal.write_bytes(content)
    else:
        content = bytearray(path.read_bytes())
        if damage == "half":
            del content[len(content) // 2:]
        elif damage == "header":
            content[:16] = b"!" * 16
        else:
            assert damage == "index" and page > 1
            content[(page - 1) * size:page * size] = bytes(size)
        path.write_bytes(content)
    return path.read_bytes()


# 函数用途: 同一代只留一份原件，只报一次；日志坏帧被 SQLite 自行截掉时没有损坏主码。
def _check_kept(path, damage, before, caplog, event):
    kept = [p for p in path.parent.glob(path.name + ".damaged-*")
            if not p.name.endswith(("-wal", "-shm", "-journal"))]
    lines = [record.getMessage() for record in caplog.records if record.getMessage().startswith(event)]
    if damage == "wal":
        assert not kept and not lines
    else:
        old, = kept
        assert old.name.removeprefix(path.name + ".damaged-").isdigit()
        assert old.read_bytes() == before
        assert len(lines) == 1 and lines[0].startswith(f"{event} kept_as={old}")
    with closing(sqlite_pool.open_budgeted_sqlite(path, path.as_uri() + "?mode=ro", uri=True)) as db:
        assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]


# 函数用途: 损坏时没有在跑的轮次，第一拍便执行并投递，下一拍不重复。
@DAMAGE
def test_due_monitor_runs_and_delivers_once(monitor, damage, caplog):
    repo = monitor.repo
    clock = repo._claim_clock
    with clock.write_scope() as db:
        clock.sync(db, "before", repo._store_snapshot(include_clock=False), now=900)
    before = _break(clock.path, damage, "claim_clock_due")
    monitor.scheduler.tick(now=1000)
    assert len(monitor.agent.backend.prompts) == 1
    _check_kept(clock.path, damage, before, caplog, "SCHEDULER_CLAIM_CLOCK_DAMAGED")
    monitor.scheduler.tick(now=1001)
    history, errors = repo.history()
    assert not errors and len(history) == 1 and history[0]["status"] == "done"
    assert len(monitor.agent.backend.prompts) == 1
    if monitor.local:
        rows = monitor.agent.conversation_store.messages.recent(monitor.thread, limit=50)
        assert [row.content for row in rows].count("已按计划完成。") == 1
    else:
        attempt, = monitor.agent.delivery_service.attempts
        assert attempt[2].delivery_status == "sent" and attempt[2].task_id == history[0]["run_id"]


# 函数用途: 主账里原租期已过，只有损坏前的时钟记得心跳。
def _running(repo):
    run, = repo.reserve_due_runs(now=1000)
    key = run["run_id"]
    claim = repo.claim_run(key, lease_seconds=5, now=1001)["claim_id"]
    repo.mark_run_running(key, claim, now=1002)
    assert repo.heartbeat_run(key, claim, lease_seconds=120, now=1003)
    assert repo.get_active_run(key, include_clock=False)["claim_expires_at"] == 1006
    assert repo.get_active_run(key)["claim_expires_at"] == 1123
    return key, claim


# 函数用途: 先从恢复页读续租，再走整账恢复和再次领取，活着的原进程仍能续租并正常收尾。
@DAMAGE
def test_running_round_survives_missing_renewal(monitor, damage, caplog):
    repo = monitor.repo
    key, claim = _running(repo)
    path = repo._claim_clock.path
    before = _break(path, damage, "sqlite_autoindex_claim_clock_1")
    with sqlite_owner_lane(repo.root):
        page = SchedulerTickPage(time.monotonic() + 5, 1)
        assert repo.recover_interrupted_executions(now=1010, page=page) == []
        assert repo.recover_interrupted_executions(now=1010) == []
        assert repo.claim_run(key, lease_seconds=30, now=1010) is None
        assert repo.get_active_run(key)["status"] == "running" and repo.history() == ([], [])
        assert repo.heartbeat_run(key, claim, lease_seconds=120, now=1011)
        assert repo.get_active_run(key)["claim_expires_at"] == 1131
        repo.finish_run(key, claim, SchedulerRunFinish(status="done", now=1012))
    _check_kept(path, damage, before, caplog, "SCHEDULER_CLAIM_CLOCK_DAMAGED")
    history, errors = repo.history()
    assert not errors and [(r["run_id"], r["status"]) for r in history] == [(key, "done")]


# 函数用途: 第一笔就是续租写，错误也可能到更新最早到期索引时才出现。
@DAMAGE
def test_heartbeat_rebuilds_only_the_current_claim(monitor, damage, caplog):
    repo = monitor.repo
    key, claim = _running(repo)
    path = repo._claim_clock.path
    before = _break(path, damage, "claim_clock_due")
    assert repo.heartbeat_run(key, claim, lease_seconds=200, now=1010)
    assert repo.get_active_run(key)["claim_expires_at"] == 1210
    assert not repo.heartbeat_run(key, "claim_2_stale", lease_seconds=300, now=1011)
    _check_kept(path, damage, before, caplog, "SCHEDULER_CLAIM_CLOCK_DAMAGED")


# 函数用途: 存储盘点只看本用例的用户目录，不查本机安装和进程。
@pytest.fixture
def discovery(monkeypatch):
    monkeypatch.setattr(activation, "current_layout", lambda: object())
    monkeypatch.setattr(activation, "discover", lambda layout: activation.fence.FenceResult("ready"))


# 函数用途: 从主户和飞书户的目录重新发现，控制库不能凭空授予迁移或退源权限。
@DAMAGE
def test_storage_control_resumes_discovery(tmp_path, discovery, damage, caplog):
    home = tmp_path / "home"
    for owner in OWNERS:
        (home / "owners" / owner).mkdir(parents=True, mode=0o700)
    with control.ledger(home) as db, db:
        control.write(db, "progress", {"reason": "not_started"})
        for owner in OWNERS:
            control.record(db, owner, "idle", {})
    path = control._path(home)
    before = _break(path, damage, "sqlite_autoindex_control_1")
    worker = activation.Activation(home)
    worker.tick()
    assert control.status(home)["cursor"]["main_checked"]
    worker.tick()
    with control.snapshot(home) as db:
        assert {row[0] for row in db.execute("SELECT owner FROM results")} == set(OWNERS)
    _check_kept(path, damage, before, caplog, "STORAGE_CONTROL_DAMAGED")


# 函数用途: 用相同错误文案验证只认主码；忙、锁定、只读、盘满、无法打开和 I/O 错误原样上抛。
@pytest.mark.parametrize("kind", ["clock", "control"])
@pytest.mark.parametrize("code", [
    sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_FULL, sqlite3.SQLITE_READONLY,
    sqlite3.SQLITE_CANTOPEN, sqlite3.SQLITE_IOERR, sqlite3.SQLITE_IOERR_READ, None,
])
def test_nonstructural_failure_never_moves_database(tmp_path, monkeypatch, kind, code):
    clock = SchedulerClaimClock(tmp_path / "clock.db")
    path = clock.path if kind == "clock" else control._path(tmp_path)
    with clock.write_scope() if kind == "clock" else control.ledger(tmp_path):
        pass
    before = path.stat().st_ino, path.read_bytes()
    failure = sqlite3.OperationalError("database disk image is malformed")
    failure.sqlite_errorcode = code
    monkeypatch.setattr(sqlite_pool, "open_budgeted_sqlite", Mock(side_effect=failure))
    with pytest.raises(sqlite3.OperationalError) as exc:
        with clock.write_scope() if kind == "clock" else control.ledger(tmp_path):
            pytest.fail("不应获得连接")
    assert exc.value is failure
    assert (path.stat().st_ino, path.read_bytes()) == before
    assert not list(path.parent.glob(path.name + ".damaged-*"))


# 函数用途: 可疑路径保持原样，连指向的坏文件也不准动。
@pytest.mark.parametrize("kind", ["clock", "control"])
@pytest.mark.parametrize("leaf", ["symlink", "hardlink", "directory", "foreign"])
def test_unsafe_file_is_refused(tmp_path, monkeypatch, kind, leaf):
    clock = SchedulerClaimClock(tmp_path / "clock.db")
    path = clock.path if kind == "clock" else control._path(tmp_path)
    path.parent.mkdir(exist_ok=True, mode=0o700)
    other = tmp_path / "other"
    other.write_bytes(b"!" * 4096)
    other.chmod(0o600)
    if leaf == "symlink":
        path.symlink_to(other)
    elif leaf == "hardlink":
        path.hardlink_to(other)
    elif leaf == "directory":
        path.mkdir()
    else:
        other.rename(path)
        uid = os.geteuid()
        monkeypatch.setattr(os, "geteuid", lambda: uid + 1)
    before = path.lstat()
    with pytest.raises((SchedulerDueIndexError, ValueError, PermissionError)):
        with clock.write_scope() if kind == "clock" else control.ledger(tmp_path):
            pytest.fail("不应获得连接")
    assert path.lstat() == before and not list(path.parent.glob(path.name + ".damaged-*"))
    if leaf != "foreign":
        assert other.read_bytes() == b"!" * 4096


# 函数用途: 给两种真实首写入口填入一代可辨别的进度。
def _seed(home, kind):
    if kind == "clock":
        clock = SchedulerClaimClock(home / "claim_clock.sqlite3")
        with clock.write_scope() as db:
            db.execute("INSERT INTO claim_clock_state VALUES(1,'original',1)")
        return clock.path
    with control.ledger(home) as db, db:
        control.write(db, "progress", {"reason": "ready"})
    return control._path(home)


# 函数用途: 换库后仍用原入口写一条能查到的结果。
def _write(home, kind, label):
    if kind == "clock":
        clock = SchedulerClaimClock(home / "claim_clock.sqlite3")
        with clock.write_scope() as db:
            db.execute("INSERT INTO claim_clock VALUES(?,?,100,1,0)", (label, label))
    else:
        with control.ledger(home) as db, db:
            control.write(db, label, "published")


# 函数用途: 让两个写者都在同一个坏库上报错，核实两个新写都留下来。
@pytest.mark.parametrize("kind", ["clock", "control"])
@pytest.mark.parametrize("peer", ["thread", "process"])
def test_only_one_writer_sets_aside_the_old_file(tmp_path, monkeypatch, caplog, kind, peer):
    path = _seed(tmp_path, kind)
    before = _break(path, "header", "claim_clock_due" if kind == "clock" else "sqlite_autoindex_control_1")
    # 先让两个连接确实见到同一个坏头。同步点在物理关闭之后，任何一方都不能靠碰巧晚打开而通过。
    close = sqlite_pool._BudgetedSQLiteConnection.close
    if peer == "thread":
        ready = threading.Barrier(2)

        # 函数用途: 两条报错连接都关掉后再进入换库流程。
        def joined_close(db):
            close(db)
            if path.stat().st_ino == old:
                ready.wait()

        old = path.stat().st_ino
        monkeypatch.setattr(sqlite_pool._BudgetedSQLiteConnection, "close", joined_close)
        with ThreadPoolExecutor(2) as pool:
            futures = [pool.submit(_write, tmp_path, kind, label) for label in ("first", "second")]
            for future in futures:
                future.result()
    else:
        # 子进程停在旧库关掉之后。等父进程写完新库，它才带着旧报错继续。
        script = """
import sys
from pathlib import Path
from agent_py_agent.tests.test_fc_claim_clock_heal import _write, sqlite_pool
close = sqlite_pool._BudgetedSQLiteConnection.close
# 函数用途: 只在第一次关库后交接。
def pause(db):
    close(db)
    sqlite_pool._BudgetedSQLiteConnection.close = close
    print("closed", flush=True)
    assert input() == "published"
sqlite_pool._BudgetedSQLiteConnection.close = pause
_write(Path(sys.argv[1]), sys.argv[2], "second")
"""
        with subprocess.Popen([sys.executable, "-c", script, str(tmp_path), kind],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as child:
            try:
                assert child.stdout.readline().strip() == "closed"
                _write(tmp_path, kind, "first")
            finally:
                child.communicate("published\n")
            assert child.returncode == 0
    event = "SCHEDULER_CLAIM_CLOCK_DAMAGED" if kind == "clock" else "STORAGE_CONTROL_DAMAGED"
    _check_kept(path, "header", before, caplog, event)
    assert not Path(f"{path}.recovery-intent.json").exists()
    with closing(sqlite_pool.open_budgeted_sqlite(path)) as db:
        sql = "SELECT run_id FROM claim_clock" if kind == "clock" else "SELECT key FROM control"
        assert set(db.execute(sql)) == {("first",), ("second",)}


# 函数用途: 损坏的索引在第一次整账读取时才触及，旧车道写连接和池里的写连接都要先关闭。
def test_read_retires_idle_writers_before_replacing_file(tmp_path, caplog):
    path = _seed(tmp_path, "clock")
    clock = SchedulerClaimClock(path)
    before = _break(path, "index", "claim_clock_renewed")
    info = path.stat()
    with sqlite_pool.checkout_budgeted_writer(
        path, (info.st_dev, info.st_ino), open_connection=lambda: sqlite_pool.open_budgeted_sqlite(path),
    ) as pooled:
        assert clock.current_source(pooled) == "original"
    with sqlite_owner_lane(tmp_path):
        with clock.write_scope() as db:
            assert clock.current_source(db) == "original"
        idle, = sqlite_scope.current_connection_scope().entries.values()
        assert not any(sqlite_pool.physical_sqlite_close_confirmed(db) for db in (idle.conn, pooled))
        store = {"runs": {"current": {"status": "running"}}}
        assert clock.apply_renewals(store) is store
        assert all(sqlite_pool.physical_sqlite_close_confirmed(db) for db in (idle.conn, pooled))
    _check_kept(path, "index", before, caplog, "SCHEDULER_CLAIM_CLOCK_DAMAGED")


# 函数用途: 看门狗查到坏页时仍按主账挑出原检查项，不把活轮次判为丢失。
def test_supervision_uses_ledger_when_check_page_is_bad(monitor, caplog):
    repo = monitor.repo
    key, claim = _running(repo)
    path = repo._claim_clock.path
    before = _break(path, "index", "round_checks_by_kind")
    generation = repo._claim_store_generation()
    supervisor = monitor.agent.scheduler_service.round_supervision
    observed, _, count = supervisor._scan_page(generation, 1, 1010)
    assert observed == generation and count > 0
    run = repo.get_active_run(key)
    assert run["claim_id"] == claim and run["status"] == "running" and repo.history() == ([], [])
    _check_kept(path, "index", before, caplog, "SCHEDULER_CLAIM_CLOCK_DAMAGED")


# 函数用途: 已有未合并日志又坏了主库的索引，关连接不得先把日志写回坏件。
@pytest.mark.parametrize("kind", ["clock", "control"])
@pytest.mark.parametrize("held", [False, True])
def test_preserves_uncheckpointed_wal_and_shm(tmp_path, kind, discovery, caplog, held):
    path = _seed(tmp_path, kind)
    index = "claim_clock_renewed" if kind == "clock" else "sqlite_autoindex_control_1"
    with closing(sqlite_pool.open_budgeted_sqlite(path, isolation_level=None)) as db:
        size, = db.execute("PRAGMA page_size").fetchone()
        page, = db.execute("SELECT rootpage FROM sqlite_schema WHERE name=?", (index,)).fetchone()
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        db.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
        if kind == "clock":
            db.execute("UPDATE claim_clock_state SET static_due=23")
        else:
            db.execute("UPDATE control SET value='{}'")
    wal = Path(f"{path}-wal").read_bytes()
    assert len(wal) > size and Path(f"{path}-shm").stat().st_size
    original = bytearray(path.read_bytes())
    original[(page - 1) * size:page * size] = bytes(size)
    path.write_bytes(original)
    if held:
        info = path.stat()
        with sqlite_pool.checkout_budgeted_writer(
            path, (info.st_dev, info.st_ino), open_connection=lambda: sqlite_pool.open_budgeted_sqlite(path),
        ) as writer:
            assert writer.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        assert not sqlite_pool.physical_sqlite_close_confirmed(writer)
    if kind == "clock":
        runs = {"runs": {"current": {"status": "running"}}}
        assert SchedulerClaimClock(path).apply_renewals(runs) is runs
    else:
        activation.Activation(tmp_path).tick()
    event = "SCHEDULER_CLAIM_CLOCK_DAMAGED" if kind == "clock" else "STORAGE_CONTROL_DAMAGED"
    _check_kept(path, "index", original, caplog, event)
    old_wal, = path.parent.glob(path.name + ".damaged-*-wal")
    assert old_wal.read_bytes() == wal
    assert Path(str(old_wal).removesuffix("-wal") + "-shm").stat().st_size


# 函数用途: 排队索引坏在通知的语句内，入队者本拍仍能留下自己的通知。
@pytest.mark.parametrize("owner", OWNERS)
def test_control_notification_survives_bad_queue_index(tmp_path, owner, caplog):
    path = _seed(tmp_path, "control")
    before = _break(path, "index", "sqlite_autoindex_queue_1")
    activation.Activation(tmp_path).notify(owner)
    with control.snapshot(tmp_path) as db:
        assert db.execute("SELECT owner FROM queue").fetchall() == [(owner,)]
    _check_kept(path, "index", before, caplog, "STORAGE_CONTROL_DAMAGED")


# 函数用途: 只坏索引时，仍能从表读出的交接待办不能被一次全新盘点冲掉。
def test_rebuilding_storage_index_preserves_readable_pending_handoff(tmp_path, discovery, caplog):
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    saved = {"roots": [str(home)], "owners": list(OWNERS)}
    receipt = {"owners": 2, "at": 1000, "batch": "1" * 64}
    with control.ledger(home) as db, db:
        control.write(db, "pending", saved)
        control.write(db, "handoff", receipt)
        size = db.execute("PRAGMA page_size").fetchone()
    path = control._path(home)
    before = _break(path, "index", "sqlite_autoindex_control_1")
    activation.Activation(home).tick()
    assert control.pending(home)
    with control.snapshot(home) as db:
        assert control.read(db, "pending") == saved and control.read(db, "progress") is None
        assert control.read(db, "handoff") == receipt
        assert db.execute("PRAGMA page_size").fetchone() == size
    _check_kept(path, "index", before, caplog, "STORAGE_CONTROL_DAMAGED")


# 函数用途: 健康写沿用现有的文件检查和一次开库，不进恢复、不额外落盘。
@pytest.mark.parametrize(("kind", "checks"), [("clock", 1), ("control", 5)])
def test_healthy_write_keeps_file_checks_and_one_open(tmp_path, kind, checks):
    path = _seed(tmp_path, kind)
    files = set(path.parent.iterdir())
    with (patch.object(Path, "lstat", autospec=True, side_effect=Path.lstat) as stats,
          patch.object(sqlite_pool._ConnectionTicket, "opened", autospec=True,
                       side_effect=sqlite_pool._ConnectionTicket.opened) as opened,
          patch.object(sqlite_recovery, "recover_sqlite_database", autospec=True) as recovery):
        _write(tmp_path, kind, "healthy")
    assert sum(call.args[0] == path for call in stats.call_args_list) == checks
    assert opened.call_count == 1 and not recovery.called
    assert set(path.parent.iterdir()) == files


# 函数用途: 坏库留在旁边仍占空间，换库后不能拿它的大小抵消新库的配额。
def test_reseed_checks_quota_even_when_damaged_file_was_large(monitor):
    repo = monitor.repo
    key, claim = _running(repo)
    path = repo._claim_clock.path
    _break(path, "header", "claim_clock_due")
    with patch.object(OwnerQuotaAdmission, "check", autospec=True, side_effect=OwnerQuotaAdmission.check) as check:
        assert repo.heartbeat_run(key, claim, lease_seconds=120, now=1011)
    assert any(change.path == path and change.final_size == path.stat().st_size
               for call in check.call_args_list for change in call.args[1])


# 函数用途: 复用同一纳秒的名字也不许覆盖先前保全的坏件。
@pytest.mark.parametrize("kind", ["clock", "control"])
def test_kept_name_collision_cannot_replace_earlier_evidence(tmp_path, kind, monkeypatch):
    path = _seed(tmp_path, kind)
    before = _break(path, "header", "claim_clock_due" if kind == "clock" else "sqlite_autoindex_control_1")
    stamp = time.time_ns()
    kept = path.with_name(f"{path.name}.damaged-{stamp}")
    kept.write_bytes(b"earlier")
    monkeypatch.setattr(sqlite_recovery, "time", SimpleNamespace(time_ns=lambda: stamp))
    with pytest.raises(RuntimeDatabaseDeferred):
        _write(tmp_path, kind, "later")
    assert kept.read_bytes() == b"earlier" and path.read_bytes() == before


# 函数用途: 真实写锁与代次门转述的损坏码都不能触发换库。
@pytest.mark.parametrize("kind", ["clock", "control"])
def test_busy_writer_and_deferred_recovery_do_not_replace_file(tmp_path, kind, monkeypatch):
    path = _seed(tmp_path, kind)
    before = path.stat().st_ino, path.read_bytes()
    with closing(sqlite_pool.open_budgeted_sqlite(path)) as writer:
        writer.execute("BEGIN EXCLUSIVE")
        with pytest.raises(sqlite3.OperationalError) as caught:
            if kind == "clock":
                with SchedulerClaimClock(path).write_scope(timeout=0):
                    pytest.fail("写锁不应放行")
            else:
                activation.Activation(tmp_path).notify(OWNERS[0])
        assert caught.value.sqlite_errorcode == sqlite3.SQLITE_BUSY
    deferred = RuntimeDatabaseRecoveryRequired("generation_changed")
    monkeypatch.setattr(sqlite_pool, "open_budgeted_sqlite", Mock(side_effect=deferred))
    with pytest.raises(RuntimeDatabaseRecoveryRequired) as failure:
        _write(tmp_path, kind, "blocked")
    assert failure.value is deferred
    assert (path.stat().st_ino, path.read_bytes()) == before
    assert not list(path.parent.glob(path.name + ".damaged-*"))


# 函数用途: 已经盘点完一户，写结果才遇到坏页，不能把同一户再执行一次。
def test_late_control_damage_publishes_completed_visit_once(tmp_path, discovery, caplog):
    main = tmp_path / "owners" / "local" / "main"
    main.mkdir(parents=True, mode=0o700)
    path = _seed(tmp_path, "control")
    before = _break(path, "index", "sqlite_autoindex_results_1")
    with patch.object(activation, "_activate", autospec=True, side_effect=activation._activate) as visits:
        activation.Activation(tmp_path).tick()
    assert [call.args[0] for call in visits.call_args_list] == [main]
    with control.snapshot(tmp_path) as db:
        assert db.execute("SELECT owner FROM results").fetchall() == [(OWNERS[0],)]
        assert control.read(db, "progress")["main_checked"]
    _check_kept(path, "index", before, caplog, "STORAGE_CONTROL_DAMAGED")


# 函数用途: 首次检查时路径还空，真正开库前别的写者已经放进一代坏库。
def test_birth_loser_checks_the_winning_clock_before_open(tmp_path, monkeypatch, caplog):
    folder = tmp_path / "other"
    folder.mkdir(mode=0o700)
    other = _seed(folder, "clock")
    before = _break(other, "header", "claim_clock_due")
    path = tmp_path / other.name

    # 函数用途: 在首写的独占发表之前，让另一代先到达相同路径。
    def publish(target):
        other.rename(target)
        return sqlite_scope.ensure_private_sqlite_birth(target)

    monkeypatch.setattr(due_index, "ensure_private_sqlite_birth", publish)
    _write(tmp_path, "clock", "new")
    _check_kept(path, "header", before, caplog, "SCHEDULER_CLAIM_CLOCK_DAMAGED")


# 函数用途: 新调度进程没有上一个进程的内存状态，原执行者还活着就不能抢占或记成丢失。
def test_fresh_process_observes_live_runner_after_clock_loss(monitor):
    repo = monitor.repo
    key, claim = _running(repo)
    path = repo._claim_clock.path
    before = _break(path, "half", "claim_clock_due")
    script = """
import os
import sys
from agent_py_agent.agent.scheduler.repository import SchedulerRepository
root, provider, kind, owner, key, claim = sys.argv[1:]
repo = SchedulerRepository(root, owner_provider=provider, owner_kind=kind, owner_id=owner)
assert repo.recover_interrupted_executions(now=1010) == []
assert repo.claim_run(key, lease_seconds=30, now=1010) is None
run = repo.get_active_run(key)
assert run["runner_pid"] == os.getppid() and run["claim_id"] == claim
assert run["status"] == "running" and repo.history() == ([], [])
"""
    peer = subprocess.run([sys.executable, "-c", script, str(repo.root), repo.owner["provider"],
                           repo.owner["kind"], repo.owner["id"], key, claim], check=True, text=True,
                          stderr=subprocess.PIPE)
    old, = path.parent.glob(path.name + ".damaged-*")
    assert old.read_bytes() == before
    assert peer.stderr.count(f"SCHEDULER_CLAIM_CLOCK_DAMAGED kept_as={old}") == 1
    assert repo.heartbeat_run(key, claim, lease_seconds=120, now=1011)
    repo.finish_run(key, claim, SchedulerRunFinish(status="done", now=1012))
    history, errors = repo.history()
    assert not errors and [(r["run_id"], r["status"]) for r in history] == [(key, "done")]
