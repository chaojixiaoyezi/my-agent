"""锁清扫共用线程的会话名单轮转，按每户实际文件调用计费。"""
from __future__ import annotations

import os
import sqlite3
import threading
import time
from contextlib import closing
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common import cache_freshness
from agent_py_agent.agent.conversation import ConversationStore
from agent_py_agent.agent.gateway_parts import io as gateway_io
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.runtime_db.schema import _BASE_RUNTIME_SQL
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home_location
from agent_py_agent.agent.user_space.runtime_paths import runtime_paths_for_agent
from agent_py_agent.cli import gateway_loops as loops
from agent_py_agent.tests.support.slice_clock import module_clock
from agent_py_agent.tests.test_quiet_owner_probe import _file_operations

KEPT_VIEW = False


# 函数用途: 只装冷读用的原表和完成水位，每人独立的库、会话路径与作用域。
def _people(root, count, monkeypatch):
    home = home_paths(root)
    people = [OwnerIdentity.local_main()] + [
        OwnerIdentity.provider_user("feishu", f"person-{i:04}") for i in range(1, count)]
    tables = ("metadata", "kept_families", "conv_list_meta", "sessiontasklist_publications")
    schema = [sql for sql in _BASE_RUNTIME_SQL if sql.strip().startswith(
        tuple("CREATE TABLE IF NOT EXISTS " + name + " " for name in tables))]
    assert len(schema) == len(tables)
    locations = {}
    for identity in people:
        location = resolve_owner_home_location(root, identity)
        folder = location.owner_home_dir
        workspace = runtime_paths_for_agent(None, folder, location)["conversation_workspace"]
        workspace.mkdir(parents=True)
        database = folder / "runtime.db"
        locations[identity] = (workspace, database)
        task = kept_files.resolve_kept_dir_ref(workspace / "session_tasks")
        with closing(sqlite3.connect(database)) as db, db:
            db.execute("PRAGMA synchronous=OFF")
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("BEGIN")
            for sql in schema:
                db.execute(sql)
            db.execute("INSERT INTO kept_families(family,enabled,changes) VALUES(?,1,1)", (task.family.name,))
            db.executemany("INSERT INTO conv_list_meta VALUES('sessiontasklist',?,?,?)", [
                (workspace.relative_to(folder).as_posix(), key, value) for key, value in (
                    ("page_epoch", "done"), ("complete", "1"), ("directory", "keptdir:1:0:1:1"),
                    ("generation", "7"), ("task_change_position", "9"))])
    base = ConversationStore(locations[people[0]][0], initialize=False)
    agent = SimpleNamespace(home_paths=home, conversation_store=base,
                            config=SimpleNamespace(retention_scan_slice_ms=250))
    # 只前移可信窗口的墙钟，实际取证和改动仍用磁盘给的纳秒戳。
    module_clock(monkeypatch, cache_freshness, time=lambda: time.time() + 10)
    return SimpleNamespace(agent=agent), gateway_paths_from_root(root / "gateway"), locations


# 函数用途: 已有完成水位不必第二次开库才能留下证明，真实开关连接产生的空日志也不影响它。
@pytest.mark.parametrize("count", (200, 2000))
def test_finished_list_first_visit(tmp_path, count, monkeypatch, capsys):
    context, paths, people = _people(tmp_path, count, monkeypatch)
    views, stop = loops._GatewayViewMaintenance(context, paths), threading.Event()
    for identity in people:
        views._visit(identity, stop)
    assert len(views._view_marks) == count
    for identity in (next(iter(people)), next(reversed(people))):
        with closing(sqlite3.connect(people[identity][1])) as db:
            db.execute("SELECT value FROM conv_list_meta").fetchone()
    results, calls = _file_operations(monkeypatch, lambda: [views._visit(i, stop) for i in people])
    with capsys.disabled():
        print("名单复核", count, sum(calls.values()), dict(calls), flush=True)
    assert all(results)
    assert len(views._kept_lists) == count
    assert calls["connect"] == 0 and sum(calls.values()) <= 2 * count


# 函数用途: 真实清扫跨片删除到龄孤儿，保留数据还在的旧锁和宽限中的锁。
@pytest.mark.parametrize("count", (200, 2000))
def test_lock_cleanup(tmp_path, count):
    paths = gateway_paths_from_root(tmp_path / "gateway")
    folder = paths.root / "client_outbox"
    folder.mkdir(parents=True)
    now = time.time()
    old = now - gateway_io._ORPHAN_LOCK_MIN_AGE_SECONDS - 1
    for n in range(count):
        lock = folder / f"{n}.json.lock"
        lock.touch()
        os.utime(lock, (old, old))
    (folder / "0.json").touch()
    (folder / "young.json.lock").touch()
    sweep = loops._LockSidecarSweeper(paths)
    try:
        while sweep.tick(now=now):
            continue
        assert sweep.removed_total == count - 1
        assert {file.name for file in folder.iterdir()} == {"0.json", "0.json.lock", "young.json.lock"}
    finally:
        sweep.close()


# 函数用途: 按原发现游标走到最后一个人，准备页也要推进，不能预填轮转名单。
def _first_lap(views, stop, count):
    for step in range(3 * (count + 100)):
        views._owner_pause(views._tick_owner(stop))
        if views._discovered_cycle is not None and not views._discovered:
            assert len(views._view_marks) == count
            return
    pytest.fail(f"第 {step} 步还没有走完 {count} 人")


# 函数用途: 第二轮从轮转入口计费，核对确实看到了所有人的库，另计共用目录本身的固定开销。
@pytest.mark.parametrize("count", (200, 2000))
def test_cold_lap(tmp_path, count, monkeypatch, capsys):
    context, paths, people = _people(tmp_path, count, monkeypatch)
    views, stop = loops._GatewayViewMaintenance(context, paths), threading.Event()
    _first_lap(views, stop, count)
    seen = set()
    databases = {path for _, path in people.values()}
    original = os.lstat

    # 函数用途: 从真实系统调用确认是每人一次，不能只看相同的几个人。
    def observe(path, *, dir_fd=None):
        if path in databases:
            seen.add(path)
        return original(path, dir_fd=dir_fd)

    # 函数用途: 让轮转自己交付本轮每个人，超过旧轮转步数就失败。
    def lap():
        for step in range(3 * (count + 100)):
            views._owner_pause(views._tick_owner(stop))
            if len(seen) == count:
                return step + 1
        pytest.fail(f"一轮只看到 {len(seen)} 人")

    with monkeypatch.context() as patch:
        patch.setattr(os, "lstat", observe)
        steps, calls = _file_operations(patch, lap)
    with capsys.disabled():
        print("冷巡", count, steps, sum(calls.values()), dict(calls), flush=True)
    assert calls["connect"] == 0 and sum(calls.values()) <= count + 16
    assert views._owner_idle.idle_streak
