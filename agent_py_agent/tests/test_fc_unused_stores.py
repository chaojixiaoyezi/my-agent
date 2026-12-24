"""老版本给每个人都建过子代理和协作的库。里面从来没有过东西的，和没建过一样：不打开；一有东西马上看见。"""
from __future__ import annotations

import os
import sqlite3
import time
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.collaboration.models import AgentCapability
from agent_py_agent.agent.collaboration.store import CollaborationStore
from agent_py_agent.agent.common import settled_files
from agent_py_agent.agent.io.unused_store import holds_nothing
from agent_py_agent.agent.subagents.coordination import subagent_creation_guard
from agent_py_agent.agent.subagents.services.persistence import owner_capacity
from agent_py_agent.tests import test_fc_subagent_stores_on_first_use as first_use
from agent_py_agent.tests.test_fc_subagent_stores_on_first_use import home as home

BOOKS = frozenset({"meta"})


@pytest.fixture(autouse=True)
def later(monkeypatch):
    """刚写的文件看起来已经放了一会儿：只拨“看的时刻”，不动文件自己的时间。"""
    monkeypatch.setattr(settled_files, "time", SimpleNamespace(time_ns=time.time_ns))
    monkeypatch.setattr(settled_files, "cache_entry_trustworthy", lambda ns: time.time_ns() + 5_000_000_000 - ns >= 2_000_000_000)


@pytest.fixture
def opened(monkeypatch):
    names, real = [], sqlite3.connect

    def connect(database, *args, **kwargs):
        names.append(os.path.basename(str(database).split("?")[0]))
        return real(database, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", connect)
    return names


def _a_tick_later():
    time.sleep(0.02)  # 文件系统的时间一格是几毫秒，同一格里改两次看不出来


def _database(path, *statements):
    with sqlite3.connect(path) as db:
        for statement in ("CREATE TABLE meta(key TEXT)", "CREATE TABLE runs(run_id TEXT)", "INSERT INTO meta VALUES('version')",
                          *statements):
            db.execute(statement)
    db.close()
    path.chmod(0o600)


def test_a_store_with_nothing_but_its_own_notes_is_not_opened_twice(tmp_path, opened):
    path = tmp_path / "old.sqlite3"
    assert holds_nothing(path, bookkeeping=BOOKS) and not opened and not path.exists()
    _database(path)
    opened.clear()
    assert holds_nothing(path, bookkeeping=BOOKS) and opened
    opened.clear()
    assert all(holds_nothing(path, bookkeeping=BOOKS) for _ in range(3)) and not opened
    assert not holds_nothing(path, bookkeeping=frozenset())  # 记账用的表也有行，由调用方说哪些不算


def test_the_first_row_is_seen_wherever_it_was_committed(tmp_path):
    path = tmp_path / "old.sqlite3"
    _database(path)
    assert holds_nothing(path, bookkeeping=BOOKS)
    _a_tick_later()
    writer = sqlite3.connect(path)
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        assert holds_nothing(path, bookkeeping=BOOKS)
        before = path.stat()
        writer.execute("INSERT INTO runs VALUES('run-1')")
        writer.commit()
        assert path.stat() == before  # 提交还只在 -wal 里
        assert not holds_nothing(path, bookkeeping=BOOKS)
    finally:
        writer.close()
    assert not holds_nothing(path, bookkeeping=BOOKS)


def test_a_log_whose_owner_was_only_set_again_is_still_the_same(tmp_path, opened):
    """以 root 运行时，SQLite 每次打开 -wal 都把属主重设一遍。"""
    path = tmp_path / "old.sqlite3"
    _database(path)
    writer = sqlite3.connect(path)
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("INSERT INTO meta VALUES('later')")
        writer.commit()
        assert holds_nothing(path, bookkeeping=BOOKS)
        log = tmp_path / "old.sqlite3-wal"
        before = log.stat()
        _a_tick_later()
        os.chown(log, before.st_uid, before.st_gid)
        assert log.stat().st_ctime_ns > before.st_ctime_ns
        opened.clear()
        assert holds_nothing(path, bookkeeping=BOOKS) and not opened
        writer.execute("INSERT INTO runs VALUES('run-1')")
        writer.commit()
        assert not holds_nothing(path, bookkeeping=BOOKS)
    finally:
        writer.close()


def test_a_store_that_cannot_be_read_counts_as_used_and_is_asked_again(tmp_path):
    path = tmp_path / "old.sqlite3"
    path.write_bytes(b"not a database at all" * 100)
    path.chmod(0o600)
    assert not holds_nothing(path, bookkeeping=BOOKS)
    path.unlink()
    _database(path)
    assert holds_nothing(path, bookkeeping=BOOKS)


@pytest.fixture
def old(home):
    """老版本留下的样子：两个库都建好了，盘点过，里面没有子代理。"""
    service = first_use._project(home, "demo")
    service.open_subagent_stores()
    first_use._finish_maintenance(service)
    assert first_use._stores(home) == [".run-index.sqlite3", "capacity.sqlite3"]
    return home


def test_a_person_whose_old_stores_are_empty_costs_nothing_at_the_next_start(old, opened):
    first_use._project(old, "demo")
    _a_tick_later()
    first_use._project(old, "demo")
    opened.clear()
    service = first_use._project(old, "demo")
    assert service.workspace_has_no_subagents(verify_disk=True) is True
    assert not {"capacity.sqlite3", ".run-index.sqlite3"} & set(opened)


def test_the_supervision_lock_of_an_older_version_is_no_subagent(old):
    """老版本每次巡检都在这个目录里留一个锁文件。"""
    lock = first_use._project(old, "demo").workspace / "subagent_orphan_supervision.lock"
    lock.write_text("{}", encoding="utf-8")
    _a_tick_later()
    assert first_use._project(old, "demo").workspace_has_no_subagents(verify_disk=True) is True


def test_the_first_subagent_uses_the_old_stores(old):
    waiting, other = first_use._project(old, "demo"), first_use._project(old, "demo")
    assert waiting.workspace_has_no_subagents(verify_disk=True) is True
    _a_tick_later()
    other.run_index.mark_pending("run-1")
    first_use._finish_maintenance(other)
    assert waiting.workspace_has_no_subagents(verify_disk=True) is False
    assert waiting.run_index.pending_record("run-1") is not None
    third = first_use._project(old, "demo")
    assert third.workspace_has_no_subagents(verify_disk=True) is False


@pytest.mark.parametrize("debt", ("UPDATE projects SET complete=0", "UPDATE projects SET issue='uncounted'"))
def test_capacity_stores_with_something_to_finish_are_opened_at_the_start(old, debt):
    directory = old / "workspace" / "runtime" / "services" / "subagent_capacity"
    assert owner_capacity.capacity_store_idle(directory) is True
    _a_tick_later()
    with sqlite3.connect(directory / "capacity.sqlite3") as db:
        db.execute(debt)
    db.close()
    assert owner_capacity.capacity_store_idle(directory) is False


def test_daily_maintenance_builds_no_store_for_a_project_that_only_has_lock_files(home):
    service = first_use._project(home, "demo")
    with subagent_creation_guard(service.workspace):
        pass
    assert any(service.workspace.iterdir())
    assert owner_capacity.owner_capacity_source_page(service.manager, {}) == (False, {})
    (service.workspace / "run-1").mkdir(mode=0o700)
    _a_tick_later()
    found, cursor = owner_capacity.owner_capacity_source_page(service.manager, {})
    assert found[0] == service.workspace and cursor == {}
    assert first_use._stores(home) == []


def test_an_empty_collaboration_index_of_an_older_version_is_no_collaboration(home, opened):
    root = home / "workspace" / "collaboration"
    (root / "handoff_items").mkdir(parents=True, mode=0o700)
    CollaborationStore(root)  # 建过索引，里面没有内容
    (root / "handoff_items").rmdir()
    _a_tick_later()
    store, second = CollaborationStore(root), CollaborationStore(root)
    assert store.has_collaborated() is second.has_collaborated() is False
    opened.clear()
    assert CollaborationStore(root).agent_capabilities() == [] and not opened
    second.register_agent(AgentCapability(agent_id="agent-1", role="review"))
    assert [item.agent_id for item in store.agent_capabilities()] == ["agent-1"]
    assert CollaborationStore(root).has_collaborated() is True
