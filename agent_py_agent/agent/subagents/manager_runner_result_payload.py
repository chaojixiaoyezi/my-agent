# LLM: runner 状态写回与结果载荷共用宿主结束协议；显式 reason 须传至失败分类，联测自然让出、异常和恢复。
# 模块用途: 组装子代理本轮状态和持久结果，不从模型正文推断成功、失败或继续。
"""Helpers for applying runner status and assembling runner result payloads."""

from __future__ import annotations

from dataclasses import dataclass, field

from ..turn_end import infer_turn_end_reason
from .lesson_ledger import LessonLedgerReport
from .models import (
    SUBAGENT_FAILURE_STATUSES,
    SubAgentParsedOutput,
    SubAgentTask,
    TaskStatus,
    task_status_in,
)
from .result_contexts import OutputPayloadContext
from .result_processors import _build_output_payload
from .runner_result_state import RunnerResultFieldParams, apply_runner_result_fields


# LLM: runner 结果写回的唯一参数包；新增字段必须带默认值，调用方按关键字构造；收口事实只来自 finalize 的结构化复算。
# 类用途: 把一次子代理 runner 结果写回所需的结构化字段捆在一起，避免长参数列表。
@dataclass
class RecordRunnerResultParams:
    """Parameters for record_runner_result (18 fields replacing 18 positional params)."""

    run_id: str
    dry_run: bool
    ok: bool
    message: str
    attempt_id: str = ""
    prompt: str = ""
    response: str = ""
    backend: str = ""
    tool_rounds: int = 0
    status: str = ""
    turn_end_reason: str = ""
    verification_status: str = ""
    failure_type: str = ""
    structured_output: SubAgentParsedOutput | None = None
    actual_tools: list[str] | None = None
    # 系统级工具失败账本(A1):来自 archive_tool_calls 的 ok=False 摘要。
    # None=本轮拿不到系统数据(超时/worker 异常),[]=系统确认零工具失败。
    tool_failures: list[dict[str, str]] | None = None
    # 本 attempt 因授权阶段同码连续失败收口时的结构化事实(原因码/工具/错误码/次数/参数名);None=未收口。
    tool_failure_halt: dict[str, object] | None = None
    # 执行器已退出（宿主证实、没有业务结果）时宿主附给直属父级的接替提示；None=不是这种收口或开关关闭。只属于这一份结果。
    takeover_hint: dict[str, object] | None = None
    structured_repair_attempted: bool = False
    structured_repair_ok: bool = False
    structured_repair_error: str = ""
    error_code: str = ""
    error_details: dict[str, object] = field(default_factory=dict)
    # Gateway 孤儿回收在创建锁内读到的运行账终态（done/failed/cancelled）；非空时 run 级收口只核对这一终态、
    #   不改写运行账，父级交付照常进行。普通 runner 结果保持空串，原终态冲突判定不变。
    observed_run_status: str = ""


@dataclass
class BuildAndPersistContext:
    """Bundle for _build_and_persist_result to reduce parameter count."""

    task: SubAgentTask
    params: RecordRunnerResultParams
    final_ok: bool
    final_message: str
    parsed: SubAgentParsedOutput
    output_payload: dict
    structured_evidence_count: int
    structured_request_count: int
    artifacts: list
    evidence_packets: list
    findings: list
    tests: list
    patches: list
    lessons: list
    blockers: list
    next_actions: list
    now: float


@dataclass
class _ApplyStatusParams:
    """Bundle for _apply_status_and_build_payload to reduce parameter count."""

    task: SubAgentTask
    parsed: SubAgentParsedOutput
    structured_evidence_count: int
    structured_request_count: int
    created_request_ids: list[str]
    structured_repair_attempted: bool
    structured_repair_ok: bool
    structured_repair_error: str
    actual_tools: list[str] | None
    ignored_tools: list[str]
    ignored_skills: list[str]
    artifacts: list
    evidence_packets: list
    findings: list
    tests: list
    patches: list
    lessons: list
    next_actions: list
    turn_end_reason: str


# LLM: lessons 是结构化输出与 lesson 账本合并去重后的最终列表；lesson_ledger 保留账本读回报告，
#   候选记录据它为账本经验挂结构化来源。两者只由 runner_result_service 写入。
# 类用途: 打包一次结果提取得到的工具、证据、产物、经验等字段，供状态写回与副作用复用。
@dataclass
class _ExtractedOutput:
    """Bundle for _extract_parsed_output result tuple."""

    parsed: SubAgentParsedOutput
    ignored_tools: list[str] = field(default_factory=list)
    ignored_skills: list[str] = field(default_factory=list)
    structured_evidence_count: int = 0
    structured_request_count: int = 0
    created_request_ids: list[str] = field(default_factory=list)
    artifacts: list = field(default_factory=list)
    evidence_packets: list = field(default_factory=list)
    findings: list = field(default_factory=list)
    tests: list = field(default_factory=list)
    patches: list = field(default_factory=list)
    lessons: list = field(default_factory=list)
    next_actions: list = field(default_factory=list)
    lesson_ledger: LessonLedgerReport = field(default_factory=LessonLedgerReport)


def _runner_compute_blockers(status, parsed, message):
    """Compute blockers list based on task state."""
    if task_status_in(status, SUBAGENT_FAILURE_STATUSES):
        return [parsed.blocked_reason or message]
    return []


# LLM: 显式宿主 reason 参与失败分类，推断值仅沿原载荷协议；先落状态再组装，授权阻塞仍优先，联测等待和错误写回。
# 函数用途: 把本轮结束事实交给任务状态写回，再组装持久结果；正常让出不能被未完成布尔误当失败。
def apply_status_and_build_payload(
    params: RecordRunnerResultParams,
    extracted: _ApplyStatusParams,
    now: float,
) -> tuple[dict, BuildAndPersistContext]:
    """Apply host-owned turn outcome to task state and build its payload."""
    result_meta = {
        "ok": params.ok,
        "message": params.message,
        "response": params.response,
        "dry_run": params.dry_run,
    }
    status_context = {
        "status": params.status,
        "verification_status": params.verification_status,
        "failure_type": params.failure_type,
        "turn_end_reason": params.turn_end_reason,
        "actual_tools": list(params.actual_tools or []),
    }
    turn_end_reason = infer_turn_end_reason(
        explicit=params.turn_end_reason,
        runtime_status=_runtime_status_from_runner_result(params),
    )
    apply_runner_result_fields(
        RunnerResultFieldParams(extracted.task, result_meta, status_context, extracted.parsed, now)
    )
    if not params.dry_run:
        extracted.task.error_code = params.error_code
        extracted.task.error_details = dict(params.error_details)
    turn_end_reason = _effective_turn_end_reason(extracted.task, turn_end_reason)
    extracted.task.turn_end_reason = turn_end_reason
    extracted.turn_end_reason = turn_end_reason
    params.turn_end_reason = turn_end_reason
    final_ok = result_meta["ok"]
    final_message = result_meta["message"]
    blockers = _runner_compute_blockers(extracted.task.status, extracted.parsed, final_message)
    # 仅传递已有运行阻塞（权限、通道、工具错误）；不在这里生成质量验收 blocker。
    for blocker in getattr(extracted.task, "blockers", []) or []:
        if blocker not in blockers:
            blockers.append(blocker)
    output_context = OutputPayloadContext(
        task=extracted.task,
        dry_run=params.dry_run,
        ok=final_ok,
        message=final_message,
        backend=params.backend,
        tool_rounds=params.tool_rounds,
        parsed=extracted.parsed,
        actual_tools=extracted.actual_tools,
        structured_evidence_count=extracted.structured_evidence_count,
        structured_request_count=extracted.structured_request_count,
        created_request_ids=extracted.created_request_ids,
        ignored_tools=extracted.ignored_tools,
        ignored_skills=extracted.ignored_skills,
        artifacts=extracted.artifacts,
        evidence_packets=extracted.evidence_packets,
        findings=extracted.findings,
        tests=extracted.tests,
        patches=extracted.patches,
        lessons=extracted.lessons,
        blockers=blockers,
        next_actions=extracted.next_actions,
        turn_end_reason=extracted.turn_end_reason,
        structured_repair_attempted=extracted.structured_repair_attempted,
        structured_repair_ok=extracted.structured_repair_ok,
        structured_repair_error=extracted.structured_repair_error,
        now=now,
    )
    output_payload = _build_output_payload(output_context)
    persist_context = BuildAndPersistContext(
        task=extracted.task,
        params=RecordRunnerResultParams(
            run_id=extracted.task.id,
            dry_run=params.dry_run,
            ok=final_ok,
            message=final_message,
        ),
        final_ok=final_ok,
        final_message=final_message,
        parsed=extracted.parsed,
        output_payload=output_payload,
        structured_evidence_count=extracted.structured_evidence_count,
        structured_request_count=extracted.structured_request_count,
        artifacts=extracted.artifacts,
        evidence_packets=extracted.evidence_packets,
        findings=extracted.findings,
        tests=extracted.tests,
        patches=extracted.patches,
        lessons=extracted.lessons,
        blockers=blockers,
        next_actions=extracted.next_actions,
        now=now,
    )
    return output_payload, persist_context


def _runtime_status_from_runner_result(params: RecordRunnerResultParams) -> str:
    """Map the existing runner status to turn-end runtime facts without reading prose."""

    status = str(params.status or "").strip().upper()
    if status == TaskStatus.BLOCKED.value:
        return "blocked"
    if status in {TaskStatus.CANCELLED.value, TaskStatus.ABANDONED.value}:
        return "cancelled"
    if status in {
        TaskStatus.FAILED.value,
        TaskStatus.TIMEOUT.value,
        TaskStatus.CHANNEL_ERROR.value,
    }:
        return "error"
    return "ok" if params.ok else "interrupted"


# LLM: An OPEN capability request is host-owned lifecycle state. Projecting it
# as blocked corrects only the turn reason; it does not inspect or grade output.
# 函数用途: 防止通用 provider completed 覆盖已落盘的待授权阻塞。
def _effective_turn_end_reason(task: object, inferred: str) -> str:
    if (
        str(getattr(task, "status", "") or "").strip() == TaskStatus.BLOCKED.value
        and str(getattr(task, "failure_type", "") or "").strip() == "capability_request"
    ):
        return "blocked"
    return inferred
