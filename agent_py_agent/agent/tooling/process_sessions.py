from __future__ import annotations

"""Model-facing control surface for managed background shell sessions."""

# LLM: 访问身份经 process_scope 规范，只投影 process_registry 中当前可信用户会话可见的记录；session_id
# 只是定位键，不是授权凭证；停止的未确认回执不能投影成成功，权限由 __run_scope 注入。
# 进展指纹只用于软观察，不参与权限、进程终态或任务完成裁决。
# 模块用途: 查询、等待和停止自己的后台命令，向模型明确报告停止已确认还是执行结果未知。

import hashlib
import json
from collections.abc import Callable
from typing import Any

from .models import (
    BaseTool,
    EffectResolverPolicy,
    IdempotencyPolicy,
    OutputPolicy,
    ResourceScopePolicy,
    SandboxPolicy,
    TimeoutPolicy,
    ToolHandlerOutcome,
    ToolInputPolicy,
    ToolInvocationContext,
    ToolModelHints,
    ToolModelSpec,
    ToolRuntimePolicy,
)
from .process_network_status import managed_process_network_status
from .process_registry import ProcessSessionAuthorityError, process_registry
from .process_scope import ProcessExecutionScope, process_access_scope
from .process_session_cleanup import ProcessSessionCleanupError
from .process_session_store import PROCESS_SESSION_PAGE_MAX, process_session_store_root

# 进程会话默认等待 30 秒：给命令足够完成时间，又不无限等。
_DEFAULT_WAIT_SECONDS = 30.0
# 进程等待上限 600 秒：长时间命令也够，又不无限等。
_MAX_WAIT_SECONDS = 600.0
# 只读动作：无副作用，因此读不出权威时 effect 是已知的「没开始」而不是 unknown。
# 新增只读动作时必须一起加进来，否则会退回 unknown 并误触发主代理的「结果未知就收口」。
_READ_ONLY_ACTIONS = frozenset({"list", "status", "wait", "network_status"})
# 停止或清理过程中持久记录没写完、结果未定时给模型的说法；和“权威读不出”分开，已发出的信号不会撤回。
_CLEANUP_UNCONFIRMED_TEXT = (
    "后台进程的停止或清理没有完成确认（持久记录没写完），已发出的信号不会撤回；请用原句柄查看进程状态后再决定是否再次停止。"
)
# 没碰过进程树（effect=not_started）时给模型的说法；与上一句按同一个 not_started 判定二选一，正文和 effect 不会各说各的。
_AUTHORITY_UNREADABLE_TEXT = "后台进程权威暂不可读取，请保留原句柄核对。"


# LLM: process_session 是 run_command(run_in_background=true) 的唯一续接入口；
# list/status/wait/network_status 只读，stop 是对已登记且通过 owner/session scope 校验的
# 既有执行会话做状态变更，不是新起一条未隔离命令。新增动作时必须同步 effect mapping、
# schema、scope 测试和 run_command 返回提示。
# 类用途: 用一个统一工具列出、查看、核对网络、可取消地长等或停止当前 TUI 会话的后台命令。
class ProcessSessionTool(BaseTool):
    model_spec = ToolModelSpec(
        name="process_session",
        description=(
            "管理 run_command(run_in_background=true) 启动的后台命令，"
            "支持 list/status/wait/network_status/stop。session_id 是唯一稳定的管理句柄；"
            "network_status 是宿主机对受管进程树的权威只读观测，run_command 沙箱可能看不到其中的监听 PID；"
            "服务对外可达必须区分真实监听进程、主机防火墙与外部验证。"
        ),
        input_schema={
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["list", "status", "wait", "network_status", "stop"],
                    "description": "后台进程动作。",
                },
                "session_id": {
                    "type": "string",
                    "description": (
                        "status/wait/network_status/stop 所需的后台 session id；"
                        "不要猜测或传操作系统 PID。"
                    ),
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": PROCESS_SESSION_PAGE_MAX,
                    "description": "list 每页上限，默认 50。达到上限时复制 next_cursor 继续读取。",
                },
                "cursor": {
                    "type": "string",
                    "maxLength": 256,
                    "description": "list 下一页的 next_cursor。若返回 cursor_generation_changed，从第一页重启读取。",
                },
                "timeout_seconds": {
                    "type": "number",
                    "minimum": 0,
                    "maximum": _MAX_WAIT_SECONDS,
                    "description": "请求等待秒数，默认30、协议最大600；宿主默认每片最多30秒后交回控制，届满不代表进程失败，保留原session_id继续查询或停止。",
                },
                "port": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 65535,
                    "description": "network_status 可选端口；填写后只核对这个端口是否由该受管进程监听。",
                },
            },
            "required": ["action"],
            "additionalProperties": False,
        },
        hints=ToolModelHints(
            category="shell",
            use_cases=(
                "后台构建、下载或服务启动后查看状态和日志尾部",
                "长命令先取得原句柄；wait届满仍运行就保留句柄，让宿主完成事件恢复，不用sleep或密集模型轮询",
                "需要停止当前会话启动的后台命令时",
                "需要确认服务监听范围、主机防火墙和局域网验证边界时",
            ),
            avoid_when=(
                "一次性命令直接使用 run_command",
                "交互式 stdin/TTY 使用 terminal_session",
                "不要用 run_command 执行 sleep 来轮询后台进程",
                "不要用沙箱内 ps/lsof 重复否定 network_status 已观测到的 listener_pids",
            ),
            keywords=(
                "background process",
                "process status",
                "wait process",
                "stop process",
                "后台进程",
                "等待构建",
            ),
            examples=(
                '{"tool":"process_session","action":"status","session_id":"bg-1-..."}',
                '{"tool":"process_session","action":"wait","session_id":"bg-1-...","timeout_seconds":10}',
                '{"tool":"process_session","action":"network_status","session_id":"bg-1-...","port":3000}',
                '{"tool":"process_session","action":"stop","session_id":"bg-1-..."}',
            ),
        ),
    )
    runtime_policy = ToolRuntimePolicy(
        effect_resolver=EffectResolverPolicy(
            "dangerous",
            by_parameter=((
                "action",
                (
                    ("list", "read_only"),
                    ("status", "read_only"),
                    ("wait", "read_only"),
                    ("network_status", "read_only"),
                    ("stop", "mutating"),
                ),
            ),),
        ),
        sandbox_policy=SandboxPolicy("none"),
        idempotency_policy=IdempotencyPolicy("operation"),
        timeout_policy=TimeoutPolicy(int(_MAX_WAIT_SECONDS + 5)),
        resource_scopes=ResourceScopePolicy(
            parameter_names=("session_id",),
            parameter_kinds={"session_id": "logical"},
        ),
        output_policy=OutputPolicy(trust="external_data"),
        input_policy=ToolInputPolicy(internal_parameters=("__run_scope",)),
        promotes_task=False,
        mutates_workspace=False,
    )

    # LLM: owner_scope_root and workspace_root are fixed by ToolRegistry, never by
    # model arguments. Together they locate the protected cross-process store.
    # 函数用途: 创建绑定当前用户根和工作区、单片等待预算的进程工具，不启动进程。
    def __init__(
        self,
        owner_scope_root: object = "",
        workspace_root: object = ".",
        max_wait_seconds: int = 30,
    ) -> None:
        self.owner_scope_root = str(owner_scope_root or "")
        self.workspace_root = str(workspace_root or ".")
        self.max_wait_seconds = max(0, min(600, int(max_wait_seconds)))

    # LLM: action 只分派到 registry 的 scope-aware 方法；持久地址与 shell 同读可信 scope.owner_home，
    # 不能由可变路径权限或 cwd 决定。未知、越界与不存在记录均
    # 返回稳定错误，不泄露其他会话是否存在；stop 沿用 registry 终止回执，status/wait 附宿主进展观测。
    #   结果未知时错误码保持 TOOL_OPERATION_OUTCOME_UNKNOWN（不自动重做），reported_error_code 按异常类型或停止回执
    #   说明卡在哪一步：权威读不出 / 清理结果未定 / 停止未确认，让工具操作账的 unknown_reason 可归因。
    #   权威读不出时 effect 取决于两个**结构化事实**（动作 + 异常类型编码的阶段），不按错误文案判断：
    #   只读动作（list/status/wait/network_status）没有副作用，结果是已知的「没开始」→ not_started；
    #   stop 在读记录阶段就失败（ProcessSessionAuthorityError）同样没碰过进程树 → 也是 not_started；
    #   stop 在可能已发信号之后失败（ProcessSessionCleanupError，或 stop 回执未确认）→ 仍是 unknown。
    # 函数用途: 执行后台进程控制；未确认的停止结果明确 UNKNOWN，保留结果供核对。
    def execute_scoped(self, params: dict[str, Any], context: ToolInvocationContext) -> ToolHandlerOutcome:
        if getattr(context, 'exact_process_state_only', False):
            try:
                return self._execute_exact_state(params, context)
            except ProcessSessionAuthorityError:
                return ToolHandlerOutcome(self.model_spec.name, False,
                    'PROCESS_SESSION_AUTHORITY_UNREADABLE: 原进程身份记录暂不可核验，未读取日志或发送控制；保留原句柄稍后查询。',
                    error_code='PROCESS_SESSION_AUTHORITY_UNREADABLE', effect_outcome='not_started')
        return self.execute(params, pending_input_probe=context.pending_input_probe)

    def exact_state_admitted(self, params, context):
        """注册入口在handler前只核原资源身份；从不以模型metadata声明授权。"""
        if params.get('action') not in ('status', 'wait'):
            return False
        scope = process_access_scope(params.get('__run_scope'), self.owner_scope_root)
        if not scope.is_bound():
            return False
        try:
            return process_registry.exact_state(str(params.get('session_id') or ''), scope,
                ProcessExecutionScope.from_run_scope(params.get('__run_scope'), self.owner_scope_root),
                context.workspace_read_context, process_session_store_root(self.workspace_root, scope.owner_home),
                refresh=False) is not None
        except (ProcessSessionAuthorityError, ValueError):
            return False

    def _execute_exact_state(self, params, context):
        scope = process_access_scope(params.get('__run_scope'), self.owner_scope_root)
        execution = ProcessExecutionScope.from_run_scope(params.get('__run_scope'), self.owner_scope_root)
        root = process_session_store_root(self.workspace_root, scope.owner_home)
        identity = str(params.get('session_id') or '').strip()
        action = str(params.get('action') or '').strip().lower()
        if identity.startswith("subagent-"):
            return self._wrong_status_surface_for_subagent(action or "status", identity)
        if action == 'status':
            result = process_registry.exact_state(identity, scope, execution, context.workspace_read_context, root)
        elif action == 'wait':
            result = process_registry.wait_exact_state(identity, scope, execution, context.workspace_read_context,
                root, min(self.max_wait_seconds, self._wait_timeout(params.get('timeout_seconds'))),
                pending_input_probe=context.pending_input_probe)
        else:
            result = None
        if result is None:
            return self._error('SANDBOX_UNAVAILABLE',
                'EXACT_PROCESS_SCOPE_UNVERIFIED: 原进程启动读取证明或完整执行身份不匹配；未读取内容，保留句柄核对原运行。')
        return self._ok(result, observe_progress=True)

    def execute(self, params: dict[str, Any], *, pending_input_probe: Callable[[], bool] | None = None) -> ToolHandlerOutcome:
        # 动作只取结构化参数，不看错误文本。
        action = str(params.get("action") or "").strip().lower()
        read_only = action in _READ_ONLY_ACTIONS
        try:
            return self._execute_action(params, pending_input_probe=pending_input_probe)
        except (ProcessSessionAuthorityError, ProcessSessionCleanupError) as exc:
            cleanup_unresolved = isinstance(exc, ProcessSessionCleanupError)
            reported = ("PROCESS_SESSION_CLEANUP_UNCONFIRMED" if cleanup_unresolved
                        else "PROCESS_SESSION_AUTHORITY_UNREADABLE")
            # 只读动作永远 not_started。
            # stop 只有「读记录阶段就失败」才是 not_started；清理故障说明已提交过停止意图、可能已发信号。
            not_started = read_only or (action == "stop" and not cleanup_unresolved)
            # 正文与 effect 取同一个判定（9a 复审）：以后只读动作里若加了会触发清理的逻辑，
            #   也不会出现 effect=not_started 却对模型说"清理未确认"。
            return ToolHandlerOutcome(self.model_spec.name, False,
                                      _AUTHORITY_UNREADABLE_TEXT if not_started else _CLEANUP_UNCONFIRMED_TEXT,
                                      error_code="TOOL_OPERATION_OUTCOME_UNKNOWN",
                                      effect_outcome="not_started" if not_started else "unknown",
                                      result_envelope={"load_error": exc.report}, reported_error_code=reported)

    # LLM: 查询与停止仍沿同一访问范围，起始和未知状态属于 pending，不将不可读状态当不存在。
    # 函数用途: 解析显式动作并返回当前会话事实。
    def _execute_action(self, params: dict[str, Any], *, pending_input_probe: Callable[[], bool] | None = None) -> ToolHandlerOutcome:
        scope = process_access_scope(params.get("__run_scope"), self.owner_scope_root)
        if not scope.is_bound():
            return self._error(
                "OWNER_SCOPE_UNAVAILABLE",
                "当前运行缺少可信用户会话范围，不能访问后台进程。",
            )
        store_root = process_session_store_root(
            self.workspace_root,
            scope.owner_home,
        )
        action = str(params.get("action") or "").strip().lower()
        if action == "list":
            limit, cursor = params.get("limit", 50), params.get("cursor", "")
            if (type(limit) is not int or not 1 <= limit <= PROCESS_SESSION_PAGE_MAX
                    or not isinstance(cursor, str) or len(cursor) > 256):
                return self._error("TOOL_INVALID_ARGUMENTS", "list 的 limit 必须为 1 到 100 的整数，cursor 必须复制自 next_cursor。")
            processes, load_errors, next_cursor = process_registry.list_page(scope, store_root, limit=limit, cursor=cursor)
            payload: dict[str, Any] = {"processes": processes}
            if next_cursor:
                payload["next_cursor"] = next_cursor
            if load_errors:
                payload["coverage"] = "partial"
                payload["load_errors"] = load_errors
            return self._ok(payload)
        if action not in {"status", "wait", "network_status", "stop"}:
            return self._error(
                "TOOL_INVALID_ARGUMENTS",
                "action 必须是 list/status/wait/network_status/stop",
            )
        session_id = str(params.get("session_id") or "").strip()
        if not session_id:
            return self._error(
                "TOOL_INVALID_ARGUMENTS",
                f"{action} 需要 session_id",
            )
        if session_id.startswith("subagent-"):
            return self._wrong_status_surface_for_subagent(action, session_id)
        if action == "status":
            result = process_registry.status(session_id, scope, store_root)
        elif action == "network_status":
            result = self._network_status(
                session_id,
                params.get("port"),
                scope,
                store_root,
            )
        elif action == "stop":
            result = process_registry.kill(session_id, scope, store_root)
        else:
            timeout = self._wait_timeout(params.get("timeout_seconds"))
            slice_limit = self.max_wait_seconds or _MAX_WAIT_SECONDS
            effective_timeout = min(timeout, slice_limit)
            result = process_registry.wait(session_id, effective_timeout, scope, store_root,
                **({"pending_input_probe": pending_input_probe} if pending_input_probe is not None else {}))
            if isinstance(result, dict):
                result = {**result, 'wait_budget': {'requested_seconds':timeout,
                    'effective_seconds':effective_timeout, 'control_returned':True,
                    **({'yield_reason': result['wait_yield_reason']} if result.get('wait_yielded') else {})}}
        if result is None:
            return self._error(
                "PROCESS_NOT_FOUND",
                f"当前用户会话中不存在后台进程: {session_id}",
            )
        termination = result.get("termination")
        if action == "stop" and isinstance(termination, dict) and termination.get("confirmed") is not True:
            return ToolHandlerOutcome(
                self.model_spec.name, False, json.dumps(result, ensure_ascii=False),
                result_envelope={"process": result},
                error_code="TOOL_OPERATION_OUTCOME_UNKNOWN", effect_outcome="unknown",
                reported_error_code="PROCESS_STOP_UNCONFIRMED",
            )
        return self._ok(result, observe_progress=action in {"status", "wait"})

    # LLM: Session scope is checked by the registry before process/PID facts reach the network
    # observer. The observer is read-only and always leaves LAN reachability externally unverified.
    # 函数用途: 查询当前受管服务的监听与防火墙事实，不修改防火墙或伪造跨机器成功。
    @staticmethod
    def _network_status(
        session_id: str,
        port_value: object,
        scope: object,
        store_root: object,
    ) -> dict[str, object] | None:
        record = process_registry.get(session_id, scope, store_root)
        if record is None:
            return None
        try:
            port = int(port_value or 0)
        except (TypeError, ValueError):
            port = 0
        return {
            "process": record.to_summary(include_output=True),
            "network": managed_process_network_status(record, requested_port=port),
        }

    # LLM: wait 上限必须小于工具运行时 timeout；长等待由取消令牌释放，不用短轮询消耗模型；
    # 非法值回到稳定默认值而不是传给 time/Popen。
    # 函数用途: 清洗并限制一次后台等待的秒数。
    @staticmethod
    def _wait_timeout(value: object) -> float:
        try:
            seconds = float(value) if value is not None else _DEFAULT_WAIT_SECONDS
        except (TypeError, ValueError):
            seconds = _DEFAULT_WAIT_SECONDS
        return max(0.0, min(_MAX_WAIT_SECONDS, seconds))

    # LLM: 原运行记录的唤醒能力同时进入正文和机器信封；软进展指纹不以时长或本次等待届满虚报进展。
    # 函数用途: 返回完整进程结果，并为状态/等待附上稳定进展摘要，避免时钟跳动被当成工作进展。
    def _ok(self, payload: dict[str, Any], *, observe_progress: bool = False) -> ToolHandlerOutcome:
        envelope = {}
        wake = payload.get("completion_wake")
        if isinstance(wake, dict):
            envelope["completion_wake"] = dict(wake)
            if payload.get("status") == "running" and wake.get("yield_supported") is True:
                payload = {**payload, "hint": "已绑定完成唤醒；可推进独立工作，无其他可推进工作时结束本轮等待事件，无需密集查询。"}
        if observe_progress:
            stable = {key: value for key, value in payload.items() if key not in {"uptime_seconds", "wait_timed_out"}}
            digest = hashlib.sha256(json.dumps(stable, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
            envelope["progress_observation"] = {"sha256": digest, "pending": payload.get("status") in {"starting", "running", "unknown"}}
        return ToolHandlerOutcome(
            self.model_spec.name,
            True,
            json.dumps(payload, ensure_ascii=False),
            result_envelope=envelope,
        )

    # LLM: subagent-* 属于子代理运行身份，不归后台 shell 进程表；在访问 process_registry 之前拦截并返回
    #   WRONG_STATUS_SURFACE + suggested_tool_call，避免误撞后台进程权威锁返回模糊的 TOOL_OPERATION_OUTCOME_UNKNOWN。
    # 函数用途: 当模型把子代理 run_id 传入 process_session 时返回清晰的结构化换路指引。
    def _wrong_status_surface_for_subagent(self, action: str, session_id: str) -> ToolHandlerOutcome:
        suggested = (
            {"tool": "cancel_subagents", "run_id": session_id}
            if action == "stop"
            else {"tool": "list_agents", "run_id": session_id}
        )
        next_step = (
            f"请改用 {suggested['tool']}（示例：{json.dumps(suggested, ensure_ascii=False)}）取消该子代理。"
            if action == "stop"
            else f"请改用 {suggested['tool']}（示例：{json.dumps(suggested, ensure_ascii=False)}）查看该子代理状态与产物引用，或直接结束本轮等待直属子代理完成事件。"
        )
        payload = {
            "ok": False,
            "error": "WRONG_STATUS_SURFACE",
            "action": action,
            "session_id": session_id,
            "message": (
                f"session_id={session_id} 是子代理运行 ID，不是 run_command(run_in_background=true) 启动的后台进程句柄（bg-*）；"
                f"process_session 不管理子代理，未访问或修改任何后台进程。{next_step}"
            ),
            "suggested_tool_call": suggested,
        }
        return ToolHandlerOutcome(
            self.model_spec.name,
            False,
            json.dumps(payload, ensure_ascii=False),
            error_code="WRONG_STATUS_SURFACE",
            effect_outcome="not_started",
            result_envelope={"suggested_tool_call": suggested},
        )

    # LLM: 错误码是机器判断依据，中文 message 只供模型和用户理解；仅已证明未发出信号的预检/查找失败默认标 not_started。
    # 函数用途: 构造统一的后台进程工具失败返回。
    def _error(
        self,
        code: str,
        message: str,
        *,
        effect_outcome: str = "not_started",
    ) -> ToolHandlerOutcome:
        return ToolHandlerOutcome(
            self.model_spec.name,
            False,
            message,
            error_code=code,
            effect_outcome=effect_outcome,
        )


__all__ = ["ProcessSessionTool"]
