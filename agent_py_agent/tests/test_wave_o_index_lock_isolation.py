"""观察和插话投影的安装协调以数据库为边界。"""
from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from agent_py_agent.agent.conversation import (
    ConversationStore,
    guidance_pending_index,
    observation_index,
)
from agent_py_agent.agent.runtime_db.recovery_guard import retire_idle_runtime_connections
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, _owner_home_dir

_LOCAL = OwnerIdentity.local_main()
_FEISHU = OwnerIdentity.provider_user("feishu", "scoped-user")


def _store(root, owner):
    return ConversationStore(_owner_home_dir(root, owner) / "conversations")


def _thread(store, owner):
    return store.threads.get_or_create({
        "canonical_user_id": "u",
        "channel": owner.provider,
        "channel_conversation_id": "c",
        "channel_user_id": "u",
        "now": 1,
    }).thread_id


def _prepare_pending(store, thread):
    entry = store.guidance.append({"target_type": "thread", "target_id": thread, "message": "待处理插话"})
    index = store.guidance.ledger.pending_index()
    rows, errors = index.rows("thread", thread, 20, False)
    assert [row["id"] for row in rows] == [entry.guidance_id]
    assert not errors
    assert index.pending_presence("thread", thread) is True
    return index


@pytest.mark.parametrize("owner,other", [(_LOCAL, _FEISHU), (_FEISHU, _LOCAL)], ids=["local-to-feishu", "feishu-to-local"])
@pytest.mark.parametrize("module", [observation_index, guidance_pending_index])
def test_schema_sql_does_not_hold_up_another_owners_pending_read(tmp_path, monkeypatch, owner, other, module):
    stalled_store = _store(tmp_path, owner)
    stalled = (stalled_store.observations._index if module is observation_index
               else stalled_store.guidance.ledger.pending_index())
    reader = _store(tmp_path, other)
    thread = _thread(reader, other)
    pending = _prepare_pending(reader, thread)

    installing, resume = threading.Event(), threading.Event()
    open_projection = module.connect_projection_sqlite

    def connect(path, **kwargs):
        conn = open_projection(path, **kwargs)
        if path == stalled.path and not kwargs.get("read_only"):
            def trace(sql):
                if sql == "PRAGMA journal_mode=WAL":
                    installing.set()
                    resume.wait(10)

            conn.set_trace_callback(trace)
        return conn

    monkeypatch.setattr(module, "connect_projection_sqlite", connect)

    def install():
        with stalled._connection():
            pass

    def read_stalled():
        with stalled._read_connection(blocking=False) as conn:
            return conn is None

    with ThreadPoolExecutor(max_workers=3) as pool:
        writer = pool.submit(install)
        try:
            assert installing.wait(5)
            cross_owner = pool.submit(pending.pending_presence, "thread", thread)
            same_owner = pool.submit(read_stalled)
            assert cross_owner.result(timeout=2) is True
            assert same_owner.result(timeout=2) is True
            assert not writer.done()
            with pytest.raises(BlockingIOError, match="resource budget expired"):
                with stalled._read_connection(deadline=time.monotonic() + 0.05):
                    pytest.fail("busy schema exceeded the caller deadline")
        finally:
            resume.set()
        writer.result(timeout=5)

    with observation_index._INSTALLED_LOCK:
        assert str(stalled.path.absolute()) not in observation_index._SCHEMA_LOCKS


def test_installation_cache_bounds_real_database_identities(tmp_path, monkeypatch):
    monkeypatch.setattr(observation_index, "_INSTALLED", observation_index.OrderedDict())
    monkeypatch.setattr(observation_index, "_INSTALLED_MAX_ENTRIES_COUNT", 3)
    indexes = [
        _store(tmp_path / str(number), owner).observations._index
        for number, owner in enumerate((_LOCAL, _FEISHU) * 3)
    ]
    keys = []
    for index in indexes:
        with index._connection():
            pass
        info = index.path.stat()
        keys.append((str(index.path), info.st_dev, info.st_ino))

    assert list(observation_index._INSTALLED) == keys[-3:]
    index = indexes[-3]
    with index._read_connection(blocking=False) as conn:
        assert conn is not None
        assert conn.execute("SELECT COUNT(*) FROM acks").fetchone()[0] == 0
    assert list(observation_index._INSTALLED) == [*keys[-2:], keys[-3]]

    # 同一路径换 inode 后，旧身份的安装提示不能为新库提供覆盖证明。
    assert retire_idle_runtime_connections(index.path)
    replacement = tmp_path / "replacement"
    # 原文件仍留在同一文件系统，避免 inode 被立即复用。
    index.path.rename(replacement)
    index.path.touch(mode=0o600)
    with index._read_connection(blocking=False) as conn:
        assert conn is None
    with index._connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM acks").fetchone()[0] == 0
    info = index.path.stat()
    assert (str(index.path), info.st_dev, info.st_ino) != keys[-3]
    assert list(observation_index._INSTALLED)[-1] == (str(index.path), info.st_dev, info.st_ino)
    assert len(observation_index._INSTALLED) == 3


@pytest.mark.parametrize("owner", [_LOCAL, _FEISHU], ids=["local-main", "feishu"])
def test_evicted_planning_indexes_recheck_disk_without_writing(tmp_path, monkeypatch, owner):
    monkeypatch.setattr(observation_index, "_INSTALLED", observation_index.OrderedDict())
    monkeypatch.setattr(observation_index, "_INSTALLED_MAX_ENTRIES_COUNT", 2)
    store = _store(tmp_path, owner)
    thread = _thread(store, owner)
    observed = store.observations._index
    observed_event = store.observations.append({"thread_id": thread, "requires_main_agent": True})
    assert observed.maintenance()["coverage"] == "complete"
    pending = _prepare_pending(store, thread)

    for number in range(2):
        with _store(tmp_path / str(number), owner).observations._index._connection():
            pass
    assert all(key[0] not in {str(observed.path), str(pending.path)}
               for key in observation_index._INSTALLED)

    def reject_write(*args, **kwargs):
        pytest.fail("planning read attempted to open a write connection after eviction")

    monkeypatch.setattr(observed, "_connection", reject_write)
    monkeypatch.setattr(pending, "_connection", reject_write)
    events, cursor = observed.planning_pending_page(10, deadline=time.monotonic() + 2)
    assert [event.observation_id for event in events] == [observed_event.observation_id]
    assert cursor is None
    assert pending.pending_presence("thread", thread) is True
