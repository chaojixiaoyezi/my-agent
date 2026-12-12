
# LLM: Capability route records project semantic matches into typed GRANT/GAP facts. Owner path
# boundaries are resolved before any grant and remain visible in structured report fields.
# 模块用途: 生成、持久化和展示子代理能力路由的授权或缺口记录。
from __future__ import annotations

import hashlib
import json
import logging
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from ..common.json_io import (
    append_private_jsonl_records,
    append_private_text,
    write_private_text_file_atomic,
)
from ..common.owner_memory import (
    CHILD_MEMORY_PARENT_NOTICE,
    CHILD_MEMORY_REFUSAL,
    CHILD_MEMORY_WRITE_DENIED,
)
from ..contracts.protocol_status import SUBAGENT_HANDLED_TERMINAL_STATUSES
from ..runtime_errors import runtime_error_report
from .capability_scope import (
    CapabilityPathScopeDecision,
    escalation_chain,
    gap_attempted_tools,
    request_scope_snapshot,
    resolve_capability_scope_path,
    scoped_constraints,
    scoped_grant_params,
)
from .model_capabilities import capability_request_requires_parent_resolution
from .models import TaskStatus, VerificationStatus, task_status_in
from .policies import _route_card_payload
from .rendering import render_capability_route_markdown
from .reports import CapabilityRouteRecord, CapabilityRouteReport
from .runner_session_liveness import has_fresh_runner_session
from .services.indexing.records import IndexReportParams
from .services.lifecycle import RecordCapabilityGapParams, RecordCapabilityRedirectParams
from .task_control import task_control_blocks_execution
from .utils import _merge_list, _new_id

if TYPE_CHECKING:
    from agent_py_agent.agent.capability import CapabilitySearchHit

    from .models import CapabilityGrant, CapabilityRequest, SubAgentTask

_LOGGER = logging.getLogger(__name__)


@dataclass
class WouldGrantRecordParams:

    task: SubAgentTask
    request: CapabilityRequest
    query: str
    hits: list[CapabilitySearchHit]
    granted_skills: list[str]
    granted_tools: list[str]
    selected_cards: list[dict[str, str]]
    reasons: list[str]
    created_at: float | None = None


@dataclass(frozen=True)
class RouteCapabilityGrantParams:
    task: SubAgentTask
    request: CapabilityRequest
    query: str
    hits: list[CapabilitySearchHit]
    selected_hits: list[CapabilitySearchHit]
    granted_skills: list[str]
    granted_tools: list[str]
    selected_cards: list[dict[str, str]]
    reasons: list[str]
    grant: CapabilityGrant


@dataclass(frozen=True)
class RouteCapabilityApplyParams:
    task: SubAgentTask
    request: CapabilityRequest
    query: str
    hits: list[CapabilitySearchHit]
    selected_hits: list[CapabilitySearchHit]
    granted_skills: list[str]
    granted_tools: list[str]
    selected_cards: list[dict[str, str]]
    reasons: list[str]


@dataclass(frozen=True)
class CapabilityNoHitsParams:
    task: SubAgentTask
    request: CapabilityRequest
    query: str
    hits: list[CapabilitySearchHit]
    apply: bool


# LLM: This bundle carries an already computed owner-wall decision into the record builder; it must
# never accept free-form authorization text as a substitute.
# 类用途: 封装一条越过用户目录边界的能力申请及其路由上下文。
@dataclass(frozen=True)
class CapabilityOwnerScopeGapParams:
    """Owner-wall rejection inputs for one capability request."""

    task: SubAgentTask
    request: CapabilityRequest
    query: str
    hits: list[CapabilitySearchHit]
    decision: CapabilityPathScopeDecision
    apply: bool


@dataclass(frozen=True)
class WouldCapabilityGrantParams:
    task: SubAgentTask
    request: CapabilityRequest
    query: str
    hits: list[CapabilitySearchHit]
    granted_skills: list[str]
    granted_tools: list[str]
    selected_cards: list[dict[str, str]]
    reasons: list[str]


@dataclass(frozen=True)
class ExistingCapabilityGrantParams:
    task: SubAgentTask
    request: CapabilityRequest
    query: str
    hits: list[CapabilitySearchHit]
    apply: bool
    grant: object


def extract_selected_hits_data(
    selected_hits: list[CapabilitySearchHit],
) -> tuple[list[dict[str, str]], list[str], list[str], list[str]]:
    """Extract cards, skills, tools, and reasons from selected hits."""
    selected_cards = [_route_card_payload(hit) for hit in selected_hits]
    granted_skills = [
        str(hit.card.metadata.get("stable_id") or hit.card.name)
        for hit in selected_hits
        if hit.card.kind == "skill"
    ]
    granted_tools = [hit.card.name for hit in selected_hits if hit.card.kind == "tool"]
    reasons = _merge_list([], [reason for hit in selected_hits for reason in hit.reasons])
    return selected_cards, granted_skills, granted_tools, reasons


def build_would_gap_record(
    task: SubAgentTask,
    request: CapabilityRequest,
    *,
    query: str,
    hits: list[CapabilitySearchHit],
    created_at: float | None = None,
) -> CapabilityRouteRecord:
    """Build a dry-run WOULD_GAP route record."""
    return CapabilityRouteRecord(
        id=_new_id("route"),
        run_id=task.id,
        request_id=request.id,
        status="WOULD_GAP",
        dry_run=True,
        query=query,
        candidate_count=len(hits),
        request_scope=request_scope_snapshot(request),
        message="未找到足够可信的 skill/tool card；apply 时会记录 capability gap。",
        created_at=created_at or time.time(),
    )


def record_capability_route_gap(
    manager,
    task: SubAgentTask,
    request: CapabilityRequest,
    *,
    query: str,
    hits: list[CapabilitySearchHit],
    created_at: float | None = None,
) -> CapabilityRouteRecord:
    """Record a capability gap and build the applied GAP route record."""
    gap = manager.lifecycle.record_capability_gap(
        task.id,
        RecordCapabilityGapParams(
            missing_capability=request.needed_capability,
            why_failed="CapabilityRouter 没有找到匹配的 skill/tool card。",
            request_id=request.id,
            gap_type=request.capability_type,
            attempted_tools=gap_attempted_tools(request),
            needed_outputs=[request.expected_output] if request.expected_output else [],
            requested_scope=request_scope_snapshot(request),
            constraints=scoped_constraints(request),
            escalation_chain=escalation_chain(task, request),
            next_record_refs=[f"capability_request:{request.id}"],
        ),
    )
    return CapabilityRouteRecord(
        id=_new_id("route"),
        run_id=task.id,
        request_id=request.id,
        status="GAP",
        dry_run=False,
        query=query,
        candidate_count=len(hits),
        request_scope=request_scope_snapshot(request),
        grant_scope={
            "grant_type": request.capability_type,
            "constraints": scoped_constraints(request),
            "requested_scope": request_scope_snapshot(request),
        },
        gap_id=gap.id,
        message="未找到足够可信的 skill/tool card，已记录 capability gap。",
        created_at=created_at or time.time(),
    )


# LLM: 语义无命中仍记真实 OPEN 能力缺口（继续升级给能力负责人），但同一终态合同必须通知：
#   子代理消息箱写明"未授权，调整方案或交付部分"，父级会话收到 gap observation + wake；
#   OPEN 缺口仍阻塞派发，续跑回执如实报 open_capability_gap，不伪造排队。
# 函数用途: 无匹配能力时记录缺口（apply）或生成 WOULD_GAP 预演记录，并发出终态通知。
def route_capability_no_hits(manager, params: CapabilityNoHitsParams) -> CapabilityRouteRecord:
    now = time.time()
    if not params.apply:
        return build_would_gap_record(params.task, params.request, query=params.query, hits=params.hits, created_at=now)
    record = record_capability_route_gap(
        manager,
        params.task,
        params.request,
        query=params.query,
        hits=params.hits,
        created_at=now,
    )
    notify_terminal_capability_outcome(
        manager, params.task, outcome="gap", request_ids=[params.request.id],
        reason="CAPABILITY_ROUTE_NO_MATCH", needed=params.request.needed_capability,
    )
    return record


# LLM: owner 上界的路径裁决先于暂存推导；有委托范围记录时沿 DelegationDecision.refusal 给出准确
#   暂存位置，否则只指向子代理自己的 task_dir/output。结果只用于提示，不授予任何目录。
# 函数用途: 为越过 owner 上界的申请目录计算暂存重定向字段。
def _owner_scope_staging(manager, task: SubAgentTask, rejected: list[str]) -> dict[str, object]:
    from ..path_access_policy import delegable_path_decision, recorded_delegable_scope

    code = "CAPABILITY_PATH_OUTSIDE_OWNER_SCOPE"
    first = rejected[0] if rejected else ""
    target = resolve_capability_scope_path(manager, task, first) if first else None
    scope = recorded_delegable_scope(getattr(task, "delegable_scope_record", None))
    task_dir = str(getattr(task, "task_dir", "") or "").strip()
    if target is not None and scope is not None and task_dir:
        decision = delegable_path_decision(scope, target, purpose="grant")
        if not decision.allowed:
            return {**decision.refusal(target, task_dir=Path(task_dir)), "code": code}
    return default_capability_staging(task, target if target is not None else first, code=code)


# LLM: An owner-wall violation is an objective typed GAP, not a semantic no-hit and never a grant.
# Applying it closes the exact OPEN request as GAP and records the capgap already resolved as
# structural_boundary (audit kept, no dispatch block); the child is notified with staging guidance
# through the shared terminal contract, never with a grant wake or any added root/tool.
# 函数用途: 把越过用户目录边界的能力申请记成结构边界缺口，并通知子代理改走暂存续跑。
def route_capability_owner_scope_gap(
    manager,
    params: CapabilityOwnerScopeGapParams,
) -> CapabilityRouteRecord:
    now = time.time()
    rejected = list(params.decision.rejected_paths)
    constraints = scoped_constraints(params.request)
    constraints.update(
        {
            "route_rejection_code": "CAPABILITY_PATH_OUTSIDE_OWNER_SCOPE",
            "owner_scope_root": params.decision.owner_scope_root,
            "rejected_path_scope": ",".join(rejected),
        }
    )
    request_scope = request_scope_snapshot(params.request)
    request_scope["scope_resolution"] = {
        "status": "rejected",
        "error_code": "CAPABILITY_PATH_OUTSIDE_OWNER_SCOPE",
        "owner_scope_root": params.decision.owner_scope_root,
        "rejected_paths": rejected,
    }
    if not params.apply:
        return CapabilityRouteRecord(
            id=_new_id("route"),
            run_id=params.task.id,
            request_id=params.request.id,
            status="WOULD_GAP",
            dry_run=True,
            query=params.query,
            candidate_count=len(params.hits),
            reasons=["CAPABILITY_PATH_OUTSIDE_OWNER_SCOPE"],
            request_scope=request_scope,
            grant_scope={"constraints": constraints},
            message="申请目录越过当前 owner 权限上界；apply 时会记录结构边界缺口，不会授权，只通知子代理改走暂存。",
            created_at=now,
        )
    staging = _owner_scope_staging(manager, params.task, rejected)
    gap = manager.lifecycle.record_capability_gap(
        params.task.id,
        RecordCapabilityGapParams(
            missing_capability=params.request.needed_capability,
            why_failed="CAPABILITY_PATH_OUTSIDE_OWNER_SCOPE：申请目录越过当前 owner 权限上界。",
            request_id=params.request.id,
            gap_type=params.request.capability_type,
            attempted_tools=gap_attempted_tools(params.request),
            needed_outputs=[params.request.expected_output] if params.request.expected_output else [],
            requested_scope=request_scope,
            constraints=constraints,
            escalation_chain=escalation_chain(params.task, params.request),
            next_record_refs=[f"capability_request:{params.request.id}"],
            resolution_kind="structural_boundary",
        ),
    )
    notify_terminal_capability_outcome(
        manager, params.task, outcome="gap", request_ids=[params.request.id], staging=staging,
        reason="CAPABILITY_PATH_OUTSIDE_OWNER_SCOPE", needed=params.request.needed_capability,
    )
    return CapabilityRouteRecord(
        id=_new_id("route"),
        run_id=params.task.id,
        request_id=params.request.id,
        status="GAP",
        dry_run=False,
        query=params.query,
        candidate_count=len(params.hits),
        reasons=["CAPABILITY_PATH_OUTSIDE_OWNER_SCOPE"],
        request_scope=request_scope,
        grant_scope={"constraints": constraints, "staging": capability_staging_facts(staging)},
        gap_id=gap.id,
        message="申请目录越过当前 owner 权限上界，未授权；已记录结构边界缺口并通知子代理改写暂存目录续跑。",
        created_at=now,
    )


def build_would_grant_record(params: WouldGrantRecordParams) -> CapabilityRouteRecord:
    """Build a dry-run WOULD_GRANT route record."""
    return CapabilityRouteRecord(
        id=_new_id("route"),
        run_id=params.task.id,
        request_id=params.request.id,
        status="WOULD_GRANT",
        dry_run=True,
        query=params.query,
        candidate_count=len(params.hits),
        granted_skills=params.granted_skills,
        granted_tools=params.granted_tools,
        selected_cards=params.selected_cards,
        reasons=params.reasons,
        request_scope=request_scope_snapshot(params.request),
        grant_scope={
            "grant_type": params.request.capability_type,
            "constraints": scoped_constraints(params.request),
            "requested_scope": request_scope_snapshot(params.request),
        },
        message="找到候选能力；apply 时会生成 capability grant。",
        created_at=params.created_at or time.time(),
    )


def route_would_capability_grant(params: WouldCapabilityGrantParams) -> CapabilityRouteRecord:
    return build_would_grant_record(
        WouldGrantRecordParams(
            task=params.task,
            request=params.request,
            query=params.query,
            hits=params.hits,
            granted_skills=params.granted_skills,
            granted_tools=params.granted_tools,
            selected_cards=params.selected_cards,
            reasons=params.reasons,
            created_at=time.time(),
        )
    )


# LLM: Reusing an existing capability still creates/returns an exact grant bound to the current
# request through the atomic lifecycle reducer; a detached status-only save is forbidden.
# 函数用途: 用已有受控授权覆盖当前申请，并原子结清申请后生成路由记录。
def route_existing_capability_grant(manager, params: ExistingCapabilityGrantParams) -> CapabilityRouteRecord:
    reasons = ["已有 controlled_exec grant；删除命令应通过 task_trash 处理，不进入 shell 白名单。"]
    granted_skills = list(getattr(params.grant, "skills", []) or [])
    granted_tools = list(getattr(params.grant, "tools", []) or [])
    selected_cards = list(getattr(params.grant, "capability_cards", []) or [])
    if not params.apply:
        return route_would_capability_grant(
            WouldCapabilityGrantParams(
                task=params.task,
                request=params.request,
                query=params.query,
                hits=params.hits,
                granted_skills=granted_skills,
                granted_tools=granted_tools,
                selected_cards=selected_cards,
                reasons=reasons,
            )
        )
    grant = manager.lifecycle.resolve_request_with_existing_grant(
        params.task.id,
        params.request.id,
        str(getattr(params.grant, "id", "") or ""),
    )
    routed_task = manager.load(params.task.id)
    manager.actions._append_task_work_log(
        routed_task,
        f"capability_route: request {params.request.id} 由已有 grant {params.grant.id} 覆盖，删除命令走 task_trash。",
    )
    return _route_capability_grant(
        params=RouteCapabilityGrantParams(
            task=params.task,
            request=params.request,
            query=params.query,
            hits=params.hits,
            selected_hits=[],
            granted_skills=granted_skills,
            granted_tools=granted_tools,
            selected_cards=selected_cards,
            reasons=reasons,
            grant=grant,
        )
    )


# LLM: A new routed grant is committed by the same atomic lifecycle reducer that resolves the
# request; do not add a second request-status save after this call.
# 函数用途: 把路由命中的工具和技能原子授权给当前申请，并生成可审计路由结果。
def route_capability_apply(manager, params: RouteCapabilityApplyParams) -> CapabilityRouteRecord:
    grant = manager.lifecycle.record_capability_grant(
        params.task.id,
        scoped_grant_params(
            params.request,
            routed_skills=params.granted_skills,
            routed_tools=params.granted_tools,
            selected_cards=params.selected_cards,
            hit_count=len(params.selected_hits),
        ),
    )
    routed_task = manager.load(params.task.id)
    manager.actions._append_task_work_log(
        routed_task,
        f"capability_route: request {params.request.id} 已生成 grant {grant.id}，"
        f"skills={','.join(params.granted_skills) or 'none'} "
        f"tools={','.join(params.granted_tools) or 'none'}。",
    )
    return _route_capability_grant(
        params=RouteCapabilityGrantParams(
            task=params.task,
            request=params.request,
            query=params.query,
            hits=params.hits,
            selected_hits=params.selected_hits,
            granted_skills=params.granted_skills,
            granted_tools=params.granted_tools,
            selected_cards=params.selected_cards,
            reasons=params.reasons,
            grant=grant,
        )
    )


def _route_capability_grant(*, params: RouteCapabilityGrantParams) -> CapabilityRouteRecord:
    grant = params.grant
    return CapabilityRouteRecord(
        id=_new_id("route"),
        run_id=params.task.id,
        request_id=params.request.id,
        status="GRANTED",
        dry_run=False,
        query=params.query,
        candidate_count=len(params.hits),
        granted_skills=params.granted_skills,
        granted_tools=params.granted_tools,
        selected_cards=params.selected_cards,
        reasons=params.reasons,
        request_scope=request_scope_snapshot(params.request),
        grant_scope={
            "grant_id": grant.id,
            "grant_type": grant.grant_type,
            "tools": list(grant.tools),
            "skills": list(grant.skills),
            "mcp_tools": list(grant.mcp_tools),
            "command_allowlist": list(grant.command_allowlist),
            "path_scope": list(grant.path_scope),
            "network_scope": list(grant.network_scope),
            "output_budget": dict(grant.output_budget),
            "constraints": dict(grant.constraints),
        },
        grant_id=grant.id,
        message=_grant_route_message(grant, params.request),
        created_at=time.time(),
    )


def _grant_route_message(grant: CapabilityGrant, request: CapabilityRequest) -> str:
    if getattr(grant, "request_id", "") == request.id:
        return "已生成 capability grant。"
    return "已有 capability grant 覆盖该请求。"


# LLM: 能力裁决终态通知只依据已提交事实：结果 granted/redirected/denied/gap 与 wake reason、
#   observation event_type 后缀 subagent_capability_<outcome> 一一对应，新增结果须同步
#   capability_auto_sweep.CAPABILITY_SWEEP_REASONS 及其测试。去重键带申请号摘要：同一裁决重放幂等，
#   不同裁决（例如先结构性重定向、后真实授权）绝不合并成一个唤醒。
# 函数用途: 生成一次能力裁决终态通知（wake 与子代理消息）的稳定去重键。
def capability_resolution_dedupe_key(outcome: str, run_id: str, request_ids: list[str] | tuple[str, ...]) -> str:
    joined = ",".join(_resolution_ids(request_ids))
    digest = hashlib.sha256(joined.encode("utf-8")).hexdigest()[:16]
    return f"capability-{outcome}:{run_id}:{digest}"


# 函数用途: 规范化申请号列表（去空、去重、排序），保证同一组申请的摘要与展示稳定。
def _resolution_ids(request_ids: list[str] | tuple[str, ...]) -> list[str]:
    return sorted({str(item or "").strip() for item in request_ids or () if str(item or "").strip()})


# LLM: 暂存字段来自 DelegationDecision.refusal 或 default_capability_staging；只透传字符串展示字段，
#   不包含任何可执行授权。
# 函数用途: 从拒绝详情里取出可展示的暂存重定向字段。
def capability_staging_facts(staging: dict[str, object] | None) -> dict[str, str]:
    source = staging if isinstance(staging, dict) else {}
    keys = ("code", "target_path", "staging_location", "staging_ref", "expected_relative_location", "parent_apply_tool")
    return {key: str(source.get(key) or "").strip() for key in keys if str(source.get(key) or "").strip()}


# LLM: 无委托范围记录时沿 DelegationDecision.refusal 同一形状给出暂存位置：只指向子代理自己任务目录的
#   output/，父级仍须经 assets.versions.accept 应用；task_dir 缺失时不编造位置。
# 函数用途: 为越界目录生成默认暂存重定向字段（不授予任何权限）。
def default_capability_staging(task: SubAgentTask, target: Path | str, *, code: str) -> dict[str, object]:
    target_text = str(target or "").strip()
    facts: dict[str, object] = {"code": code, "target_path": target_text, "side_effect": "not_started"}
    task_dir = str(getattr(task, "task_dir", "") or "").strip()
    if not task_dir:
        return facts
    name = Path(target_text).name or "deliverable"
    facts.update({
        "staging_required": True,
        "staging_location": str(Path(task_dir) / "output"),
        "staging_ref": str(Path(task_dir) / "output" / name),
        "expected_relative_location": name,
        "parent_apply_tool": "assets.versions.accept",
    })
    return facts


# 函数用途: 生成父级会话可读的裁决摘要；重定向必须写清暂存位置和应用工具。
def _resolution_summary(run_id: str, outcome: str, ids: list[str], staging: dict[str, str], reason: str) -> str:
    listed = ",".join(ids[:8]) or "无"
    if outcome == "granted":
        return f"子代理 {run_id} 的能力申请 {listed} 已授权落账，继续同一任务后续执行。"
    if outcome == "denied" and reason == CHILD_MEMORY_WRITE_DENIED:
        return f"子代理 {run_id} 的申请 {listed} 收到裁决。{CHILD_MEMORY_PARENT_NOTICE}"
    if outcome == "denied":
        return f"子代理 {run_id} 的能力申请 {listed} 已被显式拒绝（{reason}）；按现有权限调整方案或交付能完成的部分。"
    code = staging.get("code") or reason or "未授权"
    where = ""
    if staging.get("staging_location"):
        where = (f"；子代理改写到 {staging['staging_location']}/{staging.get('expected_relative_location', '')}，"
                 f"父级用 {staging.get('parent_apply_tool', 'assets.versions.accept')} 应用")
    if outcome == "redirected":
        return f"子代理 {run_id} 的能力申请 {listed} 目录越过可授权边界（{code}），未授权且未改任何权限，申请已结清{where}。"
    return f"子代理 {run_id} 的能力申请 {listed} 未授权（{code}），已记录能力缺口并通知子代理按现有权限调整方案或交付能完成的部分{where}。"


# LLM: event_type/summary/metadata 全部由已提交结果推导，不读调用参数里的 decision；
#   capability_resolution 保留调用方原裁决输入，仅作审计来源。
# 函数用途: 构造能力裁决终态的父级会话 observation。
def capability_resolution_observation(
    thread_id: str,
    task: SubAgentTask,
    *,
    outcome: str,
    request_ids: list[str] | tuple[str, ...],
    staging: dict[str, object] | None = None,
    reason: str = "",
    decision: str = "",
) -> dict[str, object]:
    run_id = str(getattr(task, "id", "") or "")
    ids = _resolution_ids(request_ids)
    facts = capability_staging_facts(staging)
    metadata: dict[str, object] = {
        "run_id": run_id, "outcome": outcome, "request_ids": ids, "capability_resolution": decision or outcome,
    }
    if facts:
        metadata["staging"] = facts
    return {
        "thread_id": thread_id,
        "event_type": f"subagent_capability_{outcome}",
        "summary": _resolution_summary(run_id, outcome, ids, facts, reason),
        "urgency": "normal",
        "source_agent_id": run_id,
        "parent_agent_id": str(getattr(task, "parent_id", "") or ""),
        "root_task_id": str(getattr(task, "root_id", "") or run_id),
        "requires_main_agent": False,
        "metadata": metadata,
    }


# 函数用途: 构造能力裁决终态的 wake signal（reason 与去重键均由结果和申请号推导）。
def capability_resolution_signal(
    thread_id: str,
    task: SubAgentTask,
    observation: object,
    *,
    outcome: str,
    request_ids: list[str] | tuple[str, ...],
    staging: dict[str, object] | None = None,
) -> dict[str, object]:
    run_id = str(getattr(task, "id", "") or "")
    ids = _resolution_ids(request_ids)
    metadata: dict[str, object] = {
        "run_id": run_id, "outcome": outcome, "request_ids": ids, "grant_wake": outcome == "granted",
    }
    facts = capability_staging_facts(staging)
    if facts:
        metadata["staging"] = facts
    return {
        "thread_id": thread_id,
        "observation": observation,
        "urgency": "normal",
        "reason": f"subagent_capability_{outcome}",
        "source_agent_id": run_id,
        "parent_agent_id": str(getattr(task, "parent_id", "") or ""),
        "root_task_id": str(getattr(task, "root_id", "") or run_id),
        "dedupe_key": capability_resolution_dedupe_key(outcome, run_id, ids),
        "metadata": metadata,
    }


# 函数用途: 生成写给子代理自身消息箱的未授权说明；有暂存位置时给出准确写入路径和父级应用工具。
def _child_guidance_message(ids: list[str], staging: dict[str, str], reason: str, needed: str) -> str:
    listed = ",".join(ids[:8]) or "无"
    code = staging.get("code") or reason or "未授权"
    if code == CHILD_MEMORY_WRITE_DENIED:
        return f"[能力申请结清] {listed} 未获授权（{code}）。{CHILD_MEMORY_REFUSAL}"
    head = f"[能力申请结清] 申请 {listed} 未获授权（{code}）；父级没有、也不会为它增加任何目录或工具权限。"
    if staging.get("staging_location"):
        return head + (
            f"\n目标 {staging.get('target_path') or '申请目录'} 越过可授权边界。不要再次申请同一目录；"
            f"把要交付的文件写到你自己的暂存目录 {staging['staging_location']}"
            f"（建议路径 {staging.get('staging_ref') or staging['staging_location']}），"
            f"完成后在最终回复里列出暂存路径，父级会用 {staging.get('parent_apply_tool') or 'assets.versions.accept'} "
            "应用到目标位置。"
        )
    return head + (
        f"\n需要的能力（{needed or '申请的能力'}）当前没有可授予的 skill/tool，已记录能力缺口。"
        "不要重复申请同一能力；用现有工具调整方案，或交付能完成的部分并在最终回复里说明缺少什么。"
    )


# LLM: 子代理只读自己的 agent_run 消息箱；用 append_once + 裁决去重键保证重放不重复投递。
#   写入失败只回执并记日志，不回滚已提交的裁决事实。
# 函数用途: 把未授权结论与暂存指引排入子代理消息箱，返回投递回执。
def append_capability_resolution_guidance(
    store: object,
    run_id: str,
    *,
    outcome: str,
    request_ids: list[str] | tuple[str, ...],
    staging: dict[str, object] | None = None,
    reason: str = "",
    needed: str = "",
) -> dict[str, object]:
    append_once = getattr(getattr(store, "guidance", None), "append_once", None)
    if not callable(append_once):
        return {"status": "unavailable"}
    ids = _resolution_ids(request_ids)
    request = {
        "target_type": "agent_run",
        "target_id": run_id,
        "message": _child_guidance_message(ids, capability_staging_facts(staging), reason, needed),
        "sender": "capability_resolution",
        "priority": "normal",
        "delivery": "next_turn",
        "metadata": {"source": "capability_resolution", "outcome": outcome, "request_ids": ids},
    }
    try:
        entry = append_once(request, dedupe_key=capability_resolution_dedupe_key(outcome, run_id, ids))
    except Exception as exc:
        _LOGGER.warning("capability resolution guidance append failed (run_id=%s outcome=%s)",
                        run_id, outcome, exc_info=True)
        return {"status": "failed", "error": runtime_error_report(exc, context="capability_resolution.guidance")}
    return {"status": "queued", "guidance_id": str(getattr(entry, "guidance_id", "") or "")}


# LLM: 在原创建锁内复读 canonical；仍有须父级裁决的申请、已被控制关闭/暂停或有活 runner 时不排队，
#   旧裁决快照不得跨过新控制终态。排队时写 PENDING、清能力阻塞类失败并维护按申请号的有界因果索引，
#   随后只重开该 run 的会话任务链接。
# 函数用途: 把已提交的能力裁决转成同一子代理的续跑状态，返回排队回执。
def queue_capability_continuation(
    manager,
    run_id: str,
    *,
    decision: str,
    request_ids: list[str] | tuple[str, ...],
    outcome: str = "",
    store: object = None,
) -> dict[str, object]:
    with manager.creation_guard():
        task = manager.load(run_id)
        if any(
            capability_request_requires_parent_resolution(getattr(item, "status", "OPEN"))
            for item in (getattr(task, "capability_requests", None) or [])
        ):
            return {"status": "not_queued", "run_id": run_id, "reason": "requests_still_open"}
        if task_status_in(getattr(task, "status", ""), SUBAGENT_HANDLED_TERMINAL_STATUSES):
            return {"status": "not_queued", "run_id": run_id, "reason": "run_closed_by_control"}
        if task_control_blocks_execution(task):
            return {"status": "not_queued", "run_id": run_id, "reason": "run_paused_by_control"}
        if has_fresh_runner_session(task):
            return {"status": "already_running", "run_id": run_id, "reason": "fresh_runner_session"}
        previous_status = str(getattr(task, "status", "") or "")
        task.status = TaskStatus.PENDING.value
        task.verification_status = VerificationStatus.UNVERIFIED.value
        if str(getattr(task, "failure_type", "") or "") in {
            "capability_request",
            "permission_blocked",
            "write_permission_blocked",
        }:
            task.failure_type = ""
        continuation_id = _new_id("cap_cont")
        ids = [str(item or "") for item in request_ids if str(item or "").strip()]
        continuation_record: dict[str, object] = {
            "schema_version": "capability_resolution_continuation.v2",
            "continuation_id": continuation_id,
            "decision": decision,
            "previous_status": previous_status,
            "status": "queued",
            "queued_at": time.time(),
            "request_ids": ids,
        }
        if outcome:
            continuation_record["outcome"] = outcome
        attrs = dict(getattr(task, "attributes", {}) or {})
        attrs["capability_resolution_continuation"] = continuation_record
        by_request = dict(attrs.get("capability_resolution_continuations_by_request") or {})
        for req_id in ids:
            by_request[req_id] = dict(continuation_record)
        if len(by_request) > 64:
            excess = len(by_request) - 64
            for key in list(by_request.keys())[:excess]:
                del by_request[key]
        attrs["capability_resolution_continuations_by_request"] = by_request
        task.attributes = attrs
        manager.save(task, allow_terminal_reactivation=True)
        _reactivate_continuation_task_link(store, run_id)
        return {
            "status": "queued",
            "run_id": run_id,
            "continuation_id": continuation_id,
            "previous_status": previous_status,
            "next_status": TaskStatus.PENDING.value,
        }


# LLM: 旧版错误可能已把含 OPEN request 的 child link 写成 completed；续跑的 PENDING run 必须回到
#   active 索引，已被 control 关闭的 run 在上游已被排除。
# 函数用途: 让能力裁决后续跑重新出现在对应会话的活动任务索引中。
def _reactivate_continuation_task_link(store: object, run_id: str) -> None:
    update = getattr(getattr(store, "tasks", None), "update_status", None)
    if not callable(update):
        return
    try:
        update({"task_id": run_id, "status": "active"})
    except Exception as exc:
        _LOGGER.warning(
            "capability continuation task-link reopen failed (run_id=%s): %s",
            run_id,
            exc,
            exc_info=True,
        )


# LLM: 只在 canonical 锁内写本次发布事实，不触碰 runner、权限和任务状态；失败只记日志。
# 函数用途: 记录路由侧能力裁决通知的发布进度。
def _record_route_resolution_wake(manager, run_id: str, fact: dict[str, object]) -> None:
    def record(task: SubAgentTask) -> None:
        task.attributes = {**dict(getattr(task, "attributes", {}) or {}), "capability_resolution_wake": fact}

    try:
        manager.mutate(run_id, record)
    except Exception:
        _LOGGER.error("capability_resolution_wake ledger save failed (run_id=%s outcome=%s)",
                      run_id, fact.get("outcome"), exc_info=True)


def record_child_memory_denial(manager, task, request):
    """原申请以 CLOSED 结清，父级裁决与后台路由分别沿用各自的通知和续跑入口。"""
    manager.lifecycle.record_capability_redirect(task.id, RecordCapabilityRedirectParams(
        request_id=request.id, resolution_kind="denied", code=CHILD_MEMORY_WRITE_DENIED,
        reason=CHILD_MEMORY_REFUSAL,
    ))


def settle_child_memory_denial(manager, task, request):
    record_child_memory_denial(manager, task, request)
    return notify_terminal_capability_outcome(manager, task, outcome="denied",
        request_ids=[request.id], reason=CHILD_MEMORY_WRITE_DENIED)


# LLM: GAP 路由与父级 resolve 共用同一终态合同：先把未授权结论写入子代理消息箱，没有须父级裁决的申请
#   且没有阻塞派发的 OPEN 缺口时排队续跑，再向父级会话发 observation + wake（去重键带申请号摘要）。
#   不增加任何目录、工具或授权；store 缺省取 manager.conversation_store（与 runner 完成唤醒同一入口）。
# 函数用途: 通知一次已提交的非授权能力裁决（gap/redirected），返回消息、续跑与唤醒回执。
def notify_terminal_capability_outcome(
    manager,
    task: SubAgentTask,
    *,
    outcome: str,
    request_ids: list[str] | tuple[str, ...],
    staging: dict[str, object] | None = None,
    reason: str = "",
    needed: str = "",
    store: object = None,
) -> dict[str, object]:
    run_id = str(getattr(task, "id", "") or "")
    ids = _resolution_ids(request_ids)
    store = store if store is not None else getattr(manager, "conversation_store", None)
    report: dict[str, object] = {"outcome": outcome, "request_ids": ids}
    report["guidance"] = append_capability_resolution_guidance(
        store, run_id, outcome=outcome, request_ids=ids, staging=staging, reason=reason, needed=needed,
    )
    try:
        current = manager.load(run_id)
        if any(str(getattr(gap, "status", "") or "").strip() == "OPEN" for gap in current.capability_gaps):
            report["continuation"] = {"status": "not_queued", "run_id": run_id, "reason": "open_capability_gap"}
        else:
            report["continuation"] = queue_capability_continuation(
                manager, run_id, decision="route", request_ids=ids, outcome=outcome, store=store,
            )
    except Exception as exc:
        _LOGGER.warning("capability resolution continuation failed (run_id=%s)", run_id, exc_info=True)
        report["continuation"] = {"status": "failed", "run_id": run_id,
                                  "error": runtime_error_report(exc, context="capability_resolution.continuation")}
    report["wake"] = _raise_route_resolution_wake(manager, store, run_id, outcome=outcome, request_ids=ids,
                                                  staging=staging, reason=reason)
    return report


# 函数用途: 向子代理所属父级会话追加裁决 observation 并发出去重 wake，写入发布账本。
def _raise_route_resolution_wake(manager, store: object, run_id: str, *, outcome: str,
                                 request_ids: list[str], staging: dict[str, object] | None,
                                 reason: str) -> dict[str, object]:
    fact: dict[str, object] = {
        "schema_version": "capability_resolution_wake.v1", "decision": "route", "outcome": outcome,
        "request_ids": list(request_ids), "wake_signal_id": "", "status": "resolved",
        "dedupe_key": capability_resolution_dedupe_key(outcome, run_id, request_ids),
    }
    tasks = getattr(store, "tasks", None)
    if store is None or tasks is None:
        _record_route_resolution_wake(manager, run_id, {**fact, "status": "no_store"})
        return {"status": "no_store"}
    try:
        task = manager.load(run_id)
        thread = tasks.thread_for(run_id)
        if thread is None:
            _record_route_resolution_wake(manager, run_id, {**fact, "status": "no_thread"})
            return {"status": "no_thread"}
        observation = store.observations.append(capability_resolution_observation(
            thread.thread_id, task, outcome=outcome, request_ids=request_ids, staging=staging,
            reason=reason, decision="route",
        ))
        signal = store.wakes.raise_signal(capability_resolution_signal(
            thread.thread_id, task, observation, outcome=outcome, request_ids=request_ids, staging=staging,
        ))
    except Exception as exc:
        _LOGGER.warning("capability resolution wake failed (run_id=%s outcome=%s)", run_id, outcome, exc_info=True)
        error = runtime_error_report(exc, context="capability_resolution.wake")
        _record_route_resolution_wake(manager, run_id, {**fact, "status": "failed", "error": error})
        return {"status": "failed", "error": error}
    _record_route_resolution_wake(manager, run_id, {**fact, "status": "raised",
                                                    "wake_signal_id": signal.wake_signal_id})
    return {"status": "raised", "wake_signal_id": signal.wake_signal_id}


def build_capability_route_report(
    records: list[CapabilityRouteRecord],
    *,
    apply: bool,
) -> CapabilityRouteReport:
    """Build the aggregate capability route report."""
    summary: dict[str, int] = {"total": len(records)}
    for record in records:
        summary[record.status] = summary.get(record.status, 0) + 1
        summary["dry_run" if record.dry_run else "applied"] = summary.get(
            "dry_run" if record.dry_run else "applied",
            0,
        ) + 1
    return CapabilityRouteReport(
        generated_at=time.time(),
        dry_run=not apply,
        summary=summary,
        records=records,
    )


# LLM: 路由报告 JSON/Markdown/JSONL 全部走私有写（0600/0700）；报告是宿主运行数据，不给同机他用户看。
# 函数用途: 写出能力路由报告的三份文件（JSON、日志账、Markdown 摘要）。
def write_capability_route_report_files(
    manager,
    report: CapabilityRouteReport,
    *,
    apply: bool,
) -> None:
    """Persist route report artifacts and applied-route audit records."""
    # 路由报告属宿主运行数据：私有原子写（0600/0700），存量宽权限文件下次写入即收紧；内容逐字节不变。
    write_private_text_file_atomic(
        manager.workspace / "subagent_capability_route_report.json",
        json.dumps(asdict(report), ensure_ascii=False, indent=2),
    )
    write_private_text_file_atomic(
        manager.workspace / "SUBAGENT_CAPABILITY_ROUTE.md",
        render_capability_route_markdown(report),
    )
    manager.indexing.index_report(
        IndexReportParams(
            "subagent_capability_route_report",
            "latest",
            "Subagent capability route report",
            report,
            "subagent_capability_route_report_written",
        ),
    )
    if apply:
        for record in report.records:
            _append_capability_route_log(manager, record)


# LLM: 追加走私有写（0600/0700）；日志格式与旧实现逐字节一致。
# 函数用途: 把一条能力路由记录追加进 JSONL 日志并补齐 Markdown 头。
def _append_capability_route_log(manager, record: CapabilityRouteRecord) -> None:
    jsonl = manager.workspace / "subagent_capability_route_log.jsonl"
    # 子代理路由账属宿主运行数据：私有追加（0600/0700），存量宽权限文件下次写入即收紧；内容逐字节不变。
    append_private_jsonl_records(jsonl, [asdict(record)], sort_keys=False)
    markdown = manager.workspace / "CAPABILITY_ROUTE_LOG.md"
    if not markdown.exists():
        write_private_text_file_atomic(markdown, "# CAPABILITY ROUTE LOG\n\n")
    append_private_text(
        markdown,
        f"- [{record.status}] {record.id} run={record.run_id} request={record.request_id} "
        f"skills={','.join(record.granted_skills) or 'none'} "
        f"tools={','.join(record.granted_tools) or 'none'} message={record.message}\n",
    )
    manager.indexing.index_capability_route(record)
