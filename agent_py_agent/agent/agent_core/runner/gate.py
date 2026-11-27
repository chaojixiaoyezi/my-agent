# LLM: runner 参数必须保留已接纳 attempt；失败写入也按该 ID 受原结果提交门约束。
# 模块用途: 统一单个和并行工作项的执行接口，汇总结果与失败诊断。
from __future__ import annotations

import json
import threading
from concurrent.futures import as_completed
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ...concurrency import DurableDaemonThreadPoolExecutor
from ...runtime_errors import runtime_error_report
from ...subagents.manager_runner_result_payload import RecordRunnerResultParams
from ...subagents.models import (
    FailureType,
    TaskStatus,
    failure_type_from_task_status,
    task_status_in,
)
from .timeout_policy import get_task_timeout, resolve_runner_config

if TYPE_CHECKING:
    from ...core import SimpleAgent
    from ...subagents.models import SubAgentRunnerResult, SubAgentTask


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


def run_concurrent_runners(params: ConcurrentRunnerParams) -> dict[str, tuple[SubAgentRunnerResult, Any]]:
    from ...observability.concurrency_metrics import subagent_runner_inflight
    from .dispatch import _run_subagent_worker

    # §6-A 量化探针:runner 在飞 gauge。channel owner 的 runner 是网关进程内线程,
    # 这个数直接量出"一个监控编队把守护进程挤成什么样"。
    def _counted_worker(worker_params):
        subagent_runner_inflight(1)
        try:
            return _run_subagent_worker(worker_params)
        finally:
            subagent_runner_inflight(-1)

    future_to_job = {}
    # Every runner has a durable task, attempt and lease.  A provider call can
    # therefore be abandoned during process shutdown and recovered by the next
    # Gateway epoch.  Standard ThreadPoolExecutor workers are non-daemon and
    # would keep Python alive after the Gateway has already drained and closed
    # its listener, making a safe restart appear to hang.
    with DurableDaemonThreadPoolExecutor(max_workers=params.runner_concurrency) as executor:
        for run_id, before, retry_reason in params.pending_jobs:
            future = executor.submit(
                _counted_worker,
                _runner_worker_params(request=_RunnerWorkerRequest(params, run_id, before, retry_reason)),
            )
            future_to_job[future] = (run_id, before, retry_reason)

        completed: dict[str, tuple[SubAgentRunnerResult, Any]] = {}
        try:
            for future in as_completed(tuple(future_to_job)):
                run_id, _before, _retry_reason = future_to_job.pop(future)
                result = _collect_runner_future_result(params, future, run_id)
                after = params.agent.subagents.load(run_id)
                completed[run_id] = (result, after)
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
        admission=_runner_admission_context(params.agent, request.run_id, expected_attempt_id),
    )


# LLM: Q-02：按本批已接纳的执行轮构造排队期间的持久停止核对（只读 RuntimeDB/canonical，与 runner 心跳中继同一判据
#   subagents.runner_control.runner_attempt_cancelled）；预览、执行轮未知或没有子代理管理器时不给，worker 自建空协调信息。
# 函数用途: 为一个批内成员构造 runner 准入协调信息。
def _runner_admission_context(agent: Any, run_id: str, attempt_id: str | None):
    from ...subagents.runner_control import runner_attempt_cancelled
    from .worker import RunnerAdmissionContext

    manager = getattr(agent, "subagents", None)
    if not attempt_id or manager is None:
        return None
    return RunnerAdmissionContext(stop_check=partial(runner_attempt_cancelled, manager, run_id, attempt_id))


# LLM: 异常结果携带本批原 attempt，由既有提交门裁决；旧 future 不能写无身份 BLOCKED 覆盖新轮。
# 函数用途: 收集线程池结果，把异常限制在原工作项的执行轮内。
def _collect_runner_future_result(params: ConcurrentRunnerParams, future, run_id: str):
    try:
        return future.result()
    except Exception as exc:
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
