# LLM: 原宿主停止观察只接精确claim，领取前拒早停、原finally后只读核收；不取消TaskLink或独立资源。
# LLM: 后台执行只沿原 claims 领取、续租和结算；领取后重查精确来源，须联测取消、Compact、恢复和来源消费。
# 不持有 Agent/完整 Store，不消费普通来源或创建执行器；共享心跳继续使用 run_claim.py。
# 模块用途: 领取原后台车道并重查状态；actual未结保原claim，其它结果沿原精确结算，不新造执行状态。
from __future__ import annotations

import time
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, field, replace
from functools import partial
from types import SimpleNamespace
from typing import TYPE_CHECKING, Protocol

from ..backends.bounded_call import BoundedCallExitUnconfirmedError
from ..backends.errors import (
    is_provider_environment_fault,
    is_provider_transient_error,
)
from ..common.cancellation import conversation_request_attempt_interrupt_name
from ..common.owner_write_errors import ToolWriteContextUnavailable
from ..concurrency.interrupt import is_interrupted, register_interruptible
from ..runtime_db.operations import BackgroundFailedRootAuthorityRequired, RuntimeStopFenced
from ..scheduler.effect_scope import SchedulerEffectRejected
from ..settings.thread_model_selection import is_model_configuration_unavailable
from .background_execution import (
    BackgroundCapacityDeferred,
    BackgroundCompactPreflightDeferred,
    BackgroundCompactSliceYield,
)
from .background_shutdown import (
    BackgroundCommitRefused,
    background_slice_commit_scope,
    commit_background_slice,
    current_slice_restart_parked,
    current_slice_stopping,
)
from .claim_execution_binding import ClaimExecutionBinding, bind_claim_execution
from .compact_guard import is_provider_quota_failure
from .control_commands import (
    conversation_request_interrupt_name,
    session_task_interrupt_name,
)
from .models import BackgroundMainAgentReport, WakeSignal
from .run_claim import ConversationRunClaimHeartbeat, conversation_claim_interrupt_name
from .store_io import now
from .wake_poison import (
    WAKE_ADMISSION_HOST_RESTART_PARK,
    WAKE_CLAIM_CANCELLED,
    WAKE_CLAIM_FINISHED,
    WAKE_CLAIM_NOT_EXECUTED,
    WAKE_CLAIM_YIELDED,
)

if TYPE_CHECKING:
    from .store_claims import ClaimStore

# 领取后准入里"来源已经处理完"的码：会话消息的内容已被目标自己的回合消费（runtime._session_message_consumed_admission）。
SESSION_MESSAGE_CONSUMED_ADMISSION = "session_message_consumed"
# 领取后准入里"来源已经处理完"的另一个码：会话消息达到释放上限、回执已转 rejected（带 SESSION_MESSAGE_RELEASE_LIMIT_REACHED），
#   不会再有回合去认领它，为它开回合只会跑出一个没有新输入的空回合。
SESSION_MESSAGE_ABANDONED_ADMISSION = "session_message_abandoned"
# 同一判据的派活版：派活正文达到释放上限、回执已转 rejected（带 SESSION_MESSAGE_RELEASE_LIMIT_REACHED），重跑只会是没有任务内容的
#   空回合；结案唤醒前先经 close_out_source 把任务收成 failed 并回报派活方（wake_domain_closeout.close_out_abandoned_source）。
SESSION_TASK_BODY_ABANDONED_ADMISSION = "session_task_body_abandoned"
# 命中这些准入码时，除结 claim 外还要经 retire_source 结案来源，否则唤醒留在 pending 每拍被重新认领（空转）；
#   其它准入码（来源已变化、读不出、已不在 pending）只结 claim，交还原队列重新选择。
_SOURCE_FINISHED_ADMISSIONS = frozenset({
    SESSION_MESSAGE_CONSUMED_ADMISSION, SESSION_MESSAGE_ABANDONED_ADMISSION, SESSION_TASK_BODY_ABANDONED_ADMISSION,
})


# LLM: 唤醒毒丸的尝试记账从这里拿到"领到租约的那一刻"和"这片怎么结束的"两个结构化事实；实现方（唤醒车道）不能抛异常，
#   返回非空码表示这次不应执行（尝试账坏了或到了上限），run_claimed 按这个码走"领到未执行"结算。观察、策略车道不传。
# 类用途: 后台领取的尝试观察者接口：领取成功时开始一次尝试，结算时告知结果。
class BackgroundClaimAttempt(Protocol):
    # 函数用途: 拿到租约后、任何准入判定之前调用一次；返回非空准入码表示不执行。
    def begin(self, claim_id: str) -> str: ...

    # 函数用途: 这片结束时告知结构化结果（not_executed/finished/cancelled/yielded）与领取后的准入码；抛异常结束的不调用。
    def settled(self, status: str, admission: str) -> None: ...


# LLM: 状态、任务归属和来源查询在原分支调用；来源只读查询不能消费信封，claims 为唯一持久域。
#   attempt 是可选的尝试观察者（唤醒车道传入，观察、策略车道为 None，行为逐字不变）。
#   close_out_source 是可选的领域收尾：来源已处理完/已放弃时在 retire_source 之前调用（收尾失败不能拦住结案，实现方不抛异常）。
#   bound_delivery_turn 只读取 canonical 委派任务引用，供每片停止与接单身份共用，不新增状态账。
# 类用途: 列明一片后台执行需要的能力，不缓存准入结论、不暴露模型权限或其它存储领域。
@dataclass(frozen=True)
class BackgroundClaimDependencies:
    claims: ClaimStore
    claim_scope_id: Callable[[str, str], str]
    child_owns_task: Callable[[object], bool]
    terminal_task: Callable[[dict], bool]
    recovery_block: Callable[[str], dict[str, str] | None]
    source_admission: Callable[[object], str]
    retire_source: Callable[[dict], None]
    run_once: Callable[[dict], BackgroundMainAgentReport | None]
    runtime_facts: Callable[[], dict]
    record_policy_failure: Callable[[dict], None]
    lease_seconds: int
    heartbeat_interval_seconds: float
    attempt: BackgroundClaimAttempt | None = None
    close_out_source: Callable[[dict, str], None] | None = None
    bound_delivery_turn: Callable[[str], str] | None = None
    recovery_claim_scope: Callable | None = field(default=None, kw_only=True)
    # 核对恢复事实要开着写事务，在那之前先占住 claim 记录。
    claim_lane: Callable[[str], AbstractContextManager[None]] | None = field(default=None, kw_only=True)
    claim_clock: Callable[[], float] | None = field(default=None, kw_only=True)
    pending_delivery: Callable[[dict], bool] | None = field(default=None, kw_only=True)
    after_slice: Callable[[str], None] | None = field(default=None, kw_only=True)
    failed_root_admission: Callable[[dict, dict], bool | None] | None = field(default=None, kw_only=True)
    restart_pending_wake: Callable[..., WakeSignal | None] | None = field(default=None, kw_only=True)
    restart_scheduler_claim: tuple | None = field(default=None, kw_only=True)
    # 上一次执行绑定过、运行账里却没有它（坏库换新账）时，补登成结果未知。
    register_lost_attempt: Callable[..., bool] | None = field(default=None, kw_only=True)
    # 观察没有单独的执行回执，只有确切 claim 的终态 CAS 成功才能确认本批。
    retire_terminal_batch: Callable[[dict, dict], None] | None = field(default=None, kw_only=True)


# LLM: 子代理归属必须来自调用方的 canonical 查询；此回执不调用主模型，也不替孩子续跑。
# 函数用途: 告知来源编排误投的工作仍由原子代理负责，让原账本按既有规则确认。
def _subagent_owned_report(kwargs: dict) -> BackgroundMainAgentReport:
    return BackgroundMainAgentReport(
        thread_id=str(kwargs.get("thread_id") or ""),
        task_id=str(kwargs.get("task_id") or ""),
        reason=str(kwargs.get("reason") or "subagent_runner_owned"),
        response="",
        route_channel=str(kwargs.get("route_channel") or "internal"),
        route_target=str(kwargs.get("route_target") or ""),
        created_at=now(kwargs.get("now")),
        delivery_status="suppressed",
        delivery_reason="subagent_runner_owns_continuation",
        wake_handled=True,
    )


# LLM: 绑定回合号先取本片已校验的 canonical 委派引用，其余从唤醒信封 metadata 里的结构化字段读，
#   读不到就返回空串——此时**不注册专用名**（fail closed），不猜、不回退 task_id。
# 函数用途: 给出这一片宿主投递唤醒已绑定的会话任务/回合号；没有绑定时返回空串。
def _host_delivery_bound_turn(kwargs: dict) -> str:
    if kwargs.get("host_session_task_id"):
        return str(kwargs["host_session_task_id"])
    signal = kwargs.get("wake_signal")
    metadata = getattr(signal, "metadata", None)
    if not isinstance(metadata, dict):
        metadata = signal.get("metadata") if isinstance(signal, dict) else None
    if not isinstance(metadata, dict):
        return ""
    return str(metadata.get("session_task_id") or "").strip()


# LLM: 领取前登记中断身份，直到本片结算后释放；控制与恢复先裁决，过期来源只关闭 claim，不消费其它信封。
# 函数用途: 防止排队期间已停止、待恢复或已被处理的工作开始副作用，忙碌车道不启动心跳或模型。
# LLM: 当前后台宿主已停时在领取写前拒绝，不将后继claim造出再取消；没有观察者的原路径不变。
# 函数用途: 沿原领取与准入运行一片，停服务不等于取消持久业务。
def run_claimed(
    dependencies: BackgroundClaimDependencies,
    kwargs: dict,
) -> BackgroundMainAgentReport | None:
    from .background_shutdown import check_background_admission

    check_background_admission()
    task_id = str(kwargs.get("task_id") or "").strip()
    if dependencies.bound_delivery_turn is not None:
        bound = dependencies.bound_delivery_turn(str(kwargs.get("thread_id") or ""))
        if bound:
            kwargs = {**kwargs, "host_session_task_id": bound}
    # LLM: 宿主投递类唤醒（另一会话的派活/消息）的 task_id 为空，原逻辑会退化成 nullcontext()——
    #   这一轮**根本没注册可中断名**，取消永远停不下来（场景 5）。改成用**认领时已写下的会话任务绑定**
    #   （唤醒信封 metadata.session_task_id）作为专用可中断名 `session-task-turn:`，与前台
    #   `conversation-request:` 不同空间；**不挪用 task_id**（它挪用会让整片因 Skill 绑定校验开不出来）。
    #   同时在片内登记 bare task_id、execution attempt_id 与 claim_id：首送停止/中断沿用原请求名，
    #   冻结重投则只按库内验证通过的 attempt/claim 隔离重发，避免跨代 TOCTOU 误伤。
    registration = (
        register_interruptible(session_task_interrupt_name(_host_delivery_bound_turn(kwargs)))
        if _host_delivery_bound_turn(kwargs)
        else (
            register_interruptible(
                conversation_request_interrupt_name(task_id),
                identity=str(kwargs.get("attempt_id") or "").strip(),
                background=True,
            )
            if task_id
            else nullcontext()
        )
    )
    with registration:
        if dependencies.child_owns_task(kwargs.get("task_id")):
            return _subagent_owned_report(kwargs)
        claim_scope_id = dependencies.claim_scope_id(
            str(kwargs.get("thread_id") or ""),
            str(kwargs.get("task_id") or ""),
        )
        # 生产仓储在原事务里重读恢复事实；旧替身/无仓储路径仍走原领取后复核。
        scope = (dependencies.recovery_claim_scope(task_id,
            expected_revision=kwargs.get("recovery_source_revision"))
            if dependencies.recovery_claim_scope is not None else nullcontext(None))
        # 不核对恢复事实就不开写事务，由 acquire 自己取锁；这里再占一次就是自己等自己。
        # 不单独划车道的，claim 记在会话自己名下（与 acquire 同一条规则）；占错名字等于没占，用户那句话会撞上“别人刚改过”。
        lane = (dependencies.claim_lane(claim_scope_id or str(kwargs.get("thread_id") or ""))
            if None not in (dependencies.recovery_claim_scope, dependencies.claim_lane) else nullcontext())
        with lane, scope as eligibility:
            if eligibility is not None and not eligibility["eligible"]:
                return None
            eligibility_attempt_id = (
                str(eligibility.get("attempt_id") or "").strip()
                if isinstance(eligibility, dict)
                else ""
            ) or str(kwargs.get("attempt_id") or "").strip()
            if eligibility_attempt_id and not kwargs.get("attempt_id"):
                kwargs = {**kwargs, "attempt_id": eligibility_attempt_id}
            current = dependencies.claim_clock() if dependencies.claim_clock else kwargs.get("now")
            if dependencies.claim_clock is None and current is not None:
                dependencies = replace(dependencies, claim_clock=_clock_from_scheduler_tick(now(current)))
            claim = dependencies.claims.acquire(
                {
                    "thread_id": kwargs.get("thread_id", ""),
                    "claim_scope_id": claim_scope_id,
                    "task_id": kwargs.get("task_id", ""),
                    "reason": kwargs.get("reason", ""),
                    "lease_seconds": dependencies.lease_seconds,
                    "now": current,
                }
            )
        if claim is None:
            return None
        attempt_interrupt_name = conversation_request_attempt_interrupt_name(
            task_id,
            kwargs.get("attempt_id"),
        )
        attempt_registration = (
            register_interruptible(attempt_interrupt_name) if attempt_interrupt_name else nullcontext()
        )
        with attempt_registration:
            return _run_acquired_claim(
                dependencies,
                kwargs,
                claim=claim,
                claim_scope_id=claim_scope_id,
                eligibility=eligibility,
            )


def _run_acquired_claim(
    dependencies: BackgroundClaimDependencies,
    kwargs: dict,
    *,
    claim: dict,
    claim_scope_id: str,
    eligibility: object,
) -> BackgroundMainAgentReport | None:
    if not _attempt_started(dependencies, kwargs, claim_scope_id=claim_scope_id, claim_id=str(claim.get("claim_id") or "")):
        return None
    finish_nonexecuted = partial(_finish_nonexecuted_claim, dependencies, kwargs, claim_scope_id=claim_scope_id)
    if is_interrupted():
        finish_nonexecuted(claim_id=str(claim.get("claim_id") or ""), admission="turn_interrupted")
        return None
    if dependencies.terminal_task(kwargs):
        settled = finish_nonexecuted(claim_id=str(claim.get("claim_id") or ""), admission="terminal_task_link")
        if dependencies.retire_terminal_batch is None:
            dependencies.retire_source(kwargs)
        elif settled and settled.get("claim_id") == claim.get("claim_id") and claim.get("claim_id"):
            dependencies.retire_terminal_batch(kwargs, settled)
        return None
    previous = claim["previous_claim"]
    if (dependencies.register_lost_attempt is not None and previous and previous["status"] != "finished"
            and previous["runtime_authority"]):
        dependencies.register_lost_attempt(
            previous["runtime_authority"], started_at=previous["started_at"], thread_id=claim["thread_id"])
    recovery_block = dependencies.recovery_block(str(kwargs.get("task_id") or "").strip())
    if recovery_block is not None:
        finish_nonexecuted(claim_id=str(claim.get("claim_id") or ""), admission="authority_recovery_required",
                           recovery_block=recovery_block)
        return None
    source_admission = dependencies.source_admission(kwargs.get("wake_signal"))
    if source_admission:
        finish_nonexecuted(claim_id=str(claim.get("claim_id") or ""), admission=source_admission)
        _retire_finished_source(dependencies, kwargs, source_admission)
        return None
    if (eligibility and eligibility.get("run_status") == "failed"
            and dependencies.failed_root_admission is not None):
        try:
            allowed = dependencies.failed_root_admission(kwargs, eligibility)
        except Exception as exc:
            finish_nonexecuted(claim_id=claim["claim_id"], admission="authority_state_unreadable",
                               recovery_block={"error_type": type(exc).__name__})
            return None
        if allowed is not True:
            finish_nonexecuted(claim_id=claim["claim_id"],
                               admission="terminal_foreground_request" if allowed is False else "authority_state_unconfirmed")
            if allowed is False and dependencies.retire_terminal_batch is None:
                dependencies.retire_source(kwargs)
            return None
    return run_with_heartbeat(
        dependencies,
        str(claim.get("claim_id") or ""),
        kwargs,
        claim_scope_id=claim_scope_id,
    )


def _clock_from_scheduler_tick(tick: float) -> Callable[[], float]:
    # 显式调度拍使用自己的纪元，片内仍按单调时钟自然经过和到期。
    start = time.monotonic()
    return lambda: tick + (time.monotonic() - start)


# LLM: 领取后登记唯一 claim 中断名，旧控制不能打到同任务的新片；保留外层旧任务名与 stop→facts→finish 顺序。
# LLM: unsettled仅控制本栈finally，不是第二状态源；四actual原对象上抛且不finish原tuple，普通/取消语义不变。
# LLM: 只延长原claim binding到finally，interrupt注册范围不变；原BG输入finish在still-live source里提交，不提前closing Gateway。
# LLM: 宿主观察仅接同栈已登记的准确claim中断名；早停拒后续片，不取消TaskLink或独立资源。
# 函数用途: 运行原后台片并停止心跳，未结保claim，正常/取消/让出才按原结果结算。
@background_slice_commit_scope()
def run_with_heartbeat(
    dependencies: BackgroundClaimDependencies,
    claim_id: str,
    kwargs: dict,
    *,
    claim_scope_id: str = "",
) -> BackgroundMainAgentReport | None:
    clock = dependencies.claim_clock or time.time
    heartbeat = _start_heartbeat(
        dependencies,
        claim_id,
        kwargs["thread_id"],
        claim_scope_id=claim_scope_id,
        claim_clock=clock,
    )
    status = "finished"
    attempt_status = WAKE_CLAIM_FINISHED
    error: BaseException | None = None
    admission = ""
    unsettled = False
    attempt_interrupt_name = conversation_request_attempt_interrupt_name(
        kwargs.get("task_id"),
        kwargs.get("attempt_id"),
    )
    attempt_registration = (
        register_interruptible(attempt_interrupt_name) if attempt_interrupt_name else nullcontext()
    )
    with bind_claim_execution(ClaimExecutionBinding(dependencies.claims, kwargs["thread_id"], claim_id, claim_scope_id, clock)):
        try:
            with register_interruptible(conversation_claim_interrupt_name(claim_id)), attempt_registration:
                from .background_shutdown import observe_background_claim
                from .claim_execution_binding import current_claim_execution

                signal = kwargs.get("wake_signal")
                observe_background_claim(
                    current_claim_execution(), pending_wakes=_restart_pending_wake_readers(dependencies, signal),
                    scheduler_claim=dependencies.restart_scheduler_claim,
                )
                if is_interrupted():
                    raise InterruptedError("后台工作片已被中断")
                return _run_once_with_bound_turn_check(dependencies, kwargs)
        except (BoundedCallExitUnconfirmedError, ToolWriteContextUnavailable):
            unsettled = True
            raise
        except (InterruptedError, BackgroundCommitRefused, SchedulerEffectRejected):
            # 回合中断只关闭本次执行权；目标续跑和任务资源停止分别由原控制入口负责。
            # 定时副作用准入拒绝同样一个副作用都没开始：原定时运行交回调度器按暂停/撤销收口，不记成后台失败。
            status, attempt_status = "cancelled", WAKE_CLAIM_CANCELLED
            if current_slice_restart_parked():
                admission = WAKE_ADMISSION_HOST_RESTART_PARK
            return None
        except BackgroundCompactSliceYield:
            # 本片让出不消费原 wake/observation/policy，下片沿 canonical checkpoint 继续。
            attempt_status = WAKE_CLAIM_YIELDED
            return None
        except BackgroundCompactPreflightDeferred:
            # 收回本片执行权，保留原唤醒。异常交给原有界失败账和车道退避，策略本身没有执行。
            attempt_status = WAKE_CLAIM_YIELDED
            raise
        except RuntimeStopFenced:
            status, attempt_status, admission = "cancelled", WAKE_CLAIM_CANCELLED, "authority_recovery_required"
            return None
        except BackgroundFailedRootAuthorityRequired:
            attempt_status, admission = WAKE_CLAIM_NOT_EXECUTED, "authority_recovery_required"
            return None
        except BackgroundCapacityDeferred:
            attempt_status, admission = WAKE_CLAIM_NOT_EXECUTED, "im_subagent_capacity"
            return None
        except BaseException as exc:
            if current_slice_restart_parked():
                status, attempt_status = "cancelled", WAKE_CLAIM_CANCELLED
                admission = WAKE_ADMISSION_HOST_RESTART_PARK
                return None
            if dependencies.pending_delivery is not None and dependencies.pending_delivery(kwargs):
                # 执行已结束，待交付仍归原 wake；claim 终态与尝试让出分开结算。
                status, attempt_status = "finished", WAKE_CLAIM_YIELDED
            else:
                status = "failed"
            error = exc
            raise
        finally:
            heartbeat.stop()
            from .background_shutdown import finish_background_claim
            from .claim_execution_binding import current_claim_execution

            try:
                if not unsettled:
                    end = _SliceEnd(status, attempt_status, error, admission)
                    claim_key = (claim_id, claim_scope_id)
                    if admission == WAKE_ADMISSION_HOST_RESTART_PARK or (
                        status == "cancelled" and current_slice_stopping()
                    ):
                        _cancel_slice(dependencies, kwargs, claim_key)
                    else:
                        try:
                            commit_background_slice(lambda: _finish_slice(dependencies, kwargs, claim_key, end),
                                                    owner=kwargs["thread_id"], watermark=claim_id)
                        except BackgroundCommitRefused:
                            _cancel_slice(dependencies, kwargs, claim_key)
                            raise
            finally:
                finish_background_claim(current_claim_execution())


def _restart_pending_wake_readers(dependencies, signal):
    if dependencies.restart_pending_wake is None or not isinstance(signal, WakeSignal):
        return ()
    batch = signal.metadata.get("batched_wake_signal_ids")
    ids = [signal.wake_signal_id]
    if isinstance(batch, list):
        ids.extend(batch)
    if any(not isinstance(wake_id, str) or not wake_id or "/" in wake_id or "\\" in wake_id for wake_id in ids):
        return ()
    return tuple((wake_id, dependencies.restart_pending_wake) for wake_id in dict.fromkeys(ids))


# LLM: 只在准入码属于 _SOURCE_FINISHED_ADMISSIONS 时调用 retire_source（与 terminal_task_link 同一条结案路径，不另起 mark_handled）；
#   结案前先调可选的 close_out_source(kwargs, 准入码) 收领域状态（例如派活正文已放弃时任务收成 failed），先收后结，收尾失败
#   也不会留下"唤醒已结、任务还挂着"。其它准入码不动来源。副作用：经 close_out_source 写领域状态，经 retire_source 写唤醒 handled 回执。
# 函数用途: 领取后发现来源已经处理完或已放弃时，先收领域状态再把这条来源结案，不让它每拍被重新认领。
def _retire_finished_source(dependencies: BackgroundClaimDependencies, kwargs: dict, admission: str) -> None:
    if admission in _SOURCE_FINISHED_ADMISSIONS:
        if dependencies.close_out_source is not None:
            dependencies.close_out_source(kwargs, admission)
        dependencies.retire_source(kwargs)


# LLM: 只对**绑定了会话任务**的回合（宿主投递类唤醒）加这一道：它的答复已经在 run_once 内部的
#   _complete_background_slice 落账交出，本段**不负责阻止交付**，只负责**把认领结算成 cancelled**
#   （不要把这片记成正常结束）。真正挡住迟到答复的是调用方线程等模型结果时的中断检查
#   （tool_model_generation._wait_for_generation_result）和交付前按任务已取消的持久检查
#   （runtime._run_agent），都在本函数之外。
#   **其它唤醒来源一个字都不变**：普通后台运行（带 task_id、注册 conversation-request: 名字）
#   是能被普通 /stop 打到的，对它们套这道检查会把已交付的答复丢掉、认领记成 cancelled、
#   唤醒留 pending 被重跑（全仓 test_thread_interrupt 抓到的回归）。
# 函数用途: 执行这一片工作；绑定了会话任务的回合在 run_once 返回后再查一次中断旗，停止已到就按取消结算。
def _run_once_with_bound_turn_check(
    dependencies: BackgroundClaimDependencies, kwargs: dict,
) -> BackgroundMainAgentReport | None:
    report = dependencies.run_once(kwargs)
    if _host_delivery_bound_turn(kwargs) and is_interrupted():
        raise InterruptedError("后台工作片已被中断")
    return report


# LLM: 共享心跳原接口读取 store.claims；只绑定同一个 claims 域，不传入完整 Store 或另建续租协议。
# 函数用途: 启动原会话租约心跳；启动仍在执行 try 之前，参数和异常范围保持原行为。
def _start_heartbeat(
    dependencies: BackgroundClaimDependencies,
    claim_id: str,
    thread_id: str,
    *,
    claim_scope_id: str = "",
    claim_clock: Callable[[], float],
) -> ConversationRunClaimHeartbeat:
    heartbeat = ConversationRunClaimHeartbeat(
        {
            "store": SimpleNamespace(claims=dependencies.claims),
            "thread_id": thread_id,
            "claim_scope_id": claim_scope_id,
            "claim_id": claim_id,
            "lease_seconds": dependencies.lease_seconds,
            "interval_seconds": dependencies.heartbeat_interval_seconds,
            "claim_clock": claim_clock,
        }
    )
    heartbeat.start()
    return heartbeat


# LLM: 只结算本次确切 claim；复制恢复事实，不在这里判断或消费来源，保持取消准入的持久格式。
# 函数用途: 记录领取后未获准执行的原因，保留调度器决定后续来源处理的权利。
def _finish_nonexecuted_claim(
    dependencies: BackgroundClaimDependencies,
    kwargs: dict,
    *,
    claim_scope_id: str,
    claim_id: str,
    admission: str,
    recovery_block: dict[str, str] | None = None,
) -> dict | None:
    runtime_facts: dict[str, object] = {"admission": admission}
    if recovery_block is not None:
        runtime_facts["recovery_block"] = dict(recovery_block)
    expected = ({"expected_task_id": kwargs.get("task_id", "")}
                if dependencies.retire_terminal_batch is not None and admission == "terminal_task_link" else {})
    receipt = dependencies.claims.finish(
        {
            "thread_id": kwargs.get("thread_id", ""),
            "claim_scope_id": claim_scope_id,
            "claim_id": claim_id,
            "task_id": kwargs.get("task_id", ""),
            "status": "cancelled",
            **expected,
            "runtime_facts": runtime_facts,
            "now": now(),
        }
    )
    _notify_attempt(dependencies, WAKE_CLAIM_NOT_EXECUTED, admission)
    return receipt


# LLM: 没有观察者时直接放行；观察者返回非空码时按这个码走"领到未执行"结算（结 claim 并回调 settled），run_claimed 随即返回。
# 函数用途: 拿到租约后开始一次尝试记账，判断这次还能不能执行。
def _attempt_started(
    dependencies: BackgroundClaimDependencies, kwargs: dict, *, claim_scope_id: str, claim_id: str,
) -> bool:
    attempt = dependencies.attempt
    blocked = attempt.begin(claim_id) if attempt is not None else ""
    if not blocked:
        return True
    _finish_nonexecuted_claim(
        dependencies, kwargs, claim_scope_id=claim_scope_id, claim_id=claim_id, admission=blocked,
    )
    return False


# LLM: 只转告结构化结果；观察者为 None 时什么都不做。
# 函数用途: 把这一片的结束方式告诉尝试观察者。
def _notify_attempt(dependencies: BackgroundClaimDependencies, status: str, admission: str) -> None:
    if dependencies.attempt is not None:
        dependencies.attempt.settled(status, admission)


# LLM: 只携带原 claim 结算及准入码；容量不执行单独让出退避，不计业务失败，异常保持原样。
# 类用途: 一片后台工作结束时要结算的结构化结果。
@dataclass(frozen=True)
class _SliceEnd:
    status: str
    attempt_status: str
    error: BaseException | None = None
    admission: str = ""


# LLM: 结算顺序保持：先写 claim 结果（唯一持久结算），普通失败再计入策略失败账，非异常结束（完成/取消/让出）才回调尝试观察者；
#   异常结束的尝试由调用方（唤醒车道的记账）拿异常自己记。claim 是 (claim_id, claim_scope_id)。副作用：写 claim 账、策略失败账。
# 函数用途: 一片后台工作结束时写认领结果、结原输入并按旧顺序记策略与通知。
def _cancel_slice(dependencies, kwargs, claim):
    # 停机打断和更新交接都不是这条来源自己失败：不罚等，重启后原唤醒马上接着做。
    parked = current_slice_restart_parked() or current_slice_stopping()
    admission = WAKE_ADMISSION_HOST_RESTART_PARK if parked else ""
    end = _SliceEnd("cancelled", WAKE_CLAIM_CANCELLED, admission=admission)
    _finish_slice(dependencies, kwargs, claim, end, release_only=True)


def _finish_slice(
    dependencies: BackgroundClaimDependencies, kwargs: dict, claim: tuple[str, str], end: _SliceEnd,
    *, release_only: bool = False,
) -> None:
    claim_id, claim_scope_id = claim
    dependencies.claims.finish({
        "thread_id": kwargs["thread_id"],
        "claim_scope_id": claim_scope_id,
        "claim_id": claim_id,
        "task_id": kwargs.get("task_id", ""),
        "status": end.status,
        "error": end.error,
        "runtime_facts": ({"admission": end.admission} if release_only else dependencies.runtime_facts()),
        "now": now(),
    })
    if dependencies.after_slice is not None and not release_only:
        dependencies.after_slice(str(kwargs["thread_id"]))
    if end.status == "failed" and end.error is not None and _counts_as_policy_failure(end.error):
        dependencies.record_policy_failure(kwargs)
    if end.status != "failed":
        _notify_attempt(dependencies, end.attempt_status, end.admission)


# LLM: 持久策略失败账只记这条工作本身的问题。不记：供应瞬时（供应退避接管）、模型配置暂缺（等配置）、环境级故障
#   （backends.errors.is_provider_environment_fault）与额度用完（compact_guard.is_provider_quota_failure，含压缩调用撞额度的包装）
#   ——修好密钥或额度重置后策略还在，不因此退休，重试节奏交给
#   Gateway 车道暂停；与车道环境暂停同一组判定（cli/gateway_lane_retry._next_failure），与毒丸"环境级故障不计数"同一原则。
#   只按异常类型和结构化状态码判断，不读正文；改动联测 test_background_claim_execution 与策略退休测试。
# 函数用途: 判断一次后台失败要不要记进进度策略的持久失败账（连续 3 次退休）。
def _counts_as_policy_failure(error: BaseException) -> bool:
    if is_provider_transient_error(error) or is_model_configuration_unavailable(error):
        return False
    return not (is_provider_environment_fault(error) or is_provider_quota_failure(error))
