# LLM: 模型采样退避只放行 typed 瞬时错或无类型异常的分类结果；配置/请求拒绝不能被文本放大恢复范围。
# 模块用途: 在可恢复网络故障中等待并重试当前模型调用，保留中断和既有次数预算，不重放工具副作用。
from __future__ import annotations

import time
from collections.abc import Callable
from concurrent.futures import CancelledError
from dataclasses import dataclass
from typing import TypeVar

from ..backends import (
    ProviderStreamIncompleteError,
    is_provider_recoverable_error,
    is_provider_stream_timeout_error,
    is_provider_transient_error,
)
from ..backends.errors import ProviderConfigurationError
from ..backends.provider_backoff import (
    PROVIDER_IN_SLOT_BACKOFF_MAX_SECONDS,
    PROVIDER_TRANSIENT_RETRY_TIME_BUDGET_EXCEEDED,
    ProviderRetryBlocked,
    ProviderRetryBudgetExpired,
    check_provider_retry_start,
    current_provider_retry_scope,
    provider_attempt_scope,
    provider_gateway_retry_active,
    reserve_known_provider_route,
)
from ..concurrency.interrupt import is_interrupted, register_interrupt_callback, wait_interruptibly
from ..concurrency.retry import apply_retry_jitter
from ..settings.runtime_guard_config import RuntimeGuardPolicy, runtime_guard_data

_T = TypeVar("_T")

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
    scope = current_provider_retry_scope(unvalidated_call=resolved.accept_result is None)
    identity = scope.begin_call()
    started = time.monotonic()
    index = 0
    last_failure: Exception | None = None
    incomplete_result: tuple[_T] | None = None
    use_local_budget = not provider_gateway_retry_active()
    wait_started: float | None = None
    # 闸门拒绝未开工，不能耗去逻辑重试次数。没有总预算时也按原阶梯运作，不让单调用无限等。
    unlimited_gate_cutoff = started + max(PROVIDER_IN_SLOT_BACKOFF_MAX_SECONDS, sum(delays))
    blocked_key = ""
    while True:
        _raise_if_interrupted()
        check_provider_retry_start(scope)
        error = None
        result = None
        with provider_attempt_scope(scope) as physical:
            try:
                if blocked_key:
                    reserve_known_provider_route(physical, blocked_key)
                result = (yield from operation()) if park else operation()
            except (InterruptedError, ProviderRetryBudgetExpired):
                raise
            except Exception as exc:
                _raise_unless_provider_transient(exc)
                error = exc
                shared = exc.wait if isinstance(exc, ProviderRetryBlocked) else physical.finish("failed")
            else:
                if not (callable(resolved.should_retry_result) and resolved.should_retry_result(result)):
                    accepted = resolved.accept_result is None or resolved.accept_result(result)
                    physical.finish("success" if accepted else "abandoned")
                    if accepted:
                        scope.note_success(*identity)
                        physical.complete_logical_call()
                    return result
                shared = physical.finish("failed")

        blocked = isinstance(error, ProviderRetryBlocked)
        if blocked:
            blocked_key = error.key
        else:
            blocked_key = physical.endpoint_key
            last_failure = error
            incomplete_result = (result,) if error is None else None
        notice_error = error or ProviderStreamIncompleteError("model stream ended before completion")
        wait = max(apply_retry_jitter(delays[index]) if index < len(delays) and not blocked else 0.0, shared)
        notice = _RetryNotice(max(1, index + 1), len(delays), wait, notice_error)
        if callable(resolved.retry_guard) and not resolved.retry_guard():
            scope.replay_allowed = False
            if error is not None:
                final = last_failure or error
                scope.annotate(final)
                final.provider_retry_eligible = False
                raise final
            return result
        remaining = scope.remaining()
        # 显式 Gateway 期限从真实失败起算；没有该作用域的原调用仍保留原总预算口径。
        local_expired = use_local_budget and budget > 0 and time.monotonic() - started + wait >= budget
        expired = local_expired or (remaining is not None and wait >= remaining)
        if expired:
            _emit_retry_notice(on_chunk, _RetryNotice(notice.attempt, notice.total, wait, notice_error, final=True))
            if incomplete_result is not None:
                return incomplete_result[0]
            final = last_failure or error
            if final is not None:
                scope.annotate(final)
                _mark_budget_exceeded(final, scope.budget_seconds or budget)
                raise final
            return result
        now = time.monotonic()
        if not blocked and wait_started is None:
            wait_started = now
        slot_wait = now - wait_started if wait_started is not None and not blocked else 0.0
        if error is not None and scope.slot_release and (
            slot_wait + wait > PROVIDER_IN_SLOT_BACKOFF_MAX_SECONDS
        ):
            final = last_failure or error
            scope.annotate(final, wait=wait)
            raise final
        if (not blocked and index >= len(delays)) or (
            blocked and remaining is None and now + wait >= unlimited_gate_cutoff
        ):
            if error is not None:
                final = last_failure or error
                scope.annotate(final)
                raise final
            return result
        if blocked and error.changed is not None:
            limit = time.monotonic() + remaining if remaining is not None else unlimited_gate_cutoff
            wake_at = min(limit, time.monotonic() + wait) if wait else limit
            _emit_retry_notice(on_chunk, notice)
            with error.changed.subscribe() as future, register_interrupt_callback(future.cancel):
                if park:
                    from ..concurrency.work_item_pool import ParkedFutureGroup

                    wake = ParkedFutureGroup([future])
                    wake.deadline = wake_at
                    yield wake
                else:
                    try:
                        future.result(timeout=max(0.0, wake_at - time.monotonic()))
                    except (CancelledError, TimeoutError):
                        pass
            continue
        if not blocked:
            index += 1
        _wait_before_retry(on_chunk, notice)


# LLM: 到总时长上限不换异常类型：给触发本次判断的异常就地补两个结构化事实
#   （error_code / retry_budget_seconds），随后由调用方裸 raise 原样重新抛出。后台 claim 结算、
#   子代理失败类型、Goal 的 usage_limited 判定都按异常类型分路，保持类型才能让「到上限」与
#   「跑满阶梯」对上层完全同口径；能进入本循环的异常不带 error_code（带码的 recoverable
#   直接上抛），不会覆盖已有的码。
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
    payload: dict[str, object] = {
        "scope": "model_turn",
        "attempt": notice.attempt,
        "total": notice.total,
        "delay_seconds": notice.delay,
        "error_type": type(notice.error).__name__,
    }
    if notice.final:
        # 收口事实打包成一个结构化参数（final + error_code），显示层只读字段、不解析文案。
        payload["params"] = {
            "final": True,
            "error_code": PROVIDER_TRANSIENT_RETRY_TIME_BUDGET_EXCEEDED,
        }
    try:
        return bool(sink(**payload))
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
