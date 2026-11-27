from __future__ import annotations

# LLM: S6-1 分片受限字节预算缓存：采用 2 的幂分片短锁消除 32C/64C free-threaded 3.14t 下的全局缓存锁竞争；
#   只接受精确 str 键（拒绝 Path 等重对象滞留内存），只存放可重建、无租约的读投影快照。
#   命中/未命中/淘汰/超限拒绝计数作为普通 int 留在各分片内并在已有分片锁下更新，绝不在 get/put 上调用
#   health_metrics 跨线程指标；仅通过 health_metrics.register_health_provider("caches", ...) 暴露 O(分片) 快照，
#   不导入 gateway_parts。预算回调仅在 put 与 stats() 求值，get 绝不求值预算回调。
#   小上限（max_entries < 2 * shard_count 或单条字节大于单片字节份额）与预算动态收紧时，按固定分片顺序加锁执行
#   全局精确淘汰，确保测试缩容上限与总字节预算严格成立。迭代顺序不承诺全局 LRU。
# 模块用途: 提供按字节与条目双限、2 的幂分片锁、仅限紧凑 str 键的进程内只读投影缓存。
import threading
from collections import OrderedDict
from collections.abc import Callable, Iterator
from time import perf_counter_ns as _perf_counter_ns
from typing import Any

from ..observability import health_metrics

# 分片字节预算缓存的默认分片数量（2 的幂，用于降低多核锁竞争）。
BOUNDED_BYTE_CACHE_DEFAULT_SHARDS_COUNT = 16
# pop 未给 default 的哨兵：未命中时抛 KeyError，与 dict.pop 一致。
_POP_NO_DEFAULT = object()


# 类用途: 单个缓存条目的轻量存储槽，记录估算字节数、值与单调访问时刻，命中刷新时不分配新元组。
class _CacheEntry:
    __slots__ = ("size_bytes", "value", "touched_ns")

    # 函数用途: 初始化单条缓存槽位。
    def __init__(self, size_bytes: int, value: Any, touched_ns: int) -> None:
        self.size_bytes = size_bytes
        self.value = value
        self.touched_ns = touched_ns


# 类用途: 单个缓存分片，独立持有短锁、有序 LRU 表、精确字节累计与分片内统计计数。
class _CacheShard:
    __slots__ = (
        "lock",
        "entries",
        "bytes_used",
        "hits",
        "misses",
        "evictions",
        "oversize_rejects",
        "last_touched_ns",
    )

    # 函数用途: 初始化空分片状态与分片独立锁。
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.entries: OrderedDict[str, _CacheEntry] = OrderedDict()
        self.bytes_used: int = 0
        self.hits: int = 0
        self.misses: int = 0
        self.evictions: int = 0
        self.oversize_rejects: int = 0
        self.last_touched_ns: int = 0


# 函数用途: 严格校验缓存键为精确 str 类型，阻止 Path 或元组等重对象进入缓存字典。
def _require_str_key(key: Any) -> str:
    if type(key) is not str:
        raise TypeError(
            f"ShardedByteBudgetCache key must be exact str, got {type(key).__name__}"
        )
    return key


# 函数用途: 在持有分片锁的前提下生成分片内严格单调递增的访问时刻戳（纳秒）。
def _next_touched_ns(shard: _CacheShard) -> int:
    stamp = _perf_counter_ns()
    if stamp <= shard.last_touched_ns:
        stamp = shard.last_touched_ns + 1
    shard.last_touched_ns = stamp
    return stamp


# 函数用途: 解析整型或零参回调形式的上限值并钳制到非负整数。
def _resolve_limit(spec: int | Callable[[], int]) -> int:
    value = spec() if callable(spec) else spec
    return max(0, int(value))


# LLM: 锁序固定：常规单分片操作仅持单把 shard.lock；跨分片操作（全局缩容淘汰、clear）只在未持任何分片锁时按
#   0..shard_count-1 固定升序取锁；绝不与外部模块锁反向嵌套（外部锁 -> 分片锁为合法顺序）。
# 类用途: 带 2 的幂分片锁、紧凑 str 键、动态字节/条目双上限与健康快照注册的进程内只读缓存。
class ShardedByteBudgetCache:
    # 函数用途: 构造分片字节预算缓存，并默认向 health_metrics 的 caches 分段注册只读快照。
    def __init__(
        self,
        name: str,
        *,
        shard_count: int = BOUNDED_BYTE_CACHE_DEFAULT_SHARDS_COUNT,
        max_entries: int | Callable[[], int],
        max_bytes: int | Callable[[], int],
        max_entry_bytes: int | Callable[[], int] = 0,
        register_health: bool = True,
    ) -> None:
        if type(name) is not str or not name.strip():
            raise ValueError("cache name must be a non-empty str")
        if type(shard_count) is not int or shard_count < 1 or (shard_count & (shard_count - 1)) != 0:
            raise ValueError("shard_count must be a positive power of 2")
        self._name = name
        self._shard_count = shard_count
        self._shard_mask = shard_count - 1
        self._shards: tuple[_CacheShard, ...] = tuple(_CacheShard() for _ in range(shard_count))
        self._max_entries_spec = max_entries
        self._max_bytes_spec = max_bytes
        self._max_entry_bytes_spec = max_entry_bytes
        # 仅在首次写入或上限变化时更新，稳态 put 只读不写，避免 3.14t 跨核缓存行抖动。
        self._last_max_entries: int = -1
        self._last_max_bytes: int = -1
        # T6-03：有分片超出自己的份额（超大单条、预算收紧、从小上限放大后的遗留）时为真，此后写入一律走全局淘汰，
        #   直到全局淘汰确认每个分片都回到份额内。只在持有全部分片锁时写；put 无锁读，偶尔读到旧值只多做一次全局淘汰。
        self._over_share = False
        self._registered_health = False
        if register_health:
            health_metrics.register_health_provider("caches", self._name, self.stats)
            self._registered_health = True

    @property
    def name(self) -> str:
        return self._name

    @property
    def shard_count(self) -> int:
        return self._shard_count

    @property
    def total_bytes(self) -> int:
        total = 0
        for shard in self._shards:
            with shard.lock:
                total += shard.bytes_used
        return total

    # 函数用途: 注销本缓存向 health_metrics 登记的健康快照提供者（供测试或重置清理使用）。
    def unregister(self) -> None:
        if self._registered_health:
            health_metrics.unregister_health_provider("caches", self._name)
            self._registered_health = False

    # LLM: 热路径只取目标单分片短锁，绝不求值预算回调，也不调用全局 health_metrics 计数器。
    # 函数用途: 按精确 str 键读取缓存值并刷新分片内 LRU，未命中时返回 default。
    def get(self, key: str, default: Any = None) -> Any:
        _require_str_key(key)
        shard = self._shards[hash(key) & self._shard_mask]
        with shard.lock:
            entry = shard.entries.get(key)
            if entry is None:
                shard.misses += 1
                return default
            shard.entries.move_to_end(key)
            entry.touched_ns = _next_touched_ns(shard)
            shard.hits += 1
            return entry.value

    # LLM: 仅在 put 时求值动态上限；稳态大上限只持目标单分片锁并按 divmod 精确分摊配额（总和恒 <= 总预算）；
    #   仅在小上限（max_entries < 2 * shard_count 或单条字节超过单片份额）或上限缩小时，释放单分片锁后执行全局精确淘汰。
    # 函数用途: 写入或更新带估算字节数的缓存条目，超单条/总字节上限时移除旧键并拒绝入表。
    def put(self, key: str, value: Any, size_bytes: int) -> bool:
        _require_str_key(key)
        item_bytes = int(size_bytes)
        if item_bytes < 0:
            raise ValueError("size_bytes must be non-negative")

        total_max_entries = _resolve_limit(self._max_entries_spec)
        total_max_bytes = _resolve_limit(self._max_bytes_spec)
        max_entry_bytes = _resolve_limit(self._max_entry_bytes_spec)

        shard_idx = hash(key) & self._shard_mask
        shard = self._shards[shard_idx]

        shrunk = (
            (self._last_max_entries >= 0 and total_max_entries < self._last_max_entries)
            or (self._last_max_bytes >= 0 and total_max_bytes < self._last_max_bytes)
        )
        if self._last_max_entries != total_max_entries:
            self._last_max_entries = total_max_entries
        if self._last_max_bytes != total_max_bytes:
            self._last_max_bytes = total_max_bytes

        if total_max_entries <= 0 or total_max_bytes <= 0:
            with shard.lock:
                shard.oversize_rejects += 1
            self._evict_global(0, 0)
            return False

        if (max_entry_bytes > 0 and item_bytes > max_entry_bytes) or item_bytes > total_max_bytes:
            with shard.lock:
                previous = shard.entries.pop(key, None)
                if previous is not None:
                    shard.bytes_used -= previous.size_bytes
                shard.oversize_rejects += 1
            if shrunk:
                self._evict_global(total_max_entries, total_max_bytes)
            return False

        e_base, e_rem = divmod(total_max_entries, self._shard_count)
        shard_max_entries = e_base + (1 if shard_idx < e_rem else 0)
        b_base, b_rem = divmod(total_max_bytes, self._shard_count)
        shard_max_bytes = b_base + (1 if shard_idx < b_rem else 0)
        tiny_cap = total_max_entries < 2 * self._shard_count or item_bytes > shard_max_bytes

        with shard.lock:
            previous = shard.entries.pop(key, None)
            if previous is not None:
                shard.bytes_used -= previous.size_bytes
            shard.entries[key] = _CacheEntry(item_bytes, value, _next_touched_ns(shard))
            shard.bytes_used += item_bytes
            if not tiny_cap:
                while shard.entries and (
                    len(shard.entries) > shard_max_entries
                    or shard.bytes_used > shard_max_bytes
                ):
                    _evicted_key, evicted = shard.entries.popitem(last=False)
                    shard.bytes_used -= evicted.size_bytes
                    shard.evictions += 1

        if tiny_cap or shrunk or self._over_share:
            self._evict_global(total_max_entries, total_max_bytes)
        return True

    # LLM: 小上限、动态缩容或有分片超出份额时进入；按 0..shard_count-1 升序持锁，淘汰各分片队头中访问时刻最早的条目。
    #   淘汰完仍持全部锁时重算"是否有分片超出份额"，供之后的常规写入决定是否继续走全局淘汰（T6-03）。
    # 函数用途: 跨分片执行全局精确条目与字节预算淘汰，保证总条目与总字节严格不超限。
    def _evict_global(self, total_max_entries: int, total_max_bytes: int) -> None:
        acquired: list[_CacheShard] = []
        try:
            for shard in self._shards:
                shard.lock.acquire()
                acquired.append(shard)
            total_entries = sum(len(shard.entries) for shard in self._shards)
            total_bytes = sum(shard.bytes_used for shard in self._shards)
            while total_entries > total_max_entries or total_bytes > total_max_bytes:
                oldest_shard: _CacheShard | None = None
                oldest_ns: int | None = None
                for shard in self._shards:
                    if not shard.entries:
                        continue
                    head_entry = next(iter(shard.entries.values()))
                    if oldest_ns is None or head_entry.touched_ns < oldest_ns:
                        oldest_ns = head_entry.touched_ns
                        oldest_shard = shard
                if oldest_shard is None:
                    break
                _evicted_key, evicted = oldest_shard.entries.popitem(last=False)
                oldest_shard.bytes_used -= evicted.size_bytes
                oldest_shard.evictions += 1
                total_entries -= 1
                total_bytes -= evicted.size_bytes
            self._over_share = self._any_shard_over_share_locked(total_max_entries, total_max_bytes)
        finally:
            for shard in reversed(acquired):
                shard.lock.release()

    # LLM: 调用方须已持全部分片锁；份额按 divmod 分摊，与 put 的单分片上限同一算法。
    # 函数用途: 判断是否有分片的条目数或字节数超出它在当前总上限下的份额。
    def _any_shard_over_share_locked(self, total_max_entries: int, total_max_bytes: int) -> bool:
        e_base, e_rem = divmod(total_max_entries, self._shard_count)
        b_base, b_rem = divmod(total_max_bytes, self._shard_count)
        for index, shard in enumerate(self._shards):
            if (len(shard.entries) > e_base + (1 if index < e_rem else 0)
                    or shard.bytes_used > b_base + (1 if index < b_rem else 0)):
                return True
        return False

    # 函数用途: 移除指定精确 str 键并归还其估算字节计数；未命中时返回 default 或抛出 KeyError。
    def pop(self, key: str, default: Any = _POP_NO_DEFAULT) -> Any:
        _require_str_key(key)
        shard = self._shards[hash(key) & self._shard_mask]
        with shard.lock:
            entry = shard.entries.pop(key, None)
            if entry is not None:
                shard.bytes_used -= entry.size_bytes
                return entry.value
        if default is not _POP_NO_DEFAULT:
            return default
        raise KeyError(key)

    # LLM: Q-27a：清空后没有分片超出份额，持全部分片锁时一并复位 _over_share，之后的常规写入不再走全局淘汰。
    # 函数用途: 清空全部分片条目并将字节累计归零（保留累计统计计数器的单调性）。
    def clear(self) -> None:
        acquired: list[_CacheShard] = []
        try:
            for shard in self._shards:
                shard.lock.acquire()
                acquired.append(shard)
            for shard in self._shards:
                shard.entries.clear()
                shard.bytes_used = 0
            self._over_share = False
        finally:
            for shard in reversed(acquired):
                shard.lock.release()

    # 函数用途: 返回当前全部分片缓存条目总数（O(分片) 逐片短锁快照）。
    def __len__(self) -> int:
        total = 0
        for shard in self._shards:
            with shard.lock:
                total += len(shard.entries)
        return total

    # 函数用途: 快速判断缓存是否非空，遇到首个非空分片即短路返回。
    def __bool__(self) -> bool:
        for shard in self._shards:
            with shard.lock:
                if shard.entries:
                    return True
        return False

    # 函数用途: 判断精确 str 键是否在缓存中（不改变 LRU 或命中计数）。
    def __contains__(self, key: object) -> bool:
        _require_str_key(key)
        shard = self._shards[hash(key) & self._shard_mask]
        with shard.lock:
            return key in shard.entries

    # 函数用途: 按精确 str 键直接读取已缓存值（供只读检查与兼容测试，缺失时抛 KeyError）。
    def __getitem__(self, key: str) -> Any:
        _require_str_key(key)
        shard = self._shards[hash(key) & self._shard_mask]
        with shard.lock:
            entry = shard.entries.get(key)
            if entry is None:
                raise KeyError(key)
            return entry.value

    # LLM: 逐片短锁采集快照并按访问时刻整理；不作为公开全局 LRU 契约，迭代顺序对调用方视为未指定。
    # 函数用途: 返回当前所有缓存键的快照迭代器。
    def __iter__(self) -> Iterator[str]:
        rows: list[tuple[int, str]] = []
        for shard in self._shards:
            with shard.lock:
                rows.extend((entry.touched_ns, key) for key, entry in shard.entries.items())
        rows.sort(key=lambda item: item[0])
        return iter([key for _stamp, key in rows])

    # 函数用途: 返回当前所有缓存键的列表快照。
    def keys(self) -> list[str]:
        return list(self)

    # 函数用途: 返回当前所有 (键, 值) 对的列表快照。
    def items(self) -> list[tuple[str, Any]]:
        rows: list[tuple[int, str, Any]] = []
        for shard in self._shards:
            with shard.lock:
                rows.extend(
                    (entry.touched_ns, key, entry.value)
                    for key, entry in shard.entries.items()
                )
        rows.sort(key=lambda item: item[0])
        return [(key, value) for _stamp, key, value in rows]

    # LLM: O(分片) 无 I/O 汇总，供 health_metrics.health_provider_snapshot("caches") 暴露给 /status。
    # 函数用途: 汇总各分片条目数、估算字节数、当前生效预算及命中/未命中/淘汰/超限拒绝计数。
    def stats(self) -> dict[str, int]:
        entries = 0
        total_bytes = 0
        hits = 0
        misses = 0
        evictions = 0
        oversize_rejects = 0
        for shard in self._shards:
            with shard.lock:
                entries += len(shard.entries)
                total_bytes += shard.bytes_used
                hits += shard.hits
                misses += shard.misses
                evictions += shard.evictions
                oversize_rejects += shard.oversize_rejects
        return {
            "entries": entries,
            "bytes": total_bytes,
            "max_bytes": _resolve_limit(self._max_bytes_spec),
            "max_entries": _resolve_limit(self._max_entries_spec),
            "max_entry_bytes": _resolve_limit(self._max_entry_bytes_spec),
            "shards": self._shard_count,
            "hits": hits,
            "misses": misses,
            "evictions": evictions,
            "oversize_rejects": oversize_rejects,
        }


__all__ = [
    "BOUNDED_BYTE_CACHE_DEFAULT_SHARDS_COUNT",
    "ShardedByteBudgetCache",
]
