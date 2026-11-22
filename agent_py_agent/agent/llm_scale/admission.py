"""LLM 调用准入控制(Tier 3 合一闸):每次 LLM 调用前过三关——租户限流 + token 预算 + 全局并发。

用法::

    adm = LLMAdmission(rate_limiter, budget, concurrency)
    verdict = adm.precheck(tenant, estimated_tokens=2000)   # 限流 + 预算预扣
    if not verdict.admitted:
        return reject(verdict.reason)        # rate_limited / budget_exceeded
    with adm.slot(timeout=5):                # 占并发槽(满则等;超时抛 ConcurrencyTimeout)
        actual = call_llm(...)
    adm.settle(tenant, estimated_tokens, actual)   # 真实 token 校正预算

顺序:先限流(扣令牌,廉价、会回补)后预算(预扣 token,真实成本)——限流挡掉的请求不白扣预算。
预算挡掉时已扣的那一个令牌可忽略(会回补)。并发槽在真正调用时占,不在 precheck 里(precheck 不该阻塞)。
"""

from __future__ import annotations

import math
import threading
from collections import OrderedDict
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from enum import IntEnum

from agent_py_agent.agent.llm_scale.concurrency import ConcurrencyLimiter
from agent_py_agent.agent.llm_scale.rate_limiter import TenantRateLimiter, _now_ms
from agent_py_agent.agent.llm_scale.token_budget import TokenBudget
from agent_py_agent.agent.llm_scale.usd_budget import UsdBudget

_EXECUTION_AUTHORITY: ContextVar[Callable[[], None] | None] = ContextVar("scale_execution_authority", default=None)
_PROVIDER_ADMISSION: ContextVar[Callable[[dict[str, object]], None] | None] = ContextVar(
    "scale_provider_admission", default=None,
)


class ExecutionAuthorityLost(RuntimeError):
    """当前任务的物理执行权限已失效。"""


@contextmanager
def execution_authority(
    require_active: Callable[[], None],
    admit_provider: Callable[[dict[str, object]], None] | None = None,
) -> Iterator[None]:
    token = _EXECUTION_AUTHORITY.set(require_active)
    provider = _PROVIDER_ADMISSION.set(admit_provider)
    try:
        yield
    finally:
        _PROVIDER_ADMISSION.reset(provider)
        _EXECUTION_AUTHORITY.reset(token)


def require_execution_authority() -> None:
    """物理发送或工具执行前复核当前规模任务的执行期限。"""
    check = _EXECUTION_AUTHORITY.get()
    if check is not None:
        check()


def admit_execution_provider(event: dict[str, object]) -> None:
    require_execution_authority()
    admit = _PROVIDER_ADMISSION.get()
    if admit is not None and event.get("billable") is not False:
        admit(event)


@dataclass(frozen=True)
class AdmissionResult:
    """准入裁决:admitted=放行;否则 reason 说明被哪关挡(rate_limited/budget_exceeded)。"""

    admitted: bool
    reason: str
    remaining_budget: int = 0
    retry_after_seconds: float | None = None


@dataclass(frozen=True)
class ReservationKey:
    tenant: str
    request_id: str
    attempt: int
    claim_epoch: str = ""


@dataclass(frozen=True)
class ProviderUsage:
    tokens: int
    input_tokens: int
    output_tokens: int
    cached_input_tokens: int = 0
    cache_creation_input_tokens: int = 0


class SettlementOutcome(IntEnum):
    MISSING = 0
    APPLIED = 1
    ALREADY_CONFIRMED = 2
    CONFLICT = 3


@dataclass
class _Reservation:
    token_window: int | None
    usd_window: int | None
    estimated_tokens: int
    estimated_cost_usd: float
    expires: int
    state: str = "started"
    actual_tokens: int | None = None
    actual_cost_usd: float | None = None


def validate_usage(tokens: int, usd: float) -> None:
    if isinstance(tokens, bool) or not isinstance(tokens, int) or tokens < 0 or not math.isfinite(usd) or usd < 0:
        raise ValueError("LLM_BUDGET_USAGE_INVALID: token 数须为非负整数且 USD 须为有限非负金额，未写入预算")


class LLMAdmission:
    """三关合一准入:限流 + 预算(precheck)+ 并发(slot)。稳定性 + 成本双闸。"""

    def __init__(
        self,
        rate_limiter: TenantRateLimiter,
        budget: TokenBudget,
        concurrency: ConcurrencyLimiter,
        *,
        usd_budget: UsdBudget | None = None,
    ) -> None:
        self._rate = rate_limiter
        self._budget = budget
        self._conc = concurrency
        self._usd_budget = usd_budget  # 可选 USD 预算闸(审计 #19);None 或未配上限=不改现有行为
        self._lock = threading.Lock()
        self._reservations: OrderedDict[ReservationKey, _Reservation] = OrderedDict()

    def _local_charge(
        self, tenant: str, tokens: int, usd: float, *, pin: bool = False,
    ) -> tuple[str, int | None, int | None]:
        usd_budget = self._usd_budget
        with self._budget._lock, usd_budget._lock if usd_budget is not None else nullcontext():
            reason, token_window = self._budget._reserve(tenant, tokens)
            usd_window = None
            if reason == "ok" and usd_budget is not None:
                reason, usd_window = usd_budget._reserve(tenant, usd)
                if reason != "ok":
                    self._budget._adjust(tenant, token_window, -tokens)
                    if reason == "budget_exceeded":
                        reason = "usd_budget_exceeded"
            if reason == "ok" and pin:
                self._budget._pin(tenant, token_window)
                if usd_budget is not None:
                    usd_budget._pin(tenant, usd_window)
            return reason, token_window, usd_window

    def precheck(self, tenant: str, estimated_tokens: int = 1, *, estimated_cost_usd: float = 0.0) -> AdmissionResult:
        """限流 + token 预算预扣 + 可选 USD 预算预扣。任一关不过返回 admitted=False 与原因(不占并发槽)。"""
        validate_usage(estimated_tokens, estimated_cost_usd)
        reason = self._rate.check(tenant)
        if reason == "ok":
            reason, _, _ = self._local_charge(tenant, estimated_tokens, estimated_cost_usd)
        return AdmissionResult(reason == "ok", reason, self._budget.remaining(tenant))

    def reserve(self, key: ReservationKey, estimated_tokens: int, estimated_cost_usd: float) -> AdmissionResult:
        """已有容量且即将启动 provider 时，按请求尝试同时预扣两种预算。"""
        validate_usage(estimated_tokens, estimated_cost_usd)
        with self._lock:
            now = _now_ms()
            for _ in range(16):
                if not self._reservations or next(iter(self._reservations.values())).expires > now:
                    break
                expired_key, expired = self._reservations.popitem(last=False)
                if expired.state != "settled":
                    self._unpin_reservation(expired_key, expired)
            existing = self._reservations.get(key)
            if existing is not None:
                return AdmissionResult(False, "reservation_exists")
            if len(self._reservations) >= 100_000:
                earliest = next(iter(self._reservations.values())).expires
                return AdmissionResult(False, "budget_reservation_capacity", retry_after_seconds=max(0.001, (earliest - now) / 1000))
            reason = self._rate.check(key.tenant)
            if reason != "ok":
                delay = 1.0 if reason == "rate_tenant_capacity" else self._rate.retry_after(key.tenant)
                return AdmissionResult(False, reason, retry_after_seconds=delay)
            reason, token_window, usd_window = self._local_charge(
                key.tenant, estimated_tokens, estimated_cost_usd, pin=True,
            )
            if reason != "ok":
                if reason == "budget_exceeded":
                    delay = self._budget.retry_after(key.tenant, estimated_tokens)
                elif reason == "usd_budget_exceeded" and self._usd_budget is not None:
                    delay = self._usd_budget.retry_after(key.tenant, estimated_cost_usd)
                else:
                    delay = 1.0
                return AdmissionResult(False, reason, retry_after_seconds=delay)
            usd_window_ms = self._usd_budget._window_ms if self._usd_budget is not None else 0
            expires = now + max(3_600_000, 2 * max(self._budget._window_ms, usd_window_ms))
            self._reservations[key] = _Reservation(token_window, usd_window, estimated_tokens, estimated_cost_usd, expires)
            return AdmissionResult(True, "ok", self._budget.remaining(key.tenant))

    def settle_reservation(self, key: ReservationKey, actual_tokens: int, actual_usd: float | None) -> bool:
        """凭已知实际用量结算一次；证实未发时实际用量为零，未知保留预扣。"""
        return self.reconcile_reservation(key, actual_tokens, actual_usd) is SettlementOutcome.APPLIED

    def reconcile_reservation(
        self, key: ReservationKey, actual_tokens: int, actual_usd: float | None,
    ) -> SettlementOutcome:
        """回执重放区分已确认、缺记录和冲突，缺记录时不创建新扣款。"""
        validate_usage(actual_tokens, 0 if actual_usd is None else actual_usd)
        with self._lock:
            row = self._reservations.get(key)
            if row is None or row.expires <= _now_ms():
                return SettlementOutcome.MISSING
            if ((row.actual_tokens is not None and row.actual_tokens != actual_tokens)
                    or (row.actual_cost_usd is not None and actual_usd is not None and row.actual_cost_usd != actual_usd)):
                return SettlementOutcome.CONFLICT
            if row.state == "settled" or (row.actual_tokens is not None and actual_usd is None):
                return SettlementOutcome.ALREADY_CONFIRMED
            usd_budget = self._usd_budget
            with self._budget._lock, usd_budget._lock if usd_budget is not None else nullcontext():
                if row.actual_tokens is None:
                    self._budget._adjust(key.tenant, row.token_window, actual_tokens - row.estimated_tokens)
                    row.actual_tokens = actual_tokens
                if usd_budget is not None and actual_usd is not None:
                    usd_budget._adjust(key.tenant, row.usd_window, actual_usd - row.estimated_cost_usd)
                row.actual_cost_usd = actual_usd
                if actual_usd is not None or row.usd_window is None:
                    row.state = "settled"
                    self._unpin_reservation(key, row)
                else:
                    row.state = "unknown"
            return SettlementOutcome.APPLIED

    def mark_reservation_unknown(self, key: ReservationKey) -> None:
        with self._lock:
            row = self._reservations.get(key)
            if row is not None and row.state == "started" and row.expires > _now_ms():
                row.state = "unknown"

    def _unpin_reservation(self, key: ReservationKey, row: _Reservation) -> None:
        self._budget._unpin(key.tenant, row.token_window)
        if self._usd_budget is not None:
            self._usd_budget._unpin(key.tenant, row.usd_window)

    @contextmanager
    def slot(self, timeout: float | None = None) -> Iterator[object]:
        """占一个全局并发槽(防打爆 provider)。透传 ConcurrencyLimiter.slot。"""
        with self._conc.slot(timeout=timeout) as lease:
            yield lease

    def settle(self, tenant: str, estimated: int, actual: int) -> None:
        """调用后用真实 token 校正预算预扣(估算与实际有出入时纠偏)。"""
        self._budget.settle(tenant, estimated, actual)

    def settle_usd(self, tenant: str, estimated_usd: float, actual_usd: float) -> None:
        """调用后用真实 USD 成本校正 USD 预算预扣(审计 #19)。未配 USD 预算则无操作。"""
        if self._usd_budget is not None:
            self._usd_budget.settle(tenant, estimated_usd, actual_usd)
