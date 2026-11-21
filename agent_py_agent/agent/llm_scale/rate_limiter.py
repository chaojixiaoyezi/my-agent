"""每租户令牌桶限流(Tier 3):平滑突发、租户间公平——一个租户刷爆不拖垮其他租户。

令牌桶经典算法,自建(无依赖):桶容量 burst,每秒补 rps 个令牌;来一个请求扣 1(或按预估
token 扣权重),够则放行。注入时钟 → 确定性测试(不靠真实 sleep)。线程安全(每桶一把锁)。

跨实例一致限流(N 个 worker 副本共享同一租户配额)需把桶状态放 Redis——研究确认是"没人做"的
空白点;本类是单实例权威,多副本时每副本独立桶(配额按副本数均分)或后续换 Redis 后端。
"""

from __future__ import annotations

import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass

# 租户桶字典水位:超过即先回收"已回满令牌"的惰性桶(重建状态完全等价,绝不放宽在途限流),
# 防长跑进程随历史租户数无界增长(审计 #16)。真·活跃且在限流中的租户是工作集不是泄漏,保留。
_MAX_TENANT_COUNT = 50_000


def _now_ms() -> int:
    """单调时钟(毫秒):不受系统时间回拨影响,适合限流计时。"""
    return time.monotonic_ns() // 1_000_000


@dataclass
class _BucketState:
    tokens: float
    last_refill_ms: int


class TokenBucket:
    """单令牌桶:容量 capacity,每秒补 refill_per_sec 个。try_consume(n) 够则扣返回 True。"""

    def __init__(self, capacity: float, refill_per_sec: float, *, clock: Callable[[], int] | None = None) -> None:
        self._cap = float(capacity)
        self._rate = float(refill_per_sec)
        self._clock = clock or _now_ms
        self._state = _BucketState(tokens=float(capacity), last_refill_ms=self._clock())
        self._lock = threading.Lock()

    def try_consume(self, tokens: float = 1.0) -> bool:
        with self._lock:
            self._refill_locked()
            if self._state.tokens >= tokens:
                self._state.tokens -= tokens
                return True
            return False

    def available(self) -> float:
        with self._lock:
            self._refill_locked()
            return self._state.tokens

    def is_full(self) -> bool:
        """令牌已回满(该租户近期未消费)。此时逐出再惰性重建状态完全等价,可安全回收。"""
        with self._lock:
            self._refill_locked()
            return self._state.tokens >= self._cap

    def _refill_locked(self) -> None:
        now = self._clock()
        elapsed_ms = now - self._state.last_refill_ms
        if elapsed_ms <= 0:
            return  # 时钟未前进(或同毫秒内多次调用)
        gained = (elapsed_ms / 1000.0) * self._rate
        self._state.tokens = min(self._cap, self._state.tokens + gained)
        self._state.last_refill_ms = now


@dataclass
class _TenantShard:
    capacity: int
    lock: threading.Lock
    buckets: OrderedDict[str, tuple[TokenBucket, float]]


class TenantRateLimiter:
    """每租户令牌桶；分片内只从到期索引头部回收，满额时返回结构化退避原因。"""

    def __init__(
        self, rps: float, burst: float, *, clock: Callable[[], int] | None = None, max_tenants: int = _MAX_TENANT_COUNT
    ) -> None:
        self._rps = float(rps)
        self._burst = float(burst)
        self._clock = clock or _now_ms
        capacity = max(1, int(max_tenants))
        count = min(16, max(1, capacity // 16))
        self._shards = [
            _TenantShard(capacity // count + (index < capacity % count), threading.Lock(), OrderedDict())
            for index in range(count)
        ]
        self._refill_ms = self._burst / self._rps * 1000 if self._rps > 0 else float("inf")

    def _shard_for(self, tenant: str) -> _TenantShard:
        return self._shards[hash(tenant) % len(self._shards)]

    def check(self, tenant: str, tokens: float = 1.0) -> str:
        if tokens < 0:
            raise ValueError("限流权重不能为负数")
        shard = self._shard_for(tenant)
        with shard.lock:
            now = self._clock()
            for _ in range(16):
                if not shard.buckets or next(iter(shard.buckets.values()))[1] > now:
                    break
                shard.buckets.popitem(last=False)
            item = shard.buckets.get(tenant)
            if item is None:
                if len(shard.buckets) >= shard.capacity:
                    return "rate_tenant_capacity"
                if tokens > self._burst:
                    return "rate_limited"
                if tokens == 0:
                    return "ok"
                item = (TokenBucket(self._burst, self._rps, clock=self._clock), 0)
            bucket, _ = item
            if not bucket.try_consume(tokens):
                return "rate_limited"
            if tokens > 0:
                shard.buckets[tenant] = (bucket, self._clock() + self._refill_ms)
                shard.buckets.move_to_end(tenant)
            return "ok"

    def allow(self, tenant: str, tokens: float = 1.0) -> bool:
        return self.check(tenant, tokens) == "ok"

    def retry_after(self, tenant: str, tokens: float = 1.0) -> float | None:
        if self._rps <= 0 or tokens > self._burst:
            return None
        return max(0.001, (tokens - self.available(tenant)) / self._rps)

    def available(self, tenant: str) -> float:
        shard = self._shard_for(tenant)
        with shard.lock:
            item = shard.buckets.get(tenant)
            return self._burst if item is None else item[0].available()

    def reset(self, tenant: str) -> None:
        shard = self._shard_for(tenant)
        with shard.lock:
            shard.buckets.pop(tenant, None)

    def tenant_count(self) -> int:
        total = 0
        for shard in self._shards:
            with shard.lock:
                total += len(shard.buckets)
        return total
