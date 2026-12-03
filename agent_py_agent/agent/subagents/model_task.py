
# LLM: 子代理任务持久模型的字段是运行记录协议；新增字段必须带默认值，旧 task.json 读回时缺字段按默认处理。
# 模块用途: 定义子代理任务、质量与学习候选相关的数据类。
from __future__ import annotations

"""Subagent task, quality, and learning-candidate dataclasses."""

from dataclasses import dataclass, field

from .model_capabilities import (
    CapabilityGap,
    CapabilityGrant,
    CapabilityRequest,
    VerificationEvidence,
)


@dataclass
class QualityContract:
    """Structured quality bar passed from the parent session to a worker."""

    user_visible_goal: str = ""
    benchmark_sample: str = ""
    quality_bar: str = ""
    failure_conditions: list[str] = field(default_factory=list)
    forbidden_delivery: list[str] = field(default_factory=list)
    must_check: list[str] = field(default_factory=list)
    sampling_plan: list[str] = field(default_factory=list)
    evidence_required: list[str] = field(default_factory=list)
    risk_report_required: str = ""
    allowed_degradation: list[str] = field(default_factory=list)


@dataclass
class ContextManifest:
    """Manifest describing the focused context packs given to a worker."""

    core_pack_version: str = "subagent-quality-contract-v1"
    task_pack_refs: list[str] = field(default_factory=list)
    role_pack: str = ""
    required_read_paths: list[str] = field(default_factory=list)
    hint_read_paths: list[str] = field(default_factory=list)
    quality_contract_ref: str = ""
    omitted_context: list[str] = field(default_factory=list)
    token_budget: int = 0


@dataclass
class WorkOrderValidation:
    """Validation result for a subagent work-order directory."""

    run_id: str
    ok: bool
    missing: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


@dataclass
class TakeoverRecord:
    """Record of a parent/supervisor taking over a subagent task."""

    id: str
    run_id: str
    take_over_by: str
    reason: str
    locked_files: list[str] = field(default_factory=list)
    previous_owner: str = ""
    created_at: float = 0.0


@dataclass
class ChannelProbeCheck:
    """One health check item in a channel probe."""

    name: str
    ok: bool
    summary: str
    severity: str = "P1"
    evidence_path: str = ""
    error: str = ""
    created_at: float = 0.0


@dataclass
class ChannelProbeResult:
    """Channel probe result for one subagent run."""

    run_id: str
    channel_status: str
    checks: list[ChannelProbeCheck]
    task_dir: str = ""
    goal: str = ""
    created_at: float = 0.0


@dataclass
class ChannelProbeReport:
    """Batch channel probe report."""

    generated_at: float
    summary: dict[str, int]
    results: list[ChannelProbeResult]


@dataclass
class RuntimeIdentity:

    service_owner_id: str = ""
    requester_id: str = ""
    effective_principal_id: str = ""
    conversation_id: str = ""
    root_run_id: str = ""
    memory_namespace: str = ""
    conversation_memory_policy: str = "not_enabled"
    promotion_policy: str = "explicit_review"
    config_scope: str = "run_override"
    config_overlay_ref: str = ""
    config_promotion_policy: str = "admin_approval_required"


@dataclass
class EvidencePacket:

    id: str = ""
    claim: str = ""
    checked_scope: str = ""
    evidence_refs: list[str] = field(default_factory=list)
    artifact_refs: list[str] = field(default_factory=list)
    counter_evidence_refs: list[str] = field(default_factory=list)
    confidence: float = 0.0
    unresolved_risks: list[str] = field(default_factory=list)
    created_at: float = 0.0


@dataclass
class Finding:

    id: str = ""
    claim: str = ""
    status: str = "OPEN"
    severity: str = ""
    confidence: float = 0.0
    evidence_packet_ids: list[str] = field(default_factory=list)
    evidence_refs: list[str] = field(default_factory=list)
    counter_evidence_refs: list[str] = field(default_factory=list)
    created_at: float = 0.0


@dataclass
class StatusReport:

    run_id: str = ""
    version: int = 0
    state: str = "PLANNING"
    progress: float = 0.0
    current_step: str = ""
    summary_delta: dict[str, list[str]] = field(default_factory=dict)
    budget_used: dict[str, object] = field(default_factory=dict)
    artifact_refs: list[str] = field(default_factory=list)
    evidence_refs: list[str] = field(default_factory=list)
    blockers: list[str] = field(default_factory=list)
    checkpoint_ref: str = ""
    next_recommended_action: str = ""
    updated_at: float = 0.0


@dataclass
class InheritanceManifest:

    source_run_id: str = ""
    target_run_id: str = ""
    root_task_id: str = ""
    inherited: dict[str, object] = field(default_factory=dict)
    overridden: dict[str, object] = field(default_factory=dict)
    dropped: dict[str, object] = field(default_factory=dict)
    policy: dict[str, object] = field(default_factory=dict)
    created_at: float = 0.0


@dataclass
class FailureHandoff:

    run_id: str = ""
    status: str = ""
    failure_type: str = ""
    risk_level: str = ""
    warning: str = ""
    last_safe_checkpoint_ref: str = ""
    artifact_refs: list[str] = field(default_factory=list)
    evidence_refs: list[str] = field(default_factory=list)
    avoid_next_time: list[str] = field(default_factory=list)
    recommended_next_action: str = ""
    auto_rescue: bool = False
    created_at: float = 0.0
    error_code: str = ""
    error_details: dict[str, object] = field(default_factory=dict)


@dataclass
class SecuritySignal:

    signal_type: str = ""
    severity: str = ""
    summary: str = ""
    evidence_refs: list[str] = field(default_factory=list)
    artifact_refs: list[str] = field(default_factory=list)
    created_at: float = 0.0


# LLM: 子代理 run 的持久记录；各 *_jsonl/*_md 路径字段由 task_workspace_adapter 在每次保存时按 canonical
#   工作区布局写回，读取方只认这些字段，不自行拼路径。新增路径字段须同步 adapter 与相关读取方测试。
# 类用途: 保存子代理原身份、权限和结果；host_channel_actor 为宿主专有出处，不读取模型 attributes 同名键。
@dataclass
class SubAgentTask:
    """Persistent run record for one subagent task."""

    id: str
    goal: str
    thought: str
    plan: list[str]
    agent_name: str = "general"
    role: str = "general"
    owner: str = ""
    supervisor: str = ""
    final_owner: str = ""
    parent_id: str = ""
    root_id: str = ""
    depth: int = 0
    # 字段用途: subagent_session_id 表示一个独立子代理会话，agent_thread_id 表示当前模型对话线程；parent/root 字段用于跨层恢复。
    subagent_session_id: str = ""
    agent_thread_id: str = ""
    parent_subagent_session_id: str = ""
    root_subagent_session_id: str = ""
    allowed_skills: list[str] = field(default_factory=list)
    allowed_tools: list[str] = field(default_factory=list)
    # 创建时独立授予的工具；None表示旧记录未分开基础权限和临时grant来源。
    base_allowed_tools: list[str] | None = None
    capability_revision: int = 0
    used_skills: list[str] = field(default_factory=list)
    used_tools: list[str] = field(default_factory=list)
    capability_requests: list[CapabilityRequest] = field(default_factory=list)
    capability_grants: list[CapabilityGrant] = field(default_factory=list)
    capability_gaps: list[CapabilityGap] = field(default_factory=list)
    acceptance_checks: list[str] = field(default_factory=list)
    evidence: list[VerificationEvidence] = field(default_factory=list)
    evidence_packets: list[EvidencePacket] = field(default_factory=list)
    findings: list[Finding] = field(default_factory=list)
    quality_contract: QualityContract = field(default_factory=QualityContract)
    context_manifest: ContextManifest = field(default_factory=ContextManifest)
    context_packs: list[dict[str, object]] = field(default_factory=list)
    # 字段用途: 记录子代理最终 shell/工具边界；父级 full-access 默认降级为 workspace-write。
    effective_permissions: dict[str, object] = field(default_factory=dict)
    child_ids: list[str] = field(default_factory=list)
    status: str = "PLANNING"
    # LLM: 仅持久化最近一轮 host-owned turn/end.reason，不参与质量验收。
    # 字段用途: 供恢复、父代通知和界面区分完成、阻塞、中断与错误。
    turn_end_reason: str = ""
    description: str = ""
    paused_at: float = 0.0
    abandoned_at: float = 0.0
    verification_status: str = "UNVERIFIED"
    failure_type: str = ""
    result: str = ""
    runner_attempts: int = 0
    runner_last_attempt_at: float = 0.0
    runner_last_error: str = ""
    runner_active_attempt_id: str = ""
    runner_abandoned_attempt_ids: list[str] = field(default_factory=list)
    created_at: float = 0.0
    updated_at: float = 0.0
    heartbeat_at: float = 0.0
    ended_at: float = 0.0
    progress: float = 0.0
    current_step: str = ""
    # 字段用途: 记录最近观测到的工具和最近真实推进摘要；它们不授予权限，也不触发调度。
    current_tool: str = ""
    last_progress_at: float = 0.0
    last_progress_summary: str = ""
    latest_summary: str = ""
    blockers: list[str] = field(default_factory=list)
    budget_used: dict[str, object] = field(default_factory=dict)
    artifact_refs: list[str] = field(default_factory=list)
    evidence_refs: list[str] = field(default_factory=list)
    checkpoint_ref: str = ""
    latest_status_report: StatusReport = field(default_factory=StatusReport)
    inheritance_manifest: InheritanceManifest = field(default_factory=InheritanceManifest)
    failure_handoff: FailureHandoff = field(default_factory=FailureHandoff)
    security_signals: list[SecuritySignal] = field(default_factory=list)
    security_review_required: bool = False
    runtime_identity: RuntimeIdentity = field(default_factory=RuntimeIdentity)
    task_dir: str = ""
    data_dir: str = ""
    output_dir: str = ""
    tests_dir: str = ""
    reports_dir: str = ""
    logs_dir: str = ""
    scratch_dir: str = ""
    status_file: str = ""
    work_log_file: str = ""
    action_receipts_file: str = ""
    acceptance_file: str = ""
    test_checklist_file: str = ""
    bugs_file: str = ""
    skill_usage_file: str = ""
    skill_sparks_file: str = ""
    task_workspace_dir: str = ""
    task_workspace_task_yaml: str = ""
    task_workspace_state_json: str = ""
    task_workspace_timeline_jsonl: str = ""
    task_workspace_summary_file: str = ""
    task_workspace_shared_dir: str = ""
    task_workspace_shared_blackboard: str = ""
    task_workspace_shared_messages_jsonl: str = ""
    task_workspace_shared_findings_jsonl: str = ""
    task_workspace_shared_evidence_packets_dir: str = ""
    task_workspace_shared_evidence_index_jsonl: str = ""
    task_workspace_artifacts_dir: str = ""
    task_workspace_agents_dir: str = ""
    agent_run_workspace_dir: str = ""
    agent_run_agent_yaml: str = ""
    agent_run_state_json: str = ""
    agent_run_task_md: str = ""
    agent_run_timeline_jsonl: str = ""
    agent_run_checkpoint_json: str = ""
    agent_run_summary_md: str = ""
    agent_run_final_report_md: str = ""
    agent_run_findings_jsonl: str = ""
    # record_lesson 工具独占追加的经验账本；runner 结果收口从这里读回并合并进 lessons。
    agent_run_lessons_jsonl: str = ""
    agent_run_inbox_dir: str = ""
    agent_run_outbox_dir: str = ""
    agent_run_artifacts_dir: str = ""
    daily_ledger_file: str = ""
    daily_ledger_last_event_id: str = ""
    task_artifact_manifest_jsonl: str = ""
    agent_run_artifact_manifest_jsonl: str = ""
    handoff_file: str = ""
    debrief_file: str = ""
    output_json: str = ""
    status_report_json: str = ""
    inheritance_manifest_json: str = ""
    failure_handoff_json: str = ""
    takeover_readiness_json: str = ""
    takeover_readiness_md: str = ""
    checkpoint_json: str = ""
    decision_ledger_json: str = ""
    progress_md: str = ""
    failing_tests_json: str = ""
    next_actions_json: str = ""
    dependencies_json: str = ""
    takeover_file: str = ""
    execution_context_file: str = ""
    execution_context_json: str = ""
    runner_result_file: str = ""
    runner_result_json: str = ""
    runner_prompt_file: str = ""
    runner_response_file: str = ""
    allowed_write_roots: list[str] = field(default_factory=list)
    forbidden_write_roots: list[str] = field(default_factory=list)
    takeover_by: str = ""
    takeover_reason: str = ""
    locked_files: list[str] = field(default_factory=list)
    takeover_records: list[TakeoverRecord] = field(default_factory=list)
    channel_status: str = "UNKNOWN"
    last_probe_at: float = 0.0
    channel_checks: list[ChannelProbeCheck] = field(default_factory=list)
    channel_probe_file: str = ""
    attributes: dict[str, object] = field(default_factory=dict)
    # 宿主原字段单独持久化，模型 attributes 无权写入；旧记录缺省 None，不升级旧伪造字段。
    host_channel_actor: dict[str, str] | None = None
    delegable_scope_record: dict[str, object] | None = None
    initiating_request_id: str = ""
    # LLM: Monotonic canonical revision for exact read-modify-write transactions. It is host-owned
    # and must never be inferred from model text, timestamps, projection versions, or file mtimes.
    # 字段用途: 标记子代理权威状态版本，供并发裁决检测旧快照和记录提交先后；放在末尾保留旧位置参数兼容性。
    state_revision: int = 0
    # LLM: 已关闭（DONE/ABANDONED/CANCELLED）的 run 被显式接替时只写这条关系，终态不改写；它与 takeover_by 是
    #   “这个 run 已被谁接替”的同一组权威字段，只能从空写成非空。读取统一走 models.task_replacement_successor。
    # 字段用途: 记下接替这个已结束子代理的新 run_id，供防重复接替和父级视图标出“已被取代”；放在末尾保留位置参数兼容性。
    superseded_by: str = ""
    workspace_ref_record: dict[str, object] | None = None
    # LLM: 宿主在创建时从父运行冻结快照或 canonical 父记录写入，模型 attributes 与工具参数无权写；旧记录缺省为通用接入面。
    # 字段用途: 记录本子代理继承的接入面，恢复或重启后按它重新收窄 MCP 目录；放在末尾保留位置参数兼容性。
    tool_surface: str = ""
    # 最近一次正式结果的宿主错误证据。错误码与调度用的 failure_type 各有独立语义。
    error_code: str = ""
    error_details: dict[str, object] = field(default_factory=dict)

    def staged_workspace_outputs(self) -> list[dict[str, object]]:
        from .services.output_alignment import staged_output_manifest

        return staged_output_manifest(self)
