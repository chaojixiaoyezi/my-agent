"""S6 三路评审裁决：分片字节预算缓存的总预算在超份额分片存在时仍严格成立（T6-03），线程缓存热路径（T6-04/T6-14）。"""
from __future__ import annotations

import inspect
from pathlib import Path

import pytest

from agent_py_agent.agent.common.bounded_byte_cache import ShardedByteBudgetCache
from agent_py_agent.agent.conversation import store_threads
from agent_py_agent.agent.conversation.models import ConversationThread

KIB = 1024


# 函数用途: 建一个不登记健康快照的 16 分片测试缓存，上限可在测试中途调整。
def _cache(limits):
    return ShardedByteBudgetCache(
        "t6-review", shard_count=16, max_entries=lambda: limits["entries"], max_bytes=lambda: limits["bytes"],
        max_entry_bytes=lambda: limits.get("entry", 0), register_health=False,
    )


# 函数用途: 生成 n 个落在指定分片的键（分片按本进程的 str 哈希算，与缓存同一算法）。
def _keys_for_shard(shard, count, prefix):
    keys, index = [], 0
    while len(keys) < count:
        key = f"{prefix}-{shard}-{index}"
        if hash(key) & 15 == shard:
            keys.append(key)
        index += 1
    return keys


# 函数用途: T6-03：分片 0 里一个超出单片份额的大条目入表后，其他分片的常规写入不能把总字节推过预算。
def test_oversize_entry_does_not_let_other_shards_overfill_the_budget():
    limits = {"entries": 4096, "bytes": 16 * KIB}
    cache = _cache(limits)
    assert cache.put(_keys_for_shard(0, 1, "big")[0], "B", 12 * KIB)
    for shard in range(1, 16):
        key = _keys_for_shard(shard, 1, "small")[0]
        cache.put(key, key, KIB)
        assert cache.total_bytes <= 16 * KIB, (shard, key)


# 函数用途: T6-03：预算收紧后分片 0 仍超出新份额（收紧那次全局淘汰时总量未超，不淘汰），其余分片的常规写入
#   不能把总字节推过新预算。
def test_budget_shrink_keeps_later_puts_within_the_new_budget():
    limits = {"entries": 4096, "bytes": 64 * KIB}
    cache = _cache(limits)
    for key in _keys_for_shard(0, 4, "full"):
        cache.put(key, key, KIB)
    limits["bytes"] = 32 * KIB
    for shard in range(1, 16):
        for key in _keys_for_shard(shard, 2, "fill"):
            cache.put(key, key, KIB)
            assert cache.total_bytes <= 32 * KIB, (shard, key)


# 函数用途: T6-03：小上限（< 2×分片数）期间分片 0 攒下超出常规份额的条目，上限放大到常规后，其余分片的写入
#   不能把总条目数推过新上限。
def test_tiny_to_normal_entry_cap_expansion_stays_bounded():
    limits = {"entries": 31, "bytes": 1024 * KIB}
    cache = _cache(limits)
    for key in _keys_for_shard(0, 4, "tiny"):
        cache.put(key, key, 16)
    limits["entries"] = 32
    for shard in range(1, 16):
        for key in _keys_for_shard(shard, 2, "normal"):
            cache.put(key, key, 16)
            assert len(cache) <= 32, (shard, key)


# 函数用途: T6-04：分片缓存路径的写入与删除不再为同步全局字节数逐片取锁。
def test_thread_cache_writes_do_not_sweep_every_shard(tmp_path, monkeypatch):
    def forbidden(_self):
        raise AssertionError("hot path must not sum every shard")

    store_threads._clear_cached_threads()
    monkeypatch.setattr(ShardedByteBudgetCache, "total_bytes", property(forbidden))
    row = ConversationThread(thread_id="t-1", canonical_user_id="owner")
    path = tmp_path / "t-1.json"
    store_threads._store_cached_thread(path, (1, 120, 2, 3), row)
    assert str(path) in store_threads._THREAD_RECORD_CACHE
    store_threads._store_cached_thread(path, (1, 10 * 1024 * 1024, 2, 3), row)
    assert str(path) not in store_threads._THREAD_RECORD_CACHE
    store_threads._store_cached_thread(path, (1, 120, 2, 3), row)
    store_threads._drop_cached_thread(path)
    assert str(path) not in store_threads._THREAD_RECORD_CACHE


# 函数用途: T6-14：单条上限被设成 0 时超限记录不能以 None 值存进缓存。
def test_non_positive_record_cap_does_not_cache_none(tmp_path, monkeypatch):
    store_threads._clear_cached_threads()
    monkeypatch.setattr(store_threads, "_THREAD_RECORD_CACHE_MAX_RECORD_BYTES", 0)
    path: Path = tmp_path / "t-2.json"
    store_threads._store_cached_thread(path, (1, 100, 2, 3), ConversationThread(thread_id="t-2", canonical_user_id="o"))
    assert str(path) not in store_threads._THREAD_RECORD_CACHE
    assert store_threads._THREAD_RECORD_CACHE.get(str(path), "missing") == "missing"


# 函数用途: 架构守卫：pop 用哨兵默认值而不是 *args，行为与 dict.pop 一致（含显式 None 默认、多余参数报错）。
def test_pop_has_no_var_positional_and_matches_dict_pop():
    params = inspect.signature(ShardedByteBudgetCache.pop).parameters.values()
    assert all(param.kind is not inspect.Parameter.VAR_POSITIONAL for param in params)
    cache = _cache({"entries": 64, "bytes": 64 * KIB})
    cache.put("k", "v", 10)
    assert cache.pop("k") == "v" and cache.total_bytes == 0
    assert cache.pop("k", None) is None
    assert cache.pop("k", "d") == "d"
    with pytest.raises(KeyError):
        cache.pop("k")
    with pytest.raises(TypeError):
        cache.pop("k", 1, 2)


@pytest.fixture(autouse=True)
# 函数用途: 每个用例前后清空线程缓存，避免跨用例残留。
def _clean_thread_cache():
    store_threads._clear_cached_threads()
    yield
    store_threads._clear_cached_threads()
