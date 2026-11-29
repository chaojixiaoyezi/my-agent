# LLM: 本模块把已验证运行账本、scope、rate/guardrail 与临时审批 binding 合并进每次 ToolExecutor 请求；不得从模型正文恢复控制字段；保留已授权自身工作根，不扩大任务树权限。
# 模块用途: 维护工具运行门的持久证据，并生成当前调用使用的权威 write boundary。

from __future__ import annotations

import sqlite3
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ..common.fast_dataclass import fast_replace
from ..common.mapping_types import is_mapping
from ..common.value_parsing import text_value as _text
from ..contracts.gates.network_safety import NetworkEgressPolicy, cap_network_egress
from ..contracts.protocol_status import TOOL_STATUS_DONE, TOOL_STATUS_FAILED
from ..conversation.authority import (
    CONVERSATION_EXECUTION_CWD_ATTR,
    CONVERSATION_EXECUTION_WORKSPACE_EXPLICIT_ATTR,
    CONVERSATION_RUNTIME_WORKSPACE_ROOTS_ATTR,
    CONVERSATION_TRANSIENT_WORKSPACE_ATTR,
)
from ..io.sqlite_scope import (
    SQLiteCommitDurability,
    sqlite_commit_durability,
    sqlite_connection_reuse,
)
from ..local_storage import RuntimeGateLedgerRecord
from ..path_access_policy import effective_owner_scope_root, inheritable_declared_work_roots
from ..plugin_observation import (
    observation_action_payload_from_envelope,
    observation_event_payload_from_envelope,
)
from ..tooling.runtime_contracts import tool_arguments_hash
from ..user_space.owner_policy import owner_egress_record, owner_network_scope
from .run_task_workspace_writer import (
    current_run_artifact_registry_root,
    current_run_tool_output_archive_root,
    managed_business_default_workspace,
)
from .runtime_write_guards import attach_running_install_guard
from .tool_guard.call_guardrail import tool_guardrail_policy, tool_guardrail_records


# LLM: 每一次工具调用完成都要进权威 runtime_events（有无 runtime_gate 都记）：插件观察新鲜度等只按这条事件流判序，
#   只读工具（没有审批门）以前在这里被提前 return 掉，导致事件流缺整类调用。legacy 门账本仍只在有 runtime_gate 时写。
#   门决定只在此顺序追加一次，读取同一归档envelope；以后新增决定写入调用点前必须先加入幂等键。
# 函数用途: 把一次已归档的工具调用记进 legacy 门账本（有门时）与权威事件流（总是）。
def persist_tool_runtime_ledger(agent: object, archive_record: dict[str, object]) -> None:
    # 记账的查找与追加共用一条连接；完成事件是效果后观察，断电丢失不改变操作账本的恢复结论。
    with sqlite_connection_reuse(), sqlite_commit_durability(SQLiteCommitDurability.POST_EFFECT):
        store = getattr(agent, "local_store", None)
        record = runtime_gate_ledger_record_from_archive(archive_record)
        if record is not None and hasattr(store, "record_runtime_gate_ledger"):
            _best_effort_control_plane_write(lambda: store.record_runtime_gate_ledger(record))
        # A.3：工具完成事件写入权威 runtime_events（agent_events 可从中重建），
        # 与 legacy 台账并行 —— 权威事件流是审计/重建的单一事实源。
        _append_runtime_event(agent, archive_record)
        # B5 第 5 段：一次调用命中几个插件门就写几条 plugin_gate.decided（设计第 9 节），挂在同一 attempt/run 上。
        _append_plugin_gate_decisions(agent, archive_record)


# LLM: 只有本次调用真的命中插件门（executor 在 ActionDecision.evidence 里放了决定条目）才写；无门时一条不写，
#   不伪造空事件。每门一条、字段由 decision_ledger 收紧到设计第 9 节白名单；写失败不打断工具循环。
# 函数用途: 把本次调用的插件门决定逐条追加进 owner 权威 runtime_events。
def _append_plugin_gate_decisions(agent: object, archive_record: dict[str, object]) -> None:
    from ..plugin_events.decision_ledger import (
        GateEventTarget,
        append_plugin_gate_decision,
        plugin_gate_decisions_from_archive,
    )

    decisions = plugin_gate_decisions_from_archive(archive_record)
    if not decisions:
        return
    repo = getattr(getattr(agent, "subagents", None), "runtime_db", None)
    if repo is None or not hasattr(repo, "append_event"):
        return
    run_id = _text(archive_record.get("run_id"))
    try:
        agent_run_row = repo.agent_run_for_run_id(run_id)
    except (sqlite3.Error, OSError):
        return
    if agent_run_row is None:
        return
    attempt_id = _text(archive_record.get("attempt_id"))
    agent_run_id = str(agent_run_row["agent_run_id"])
    task_run_id = str(agent_run_row["task_run_id"] or "")
    target = GateEventTarget(repo, attempt_id, agent_run_id, task_run_id)
    for payload in decisions:
        append_plugin_gate_decision(target, payload)


# LLM: 载荷只取 archive 记录里的宿主 typed 字段（工具、ok、错误码、失败阶段、handler 是否执行、状态、发起者 actor 与
#   decision_ref），不放参数值与输出正文；父级工具失败摘要、插件观察新鲜度与自动执行幂等（observation_action）都只读这条
#   事件流。写入尽力而为，失败不打断工具循环。
# 函数用途: 把一次工具调用完成写进 owner 权威 runtime_events，供审计、重建和父级状态面读取。
def _append_runtime_event(agent: object, archive_record: dict[str, object]) -> None:
    """把「工具调用完成」追进权威 runtime_events（A.3/A.8 追到 attempt）。

    agent.subagents.runtime_db 是 owner 权威库（R1 接线）；无权威库
    （无 home 上下文/纯测试）时静默跳过，legacy 台账不受影响。
    """
    repo = getattr(getattr(agent, "subagents", None), "runtime_db", None)
    if repo is None or not hasattr(repo, "append_event"):
        return
    run_id = _text(archive_record.get("run_id"))
    operation_id = _text(archive_record.get("operation_id"))
    if not run_id or not operation_id:
        return
    try:
        agent_run_row = repo.agent_run_for_run_id(run_id)
    except (sqlite3.Error, OSError):
        return
    if agent_run_row is None:
        return
    runtime_gate = _dict_value(archive_record.get("runtime_gate"))
    payload = {
        "operation_id": operation_id,
        "tool": _text(archive_record.get("tool")),
        "ok": bool(archive_record.get("ok")),
        "error_code": _text(archive_record.get("error_code")),
        # 失败阶段与 handler 是否执行来自同一条 archive 的 typed 结果；父级据此区分"授权门拦下"与"执行失败"。
        "failure_stage": _text(archive_record.get("failure_stage")),
        "handler_executed": archive_record.get("handler_executed") is True,
        "status": _completion_status(archive_record, runtime_gate),
        "idempotency_key": _text(archive_record.get("idempotency_key")),
        # 没记发起者的旧归档都是模型发起的（宿主自动执行之前不存在别的发起者）
        "actor": _text(archive_record.get("actor")) or "model",
        "decision_ref": _text(archive_record.get("decision_ref")),
    }
    payload.update({key: archive_record[key] for key in ("settled_at", "resumed_at") if key in archive_record})
    envelope = _dict_value(archive_record.get("tool_result_envelope"))
    # 动作工具按候选发送过的事实随同一事件落库：自动执行的幂等与“模型已动作”判定只读它
    action = observation_action_payload_from_envelope(envelope.get("observation_action"),
                                                      task_id=_text(archive_record.get("task_id")))
    if action is not None:
        payload["observation_action"] = action
    # 插件观察候选的查找投影随同一事件落库：新鲜度按事件 seq 判定，归档信封仍是候选内容的唯一权威
    observation = observation_event_payload_from_envelope(
        envelope.get("observation"), task_id=_text(archive_record.get("task_id")), operation_id=operation_id,
    )
    if observation is not None:
        payload["observation"] = observation
    _best_effort_control_plane_write(
        lambda: repo.append_event(
            event_type="tool_completed",
            attempt_id=_text(archive_record.get("attempt_id")),
            agent_run_id=str(agent_run_row["agent_run_id"]),
            task_run_id=str(agent_run_row["task_run_id"] or ""),
            payload=payload,
        )
    )


def _best_effort_control_plane_write(write_fn) -> None:
    """尽力而为的控制面(遥测/审计台账)写入:绝不能因写台账失败而崩掉真正的任务。sqlite 的任何
    OperationalError(不止 'database is locked',还有磁盘满的 'disk I/O error'、只读、损坏等)和 OSError
    都吞掉——真机 dogfooding:大数据任务塞满磁盘时 'disk I/O error' 原会 re-raise 把整个任务崩掉(台账是
    非关键观测数据,丢一条可以、崩任务不行;逻辑 bug 如 AttributeError 非 sqlite3.Error/OSError 仍会 surface)。"""
    try:
        write_fn()
    except (sqlite3.Error, OSError):
        return


def _nonnegative_int(value: object) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


# LLM: 合并顺序必须保留调用方已有 boundary，再追加宿主账本和当前 run 的精确审批；任何临时批准都不能覆盖原安全范围。
#   正在运行的安装目录保护最后写入独立键 runtime_install_roots（见 runtime_write_guards），不改原有写入范围。
# 函数用途: 生成一次工具执行使用的完整结构化边界。
def write_boundary_with_runtime_ledger(
    agent: object, params: object, *, for_attachment_lookup: bool = False,
    for_artifact_reconciliation: bool = False, for_tool_dispatch: bool = False,
) -> dict[str, object] | None:
    boundary = getattr(params, "write_boundary", None)
    merged = dict(boundary) if isinstance(boundary, dict) else {}
    from ..user_space.owner_access import is_foreground_admin_interactive

    merged["host_foreground_interactive"] = is_foreground_admin_interactive(agent, params=params)
    merged["foreground_admin_full_access"] = False
    home = getattr(agent, "home_paths", None)
    actor = getattr(params, "host_channel_actor", None)
    merged["host_authorization_identity"] = {
        "owner": str(getattr(home, "owner_id", "") or "unknown"),
        "actor": str(getattr(actor, "actor_id", "") or ("local" if home is not None else "unknown")),
        "required_identity": "当前owner的已授权用户",
        "next_step": "请由当前owner的已授权用户在原会话批准本次操作；未执行，勿原样盲目重试。",
    }
    from ..path_access_policy import configured_host_source_paths
    config = getattr(agent, "config", None)
    from ..settings.secret_ref import HostCredentialSnapshot, configured_credential_snapshot
    from ..tooling.host_output_redaction import HostOutputRedaction, turn_credential_redaction
    from ..user_space.task_credential_material import HostCredentialUse
    try:
        credential_snapshot = configured_credential_snapshot(config)
    except Exception:  # noqa: BLE001 - 凭据覆盖失败仅降级coverage，不阻断无关宿主诊断。
        credential_snapshot = HostCredentialSnapshot(snapshot_error_code="CREDENTIAL_SNAPSHOT_UNAVAILABLE")
    turn_redaction = turn_credential_redaction(agent, params)
    base_redaction = HostOutputRedaction(snapshot=credential_snapshot, force_default=False)
    if turn_redaction.active:
        base_redaction = base_redaction.with_credential_values(
            getattr(turn_redaction.redaction.snapshot.secret_values, "credential_values", ())
        )
    cred_use = HostCredentialUse(
        agent,
        params,
        turn_redaction=turn_redaction,
        redaction=base_redaction,
        armed=False,
    )
    merged["_host_output_redaction"] = fast_replace(base_redaction, _credential_use=cred_use)
    gateway_root = getattr(config, "gateway_workspace", "")
    merged.pop("host_active_service_root", None)
    if isinstance(gateway_root, (str, Path)) and str(gateway_root) and getattr(agent, "root", None):
        merged["host_active_service_root"] = str((Path(agent.root) / gateway_root).resolve(strict=False))
    custom = {str(Path(value).expanduser().resolve(strict=False)) for value in getattr(config, "host_exclusive_path_roots", ()) or ()}
    merged["host_foreground_custom_hidden_roots"] = sorted(custom)
    merged["host_foreground_config_sources"] = [str(path) for path in configured_host_source_paths(config) if str(path) not in custom]
    _attach_canonical_owner_home_root(merged, agent)
    protected_owner = business_aggregate_owner_root(agent, params)
    if protected_owner is not None:
        merged["business_aggregate_owner_root"] = str(protected_owner)
    # 登记根只由宿主产生；shell对账与附件查找复用正式登记根，不授予执行/读取权限。
    merged.pop("artifact_registry_root", None)
    merged.pop("artifact_gateway_root", None)
    if (for_attachment_lookup or for_artifact_reconciliation) and (merged.get("canonical_owner_home_root") or _text(getattr(agent, "root", ""))):
        from ..artifacts.registry_provenance import gateway_root_from_host_params

        merged["artifact_registry_root"] = str(current_run_artifact_registry_root(agent, params))
        if for_attachment_lookup:
            gateway_root = gateway_root_from_host_params(agent, params)
            if gateway_root is not None:
                merged["artifact_gateway_root"] = str(gateway_root)
    _attach_effective_owner_scope(merged, agent, params)
    registry_params = getattr(getattr(agent, "tools", None), "_construction_params", None)
    if for_tool_dispatch and getattr(registry_params, "network_boundary_check", None) is not None:
        # 注册表将在真正派发时复核一次；先擦掉输入中自行声明的出站策略。
        merged.pop("network_egress", None)
    else:
        _attach_owner_network_scope(merged, agent, getattr(params, "tool_runtime_snapshot", None))
    _attach_runtime_approved_actions(merged, params)
    _attach_task_workspace_roots(merged, params)
    _attach_tool_output_read_root(merged, agent, params)
    _attach_main_conversation_execution_cwd(merged, agent, params)
    # 配置级额外写根（additional_write_roots）：测试共享工作区等场景扩展沙箱写域。
    extra_roots = _string_list(getattr(getattr(agent, "config", None), "additional_write_roots", ()))
    if extra_roots:
        existing = _string_list(merged.get("allowed_write_roots"))
        merged["allowed_write_roots"] = list(dict.fromkeys([*existing, *extra_roots]))
    _attach_owner_control_write_guards(merged, agent, params)
    _attach_owner_task_write_scope(merged, agent, params)
    _attach_transient_named_work_write_scope(merged, agent, params)
    _attach_granted_execution_workspace_roots(merged, agent, params)
    _attach_managed_business_write_scope(merged, agent, params)
    _attach_default_task_execution_cwd(merged, agent, params)
    from ..path_access_policy import DelegableScope

    scope = getattr(params, "delegable_scope", None)
    if isinstance(scope, DelegableScope):
        merged["delegable_scope"] = scope.to_record()
        if "delegation_lineage" not in merged:
            merged["delegation_lineage"] = {"initiating_request_id": _text(getattr(params, "request_id", ""))}
    attach_running_install_guard(merged, getattr(agent, "config", None))
    guardrail_rows = tool_guardrail_records(agent)
    if guardrail_rows:
        merged["tool_guardrail_records"] = _merged_tool_guardrail_rows(
            merged.get("tool_guardrail_records"),
            guardrail_rows,
        )
    guardrail_policy = tool_guardrail_policy(params)
    if guardrail_policy:
        merged["tool_guardrail_policy"] = guardrail_policy
    store = getattr(agent, "local_store", None)
    run_id = _text(getattr(params, "run_id", ""))
    if not run_id:
        return merged if merged or isinstance(boundary, dict) else boundary
    rate_rows = _runtime_tool_rate_limit_rows(store, run_id)
    if rate_rows:
        merged["tool_rate_limit_records"] = _merged_rate_limit_rows(
            merged.get("tool_rate_limit_records"), rate_rows
        )
    return merged if merged or isinstance(boundary, dict) else boundary


# LLM: 每次读取原 owner 策略并与创建期/child 上界取交集；坏权限或真实 owner 缺 home 关闭，独立库无 owner 不新增授权。
#   Layer 3：同一次复核得到 owner 出站策略，再与 child 快照封顶；只有确实收窄时才写 network_egress（管理员默认 open
#   的边界逐字节不变），宿主之外传入的同名字段一律先清掉，坏 child 快照按关网处理。
# 函数用途: 在实际工具入口复核网络撤权与出站策略，主子孙和后台均不能靠旧缓存继续联网；不覆盖持久快照或策略文件。
def _attach_owner_network_scope(boundary, agent, snapshot=None, *, cap_existing=False):
    previous = boundary.pop("network_egress", None)
    if cap_existing and previous is not None:
        previous = NetworkEgressPolicy.from_record(previous)
        if previous is None:
            boundary["network_access_mode"] = "disabled"
            return
    owner_enabled, egress = owner_network_scope(agent)
    ceiling = getattr(snapshot, "owner_network_ceiling", None)
    if ceiling is not None:
        enabled, frozen = ceiling
        owner_enabled = owner_enabled and enabled
        if egress != frozen:
            egress = cap_network_egress(egress, frozen) if egress is not None else frozen
    permissions = boundary.get("effective_permissions") or {}
    child_enabled = permissions.get("network_enabled", True) if isinstance(permissions, dict) else True
    if not owner_enabled or not child_enabled:
        boundary["network_access_mode"] = "disabled"
        return
    child_raw = permissions.get("network_egress") if isinstance(permissions, dict) else None
    child_egress = NetworkEgressPolicy.from_record(child_raw) if child_raw is not None else None
    if child_raw is not None and child_egress is None:
        boundary["network_access_mode"] = "disabled"
        return
    effective = cap_network_egress(egress, child_egress) if egress is not None else child_egress
    if cap_existing and previous is not None and effective != previous:
        effective = cap_network_egress(effective, previous) if effective is not None else previous
    record = owner_egress_record(agent, effective)
    if record is not None:
        boundary["network_egress"] = record


# LLM: The canonical owner home is an address fact, not a permission grant. Always derive it
# from HomePaths and keep it separate from effective_owner_scope_root, which is intentionally
# absent for a local administrator using Full Access.
# 函数用途: 把当前用户家的真实路径写入工具边界，供 tasks/... 等公开地址稳定还原。
def _attach_canonical_owner_home_root(
    boundary: dict[str, object],
    agent: object,
) -> None:
    owner_home = _resolved_path(
        getattr(getattr(agent, "home_paths", None), "owner_home_dir", None)
    )
    if owner_home is not None:
        boundary["canonical_owner_home_root"] = str(owner_home)


# LLM: Main runs and subagents need a stable read root matching the first archive write.
# Preserve an explicit child-run root; otherwise bind the host-cached owner-scoped run root.
# Missing canonical agent.root must fail closed by omitting this optional read authority, not by
# guessing from cwd or crashing unrelated read-only/tool-policy calls.
# 函数用途: 有明确用户根目录时让 read_artifact 读本轮大输出；缺根时不猜目录也不扩大权限。
def _attach_tool_output_read_root(
    boundary: dict[str, object],
    agent: object,
    params: object,
) -> None:
    if _text(boundary.get("artifact_read_root")):
        return
    if not _text(getattr(agent, "root", "")):
        return
    boundary["artifact_read_root"] = str(
        current_run_tool_output_archive_root(agent, params)
    )


# LLM: runtime_approved_actions 只接受当前 ToolLoopExecuteParams 中已校验 dict，并与调用方批准列表按完整字段去重。
# 函数用途: 将本 run 已确认的一次性工具批准加入 ActionPolicy 输入。
def _attach_runtime_approved_actions(
    boundary: dict[str, object],
    params: object,
) -> None:
    runtime_items = getattr(params, "runtime_approved_actions", None)
    if not isinstance(runtime_items, list) or not runtime_items:
        return
    existing = boundary.get("approved_actions")
    combined = [dict(item) for item in existing if is_mapping(item)] if isinstance(existing, (list, tuple)) else []
    seen = {_approval_binding_key(item) for item in combined}
    for item in runtime_items:
        if not is_mapping(item):
            continue
        normalized = {str(key): str(value or "").strip() for key, value in item.items()}
        key = _approval_binding_key(normalized)
        if not all(key) or key in seen:
            continue
        combined.append(normalized)
        seen.add(key)
    if combined:
        boundary["approved_actions"] = combined


# LLM: A Full Access parent still creates WorkspaceOnly children. This per-run owner wall is a
# host fact consumed by ToolExecutor and request-local handlers; it cannot come from model args.
# The value comes only from path_access_policy.effective_owner_scope_root, the same authority the
# execution gate and the run's tool-snapshot freeze call.
# 函数用途: 把当前主/子代理真正生效的 owner 边界写进本轮不可变工具权限快照。
def _attach_effective_owner_scope(
    boundary: dict[str, object],
    agent: object,
    params: object,
) -> None:
    owner_scope = effective_owner_scope_root(
        agent, context_scope=getattr(params, "context_scope", "default"), write_boundary=boundary)
    if owner_scope:
        boundary["effective_owner_scope_root"] = owner_scope


# LLM: 去重 key 覆盖批准身份全部安全字段；仅 tool/idempotency 相同不能合并不同参数或 operation。
# 函数用途: 返回批准记录的精确身份元组。
def _approval_binding_key(value: Mapping[object, object]) -> tuple[str, ...]:
    return tuple(
        _text(value.get(key))
        for key in (
            "approval_id",
            "tool_name",
            "run_id",
            "operation_id",
            "idempotency_key",
            "args_hash",
            "status",
        )
    )


def _attach_transient_named_work_write_scope(
    boundary: dict[str, object],
    agent: object,
    params: object,
) -> None:
    """Keep an exact named-work prepare turn inside its durable work/output dirs.

    A local/admin CLI normally has a broad workspace.  That must not turn an
    Audit prepare turn into permission to scatter source profiles beside the
    named Audit and later fail evidence publication.  The scope comes only
    from the ingress-created transient-workspace marker and canonical owner
    paths; no prompt text or Audit name participates in the decision.
    """

    attrs = getattr(params, "task_attributes", None)
    if not isinstance(attrs, dict) or attrs.get(CONVERSATION_TRANSIENT_WORKSPACE_ATTR) is not True:
        return
    owner_home_text = _text(getattr(getattr(agent, "home_paths", None), "owner_home_dir", ""))
    task_root = _resolved_path(boundary.get("task_root"))
    work_dir = _resolved_path(boundary.get("task_work_dir"))
    output_dir = _resolved_path(boundary.get("task_output_dir"))
    owner_home = _resolved_path(owner_home_text)
    if (
        owner_home is None
        or task_root is None
        or work_dir != (task_root / "work").resolve(strict=False)
        or output_dir != (task_root / "output").resolve(strict=False)
        or task_root.parent != (owner_home / "audits").resolve(strict=False)
    ):
        boundary["allowed_write_roots"] = []
        return
    boundary["allowed_write_roots"] = [str(work_dir), str(output_dir)]


def _attach_task_workspace_roots(boundary: dict[str, object], params: object) -> None:
    workspace = _run_workspace(params)
    if not workspace:
        return
    for source_key, target_key in (
        ("task_root", "task_root"),
        ("output_dir", "task_output_dir"),
        ("work_dir", "task_work_dir"),
    ):
        text = _text(workspace.get(source_key))
        if text:
            boundary[target_key] = text
    requested_output = _text(workspace.get("user_requested_output_dir"))
    if requested_output and not _text(boundary.get("user_requested_output_dir")):
        boundary["user_requested_output_dir"] = requested_output
    # WRITE-02(2026-08-15 真机): CLI run(local) 的 write_boundary 初始无 allowed_write_roots,
    # 导致沙箱 write_roots 为空——任务目录不可写、tmp 根回退项目目录(SANDBOX-01 复验受阻)。
    # 主链任务(run_workspace 存在)且无既有写根时, 注入任务 work/output 为沙箱写根;
    # task_local/control_plane 保持排除(子代理授权不得反向放大, 与 _main_task_write_roots 同规)。
    scope = str(getattr(params, "context_scope", "") or "").strip().lower()
    if scope in {"task_local", "control_plane"}:
        return
    existing = _string_list(boundary.get("allowed_write_roots"))
    if not existing:
        work_dir = _text(boundary.get("task_work_dir"))
        output_dir = _text(boundary.get("task_output_dir"))
        if work_dir and output_dir:
            boundary["allowed_write_roots"] = [work_dir, output_dir]


# LLM: 主会话只使用宿主typed目录或CLI显式配置；管理员普通模式保留安全墙外项目及自己的家，不改变子代理上界。
# 函数用途: 把当前主会话显式目录落实为执行位置和窄写根；无声明仍用owner home，不继承daemon cwd。
def _attach_main_conversation_execution_cwd(boundary: dict[str, object], agent: object, params: object) -> None:
    if _text(getattr(params, "context_scope", "default")).lower() in {"task_local", "control_plane"}:
        return
    attrs = getattr(params, "task_attributes", None)
    if not isinstance(attrs, dict) or attrs.get(CONVERSATION_TRANSIENT_WORKSPACE_ATTR) is True:
        return
    cli_roots = (_string_list(getattr(getattr(agent, "config", None), "workspace_root", ()))
        if _text(getattr(params, "source", "")).lower() == "cli_run" else [])
    typed_cwd = bool(_text(attrs.get("conversation_thread_id")) and _text(attrs.get(CONVERSATION_EXECUTION_CWD_ATTR)))
    if not (_is_main_conversation_task_run(params) or typed_cwd or cli_roots):
        return
    tools = getattr(agent, "tools", None)
    project = (_resolved_path(attrs.get(CONVERSATION_EXECUTION_CWD_ATTR) or (cli_roots[0] if cli_roots else ""))
        or _resolved_path(boundary.get("canonical_owner_home_root"))
        or _resolved_path(getattr(tools, "workspace_root", None))
        or _resolved_path(getattr(agent, "effective_workspace_root", getattr(agent, "root", None))))
    if project is None:
        return
    requested = [_text(attrs.get(CONVERSATION_EXECUTION_CWD_ATTR)) or str(project),
        *_string_list(attrs.get(CONVERSATION_RUNTIME_WORKSPACE_ROOTS_ATTR)), *cli_roots]
    declared = bool(typed_cwd or cli_roots)
    from ..conversation.workspace_context import validated_main_workspace_roots

    validated = (validated_main_workspace_roots(agent, requested, allow_home_ancestor=_is_local_full_access(agent))
                 if declared else [])
    owner_scope = _resolved_path(getattr(tools, "owner_scope_root", None))
    binding_home = owner_scope or _resolved_path(boundary.get("canonical_owner_home_root"))
    if declared and str(project) not in validated or (
            binding_home is not None and not _is_relative_to(project, binding_home) and str(project) not in validated):
        # 只修正执行位置，不收窄Full Access工具权限；坏历史目录不能成为本轮隐式工作根。
        project = binding_home
    if project is None:
        return
    boundary["execution_cwd"] = str(project)
    roots = []
    for value in [str(project), *requested[1:], _text(boundary.get("canonical_owner_home_root"))]:
        root = _resolved_path(value)
        if root is None or (root != binding_home and declared and str(root) not in validated):
            continue
        if binding_home is not None and not _is_relative_to(root, binding_home) and str(root) not in validated:
            continue
        if str(root) not in roots:
            roots.append(str(root))
    boundary["execution_workspace_roots"] = roots
    if owner_scope is None or any(not _is_relative_to(Path(root), owner_scope) for root in validated):
        boundary["allowed_write_roots"] = list(dict.fromkeys([*_string_list(boundary.get("allowed_write_roots")), *roots]))


def _attach_default_task_execution_cwd(boundary, agent, params) -> None:
    """以现存任务目录替换 owner 家目录缺省值，供全部工具在核验前使用。"""
    if (_text(getattr(params, "context_scope", "default")).lower() in {"task_local", "control_plane"}
            or "workspace_ref" in boundary or boundary.get("read_scope_mode") == "exact"
            or getattr(getattr(params, "business_context", None), "task_id", "")
            or not getattr(getattr(agent, "home_paths", None), "owner_home_dir", None)
            or not _text(_run_workspace(params).get("task_root"))):
        return
    original = getattr(params, "write_boundary", None)
    if isinstance(original, dict) and _text(original.get("execution_cwd")):
        return
    attrs = getattr(params, "task_attributes", None)
    if isinstance(attrs, dict):
        explicit = attrs.get(CONVERSATION_EXECUTION_WORKSPACE_EXPLICIT_ATTR)
        if (attrs.get(CONVERSATION_TRANSIENT_WORKSPACE_ATTR) is True
                or explicit is True
                or (explicit is not False and _text(attrs.get(CONVERSATION_EXECUTION_CWD_ATTR)))):
            return
    if (_text(getattr(params, "source", "")).lower() == "cli_run"
            and _string_list(getattr(getattr(agent, "config", None), "workspace_root", ()))):
        return

    from ..user_space.runtime_paths import command_default_cwd

    tools = getattr(agent, "tools", None)
    current = (_text(boundary.get("execution_cwd"))
               or getattr(tools, "workspace_root", None)
               or getattr(agent, "effective_workspace_root", getattr(agent, "root", None)))
    if task_cwd := command_default_cwd(boundary, current):
        runs = getattr(agent.home_paths, "owner_runs_dir", None)
        # 普通主回合的欠省 cwd 已是获准的 owner 根；宿主私有运行归档不能替换它。
        if (not original and not getattr(params, "delegable_scope", None)
                and _text(getattr(params, "context_scope", "default")) == "default"
                and not (isinstance(attrs, dict) and attrs.get("conversation_task_id"))
                and runs is not None and task_cwd.is_relative_to(runs)
                and boundary.get("allowed_write_roots") == [str(current)]
                and str(runs) in _string_list(boundary.get("forbidden_write_roots"))):
            return
        boundary["execution_cwd"] = str(task_cwd)


# LLM: 子代理的产品写根在创建时就由宿主写进 allowed_write_roots；工具执行根必须从同一权威派生，
#   否则路径门只认 owner home / registry 根，会把已经授权的墙外工作目录判成
#   PATH_OWNER_SCOPE_BLOCKED（2026-09-11 真机：4 个子代理各写一个 core_*.go，收工时 6 个文件
#   一个都不存在，子代理自己提交的能力申请里写明"allowed_write_roots 含目标目录但仍被拦"）。
#   只投影"已经授权、且位于 owner 墙外"的根；系统根目录、宿主控制面、其它 owner 的家一律不投影。
#   这一层只补执行根，不放宽 allowed_write_roots，也不引入任何新的写权限。
# 函数用途: 让 owner 墙外的已授权工作目录真正成为本次调用的工作根与相对路径起点。
def _attach_granted_execution_workspace_roots(
    boundary: dict[str, object],
    agent: object,
    params: object,
) -> None:
    owner_home = _resolved_path(boundary.get("canonical_owner_home_root")) or _resolved_path(
        getattr(getattr(agent, "home_paths", None), "owner_home_dir", None)
    )
    granted = _granted_external_roots(boundary, owner_home)
    if not granted:
        return
    existing = _string_list(boundary.get("execution_workspace_roots"))
    boundary["execution_workspace_roots"] = list(dict.fromkeys([*existing, *granted]))
    attrs = getattr(params, "task_attributes", None)
    declared_cwd = _resolved_path(
        attrs.get(CONVERSATION_EXECUTION_CWD_ATTR) if isinstance(attrs, dict) else ""
    )
    if declared_cwd is not None and any(
        _is_relative_to(declared_cwd, Path(root)) for root in granted
    ):
        # 父代理已经把"在这里干活"作为结构化事实下发；只有它落在已授权根内才当工作目录。
        boundary["execution_cwd"] = str(declared_cwd)


# LLM: "墙外已授权根"只从当前写边界的结构化字段派生；系统根目录、宿主控制面、其它 owner 的家
#   都由 inheritable_declared_work_roots 过滤掉。owner_home 为空（无 owner 墙）时返回空，
#   因为此时路径门本来就不按 owner 墙裁决，不需要投影。
# 函数用途: 返回当前写边界里位于 owner 墙外、且允许继承的工作根。
def _granted_external_roots(
    boundary: dict[str, object],
    owner_home: Path | None,
) -> list[str]:
    if owner_home is None:
        return []
    granted = inheritable_declared_work_roots(
        boundary.get("allowed_write_roots"),
        owner_home=owner_home,
    )
    return [root for root in granted if not _is_relative_to(Path(root), owner_home)]


# LLM: 受管业务订单仅使用宿主当前任务目录和原子代理授权；不会从模型文字新增范围。
def _attach_managed_business_write_scope(boundary, agent, params):
    """受管业务单/子执行仅沿原结构化根，不因同owner自动获得其它订单写权。"""
    context = getattr(params, "business_context", None)
    if context is None or not getattr(context, "task_id", ""):
        return
    scope = _text(getattr(params, "context_scope", "default")).lower()
    managed = managed_business_default_workspace(agent, params)
    if managed is not None and scope not in {"task_local", "control_plane"}:
        roots = [str(root) for root in managed]
        roots.extend(_string_list(getattr(getattr(agent, "config", None), "additional_write_roots", ())))
        boundary["execution_cwd"] = str(managed[0])
    elif scope == "task_local":
        # 子代理已由创建门冻结真实父授权与自身目录；不能再补owner home。
        original = getattr(params, "write_boundary", None)
        roots = _string_list(original.get("allowed_write_roots")) if isinstance(original, dict) else []
        cwd = _resolved_path(boundary.get("execution_cwd"))
        if roots and (cwd is None or not any(_is_relative_to(cwd, Path(root)) for root in roots)):
            boundary["execution_cwd"] = roots[0]
    else:
        return
    boundary["allowed_write_roots"] = list(dict.fromkeys(roots))
    boundary["execution_workspace_roots"] = list(boundary["allowed_write_roots"])


# 普通会话继续沿原owner文件墙；受管业务单由后置精确边界单独收窄。
def _attach_owner_task_write_scope(
    boundary: dict[str, object],
    agent: object,
    params: object,
) -> None:
    """Apply owner-home scope without turning business folders into permission walls."""

    owner_scope = effective_owner_scope_root(agent, context_scope=getattr(params, "context_scope", "default"))
    if not owner_scope:
        scope = _text(getattr(params, "context_scope", "default")).lower() or "default"
        if scope not in {"task_local", "control_plane"} and _is_local_full_access(agent):
            # Full Access is intentionally not a workspace allowlist. The path policy and
            # catastrophic-command guard remain, while model arguments may name an external path.
            boundary.pop("allowed_write_roots", None)
        return

    owner_root = _resolved_path(owner_scope)
    if owner_root is None:
        boundary["allowed_write_roots"] = []
        return

    scope = _text(getattr(params, "context_scope", "default")).lower() or "default"
    if scope != "control_plane" and boundary.get("read_scope_mode") != "exact":
        # 用户自己的 owner home 是 WorkspaceOnly 的完整产品工作区。任务目录、旧项目和
        # 用户直接放在 home 下的文件都可写；框架控制面由 forbidden_write_roots 另行保护。
        # 但宿主创建时下发的"墙外显式工作目录"是结构化授权，不能被 owner home 覆盖：
        # 覆盖会让子代理在用户声明的项目目录里拿 WRITE_FORBIDDEN（2026-09-11 真机复测：
        # 创建时 allowed_write_roots 含目标目录，运行时只剩 owner home，写门直接拒绝）。
        own_work_roots = _retained_child_work_roots(boundary, params, owner_root, agent)
        boundary["allowed_write_roots"] = list(
            dict.fromkeys([str(owner_root), *own_work_roots, *_granted_external_roots(boundary, owner_root)])
        )
        boundary["execution_workspace_roots"] = list(boundary["allowed_write_roots"])
        return

    task_root_text = _text(boundary.get("task_root"))
    # 精确读取不是审计写权限：普通子代理保留创建门已经冻结的自身/产品窄写根，
    # 但缺少宿主身份、跨 owner、控制面或严格审计仍沿原来的失败关闭分支。
    attrs = getattr(params, "task_attributes", None)
    constraints = attrs.get("delegation_constraints") if isinstance(attrs, dict) else None
    own = _resolved_path(attrs.get("agent_run_workspace_dir") if isinstance(attrs, dict) else None)
    if scope == "task_local" and isinstance(constraints, dict):
        from ..common.audit_activation import structured_audit_supervised_worker_attributes

        if (constraints.get("actor_runtime", "native") == "native"
                and not structured_audit_supervised_worker_attributes(attrs)
                and own is not None and own != owner_root
                and _is_relative_to(own, owner_root)
                and own == _resolved_path(boundary.get("task_dir"))
                and (not task_root_text or (
                    (declared_root := _resolved_path(_run_workspace(params).get("task_root"))) is not None
                    and declared_root == _resolved_path(task_root_text)
                    and declared_root != owner_root
                    and _is_relative_to(declared_root, owner_root)
                    and _is_relative_to(own, declared_root)
                ))):
            source_roots = [own]
            from ..path_access_policy import DelegableScope, delegable_path_decision

            scope_snapshot = getattr(params, "delegable_scope", None)
            for key in ("product_write_roots", "capability_write_roots"):
                source_roots.extend(
                    root for raw in _string_list(boundary.get(key))
                    if (root := _resolved_path(raw)) is not None
                    and root != owner_root
                    and (_is_relative_to(root, owner_root) or (
                        isinstance(scope_snapshot, DelegableScope)
                        and delegable_path_decision(scope_snapshot, root, purpose="write").allowed
                    ))
                )
            boundary["allowed_write_roots"] = list(dict.fromkeys(
                str(root) for raw in _string_list(boundary.get("allowed_write_roots"))
                if (root := _resolved_path(raw)) is not None
                and any(_is_relative_to(root, source) for source in source_roots)
            ))
            boundary["execution_workspace_roots"] = list(boundary["allowed_write_roots"])
            return
    if not task_root_text:
        boundary["allowed_write_roots"] = []
        return
    task_root = _resolved_path(task_root_text)
    if owner_root is None or task_root is None or not _is_strict_task_root(
        task_root,
        owner_root,
        agent,
    ):
        # 显式空白名单与“键缺失”不同：write_boundary 会 fail-closed；shell 则把 owner home
        # 只读挂载。这样畸形/伪造 task_root 不会悄悄退回“整个 owner home 可写”。
        boundary["allowed_write_roots"] = []
        return


    existing_roots = _string_list(boundary.get("allowed_write_roots"))
    if not existing_roots:
        boundary["allowed_write_roots"] = [str(task_root)]
        return

    product_roots = [
        candidate
        for raw in _string_list(boundary.get("product_write_roots"))
        if (candidate := _resolved_path(raw)) is not None
        and _is_relative_to(candidate, owner_root)
    ]
    capability_roots = [
        candidate
        for raw in _string_list(boundary.get("capability_write_roots"))
        if (candidate := _resolved_path(raw)) is not None
        and _is_relative_to(candidate, owner_root)
    ]
    # 已有的结构化授权可能是内部 task 子树，也可能是父代理明确分配的用户项目根。
    # 后者必须同时出现在 product_write_roots 或 capability_write_roots 且位于 owner
    # home 内；这样既不吞掉正式能力授权，也不会把一个畸形 allowed_write_roots 单独
    # 当成授权来源。
    scoped: list[str] = []
    for raw in existing_roots:
        candidate = _resolved_path(raw)
        if candidate is not None and (
            _is_relative_to(candidate, task_root)
            or any(_is_relative_to(candidate, root) for root in product_roots)
            or any(_is_relative_to(candidate, root) for root in capability_roots)
        ):
            text = str(candidate)
            if text not in scoped:
                scoped.append(text)
    boundary["allowed_write_roots"] = scoped


# LLM: 只保留宿主既有的 own-owner 业务窄授权；runs 下只接受 runtime_task_attributes 与 task_dir 一致的本孩子自身根。无文件或审批副作用，联测完整 HomePaths 和父 full-access。
# 函数用途: 保住需要覆盖祖先只读的正式工作目录，不向兄弟运行状态扩权。
def _retained_child_work_roots(
    boundary: dict[str, object], params: object, owner_root: Path, agent: object,
) -> list[str]:
    forbidden = [_resolved_path(raw) for raw in _string_list(boundary.get("forbidden_write_roots"))]
    granted = [_resolved_path(raw) for raw in _string_list(boundary.get("allowed_write_roots"))]
    runs = _resolved_path(getattr(getattr(agent, "home_paths", None), "owner_runs_dir", None))
    retained = [str(root) for root in granted if root is not None
                and root != owner_root and _is_relative_to(root, owner_root)
                and (runs is None or not _is_relative_to(root, runs))
                and any(guard is not None and root != guard and _is_relative_to(root, guard) for guard in forbidden)]
    if _text(getattr(params, "context_scope", "")).lower() != "task_local":
        return retained
    attrs = getattr(params, "task_attributes", None)
    own = _resolved_path(attrs.get("agent_run_workspace_dir") if isinstance(attrs, dict) else None)
    if own is None or own == owner_root or not _is_relative_to(own, owner_root):
        return retained
    if own != _resolved_path(boundary.get("task_dir")):
        return retained
    return list(dict.fromkeys([*retained, str(own)])) if own in granted else retained


# LLM: B 类（H3 后的口径，3a 2026-10-02 定）：这里只放 owner 隔离时默认禁写、但可被更具体的本任务工作目录穿透的任务树根
#   （runs/、tasks/：规范任务根 runs/<日期>/<键>、旧版 tasks/<日期>/<名>）。owner 根的 data/、agents/ 是宿主状态，归 A 类
#   （3a 定：data/ 整体归 A，不逐个列子目录）。它们走写范围的 forbidden_write_roots，按“命中的最具体条目生效”裁决，文件工具与进程沙箱
#   共用这一个字段。权限/配额/策略文件、审计流水、runtime.db、Compact、日志等“绝对只读”的宿主文件是 A 类，唯一声明在
#   path_access_policy（HOST_STATE_* / HOST_CONFIG_*），任何模式都生效、不可穿透，这里不再重复列。改动同步 test_host_files_access.py。
# 函数用途: 保护运行记录与孩子未授权的任务树；主代理自己的业务 tasks 保持可写，精确宿主文件仍由统一路径门保护。
def _attach_owner_control_write_guards(
    boundary: dict[str, object],
    agent: object,
    params: object,
) -> None:
    owner_scope = _text(boundary.get("effective_owner_scope_root"))
    if not owner_scope:
        return
    home = getattr(agent, "home_paths", None)
    protect_tasks = _text(getattr(params, "context_scope", "")).lower() in {"task_local", "control_plane"}
    runs_path = _resolved_path(getattr(home, "owner_runs_dir", None))
    protected = [str(runs_path)] if runs_path is not None else []
    if protect_tasks:
        tasks_path = _resolved_path(getattr(home, "owner_tasks_dir", None))
        if tasks_path is not None and str(tasks_path) not in protected:
            protected.append(str(tasks_path))
    if protected:
        existing = _string_list(boundary.get("forbidden_write_roots"))
        boundary["forbidden_write_roots"] = list(dict.fromkeys([*existing, *protected]))


# LLM: Full Access is a host configuration of the local/main identity, not the absence of a path
# by itself and never a claim parsed from chat text.
# 函数用途: 判断本轮主代理是否拥有真正的本机全盘权限，供文件与命令写边界保持一致。
def _is_local_full_access(agent: object) -> bool:
    home = getattr(agent, "home_paths", None)
    provider = _text(getattr(home, "owner_provider", "")).lower()
    owner_kind = _text(getattr(home, "owner_kind", "")).lower()
    access = (
        _text(getattr(getattr(agent, "config", None), "access_mode", "workspace-write"))
        .lower()
        .replace("_", "-")
    )
    return provider in {"", "local"} and owner_kind in {"", "main"} and access == "full-access"


def _is_main_conversation_task_run(params: object) -> bool:
    attrs = getattr(params, "task_attributes", None)
    if not isinstance(attrs, dict):
        return False
    context_scope = _text(getattr(params, "context_scope", "default")).lower() or "default"
    return bool(
        context_scope == "default"
        and _text(attrs.get("conversation_thread_id"))
        and _text(attrs.get("conversation_task_id"))
    )


# LLM: 缺失路径必须保持“没有事实”，不能经 str(None) 变成 cwd/None；所有
# workspace/owner/task 边界调用方都依赖这个 fail-closed 归一化。
# 函数用途: 把非空结构化路径解析为绝对路径，空值直接返回没有路径。
def _resolved_path(raw: object) -> Path | None:
    value = _text(raw)
    if not value:
        return None
    try:
        return Path(value).expanduser().resolve(strict=False)
    except (OSError, RuntimeError, ValueError):
        return None


# LLM: A child task root is valid only below one of the host-owned task namespaces: the public
# owner tasks tree or this manager's canonical subagent workspace. An arbitrary owner subfolder
# cannot become task authority merely because it is inside the owner wall.
# 函数用途: 核对子代理内部任务目录是否来自框架的标准任务命名空间。
def _is_strict_task_root(
    task_root: Path,
    owner_root: Path,
    agent: object,
) -> bool:
    task_namespaces = [(owner_root / "tasks").resolve(strict=False)]
    manager_workspace = _resolved_path(
        getattr(getattr(agent, "subagents", None), "workspace", None)
    )
    if manager_workspace is not None and _is_relative_to(manager_workspace, owner_root):
        task_namespaces.append((manager_workspace / "tasks").resolve(strict=False))
    return any(
        task_root != namespace and _is_relative_to(task_root, namespace)
        for namespace in task_namespaces
    )


def _is_relative_to(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _string_list(value: object) -> list[str]:
    if isinstance(value, str):
        raw_items = value.split(",")
    elif isinstance(value, list | tuple | set):
        raw_items = value
    else:
        return []
    return [str(item).strip() for item in raw_items if str(item).strip()]


def _run_workspace(params: object) -> dict[str, object]:
    attrs = getattr(params, "task_attributes", None)
    if isinstance(attrs, dict) and isinstance(attrs.get("run_workspace"), dict):
        return dict(attrs["run_workspace"])
    contract = getattr(params, "delivery_contract", None)
    if isinstance(contract, dict) and isinstance(contract.get("task_workspace"), dict):
        return dict(contract["task_workspace"])
    return {}


def runtime_gate_ledger_record_from_archive(
    archive_record: dict[str, object],
) -> RuntimeGateLedgerRecord | None:
    runtime_gate = archive_record.get("runtime_gate")
    if not isinstance(runtime_gate, dict):
        return None
    run_id = _text(archive_record.get("run_id"))
    operation_id = _operation_id(archive_record)
    if not run_id or not operation_id:
        return None
    return RuntimeGateLedgerRecord(
        run_id=run_id,
        task_id=_text(archive_record.get("task_id")),
        operation_id=operation_id,
        tool=_text(archive_record.get("tool")),
        parameters=_dict_value(archive_record.get("parameters")),
        runtime_gate=runtime_gate,
        idempotency_key=_idempotency_key(archive_record, runtime_gate),
        args_hash=_args_hash(archive_record),
        approval_id=_approval_id(archive_record, runtime_gate),
        result_ref=_result_ref(archive_record),
        status=_ledger_status(archive_record, runtime_gate),
    )


def _operation_id(record: Mapping[str, object]) -> str:
    return _text(record.get("operation_id"))


def _idempotency_key(record: Mapping[str, object], runtime_gate: Mapping[str, object]) -> str:
    direct = _text(record.get("idempotency_key"))
    if direct:
        return direct
    evidence = _dict_value(runtime_gate.get("evidence"))
    return _text(evidence.get("idempotency_key"))


def _approval_id(record: Mapping[str, object], runtime_gate: Mapping[str, object]) -> str:
    direct = _text(record.get("approval_id"))
    if direct:
        return direct
    evidence = _dict_value(runtime_gate.get("evidence"))
    return _text(evidence.get("approval_id"))


def _args_hash(record: Mapping[str, object]) -> str:
    direct = _text(record.get("args_hash"))
    if direct:
        return direct
    parameters = _dict_value(record.get("parameters"))
    if not parameters:
        return ""
    arguments = {key: value for key, value in parameters.items() if key not in {"tool", "call_id"}}
    return tool_arguments_hash(arguments)


def _result_ref(record: Mapping[str, object]) -> str:
    for key in ("artifact_ref", "output_path", "source_ref", "path"):
        value = _text(record.get(key))
        if value:
            return value
    return ""


def _ledger_status(record: Mapping[str, object], runtime_gate: Mapping[str, object]) -> str:
    if runtime_gate.get("allowed") is not True:
        return "blocked"
    return "done" if record.get("ok") is True else "failed"


# LLM: 事件流里的完成状态：有审批门按门账口径（未放行即 blocked）；没有门的调用（只读工具、免审批）只按 ok 记 done/failed，
#   不能把"没有门"误记成 blocked。
# 函数用途: 算 tool_completed 事件载荷里的 status。
def _completion_status(record: Mapping[str, object], runtime_gate: Mapping[str, object]) -> str:
    if runtime_gate:
        return _ledger_status(record, runtime_gate)
    return "done" if record.get("ok") is True else "failed"


def _runtime_tool_rate_limit_rows(store: object, run_id: str) -> tuple[dict[str, object], ...]:
    if not hasattr(store, "list_runtime_gate_ledger"):
        return ()
    records = store.list_runtime_gate_ledger(run_id=run_id, limit=500)
    by_identity: dict[tuple[str, str], dict[str, object]] = {}
    for record in records:
        identity = _rate_limit_identity(record)
        if identity is None:
            continue
        row = by_identity.setdefault(identity, _new_rate_limit_row(identity))
        _apply_rate_limit_record(row, record)
    return tuple(by_identity.values())


def _rate_limit_identity(record: object) -> tuple[str, str] | None:
    tool = _text(getattr(record, "tool", ""))
    args_hash = _text(getattr(record, "args_hash", ""))
    return (tool, args_hash) if tool and args_hash else None


def _new_rate_limit_row(identity: tuple[str, str]) -> dict[str, object]:
    tool, args_hash = identity
    return {
        "tool_name": tool,
        "args_hash": args_hash,
        "attempt_timestamps": [],
        "consecutive_failures": 0,
        "last_failure_at": 0.0,
        "last_success_at": 0.0,
        "total_failures": 0,
    }


def _apply_rate_limit_record(row: dict[str, object], record: object) -> None:
    timestamp = float(
        getattr(record, "created_at", 0.0) or getattr(record, "updated_at", 0.0) or 0.0
    )
    if timestamp > 0:
        row["attempt_timestamps"].append(timestamp)
    status = _text(getattr(record, "status", ""))
    if status == TOOL_STATUS_FAILED:
        row["consecutive_failures"] = int(row["consecutive_failures"]) + 1
        row["total_failures"] = int(row["total_failures"]) + 1
        row["last_failure_at"] = timestamp
    if status == TOOL_STATUS_DONE:
        row["consecutive_failures"] = 0
        row["last_success_at"] = timestamp


def _rate_limit_int(value: object) -> int:
    if isinstance(value, bool):
        return 0
    try:
        return max(0, int(value))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0


def _rate_limit_float(value: object) -> float:
    if isinstance(value, bool):
        return 0.0
    try:
        parsed = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0
    return parsed if parsed > 0 else 0.0


def _rate_limit_timestamps(value: object) -> list[float]:
    if not isinstance(value, (list, tuple)):
        return []
    result: list[float] = []
    for item in value:
        ts = _rate_limit_float(item)
        if ts > 0:
            result.append(ts)
    return result


def _merge_rate_limit_row_pair(
    first: Mapping[str, object],
    second: Mapping[str, object],
    *,
    tool: str,
    args_hash: str,
) -> dict[str, object]:
    from collections import Counter

    first_counts = Counter(_rate_limit_timestamps(first.get("attempt_timestamps")))
    second_counts = Counter(_rate_limit_timestamps(second.get("attempt_timestamps")))
    merged_timestamps: list[float] = []
    for ts in sorted(set(first_counts) | set(second_counts)):
        merged_timestamps.extend([ts] * max(first_counts[ts], second_counts[ts]))
    merged = dict(first)
    for key, value in second.items():
        if key not in merged:
            merged[key] = value
    merged["tool_name"] = tool
    merged["args_hash"] = args_hash
    merged["attempt_timestamps"] = merged_timestamps
    merged["consecutive_failures"] = max(
        _rate_limit_int(first.get("consecutive_failures")),
        _rate_limit_int(second.get("consecutive_failures")),
    )
    merged["total_failures"] = max(
        _rate_limit_int(first.get("total_failures")),
        _rate_limit_int(second.get("total_failures")),
    )
    merged["last_failure_at"] = max(
        _rate_limit_float(first.get("last_failure_at")),
        _rate_limit_float(second.get("last_failure_at")),
    )
    merged["last_success_at"] = max(
        _rate_limit_float(first.get("last_success_at")),
        _rate_limit_float(second.get("last_success_at")),
    )
    if "retry_after_until" in first or "retry_after_until" in second:
        merged["retry_after_until"] = max(
            _rate_limit_float(first.get("retry_after_until")),
            _rate_limit_float(second.get("retry_after_until")),
        )
    if (
        str(first.get("circuit_state") or "").strip().lower() == "open"
        or str(second.get("circuit_state") or "").strip().lower() == "open"
    ):
        merged["circuit_state"] = "open"
    else:
        merged.pop("circuit_state", None)
    return merged


def _merged_rate_limit_rows(
    existing: object, persisted: tuple[dict[str, object], ...]
) -> tuple[dict[str, object], ...]:
    by_identity: dict[tuple[str, str], dict[str, object]] = {}
    for item in [*(existing if isinstance(existing, (list, tuple)) else ()), *persisted]:
        if not is_mapping(item):
            continue
        tool = _text(item.get("tool_name") or item.get("tool"))
        args_hash = _text(item.get("args_hash"))
        if not tool or not args_hash:
            continue
        identity = (tool, args_hash)
        previous = by_identity.get(identity)
        if previous is None:
            by_identity[identity] = _merge_rate_limit_row_pair(
                item, item, tool=tool, args_hash=args_hash
            )
        else:
            by_identity[identity] = _merge_rate_limit_row_pair(
                previous, item, tool=tool, args_hash=args_hash
            )
    return tuple(by_identity.values())


def _merged_tool_guardrail_rows(
    existing: object,
    runtime_rows: tuple[dict[str, object], ...],
) -> tuple[dict[str, object], ...]:
    rows: list[dict[str, object]] = []
    for item in [*(existing if isinstance(existing, (list, tuple)) else ()), *runtime_rows]:
        if is_mapping(item):
            rows.append(dict(item))
    return tuple(rows[-256:])


def _dict_value(value: object) -> dict[str, Any]:
    return dict(value) if is_mapping(value) else {}


__all__ = [
    "persist_tool_runtime_ledger",
    "runtime_gate_ledger_record_from_archive",
    "write_boundary_with_runtime_ledger",
]


def business_aggregate_owner_root(agent, params):
    """复用已受理typed scope；逐工具不查空间/项目库，不从模型路径签发读取权限。"""
    from ..conversation.business_contracts import BusinessExecutionContext
    from ..conversation.host_actor import checked_foreground_memory_scope
    from ..memory_store.recall import MemoryRecallScope
    owner = _resolved_path(getattr(getattr(agent, "home_paths", None), "owner_home_dir", None))
    if owner is None:
        return None
    context = getattr(params, "business_context", None)
    if isinstance(context, BusinessExecutionContext) and (context.space_id or context.project_ref):
        return owner
    scope = checked_foreground_memory_scope(agent, params)
    snapshot = getattr(params, "host_session_space", None)
    if type(scope) is MemoryRecallScope and (
            (isinstance(snapshot, dict) and snapshot.get("space_id"))
            or any(kind == "project" for kind, _key in scope.keys)):
        return owner
    attrs = getattr(params, "task_attributes", None)
    if (isinstance(attrs, dict)
            and _resolved_path(attrs.get("host_business_aggregate_owner_root")) == owner):
        return owner
    return None
