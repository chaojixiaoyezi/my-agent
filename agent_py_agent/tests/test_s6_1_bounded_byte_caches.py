"""S6-1：分片受限字节预算缓存与 4 处进程内缓存迁移的运行时回归测试。"""

from __future__ import annotations

import json
import threading
from collections import OrderedDict
from contextvars import Context
from dataclasses import replace
from pathlib import Path

import pytest

from agent_py_agent.agent import owner_wake_discovery as discovery
from agent_py_agent.agent.common import capacity_profile as cp
from agent_py_agent.agent.common.bounded_byte_cache import ShardedByteBudgetCache
from agent_py_agent.agent.conversation import ConversationStore, store_tasks, store_threads
from agent_py_agent.agent.conversation.models import ConversationThread, ThreadTaskLink
from agent_py_agent.agent.observability import health_metrics
from agent_py_agent.agent.user_space import home_indexes
from agent_py_agent.agent.user_space.home_layout import home_paths


# 函数用途: 校验缓存构造参数验证（空名称、非 2 的幂分片数、负字节数）。
def test_sharded_cache_validation_rejects_invalid_args():
    with pytest.raises(ValueError):
        ShardedByteBudgetCache("", max_entries=10, max_bytes=1024, register_health=False)
    for bad_shards in (0, -2, 3, 6, 12):
        with pytest.raises(ValueError):
            ShardedByteBudgetCache(
                "bad",
                shard_count=bad_shards,
                max_entries=10,
                max_bytes=1024,
                register_health=False,
            )
    cache = ShardedByteBudgetCache("ok", shard_count=4, max_entries=10, max_bytes=1024, register_health=False)
    with pytest.raises(ValueError):
        cache.put("k", "v", size_bytes=-1)


# 函数用途: 验证所有读写删除查询入口均严格要求精确 str 键，拒绝 Path、元组与 str 子类。
def test_compact_str_keys_only_rejects_path_and_non_str(tmp_path):
    class StrSubclass(str):
        pass

    cache = ShardedByteBudgetCache("strict_keys", shard_count=4, max_entries=64, max_bytes=4096, register_health=False)
    bad_keys = [tmp_path / "a.json", ("a", "b"), 123, None, StrSubclass("sub")]
    for bad in bad_keys:
        with pytest.raises(TypeError):
            cache.put(bad, "value", size_bytes=16)  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            cache.get(bad)  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            cache.pop(bad, None)  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            _ = bad in cache
        with pytest.raises(TypeError):
            _ = cache[bad]  # type: ignore[index]


# 函数用途: 验证字节预算淘汰、覆盖更新增减字节、pop/clear 精确记账及超单条上限拒收。
def test_byte_budget_eviction_oversize_and_exact_accounting():
    cache = ShardedByteBudgetCache(
        "byte_evict",
        shard_count=4,
        max_entries=100,
        max_bytes=1024,
        max_entry_bytes=200,
        register_health=False,
    )
    for i in range(60):
        assert cache.put(f"k-{i}", i, size_bytes=64) is True
    assert cache.total_bytes <= 1024
    assert cache.total_bytes == sum(
        entry.size_bytes for shard in cache._shards for entry in shard.entries.values()
    )
    stats = cache.stats()
    assert stats["evictions"] > 0
    assert stats["bytes"] == cache.total_bytes
    assert stats["entries"] == len(cache)

    # 覆盖同键缩小与增大体积，以及超单条上限必须移除旧键并计入 oversize_rejects。
    assert cache.put("target", "v1", size_bytes=120) is True
    before_bytes = cache.total_bytes
    assert cache.put("target", "v2", size_bytes=80) is True
    assert cache.total_bytes == before_bytes - 40
    assert cache.put("target", "too-big", size_bytes=201) is False
    assert "target" not in cache
    assert cache.total_bytes == before_bytes - 120
    assert cache.stats()["oversize_rejects"] == 1

    # pop 与 clear 精确归还字节数。
    sample_key = next(iter(cache))
    assert cache.pop(sample_key) is not None
    assert sample_key not in cache
    assert cache.pop(sample_key, "missing") == "missing"
    with pytest.raises(KeyError):
        cache.pop(sample_key)
    cache.clear()
    assert len(cache) == 0
    assert not cache
    assert cache.total_bytes == 0


# 函数用途: 验证小上限（max_entries < 2*shards）与动态缩容均严格满足全局上限。
def test_tiny_entry_cap_and_dynamic_shrink_enforced_globally():
    limit = [3]
    byte_limit = [512]
    cache = ShardedByteBudgetCache(
        "tiny_cap",
        shard_count=16,
        max_entries=lambda: limit[0],
        max_bytes=lambda: byte_limit[0],
        register_health=False,
    )
    for i in range(25):
        assert cache.put(f"item-{i}", i, size_bytes=64) is True
        assert len(cache) <= 3
        assert cache.total_bytes <= 512

    # 扩大后再动态缩小字节与条数上限，下一次 put 立即全局裁剪到位。
    limit[0] = 64
    byte_limit[0] = 8192
    for i in range(40):
        assert cache.put(f"wide-{i}", i, size_bytes=128) is True
    assert len(cache) > 5

    limit[0] = 5
    byte_limit[0] = 500
    assert cache.put("shrink-trigger", "ok", size_bytes=100) is True
    assert len(cache) <= 5
    assert cache.total_bytes <= 500
    assert cache.total_bytes == sum(
        entry.size_bytes for shard in cache._shards for entry in shard.entries.values()
    )


# 函数用途: 验证非小上限的动态缩容也在下一次 put 立即全局裁剪，不等其它分片各自再写一次。
def test_non_tiny_shrink_trims_every_shard_on_next_put():
    limit = [64]
    byte_limit = [1 << 20]
    cache = ShardedByteBudgetCache(
        "wide_shrink",
        shard_count=4,
        max_entries=lambda: limit[0],
        max_bytes=lambda: byte_limit[0],
        register_health=False,
    )
    for i in range(64):
        assert cache.put(f"wide-{i}", i, size_bytes=16) is True
    assert len(cache) > 32

    # 16 >= 2 * 4 个分片，不是小上限：只有缩容触发的全局淘汰能让其它三片也降到预算内。
    limit[0] = 16
    assert cache.put("shrink-trigger", "ok", size_bytes=16) is True
    assert len(cache) <= 16
    assert "shrink-trigger" in cache


# 函数用途: 验证命中读取刷新 LRU：被读过的旧键在淘汰时保留，最久未用的键先出。
def test_get_refreshes_lru_before_eviction():
    cache = ShardedByteBudgetCache("lru", shard_count=1, max_entries=3, max_bytes=4096, register_health=False)
    for key in ("a", "b", "c"):
        assert cache.put(key, key, size_bytes=16) is True
    assert cache.get("a") == "a"
    assert cache.put("d", "d", size_bytes=16) is True
    assert "a" in cache and "d" in cache
    assert "b" not in cache


# 函数用途: 验证预算回调只在 put 与 stats() 求值，get/pop/__contains__/__getitem__/__len__ 绝不求值。
def test_budget_callables_evaluated_on_put_only_never_on_get():
    calls = {"entries": 0, "bytes": 0, "entry_bytes": 0}

    def max_entries() -> int:
        calls["entries"] += 1
        return 128

    def max_bytes() -> int:
        calls["bytes"] += 1
        return 16384

    def max_entry_bytes() -> int:
        calls["entry_bytes"] += 1
        return 1024

    cache = ShardedByteBudgetCache(
        "put_only_budget",
        shard_count=8,
        max_entries=max_entries,
        max_bytes=max_bytes,
        max_entry_bytes=max_entry_bytes,
        register_health=False,
    )
    assert calls == {"entries": 0, "bytes": 0, "entry_bytes": 0}
    assert cache.put("alpha", 1, size_bytes=64) is True
    assert calls == {"entries": 1, "bytes": 1, "entry_bytes": 1}

    for _ in range(10):
        assert cache.get("alpha") == 1
        assert cache.get("missing", -1) == -1
        assert "alpha" in cache
        assert "missing" not in cache
        assert cache["alpha"] == 1
        assert len(cache) == 1
        assert cache.total_bytes == 64
    assert cache.pop("alpha") == 1
    assert calls == {"entries": 1, "bytes": 1, "entry_bytes": 1}

    snap = cache.stats()
    assert snap["hits"] == 10 and snap["misses"] == 10
    assert calls == {"entries": 2, "bytes": 2, "entry_bytes": 2}


# 函数用途: 验证分片计数与 health_metrics.health_provider_snapshot("caches") 暴露全部 5 个生产缓存。
def test_health_provider_snapshot_exposes_migrated_and_custom_caches():
    provider_name = "s6_1_test_custom_cache"
    custom = ShardedByteBudgetCache(
        provider_name,
        shard_count=4,
        max_entries=64,
        max_bytes=4096,
        max_entry_bytes=128,
        register_health=True,
    )
    try:
        custom.put("hit-key", "ok", size_bytes=64)
        assert custom.get("hit-key") == "ok"
        assert custom.get("miss-key") is None
        assert custom.put("too-large", "x", size_bytes=256) is False

        snapshot = health_metrics.health_provider_snapshot("caches")
        for expected_name in (
            "task_status",
            "owner_index_writes",
            "owner_index_files",
            "task_links",
            "thread_records",
            provider_name,
        ):
            assert expected_name in snapshot
            row = snapshot[expected_name]
            for field in ("entries", "bytes", "max_bytes", "max_entries", "shards", "hits", "misses", "evictions"):
                assert type(row[field]) is int

        assert snapshot[provider_name]["hits"] == 1
        assert snapshot[provider_name]["misses"] == 1
        assert snapshot[provider_name]["oversize_rejects"] == 1
        assert snapshot[provider_name]["entries"] == 1
        assert snapshot[provider_name]["bytes"] == 64
    finally:
        custom.unregister()
    assert provider_name not in health_metrics.health_provider_snapshot("caches")


# 函数用途: 验证有/无容量画像时 5 个生产缓存的字节预算下限与 18C/128G 派生上限精确匹配计划。
def test_derived_budgets_without_profile_and_on_18c_128g(monkeypatch):
    mib = 1024 * 1024
    gib = 1024 * mib

    monkeypatch.setattr(cp, "_PROFILE", None)
    no_profile = health_metrics.health_provider_snapshot("caches")
    assert no_profile["task_status"]["max_bytes"] == 16 * mib
    assert no_profile["owner_index_writes"]["max_bytes"] == 12 * mib
    assert no_profile["owner_index_files"]["max_bytes"] == 4 * mib
    assert no_profile["task_links"]["max_bytes"] == 16 * mib
    assert no_profile["thread_records"]["max_bytes"] == 32 * mib

    profile_18c = {"derived": cp.derive_capacity(18, 128 * gib, 245760)}
    monkeypatch.setattr(cp, "_PROFILE", profile_18c)
    with_18c = health_metrics.health_provider_snapshot("caches")
    assert with_18c["task_status"]["max_bytes"] == 256 * mib
    assert with_18c["owner_index_writes"]["max_bytes"] == 192 * mib
    assert with_18c["owner_index_files"]["max_bytes"] == 64 * mib
    assert with_18c["task_links"]["max_bytes"] == 256 * mib
    assert with_18c["thread_records"]["max_bytes"] == 512 * mib


# LLM: 按 G5 使用 Context().run 启动线程并在返回前全部 join；并发读/写/淘汰/快照后核对精确字节守恒。
# 函数用途: 验证 16 分片在多线程高并发读写淘汰下无死锁、无字节漂移且不超预算。
def test_multithreaded_concurrent_stress_across_16_shards():
    max_entries = 256
    max_bytes = 32 * 1024
    cache = ShardedByteBudgetCache(
        "stress_16",
        shard_count=16,
        max_entries=max_entries,
        max_bytes=max_bytes,
        max_entry_bytes=512,
        register_health=False,
    )
    worker_count = 16
    barrier = threading.Barrier(worker_count)
    errors: list[BaseException] = []

    def worker(worker_id: int) -> None:
        try:
            barrier.wait(timeout=10.0)
            for step in range(250):
                key = f"w{worker_id % 4}:k{(worker_id * 37 + step) % 120}"
                size = 64 + ((step * 29 + worker_id) % 300)
                cache.put(key, (worker_id, step), size_bytes=size)
                _ = cache.get(key)
                if step % 17 == 0:
                    cache.pop(f"w{worker_id % 4}:k{(step + 11) % 120}", None)
                if step % 50 == 0:
                    snap = cache.stats()
                    assert snap["bytes"] >= 0
                    assert snap["entries"] >= 0
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [
        threading.Thread(target=Context().run, args=(worker, idx), daemon=True)
        for idx in range(worker_count)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20.0)
        assert not thread.is_alive()

    assert not errors
    exact_bytes = sum(
        entry.size_bytes for shard in cache._shards for entry in shard.entries.values()
    )
    exact_entries = sum(len(shard.entries) for shard in cache._shards)
    assert cache.total_bytes == exact_bytes
    assert len(cache) == exact_entries
    assert exact_entries <= max_entries
    assert exact_bytes <= max_bytes
    assert all(type(k) is str for k in cache.keys())


# 函数用途: 验证 owner_wake_discovery._TASK_STATUS_CACHE 使用紧凑 str 键并尊重容量猴补丁。
def test_owner_wake_discovery_task_status_cache_migrated(tmp_path, monkeypatch):
    assert isinstance(discovery._TASK_STATUS_CACHE, ShardedByteBudgetCache)
    monkeypatch.setattr(discovery, "_TASK_STATUS_CACHE_MAX_ENTRIES_COUNT", 4)
    paths: list[Path] = []
    for i in range(8):
        path = tmp_path / f"task-{i}.json"
        path.write_text(json.dumps({"task_id": f"t-{i}", "status": "DONE"}), encoding="utf-8")
        paths.append(path)
        assert discovery._read_cached_task_status_fields(path) == (f"t-{i}", "DONE")
    assert len(discovery._TASK_STATUS_CACHE) <= 4
    assert all(type(k) is str for k in discovery._TASK_STATUS_CACHE.keys())
    with pytest.raises(TypeError):
        _ = paths[0] in discovery._TASK_STATUS_CACHE


# 函数用途: 验证 home_indexes 的指纹缓存与文件代次缓存均使用紧凑 str 键且小上限精确生效。
def test_home_indexes_compact_str_keys_and_tiny_cap(tmp_path, monkeypatch):
    assert isinstance(home_indexes._INDEX_WRITE_CACHE, ShardedByteBudgetCache)
    assert isinstance(home_indexes._INDEX_WRITE_FILES, ShardedByteBudgetCache)

    home = home_paths(tmp_path / "home")
    ref = home_indexes.TaskIndexRef("local/main", "task-1", tmp_path / "t1", "running", "demo")
    payload = home_indexes._task_payload(ref)
    key = home_indexes._index_cache_key(
        home.global_index_active_tasks_jsonl,
        payload,
        home_indexes.key_fields_for_index_file(home.global_index_active_tasks_jsonl),
    )
    assert type(key) is str
    assert key.partition("\x1f")[0] == str(home.global_index_active_tasks_jsonl.resolve())

    monkeypatch.setattr(home_indexes, "_INDEX_WRITE_CACHE_CAPACITY_COUNT", 3)
    for idx in range(6):
        sub_home = home_paths(tmp_path / f"h-{idx}")
        home_indexes.register_task_ref(
            sub_home,
            home_indexes.TaskIndexRef("local/main", f"task-{idx}", tmp_path / f"w-{idx}", "running"),
        )
        assert len(home_indexes._INDEX_WRITE_CACHE) <= 3
        assert len(home_indexes._INDEX_WRITE_FILES) <= 3
    assert all(type(k) is str for k in home_indexes._INDEX_WRITE_CACHE.keys())
    assert all(type(k) is str for k in home_indexes._INDEX_WRITE_FILES.keys())


# 函数用途: 验证 store_tasks._TASK_LINK_CACHE 紧凑 str 键、兼容锁下 pop、克隆隔离与超大跳过。
def test_store_tasks_cache_lock_pop_clone_and_oversize(tmp_path, monkeypatch):
    assert isinstance(store_tasks._TASK_LINK_CACHE, ShardedByteBudgetCache)
    store = ConversationStore(tmp_path / "conversations")
    thread = store.threads.get_or_create({"canonical_user_id": "owner", "channel": "internal"})
    link = store.tasks.bind({"thread_id": thread.thread_id, "task_id": "task-s6-1", "goal": "demo"})
    path = store.storage.task_path(link.task_id)

    loaded, err = store_tasks._read_task_link(path, link.task_id)
    assert err is None and loaded is not None
    assert str(path) in store_tasks._TASK_LINK_CACHE
    assert all(type(k) is str for k in store_tasks._TASK_LINK_CACHE.keys())
    with pytest.raises(TypeError):
        _ = path in store_tasks._TASK_LINK_CACHE

    # 兼容外部先持 _TASK_LINK_CACHE_LOCK 再 pop 失效路径（无死锁且确实失效）。
    with store_tasks._TASK_LINK_CACHE_LOCK:
        removed = store_tasks._TASK_LINK_CACHE.pop(str(path), None)
    assert removed is not None
    assert str(path) not in store_tasks._TASK_LINK_CACHE

    # 超单条 256 KiB 上限的任务链接不缓存并计入 oversize_rejects。
    huge_link = replace(link, goal="g" * (270 * 1024))
    path.write_text(json.dumps(huge_link.to_dict()), encoding="utf-8")
    before_rejects = store_tasks._TASK_LINK_CACHE.stats()["oversize_rejects"]
    loaded_huge, err_huge = store_tasks._read_task_link(path, link.task_id)
    assert err_huge is None and loaded_huge is not None
    assert str(path) not in store_tasks._TASK_LINK_CACHE
    assert store_tasks._TASK_LINK_CACHE.stats()["oversize_rejects"] == before_rejects + 1

    # 猴补丁条数上限立即生效。
    monkeypatch.setattr(store_tasks, "_TASK_LINK_CACHE_MAX_ENTRIES_COUNT", 2)
    for idx in range(5):
        tid = f"cap-{idx}"
        item = ThreadTaskLink(thread_id=thread.thread_id, task_id=tid, goal="small", status="active")
        item_path = store.storage.task_path(tid)
        item_path.write_text(json.dumps(item.to_dict()), encoding="utf-8")
        res, read_err = store_tasks._read_task_link(item_path, tid)
        assert read_err is None and res is not None
    assert len(store_tasks._TASK_LINK_CACHE) <= 2


# 函数用途: 验证 store_threads._THREAD_RECORD_CACHE 紧凑 str 键、总字节同步及 OrderedDict 猴补丁回退。
def test_store_threads_cache_migrated_and_legacy_ordereddict_seam(tmp_path, monkeypatch):
    assert isinstance(store_threads._THREAD_RECORD_CACHE, ShardedByteBudgetCache)
    store_threads._clear_cached_threads()
    assert store_threads._THREAD_RECORD_CACHE.total_bytes == 0

    row = ConversationThread(thread_id="t-1", canonical_user_id="owner", metadata={"nested": [1]})
    p1 = tmp_path / "t-1.json"
    p2 = tmp_path / "t-2.json"
    store_threads._store_cached_thread(p1, (1, 120, 2, 3), row)
    store_threads._store_cached_thread(p2, (2, 180, 2, 3), replace(row, thread_id="t-2"))
    assert store_threads._THREAD_RECORD_CACHE.total_bytes == 300
    assert str(p1) in store_threads._THREAD_RECORD_CACHE
    assert all(type(k) is str for k in store_threads._THREAD_RECORD_CACHE.keys())
    with pytest.raises(TypeError):
        _ = p1 in store_threads._THREAD_RECORD_CACHE

    store_threads._drop_cached_thread(p1)
    assert store_threads._THREAD_RECORD_CACHE.total_bytes == 180
    store_threads._clear_cached_threads()
    assert store_threads._THREAD_RECORD_CACHE.total_bytes == 0

    # 猴补丁为普通 OrderedDict 时完整走既有回退路径与精确全局 LRU 顺序。
    monkeypatch.setattr(store_threads, "_THREAD_RECORD_CACHE", OrderedDict())
    monkeypatch.setattr(store_threads, "_THREAD_CACHE_MAX_TOTAL_BYTES", 250)
    monkeypatch.setattr(store_threads, "_THREAD_RECORD_CACHE_MAX_ENTRIES_COUNT", 2)
    a, b, c = [tmp_path / f"legacy-{name}.json" for name in ("a", "b", "c")]
    store_threads._store_cached_thread(a, (1, 100, 2, 3), row)
    store_threads._store_cached_thread(b, (2, 100, 2, 3), row)
    assert store_threads._THREAD_RECORD_CACHE_TOTAL_BYTES == 200
    store_threads._store_cached_thread(c, (3, 100, 2, 3), row)
    assert list(store_threads._THREAD_RECORD_CACHE) == [str(b), str(c)]
    assert store_threads._THREAD_RECORD_CACHE_TOTAL_BYTES == 200
    store_threads._clear_cached_threads()
    assert store_threads._THREAD_RECORD_CACHE_TOTAL_BYTES == 0
