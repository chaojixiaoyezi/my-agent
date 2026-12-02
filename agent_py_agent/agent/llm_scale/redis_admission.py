"""Redis 跨副本 LLM 准入状态：原子限流、预算与带租约的全局并发槽。"""

from __future__ import annotations

import hashlib
import logging
import random
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from agent_py_agent.agent.llm_scale.admission import (
    AdmissionResult,
    LLMAdmission,
    ReservationKey,
    SettlementOutcome,
    validate_usage,
)
from agent_py_agent.agent.llm_scale.concurrency import ConcurrencyTimeout

if TYPE_CHECKING:
    from agent_py_agent.agent.queue_worker import DeliveryContext

RedisClient = Any  # redis-py 的 eval 是动态 Lua 参数面；调用点仍逐项显式传参，不暴露服务 varargs 接口。
logger = logging.getLogger(__name__)


class RedisAdmissionUnavailable(RuntimeError):
    """Redis 网络 I/O 未确认，调用者按实际发送阶段处理。"""


@contextmanager
def _redis_io(phase: str) -> Iterator[None]:
    try:
        yield
    except Exception as exc:
        try:
            from redis.exceptions import ConnectionError as RedisConnectionError
            from redis.exceptions import TimeoutError as RedisTimeoutError
        except ImportError:
            raise exc from None

        if not isinstance(exc, (RedisConnectionError, RedisTimeoutError)):
            raise
        raise RedisAdmissionUnavailable(
            f"REDIS_ADMISSION_IO_UNCONFIRMED: phase={phase} error_type={type(exc).__name__}；"
            "未获确认，核对当前请求尝试的预算记录",
        ) from exc


@dataclass(frozen=True)
class RedisAdmissionConfig:
    rps: float
    burst: float
    token_limit: int
    window_seconds: float
    max_in_flight: int
    usd_limit: float = 0
    lease_seconds: float = 900


_RATE_SCRIPT = """
local now = redis.call('TIME')
local now_ms = (tonumber(now[1]) * 1000) + math.floor(tonumber(now[2]) / 1000)
local cap = tonumber(ARGV[1])
local rate = tonumber(ARGV[2])
local cost = tonumber(ARGV[3])
local values = redis.call('HMGET', KEYS[1], 'tokens', 'updated_ms')
local tokens = tonumber(values[1]) or cap
local updated = tonumber(values[2]) or now_ms
tokens = math.min(cap, tokens + math.max(0, now_ms - updated) * rate / 1000)
local allowed = 0
if tokens >= cost then tokens = tokens - cost; allowed = 1 end
redis.call('HSET', KEYS[1], 'tokens', tokens, 'updated_ms', now_ms)
local ttl = math.max(1000, math.ceil((cap / math.max(rate, 0.001)) * 2000))
redis.call('PEXPIRE', KEYS[1], ttl)
return {allowed, tostring(tokens)}
"""

_BUDGET_CHARGE_SCRIPT = """
local now = redis.call('TIME')
local now_ms = (tonumber(now[1]) * 1000) + math.floor(tonumber(now[2]) / 1000)
local limit = tonumber(ARGV[1])
local window_ms = tonumber(ARGV[2])
local charge = tonumber(ARGV[3])
local values = redis.call('HMGET', KEYS[1], 'spent', 'window_start_ms')
local spent = tonumber(values[1]) or 0
local started = tonumber(values[2]) or now_ms
if now_ms - started >= window_ms then spent = 0; started = now_ms end
local allowed = 0
if limit <= 0 or spent + charge <= limit then spent = spent + charge; allowed = 1 end
redis.call('HSET', KEYS[1], 'spent', spent, 'window_start_ms', started)
redis.call('PEXPIRE', KEYS[1], math.max(1000, window_ms * 2))
local remaining = limit <= 0 and -1 or math.max(0, limit - spent)
return {allowed, tostring(remaining)}
"""

_BUDGET_SETTLE_SCRIPT = """
local now = redis.call('TIME')
local now_ms = (tonumber(now[1]) * 1000) + math.floor(tonumber(now[2]) / 1000)
local window_ms = tonumber(ARGV[1])
local delta = tonumber(ARGV[2])
local values = redis.call('HMGET', KEYS[1], 'spent', 'window_start_ms')
local spent = tonumber(values[1]) or 0
local started = tonumber(values[2]) or now_ms
if now_ms - started >= window_ms then spent = 0; started = now_ms end
spent = math.max(0, spent + delta)
redis.call('HSET', KEYS[1], 'spent', spent, 'window_start_ms', started)
redis.call('PEXPIRE', KEYS[1], math.max(1000, window_ms * 2))
return tostring(spent)
"""

_BUDGET_READ_SCRIPT = """
local now = redis.call('TIME')
local now_ms = (tonumber(now[1]) * 1000) + math.floor(tonumber(now[2]) / 1000)
local limit = tonumber(ARGV[1])
local window_ms = tonumber(ARGV[2])
local values = redis.call('HMGET', KEYS[1], 'spent', 'window_start_ms')
local spent = tonumber(values[1]) or 0
local started = tonumber(values[2]) or now_ms
if now_ms - started >= window_ms then spent = 0 end
if ARGV[3] == 'spent' then return tostring(spent) end
return tostring(limit <= 0 and -1 or math.max(0, limit - spent))
"""

_RESERVE_SCRIPT = """
local ts = redis.call('TIME')
local now = (tonumber(ts[1]) * 1000) + math.floor(tonumber(ts[2]) / 1000)
local window = tonumber(ARGV[1])
local token_limit = tonumber(ARGV[2])
local usd_limit = tonumber(ARGV[3])
local token_estimate = tonumber(ARGV[4])
local usd_estimate = tonumber(ARGV[5])
local function read_budget(key)
    local row = redis.call('HMGET', key, 'spent', 'window_start_ms')
    local start = tonumber(row[2])
    if not start or now - start >= window then return 0, now end
    return tonumber(row[1]), start
end
local token_spent, token_start = read_budget(KEYS[1])
local usd_spent, usd_start = read_budget(KEYS[2])
if redis.call('EXISTS', KEYS[3]) == 1 then return {'reservation_exists', 0} end
if token_spent + token_estimate > token_limit then
    return {'budget_exceeded', 0, token_estimate > token_limit and -1 or token_start + window - now}
end
if usd_limit > 0 and usd_spent + usd_estimate > usd_limit then
    return {'usd_budget_exceeded', 0, usd_estimate > usd_limit and -1 or usd_start + window - now}
end
local function charge(key, spent, start)
    redis.call('HSET', key, 'spent', tostring(spent), 'window_start_ms', start)
    redis.call('PEXPIRE', key, math.max(1000, window * 2))
end
charge(KEYS[1], token_spent + token_estimate, token_start)
if usd_limit > 0 then charge(KEYS[2], usd_spent + usd_estimate, usd_start) end
redis.call('HSET', KEYS[3], 'state', 'started', 'token_start', token_start,
    'usd_start', usd_limit > 0 and usd_start or -1, 'token_estimate', ARGV[4], 'usd_estimate', ARGV[5])
redis.call('PEXPIRE', KEYS[3], math.max(3600000, window * 2))
return {'ok', tostring(token_limit - token_spent - token_estimate)}
"""

_SETTLE_RESERVATION_SCRIPT = """
local row = redis.call('HMGET', KEYS[3], 'state', 'token_start', 'usd_start', 'token_estimate', 'usd_estimate',
    'actual_tokens', 'actual_usd')
if not row[1] then return 0 end
if (row[6] and tonumber(row[6]) ~= tonumber(ARGV[2]))
    or (row[7] and ARGV[3] ~= '' and tonumber(row[7]) ~= tonumber(ARGV[3])) then return 3 end
if row[1] == 'settled' or (row[6] and ARGV[3] == '') then return 2 end
if row[1] ~= 'started' and row[1] ~= 'unknown' then return 3 end
local ts = redis.call('TIME')
local now = (tonumber(ts[1]) * 1000) + math.floor(tonumber(ts[2]) / 1000)
local window = tonumber(ARGV[1])
local function settle(key, original, delta)
    local budget = redis.call('HMGET', key, 'spent', 'window_start_ms')
    local start = tonumber(budget[2])
    if start and start == tonumber(original) and now - start < window then
        redis.call('HSET', key, 'spent', tostring(math.max(0, tonumber(budget[1]) + delta)))
    end
end
if not row[6] then
    settle(KEYS[1], row[2], tonumber(ARGV[2]) - tonumber(row[4]))
    redis.call('HSET', KEYS[3], 'actual_tokens', ARGV[2])
end
if ARGV[3] ~= '' then
    settle(KEYS[2], row[3], tonumber(ARGV[3]) - tonumber(row[5]))
    redis.call('HSET', KEYS[3], 'state', 'settled', 'actual_usd', ARGV[3])
elseif tonumber(row[3]) < 0 then
    redis.call('HSET', KEYS[3], 'state', 'settled')
else
    redis.call('HSET', KEYS[3], 'state', 'unknown')
end
return 1
"""

_MARK_RESERVATION_UNKNOWN_SCRIPT = """
if redis.call('HGET', KEYS[1], 'state') == 'started' then
    redis.call('HSET', KEYS[1], 'state', 'unknown')
end
return 0
"""

_ACQUIRE_SCRIPT = """
local now = redis.call('TIME')
local now_ms = (tonumber(now[1]) * 1000) + math.floor(tonumber(now[2]) / 1000)
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now_ms)
if redis.call('ZCARD', KEYS[1]) >= tonumber(ARGV[1]) then
    local oldest = redis.call('ZRANGE', KEYS[1], 0, 0, 'WITHSCORES')
    return {0, tonumber(oldest[2]) - now_ms}
end
redis.call('ZADD', KEYS[1], now_ms + tonumber(ARGV[2]), ARGV[3])
redis.call('PEXPIRE', KEYS[1], tonumber(ARGV[2]) * 2)
return {1, 0}
"""

_RENEW_SCRIPT = """
local now = redis.call('TIME')
local now_ms = (tonumber(now[1]) * 1000) + math.floor(tonumber(now[2]) / 1000)
local renewed = {}
for i = 2, #ARGV do
    local expires = tonumber(redis.call('ZSCORE', KEYS[1], ARGV[i]))
    if expires and expires > now_ms then
        redis.call('ZADD', KEYS[1], 'XX', now_ms + tonumber(ARGV[1]), ARGV[i])
        renewed[#renewed + 1] = ARGV[i]
    end
end
if #renewed > 0 then redis.call('PEXPIRE', KEYS[1], tonumber(ARGV[1]) * 2) end
return renewed
"""

_RELEASE_SCRIPT = """
local removed = redis.call('ZREM', KEYS[1], ARGV[1])
if removed == 1 then
    redis.call('LPUSH', KEYS[2], 'available')
    redis.call('LTRIM', KEYS[2], 0, tonumber(ARGV[2]) - 1)
    redis.call('PEXPIRE', KEYS[2], tonumber(ARGV[3]))
end
return removed
"""


def _tenant_key(prefix: str, tenant: str) -> str:
    digest = hashlib.sha256(tenant.encode("utf-8", "replace")).hexdigest()
    return f"my-agent:{prefix}:{digest}"


def _number(value: Any) -> float:
    if isinstance(value, bytes):
        value = value.decode("ascii", "replace")
    return float(value)


class RedisTenantRateLimiter:
    def __init__(self, client: RedisClient, rps: float, burst: float) -> None:
        self._client = client
        self._rps = float(rps)
        self._burst = float(burst)

    def allow(self, tenant: str, tokens: float = 1.0) -> bool:
        result = self._client.eval(
            _RATE_SCRIPT,
            1,
            _tenant_key("rate", tenant),
            self._burst,
            self._rps,
            float(tokens),
        )
        return bool(int(result[0]))

    def available(self, tenant: str) -> float:
        result = self._client.eval(
            _RATE_SCRIPT,
            1,
            _tenant_key("rate", tenant),
            self._burst,
            self._rps,
            0,
        )
        return _number(result[1])

    def retry_after(self, tenant: str, tokens: float = 1.0) -> float | None:
        if self._rps <= 0 or tokens > self._burst:
            return None
        return max(0.001, (tokens - self.available(tenant)) / self._rps)


class RedisBudget:
    def __init__(self, client: RedisClient, limit: float, window_seconds: float, *, prefix: str) -> None:
        self._client = client
        self._limit = float(limit)
        self._window_ms = max(1000, int(window_seconds * 1000))
        self._prefix = prefix

    @property
    def unlimited(self) -> bool:
        return self._limit <= 0

    def try_charge(self, tenant: str, amount: float) -> bool:
        result = self._client.eval(
            _BUDGET_CHARGE_SCRIPT,
            1,
            _tenant_key(self._prefix, tenant),
            self._limit,
            self._window_ms,
            float(amount),
        )
        return bool(int(result[0]))

    def settle(self, tenant: str, estimated: float, actual: float) -> None:
        if self.unlimited:
            return
        self._client.eval(
            _BUDGET_SETTLE_SCRIPT,
            1,
            _tenant_key(self._prefix, tenant),
            self._window_ms,
            float(actual) - float(estimated),
        )

    def remaining(self, tenant: str) -> float:
        result = self._client.eval(
            _BUDGET_READ_SCRIPT,
            1,
            _tenant_key(self._prefix, tenant),
            self._limit,
            self._window_ms,
        )
        remaining = _number(result)
        return float("inf") if remaining < 0 else remaining

    def spent(self, tenant: str) -> float:
        return _number(self._client.eval(
            _BUDGET_READ_SCRIPT, 1, _tenant_key(self._prefix, tenant),
            self._limit, self._window_ms, "spent",
        ))


class RedisTokenBudget(RedisBudget):
    def __init__(self, client: RedisClient, limit_tokens: int, window_seconds: float) -> None:
        super().__init__(client, limit_tokens, window_seconds, prefix="token-budget")

    def remaining(self, tenant: str) -> int:
        return int(super().remaining(tenant))

    def spent(self, tenant: str) -> int:
        return int(super().spent(tenant))


class RedisUsdBudget(RedisBudget):
    def __init__(self, client: RedisClient, limit_usd: float, window_seconds: float) -> None:
        super().__init__(client, limit_usd, window_seconds, prefix="usd-budget")


class LostAdmissionLease(RuntimeError):
    """当前并发许可已失效，禁止启动新效果。"""


class RedisSlotLease:
    def __init__(self, epoch: str, safe_until: float) -> None:
        self.epoch = epoch
        self._safe_until = safe_until
        self._lock = threading.Lock()

    @property
    def safe_until_monotonic(self) -> float:
        with self._lock:
            return self._safe_until

    def require_active(self) -> None:
        with self._lock:
            if time.monotonic() < self._safe_until:
                return
            self._safe_until = 0
        raise LostAdmissionLease("LLM_SLOT_LEASE_LOST: 并发许可已失效，禁止启动新效果；已发请求需核对回执")

    def renew(self, safe_until: float) -> bool:
        with self._lock:
            if time.monotonic() >= self._safe_until:
                self._safe_until = 0
                return False
            self._safe_until = safe_until
            return True

    def invalidate(self) -> None:
        with self._lock:
            self._safe_until = 0


class RedisConcurrencyLimiter:
    def __init__(
        self,
        client: RedisClient,
        max_in_flight: int,
        *,
        lease_seconds: float = 900,
    ) -> None:
        if max_in_flight < 1:
            raise ValueError("max_in_flight 必须 ≥ 1")
        self._client = client
        self._max = int(max_in_flight)
        self._lease_ms = max(3000, int(lease_seconds * 1000))
        self._key = "my-agent:llm-concurrency"
        self._lock = threading.Lock()
        self._active: dict[str, RedisSlotLease] = {}
        self._waiters: dict[threading.Event, None] = {}
        self._listener: threading.Thread | None = None
        self._renewer: threading.Thread | None = None
        self._idle = threading.Event()

    @contextmanager
    def slot(self, timeout: float | None = None, *, delivery: DeliveryContext | None = None) -> Iterator[RedisSlotLease]:
        token = uuid4().hex
        deadline = None if timeout is None else time.monotonic() + max(0.0, timeout)
        while True:
            if delivery is not None:
                delivery.require_active()
            started = time.monotonic()
            with _redis_io("slot_acquire"):
                acquired, expiry_delay = self._acquire(token)
            if acquired:
                break
            now = time.monotonic()
            if deadline is not None and now >= deadline:
                raise ConcurrencyTimeout(f"等不到 Redis 全局并发槽(上限 {self._max})")
            # 提示可能被已撤销等待者取走，低频补查仍以原原子脚本争取可用槽。
            recheck = min(started + expiry_delay + random.uniform(0.01, 0.25), now + random.uniform(4.0, 6.0))
            if deadline is not None:
                recheck = min(recheck, deadline)
            if delivery is not None:
                recheck = min(recheck, delivery.safe_until_monotonic)
            self._wait_for_release(max(0.0, recheck - now), delivery)
            if delivery is not None:
                delivery.require_active()
            if deadline is not None and time.monotonic() >= deadline:
                raise ConcurrencyTimeout(f"等不到 Redis 全局并发槽(上限 {self._max})")
        lease = RedisSlotLease(token, started + self._safe_lease_seconds)
        try:
            lease.require_active()
            if delivery is not None:
                delivery.require_active()
            with self._lock:
                self._idle.clear()
                self._active[token] = lease
                if self._renewer is None:
                    self._renewer = threading.Thread(target=self._renew_loop, daemon=True)
                    self._renewer.start()
            if deadline is not None and timeout > 0 and time.monotonic() >= deadline:
                raise ConcurrencyTimeout(f"等不到 Redis 全局并发槽(上限 {self._max})")
            yield lease
        finally:
            lease.invalidate()
            with self._lock:
                self._active.pop(token, None)
                if not self._active:
                    self._idle.set()
            try:
                self._client.eval(_RELEASE_SCRIPT, 2, self._key, self._wake_key, token, self._max, self._lease_ms)
            except Exception as exc:
                logger.warning("LLM_SLOT_RELEASE_UNCONFIRMED: %s，许可已在本地失效，Redis 到期回收", type(exc).__name__)

    @property
    def _safe_lease_seconds(self) -> float:
        # 从发起 Redis 调用前计时，扣掉服务端毫秒取整误差。
        return (self._lease_ms - 1) / 1000

    @property
    def _wake_key(self) -> str:
        return self._key + ":wake"

    def _acquire(self, token: str) -> tuple[bool, float]:
        acquired, expiry_ms = self._client.eval(_ACQUIRE_SCRIPT, 1, self._key, self._max, self._lease_ms, token)
        return bool(int(acquired)), int(expiry_ms) / 1000

    def _wait_for_release(self, timeout: float, delivery: DeliveryContext | None) -> None:
        wake = threading.Event()
        with delivery.wake_on_revocation(wake) if delivery is not None else nullcontext():
            with self._lock:
                self._waiters[wake] = None
                if self._listener is None:
                    self._listener = threading.Thread(target=self._listen_for_releases, daemon=True)
                    self._listener.start()
            try:
                wake.wait(timeout)
            finally:
                with self._lock:
                    self._waiters.pop(wake, None)

    def _listen_for_releases(self) -> None:
        """每个 Redis 客户端共用一个阻塞读取，每个释放提示只唤醒一个尝试。"""
        while True:
            with self._lock:
                if not self._waiters:
                    self._listener = None
                    return
            try:
                notification = self._client.blpop(self._wake_key, timeout=1)
            except Exception as exc:
                # 提示丢失时各调用仍按真实租约到期或自身截止复核。
                logger.warning("LLM_SLOT_WAKE_UNAVAILABLE (%s): 待领调用按原租约及截止复核", type(exc).__name__)
                time.sleep(random.uniform(1.0, 1.25))
                continue
            if notification is not None:
                with self._lock:
                    wake = next(iter(self._waiters), None)
                    if wake is not None:
                        del self._waiters[wake]
                if wake is not None:
                    wake.set()

    def _renew_loop(self) -> None:
        interval = self._lease_ms / 3000
        while True:
            self._idle.wait(interval)
            with self._lock:
                now = time.monotonic()
                self._active = {
                    epoch: lease for epoch, lease in self._active.items()
                    if lease.safe_until_monotonic > now
                }
                if not self._active:
                    self._renewer = None
                    return
                leases = tuple(self._active.values())
            self._renew_batch(leases)

    def _renew_batch(self, leases: tuple[RedisSlotLease, ...]) -> None:
        started = time.monotonic()
        active = [lease for lease in leases if lease.safe_until_monotonic > started]
        if not active:
            return
        try:
            result = self._client.eval(_RENEW_SCRIPT, 1, self._key, self._lease_ms, *(lease.epoch for lease in active))
        except Exception:
            # 无续租确认就维持原安全期限，过期由调用者的效果门立即拒绝。
            return
        renewed = {value.decode("ascii") if isinstance(value, bytes) else value for value in result}
        for lease in active:
            if lease.epoch in renewed:
                lease.renew(started + self._safe_lease_seconds)
            else:
                lease.invalidate()


def redis_client_from_url(url: str) -> RedisClient:
    try:
        import redis
    except ImportError as exc:  # pragma: no cover - 依赖缺失路径由 scale 镜像验
        raise RuntimeError("scale Redis 共享态需 redis 包：pip install 'my-agent[scale]'") from exc
    client = redis.Redis.from_url(url, socket_connect_timeout=3, socket_timeout=3)
    client.ping()
    return client


class RedisLLMAdmission(LLMAdmission):
    def __init__(self, client: RedisClient, config: RedisAdmissionConfig) -> None:
        super().__init__(
            RedisTenantRateLimiter(client, config.rps, config.burst),  # type: ignore[arg-type]
            RedisTokenBudget(client, config.token_limit, config.window_seconds),  # type: ignore[arg-type]
            RedisConcurrencyLimiter(client, config.max_in_flight, lease_seconds=config.lease_seconds),  # type: ignore[arg-type]
            usd_budget=RedisUsdBudget(client, config.usd_limit, config.window_seconds),  # type: ignore[arg-type]
        )
        self._client = client
        self._config = config
        self._window_ms = max(1000, int(config.window_seconds * 1000))

    @contextmanager
    def slot(self, timeout: float | None = None, *, delivery: DeliveryContext | None = None) -> Iterator[RedisSlotLease]:
        with self._conc.slot(timeout=timeout, delivery=delivery) as lease:
            yield lease

    @staticmethod
    def _keys(key: ReservationKey) -> tuple[str, str, str]:
        request_hash = hashlib.sha256(key.request_id.encode()).hexdigest()
        epoch_hash = hashlib.sha256(key.claim_epoch.encode()).hexdigest() if key.claim_epoch else ""
        return (
            _tenant_key("token-budget", key.tenant),
            _tenant_key("usd-budget", key.tenant),
            f"{_tenant_key('budget-reservation', key.tenant)}:{request_hash}:{key.attempt}:{epoch_hash}",
        )

    def precheck(self, tenant: str, estimated_tokens: int = 1, *, estimated_cost_usd: float = 0.0) -> AdmissionResult:
        return self.reserve(ReservationKey(tenant, uuid4().hex, 0), estimated_tokens, estimated_cost_usd)

    def reserve(self, key: ReservationKey, estimated_tokens: int, estimated_cost_usd: float) -> AdmissionResult:
        validate_usage(estimated_tokens, estimated_cost_usd)
        with _redis_io("reserve"):
            if not self._rate.allow(key.tenant):
                return AdmissionResult(False, "rate_limited", retry_after_seconds=self._rate.retry_after(key.tenant))
            result = self._client.eval(
                _RESERVE_SCRIPT, 3, *self._keys(key),
                self._window_ms, self._config.token_limit, self._config.usd_limit, estimated_tokens, estimated_cost_usd,
            )
        reason = result[0].decode("ascii") if isinstance(result[0], bytes) else result[0]
        delay = max(0.001, int(result[2]) / 1000) if len(result) == 3 and int(result[2]) >= 0 else None
        return AdmissionResult(reason == "ok", reason, int(_number(result[1])), delay)

    def reconcile_reservation(
        self, key: ReservationKey, actual_tokens: int, actual_usd: float | None,
    ) -> SettlementOutcome:
        validate_usage(actual_tokens, 0 if actual_usd is None else actual_usd)
        with _redis_io("settle"):
            return SettlementOutcome(int(self._client.eval(
                _SETTLE_RESERVATION_SCRIPT, 3, *self._keys(key), self._window_ms, actual_tokens,
                "" if actual_usd is None else actual_usd,
            )))

    def mark_reservation_unknown(self, key: ReservationKey) -> None:
        self._client.eval(_MARK_RESERVATION_UNKNOWN_SCRIPT, 1, self._keys(key)[2])


def build_redis_admission(
    client: RedisClient,
    config: RedisAdmissionConfig,
) -> LLMAdmission:
    return RedisLLMAdmission(client, config)


__all__ = [
    "RedisAdmissionConfig",
    "RedisConcurrencyLimiter",
    "RedisTenantRateLimiter",
    "RedisTokenBudget",
    "RedisUsdBudget",
    "build_redis_admission",
    "redis_client_from_url",
]
