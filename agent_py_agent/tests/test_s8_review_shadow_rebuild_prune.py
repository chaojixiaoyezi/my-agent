"""T8-02/T8-06/T8-30：影子重建默认不裁剪；显式裁剪排在"已是增量库"与磁盘预检之后、只经所属库按常态上限；直连计入额度；入口无 **kwargs。"""
from __future__ import annotations

import inspect
import sqlite3
from contextlib import closing

import pytest

from agent_py_agent.agent.io import sqlite_pool
from agent_py_agent.agent.local_storage import shadow_rebuild as rebuild
from agent_py_agent.agent.local_storage.maintenance import (
    STEADY_STATE_EVENTS_KEEP_LAST,
    STEADY_STATE_EVENTS_MAX_DELETE,
)
from agent_py_agent.agent.local_storage.store import LocalStore


# 函数用途: 提供足够的预检空间。
def _enough_space(_):
    return 128 * rebuild.SHADOW_REBUILD_MIN_FREE_RESERVE_BYTES


# 函数用途: 列出库里的表名。
def _tables(db):
    with closing(sqlite3.connect(db)) as conn:
        return {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


# 函数用途: 建一个不带 FTS、含正文与事件、auto_vacuum=NONE 的存量库（还不是增量回收库）。
@pytest.fixture
def legacy_store(tmp_path):
    store = LocalStore(tmp_path / "local" / "local.db", enable_fts=False)
    store.upsert_record(source_type="fixture", source_id="a", title="a", content="payload", record_id="a")
    for number in range(3):
        store.record_event("fixture", payload={"n": number})
    with closing(sqlite3.connect(store.db_path)) as conn:
        conn.execute("PRAGMA journal_mode=DELETE")
        conn.execute("PRAGMA auto_vacuum=NONE")
        conn.execute("VACUUM")
        conn.execute("PRAGMA journal_mode=WAL")
    assert "records_fts" not in _tables(store.db_path)
    return store


# 函数用途: 在所属库实例上记录每次裁剪调用的参数，照常执行原裁剪。
def _prune_calls(store, monkeypatch):
    calls, real = [], store.prune_events_step

    # 函数用途: 记下参数后调用原裁剪。
    def spy(**kwargs):
        calls.append(kwargs)
        return real(**kwargs)

    monkeypatch.setattr(store, "prune_events_step", spy)
    return calls


# 函数用途: 默认（未显式要求裁剪）的重建从不裁剪事件；两个入口的 prune_first 默认都关。
def test_default_rebuild_never_prunes(legacy_store, monkeypatch):
    for function in (LocalStore.shadow_rebuild_to_incremental, rebuild.shadow_rebuild_local_store):
        assert inspect.signature(function).parameters["prune_first"].default is False, function
    calls = _prune_calls(legacy_store, monkeypatch)
    result = legacy_store.shadow_rebuild_to_incremental(disk_free_fn=_enough_space)
    assert result["status"] == "switched", result
    assert calls == []


# 函数用途: 调用方传入的保留否决（legal_hold）照样挡住显式裁剪，重建本身照常完成。
def test_legal_hold_vetoes_explicit_prune(legacy_store, monkeypatch):
    calls = _prune_calls(legacy_store, monkeypatch)
    result = legacy_store.shadow_rebuild_to_incremental(prune_first=True, legal_hold=True, disk_free_fn=_enough_space)
    assert result["status"] == "switched", result
    assert calls == []


# 函数用途: 显式裁剪也排在磁盘预检之后：空间不足就不动原库。
def test_explicit_prune_waits_for_the_space_check(legacy_store, monkeypatch):
    calls = _prune_calls(legacy_store, monkeypatch)
    result = legacy_store.shadow_rebuild_to_incremental(prune_first=True, disk_free_fn=lambda _: 0)
    assert (result["status"], result["reason"]) == ("not_started", "insufficient_disk")
    assert calls == []


# 函数用途: 已是增量回收库时直接返回，显式裁剪同样不执行。
def test_explicit_prune_skips_an_already_incremental_store(tmp_path, monkeypatch):
    store = LocalStore(tmp_path / "fresh" / "local.db", enable_fts=False)
    store.record_event("fixture", payload={"n": 0})
    calls = _prune_calls(store, monkeypatch)
    assert store.shadow_rebuild_to_incremental(prune_first=True, disk_free_fn=_enough_space)["status"] == "already_incremental"
    assert calls == []


# 函数用途: 显式裁剪只经所属库、按常态上限执行；不带 FTS 的库重建后仍不带 FTS。
def test_explicit_prune_uses_the_owning_store_and_steady_state_limits(legacy_store, monkeypatch):
    calls = _prune_calls(legacy_store, monkeypatch)
    result = legacy_store.shadow_rebuild_to_incremental(prune_first=True, disk_free_fn=_enough_space, now=1000.0)
    assert result["status"] == "switched", result
    assert [(call["keep_last"], call["max_delete"]) for call in calls] == [
        (STEADY_STATE_EVENTS_KEEP_LAST, STEADY_STATE_EVENTS_MAX_DELETE)]
    assert "records_fts" not in _tables(legacy_store.db_path)


# 函数用途: 没有所属库时拒绝裁剪，也不另建 LocalStore（默认参数会给无 FTS 的库建 records_fts）。
def test_prune_without_the_owning_store_is_refused(legacy_store):
    db = legacy_store.db_path
    result = rebuild.shadow_rebuild_local_store(db, prune_first=True, disk_free_fn=_enough_space)
    assert (result["status"], result["reason"], result["performed"]) == ("not_started", "prune_requires_owning_store", False)
    assert "records_fts" not in _tables(db)


# 函数用途: 重建打开原库与影子库都经统一连接额度（S3-4b），关闭后额度归还。
def test_rebuild_connections_are_budgeted(legacy_store, monkeypatch):
    opened, real = [], sqlite_pool.open_budgeted_sqlite

    # 函数用途: 记下经预算打开的库路径后照常打开。
    def spy(path, target=None, **options):
        opened.append(path)
        return real(path, target, **options)

    monkeypatch.setattr(rebuild, "open_budgeted_sqlite", spy)
    assert legacy_store.shadow_rebuild_to_incremental(disk_free_fn=_enough_space)["status"] == "switched"
    assert legacy_store.db_path in opened


# 函数用途: 架构守卫禁止 **kwargs 服务接口：重建入口与未开始回执都逐个列出参数。
def test_rebuild_entry_points_take_no_var_keyword():
    for function in (LocalStore.shadow_rebuild_to_incremental, rebuild._not_started):
        kinds = {parameter.kind for parameter in inspect.signature(function).parameters.values()}
        assert inspect.Parameter.VAR_KEYWORD not in kinds, function
