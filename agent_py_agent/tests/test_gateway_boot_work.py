"""冷启动开门前的工作量与交接。"""
from __future__ import annotations

import os
import sqlite3
import threading
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.adapter import feishu_directory
from agent_py_agent.agent.runtime_db.recovery_guard import retire_parked_runtime_connections
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.user_space import gateway_db_rescue, home_layout, kept_files
from agent_py_agent.cli import gateway_loops, gateway_process
from agent_py_agent.tests.test_m1_stop_during_startup import boot as boot


@pytest.mark.parametrize("n", [45000, 450000])
def test_shared_records_are_enabled_once(boot, monkeypatch, n):
    root = boot.paths.root
    root.mkdir()
    gateway_db_rescue.open_gateway_records(root)
    kept_files.close_connections(root)
    with closing(sqlite3.connect(kept_files.db_path_for_root(root))) as db, db:
        db.execute("""WITH RECURSIVE t(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM t WHERE i<?)
            INSERT INTO kept_files(family,key,body,mtime_ns,revision,pending)
            SELECT 'gateway_request_done', printf('gwreq-%08d.json',i),
                   CAST(printf('{"id":"gwreq-%08d"}',i) AS BLOB),i,i,0 FROM t""", (n,))
    calls = []
    enable = kept_files.enable_gateway_on_startup

    def count(root):
        calls.append(root)
        return enable(root)

    monkeypatch.setattr(kept_files, "enable_gateway_on_startup", count)
    boot.interrupt = "db"
    assert boot.invoke("run") == 0
    print("已完成请求", n, "启用次数", len(calls))
    assert calls == [root]
    with kept_files.read_connection(root) as db:
        assert db.execute("SELECT max(revision) FROM kept_files WHERE family='gateway_request_done'").fetchone()[0] == n


@pytest.mark.parametrize("n", [1000, 10000])
def test_unused_folder_has_no_startup_walk(tmp_path, monkeypatch, n):
    obsolete = tmp_path / "old"
    obsolete.mkdir()
    for i in range(n):
        (obsolete / str(i)).mkdir()
    scans, scan = [], os.scandir

    def count(path):
        scans.append(path)
        return scan(path)

    with monkeypatch.context() as patch:
        patch.setattr(os, "scandir", count)
        home_layout._remove_dir_if_empty(obsolete)
    print("旧目录", n, "列目录次数", len(scans))
    assert not scans
    empty = obsolete / "0"
    home_layout._remove_dir_if_empty(empty)
    assert not empty.exists()
    (obsolete / "1" / "keep").touch()
    home_layout._remove_dir_if_empty(obsolete)
    assert (obsolete / "1" / "keep").exists()


@pytest.mark.parametrize("n", [45000, 450000])
def test_open_person_uses_same_physical_connection_with_committed_wal(tmp_path, monkeypatch, n):
    database = tmp_path / "runtime.db"
    RuntimeRepository(database)
    with closing(sqlite3.connect(database)) as conn:
        conn.execute("PRAGMA wal_autocheckpoint=0")
        conn.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
        conn.execute("""WITH RECURSIVE t(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM t WHERE i<?)
            INSERT INTO runtime_events(event_id,event_type,attempt_id,agent_run_id,created_at)
            SELECT printf('e%d',i),'agent_run.completed',printf('a%d',i),printf('r%d',i),i FROM t""", (n,))
        conn.commit()
    wal = database.with_suffix(".db-wal")
    opened, connect = [], sqlite3.connect

    def count(path, *args, **kwargs):
        if Path(path) == database:
            opened.append(path)
        return connect(path, *args, **kwargs)

    class Observed(Exception):
        pass

    def construct(args):
        repository = RuntimeRepository(database)
        with repository._runtime_connection() as db:
            assert db.execute("SELECT seq FROM runtime_events ORDER BY seq DESC LIMIT 1").fetchone()[0] == n
        print("事件行数", n, "打开次数", len(opened), "日志保留", wal.exists())
        assert len(opened) == 1 and wal.exists()
        raise Observed

    monkeypatch.setattr(sqlite3, "connect", count)
    monkeypatch.setattr(gateway_process, "make_agent", construct)
    try:
        with pytest.raises(Observed):
            gateway_process._run_standalone_gateway(SimpleNamespace(), None)
    finally:
        retire_parked_runtime_connections(database)
    with closing(connect(database)) as db:
        assert db.execute("SELECT seq FROM runtime_events ORDER BY seq DESC LIMIT 1").fetchone()[0] == n


@pytest.mark.parametrize("n", [1000, 10000])
def test_directory_retirement_waits_for_the_background_lane(boot, monkeypatch, tmp_path, n):
    active = feishu_directory._Directory(tmp_path, "current").path
    folder = active.parent
    folder.mkdir(parents=True)
    protected = [active, active.with_suffix(".building"), folder / feishu_directory._SYNC_LOCK]
    for item in protected:
        item.touch()
    for i in range(n):
        feishu_directory._Directory(tmp_path, f"old-{i}").path.touch()
    registry = SimpleNamespace(adapter_for=lambda _: SimpleNamespace(app_id="current"))
    agent = SimpleNamespace(home_paths=SimpleNamespace(root=tmp_path), delivery_service=SimpleNamespace(registry=registry))
    forget = feishu_directory.forget_unused_directories
    seen = []

    def clean(caller):
        seen.append(caller)
        forget(agent)

    monkeypatch.setattr(feishu_directory, "forget_unused_directories", clean)
    boot.interrupt = "recovery"
    assert boot.invoke("run") == 0
    print("旧通讯录", n, "开门前清退次数", len(seen))
    assert not seen and all(p.exists() for p in protected)
    context = SimpleNamespace(agent=object(), older_data=SimpleNamespace(run=lambda stop: seen.append("continued")),
                              paths=SimpleNamespace(root=tmp_path))
    worker = gateway_loops._start_older_data_pass(context, threading.Event())
    worker.join(5)
    assert not worker.is_alive()
    assert seen == [context.agent, "continued"]
    assert set(folder.iterdir()) == set(protected)


@pytest.mark.parametrize("n", [1000, 10000])
def test_queued_checkpoint_runs_only_after_listener_publication(boot, monkeypatch, n):
    from agent_py_agent.agent.io import sqlite_pool

    submitted = []
    registry = sqlite_pool._Registry()
    monkeypatch.setattr(sqlite_pool, "_REGISTRY", registry)
    monkeypatch.setattr(sqlite_pool, "HISTORY_REPAIR_WORKERS",
                        SimpleNamespace(submit=lambda *args: submitted.append((args[-1], tuple(boot.phases)))))
    path = boot.paths.root / "runtime.db"

    def open_database(args):
        for _ in range(n):
            sqlite_pool.schedule_wal_checkpoint(path, lambda _: True)
        # 同一调度器也会被已启动的后台维护线程唤醒。
        worker = threading.Thread(target=sqlite_pool.dispatch_waiting_checkpoint)
        worker.start()
        worker.join(5)
        assert not worker.is_alive()
        boot.interrupt_at("db")

    monkeypatch.setattr(gateway_process, "_heal_runtime_db_before_agent", open_database)
    boot.interrupt = "first_tick"
    assert boot.invoke("run") == 0
    print("回填申请", n, "开门前派发", sum("bind" not in phases for _, phases in submitted))
    assert len(submitted) == 1
    assert submitted[0][0] == path and "bind" in submitted[0][1]
