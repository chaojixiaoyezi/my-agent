
from __future__ import annotations

# LLM: 本模块承接 ToolExecutor 已授权的同一 ToolRuntimeSnapshot；路径上下文只能收窄，不能重选 handler 或重新冻结可用性。调整时联查 executor、action_policy 及工具作用域回归。
# 模块用途: 准备单次工具的路径、取消、只读执行权威与内置读取范围事实，再调用原快照实现；不负责工具发现或插件装卸。
"""Execute an authorized registry tool after parsing and auth checks."""

import json
from collections.abc import Callable
from copy import copy
from dataclasses import dataclass, field, replace
from hashlib import sha256
from pathlib import Path
from types import MappingProxyType
from typing import Any

from ..backends.bounded_call import BoundedCallExitUnconfirmedError
from ..common.cancellation import ToolCancelled, bind_cancellation_token
from ..common.file_version import StaleFileVersionError
from ..common.log_redaction import redact_sensitive_text
from ..common.nofollow_fs import (
    ManagedFileReadLimitExceeded,
    read_bytes_beneath,
)
from ..common.owner_write_errors import ToolWriteContextUnavailable
from ..concurrency.interrupt import register_interrupt_callback
from ..contracts.gates.network_safety import NetworkEgressPolicy
from ..llm_scale.admission import ExecutionAuthorityLost, require_execution_authority
from ..path_access_policy import (
    PathAccessPolicy,
    business_aggregate_paths_from_boundary,
    data_root_from_boundary,
    delegable_path_decision,
    delegation_receipt,
    effective_owner_scope_root,
    frozen_tool_external_roots,
    in_delegation_owner_root,
    recorded_delegable_scope,
)
from ..user_space.owner_quota import OwnerQuotaChange, OwnerQuotaExceeded, OwnerQuotaUnavailable
from .controlled_exec import ControlledExecToolRequest, execute_controlled_exec_tool
from .models import (
    BaseTool,
    FileWritePolicy,
    ToolFailureStage,
    ToolHandlerOutcome,
    ToolInvocationContext,
    ToolRuntime,
    ToolRuntimeSnapshot,
    apply_tool_execution_facts,
    classify_tool_os_error,
    tool_effect_for_runtime_policy,
)
from .registry_workspace import (
    effective_registry_cwd,
    freeze_workspace_ref,
    workspace_ref_from_boundary,
)
from .runtime_boundary import (
    _resolved_path,
    canonicalize_owner_home_arguments,
    exact_read_boundary_error,
    exact_read_roots,
)
from .workspace_read_scope import build_workspace_read_context
from .workspace_write_scope import build_workspace_write_context
from .write_boundary import (
    BUILTIN_FILE_WRITE_POLICIES,
    RUNTIME_INSTALL_ROOTS_KEY,
    WriteBoundaryDenial,
    file_write_paths,
    validate_write_boundary,
    write_boundary_error_code,
)

# 异常信息最多回 500 字符：超长截断，防堆栈撑爆反馈。
_MAX_EXCEPTION_MESSAGE_CHARS = 500
# package_build（learnpack）按目录读文件打包，相对 source_dir 必须和读写文件工具落在同一个本轮执行目录。
_BOUNDARY_FILE_READ_TOOL_NAMES = frozenset({
    "find_files",
    "list_files",
    "package_build",
    "read_file",
    "search_text",
})
_SANDBOX_WRITE_BOUNDARY_TOOL_NAMES = frozenset({"run_command", "terminal_session", "lsp"})
_BOUNDARY_CONTEXT_TOOL_NAMES = _BOUNDARY_FILE_READ_TOOL_NAMES | _SANDBOX_WRITE_BOUNDARY_TOOL_NAMES
_WORKSPACE_REFRESH_ACTION = "请重新确认工作目录及授权根，在新请求中执行。"


# LLM: 每次调用冻结权限及独立宿主owner身份；缺失身份兼容旧调用，两份非空身份不一致必须在handler前拒绝，不能修改共享handler。
# 类用途: 固定工具参数、工作区、owner 墙和当前执行权威，在真正启动与交接时仍可核对原调用。
@dataclass(frozen=True)
class RegistryToolInvokeRequest:
    host_output_redaction: object | None = field(default=None, kw_only=True, repr=False, compare=False)
    tool_name: str
    arguments: dict[str, Any]
    tools: dict[str, BaseTool]
    workspace_root: Path
    workspace_roots: list[Path] | None
    allowed_tools: list[str] | None
    write_boundary: dict[str, object] | None
    path_access_mode: str = "normal"
    path_dangerous_roots: list[str] | None = None
    owner_scope_root: str = ""
    runtime_snapshot: ToolRuntimeSnapshot | None = None
    owner_type: str = "main_agent"
    cancellation_token: object | None = None
    execution_authority_check: Callable[[], None] | None = None
    human_approval_check: Callable[[], None] | None = None
    tool_dispatch: object | None = None
    # Canonical executor supplies the exact immutable binding selected from the
    # run snapshot. Missing bindings fail closed; this is not a public adapter.
    runtime: ToolRuntime | None = None
    on_handler_started: Callable[[], None] | None = None
    owner_id: str = ""
    registry_owner_id: str = ""
    run_id: str = field(default="", kw_only=True)
    attempt_id: str = field(default="", kw_only=True)
    pending_input_probe: Callable[[], bool] | None = field(default=None, repr=False, compare=False)


# LLM: 只有通过 registry 路径和快照门的宿主请求才能到这里；观察回调不接收参数，也不是授权来源。
# 类用途: 固定真实 handler 派发所需的数据及开始观察回调。
@dataclass(frozen=True)
class AuthorizedToolDispatchRequest:
    tool_name: str
    tool: BaseTool
    tool_params: dict[str, Any]
    workspace_root: Path
    write_boundary: dict[str, object] | None
    sandbox_read_roots: tuple[Path, ...] = ()
    invocation_context: ToolInvocationContext | None = None
    on_handler_started: Callable[[], None] | None = None


@dataclass(frozen=True)
class BoundaryPathCopyRequest:
    params: dict[str, Any]
    boundary: dict[str, object]
    target_key: str
    source_key: str


# 函数用途: 组一条结构化工具错误(批3 长期助手 范式):error 说出了什么错,
#   hint 给可操作下一步,同时写入一等 next_action/effect_outcome 便于渲染与恢复。
def structured_tool_error(
    tool_name: str,
    error: str,
    hint: str,
    *,
    error_code: str,
    next_action: str = "",
    effect_outcome: str = "",
    reported_error_code: str = "",
    error_details: dict[str, Any] | None = None,
) -> ToolHandlerOutcome:
    payload = json.dumps({"error": error, "hint": hint}, ensure_ascii=False)
    resolved_next = str(next_action or hint or "").strip()
    envelope = {"error_details": dict(error_details)} if error_details else {}
    return ToolHandlerOutcome(
        tool_name,
        False,
        payload,
        error_code=error_code,
        reported_error_code=reported_error_code,
        effect_outcome=effect_outcome,
        result_envelope=envelope,
        next_action=resolved_next,
    )


# 函数用途: 写边界校验(越界返回拒绝结果,合规返回 None)。
def _write_boundary_denied(
    request: RegistryToolInvokeRequest, tool_params: dict[str, Any], workspace_roots: tuple[Path, ...],
    *, runtime: ToolRuntime | None = None,
) -> ToolHandlerOutcome | None:
    file_write = _request_file_write_policy(request)
    if file_write is None:
        return None
    boundary_error = validate_write_boundary(
        request.tool_name,
        tool_params,
        workspace_root=request.workspace_root,
        workspace_roots=workspace_roots,
        path_access_mode=request.path_access_mode,
        path_dangerous_roots=request.path_dangerous_roots,
        owner_scope_root=request.owner_scope_root,
        write_boundary=request.write_boundary,
        file_write=file_write,
        resolved_effect=tool_effect_for_runtime_policy(runtime.runtime_policy, tool_params)
        if runtime is not None else "mutating",
    )
    if not boundary_error:
        return None
    return ToolHandlerOutcome(
        request.tool_name, False, boundary_error, error_code=write_boundary_error_code(boundary_error),
        effect_outcome="not_started", result_envelope=getattr(boundary_error, "details", {}),
    )


def _request_file_write_policy(request: RegistryToolInvokeRequest) -> FileWritePolicy | None:
    runtime = request.runtime
    if runtime is None and request.runtime_snapshot is not None:
        runtime = request.runtime_snapshot.runtime(request.tool_name)
    if runtime is not None and runtime.runtime_policy.file_write is not None:
        return runtime.runtime_policy.file_write
    return BUILTIN_FILE_WRITE_POLICIES.get(request.tool_name)


def _uses_boundary_context(request: RegistryToolInvokeRequest) -> bool:
    return request.tool_name in _BOUNDARY_CONTEXT_TOOL_NAMES or _request_file_write_policy(request) is not None


def frozen_tool_workspace_denial(
    tool_name: str,
    arguments: dict[str, Any],
    boundary: dict[str, object] | None,
    *,
    file_write: FileWritePolicy | None = None,
) -> WriteBoundaryDenial | None:
    """审批前和实际派发共用同一次请求冻结的目录身份。"""
    if not boundary or "workspace_ref" not in boundary:
        return None
    file_write = file_write or BUILTIN_FILE_WRITE_POLICIES.get(tool_name)
    if tool_name not in _BOUNDARY_CONTEXT_TOOL_NAMES and file_write is None:
        return None
    workspace = workspace_ref_from_boundary(boundary)
    if workspace is None:
        reason = "invalid_workspace_ref"
    elif not workspace.is_current():
        reason = "workspace_root_changed"
    else:
        if all(root == workspace.root for root in workspace.roots):
            return None
        paths = file_write_paths(file_write, arguments)
        if not paths:
            raw_path = (arguments.get("working_dir") or arguments.get("cwd")
                        or arguments.get("path") or arguments.get("directory"))
            paths = [raw_path] if isinstance(raw_path, str) else []
        for path in paths:
            try:
                target = workspace.root / Path(path.strip()).expanduser()
                if workspace.includes_replaced_root(target):
                    break
            except (RuntimeError, ValueError) as exc:
                error_type = type(exc.__cause__ or exc).__name__
                next_action = "请检查目标路径，传入已确认工作目录中的有效相对路径或已授权的绝对路径。"
                return WriteBoundaryDenial(
                    f"目标路径解析失败（{error_type}），本次调用未执行。{next_action}",
                    "TOOL_INVALID_ARGUMENTS",
                    details={"reason": "workspace_target_resolution_failed", "error_type": error_type,
                             "side_effect": "not_started", "next_action": next_action},
                )
        else:
            return None
        reason = "workspace_target_root_changed"
    summary = "工作目录引用无效" if workspace is None else "冻结的工作目录或目标根已变化"
    return WriteBoundaryDenial(
        f"{summary}，本次调用未执行。{_WORKSPACE_REFRESH_ACTION}", "PATH_OUTSIDE_WORKSPACE",
        details={"reason": reason, "side_effect": "not_started", "next_action": _WORKSPACE_REFRESH_ACTION},
    )


def frozen_tool_path_refusal(tool_name, arguments, boundary, workspace_root, owner_scope, *,
                            run_id: str = "", attempt_id: str = "", file_write: FileWritePolicy | None = None):
    """启动前复核已记录身份；确认等待期间替换的根也不能进入 handler。"""
    scope = recorded_delegable_scope(boundary.get("delegable_scope"), owner_scope=owner_scope)
    if scope is None:
        return None
    if tool_name == "terminal_session" and arguments.get("action") != "start":
        return None
    shell = tool_name in _SANDBOX_WRITE_BOUNDARY_TOOL_NAMES
    cwd = effective_registry_cwd(workspace_root, boundary)
    paths = ([arguments.get("working_dir") or arguments.get("cwd") or str(cwd)] if shell
             else file_write_paths(file_write or BUILTIN_FILE_WRITE_POLICIES.get(tool_name), arguments))
    for value in paths:
        if not isinstance(value, str) or not value.strip():
            continue
        target = cwd / Path(value).expanduser()
        if in_delegation_owner_root(scope, target):
            continue
        decision = delegable_path_decision(scope, target, purpose="shell" if shell else "write")
        if decision.allowed or (scope.declared_roots is None and not owner_scope and decision.root is None):
            continue
        task_dir = boundary.get("task_dir")
        details = decision.refusal(target, task_dir=Path(task_dir) if isinstance(task_dir, str) and task_dir else None)
        details.update(delegation_receipt(scope, boundary, run_id=run_id, attempt_id=attempt_id))
        return details
    return None


def _delegable_tool_boundary(request):
    boundary = request.write_boundary or {}
    scope = recorded_delegable_scope(boundary.get("delegable_scope"), owner_scope=request.owner_scope_root)
    if scope is None or not _uses_boundary_context(request):
        return request
    if request.tool_name == "terminal_session" and request.arguments.get("action") in {"close", "resize"}:
        return request
    if scope.declared_roots is None and not request.owner_scope_root:
        return request
    purpose = "shell" if request.tool_name in _SANDBOX_WRITE_BOUNDARY_TOOL_NAMES else "write"
    narrowed = dict(boundary)
    for key in ("allowed_write_roots", "product_write_roots", "capability_write_roots",
                "execution_workspace_roots"):
        if isinstance(boundary.get(key), (list, tuple)):
            narrowed[key] = [
                value for value in boundary[key] if isinstance(value, (str, Path))
                and (in_delegation_owner_root(scope, Path(value))
                     or delegable_path_decision(scope, Path(value), purpose=purpose).allowed)
            ]
    return replace(request, write_boundary=narrowed)


# LLM: Exact read scope is enforced before any filesystem handler runs.  The
# owner policy remains a broad outer fence; it cannot substitute for a task's
# narrower, explicitly granted source view.
# 函数用途: 精确读取模式下只放行 allowed_read_roots 本身或其子路径，越界时无副作用拒绝。
def _read_boundary_denied(
    request: RegistryToolInvokeRequest,
    tool_params: dict[str, Any],
) -> ToolHandlerOutcome | None:
    error = exact_read_boundary_error(
        request.tool_name,
        tool_params,
        workspace_root=request.workspace_root,
        write_boundary=request.write_boundary,
    )
    if not error:
        return None
    return structured_tool_error(
        request.tool_name,
        "read_scope_forbidden",
        error,
        error_code="TOOL_PERMISSION_DENIED",
    )


# LLM: invoke只消费已冻结runtime/handler；先核独立宿主owner身份，再沿原快照/owner墙裁决，不从模型arguments补身份或重选授权。
# 函数用途: 核对调用绑定、收窄工作目录与读写边界，再执行真实工具；取消上下文随调用传入，实际掉线由绑定的工具返回，不把可用性探针当作撤销。
def invoke_registry_tool(request: RegistryToolInvokeRequest) -> ToolHandlerOutcome:
    redaction = request.host_output_redaction
    if redaction is None:
        return _invoke_registry_tool(request)
    from ..common.log_redaction import configured_secret_redaction
    from .host_output_redaction import redact_host_tool_outcome
    with configured_secret_redaction(redaction.snapshot.secret_values):
        outcome = _invoke_registry_tool(request)
        effective_redaction = redaction
        cred_use = getattr(redaction, "_credential_use", None)
        turn_red = getattr(cred_use, "turn_redaction", None)
        if turn_red is not None and getattr(turn_red, "active", False):
            effective_redaction = redaction.with_credential_values(
                getattr(turn_red.redaction.snapshot.secret_values, "credential_values", ())
            )
        return redact_host_tool_outcome(
            outcome,
            snapshot=effective_redaction.snapshot,
            force_default=effective_redaction.force_default,
        )


def _invoke_registry_tool(request: RegistryToolInvokeRequest) -> ToolHandlerOutcome:
    if request.owner_id and request.registry_owner_id and request.owner_id != request.registry_owner_id:
        return apply_tool_execution_facts(
            structured_tool_error(
                request.tool_name, "owner_mismatch", "调用身份与工具注册表归属不一致，已拒绝执行。",
                error_code="TOOL_PERMISSION_DENIED",
            ),
            failure_stage=ToolFailureStage.RUNTIME_GATE,
            handler_executed=False,
        )
    boundary = request.write_boundary or {}
    if boundary.get("child_memory_owner"):
        from ..common.owner_memory import (
            CHILD_MEMORY_REFUSAL,
            CHILD_MEMORY_WRITE_DENIED,
            MEMORY_WRITE_TOOLS,
        )

        if request.tool_name in MEMORY_WRITE_TOOLS:
            return apply_tool_execution_facts(
                ToolHandlerOutcome(request.tool_name, False, CHILD_MEMORY_REFUSAL,
                                   error_code=CHILD_MEMORY_WRITE_DENIED, effect_outcome="not_started"),
                failure_stage=ToolFailureStage.RUNTIME_GATE, handler_executed=False,
            )
    if "workspace_ref" in boundary and (denial := frozen_tool_workspace_denial(
        request.tool_name, request.arguments, boundary, file_write=_request_file_write_policy(request),
    )):
        outcome = structured_tool_error(
            request.tool_name, str(denial), str(denial.details["next_action"]), error_code=denial.code,
        )
        outcome.result_envelope = denial.details
        return apply_tool_execution_facts(
            outcome, failure_stage=ToolFailureStage.RUNTIME_GATE, handler_executed=False,
        )
    if "delegable_scope" in boundary:
        refusal = frozen_tool_path_refusal(request.tool_name, request.arguments, boundary,
                                           request.workspace_root, request.owner_scope_root,
                                           run_id=request.run_id, attempt_id=request.attempt_id,
                                           file_write=_request_file_write_policy(request))
        if refusal is not None:
            message = "已冻结的写根不可用。请在任务输出目录准备文件，由父级核验后应用到原目标。"
            return apply_tool_execution_facts(
                ToolHandlerOutcome(request.tool_name, False, message, error_code=str(refusal["code"]),
                                   effect_outcome="not_started", result_envelope=refusal),
                failure_stage=ToolFailureStage.RUNTIME_GATE, handler_executed=False,
            )
    request = _with_effective_registry_workspace(_delegable_tool_boundary(request))
    runtime = request.runtime
    if runtime is None and request.runtime_snapshot is not None:
        runtime = request.runtime_snapshot.runtime(request.tool_name)
    if runtime is None or request.runtime_snapshot is None:
        return apply_tool_execution_facts(
            structured_tool_error(
                request.tool_name,
                "canonical runtime binding is missing",
                "只能从本轮 ToolRuntimeSnapshot 选择工具；请重新建立运行快照。",
                error_code="TOOL_NOT_IN_RUNTIME_SNAPSHOT",
            ),
            failure_stage=ToolFailureStage.RUNTIME_GATE,
            handler_executed=False,
        )
    tool = runtime.handler

    tool_params = _tool_params_for_execution(
        request.tool_name,
        request.arguments,
        request.allowed_tools,
    )
    tool_params = _with_task_workspace_relative_path(tool_params, request)
    exact_roots = exact_read_roots(request.write_boundary, request.workspace_root)
    state_context = None
    if exact_roots is not None and request.tool_name == 'process_session' and tool_params.get('action') in ('status', 'wait'):
        from .process_sessions import ProcessSessionTool

        if type(tool) is ProcessSessionTool:
            candidate = _invocation_context(request)
            if tool.exact_state_admitted(tool_params, candidate):
                state_context = candidate
    # 旧句柄没有启动时精确读范围证明；不能将同会话身份升级为内容读权。停止/关闭仍按原控制权限执行。
    if exact_roots is not None and (request.tool_name == "lsp" or (
        request.tool_name == "terminal_session" and tool_params.get("action") not in {"resize", "close"}
    ) or (request.tool_name == "process_session" and tool_params.get("action") != "stop" and state_context is None
    ) or (request.tool_name == "controlled_exec" and tool_params.get("apply") is True)):
        blocked = structured_tool_error(request.tool_name,
                "EXACT_PROCESS_READ_SCOPE_UNSUPPORTED: 当前进程入口不能强制本次精确读取范围。",
                "本次未执行；请使用精确范围内的文件工具，或在已授权工作目录使用 run_command。",
                error_code="SANDBOX_UNAVAILABLE")
        blocked.effect_outcome = "not_started"
        return apply_tool_execution_facts(blocked,
            failure_stage=ToolFailureStage.RUNTIME_GATE, handler_executed=False)
    read_denied = _read_boundary_denied(request, tool_params)
    if read_denied is not None:
        return apply_tool_execution_facts(
            read_denied,
            failure_stage=ToolFailureStage.RUNTIME_GATE,
            handler_executed=False,
        )
    workspace_roots = _workspace_roots_for_invocation(request)
    sandbox_read_roots = _sandbox_read_roots_for_invocation(request)
    not_ready = _active_child_output_not_ready_result(request, tool_params)
    if not_ready is not None:
        return apply_tool_execution_facts(
            not_ready,
            failure_stage=ToolFailureStage.RUNTIME_GATE,
            handler_executed=False,
        )
    boundary_denied = _write_boundary_denied(request, tool_params, workspace_roots, runtime=runtime)
    if boundary_denied is not None:
        return apply_tool_execution_facts(
            boundary_denied,
            failure_stage=ToolFailureStage.RUNTIME_GATE,
            handler_executed=False,
        )

    if request.tool_name in {"run_command", "terminal_session"}:
        from .active_service_guard import active_service_stop_denial, guarded_command_text
        root = data_root_from_boundary(request.write_boundary)
        guard = active_service_stop_denial(guarded_command_text(request.tool_name, tool_params), data_root=root,
            foreground_admin_full_access=(request.write_boundary or {}).get("foreground_admin_full_access") is True,
            service_root=Path((request.write_boundary or {})["host_active_service_root"]) if (request.write_boundary or {}).get("host_active_service_root") else None) if root is not None else None
        if guard is not None:
            return apply_tool_execution_facts(ToolHandlerOutcome(request.tool_name, False, guard["next_step"],
                error_code=guard["error_code"], effect_outcome="not_started", result_envelope=guard),
                failure_stage=ToolFailureStage.RUNTIME_GATE, handler_executed=False)
    execution_tool = _request_local_tool_for_invocation(
        tool,
        request=request,
        workspace_roots=workspace_roots,
    )
    file_receipt = _file_path_receipt(request, execution_tool, tool_params)
    outcome = _execute_with_temporary_tool_context(
        execution_tool,
        workspace_roots=workspace_roots,
        allowed_private_hosts=_boundary_string_tuple(request.write_boundary, "allowed_private_hosts"),
        allow_private_resolution=_boundary_bool(request.write_boundary, "allow_private_resolution"),
        callback=lambda: execute_authorized_tool(
            AuthorizedToolDispatchRequest(
                tool_name=request.tool_name,
                tool=execution_tool,
                tool_params=tool_params,
                workspace_root=request.workspace_root,
                write_boundary=request.write_boundary,
                sandbox_read_roots=sandbox_read_roots,
                invocation_context=state_context or _invocation_context(request),
                on_handler_started=request.on_handler_started,
            )
        ),
    )
    if exact_roots is not None and request.tool_name in {"process_session", "terminal_session"}:
        # 控制回执也可能夹带旧stdout/command；只投影实际控制事实，不清除原失败或unknown副作用。
        try:
            payload = json.loads(outcome.output)
        except (TypeError, ValueError):
            payload = {}
        keys = {"session_id", "status", "exit_code", "columns", "rows", "signal", "confirmed",
                "stop_requested", "termination_confirmed", "cleanup_confirmed"}
        if state_context is not None:
            keys |= {'wait_timed_out', 'wait_yielded'}
        safe = {key: value for key, value in payload.items()
                if key in keys and type(value) in (str, bool, int, float, type(None))} if isinstance(payload, dict) else {}
        safe["content_withheld_reason"] = 'EXACT_PROCESS_STATE_ONLY' if state_context else "EXACT_HANDLE_READ_SCOPE_UNVERIFIED"
        safe["next_action"] = ('此精确入口只返回自有进程状态/退出事实，未读取输出；保留原句柄有界等待或停止。' if state_context
                              else "旧句柄缺少启动读取范围证明，内容未公开；请在原授权上下文核验控制结果，未知结果禁止盲目重试。")
        if outcome.error_code:
            safe["error_code"] = outcome.error_code
            if state_context is not None:
                safe["reason_code"] = ("PROCESS_SESSION_AUTHORITY_UNREADABLE"
                    if outcome.error_code == "PROCESS_SESSION_AUTHORITY_UNREADABLE"
                    else "EXACT_PROCESS_SCOPE_UNVERIFIED")
                safe["side_effect_state"] = "not_started"
                safe["next_action"] = "原启动身份或权威记录在派发时不能核实，未读取日志或发送控制；保留原句柄，稍后在原运行内核验，禁止另起进程替代未知结果。"
        outcome.output = json.dumps(safe, ensure_ascii=False)
        observation = outcome.result_envelope.get("progress_observation") if state_context is not None else None
        outcome.result_envelope = {"exact_read_scope": {"content_withheld": True,
            "reason_code": safe.get("reason_code") or ('EXACT_PROCESS_STATE_ONLY' if state_context else "EXACT_HANDLE_READ_SCOPE_UNVERIFIED")}}
        if isinstance(observation, dict):
            outcome.result_envelope["progress_observation"] = observation
    if outcome.ok and file_receipt:
        envelope = outcome.result_envelope or {}
        actual = envelope.get("resolved_path") or envelope.get("path")
        if isinstance(actual, str) and Path(actual).is_absolute():
            file_receipt["resolved_path"] = actual
        outcome.result_envelope = {**envelope, **file_receipt}
    return outcome


def _file_path_receipt(request, tool, params) -> dict:
    file_write = _request_file_write_policy(request)
    if file_write is None and request.tool_name not in _BOUNDARY_FILE_READ_TOOL_NAMES:
        return {}
    resolver = getattr(tool, "resolve_write_path" if file_write else "resolve_path", None)
    if resolver is None:
        return {}
    paths = file_write_paths(file_write, params)
    if not paths:
        if file_write is not None:
            return {}
        raw = params.get("path") or params.get("source_dir") or params.get("directory") or "."
        if not isinstance(raw, str):
            return {}
        paths = [raw]
    try:
        resolved = [str(resolver(path)) for path in paths]
    except (OSError, RuntimeError, ValueError):
        return {}
    boundary = request.write_boundary or {}
    frozen = workspace_ref_from_boundary(boundary) or freeze_workspace_ref(request.workspace_root)
    return {
        "requested_path": boundary.get("_workspace_requested_path", paths[0] if len(paths) == 1 else paths),
        "resolved_path": resolved[0] if len(resolved) == 1 else resolved,
        "workspace_ref": frozen.workspace_ref if frozen is not None else ""}


# LLM: 读取/写入范围只读当前请求的宿主字段，与业务 arguments 分离；沿原墙外授权派生，不按 workspace 列表猜权限。
#   写入上下文只在插件代理协商且工具声明写效果时才下发（见 PluginProxyTool._request_meta）。
#   内置文件读门的原exact范围与墙外授权另外冻结；插件cwd读取上下文不得冒充所有文件工具的范围。
# 函数用途: 冻结本次调用的执行权、取消、文件范围与本人公开权限事实，不修改共享 handler或增加授权。
def _invocation_context(request: RegistryToolInvokeRequest) -> ToolInvocationContext:
    policy = PathAccessPolicy.from_values(mode=request.path_access_mode, dangerous_roots=request.path_dangerous_roots,
                                         owner_scope_root=request.owner_scope_root,
                                         agent_home_root=data_root_from_boundary(request.write_boundary),
                                         business_aggregate_roots=business_aggregate_paths_from_boundary(request.write_boundary),
                                         foreground_admin_full_access=(request.write_boundary or {}).get("foreground_admin_full_access") is True)
    return ToolInvocationContext(
        host_output_redaction=request.host_output_redaction,
        runtime_snapshot=_invocation_snapshot(request), cancellation_token=request.cancellation_token,
        pending_input_probe=request.pending_input_probe,
        execution_authority_check=request.execution_authority_check, tool_dispatch=request.tool_dispatch,
        human_approval_check=request.human_approval_check,
        execution_permission_context=_execution_permission_context(request),
        workspace_read_context=build_workspace_read_context(
            cwd=request.workspace_root, write_boundary=request.write_boundary, path_policy=policy,
            granted_external_roots=frozen_tool_external_roots(request.write_boundary, request.owner_scope_root, purpose="write"),
        ),
        workspace_write_context=build_workspace_write_context(
            cwd=request.workspace_root, write_boundary=request.write_boundary, path_policy=policy,
        ),
        exact_process_state_only=(request.tool_name == 'process_session'
            and request.arguments.get('action') in ('status', 'wait')
            and exact_read_roots(request.write_boundary, request.workspace_root) is not None),
    )


# LLM: 只消费执行器本次请求；builtin读字段复用原exact/granted解析并与预检工作根求交，None和空根分开。
#   tuple/MappingProxy只运输只读事实，不改变授权；F5须另标插件cwd范围，不得热读Agent当前参数。
# 函数用途: 冻结网络、Shell及内置文件读取范围，供本人发现准确说明本次路径门，不执行文件操作。
def _execution_permission_context(request: RegistryToolInvokeRequest):
    boundary = request.write_boundary if isinstance(request.write_boundary, dict) else {}
    read_roots = exact_read_roots(boundary, request.workspace_root)
    external = frozen_tool_external_roots(boundary, request.owner_scope_root, purpose="write")
    workspace = _normalized_roots(request.workspace_root, request.workspace_roots)
    external = tuple(dict.fromkeys(first if first.is_relative_to(second) else second
        for first in external for second in workspace
        if first.is_relative_to(second) or second.is_relative_to(first)))
    permissions = boundary.get("effective_permissions") or {}
    child_network = permissions.get("network_enabled", True) if isinstance(permissions, dict) else True
    raw_scope = boundary.get("network_scope")
    scope = tuple(value for value in raw_scope if isinstance(value, str)) if isinstance(raw_scope, (list, tuple)) else ()
    return MappingProxyType({
        "builtin_read_scope_mode": "exact" if read_roots is not None else "policy",
        "builtin_read_roots": read_roots,
        "builtin_read_external_roots": external,
        "network_access_mode": str(boundary.get("network_access_mode") or "inherit"),
        "network_enabled": child_network is not False and boundary.get("network_access_mode") != "disabled",
        "shell_access_mode": str(boundary.get("shell_access_mode") or ""),
        "network_scope": scope,
    })


def _with_effective_registry_workspace(
    request: RegistryToolInvokeRequest,
) -> RegistryToolInvokeRequest:
    """Apply the typed per-run cwd before any path validation or execution."""

    selected = effective_registry_cwd(request.workspace_root, request.write_boundary)
    if selected == Path(request.workspace_root).resolve(strict=False):
        return request
    return replace(request, workspace_root=selected)


# LLM: Registry handlers are shared across concurrent TUI requests. Any request-scoped workspace
# or private-network field must be applied to a shallow copy; Terminal also needs its nested
# ShellTool copied so one request cannot mutate another request's permissions.
# 函数用途: 为本次工具调用复制带可变权限字段的 handler，避免单 Gateway 并发串目录或私网授权。
def land_accepted_workspace_file(registry, boundary, destination, payload: bytes | None, *,
                                 max_bytes: int, accepted_digest: str) -> tuple[str, str, str]:
    """经本轮普通写边界发布已核验的字节，遇到其它内容时不覆盖。

    目标已存在时只按同一受保护解析结果读回并比对已采用摘要（只读 already_landed / conflict），
    不需要暂存字节；目标缺失时才要求 payload（已核验与 accepted_digest 一致），否则返回 source_missing。
    """
    from ._filesystem_write import _atomic_write_bytes, _system_ledger_write_error
    from ._persona_write_guard import _persona_approval_write_error, _persona_injection_write_error

    workspace = workspace_ref_from_boundary(boundary)
    prototype = registry.tools.get("write_file")
    if workspace is None or prototype is None or not workspace.is_current():
        return "scope_blocked", "", "PATH_OUTSIDE_WORKSPACE"
    request = RegistryToolInvokeRequest(
        tool_name="write_file", arguments={"path": str(destination)}, tools=registry.tools,
        workspace_root=workspace.root, workspace_roots=list(workspace.roots),
        allowed_tools=None, write_boundary=boundary, path_access_mode=registry.path_access_mode,
        path_dangerous_roots=registry.path_dangerous_roots,
        owner_scope_root=effective_owner_scope_root(write_boundary=boundary, registry_scope=registry.owner_scope_root),
    )
    refusal = frozen_tool_path_refusal("write_file", request.arguments, boundary, workspace.root, request.owner_scope_root)
    if refusal:
        return "scope_blocked", "", str(refusal["code"])
    request = _delegable_tool_boundary(request)
    roots = _workspace_roots_for_invocation(request)
    if error := _write_boundary_denied(request, request.arguments, roots):
        return "scope_blocked", "", error.error_code
    tool = _request_local_tool_for_invocation(prototype, request=request, workspace_roots=roots)
    try:
        target = tool.resolve_write_path(destination)
        root = next((item for item in (workspace.root, *workspace.roots)
                     if target != item and target.is_relative_to(item)), None)
        if root is None or workspace.identity_for(root) is None or Path(destination) != target:
            return "scope_blocked", "", "PATH_OUTSIDE_WORKSPACE"
        relative = target.relative_to(root)
    except (OSError, ValueError, RuntimeError) as error:
        return "scope_blocked", "", getattr(error, "access_code", "") or "WRITE_FORBIDDEN"
    try:
        present = read_bytes_beneath(root, relative.parts, max_bytes=max_bytes)
        if present is None:
            if payload is None:
                return "source_missing", "", ""
            if _system_ledger_write_error(target):
                return "scope_blocked", "", "WRITE_FORBIDDEN"
            if _persona_approval_write_error(target, tool.protected_persona_root):
                return "scope_blocked", "", "PERSONA_WRITE_REQUIRES_TOOL"
            if _persona_injection_write_error(target, payload.decode("utf-8", errors="replace")):
                return "scope_blocked", "", "PERSONA_INJECTION_BLOCKED"
            try:
                with tool.quota_changes([OwnerQuotaChange(target, len(payload))]):
                    if workspace.identity_for(root) is None or target.resolve(strict=False) != target:
                        return "scope_blocked", "", "PATH_OUTSIDE_WORKSPACE"
                    _atomic_write_bytes(target, payload, create_only=True, expected_version="absent")
            except (FileExistsError, StaleFileVersionError):
                return _existing_workspace_file(root, relative.parts, accepted_digest, max_bytes=max_bytes)
            actual = read_bytes_beneath(root, relative.parts, max_bytes=max_bytes)
            if actual == payload:
                return "landed", sha256(payload).hexdigest(), ""
            return "conflict", sha256(actual).hexdigest() if actual is not None else "", ""
        present_digest = sha256(present).hexdigest()
        return ("already_landed" if present_digest == accepted_digest else "conflict"), present_digest, ""
    except ManagedFileReadLimitExceeded:
        return "conflict", "", ""
    except (OwnerQuotaExceeded, OwnerQuotaUnavailable, OSError, ValueError, RuntimeError) as error:
        return "landing_unverified", "", type(error).__name__


def _existing_workspace_file(root: Path, parts: tuple[str, ...], accepted_digest: str, *,
                             max_bytes: int) -> tuple[str, str, str]:
    content = read_bytes_beneath(root, parts, max_bytes=max_bytes)
    if content is None:
        return "landing_unverified", "", "FileNotFoundError"
    digest = sha256(content).hexdigest()
    return ("already_landed" if digest == accepted_digest else "conflict"), digest, ""


def _request_local_tool_for_invocation(
    tool: BaseTool,
    *,
    request: RegistryToolInvokeRequest,
    workspace_roots: list[Path] | None,
) -> BaseTool:
    """Return a request-local handler view without mutating the shared registry."""

    terminal_shell = (
        getattr(tool, "shell_tool", None)
        if request.tool_name == "terminal_session"
        else None
    )
    needs_workspace_copy = _uses_boundary_context(request) and (
        hasattr(tool, "workspace_root") or hasattr(terminal_shell, "workspace_root")
    )
    needs_network_copy = hasattr(tool, "allowed_private_hosts") or hasattr(
        tool, "allow_private_resolution"
    ) or hasattr(tool, "network_egress_policy")
    if not needs_workspace_copy and not needs_network_copy:
        return tool
    scoped = copy(tool)
    scoped._host_output_redaction = request.host_output_redaction
    if hasattr(scoped, "network_egress_policy"):
        # Layer 3：宿主工具按本次 boundary 的 owner 出站策略逐跳裁决（与命令代理同一判定函数）。
        scoped.network_egress_policy = _boundary_network_egress(request.write_boundary)
    if request.tool_name == "terminal_session" and hasattr(scoped, "shell_tool"):
        scoped.shell_tool = copy(scoped.shell_tool)
        scoped.shell_tool._host_output_redaction = request.host_output_redaction
    if needs_workspace_copy:
        workspace_target = (
            scoped.shell_tool
            if request.tool_name == "terminal_session" and hasattr(scoped, "shell_tool")
            else scoped
        )
        workspace_target.workspace_root = request.workspace_root
        if hasattr(workspace_target, "workspace_ref"):
            workspace_target.workspace_ref = workspace_ref_from_boundary(request.write_boundary)
        if workspace_roots is not None and hasattr(workspace_target, "workspace_roots"):
            workspace_target.workspace_roots = list(workspace_roots)
    configured_policy = getattr(
        scoped.shell_tool
        if request.tool_name == "terminal_session" and hasattr(scoped, "shell_tool")
        else scoped,
        "path_access_policy",
        None,
    )
    # 请求可以把 owner 墙收得更窄，但缺失的请求字段绝不能擦掉注册时已有的
    # owner 墙。生产调用通常显式携带该值；保留更严格的 handler 配置可让低层
    # 调用、旧快照或不完整自定义入口继续 fail closed，而不会变成跨 owner 读取。
    effective_owner_scope = request.owner_scope_root or getattr(
        configured_policy, "owner_scope_root", ""
    )
    # 数据根沿用工具注册时按宿主 owner home 定好的那个（H3 二审：不能退回环境变量）。
    dynamic_policy = PathAccessPolicy.from_values(
        mode=request.path_access_mode,
        dangerous_roots=request.path_dangerous_roots,
        owner_scope_root=effective_owner_scope,
        agent_home_root=getattr(configured_policy, "agent_home_root", None),
        foreground_admin_full_access=(request.write_boundary or {}).get("foreground_admin_full_access") is True,
        host_exclusive_roots=getattr(configured_policy, "host_exclusive_roots", ()) ,
        business_aggregate_roots=tuple(dict.fromkeys((*getattr(configured_policy, "business_aggregate_roots", ()),
            *business_aggregate_paths_from_boundary(request.write_boundary)))),
    )
    process_tool = scoped.shell_tool if request.tool_name == "terminal_session" and hasattr(scoped, "shell_tool") else scoped
    if dynamic_policy.foreground_admin_full_access is True:
        from ..path_access_policy import retained_host_exclusive_paths
        declared = {Path(value).resolve(strict=False) for value in (request.write_boundary or {}).get("host_foreground_config_sources", ())}
        custom_hidden = tuple(Path(value).resolve(strict=False) for value in (request.write_boundary or {}).get("host_foreground_custom_hidden_roots", ()))
        retained = tuple(path for path in retained_host_exclusive_paths(dynamic_policy.host_exclusive_roots,
            dynamic_policy.agent_home_root, foreground_admin_full_access=True) if path not in declared)
        dynamic_policy = replace(dynamic_policy, host_exclusive_roots=tuple(dict.fromkeys((*retained, *custom_hidden))))
    if hasattr(process_tool, "host_exclusive_paths"):
        # 私有HOME规则会重新放行owner整根；聚合库沿原hidden_paths在owner放行后拒绝。
        paths = tuple(process_tool.host_exclusive_paths)
        if dynamic_policy.foreground_admin_full_access is True:
            paths = retained_host_exclusive_paths(paths, dynamic_policy.agent_home_root, foreground_admin_full_access=True)
            paths = tuple(path for path in paths if Path(path).resolve(strict=False) not in declared)
        unavailable = ()
        if dynamic_policy.foreground_admin_full_access is True and request.host_output_redaction is not None:
            # 仅保留本次未解析来源的精确文件，不能恢复配置父目录整根遮罩或阻断健康诊断。
            unavailable = tuple(status.source_path for status in request.host_output_redaction.snapshot.unavailable_sources
                if status.source_path is not None)
        process_tool.host_exclusive_paths = tuple(dict.fromkeys((*paths, *dynamic_policy.business_aggregate_roots,
            *(custom_hidden if dynamic_policy.foreground_admin_full_access is True else ()), *unavailable)))
    if hasattr(scoped, "path_access_policy"):
        scoped.path_access_policy = dynamic_policy
    if request.tool_name == "terminal_session" and hasattr(scoped, "shell_tool"):
        scoped.shell_tool.path_access_policy = dynamic_policy
    if request.tool_name in {"run_command", "terminal_session"}:
        process_tool = getattr(scoped, "shell_tool", scoped)
        # 网络总开关只由宿主 boundary 下发，文件 full-access 或一次工具审批不能覆盖。
        process_tool._sandbox_network_access = (request.write_boundary or {}).get("network_access_mode") != "disabled"
        # Layer 3：owner 出站记录只由宿主 boundary 下发；本次授权的内网主机并入记录，命令代理与宿主工具同一授权口径。
        process_tool._sandbox_network_egress = _sandbox_network_egress_record(request.write_boundary)
        process_tool._sandbox_exact_read_scope = exact_read_roots(request.write_boundary, request.workspace_root) is not None
        # 宿主按本次不可变 boundary 下发祖先只读范围；它可被更具体正式写根覆盖，和精确锁分开。
        process_tool._sandbox_forbidden_write_roots = tuple(
            Path(value) for value in _boundary_path_strings(request.write_boundary or {}, "forbidden_write_roots")
        )
    # LLM: owner 墙以外的硬拦（危险目录、凭据文件）仍由 policy 裁决；这里只把"宿主本轮已授权的
    #   墙外工作根"单独交给 handler，让它和中央路径门用同一份授权事实。
    # 人类: 只能由 registry 逐次下发，模型参数与 workspace_roots 都不能产生这个白名单。
    if hasattr(scoped, "granted_external_roots"):
        scoped.granted_external_roots = frozen_tool_external_roots(
            request.write_boundary, effective_owner_scope,
            purpose="shell" if request.tool_name in _SANDBOX_WRITE_BOUNDARY_TOOL_NAMES else "write",
        )
    if (
        request.tool_name == "terminal_session"
        and hasattr(scoped.shell_tool, "granted_external_roots")
    ):
        scoped.shell_tool.granted_external_roots = frozen_tool_external_roots(
            request.write_boundary, effective_owner_scope, purpose="shell",
        )
    return scoped


# LLM: 生产调用总会携带 registry 快照；缺失快照绝不能按进程级工具表重建权限。
# 函数用途: 为 execute_scoped 提供不可变请求上下文，避免目录工具回读全局注册表。
def _invocation_snapshot(request: RegistryToolInvokeRequest) -> ToolRuntimeSnapshot:
    if request.runtime_snapshot is not None:
        return request.runtime_snapshot
    raise RuntimeError("canonical tool invocation requires a runtime snapshot")


def _tool_params_for_execution(
    tool_name: str,
    arguments: dict[str, Any],
    allowed_tools: list[str] | None,
) -> dict[str, Any]:
    """Project already-validated canonical arguments into the handler seam."""

    params = dict(arguments)
    if tool_name == "read_file" and allowed_tools is not None:
        params["__allowed_tools"] = list(allowed_tools)
    return params


def _with_task_workspace_relative_path(
    params: dict[str, Any],
    request: RegistryToolInvokeRequest,
) -> dict[str, Any]:
    return canonicalize_owner_home_arguments(
        request.tool_name,
        params,
        request.write_boundary,
    )


# LLM: 活跃 child 的声明产物尚未就绪时只允许等待生命周期事件；不得轮询内部
# 文件或返回模型可执行的查询工具调用。
# 函数用途: 为尚在生成中的子代理产物返回可恢复、无副作用的读取失败。
def _active_child_output_not_ready_result(
    request: RegistryToolInvokeRequest,
    params: dict[str, Any],
) -> ToolHandlerOutcome | None:
    if request.tool_name != "read_file" or not isinstance(request.write_boundary, dict):
        return None
    target = _resolved_path(params.get("path"), request.workspace_root)
    if target is None or target.exists():
        return None
    if not _path_matches_boundary_refs(target, request.write_boundary.get("locked_files"), request.workspace_root):
        return None
    payload = {
        "ok": False,
        "error": "active_child_output_not_ready",
        "message": "Requested path is a declared output for a currently active child agent and is not ready yet.",
        "path": str(target),
        "next_action": "await_direct_child_lifecycle_event",
        "result_fields_to_read": ["child_result_index.read_order", "child_result_index.primary_artifact_refs"],
    }
    return ToolHandlerOutcome(
        request.tool_name,
        False,
        json.dumps(payload, ensure_ascii=False, indent=2),
        error_code="PATH_NOT_FOUND",
        result_envelope=payload,
    )


def _path_matches_boundary_refs(target: Path, refs: object, workspace_root: Path) -> bool:
    values = refs if isinstance(refs, list) else []
    for ref in values:
        resolved = _resolved_path(ref, workspace_root)
        if resolved is not None and _is_same_path(target, resolved):
            return True
    return False


def _is_same_path(left: Path, right: Path) -> bool:
    return left.resolve(strict=False) == right.resolve(strict=False)


# Keep the low-level filesystem tools aligned with the current task workspace roots.
def _workspace_roots_for_invocation(request: RegistryToolInvokeRequest) -> list[Path] | None:
    roots = _normalized_roots(request.workspace_root, request.workspace_roots)
    if not _uses_boundary_context(request) or not isinstance(request.write_boundary, dict):
        return roots
    # LLM: 文件写工具绝不能把 allowed_read_roots 当可写 workspace。进程工具可以把
    #   只读根作为 cwd/输入，但真实写权限仍只由传给 bwrap 的 write roots 决定。
    # 人类: shell 可以在只读源码目录里跑测试，却不能因为能 cd 进去就改写源码。
    keys = [
        "allowed_write_roots",
        "product_write_roots",
        "task_dir",
        "task_root",
        "task_output_dir",
        "task_work_dir",
    ]
    if _request_file_write_policy(request) is None:
        keys[:0] = ["allowed_read_roots", "owner_workspace_dir"]
    for key in keys:
        _append_boundary_roots(roots, request.write_boundary.get(key), request.workspace_root)
    return roots


def _sandbox_read_roots_for_invocation(
    request: RegistryToolInvokeRequest,
) -> tuple[Path, ...]:
    """Return the exact read view granted to owner-scoped process tools."""
    if (
        request.tool_name not in _SANDBOX_WRITE_BOUNDARY_TOOL_NAMES
        or not isinstance(request.write_boundary, dict)
    ):
        return ()
    exact = exact_read_roots(request.write_boundary, request.workspace_root)
    if exact is not None:
        configured = request.tools.get(request.tool_name)
        configured = getattr(configured, "shell_tool", configured)
        registered_policy = getattr(configured, "path_access_policy", None)
        owner = request.owner_scope_root or getattr(registered_policy, "owner_scope_root", None)
        policy = PathAccessPolicy.from_values(mode=request.path_access_mode,
            dangerous_roots=request.path_dangerous_roots, owner_scope_root=owner,
            agent_home_root=getattr(registered_policy, "agent_home_root", None) or data_root_from_boundary(request.write_boundary),
            business_aggregate_roots=business_aggregate_paths_from_boundary(request.write_boundary),
                                         foreground_admin_full_access=(request.write_boundary or {}).get("foreground_admin_full_access") is True)
        external = frozen_tool_external_roots(request.write_boundary, owner, purpose="shell")
        # exact只能收窄owner墙；目录授权也不能包含其它owner或宿主数据根。
        return tuple(root for root in exact if policy.check_with_external_roots(root, external).allowed)
    roots = _normalized_roots(request.workspace_root, request.workspace_roots)
    for key in ("allowed_read_roots", "owner_workspace_dir"):
        _append_boundary_roots(
            roots,
            request.write_boundary.get(key),
            request.workspace_root,
        )
    return tuple(roots)


# LLM: 本次网络授权只叠加到请求副本的临时字段或静态配置，finally 必须恢复原对象，不能把已撤回的动态配置重新写回。
# 函数用途: 在回调期间临时合并工作根与内网授权，成功或异常均恢复。
def _execute_with_temporary_tool_context(
    tool: BaseTool,
    *,
    workspace_roots: list[Path] | None,
    allowed_private_hosts: tuple[str, ...],
    allow_private_resolution: bool | None,
    callback: Callable[[], ToolHandlerOutcome],
) -> ToolHandlerOutcome:
    old_roots = getattr(tool, "workspace_roots", None)
    old_allowed_private_hosts = getattr(tool, "allowed_private_hosts", None)
    has_provider = callable(getattr(tool, "_allowed_private_hosts_provider", None)) and hasattr(tool, "_extra_private_hosts")
    old_extra_private_hosts = getattr(tool, "_extra_private_hosts", ()) if has_provider else ()
    old_allow_private_resolution = getattr(tool, "allow_private_resolution", None)
    if workspace_roots and hasattr(tool, "workspace_roots"):
        tool.workspace_roots = workspace_roots
    if allowed_private_hosts and hasattr(tool, "allowed_private_hosts"):
        if has_provider:
            tool._extra_private_hosts = tuple(dict.fromkeys([*old_extra_private_hosts, *allowed_private_hosts]))
        else:
            tool.allowed_private_hosts = tuple(dict.fromkeys([*(old_allowed_private_hosts or ()), *allowed_private_hosts]))
    if allow_private_resolution is not None and hasattr(tool, "allow_private_resolution"):
        tool.allow_private_resolution = allow_private_resolution
    try:
        return callback()
    finally:
        if workspace_roots and hasattr(tool, "workspace_roots"):
            tool.workspace_roots = old_roots
        if allowed_private_hosts and hasattr(tool, "allowed_private_hosts"):
            if has_provider:
                tool._extra_private_hosts = old_extra_private_hosts
            else:
                tool.allowed_private_hosts = old_allowed_private_hosts
        if allow_private_resolution is not None and hasattr(tool, "allow_private_resolution"):
            tool.allow_private_resolution = old_allow_private_resolution


def _append_boundary_roots(roots: list[Path], value: object, workspace_root: Path) -> None:
    values = value if isinstance(value, list) else [value]
    for raw in values:
        if not raw:
            continue
        path = Path(str(raw))
        if not path.is_absolute():
            path = workspace_root / path
        resolved = path.resolve(strict=False)
        if resolved not in roots:
            roots.append(resolved)


# LLM: 记录缺失 = 不收窄（None）；记录存在但不合法时按“全部拒绝”的 allowlist 失败关闭，不能退回放行。
# 函数用途: 从 boundary 读取宿主工具使用的 owner 出站策略。
def _boundary_network_egress(boundary: dict[str, object] | None) -> NetworkEgressPolicy | None:
    record = boundary.get("network_egress") if isinstance(boundary, dict) else None
    if record is None:
        return None
    return NetworkEgressPolicy.from_record(record) or NetworkEgressPolicy("allowlist", source="invalid")


# LLM: 只复制宿主下发的记录并叠加本次 boundary 授权的内网主机；记录缺失时返回 None（命令 argv 逐字节不变）。
# 函数用途: 生成交给命令沙箱出站规划的 owner 出站记录。
def _sandbox_network_egress_record(boundary: dict[str, object] | None) -> dict[str, object] | None:
    record = boundary.get("network_egress") if isinstance(boundary, dict) else None
    if not isinstance(record, dict):
        return None if record is None else {"mode": "invalid"}
    existing = record.get("private_grants")
    grants = [str(item) for item in existing if isinstance(item, str) and item] if isinstance(existing, list) else []
    grants.extend(_boundary_string_tuple(boundary, "allowed_private_hosts"))
    return {**record, "private_grants": list(dict.fromkeys(grants))}


def _boundary_string_tuple(boundary: dict[str, object] | None, key: str) -> tuple[str, ...]:
    if not isinstance(boundary, dict):
        return ()
    value = boundary.get(key)
    items = value if isinstance(value, list) else []
    return tuple(str(item).strip() for item in items if str(item).strip())


def _boundary_bool(boundary: dict[str, object] | None, key: str) -> bool | None:
    if not isinstance(boundary, dict) or key not in boundary:
        return None
    value = boundary.get(key)
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value).strip().lower() in {"1", "true"}


# LLM: 授权工具只有一个执行分支；controlled 命令的环境源只从冻结 handler 取，开始观察故障不能成为工具失败。
# 函数用途: 执行已通过权限和边界门的工具，并把实现异常统一收敛为结构化失败，不将未派发调用记成工具事件。
# LLM: 四类actual来源未结必须同对象上抛，不能洗成普通TOOL_ERROR/CANCELLED；其它取消/业务故障与执行事实保持原合同。
# 函数用途: 调用当前已授权handler并返回普通结果；原请求或物理调用未结交原宿主收口。
def execute_authorized_tool(request: AuthorizedToolDispatchRequest) -> ToolHandlerOutcome:
    if request.invocation_context is None:
        return apply_tool_execution_facts(
            structured_tool_error(
                request.tool_name,
                "canonical invocation context is missing",
                "只能由 ToolExecutor 使用当前 ToolRuntimeSnapshot 进入 handler。",
                error_code="TOOL_NOT_IN_RUNTIME_SNAPSHOT",
            ),
            failure_stage=ToolFailureStage.RUNTIME_GATE,
            handler_executed=False,
        )
    denial = _managed_generation_denial(request.tool_name, "tool_invocation")
    if denial is not None:
        return denial
    handler_started = False
    armed_cred_use = None
    invocation_context = request.invocation_context
    raw_redaction = invocation_context.host_output_redaction
    base_cred_use = invocation_context.credential_use or getattr(raw_redaction, "_credential_use", None)
    if base_cred_use is not None:
        begin_fn = getattr(base_cred_use, "begin_invocation", None)
        if callable(begin_fn):
            from .host_output_redaction import HostOutputRedaction

            armed_cred_use = begin_fn(raw_redaction or HostOutputRedaction())
            invocation_context = replace(invocation_context, credential_use=armed_cred_use)
        elif invocation_context.credential_use is None:
            invocation_context = replace(invocation_context, credential_use=base_cred_use)
    try:
        token = invocation_context.cancellation_token
        cancel = getattr(token, "cancel", None)
        interrupt_callback = (
            (lambda: cancel("interrupted")) if callable(cancel) else (lambda: None)
        )
        with bind_cancellation_token(token), register_interrupt_callback(
            interrupt_callback
        ):
            if request.tool_name == "controlled_exec":
                require_execution_authority()
                handler_started = True
                _notify_handler_started(request)
                result = execute_controlled_exec_tool(
                    ControlledExecToolRequest(
                        params=request.tool_params,
                        workspace_root=request.workspace_root,
                        write_boundary=request.write_boundary,
                        host_credential_env_names=request.tool.host_credential_env_names,
                    )
                )
            else:
                params = _tool_params_with_runtime_boundary(request)
                require_execution_authority()
                handler_started = True
                _notify_handler_started(request)
                result = request.tool.execute_scoped(params, invocation_context)
            if not isinstance(result, ToolHandlerOutcome):
                stage = ToolFailureStage.EXECUTION.value if handler_started else ToolFailureStage.RUNTIME_GATE.value
                summary = f"invalid handler return type: {type(result).__name__}"
                result = ToolHandlerOutcome(
                    request.tool_name,
                    False,
                    json.dumps(
                        {
                            "error": summary,
                            "hint": "核对工具返回契约与目标状态；副作用未证伪前禁止原样盲目重放。",
                        },
                        ensure_ascii=False,
                    ),
                    result_envelope={
                        "error_details": {
                            "exception_type": type(result).__name__,
                            "summary": summary,
                            "stage": stage,
                        }
                    },
                    error_code="TOOL_RUNTIME_ERROR",
                    effect_outcome="unknown" if handler_started else "not_started",
                )
    except ExecutionAuthorityLost as exc:
        result = structured_tool_error(
            request.tool_name, str(exc),
            "本次工具未执行。等待当前领取者核对既有动作后再恢复。",
            error_code="TOOL_EXECUTION_DENIED",
        )
        result.reported_error_code = "DELIVERY_EXECUTION_AUTHORITY_LOST"
        result.effect_outcome = "not_started"
    except ToolCancelled as exc:
        if isinstance(exc, (BoundedCallExitUnconfirmedError, ToolWriteContextUnavailable)):
            raise
        result = structured_tool_error(
            request.tool_name,
            str(exc) or "cancelled",
            "停止派发新动作并保留已有结构化结果。",
            error_code="CANCELLED",
        )
    except Exception as exc:
        if isinstance(exc, (BoundedCallExitUnconfirmedError, ToolWriteContextUnavailable)):
            raise
        stage = ToolFailureStage.EXECUTION.value if handler_started else ToolFailureStage.RUNTIME_GATE.value
        safe_summary = redact_sensitive_text(
            _truncate(str(exc) or type(exc).__name__, _MAX_EXCEPTION_MESSAGE_CHARS)
        )
        is_mutating = _request_is_mutating(request)
        details: dict[str, Any] = {
            "exception_type": type(exc).__name__,
            "summary": safe_summary,
            "stage": stage,
        }
        if isinstance(exc, OSError) and exc.errno is not None:
            details["errno"] = exc.errno
        if isinstance(exc, (OSError, UnicodeError)):
            _, reported_cause, _, _ = classify_tool_os_error(
                exc,
                is_mutating=is_mutating,
                effect_outcome="not_started" if not handler_started else "unknown",
            )
            details["reported_cause"] = reported_cause
        hint = _tool_exception_next_action(
            exc, handler_started=handler_started, is_mutating=is_mutating
        )
        result = ToolHandlerOutcome(
            request.tool_name,
            False,
            json.dumps(
                {
                    "error": redact_sensitive_text(
                        _format_tool_exception(
                            exc, handler_started=handler_started, is_mutating=is_mutating
                        )
                    ),
                    "hint": hint,
                },
                ensure_ascii=False,
            ),
            result_envelope={"error_details": details},
            error_code="TOOL_RUNTIME_ERROR",
            next_action=hint,
            # 宿主接口错误自带结构化执行结局；明确未开始的拒绝不能被记成未知而停住整轮。
            effect_outcome="not_started" if not handler_started or _host_error_not_started(exc) else "",
        )
    finally:
        if armed_cred_use is not None:
            disarm_fn = getattr(armed_cred_use, "disarm", None)
            if callable(disarm_fn):
                disarm_fn()
    active_cred_redaction = getattr(armed_cred_use, "redaction", None)
    if active_cred_redaction is not None and getattr(getattr(active_cred_redaction.snapshot, "secret_values", None), "credential_values", ()):
        from .host_output_redaction import redact_host_tool_outcome

        result = redact_host_tool_outcome(
            result,
            snapshot=active_cred_redaction.snapshot,
            force_default=active_cred_redaction.force_default,
        )
    try:
        return apply_tool_execution_facts(
            result,
            failure_stage=(
                None
                if result.ok or result.failure_stage
                else (ToolFailureStage.EXECUTION if handler_started else ToolFailureStage.RUNTIME_GATE)
            ),
            handler_executed=handler_started,
        )
    except Exception as exc:
        if isinstance(exc, (BoundedCallExitUnconfirmedError, ToolWriteContextUnavailable, ToolCancelled, InterruptedError, KeyboardInterrupt)):
            raise
        stage = ToolFailureStage.EXECUTION.value if handler_started else ToolFailureStage.RUNTIME_GATE.value
        safe_summary = redact_sensitive_text(
            _truncate(str(exc) or type(exc).__name__, _MAX_EXCEPTION_MESSAGE_CHARS)
        )
        details = {
            "exception_type": type(exc).__name__,
            "summary": safe_summary,
            "stage": stage,
        }
        if isinstance(exc, OSError) and exc.errno is not None:
            details["errno"] = exc.errno
        fallback = ToolHandlerOutcome(
            request.tool_name,
            False,
            json.dumps(
                {
                    "error": f"apply tool execution facts failed: {type(exc).__name__}",
                    "hint": "核对工具执行诊断字段与目标状态；副作用未证伪前禁止原样盲目重放。",
                },
                ensure_ascii=False,
            ),
            result_envelope={"error_details": details},
            error_code="TOOL_RUNTIME_ERROR",
            effect_outcome="unknown" if handler_started else "not_started",
        )
        fallback.failure_stage = ToolFailureStage.EXECUTION if handler_started else ToolFailureStage.RUNTIME_GATE
        fallback.handler_executed = handler_started
        return fallback


# LLM: 受管原代次在handler前复核；失效只返回未执行的结构化拒绝，不进入handler，已发生结果/清理不经本门。
#   error_code沿分类表的通用权限拒绝码，具体变化原因只进reported_error_code，恢复逻辑不会遇到未登记码。
# 函数用途: 在新工具效果前确认受管账号、安全与治理权威仍是原代次。
def _managed_generation_denial(tool_name: str, phase: str) -> ToolHandlerOutcome | None:
    from ..user_space.managed_owner_generation import (
        ManagedOwnerGenerationError,
        require_managed_owner_generation,
    )

    try:
        require_managed_owner_generation(phase)
    except ManagedOwnerGenerationError as error:
        outcome = structured_tool_error(tool_name, error.message, "受管账号授权已变化；本次动作未执行。",
                                        error_code="TOOL_EXECUTION_DENIED")
        outcome.reported_error_code = error.code
        return apply_tool_execution_facts(outcome, failure_stage=ToolFailureStage.RUNTIME_GATE, handler_executed=False)
    return None


# LLM: 回调只由执行器注入且不接收 arguments；捕获观察异常是保主流程，不绕过任何权限门。
# 函数用途: 真正派发前通知观察者，发布口故障时照常执行工具。
def _notify_handler_started(request: AuthorizedToolDispatchRequest) -> None:
    try:
        if request.on_handler_started is not None:
            request.on_handler_started()
    except Exception:  # noqa: BLE001 观察不能影响工具业务
        return


# LLM: 只认写边界里宿主写入的结构化 task_root（tool_runtime_ledger._attach_task_workspace_roots），不读模型参数；没有就返回空。
# 函数用途: 把本任务的宿主托管位置（H3 声明）转成命令沙箱的只读路径。
def _task_host_state_path_strings(boundary: dict[str, object]) -> list[str]:
    from ..path_access_policy import task_host_state_paths

    task_root = str(boundary.get("task_root") or "").strip()
    if not task_root:
        return []
    return [str(path) for path in task_host_state_paths(Path(task_root).expanduser().resolve(strict=False))]


# LLM: 内部运行参数只投影结构化 boundary；sandbox 写根的集合不变，但 task_work_dir 必须排在首位，
# 供 Linux attempt 沙箱选择独立持久临时根，不能让 working_dir/项目目录承担临时缓存。绝对只读保护路径 = locked_files
# 加 runtime_install_roots（正在运行的安装目录），再加本任务的宿主托管位置；普通 forbidden 根由 request-local handler 单独携带，按最具体路径裁决（命令在任务树外
# 跑、写根也不含本任务时照样只读；ae 块 4 发现，2026-10-02）。
# 函数用途: 给已授权工具补充模型不可见的写根、读根、临时根顺序和其它运行边界参数。
def _tool_params_with_runtime_boundary(request: AuthorizedToolDispatchRequest) -> dict[str, Any]:
    params = dict(request.tool_params)
    if request.tool_name == "run_command":
        # canonical登记根仅由宿主边界下发；不从模型隐藏字段恢复。
        params.pop("__artifact_registry_root", None)
        if isinstance(request.write_boundary, dict):
            _copy_boundary_path(BoundaryPathCopyRequest(params=params, boundary=request.write_boundary,
                target_key="__artifact_registry_root", source_key="artifact_registry_root"))
    if request.tool_name == "send_message":
        # 登记根只能来自宿主当前任务，模型同名隐藏参数不能决定查找范围。
        params.pop("__artifact_registry_root", None)
        params.pop("__artifact_task_root", None)
        params.pop("__artifact_gateway_root", None)
    if not isinstance(request.write_boundary, dict):
        return params if request.tool_name in {"send_message", "run_command"} else request.tool_params
    if request.tool_name == "send_message":
        _copy_boundary_path(BoundaryPathCopyRequest(params=params, boundary=request.write_boundary,
            target_key="__artifact_task_root", source_key="task_root"))
        _copy_boundary_path(BoundaryPathCopyRequest(params=params, boundary=request.write_boundary,
            target_key="__artifact_gateway_root", source_key="artifact_gateway_root"))
        _copy_boundary_path(BoundaryPathCopyRequest(params=params, boundary=request.write_boundary,
            target_key="__artifact_registry_root", source_key="artifact_registry_root"))
        if "__artifact_registry_root" not in params:
            _copy_boundary_path(BoundaryPathCopyRequest(params=params, boundary=request.write_boundary,
                target_key="__artifact_registry_root", source_key="task_root"))
    if request.tool_name in _SANDBOX_WRITE_BOUNDARY_TOOL_NAMES:
        shell_mode = str(request.write_boundary.get("shell_access_mode") or "").strip()
        if shell_mode and request.tool_name in {"run_command", "terminal_session"}:
            params["__access_mode"] = shell_mode
        params["__sandbox_read_roots"] = [
            str(root) for root in request.sandbox_read_roots
        ]
        if request.tool_name in {"run_command", "terminal_session"}:
            # 锁、安装目录和宿主记录是绝对保护，不能被更窄的允许写根覆盖。
            task_records = _task_host_state_path_strings(request.write_boundary)
            params["__sandbox_protected_write_paths"] = list(dict.fromkeys([
                *_boundary_path_strings(request.write_boundary, "locked_files"),
                *_boundary_path_strings(request.write_boundary, RUNTIME_INSTALL_ROOTS_KEY),
                *task_records,
            ]))
            # 结构化原因（3a 定）：没有 task_root 时这次调用没有任务上下文（例如直聊命令），也就没有核验记录可保护，不去猜。
            params["__sandbox_task_records"] = "protected" if task_records else "no_task_root"
        raw_write_roots = request.write_boundary.get("allowed_write_roots")
        if isinstance(raw_write_roots, (list, tuple)):
            # 文件工具已有 validate_write_boundary；shell 内部的重定向/open/cp 无法从
            # command 文本安全解析，交给 bwrap 按同一结构化根做只读/可写挂载。
            params["__sandbox_write_roots"] = _ordered_sandbox_write_roots(
                request.write_boundary,
                raw_write_roots,
            )
            if exact_read_roots(request.write_boundary, request.workspace_root) is not None:
                process_tool = getattr(request.tool, "shell_tool", request.tool)
                policy = getattr(process_tool, "path_access_policy", None)
                if policy is not None:
                    external = getattr(process_tool, "granted_external_roots", ())
                    params["__sandbox_write_roots"] = [root for root in params["__sandbox_write_roots"]
                        if policy.check_with_external_roots(Path(root), external).allowed]
        elif request.tool_name in {"run_command", "terminal_session"}:
            # owner-scoped 进程一旦携带结构化 boundary，漏写 allowed_write_roots
            # 只能解释为“没有授权写根”，不能回落成 cwd 隐式可写。没有 boundary 的
            # WorkspaceOnly 主会话仍沿既有 owner-home 语义；无 owner 墙的 Full Access
            # 也继续由宿主权限决定，二者都不会进入这个 fail-closed 分支。
            sandbox_tool = (
                getattr(request.tool, "shell_tool", request.tool)
                if request.tool_name == "terminal_session"
                else request.tool
            )
            path_policy = getattr(sandbox_tool, "path_access_policy", None)
            if getattr(path_policy, "owner_scope_root", None) is not None:
                params["__sandbox_write_roots"] = []
    if request.tool_name == "read_artifact":
        _copy_boundary_path(
            BoundaryPathCopyRequest(
                params=params,
                boundary=request.write_boundary,
                target_key="__artifact_read_root",
                source_key="artifact_read_root",
            )
        )
        if "__artifact_read_root" not in params:
            _copy_boundary_path(
                BoundaryPathCopyRequest(
                    params=params,
                    boundary=request.write_boundary,
                    target_key="__artifact_read_root",
                    source_key="task_work_dir",
                )
            )
        scope_mode = str(
            request.write_boundary.get("artifact_read_scope_mode") or ""
        ).strip()
        if scope_mode:
            params["__artifact_read_scope_mode"] = scope_mode
    return params


# LLM: Internal sandbox paths come only from the already-authenticated host boundary. Keep their
# order stable for reproducible permission snapshots and omit malformed scalar values.
# 函数用途: 把边界里的路径列表规范成传给进程沙箱的字符串数组。
def _boundary_path_strings(boundary: dict[str, object], key: str) -> list[str]:
    raw = boundary.get(key)
    if not isinstance(raw, (list, tuple)):
        return []
    return list(dict.fromkeys(str(item).strip() for item in raw if str(item).strip()))


# LLM: 第一项只承担 /tmp 挂载根的选择，不扩大 allowed_write_roots 集合；只有 task_work_dir
# 与现有允许根精确相同时才前置，畸形或越界 boundary 保持原顺序并交给后续门禁裁决。
# 函数用途: 把任务 work 根排到沙箱写根首位，确保项目子目录不会生成 .sandbox-tmp。
def _ordered_sandbox_write_roots(
    boundary: dict[str, object],
    raw_roots: list[object] | tuple[object, ...],
) -> list[str]:
    roots = list(
        dict.fromkeys(str(item).strip() for item in raw_roots if str(item).strip())
    )
    task_work_dir = str(boundary.get("task_work_dir") or "").strip()
    if task_work_dir in roots:
        roots.remove(task_work_dir)
        roots.insert(0, task_work_dir)
    return roots


def _copy_boundary_path(request: BoundaryPathCopyRequest) -> None:
    text = str(request.boundary.get(request.source_key) or "").strip()
    if text:
        request.params[request.target_key] = text


def _request_is_mutating(request: AuthorizedToolDispatchRequest) -> bool:
    policy = getattr(request.tool, "runtime_policy", None)
    if policy is not None and hasattr(policy, "effect_resolver"):
        try:
            return tool_effect_for_runtime_policy(policy, request.tool_params) != "read_only"
        except Exception:
            return True
    return True


def _tool_exception_next_action(
    exc: Exception,
    *,
    handler_started: bool = False,
    is_mutating: bool = False,
) -> str:
    if handler_started and is_mutating:
        return "变更阶段已启动且发生异常，副作用尚未证伪；请先通过只读查询核实当前目标状态后再调整方案，切勿直接原样重放。"
    if isinstance(exc, (OSError, UnicodeError)):
        _, _, _, default_next = classify_tool_os_error(
            exc,
            is_mutating=is_mutating,
            effect_outcome="not_started" if not handler_started else "",
        )
        return default_next
    return "核对具体异常类型与执行阶段；确认参数与目标状态后再继续。"


def _format_tool_exception(
    exc: Exception,
    *,
    handler_started: bool = False,
    is_mutating: bool = False,
) -> str:
    summary = redact_sensitive_text(_truncate(str(exc or "").strip() or exc.__class__.__name__, _MAX_EXCEPTION_MESSAGE_CHARS))
    errno_part = f", errno={exc.errno}" if isinstance(exc, OSError) and exc.errno is not None else ""
    if isinstance(exc, (OSError, UnicodeError)):
        _, reported_cause, category_label, _ = classify_tool_os_error(
            exc,
            is_mutating=is_mutating,
            effect_outcome="not_started" if not handler_started else "unknown",
        )
        if handler_started and is_mutating:
            return (
                f"工具执行失败（{category_label}, {reported_cause}, {exc.__class__.__name__}{errno_part}）: "
                f"{summary}；变更阶段已启动，请先只读核实目标状态，切勿原样重放。"
            )
        return (
            f"工具执行失败（{category_label}, {reported_cause}, {exc.__class__.__name__}{errno_part}）: {summary}"
        )
    if isinstance(exc, ValueError):
        return f"工具参数或数据格式异常 ({exc.__class__.__name__}): {summary}"
    if handler_started and is_mutating:
        return f"工具执行失败 ({exc.__class__.__name__}): {summary}；变更阶段已启动，请先核实状态，切勿直接原样重放。"
    return f"工具执行失败 ({exc.__class__.__name__}): {summary}；请核对参数与目标状态后再继续。"


def _truncate(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    return text[:max_chars] + "\n... 已截断"


def _normalized_roots(primary: Path, roots: list[Path] | None) -> list[Path]:
    resolved: list[Path] = []
    for raw in [primary, *(roots or [])]:
        path = Path(raw).resolve(strict=False)
        if path not in resolved:
            resolved.append(path)
    return resolved


# LLM: 只认宿主接口错误类型上的结构化 outcome 字段，不从异常文本推断；其他异常保持原未知口径。
# 函数用途: 判断处理器抛出的宿主接口错误是否明确声明未开始执行。
def _host_error_not_started(exc: BaseException) -> bool:
    from ..plugin_host.errors import HostAPIError
    from ..user_space.task_credential_storage import CredentialInputError

    if isinstance(exc, CredentialInputError):
        return exc.effect_outcome == "not_started"
    return isinstance(exc, HostAPIError) and exc.outcome == "not_started"
