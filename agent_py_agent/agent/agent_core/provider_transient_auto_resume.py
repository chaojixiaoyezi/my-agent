# LLM: 模型采样退避只放行 typed 瞬时错或无类型异常的分类结果；配置/请求拒绝不能被文本放大恢复范围。
# 模块用途: 在可恢复网络故障中等待并重试当前模型调用，保留中断和既有次数预算，不重放工具副作用。
from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import TypeVar

from ..backends import (
    ProviderResponseError,
    ProviderStreamIncompleteError,
    ProviderTimeoutError,
    is_provider_recoverable_error,
    is_provider_stream_timeout_error,
    is_provider_transient_error,
)
from ..backends.errors import ProviderConfigurationError, provider_error_http_status
from ..backends.gateway_helpers import retry_after_seconds_from_headers
from ..backends.provider_backoff import (
    PROVIDER_TRANSIENT_RETRY_TIME_BUDGET_EXCEEDED,
    ProviderRetryBlocked,
    ProviderRetryBudgetExpired,
    check_provider_retry_start,
    current_provider_retry_scope,
    provider_attempt_scope,
    provider_gateway_retry_active,
    reserve_known_provider_route,
)
from ..backends.retry_diagnostics import retry_facts, trace_attempt
from ..concurrency.interrupt import is_interrupted, wait_interruptibly
from ..concurrency.retry import apply_retry_jitter
from ..contracts.diagnostics import redact_diagnostic_text
from ..settings.runtime_guard_config import RuntimeGuardPolicy, runtime_guard_data

_T = TypeVar("_T")
_logger = logging.getLogger(__name__)

DEFAULT_PROVIDER_TRANSIENT_RETRY_DELAYS_SECONDS = RuntimeGuardPolicy().provider_transient_auto_resume_delays_seconds
# 一整个模型调用的自动重试总时长上限；0 表示不限（只受上面的次数阶梯约束）。
DEFAULT_PROVIDER_TRANSIENT_TOTAL_BUDGET_SECONDS = float(RuntimeGuardPolicy().provider_transient_auto_resume_total_budget_seconds)

@dataclass(frozen=True)
class _RetryNotice:
    attempt: int
    total: int
    delay: float
    error: BaseException
    # 到总时长上限的收口提示：不再有下一次等待，文案与普通重试进度不同。
    final: bool = False
    route: tuple[str, str] = ("-", "-")
    key_hash: int | None = None


# LLM: 两个重试回调收成一个不可变载体，保持主入口参数不增长（code-size 参数守卫）：
#   retry_guard 决定"还允不允许重试"（如插话未确认投递），should_retry_result 决定
#   "这次正常返回的结果值不值得原样重发"（如模型流未完整结束）。新增回调时只扩展本载体，
#   不要往 run_with_provider_transient_auto_resume 上加参数。
# 类用途: 保存 run_with_provider_transient_auto_resume 的重试门与响应级重试判定。
@dataclass(frozen=True)
class ProviderTransientRetryCallbacks:
    retry_guard: Callable[[], bool] | None = None
    should_retry_result: Callable[[object], bool] | None = None
    accept_result: Callable[[object], bool] | None = None
    # 摘要可收窄到结构化错误、复用外层准入期限；不把业务回合的成功确认权交给辅助调用。
    retryable_error: Callable[[Exception], bool] | None = None
    on_wait: Callable[[], None] | None = None
    deadline: float | None = None


# LLM: 策略已严格验证且冻结，空阶梯关闭重试；此消费点不维护默认副本或修补坏配置。
# 函数用途: 读取服务商暂态故障的部署退避序列。
def provider_transient_retry_delays(policy: RuntimeGuardPolicy | None = None) -> tuple[float, ...]:
    return tuple(value for value in runtime_guard_data(policy=policy)["provider_transient_auto_resume_delays_seconds"] if value > 0)


# LLM: 只读已严格校验的部署总时长上限；坏值在唯一 loader 拒绝，默认1800只归 typed 定义，显式0表示不限。
#   计时只看结构化事实（时刻与尝试次数），不读任何报错文字。
# 函数用途: 返回本次逻辑模型调用的自动重试总时长上限（秒），0 表示不限。
def provider_transient_total_budget_seconds(policy: RuntimeGuardPolicy | None = None) -> float:
    return float(runtime_guard_data(policy=policy)["provider_transient_auto_resume_total_budget_seconds"])


# LLM: 共用瞬断恢复器：异常路径按结构化分类放行退避重试；响应级路径（callbacks.should_retry_result）
#   只对调用方声明的"零副作用可原样重发结果"生效（如模型流未完整结束）。两条路径共用同一
#   延迟阶梯、总预算、重试通知与中断检查点；异常耗尽时原样上抛，响应级耗尽时返回结果本身
#   （保持上层既有失败语义，不把响应级失败改写成异常）。中断绝不重试；retry_guard 拒绝时
#   不进入等待。改动时同步核对 model_turn 的响应级判定与既有退避/预算测试。
# 函数用途: 在可恢复的模型故障中按配置阶梯退避并重试当前调用，不重放任何工具副作用。
def run_with_provider_transient_auto_resume(
    operation: Callable[[], _T],
    *,
    on_chunk: Callable[[str], object] | None = None,
    policy: RuntimeGuardPolicy | None = None,
    callbacks: ProviderTransientRetryCallbacks | None = None,
) -> _T:
    from ..common.continuation import finish_immediate_steps

    return finish_immediate_steps(run_with_provider_transient_auto_resume_steps(
        operation, on_chunk=on_chunk, policy=policy, callbacks=callbacks, park=False,
    ))


# 响应不可解码或服务端声明超时的单轮有界补充重试次数上限（受阶梯与总预算双重封顶）。
_BOUNDED_EXTRA_RETRY_COUNT = 2


def _apply_configured_jitter(delay: float, jitter_ratio: float) -> float:
    base = max(0.0, float(delay))
    ratio = max(0.0, float(jitter_ratio))
    if base <= 0.0 or ratio <= 0.0:
        return base
    if abs(ratio - 0.5) < 1e-12:
        return apply_retry_jitter(base)
    try:
        return apply_retry_jitter(base, jitter_ratio=ratio)
    except TypeError:
        return apply_retry_jitter(base)


def _error_retry_after_seconds(error: BaseException | None, shared: float, cap: float) -> float:
    candidate = max(0.0, float(shared or 0.0))
    if error is not None:
        direct = getattr(error, "provider_retry_after_seconds", None)
        if type(direct) in (int, float) and direct > 0:
            candidate = max(candidate, float(direct))
        details = getattr(error, "details", None)
        if isinstance(details, dict):
            raw_val = details.get("retry_after_seconds")
            if type(raw_val) in (int, float) and raw_val > 0:
                candidate = max(candidate, float(raw_val))
            diag = details.get("rejection_diagnostic")
            if isinstance(diag, dict):
                parsed = retry_after_seconds_from_headers(diag.get("headers"))
                if parsed is not None and parsed > 0:
                    candidate = max(candidate, float(parsed))
    if candidate <= 0.0:
        return 0.0
    if cap <= 0.0:
        return 0.0
    return min(candidate, cap)


def _bounded_extra_retry_reason(exc: BaseException, extra_counts: dict[str, int], *, has_delays: bool) -> str:
    if not has_delays:
        return ""
    if isinstance(exc, ProviderTimeoutError) and exc.stage == "provider_declared":
        if extra_counts.get("provider_declared", 0) < _BOUNDED_EXTRA_RETRY_COUNT:
            return "provider_declared"
        return ""
    if isinstance(exc, ProviderResponseError) and getattr(exc, "error_code", "") == "MODEL_RESPONSE_NOT_DECODABLE":
        if extra_counts.get("not_decodable", 0) < _BOUNDED_EXTRA_RETRY_COUNT:
            return "not_decodable"
        return ""
    return ""


def _record_final_failure_context(
    scope: object,
    final: Exception,
    *,
    started: float,
    logical_attempts: int,
) -> None:
    if (
        getattr(scope, "replay_allowed", True)
        and hasattr(scope, "note_failure")
        and not getattr(scope, "last_error_type", "")
    ):
        scope.note_failure(error=final)
    ctx = scope.failure_context() if hasattr(scope, "failure_context") else {}
    elapsed = max(float(ctx.get("elapsed_seconds") or 0.0), round(max(0.0, time.monotonic() - started), 1))
    attempts = max(int(ctx.get("attempts") or 0), logical_attempts)
    for key, value in (
        ("last_http_status", ctx.get("last_http_status")),
        ("last_error_type", ctx.get("last_error_type") or type(final).__name__),
        ("last_error_stage", ctx.get("last_error_stage") or getattr(final, "stage", "")),
        ("last_host", ctx.get("last_host")),
        ("last_errno_name", ctx.get("last_errno_name")),
        ("elapsed_seconds", elapsed),
        ("attempts", attempts),
    ):
        if value not in (None, "", 0, 0.0) and getattr(final, key, None) in (None, "", 0, 0.0):
            setattr(final, key, value)


def _retry_cause_params(error: BaseException | None) -> dict[str, object]:
    if error is None:
        return {}
    params: dict[str, object] = {}
    http_status = provider_error_http_status(error)
    if http_status is not None:
        params["http_status"] = http_status
    details = getattr(error, "details", None)
    if isinstance(details, dict):
        stage = details.get("stage")
        if isinstance(stage, str) and stage.strip():
            params["timeout_stage"] = stage.strip()
        errno_name = details.get("socket_errno_name") or details.get("errno_name")
        if isinstance(errno_name, str) and errno_name.strip():
            params["errno_name"] = errno_name.strip()[:40]
        close_detail = details.get("close_detail")
        if isinstance(close_detail, str) and close_detail.strip():
            redacted = redact_diagnostic_text(close_detail).strip()[:120]
            if redacted:
                params["cause"] = redacted
    if "http_status" not in params:
        last_status = getattr(error, "last_http_status", None)
        if type(last_status) is int and 100 <= last_status <= 599:
            params["http_status"] = last_status
    return params


def run_with_provider_transient_auto_resume_steps(
    operation: Callable[[], _T],
    *,
    on_chunk: Callable[[str], object] | None = None,
    policy: RuntimeGuardPolicy | None = None,
    callbacks: ProviderTransientRetryCallbacks | None = None,
    park: bool = True,
):
    resolved = callbacks or ProviderTransientRetryCallbacks()
    delays = provider_transient_retry_delays(policy)
    budget = provider_transient_total_budget_seconds(policy)
    scope = current_provider_retry_scope(
        unvalidated_call=resolved.accept_result is None, admission_deadline=resolved.deadline,
    )
    identity = scope.begin_call()
    started = time.monotonic()
    index = 0
    logical_attempts = 0
    extra_counts: dict[str, int] = {}
    last_failure: Exception | None = None
    incomplete_result: tuple[_T] | None = None
    use_local_budget = not provider_gateway_retry_active()
    wait_started: float | None = None
    in_slot_max = scope.effective_in_slot_backoff_max_seconds()
    jitter_ratio = scope.effective_jitter_ratio()
    retry_after_cap = scope.effective_retry_after_max_seconds()
    blocked_key = ""
    trace = None
    while True:
        _raise_if_interrupted()
        check_provider_retry_start(scope)
        if resolved.deadline is not None and time.monotonic() >= resolved.deadline:
            expired_error = scope.budget_expired_error()
            scope.annotate(expired_error)
            expired_error.provider_retry_eligible = False
            raise expired_error
        error = None
        result = None
        logical_attempts += 1
        with provider_attempt_scope(scope) as physical, trace_attempt(trace) as trace:
            try:
                if blocked_key:
                    reserve_known_provider_route(physical, blocked_key)
                result = (yield from operation()) if park else operation()
            except (InterruptedError, ProviderRetryBudgetExpired):
                raise
            except Exception as exc:
                if is_provider_recoverable_error(exc):
                    exc._retry_route = trace.route
                    exc._retry_key_hash = trace.key_hash
                if resolved.retryable_error is not None and getattr(exc, "provider_retry_eligible", True) is False:
                    raise
                extra_reason = ""
                try:
                    if resolved.retryable_error is None:
                        _raise_unless_provider_transient(exc)
                    elif not resolved.retryable_error(exc):
                        raise
                except Exception:
                    extra_reason = _bounded_extra_retry_reason(exc, extra_counts, has_delays=bool(delays))
                    if not extra_reason:
                        raise
                if extra_reason:
                    extra_counts[extra_reason] = extra_counts.get(extra_reason, 0) + 1
                error = exc
                shared = exc.wait if isinstance(exc, ProviderRetryBlocked) else physical.finish("failed", error=exc)
            else:
                if not (callable(resolved.should_retry_result) and resolved.should_retry_result(result)):
                    accepted = resolved.accept_result is None or resolved.accept_result(result)
                    physical.finish("success" if accepted else "abandoned")
                    if accepted:
                        scope.note_success(*identity)
                        physical.complete_logical_call()
                    return result
                shared = physical.finish("failed")

        blocked_key = physical.endpoint_key
        last_failure = error
        incomplete_result = (result,) if error is None else None
        notice_error = error or ProviderStreamIncompleteError("model stream ended before completion")
        step_wait = _apply_configured_jitter(delays[index], jitter_ratio) if index < len(delays) else 0.0
        # 摘要不能比服务商指定的时间更早重发，也不放宽部署上限。
        if resolved.retryable_error is not None and error is not None:
            header = retry_after_seconds_from_headers(getattr(error, "headers", None))
            retry_after = _error_retry_after_seconds(error, max(header or 0.0, shared), float("inf"))
            if retry_after > retry_after_cap:
                scope.annotate(error)
                error.provider_retry_eligible = False
                raise error
            bounded_after = retry_after
        else:
            bounded_after = _error_retry_after_seconds(error, shared, retry_after_cap)
        wait = max(step_wait, bounded_after)
        notice = _RetryNotice(max(1, index + 1), max(1, len(delays)) if delays else 1, wait, notice_error,
                              route=trace.route, key_hash=trace.key_hash)
        if callable(resolved.retry_guard) and not resolved.retry_guard():
            scope.replay_allowed = False
            if error is not None:
                final = last_failure or error
                _record_final_failure_context(scope, final, started=started, logical_attempts=logical_attempts)
                scope.annotate(final)
                final.provider_retry_eligible = False
                raise final
            return result
        if not getattr(physical, "failure_recorded", False) and error is not None:
            scope.note_failure(error=error)
        if error is not None:
            from ..backends.provider_availability import defer_to_probe

            if defer_to_probe(error):
                scope.annotate(error)
                raise error
        remaining = scope.remaining()
        if resolved.deadline is not None:
            outer = resolved.deadline - time.monotonic()
            remaining = outer if remaining is None else min(outer, remaining)
        # 显式 Gateway 期限从真实失败起算；没有该作用域的原调用仍保留原总预算口径。
        local_expired = use_local_budget and budget > 0 and time.monotonic() - started + wait >= budget
        expired = local_expired or (remaining is not None and wait >= remaining)
        if expired:
            _emit_retry_notice(on_chunk, _RetryNotice(notice.attempt, len(delays), wait, notice_error, final=True))
            _log_retry_decision(notice, budget_exhausted=True, reason="time_budget")
            if incomplete_result is not None:
                return incomplete_result[0]
            final = last_failure or error
            if final is not None:
                _record_final_failure_context(scope, final, started=started, logical_attempts=logical_attempts)
                scope.annotate(final)
                _mark_budget_exceeded(final, scope.budget_seconds or budget)
                if resolved.retryable_error is not None:
                    final.provider_retry_eligible = False
                raise final
            return result
        now = time.monotonic()
        if wait_started is None:
            wait_started = now
        slot_wait = now - wait_started if wait_started is not None else 0.0
        if error is not None and scope.slot_release and in_slot_max > 0.0 and (
            slot_wait + wait > in_slot_max
        ):
            _log_retry_decision(notice, budget_exhausted=True, reason="in_slot_wait")
            final = last_failure or error
            _record_final_failure_context(scope, final, started=started, logical_attempts=logical_attempts)
            scope.annotate(final, wait=wait)
            raise final
        if index >= len(delays):
            _log_retry_decision(notice, budget_exhausted=True, reason="attempts_exhausted")
            if error is not None:
                final = last_failure or error
                _record_final_failure_context(scope, final, started=started, logical_attempts=logical_attempts)
                scope.annotate(final, wait=bounded_after if resolved.retryable_error is not None else 0.0)
                raise final
            return result
        index += 1
        if resolved.on_wait is not None:
            resolved.on_wait()
        _log_retry_decision(notice, budget_exhausted=False, reason="retry")
        _wait_before_retry(on_chunk, _RetryNotice(notice.attempt, len(delays), wait, notice_error))


# 函数用途: 日志行与结构化记录共用白名单；不向 UI、请求或错误正文添加诊断字段。
def _log_retry_decision(notice: _RetryNotice, *, budget_exhausted: bool, reason: str) -> None:
    facts = retry_facts(notice.route, notice.error, notice.attempt, notice.delay, key_hash=notice.key_hash)
    _logger.warning(
        "PROVIDER_TRANSIENT_AUTO_RESUME attempt=%d total=%d wait_s=%.1f error_type=%s stage=%s "
        "budget_exhausted=%s reason=%s provider=%s model=%s http_status=%s error_code=%s",
        notice.attempt, notice.total, facts["wait_s"], facts["error_type"], facts["stage"],
        "true" if budget_exhausted else "false", reason, facts["provider"], facts["model"],
        facts["http_status"] or "-", facts["error_code"],
        extra={"provider_retry": facts},
    )


# LLM: 到总时长上限不换异常类型：给触发本次判断的异常就地补两个结构化事实
#   （error_code / retry_budget_seconds），随后由调用方裸 raise 原样重新抛出。后台 claim 结算、
#   子代理失败类型、Goal 的 usage_limited 判定都按异常类型分路，保持类型才能让「到上限」与
#   「跑满阶梯」对上层完全同口径；若进入前已带有具体分类码，到达总时长上限时仍统一收口为
#   PROVIDER_TRANSIENT_RETRY_TIME_BUDGET_EXCEEDED，并由 retry_scope 保留末次原始原因与状态码。
# 函数用途: 给触发上限的异常补上结构化事实（就地修改，不新建异常、不改消息）。
def _mark_budget_exceeded(exc: Exception, budget: float) -> None:
    exc.error_code = PROVIDER_TRANSIENT_RETRY_TIME_BUDGET_EXCEEDED
    exc.retry_budget_seconds = budget


# LLM: 重试/退避循环必须检查任务中断(2026-08-14 真机, gateway 后台接管轮挂起):
#   watchdog interrupt_by_name 只会标记已登记的线程, 而 guard worker 由
#   _interrupt_generation_worker 显式 set_interrupt——本循环每轮开跑前/退避后
#   都检查 is_interrupted(), 让中断标记被消费而不是在断流→退避→重连里空转。
def _raise_if_interrupted() -> None:
    if is_interrupted():
        raise InterruptedError("provider 重试循环已收到任务中断, 停止重试")


# LLM: typed 配置/请求拒绝先上抛；typed transient 之外,经分类器
#   (contracts/provider_error_classifier,长期助手 蓝本)判为 rate_limit/
#   overloaded/server_error/timeout 的裸异常同样进入重试;auth/billing/format/
#   context_overflow/unknown 照旧上抛(context_overflow 由上层 ptl_retry 链
#   接手压缩,unknown 保守快速浮出)。模型全程无感。
# 函数用途: 这个错值不值得原地重试?值得就放行去等待,不值得立刻抛给上层。
def _raise_unless_provider_transient(exc: Exception) -> None:
    if isinstance(exc, ProviderConfigurationError):
        raise exc
    # 会话运行时 对 dropped/idle response stream 重发同一 sampling request，并在 UI
    # 展示 reconnect 进度。这里仅放行结构化 first_event/stream_idle；工具尚未
    # 执行，重放的是模型采样而不是副作用。wall_clock/provider_declared/legacy
    # 仍由生成层的一次有界重试收口，避免慢模型永久空转。
    if is_provider_transient_error(exc) or is_provider_stream_timeout_error(exc):
        return
    # typed provider 错误语义明确,只信上面的结构化判定,不再用文本
    # 分类器二次放大重试面(CI 回归实锤:ProviderTimeoutError 的 str 含 "timeout",
    # 会把 wall_clock/provider_declared 误判 TIMEOUT/retryable 进入重试循环)。
    # 文本分类器只兜"没有 typed 形态的裸异常"(如裸 RuntimeError("429"))。
    if is_provider_recoverable_error(exc):
        raise exc
    from ..contracts.provider_error_classifier import classify_provider_error

    if classify_provider_error(exc).retryable:
        return
    raise exc


def _wait_before_retry(on_chunk: Callable[[str], object] | None, notice: _RetryNotice) -> None:
    _emit_retry_notice(on_chunk, notice)
    wait_interruptibly(notice.delay)


# LLM: 支持 typed retry sink 时只发送结构化序号/等待值；旧 callback 继续接收兼容文本且不参与重试裁决。
#   收口提示（final）也先走 typed sink，并加 final/error_code 结构化字段，富客户端据此显示
#   「已停止重试」；不认识的旧 sink 会因未知参数抛 TypeError、或抛异常/返回 False，
#   本模块吞掉后照旧退回文本回调，绝不因显示层故障改变重试裁决。
# 函数用途: 在模型回合级退避开始前把重连进度交给当前客户端显示；到总时长上限时改发收口提示。
def _emit_retry_notice(on_chunk: Callable[[str], object] | None, notice: _RetryNotice) -> None:
    if not callable(on_chunk):
        return
    if _publish_typed_retry_notice(on_chunk, notice):
        return
    if notice.final:
        on_chunk(
            "\n"
            f"[provider_transient_auto_resume attempt={notice.attempt}/{notice.total}; budget_exhausted]\n"
            f"模型接口持续不可用，已到自动重试的总时长上限，本轮不再重试。\n"
            f"error={notice.error}\n"
        )
        return
    delay = _format_delay(notice.delay)
    on_chunk(
        "\n"
        f"[provider_transient_auto_resume attempt={notice.attempt}/{notice.total}; wait_seconds={delay}]\n"
        f"模型接口临时不可用或被限流，等待 {delay} 秒后自动重试当前模型回合。\n"
        f"error={notice.error}\n"
    )


# LLM: typed sink 是可选显示能力，异常或明确拒绝时退回既有 callback；绝不能让 UI 通知破坏真实重试。
#   收口事件（final）额外携带 final=True 与 error_code 两个结构化字段；普通重试一个字段都不加，
#   保持旧客户端与既有精确断言兼容。判断只看结构化字段，不解析文案。
#   协议约定：实现方必须显式声明自己支持的 params 参数（新增字段都走 params），不得用 **kwargs
#   静默收下却不处理——那样收口提示既不显示也不回退，用户无感；回归守卫见 test_provider_retry_final_sink.py。
# 函数用途: 尝试向富客户端发布一次模型回合级重连或收口事件。
def _publish_typed_retry_notice(
    on_chunk: Callable[[str], object],
    notice: _RetryNotice,
) -> bool:
    sink = getattr(on_chunk, "write_provider_retry", None)
    if not callable(sink):
        return False
    base_fields: dict[str, object] = {
        "scope": "model_turn",
        "attempt": notice.attempt,
        "total": notice.total,
        "delay_seconds": notice.delay,
        "error_type": type(notice.error).__name__,
    }
    cause_params = _retry_cause_params(notice.error)
    retry_fields = dict(base_fields)
    if notice.final:
        # 收口事实打包成一个结构化参数（final + error_code），显示层只读字段、不解析文案。
        retry_fields["params"] = {
            **cause_params,
            "final": True,
            "error_code": PROVIDER_TRANSIENT_RETRY_TIME_BUDGET_EXCEEDED,
        }
    elif cause_params:
        retry_fields["params"] = cause_params
    try:
        return bool(sink(**retry_fields))
    except TypeError:
        if notice.final or "params" not in retry_fields:
            return False
        try:
            return bool(sink(**base_fields))
        except Exception:
            return False
    except Exception:
        return False


def _format_delay(value: float) -> str:
    return str(int(value)) if float(value).is_integer() else f"{value:.1f}".rstrip("0").rstrip(".")


__all__ = [
    "DEFAULT_PROVIDER_TRANSIENT_RETRY_DELAYS_SECONDS",
    "DEFAULT_PROVIDER_TRANSIENT_TOTAL_BUDGET_SECONDS",
    "PROVIDER_TRANSIENT_RETRY_TIME_BUDGET_EXCEEDED",
    "provider_transient_retry_delays",
    "provider_transient_total_budget_seconds",
    "run_with_provider_transient_auto_resume",
]
