"""Worker handler(Tier 5 接入点 = 企业规模化各层的咬合处):入站消息 → Tier 3 准入 + Tier 4 追踪 → 下游 agent。

这是 worker_entry 的 WORKER_HANDLER 默认实现,演示各 Tier 如何在"真正处理一条消息"时合到一起:
  1. Tier 4.2 追踪:从消息体取回 ingress 注入的 trace context,建子 span(全链路关联)。
  2. Tier 3 准入:precheck(每租户限流 + token 预算)——超限/超预算直接挡,不浪费 LLM 调用(成本闸)。
  3. Tier 3 并发:占全局并发槽再调 LLM(防打爆 provider RPM/TPM)。
  4. 调下游真实 agent(LLM 在此),返回真实 token 数 → settle 校正预算。

下游 agent 调用经 set_downstream 注入(真实接入主循环的挂载点);默认下游记录后返回 0,便于先把链路跑通。
配额从 env 读(LLM_TENANT_RPS / LLM_TENANT_TOKEN_BUDGET / LLM_MAX_INFLIGHT 等)。
"""

from __future__ import annotations

import importlib
import logging
import os
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING
from uuid import uuid4

from agent_py_agent.agent.asgi_entry import env_float, env_int
from agent_py_agent.agent.backends.gateway_helpers import provider_attempt_admission
from agent_py_agent.agent.llm_scale import (
    ConcurrencyLimiter,
    CostLedger,
    LLMAdmission,
    RedisAdmissionConfig,
    TenantRateLimiter,
    TokenBudget,
    UsdBudget,
    build_redis_admission,
    cost_usd,
    redis_client_from_url,
)
from agent_py_agent.agent.llm_scale.admission import (
    AdmissionResult,
    ExecutionAuthorityLost,
    ProviderUsage,
    ReservationKey,
    SettlementOutcome,
    admit_execution_provider,
    execution_authority,
    validate_usage,
)
from agent_py_agent.agent.llm_scale.concurrency import ConcurrencyTimeout
from agent_py_agent.agent.llm_scale.model_pricing import _pricing_table, cost_usd_breakdown
from agent_py_agent.agent.llm_scale.redis_admission import (
    LostAdmissionLease,
    RedisAdmissionUnavailable,
    RedisLLMAdmission,
    RedisSlotLease,
)
from agent_py_agent.agent.observability.tracing import (
    Span,
    TraceContext,
    child_context,
    extract,
    new_trace,
)
from agent_py_agent.agent.scale_runtime import ScaleRole, ScaleRuntimeConfig
from agent_py_agent.agent.storage_backend import StorageBackend
from agent_py_agent.agent.tenant_state import TenantRuntimeStateStore

if TYPE_CHECKING:
    from agent_py_agent.agent.queue_worker import DeliveryAck, DeliveryContext, DeliveryDefer

logger = logging.getLogger(__name__)

# 下游真实 agent 调用:Callable[[payload, trace_ctx], int] 返回真实消耗 token 数。None=未接入(默认)。
Downstream = Callable[[dict, TraceContext], int]
_DOWNSTREAM: Downstream | None = None
# 下游未上报时的默认估算 token 数；配额准入用这个估算值做预算判断。
_DEFAULT_EST_TOKENS = 2000
# 准入 slot 等待超时秒数；超时按拒绝处理，避免请求无限排队。
_SLOT_TIMEOUT_SECONDS = 30.0


@dataclass(frozen=True)
class RuntimeStateUpdate:
    status: str
    reason: str = ""
    actual_tokens: int = 0


class AdmissionDeferred(RuntimeError):
    """限流或预算等待导致 provider 未执行。"""


class UsageReceiptPending(RuntimeError):
    """已有持久用量证明，但原预留的结算确认仍待恢复。"""


def _build_admission() -> LLMAdmission:
    # 入口配额从 env 读,误配非法值用默认而非崩进程(审计 #24)
    rps = env_float("LLM_TENANT_RPS", 5)
    burst = env_float("LLM_TENANT_BURST", 10)
    budget = env_int("LLM_TENANT_TOKEN_BUDGET", 1_000_000)
    window = env_float("LLM_BUDGET_WINDOW_SEC", 3600)
    max_inflight = env_int("LLM_MAX_INFLIGHT", 32)
    usd_limit = env_float("LLM_TENANT_USD_BUDGET", 0)  # 0=不限额(审计 #19,默认不改行为;配上限才熔断)
    runtime = ScaleRuntimeConfig.from_env(ScaleRole.WORKER, __import__("os").environ)
    if runtime.is_scale:
        client = redis_client_from_url(runtime.redis_url)
        return build_redis_admission(
            client,
            RedisAdmissionConfig(
                rps=rps,
                burst=burst,
                token_limit=budget,
                window_seconds=window,
                max_in_flight=max_inflight,
                usd_limit=usd_limit,
                lease_seconds=env_float("LLM_SLOT_LEASE_SECONDS", 900),
            ),
        )
    return LLMAdmission(
        TenantRateLimiter(rps, burst),
        TokenBudget(budget, window),
        ConcurrencyLimiter(max_inflight),
        usd_budget=UsdBudget(usd_limit, window),
    )


_ADMISSION = _build_admission()
_COST_LEDGER = CostLedger()  # 按 run/tenant 累计真实 USD 花费(审计 #19,观测/计费)
# 被准入挡下的 (tenant, reason),供指标/测试观察。有界环(只留最近 N 条):限流热路径每拒一条 append
# 一条,用 list 会随拒绝事件无界增长(审计 #16);deque(maxlen) 自动丢最旧,内存恒定。
_REJECTED_MAX_COUNT = 1000
_REJECTED: deque[tuple[str, str]] = deque(maxlen=_REJECTED_MAX_COUNT)


def _build_runtime_state_store() -> TenantRuntimeStateStore | None:
    import os

    runtime = ScaleRuntimeConfig.from_env(ScaleRole.WORKER, os.environ)
    if not runtime.is_scale:
        return None
    backend = StorageBackend(runtime.database_url)
    return TenantRuntimeStateStore(backend)


_RUNTIME_STATE_STORE = _build_runtime_state_store()


def _load_configured_downstream() -> Downstream | None:
    runtime = ScaleRuntimeConfig.from_env(ScaleRole.WORKER, os.environ)
    if not runtime.is_scale:
        return None
    module_name, separator, func_name = runtime.worker_downstream.partition(":")
    if not separator or not module_name or not func_name:
        raise RuntimeError("WORKER_DOWNSTREAM 必须为 module:function")
    callback = getattr(importlib.import_module(module_name), func_name)
    if not callable(callback):
        raise RuntimeError("WORKER_DOWNSTREAM 目标不可调用")
    return callback


_DOWNSTREAM = _load_configured_downstream()


def set_downstream(fn: Downstream | None) -> None:
    """注入下游真实 agent 调用(接入主循环时调)。"""
    global _DOWNSTREAM
    _DOWNSTREAM = fn


def reset_for_test(admission: LLMAdmission | None = None) -> None:
    """测试钩子:换一套准入(自定义配额/注入时钟)并清观察缓冲 + 成本台账。"""
    global _ADMISSION, _COST_LEDGER
    if admission is not None:
        _ADMISSION = admission
    _REJECTED.clear()
    _COST_LEDGER = CostLedger()


def handle(payload: dict) -> None:
    """worker 处理一条入站消息:追踪关联 → 准入(限流+token+USD 预算)→ 并发槽 → 下游 → 结算。"""
    if os.environ.get("MY_AGENT_DEPLOYMENT_MODE", "").strip().lower() == "scale":
        raise RuntimeError("WORKER_DELIVERY_FENCE_REQUIRED: 未执行 provider，请从规模队列入口传递 claim")
    tenant = str(payload.get("tenant") or "default")
    ctx = extract(payload) or new_trace()
    est = int(payload.get("estimated_tokens") or _DEFAULT_EST_TOKENS)
    model = str(payload.get("model") or "")
    est_cost = cost_usd(model, est, 0) if model else 0.0  # 无 model 不计 USD(0=不参与 USD 闸)
    key = ReservationKey(tenant, uuid4().hex, 0)
    with _ADMISSION.slot(timeout=_SLOT_TIMEOUT_SECONDS):
        verdict = _ADMISSION.reserve(key, est, est_cost)
        if not verdict.admitted:
            _REJECTED.append((tenant, verdict.reason))
            _record_runtime_state(tenant, payload, ctx, RuntimeStateUpdate("rejected", verdict.reason))
            return
        try:
            _record_runtime_state(tenant, payload, ctx, RuntimeStateUpdate("running"))
        except Exception:
            _ADMISSION.settle_reservation(key, 0, 0)
            raise
        try:
            with Span("worker.handle", child_context(ctx)):
                actual = _invoke_downstream(payload, ctx, est)
        except Exception as exc:
            _mark_usage_unknown(key)
            _record_runtime_state(tenant, payload, ctx, RuntimeStateUpdate("failed", type(exc).__name__))
            raise
    _account_cost(payload, key, actual)
    _record_runtime_state(tenant, payload, ctx, RuntimeStateUpdate("completed", actual_tokens=actual))


def handle_fenced(payload: dict, delivery: DeliveryContext) -> DeliveryAck | DeliveryDefer:
    """规模队列通过结构化 claim 标识和续租期限授权下游启动效果。"""
    from agent_py_agent.agent.queue_worker import DeliveryAck, DeliveryDefer, LostDeliveryLease

    def defer(reason: str, seconds: float | None) -> DeliveryAck | DeliveryDefer:
        if seconds is None:
            return DeliveryAck.RETRY
        due = time.time_ns() // 1_000_000 + max(1, int(seconds * 1000) + 1)
        return DeliveryDefer(not_before_ms=due, reason_code=reason)

    delivery.require_active()
    callback = getattr(_DOWNSTREAM, "handle_fenced", None)
    if not callable(callback):
        raise RuntimeError("WORKER_DOWNSTREAM_FENCE_REQUIRED: 下游未执行，请配置支持 handle_fenced 的下游")
    tenant = payload.get("tenant")
    if not isinstance(tenant, str) or not tenant:
        raise ValueError("scale worker 消息缺 tenant，下游未执行，请检查入站租户绑定")
    ctx = extract(payload) or new_trace()
    est = int(payload.get("estimated_tokens") or _DEFAULT_EST_TOKENS)
    key = ReservationKey(tenant, str(delivery.message_id), delivery.attempt, delivery.claim_epoch)
    started = False
    deferred: AdmissionResult | None = None
    read_model: Callable[[], str] | None = None
    models: set[str] = set()
    admission_lock = threading.Lock()
    confirmed_usage = False

    def prepare_provider_receipt(usage: ProviderUsage | int | None) -> dict | None:
        with admission_lock:
            if not started or usage is None:
                return None
            return _fenced_usage_receipt(key, usage, models)

    def reconcile_provider(receipt: dict) -> None:
        nonlocal confirmed_usage
        try:
            origin, tokens, usd = _receipt_usage(key, receipt)
            outcome = _ADMISSION.reconcile_reservation(origin, tokens, usd)
        except (ValueError, RedisAdmissionUnavailable) as exc:
            raise UsageReceiptPending(str(exc)) from exc
        if outcome in (SettlementOutcome.MISSING, SettlementOutcome.CONFLICT):
            raise UsageReceiptPending(f"LLM_USAGE_RECEIPT_{outcome.name}: 原预留未获结算确认")
        if outcome is SettlementOutcome.APPLIED and usd is not None:
            _COST_LEDGER.record(usd, tenant=tenant, run_id=str(payload.get("run_id") or ""))
        if origin == key:
            confirmed_usage = True

    receipt_hooks = {}
    if getattr(callback, "provider_usage_receipts", False) is True:
        receipt_hooks = {
            "prepare_provider_receipt": prepare_provider_receipt,
            "reconcile_provider": reconcile_provider,
        }
    admission = _ADMISSION
    slot = admission.slot(timeout=_SLOT_TIMEOUT_SECONDS, delivery=delivery) if isinstance(
        admission, RedisLLMAdmission
    ) else admission.slot(timeout=_SLOT_TIMEOUT_SECONDS)
    try:
        with slot as lease:
            def require_active() -> None:
                delivery.require_active()
                if isinstance(lease, RedisSlotLease):
                    try:
                        lease.require_active()
                    except LostAdmissionLease as exc:
                        raise LostDeliveryLease(str(exc)) from exc

            def require_effect() -> None:
                try:
                    require_active()
                except LostDeliveryLease as exc:
                    raise ExecutionAuthorityLost(str(exc)) from exc

            def start_provider(*, model_name: Callable[[], str] | None = None) -> None:
                nonlocal read_model
                require_active()
                read_model = model_name if model_name is not None else lambda: str(payload.get("model") or "")

            def admit_provider(event: dict[str, object]) -> None:
                nonlocal started, deferred
                if read_model is None:
                    raise AdmissionDeferred("LLM_PROVIDER_START_MISSING: 未启动 provider，请核对 worker 下游启动合同")
                model = str(event.get("model") or read_model())
                with admission_lock:
                    require_effect()
                    models.add(model)
                    if started:
                        return
                    # 尚未确认模型时按保守单价预留，不能落入零金额。
                    estimated_cost = max(cost_usd(model, est, 0), cost_usd(model, 0, est))
                    try:
                        verdict = _ADMISSION.reserve(key, est, estimated_cost)
                    except RedisAdmissionUnavailable as exc:
                        deferred = AdmissionResult(False, "redis_admission_unavailable", retry_after_seconds=1.0)
                        try:
                            _ADMISSION.settle_reservation(key, 0, 0)
                        except RedisAdmissionUnavailable:
                            logger.warning("%s；当前模型发送未启动，原预留退款待核对", exc)
                        raise AdmissionDeferred(deferred.reason) from exc
                    if not verdict.admitted:
                        deferred = verdict
                        _REJECTED.append((tenant, verdict.reason))
                        raise AdmissionDeferred(verdict.reason)
                    try:
                        require_effect()
                    except ExecutionAuthorityLost:
                        _ADMISSION.settle_reservation(key, 0, 0)
                        raise
                    started = True

            try:
                require_active()
            except LostDeliveryLease:
                return DeliveryAck.RETRY
            with (execution_authority(require_effect, admit_provider),
                  provider_attempt_admission(admit_execution_provider), Span("worker.handle", child_context(ctx))):
                ack, actual = callback(
                    payload, ctx, delivery, require_active=require_active, start_provider=start_provider,
                    **receipt_hooks,
                )
    except ConcurrencyTimeout:
        return defer("concurrency_capacity", 1.0)
    except LostDeliveryLease:
        if started:
            _mark_usage_unknown(key)
            raise
        return DeliveryAck.RETRY
    except RedisAdmissionUnavailable as exc:
        logger.warning("%s；当前模型发送未启动，持久退避后可重试", exc)
        return defer("redis_admission_unavailable", 1.0)
    except UsageReceiptPending as exc:
        logger.warning("%s；保留持久用量回执，等待原预留对账，禁止重跑 provider", exc)
        return DeliveryAck.UNKNOWN
    except AdmissionDeferred:
        return DeliveryAck.RETRY if deferred is None else defer(deferred.reason, deferred.retry_after_seconds)
    except Exception:
        if started:
            _mark_usage_unknown(key)
        elif deferred is not None:
            return defer(deferred.reason, deferred.retry_after_seconds)
        raise
    if started and not confirmed_usage:
        try:
            _settle_fenced_usage(payload, key, actual, models)
        except RedisAdmissionUnavailable as exc:
            logger.warning("%s；模型已可能记账，核对当前请求尝试及持久出站记录", exc)
            return DeliveryAck.UNKNOWN
    elif deferred is not None:
        return defer(deferred.reason, deferred.retry_after_seconds)
    return ack


handle.handle_fenced = handle_fenced


def _record_runtime_state(
    tenant: str,
    payload: dict,
    ctx: TraceContext,
    update: RuntimeStateUpdate,
) -> None:
    """规模主链结构状态落 PG/RLS；不落消息正文、prompt 或凭据。失败即让队列重试，禁止旁路。"""
    if _RUNTIME_STATE_STORE is None:
        return
    run_id = str(payload.get("run_id") or ctx.trace_id)
    _RUNTIME_STATE_STORE.put(
        tenant,
        f"worker:{run_id}",
        {
            "run_id": run_id,
            "trace_id": ctx.trace_id,
            "status": update.status,
            "reason": update.reason,
            "actual_tokens": max(0, int(update.actual_tokens)),
        },
    )


def _account_cost(payload: dict, key: ReservationKey, actual_tokens: int) -> None:
    """双预算结算首次确认后，累加本进程观测台账。"""
    model = str(payload.get("model") or "")
    actual_cost = cost_usd(model, actual_tokens, 0) if model else 0.0
    if _ADMISSION.settle_reservation(key, actual_tokens, actual_cost) and model:
        _COST_LEDGER.record(actual_cost, tenant=key.tenant, run_id=str(payload.get("run_id") or ""))


def _mark_usage_unknown(key: ReservationKey) -> None:
    try:
        _ADMISSION.mark_reservation_unknown(key)
    except Exception as exc:
        logger.warning(
            "LLM_BUDGET_UNKNOWN_MARK_UNCONFIRMED: %s，provider 可能已执行，保留预扣，按请求尝试核对用量",
            type(exc).__name__,
        )


def _fenced_usage_receipt(key: ReservationKey, actual: ProviderUsage | int, models: set[str]) -> dict:
    actual_tokens = actual.tokens if isinstance(actual, ProviderUsage) else actual
    actual_cost = None
    if actual_tokens == 0:
        actual_cost = 0.0
    elif isinstance(actual, ProviderUsage) and len(models) == 1:
        model = next(iter(models))
        if model and any(model.startswith(name) for name in _pricing_table()):
            cost, partial = cost_usd_breakdown(
                model, input_tokens=actual.input_tokens, output_tokens=actual.output_tokens,
                cached_input_tokens=actual.cached_input_tokens, cache_creation_input_tokens=actual.cache_creation_input_tokens,
            )
            if not partial:
                actual_cost = cost
    validate_usage(actual_tokens, 0 if actual_cost is None else actual_cost)
    return {
        "schema": "scale_provider_usage.v1",
        "claim_epoch": key.claim_epoch,
        "attempt": key.attempt,
        "actual_tokens": actual_tokens,
        "actual_usd": actual_cost,
        "models": sorted(models),
        "provider_usage": asdict(actual) if isinstance(actual, ProviderUsage) else None,
    }


def _receipt_usage(key: ReservationKey, receipt: dict) -> tuple[ReservationKey, int, float | None]:
    problem = "LLM_USAGE_RECEIPT_INVALID"
    if not isinstance(receipt, dict) or receipt.get("schema") != "scale_provider_usage.v1":
        raise ValueError(f"{problem}: 需要持久用量回执 schema scale_provider_usage.v1")
    epoch, attempt = receipt.get("claim_epoch"), receipt.get("attempt")
    if (not isinstance(epoch, str) or not epoch or len(epoch) > 64
            or type(attempt) is not int or not 1 <= attempt <= key.attempt
            or (attempt == key.attempt and epoch != key.claim_epoch)):
        raise ValueError(f"{problem}: 回执领取代次与当前入站消息不匹配")
    tokens, usd = receipt.get("actual_tokens"), receipt.get("actual_usd")
    if "actual_usd" not in receipt or (usd is not None and type(usd) not in (int, float)):
        raise ValueError(f"{problem}: actual_usd 须是已知金额或显式 null")
    validate_usage(tokens, 0 if usd is None else usd)
    return ReservationKey(key.tenant, key.request_id, attempt, epoch), tokens, usd


def _settle_fenced_usage(payload: dict, key: ReservationKey, actual: ProviderUsage | int | None, models: set[str]) -> None:
    if actual is None:
        _mark_usage_unknown(key)
        return
    receipt = _fenced_usage_receipt(key, actual, models)
    usd = receipt["actual_usd"]
    if _ADMISSION.settle_reservation(key, receipt["actual_tokens"], usd) and usd is not None:
        _COST_LEDGER.record(usd, tenant=key.tenant, run_id=str(payload.get("run_id") or ""))


def _invoke_downstream(payload: dict, ctx: TraceContext, est: int) -> int:
    if _DOWNSTREAM is None:
        return est  # 未接入下游:按预估计(不偏移预算)
    result = _DOWNSTREAM(payload, ctx)
    return result if isinstance(result, int) and result >= 0 else est
