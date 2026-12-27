# LLM: runner 参数必须保留已接纳 attempt；失败写入也按该 ID 受原结果提交门约束。
# 模块用途: 统一单个和并行工作项的执行接口，汇总结果与失败诊断。
from __future__ import annotations

import json
import threading
from collections.abc import Callable
from concurrent.futures import as_completed
from dataclasses import dataclass, field
from functools import partial
from typing import TYPE_CHECKING, Any

from ...common.step_looks import external_result
from ...concurrency import DurableDaemonThreadPoolExecutor
from ...runtime_errors import runtime_error_report
from ...subagents.manager_runner_result_payload import RecordRunnerResultParams
from ...subagents.models import (
    FailureType,
    TaskStatus,
    failure_type_from_task_status,
    task_status_in,
)
from .timeout_policy import get_task_timeout
from .timeout_policy import resolve_runner_config as resolve_runner_config

if TYPE_CHECKING:
    from ...core import SimpleAgent
    from ...subagents.models import SubAgentRunnerResult


# ---------------------------------------------------------------------------
# Runner execution
# ---------------------------------------------------------------------------


# LLM: expected_attempt_id 由派工接纳固定，不能在 worker 排队结束时取后来 current。
# 类用途: 描述单个子代理工作片及其原执行轮。
@dataclass(frozen=True)
class SingleRunnerParams:
    agent: SimpleAgent
    run_id: str
    task_timeout: float
    instruction: str
    start_runner: bool
    max_cards: int
    probe: bool
    retry_reason: str
    expected_attempt_id: str | None = None


# LLM: 身份 map 属于当前批次，不随并发完成顺序改变；每个 worker 只消费自己的条目。
# 类用途: 传递多子代理工作和接纳时的执行轮编号。
@dataclass(frozen=True)
class ConcurrentRunnerParams:
    agent: SimpleAgent
    pending_jobs: list[tuple[str, Any, str]]
    runner_concurrency: int
    runner_timeout_seconds: float
    instruction: str
    start_runners: bool
    max_cards: int
    probe: bool
    expected_attempt_ids: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class RunnerFailureParams:
    agent: SimpleAgent
    run_id: str
    before: Any
    result: Any
    effective_instruction: str


@dataclass(frozen=True)
class _RunnerWorkerRequest:
    params: ConcurrentRunnerParams
    run_id: str
    before: Any
    retry_reason: str


# LLM: 同步与线程池入口使用相同 worker DTO，排队身份不进入模型输入。
# 函数用途: 按执行计划启动一个准确工作片，预览仍沿只读路径。
def run_single_runner(params: SingleRunnerParams) -> SubAgentRunnerResult:
    from ..subagent.params import SubagentRunParams
    from .dispatch import RunSubagentWorkerParams, _run_subagent_worker

    if params.start_runner:
        worker_params = RunSubagentWorkerParams(
            config=params.agent.config,
            root=params.agent.root,
            run_id=params.run_id,
            instruction=params.instruction,
            dry_run=False,
            max_cards=params.max_cards,
            probe=params.probe,
            retry_reason=params.retry_reason,
            timeout_seconds=params.task_timeout,
            local_store=params.agent.local_store,
            backend_override=getattr(params.agent, "_subagent_worker_backend_override", None),
            expected_attempt_id=params.expected_attempt_id,
            admission=_runner_admission_context(params.agent, params.run_id, params.expected_attempt_id),
        )
        return _run_subagent_worker(worker_params)
    return params.agent.run_subagent(
        params=SubagentRunParams(
            run_id=params.run_id,
            instruction=params.instruction,
            dry_run=not params.start_runner,
            max_cards=params.max_cards,
            probe=params.probe,
            retry_reason=params.retry_reason,
        )
    )


def run_concurrent_runners(
    params: ConcurrentRunnerParams,
) -> dict[str, tuple[SubAgentRunnerResult, Any] | Exception]:
    from ...common.capacity_profile import is_gateway_hosted
    from .dispatch import _run_subagent_worker

    # Q-03①：Gateway 托管的真启动批次按序逐个放成员：上一个成员拿到 runner 准入名额（或已结束）后才交下一个，
    #   每批至多 1 个成员线程在闸门排队，排队线程数不再是批数 × 批宽。预览与未托管（CLI）不经闸门，照旧一次交齐。
    sequenced = params.start_runners and is_gateway_hosted()
    future_to_job = {}
    # Every runner has a durable task, attempt and lease.  A provider call can
    # therefore be abandoned during process shutdown and recovered by the next
    # Gateway epoch.  Standard ThreadPoolExecutor workers are non-daemon and
    # would keep Python alive after the Gateway has already drained and closed
    # its listener, making a safe restart appear to hang.
    with DurableDaemonThreadPoolExecutor(max_workers=params.runner_concurrency) as executor:
        for run_id, before, retry_reason in params.pending_jobs:
            admitted = threading.Event() if sequenced else None
            future = executor.submit(
                _run_subagent_worker,
                _runner_worker_params(request=_RunnerWorkerRequest(params, run_id, before, retry_reason),
                                      on_admitted=None if admitted is None else admitted.set),
            )
            future_to_job[future] = (run_id, before, retry_reason)
            if admitted is not None:
                future.add_done_callback(lambda _done, event=admitted: event.set())
                admitted.wait()

        completed: dict[str, tuple[SubAgentRunnerResult, Any] | Exception] = {}
        try:
            for future in as_completed(tuple(future_to_job)):
                run_id, _before, _retry_reason = future_to_job.pop(future)
                result = _collect_runner_future_result(params, future, run_id)
                if isinstance(result, Exception):
                    completed[run_id] = result
                else:
                    completed[run_id] = (result, params.agent.subagents.load(run_id))
                del future, _before
        finally:
            future_to_job.clear()

    return completed


# LLM: 从已接纳批次复制准确执行轮；不得读取 current 来补缺失身份。
# 函数用途: 给线程池工作项生成固定启动参数。
def _runner_worker_params(
    context: ConcurrentRunnerParams | None = None,
    *,
    request: _RunnerWorkerRequest | None = None,
    run_id: str = "",
    before: Any = None,
    retry_reason: str = "",
    on_admitted: Callable[[], None] | None = None,
):
    from .dispatch import RunSubagentWorkerParams

    request = request or _RunnerWorkerRequest(context, run_id, before, retry_reason)
    params = request.params
    task_timeout = get_task_timeout(request.before, params.runner_timeout_seconds, params.agent.config)
    expected_attempt_id = params.expected_attempt_ids[request.run_id] if params.start_runners else None
    return RunSubagentWorkerParams(
        config=params.agent.config,
        root=params.agent.root,
        run_id=request.run_id,
        instruction=params.instruction,
        dry_run=not params.start_runners,
        max_cards=params.max_cards,
        probe=params.probe,
        retry_reason=request.retry_reason,
        timeout_seconds=task_timeout,
        local_store=params.agent.local_store,
        backend_override=getattr(params.agent, "_subagent_worker_backend_override", None),
        expected_attempt_id=expected_attempt_id,
        admission=_runner_admission_context(params.agent, request.run_id, expected_attempt_id, on_admitted),
    )


# LLM: Q-02：按本批已接纳的执行轮构造排队期间的持久停止核对（只读 RuntimeDB/canonical，与 runner 心跳中继同一判据
#   subagents.runner_control.runner_attempt_cancelled）；预览、执行轮未知或没有子代理管理器时不给核对。
#   Q-20：owner 公平键与后台派工池用同一个键函数；Q-03①：带上批协调者的获准通知。
# 函数用途: 为一个工作片构造 runner 准入协调信息。
def _runner_admission_context(agent: Any, run_id: str, attempt_id: str | None,
                              on_admitted: Callable[[], None] | None = None):
    from ...subagents.runner_control import runner_attempt_cancelled
    from ..orchestration.background.dispatch import _background_dispatch_owner_key
    from .worker import RunnerAdmissionContext

    manager = getattr(agent, "subagents", None)
    stop_check = None
    if attempt_id and manager is not None:
        stop_check = partial(runner_attempt_cancelled, manager, run_id, attempt_id)
    return RunnerAdmissionContext(stop_check=stop_check, on_admitted=on_admitted,
                                  owner_key=_background_dispatch_owner_key(agent))


# LLM: 异常结果携带本批原 attempt，由既有提交门裁决；旧 future 不能写无身份 BLOCKED 覆盖新轮。
# 函数用途: 收集线程池结果，把异常限制在原工作项的执行轮内。
def _collect_runner_future_result(
    params: ConcurrentRunnerParams, future, run_id: str,
) -> SubAgentRunnerResult | Exception:
    from .session_pool import _raise_unsettled_worker_error

    try:
        return external_result(future)
    except Exception as exc:
        try:
            _raise_unsettled_worker_error(exc)
        except Exception as unsettled:
            # 保留未结工作项的原异常，让批次继续收集其余结果。
            return unsettled
        return params.agent.subagents.runner_result.record_runner_result(
            RecordRunnerResultParams(
                run_id=run_id,
                dry_run=False,
                ok=False,
                message=f"runner worker failed: {exc}",
                status="BLOCKED",
                verification_status="UNVERIFIED",
                failure_type=FailureType.RUNNER_WORKER_ERROR.value,
                attempt_id=params.expected_attempt_ids.get(run_id, ""),
            )
        )


# ---------------------------------------------------------------------------
# Runner failure handling
# ---------------------------------------------------------------------------


def handle_runner_failure(params: RunnerFailureParams) -> str:
    failure_type = str(params.result.status or "").strip().upper()
    if not task_status_in(failure_type, {TaskStatus.BLOCKED.value, TaskStatus.TIMEOUT.value}):
        return params.effective_instruction

    # Set pending work flag
    params.agent._has_pending_work = True

    # Inject relevant memories (push mode)
    effective_instruction = _inject_failure_memories(params, failure_type)

    # LLM introspection: analyze failure reason and suggest parameter adjustments
    params.agent._handle_failure_introspection(params.run_id, params.before, params.result)

    return effective_instruction


# LLM: 自动召回条数由memory_push读取agent.config；保留失败软注入及幂等信封，不写记忆。
# 函数用途: 给失败决策追加当前配置允许的正式教训。
def _inject_failure_memories(params: RunnerFailureParams, failure_type: str) -> str:
    effective_instruction = params.effective_instruction
    try:
        from ...memory_push import format_memories_for_injection, push_relevant_memories

        task_context = {
            "task_id": params.run_id,
            "goal": getattr(params.before, "goal", ""),
            "failure_type": failure_type_from_task_status(failure_type),
        }
        relevant_memories = push_relevant_memories(
            params.agent, failure_type_from_task_status(failure_type), task_context
        )
        if relevant_memories:
            memory_hint = format_memories_for_injection(relevant_memories)
            return _append_memory_hint(effective_instruction, memory_hint)
    except Exception as exc:
        return _append_memory_hint(
            effective_instruction,
            _failure_memory_injection_error_hint(exc),
        )
    return effective_instruction


# LLM: 记忆注入幂等(B2):同一 dispatch 轮内任务反复失败时,handle_runner_failure
#   会被多次调用并不断在 effective_instruction 上追加;同一批教训文本已在
#   instruction 里就不再堆叠,防止重试循环把 prompt 撑爆。
# 函数用途: 把记忆提示追加到派工指令尾部(已存在同样提示时原样返回)。
def _append_memory_hint(effective_instruction: str, memory_hint: str) -> str:
    if not memory_hint:
        return effective_instruction
    if memory_hint in effective_instruction:
        return effective_instruction
    if effective_instruction:
        return f"{effective_instruction}\n\n{memory_hint}"
    return memory_hint


def _failure_memory_injection_error_hint(exc: BaseException) -> str:
    report = runtime_error_report(exc, context="runner_failure.memory_injection")
    return (
        "[RUNNER_FAILURE_MEMORY_INJECTION_ERROR]\n"
        "子代理失败后的相关记忆注入失败；这不会阻止重试，但不要把它解释成没有相关历史经验。\n"
        f"{json.dumps(report, ensure_ascii=False, indent=2)}\n"
        "[/RUNNER_FAILURE_MEMORY_INJECTION_ERROR]"
    )
