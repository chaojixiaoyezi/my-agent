# LLM: 子代理生命周期的主代理侧入口；恢复快照的归档级别只读 memory_archive_level，写快照、记录失败有副作用。
# 模块用途: 给 SimpleAgent 提供子代理规划、试跑、探测、失败处理与收尾（含恢复快照）的实现。
from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path

from ..backends import (
    is_provider_timeout_error,
    is_provider_transient_error,
)
from ..backends.errors import (
    ProviderConfigurationError,
    ProviderRecoverableError,
    is_empty_provider_response_error,
    is_provider_usage_limit_error,
    provider_error_http_status,
)
from ..capability.config import CapabilityConfig
from ..memory_archive import write_recovery_snapshot
from ..memory_archive.snapshots import RecoverySnapshotInput
from ..runtime_errors import fallback_error_code, runtime_error_report
from ..subagents import ParentPlannerRecord
from ..subagents.manager_runner_result_payload import RecordRunnerResultParams
from ..subagents.models import (
    FailureType,
    SubAgentRunnerResult,
    SubAgentTask,
    task_status_reason_code,
)
from ..subagents.parsing import parse_parent_planner_output
from ..subagents.services.dispatch.params import ParentPlannerRecordParams
from .planner_service import (
    PARENT_PLANNER_SYSTEM_PROMPT,
    PlannerPromptParams,
    append_planner_memory_hint,
)
from .planner_service import (
    build_parent_planner_prompt as _build_parent_planner_prompt,
)
from .planner_service import build_parent_planner_state as _build_parent_planner_state
from .runner.prompts import _build_subagent_runner_prompt
from .runner.stage_trace import provider_error_label
from .runtime.owner_roots import runtime_owner_root
from .subagent.finalize_helpers import (
    FinalizedRecoverySnapshotRequest,
    FinalizedRunnerRecordRequest,
    record_finalized_runner_result,
    write_finalized_recovery_snapshot,
)
from .subagent.lifecycle_service import SubagentLifecycleService
from .subagent.params import (
    RecoverySnapshotParams,
    RunParentPlannerParams,
    SpawnSubagentsParams,
    SubagentFinalizeParams,
    SubagentProbeParams,
    SubagentRunFailureParams,
    SubagentRunParams,
    spawn_subagents_params,
    subagent_run_params,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PlannerLLMParams:
    state: dict
    execution_plan: object
    runner_instruction: str


@dataclass(frozen=True)
class PlannerRecordBuildParams:
    result: object
    state: dict
    gate_summary: dict
    mutate_state: bool
    runner_instruction: str


@dataclass(frozen=True)
class PlannerErrorRecordParams:
    gate_summary: dict
    mutate_state: bool
    runner_instruction: str
    runtime_error: dict[str, object] | None = None


@dataclass(frozen=True)
class PlannerLLMResult:
    response: object | None
    runtime_error: dict[str, object] | None = None


class _SubagentLifecycleBase:

    _subagent_lifecycle_service: SubagentLifecycleService | None = None

    def _get_subagent_lifecycle_service(self) -> SubagentLifecycleService:
        if self._subagent_lifecycle_service is None:
            self._subagent_lifecycle_service = SubagentLifecycleService(self)
        return self._subagent_lifecycle_service

    def spawn_subagents(
        self,
        goal: str | None = None,
        count: int | None = None,
        *,
        params: SpawnSubagentsParams | None = None,
    ) -> list[SubAgentTask]:

        options = spawn_subagents_params(
            params,
            goal=goal,
            count=count,
        )
        return self._get_subagent_lifecycle_service().spawn_subagents(options)

    def run_subagent(
        self,
        run_id: str | None = None,
        *,
        params: SubagentRunParams | None = None,
        instruction: str = "",
        dry_run: bool = True,
        max_cards: int = 0,
        probe: bool = True,
        retry_reason: str = "",
        attempt_id: str = "",
    ) -> SubAgentRunnerResult:
        options = subagent_run_params(
            params,
            run_id=run_id,
            instruction=instruction,
            dry_run=dry_run,
            max_cards=max_cards,
            probe=probe,
            retry_reason=retry_reason,
            attempt_id=attempt_id,
        )
        return self._get_subagent_lifecycle_service().run_subagent(options)

    def _build_subagent_prompt(self, run_id, max_cards, instruction):
        return _build_subagent_prompt(self, run_id, max_cards, instruction)

    def _record_subagent_dry_run(self, run_id, active_attempt_id, prompt):
        return _record_subagent_dry_run(self, run_id, active_attempt_id, prompt)

    def _probe_subagent_channel(self, params: SubagentProbeParams):
        return _probe_subagent_channel(self, params)

    def _write_subagent_recovery_snapshot(
        self,
        run_id: str | None = None,
        *,
        params: RecoverySnapshotParams | None = None,
        user_prompt: str = "",
        response_text: str = "",
        backend: str = "",
        status: str = "",
        error_code: str = "",
        tool_calls: list[dict] | None = None,
    ) -> None:
        _write_subagent_recovery_snapshot(
            self,
            _recovery_snapshot_params(
                params,
                run_id=run_id,
                user_prompt=user_prompt,
                response_text=response_text,
                backend=backend,
                status=status,
                error_code=error_code,
                tool_calls=tool_calls,
            ),
        )

    def _handle_subagent_run_failure(self, params: SubagentRunFailureParams):
        return _handle_subagent_run_failure(self, params)

    def _finalize_subagent_run(self, params: SubagentFinalizeParams):
        return _finalize_subagent_run(self, params)

    def run_parent_planner(self, params: RunParentPlannerParams) -> ParentPlannerRecord:
        return _run_parent_planner(self, params)


def _build_subagent_prompt(agent, run_id, max_cards, instruction):
    context = agent.subagents.runner_context.write_execution_context(run_id, max_cards=max_cards)
    prompt = _build_subagent_runner_prompt(context, instruction)
    return context, prompt


def _record_subagent_dry_run(agent, run_id, active_attempt_id, prompt):
    return agent.subagents.runner_result.record_runner_result(
        RecordRunnerResultParams(
            run_id=run_id,
            attempt_id=active_attempt_id,
            dry_run=True,
            ok=True,
            message="dry-run: 已生成执行上下文和 runner prompt，未调用模型。",
            prompt=prompt,
        )
    )


def _probe_subagent_channel(agent, params: SubagentProbeParams):
    if not params.probe:
        return None
    probe_result = agent.subagents.channel_probe.probe_channel(params.run_id)
    if probe_result.channel_status != "BROKEN":
        return None
    context, prompt = agent._build_subagent_prompt(params.run_id, params.max_cards, params.instruction)
    return agent.subagents.runner_result.record_runner_result(
        RecordRunnerResultParams(
            run_id=params.run_id,
            attempt_id=params.active_attempt_id,
            dry_run=False,
            ok=False,
            message="通道健康检查为 BROKEN，未启动模型执行。",
            prompt=prompt,
            status="CHANNEL_ERROR",
            turn_end_reason="error",
            verification_status="UNVERIFIED",
            failure_type=FailureType.CHANNEL.value,
        )
    )


def _write_subagent_recovery_snapshot(agent, snapshot: RecoverySnapshotParams) -> None:
    if not bool(getattr(agent.config, "memory_hook_enabled", True)):
        return
    try:
        task = agent.subagents.load(snapshot.run_id)
    except (FileNotFoundError, TypeError):
        task = None
    write_recovery_snapshot(
        _subagent_recovery_snapshot_root(agent, task),
        params=_recovery_snapshot_input(agent, snapshot, _recovery_content_paths(task)),
    )


def _handle_subagent_run_failure(agent, params: SubagentRunFailureParams):
    failure_type = _subagent_run_failure_type(params.exc)
    error_code, error_details = _subagent_run_failure_evidence(params.exc, failure_type)
    message = _subagent_run_failure_message(params.exc, error_code, error_details)
    failed_result = agent.subagents.runner_result.record_runner_result(
        RecordRunnerResultParams(
            run_id=params.run_id,
            attempt_id=params.active_attempt_id,
            dry_run=False,
            ok=False,
            message=message,
            prompt=params.prompt,
            status="FAILED",
            turn_end_reason="error",
            verification_status="UNVERIFIED",
            failure_type=failure_type,
            error_code=error_code,
            error_details=error_details,
        )
    )
    agent._write_subagent_recovery_snapshot(
        params=RecoverySnapshotParams(
            run_id=params.run_id,
            user_prompt=params.context.goal,
            response_text=failed_result.message,
            backend="",
            status=failed_result.status,
            error_code=getattr(failed_result, "error_code", "") or failure_type,
            tool_calls=[],
        )
    )
    return failed_result


def _finalize_subagent_run(agent, params: SubagentFinalizeParams):
    runner_result = record_finalized_runner_result(
        FinalizedRunnerRecordRequest(agent, params)
    )
    write_finalized_recovery_snapshot(FinalizedRecoverySnapshotRequest(agent, params, runner_result))
    return runner_result


class SimpleAgentSubagentMixin(_SubagentLifecycleBase):
    pass


def _run_parent_planner(agent, params: RunParentPlannerParams) -> ParentPlannerRecord:
    cfg = params.capability_config or CapabilityConfig()
    state = _build_parent_planner_state(
        agent,
        cfg,
        max_runners=params.max_runners,
        limit=params.limit,
        reviewer=params.reviewer,
        note=params.note,
    )
    gate_summary = {key: int(value) for key, value in state["gate"].items() if isinstance(value, int)}

    if not state["gate"].get("needs_planner", 0):
        return _make_heartbeat_ok_record(
            agent,
            not params.execution_plan.mutate_state,
            gate_summary,
        )

    result = _execute_planner_llm(
        agent,
        PlannerLLMParams(
            state=state,
            execution_plan=params.execution_plan,
            runner_instruction=params.runner_instruction,
        ),
    )
    if result.response is None:
        return _make_planner_error_record(
            agent,
            PlannerErrorRecordParams(
                gate_summary=gate_summary,
                runner_instruction=params.runner_instruction,
                mutate_state=params.execution_plan.mutate_state,
                runtime_error=result.runtime_error,
            ),
        )
    return _build_planner_record(
        agent,
        PlannerRecordBuildParams(
            result=result.response,
            state=state,
            gate_summary=gate_summary,
            mutate_state=params.execution_plan.mutate_state,
            runner_instruction=params.runner_instruction,
        ),
    )


def _make_heartbeat_ok_record(agent, dry_run, gate_summary):
    record = agent.subagents.parent_planner.make_parent_planner_record(
        params=ParentPlannerRecordParams(
            dry_run=dry_run,
            triggered=False,
            ok=True,
            decision="HEARTBEAT_OK",
            message="planner gate 确认无 active/pending/stalled/needs-intervention 事项，允许 HEARTBEAT_OK。",
            gate_summary=gate_summary,
            summary="no work",
        ),
    )
    report = agent.subagents.parent_planner.build_parent_planner_report(
        [record],
        dry_run=dry_run,
    )
    agent.subagents.parent_planner.write_parent_planner_report(report, append_log=False)
    return record


def _execute_planner_llm(agent, params: PlannerLLMParams):
    prompt = _build_parent_planner_prompt(
        params.state,
        params=PlannerPromptParams(
            params.execution_plan,
            params.runner_instruction,
        ),
    )
    # 记忆推模式(B1):planner 决策点自动注入相关教训(软注入,失败不阻断)。
    prompt = append_planner_memory_hint(agent, params.state, prompt)
    agent.subagents.parent_planner.write_parent_planner_exchange(prompt)
    try:
        response = agent.run(
            prompt,
            save=False,
            allowed_tools=[],
            resume_context=False,
            system_prompt_override=PARENT_PLANNER_SYSTEM_PROMPT,
            context_scope="control_plane",
        )
    except Exception as exc:
        return PlannerLLMResult(
            response=None,
            runtime_error=runtime_error_report(exc, context="parent_planner.run"),
        )
    return PlannerLLMResult(response=response)


def _make_planner_error_record(agent, params: PlannerErrorRecordParams):
    record = agent.subagents.parent_planner.make_parent_planner_record(
        params=ParentPlannerRecordParams(
            dry_run=not params.mutate_state,
            triggered=True,
            ok=False,
            decision="PLANNER_ERROR",
            message="父代理 planner 调用失败",
            gate_summary=params.gate_summary,
            runner_instruction=params.runner_instruction,
            runtime_error=params.runtime_error,
            evidence_paths=[],
        ),
    )
    report = agent.subagents.parent_planner.build_parent_planner_report(
        [record],
        dry_run=not params.mutate_state,
    )
    agent.subagents.parent_planner.write_parent_planner_report(
        report,
        append_log=params.mutate_state,
    )
    return record


def _build_planner_record(agent, params: PlannerRecordBuildParams):
    prompt_path, response_path = agent.subagents.parent_planner.write_parent_planner_exchange(
        params.result.prompt,
        params.result.response,
    )
    parsed = parse_parent_planner_output(params.result.response)
    ok, decision, message, parse_error = _planner_record_status(parsed, params.state)

    record = agent.subagents.parent_planner.make_parent_planner_record(
        params=ParentPlannerRecordParams(
            dry_run=not params.mutate_state,
            triggered=True,
            ok=ok,
            decision=decision,
            message=message,
            gate_summary=params.gate_summary,
            backend=params.result.backend,
            tool_rounds=params.result.tool_rounds,
            parse_error=parse_error,
            summary=parsed.summary,
            actions=parsed.actions,
            blockers=parsed.blockers,
            risks=parsed.risks,
            notes=parsed.notes,
            runner_instruction=parsed.runner_instruction,
            suggested_max_runners=parsed.suggested_max_runners,
            prompt_path=prompt_path,
            response_path=response_path,
            evidence_paths=[prompt_path, response_path],
        ),
    )
    report = agent.subagents.parent_planner.build_parent_planner_report(
        [record],
        dry_run=not params.mutate_state,
    )
    agent.subagents.parent_planner.write_parent_planner_report(
        report,
        append_log=params.mutate_state,
    )
    return record


def _recovery_snapshot_params(
    params: RecoverySnapshotParams | None,
    *,
    run_id: str | None,
    user_prompt: str,
    response_text: str,
    backend: str,
    status: str,
    error_code: str,
    tool_calls: list[dict] | None,
) -> RecoverySnapshotParams:
    if params is not None:
        if not isinstance(params, RecoverySnapshotParams):
            raise TypeError("subagent recovery snapshot requires params: RecoverySnapshotParams")
        return params
    return RecoverySnapshotParams(
        run_id=str(run_id or ""),
        user_prompt=str(user_prompt),
        response_text=str(response_text),
        backend=str(backend),
        status=str(status),
        error_code=str(error_code),
        tool_calls=list(tool_calls or []),
    )


def _recovery_content_paths(task) -> list[str]:
    if task is None:
        return []
    return [
        task.status_file,
        task.work_log_file,
        task.runner_result_file,
        task.runner_result_json,
        task.output_json,
        task.handoff_file,
    ]


def _subagent_recovery_snapshot_root(agent, task: SubAgentTask | None) -> Path:
    raw_workspace = getattr(task, "agent_run_workspace_dir", "") if task is not None else ""
    workspace = str(raw_workspace).strip() if isinstance(raw_workspace, str | Path) else ""
    if workspace:
        return Path(workspace).expanduser().resolve(strict=False)
    return runtime_owner_root(agent)


# LLM: 子代理收尾快照与主运行归档共用 memory_archive_level 一个旋钮（原 memory_hook_archive_level 已并入）；
#   这里只组装输入，不写文件，写入由调用方的恢复快照写入器负责。
# 函数用途: 把子代理一次运行的结果、产物路径和下一步建议整理成恢复快照输入。
def _recovery_snapshot_input(
    agent,
    snapshot: RecoverySnapshotParams,
    content_paths: list[str],
):
    next_actions = [
        "先读取子代理 STATUS/WORK_LOG/RUNNER_RESULT/output.json，再判断是否可以验收或重跑。"
    ]
    return RecoverySnapshotInput(
        session_id=getattr(agent, "session_id", agent.config.agent_name),
        user_prompt=snapshot.user_prompt,
        response_text=snapshot.response_text,
        backend=snapshot.backend,
        source="subagent_run",
        request_id=f"subagent-run:{snapshot.run_id}",
        run_id=snapshot.run_id,
        task_id=snapshot.run_id,
        status=task_status_reason_code(snapshot.status) or "unknown",
        error_code=snapshot.error_code,
        tool_calls=snapshot.tool_calls,
        task_refs=[snapshot.run_id],
        content_paths=content_paths,
        next_actions=next_actions,
        archive_level=int(getattr(agent.config, "memory_archive_level", 3)),
    )


def _planner_record_status(parsed, state: dict) -> tuple[bool, str, str, str]:
    ok = parsed.found and parsed.ok
    decision = parsed.decision or "PARSE_ERROR"
    message = parsed.summary or "父代理 planner 已完成完整 LLM turn。"
    parse_error = parsed.parse_error
    if not parsed.found:
        return (
            False,
            "PARSE_ERROR",
            "父代理 planner 有模型回复，但缺少结构化结果，不能当作 OK。",
            "缺少 [PARENT_PLANNER_RESULT] 结构化结果块。",
        )
    if parsed.decision == "HEARTBEAT_OK" and state["gate"].get("needs_planner", 0):
        return (
            False,
            decision,
            "状态快照仍有待处理事项，planner 只返回了 HEARTBEAT_OK；请给出推进建议。",
            parse_error or "planner_empty_heartbeat_with_pending_work",
        )
    return ok, decision, message, parse_error


# LLM: 只按异常类型和结构化错误码分：宿主停机准入拒绝、供应超时、额度用完、供应瞬时、空响应，其余记 RUNNER_ERROR；不读异常正文。
#   停机准入拒绝（含显式 __cause__ 链里的，见 contracts.model_call_ledger.find_model_call_admission_error）最先判，记成
#   MODEL_CALL_ADMISSION_CLOSED：它随结果和恢复快照的 error_code 落盘，不进自动重跑名单，不能被兜底成可重跑的 runner_error。
#   额度用完只读会话层唯一判定 conversation.compact_guard.is_provider_quota_failure，含大线程压缩调用撞额度的
#   ConversationCompactError 包装，与唤醒、车道、策略失败账、毒丸同口径（懒导入，避免 agent_core 初始化时拉起会话层）。
#   改动时联测 test_provider_transient_auto_resume 的子代理额度用例与 test_subagent_compact_recovery。
#   定时副作用准入拒绝是来源已暂停/撤销或无法核验的业务事实，原样重跑只会再被拒：记 STATUS_FAILED，不进自动重跑名单。
# 函数用途: 给失败的子代理 run 选失败类型，决定它按额度不足、超时、临时故障还是程序错误收尾。
def _subagent_run_failure_type(exc: BaseException) -> str:
    from ..contracts.model_call_ledger import find_model_call_admission_error
    from ..conversation.compact_guard import is_provider_quota_failure
    from ..scheduler.effect_scope import SchedulerEffectRejected

    if isinstance(exc, SchedulerEffectRejected):
        return FailureType.STATUS_FAILED.value
    if find_model_call_admission_error(exc) is not None:
        return FailureType.MODEL_CALL_ADMISSION_CLOSED.value
    if is_provider_timeout_error(exc):
        return FailureType.PROVIDER_TIMEOUT.value
    if is_provider_quota_failure(exc):
        return FailureType.PROVIDER_QUOTA_EXHAUSTED.value
    if is_provider_transient_error(exc):
        return FailureType.TRANSIENT_ERROR.value
    if is_empty_provider_response_error(exc):
        return FailureType.MODEL_EMPTY_RESPONSE.value
    return FailureType.RUNNER_ERROR.value


def _subagent_run_failure_evidence(exc: BaseException, failure_type: str = "") -> tuple[str, dict[str, object]]:
    """保留已知空响应的协议证据，不把采样内的零工具调用扩大成整轮零副作用。"""
    from ..scheduler.effect_scope import SchedulerEffectRejected

    if isinstance(exc, SchedulerEffectRejected):
        return _scheduler_effect_rejection_evidence(exc)
    if not is_empty_provider_response_error(exc):
        return _provider_request_failure_evidence(exc, failure_type)

    details = exc.details if isinstance(exc.details, dict) else {}
    attempts = details.get("attempts")
    # 采样次数由 model_empty_response_repair_count 封顶（首次+纠正次数）；逐次保留，不截成旧的两次。
    samples = attempts if isinstance(attempts, list) and attempts else [details]
    sampling_attempts = []
    for sample in samples:
        if not isinstance(sample, dict):
            continue
        facts: dict[str, object] = {}
        if sample.get("response_shape") == "empty_final":
            facts["response_shape"] = "empty_final"
        if type(sample.get("stream_end_frame")) is bool:
            facts["stream_end_frame"] = sample["stream_end_frame"]
        for key in ("text_chars", "tool_use_count"):
            if type(sample.get(key)) is int and sample[key] >= 0:
                facts[key] = sample[key]
        if facts:
            sampling_attempts.append(facts)
    return exc.error_code, {
        "phase": "provider_response",
        "effect_scope": "provider_response_tools",
        "effect_outcome": "not_started",
        "sampling_attempts": sampling_attempts,
        "next_action": "先核对 checkpoint 和已有工具结果，再从已保存的进度继续。若持续返回空响应，可切换模型或缩小单轮范围。",
    }


# LLM: 定时副作用准入在模型请求发出前拒绝：错误码由宿主类型给出、原样落盘；下一步取错误合同登记的恢复提示，不另写文案。
# 函数用途: 给定时来源未准许开始的子代理模型调用生成结构化错误码与三要素证据。
def _scheduler_effect_rejection_evidence(exc: BaseException) -> tuple[str, dict[str, object]]:
    from ..contracts.errors import error_contract

    error_code = str(getattr(exc, "error_code", "") or "")
    return error_code, {
        "phase": "scheduler_effect_admission",
        "cause": {"error_type": type(exc).__name__, "label": "定时来源未准许开始"},
        "effect_scope": "provider_request_tools",
        "effect_outcome": "not_started",
        "next_action": error_contract(error_code).recovery_hint,
    }


# LLM: 只认 typed 模型供应异常（或会话层已判成额度用完的包装）；程序错误仍走原 runner_error 文案，不冒充供应故障。
#   错误码：异常自带的 error_code（额度/窗口/配置/排队/到总时长上限等）是权威，原样保留；用量限流用已登记的
#   PROVIDER_REJECTION_RATE_LIMITED；其余与 Gateway 共用 fallback_error_code（PROVIDER_TIMEOUT / TRANSIENT_ERROR）。
#   cause 只放结构化事实（类型、HTTP 状态、超时阶段、重试次数与耗时），不复制供应商正文，正文仍只在模型调用账本。
#   失败的这次模型调用没有被采纳的回复，所以本次采样的工具一个都没执行（effect_outcome=not_started）；
#   此前已完成的工具与 checkpoint 不受影响。
# 函数用途: 给子代理的模型供应失败生成结构化错误码与三要素证据（原因、副作用状态、下一步）。
def _provider_request_failure_evidence(exc: BaseException, failure_type: str) -> tuple[str, dict[str, object]]:
    quota = failure_type == FailureType.PROVIDER_QUOTA_EXHAUSTED.value
    if not quota and not isinstance(exc, (ProviderRecoverableError, ProviderConfigurationError)):
        return "", {}
    own_code = str(getattr(exc, "error_code", "") or "").strip()
    if own_code:
        error_code = own_code
    elif quota:
        error_code = "PROVIDER_QUOTA_EXHAUSTED"
    elif is_provider_usage_limit_error(exc):
        error_code = "PROVIDER_REJECTION_RATE_LIMITED"
    else:
        error_code = fallback_error_code(exc)
    cause: dict[str, object] = {"error_type": type(exc).__name__, "label": provider_error_label(exc)}
    http_status = provider_error_http_status(exc)
    if http_status is None and type(getattr(exc, "last_http_status", None)) is int:
        http_status = exc.last_http_status
    if http_status is not None:
        cause["http_status"] = http_status
    stage = getattr(exc, "stage", "")
    if isinstance(stage, str) and stage:
        cause["timeout_stage"] = stage
    for key, target in (("attempts", "provider_attempts"), ("elapsed_seconds", "elapsed_seconds"),
                        ("retry_budget_seconds", "retry_budget_seconds")):
        value = getattr(exc, key, None)
        if type(value) in (int, float) and value > 0:
            cause[target] = value
    if getattr(exc, "provider_retry_eligible", None) is False:
        cause["provider_retry_eligible"] = False
    return error_code, {
        "phase": "provider_request",
        "cause": cause,
        "effect_scope": "provider_request_tools",
        "effect_outcome": "not_started",
        "next_action": _provider_failure_next_action(error_code, failure_type),
    }


# LLM: 下一步只按结构化错误码与失败类型选；供应类失败（瞬断/超时/限流）由监督在部署的同 run 重派上限内自动重派。
# 函数用途: 为子代理模型供应失败给出可执行的中文下一步。
def _provider_failure_next_action(error_code: str, failure_type: str) -> str:
    from ..subagents.models import PROVIDER_SUPPLY_FAILURE_TYPES

    if error_code == "PROVIDER_QUOTA_EXHAUSTED" or failure_type == FailureType.PROVIDER_QUOTA_EXHAUSTED.value:
        return "不要用同一凭据原地重试：补充额度或切换已配置的可用模型后，由直属父级显式重派。"
    if error_code == "MODEL_CONTEXT_WINDOW_EXCEEDED":
        return "先压缩历史或拆小任务范围再重派，不要原样重发整段上下文。"
    if failure_type in PROVIDER_SUPPLY_FAILURE_TYPES:
        return ("供应恢复后系统会在同 run 重派上限（provider_transient_redispatch_limit）内自动重派；"
                "直属父级也可稍后显式重派或改用其它模型，不要立即原样连打。")
    return "核对模型配置、网络与请求参数后，由直属父级重派或改用其它模型；不要原样重放同一请求。"


# LLM: 三要素：错误码 + 具体原因，副作用状态，下一步；只拼结构化事实，不夹带供应商原始正文或 JSON。
# 函数用途: 生成子代理失败结果的主文案；未识别的程序错误保留原 runner 文案。
def _subagent_run_failure_message(exc: BaseException, error_code: str, error_details: dict[str, object]) -> str:
    if not error_code:
        return f"runner 执行失败: {exc}"
    if is_empty_provider_response_error(exc):
        return f"{error_code}：模型接口返回空响应，该次采样未触发工具执行。{error_details['next_action']}"
    cause = error_details.get("cause")
    cause = cause if isinstance(cause, dict) else {}
    facts = []
    if "http_status" in cause:
        facts.append(f"HTTP {cause['http_status']}")
    if cause.get("timeout_stage"):
        facts.append(f"阶段 {cause['timeout_stage']}")
    label = str(cause.get("label") or provider_error_label(exc))
    reason = f"{label}（{'，'.join(facts)}）" if facts else label
    attempts = cause.get("provider_attempts")
    if type(attempts) is int and attempts > 1:
        reason += f"，自动重试共 {attempts} 次"
        if type(cause.get("elapsed_seconds")) in (int, float):
            reason += f"、耗时 {cause['elapsed_seconds']:g}s"
        reason += " 后停止"
    return (f"{error_code}：{reason}；本次模型调用未执行任何工具，此前已完成的工具结果与 checkpoint 均已保留。"
            f"{error_details['next_action']}")
