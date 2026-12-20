# LLM: Gateway 沿持久回执控制；direct 沿 worker 句柄绑定真实执行身份，interrupt 与资源停止分离。
# 插件正常由独立 PluginCommandClient 消费；进入共享控制时保留原文，不能降成停止任务。
# 模块用途: 将终端控制交给共享协议，保留会话身份、目录、可重试消息编号及不同控制的边界。
# G3：Gateway 请求在原身份头入口附凭据；读取失败按 G2b 开关——开关开返回明确未发送的原因码，开关关降级不带凭据；direct 不读取凭据。
# LLM: 控制身份、目录及菜单 CAS 来自同一持久输入，不能在运输层丢掉条件或重建 ID。
# 模块用途: 路由本地与 Gateway 控制；/new 在停止分支前切换原线程绑定，不停止后台或进入模型。
from __future__ import annotations

"""CLI adapter for the shared ordinary-conversation control protocol.

给人看的解释：
终端聊天不再自己发明 `/btw` 和 `/status` 的含义。Gateway 模式把命令交给同一个
服务端控制入口；本地直跑模式也使用同一份命令和状态文本，只替换运行事实来源。
"""

import json
import random
import shlex
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass, field

from ...agent.common import hot_json
from ...agent.common.fast_dataclass import fast_replace
from ...agent.concurrency.interrupt import interrupt_by_name
from ...agent.conversation.control_commands import (
    CONTROL_RETRY_WINDOW_SECONDS,
    ConversationControlCommand,
    ConversationControlResult,
    ConversationTaskStatus,
    NamedConversationWorkStatus,
    control_retry_notice,
    conversation_request_interrupt_name,
    new_session_retry_ended_message,
    render_conversation_task_status,
    render_verbose_control,
)
from ...agent.conversation.model_metrics import public_model_metrics
from ...agent.conversation.models import new_id
from ...agent.gateway_parts.client_credentials import gateway_client_credentials
from ...agent.gateway_parts.local_client_token import LocalClientCredentialError

# 参数减量第 3 批 B 组（2026-09-27）：Gateway 控制命令（/status、/stop 等）的 HTTP 等待上限，不再是配置项
# gateway_service_command_timeout_seconds；手动 /compact 另按供应商 request_timeout + 30 秒放宽（见 _gateway_control_timeout）。
GATEWAY_SERVICE_COMMAND_TIMEOUT_SECONDS = 30.0
# 活跃轮重试的初始退避 0.25 秒：首试失败后先等一小会儿再重试
ACTIVE_TURN_RETRY_INITIAL_SECONDS = 0.25
# 活跃轮重试的退避上限 3 秒：封顶防止重试等待拖长前台回合
ACTIVE_TURN_RETRY_MAX_SECONDS = 3.0


# LLM: `/btw` remains pending until delivery is accepted or rejected even though execution of the
# wrapper operation itself is completed.
# 函数用途: 判断控制结果是否仍需按 operation_id 只读轮询。
# 服务端不再推进的控制状态；其余状态（含 stop_convergence_pending）继续按退避对账。
CONTROL_SETTLED_STATES = frozenset({"completed", "terminal_unknown", "rejected", "conflict", "physical_exit_unconfirmed"})


def control_result_needs_poll(result: ConversationControlResult) -> bool:
    return result.kind == "steer" and result.delivery_status in {"", "unknown"}


def control_retry_delay(attempts: int, initial: float, maximum: float) -> float:
    base = min(maximum, initial * (2 ** min(attempts, 12)))
    return min(maximum, base * random.uniform(0.8, 1.2))


# LLM: UI 状态只作展示；expected_execution 携回原 Gateway claim 供复核；local_run 的资源归属必须经其绑定和 DB 校验。
# 类用途: 把一刻的消息状态和精确本地控制目标交给命令执行端。
@dataclass(frozen=True)
class ChatControlState:
    running: bool
    queued_count: int
    prompt: str
    started_at: float
    session_id: str
    request_id: str = ""
    local_run: object | None = None
    expected_execution: dict | None = None
    model_payload: dict | None = None


# LLM: 本地CLI控制执行依赖；保留当前线程和原命令语义，不从展示值推运行状态，联测控制运输。
# 类用途: 保存CLI控制执行的Agent、当前线程和会话状态。
@dataclass(frozen=True)
class ChatControlExecution:
    agent: object
    use_gateway: bool
    state: ChatControlState
    tui_streaming: bool = False
    stop_expires_at: float | None = field(default=None, kw_only=True)
    setting_expires_at: float | None = field(default=None, kw_only=True)
    on_control_retry: Callable[[str], object] | None = field(default=None, kw_only=True)
    on_status_sync: Callable[[bool], object] | None = field(default=None, kw_only=True)


# /status 里“异常”子代理标签细分最多收几条（Gateway 端按计数排好序）。
_STATUS_LABEL_LIMIT_COUNT = 8
# 每条界面标签最多多少字符（超出的整条跳过）。
_STATUS_LABEL_MAX_CHARS = 32
_IM_ONLY_CONTROL_KINDS = frozenset({"admin", "approve", "deny"})
_IM_ONLY_CONTROL_MESSAGE = (
    "本机终端已经是管理员；/admin、/approve、/deny 只用于飞书等 IM 私聊，终端里的工具确认请直接在审批面板中选择。"
    "命令没有发送，也没有保存。"
)


# LLM: 管理员身份与 IM 审批命令只属于 IM 私聊；终端在任何传输或持久化之前本地拒绝，密码不离开输入框。
# 函数用途: 终端遇到 /admin、/approve、/deny 时返回固定拒绝结果；其他命令返回 None 继续原流程。
def im_only_control_result(command: ConversationControlCommand) -> ConversationControlResult | None:
    if command.kind not in _IM_ONLY_CONTROL_KINDS:
        return None
    return ConversationControlResult(command.kind, False, _IM_ONLY_CONTROL_MESSAGE, error_code="ADMIN_IDENTITY_SCOPE_INVALID")


# LLM: 旧命令所有参数都退役，invalid也只提示，绝不访问旧偏好、持久outbox或停止当前回合。
# 函数用途: 给plain、TUI和直接控制提供同一无副作用迁移结果。
def retired_delegate_result(command: ConversationControlCommand | None, *, text: str = '') -> ConversationControlResult | None:
    head = text.strip().split(maxsplit=1)
    if (command is None or command.kind != 'delegate') and (not head or head[0] != '/delegate'):
        return None
    return ConversationControlResult('delegate', False, '/delegate 已退役；请迁移到 /route true|false|status。命令未修改任何设置。')


# LLM: 原控制合同和 IM 专用命令拒绝不变；Gateway 凭据失败按 G2b 开关降级或拒绝，direct 完全不读本机凭据。
# 函数用途: 分派本地/Gateway 控制及用户管理，候选确认沿原 once，凭据错误不静默重试。
def execute_chat_control(
    execution: ChatControlExecution,
    command: ConversationControlCommand,
    *,
    message_id: str = "",
    target_control_message_id: str = "",
) -> ConversationControlResult:
    refused = im_only_control_result(command)
    if refused is not None:
        return refused
    migration = retired_delegate_result(command)
    if migration is not None:
        return migration
    if not command.valid:
        return ConversationControlResult(command.kind, False, command.usage)
    if execution.use_gateway:
        return _credentialed_gateway_control(
            execution,
            command,
            message_id=message_id,
            target_control_message_id=target_control_message_id,
        )
    if command.kind == "users":
        from ...agent.gateway_parts.users_control_service import execute_users_direct
        return execute_users_direct(execution.agent, command)
    if command.kind == "memory":
        from ...agent.gateway_parts.memory_candidate_control import execute_memory_candidate_direct
        return execute_memory_candidate_direct(execution.agent, command, execution.state.session_id, message_id)
    if command.kind == "agents":
        from ...agent.gateway_parts.agents_control_service import execute_agents_direct
        return execute_agents_direct(execution.agent, command, execution.state.session_id, message_id)
    if command.kind in {"script", "skill"}:
        from ...agent.gateway_parts.asset_view_control import (
            asset_view_usage,
            execute_asset_view_direct,
        )
        return execute_asset_view_direct(execution.agent, command, usage_provider=asset_view_usage)
    return _execute_local_control(execution, command)


# LLM: 开关打开时凭据异常在原控制重试之外收口；保持 G1 原因码，结构化 rejected 表示本次零请求，而非运输 UNKNOWN。
# 函数用途: 把本机凭据失败转换为终端可显示、可读取原因码的控制结果。
def _credentialed_gateway_control(execution, command, *, message_id: str, target_control_message_id: str):
    try:
        return _execute_gateway_control(execution, command, message_id=message_id, target_control_message_id=target_control_message_id)
    except LocalClientCredentialError as exc:
        return ConversationControlResult(command.kind, False, str(exc), error_code=exc.reason_code,
                                         delivery_status="rejected", control_state="rejected")


# LLM: 控制请求通过同一客户端写入；目录只投影一次，重试必须保持身份、目录与精确 Compact 目标不变。
# G3 完整 Agent 分支在原身份头内附凭据；读取在 urlopen 的网络异常捕获之前：开关开时失败由外层返回未发送，开关关时降级。
# 函数用途:向本机 Gateway 提交即时控制，保证多用户身份和精确停止目标不在传输层漂移。
def _execute_gateway_control(
    execution: ChatControlExecution,
    command: ConversationControlCommand,
    *,
    message_id: str = "",
    target_control_message_id: str = "",
) -> ConversationControlResult:
    port = int(getattr(getattr(execution.agent, "config", None), "gateway_port", 0) or 0)
    if port <= 0:
        return ConversationControlResult(command.kind, False, "Gateway 控制入口未启用。")
    expected_turn_id = (
        str(execution.state.request_id or "").strip()
        if command.kind in {"steer", "stop"}
        else ""
    )
    client_message_id = str(message_id or "").strip() or new_id("control")
    payload = {
        "command": _command_text(command),
        "user_id": "local-agent",
        "channel": "chat",
        "conversation_id": execution.state.session_id or "default",
        "metadata": {
            **({"client_capabilities": {"tui_streaming": True}} if execution.tui_streaming else {}),
            "message_id": client_message_id,
            "expected_turn_id": expected_turn_id,
        },
    }
    selected_control_target = str(target_control_message_id or "").strip()
    expected_execution = deepcopy(execution.state.expected_execution)
    if expected_execution is not None:
        payload["metadata"]["expected_execution"] = expected_execution
    if execution.state.model_payload is not None:
        payload["metadata"]["model_payload"] = execution.state.model_payload
    from .gateway_client import _gateway_submit_workspace

    workspace = _gateway_submit_workspace(
        execution.agent, workspace_root=None, workspace_roots=None,
    )
    if workspace.get("cwd"):
        payload["workspace"] = workspace
    if selected_control_target:
        payload["metadata"]["target_control_message_id"] = selected_control_target
    timeout = _gateway_control_timeout(execution, command)
    from .gateway_client import request_gateway_with_retry

    last_error = None
    stop_outcome_unknown = False

    def send(path, data, remaining):
        nonlocal last_error, stop_outcome_unknown
        expires_at = execution.stop_expires_at if command.kind == "stop" else execution.setting_expires_at
        if expires_at is not None:
            remaining = min(remaining, expires_at - time.time())
            if remaining < 0.1:
                return 0, {}
        try:
            status, body = _post_chat_control(execution, port, path, data, remaining)
        except (urllib.error.URLError, OSError, json.JSONDecodeError) as exc:
            last_error = exc
            stop_outcome_unknown = True
            return 0, {}
        if command.kind == "stop" and body.get("effect_outcome") != "not_started":
            stop_outcome_unknown = True
        if not status:
            last_error = OSError("gateway client transport returned no status")
        return status, body

    scoped_stop = command.operation in {"session", "thread"}
    turn_stop = command.kind == "stop" and command.operation != "interrupt" and not selected_control_target
    if turn_stop:
        if command.operation == "thread" and not command.target_id:
            return ConversationControlResult(
                "stop", False, "请使用 /stop thread <线程编号> 明确停止目标。", control_state="rejected",
            )
        stop_payload = {
            "user_id": payload["user_id"],
            "channel": payload["channel"],
            "conversation_id": payload["conversation_id"],
            "message_id": client_message_id,
            "scope": "session" if command.operation == "session" else "thread",
        }
        if command.operation == "thread":
            stop_payload["thread_id"] = command.target_id
        if not scoped_stop and expected_turn_id:
            stop_payload["expected_turn_id"] = expected_turn_id
        if not scoped_stop and expected_execution is not None:
            stop_payload["expected_execution"] = expected_execution
        budget = 10.0
        if execution.stop_expires_at is not None:
            budget = min(budget, execution.stop_expires_at - time.time())
        deadline = time.monotonic() + budget
        status, body = request_gateway_with_retry(
            lambda remaining: send("/client/turn-stop", stop_payload, remaining),
            deadline=deadline, turn_stop=True,
        )
        if status == 404 and not body.get("error_code") and not body.get("reason_code"):
            if scoped_stop:
                return ConversationControlResult(
                    "stop", False, "当前 Gateway 仅支持 /stop 停止当前线程。请升级 Gateway 后再使用指定范围的停止。",
                    control_state="rejected",
                )
            remaining = deadline - time.monotonic()
            if remaining >= 0.1:
                status, body = send("/control", payload, remaining)
                if 0 < status < 500:
                    result = _gateway_control_result_from_body("stop", {**body, "_http_status": status})
                    return fast_replace(result, message=f"{result.message}\n当前 Gateway 仅支持停止当前线程。")
        elif status:
            result = _gateway_control_result_from_body("stop", {**body, "_http_status": status})
            if status == 404:
                return fast_replace(result, control_state="rejected")
            if status < 429 or result.operation_id:
                return result
        # 一轮运输预算耗尽不等于服务端已给出终态。持久 outbox 仍按原消息号与原目标退避。
        return ConversationControlResult(
            "stop", False, "尚未收到本次停止的确认。", error_code=str(body.get("error_code") or "STOP_TRANSPORT_UNCONFIRMED"),
            delivery_status="unknown", control_state="transport_unknown",
            details={"effect_outcome": "unknown" if stop_outcome_unknown else "not_started"},
        )

    retry_deadline = time.monotonic() + CONTROL_RETRY_WINDOW_SECONDS
    for _attempt in range(2):
        deadline = time.monotonic() + timeout
        status, body = send("/control", payload, timeout)
        if command.kind == "status":
            if status == 503:
                notify = execution.on_status_sync
                status, body = request_gateway_with_retry(
                    lambda remaining: send("/control", payload, remaining),
                    deadline=deadline, initial=(status, body),
                    on_busy_exhausted=(lambda: notify(False)) if notify is not None else None,
                )
                if status == 503:
                    return ConversationControlResult(
                        "status", False, "Gateway 暂未返回状态。请稍后重新运行 /status。",
                        control_state="terminal_unknown",
                    )
            if status == 200 and execution.on_status_sync is not None:
                execution.on_status_sync(True)
        if status:
            result = _gateway_control_result_from_body(command.kind, {**body, "_http_status": status})
            # 有稳定外部消息号的调用者（如 TUI outbox）自行负责重试，不能嵌套两套退避。
            if not message_id and not execution.tui_streaming and _plain_retryable_refusal(status, result):
                return _retry_plain_refusal(
                    execution,
                    result,
                    retry_deadline,
                    lambda budget: send("/control", payload, timeout if budget is None else min(timeout, budget)),
                )
            return result
    return ConversationControlResult(
        command.kind, False,
        f"Gateway 控制入口暂时不可用：{type(last_error).__name__ if last_error else 'UnknownError'}。",
        control_state="transport_unknown",
    )


_TRANSIENT_CONTROL_BUSY_CODES = frozenset({"GATEWAY_CONTROL_IO_BUSY", "GATEWAY_LOCK_BUSY"})


def is_transient_control_contention(kind: str, result: ConversationControlResult) -> bool:
    return (
        kind == "model"
        and not result.operation_id
        and result.error_code in _TRANSIENT_CONTROL_BUSY_CODES
        and isinstance(result.details, dict)
        and result.details.get("retryable") is True
        and result.details.get("effect_outcome") == "not_started"
    )


def _plain_retryable_refusal(status: int, result: ConversationControlResult) -> bool:
    return (status == 503 and not result.ok and not result.operation_id
            and result.control_state == "transport_unknown"
            and bool(control_retry_notice(result.error_code, result.delivery_status, result.details, result.message)))


def _retry_plain_refusal(execution, result, deadline, post):
    """只重发网关明确未执行的同一载荷，取得操作号后永远只读。"""
    if execution.on_control_retry is not None:
        execution.on_control_retry(result.message)
    # 仅沿用首条明确拒收的说明，结束时不重复承诺自动重试。
    first_reason = result.message.partition("。")[0].partition("，")[0]
    kind = result.kind
    operation_id = ""
    attempts = 0
    while True:
        attempts += 1
        delay = control_retry_delay(attempts, ACTIVE_TURN_RETRY_INITIAL_SECONDS, ACTIVE_TURN_RETRY_MAX_SECONDS)
        transient = not operation_id and is_transient_control_contention(kind, result)
        if not transient:
            remaining = deadline - time.monotonic()
            if remaining <= delay + 0.1:
                break
        time.sleep(delay)
        if transient:
            deadline = max(deadline, time.monotonic() + CONTROL_RETRY_WINDOW_SECONDS)
            budget = None
        else:
            remaining = deadline - time.monotonic()
            if remaining < 0.1:
                break
            budget = remaining
        if operation_id:
            try:
                poll_timeout = 2.0 if budget is None else min(2.0, budget)
                result = request_gateway_control_status(execution, operation_id, timeout=poll_timeout)
            except InterruptedError:
                raise
            except (OSError, json.JSONDecodeError):
                continue
        else:
            status, body = post(budget)
            result = _gateway_control_result_from_body(kind, {**body, "_http_status": status})
            if _plain_retryable_refusal(status, result):
                continue
            operation_id = result.operation_id
            if not operation_id:
                if not status:
                    return ConversationControlResult(kind, False, "网关未返回重试结果，无法确认是否生效。请先核对当前状态。",
                                                     control_state="terminal_unknown", delivery_status="unknown")
                return result
        if result.control_state in CONTROL_SETTLED_STATES and not control_result_needs_poll(result):
            return result
    if operation_id:
        return ConversationControlResult(kind, False, "期限内未能确认操作结果，已停止查询。请先核对当前状态。",
                                         operation_id=operation_id, control_state="terminal_unknown", delivery_status="unknown")
    reason = f"{first_reason}，本次操作未生效"
    message = (new_session_retry_ended_message(reason) if kind == "new"
               else f"{reason}，已停止自动重试。你可以稍后再试。")
    return fast_replace(result, message=message, control_state="rejected",
                        details={**result.details, "retryable": False})


def _post_chat_control(
    execution: ChatControlExecution, port: int, path: str, payload: dict, timeout: float,
) -> tuple[int, dict]:
    post_json = getattr(execution.agent, "post_gateway_json", None)
    if callable(post_json):
        status, decoded = post_json(path, payload, timeout=timeout)
        return int(status or 0), dict(decoded) if isinstance(decoded, dict) else {}
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}",
        data=hot_json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "X-User-Id": "local-agent",
            "X-Channel": "chat",
            **gateway_client_credentials(execution.agent).headers(),
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            decoded = json.loads(response.read().decode("utf-8", "replace"))
            code = getattr(response, "status", 200)
            return (code if type(code) is int else 200), decoded if isinstance(decoded, dict) else {}
    except urllib.error.HTTPError as exc:
        return int(exc.code), _http_error_body(exc)


# LLM: 轮询稳定控制操作只读且必须核验所有者与准确会话；操作身份只定位回执，不能替代任一作用域事实。
# G3 在原身份/会话头处追加唯一凭据；开关开时读取失败不创建 HTTP 请求，开关关时降级发送。
# 函数用途: 按 Gateway 返回的 operation_id、当前 TUI 身份和精确会话查询最终状态。
def request_gateway_control_status(
    execution: ChatControlExecution,
    operation_id: str,
    *,
    timeout: float = 2.0,
) -> ConversationControlResult:
    stable_id = str(operation_id or "").strip()
    port = int(getattr(getattr(execution.agent, "config", None), "gateway_port", 0) or 0)
    if not stable_id or port <= 0:
        return ConversationControlResult(
            "unsupported",
            False,
            "控制操作编号无效。",
            operation_id=stable_id,
            control_state="transport_unknown",
        )
    get_json = getattr(execution.agent, "get_gateway_json", None)
    if callable(get_json):
        status, decoded = get_json(
            f"/control-status/{stable_id}",
            timeout=timeout,
            conversation_id=execution.state.session_id or "default",
        )
        if int(status or 0) <= 0:
            return ConversationControlResult(
                "unsupported",
                False,
                "控制操作状态暂时无法读取。",
                operation_id=stable_id,
                control_state="transport_unknown",
            )
        body = dict(decoded) if isinstance(decoded, dict) else {}
        body["_http_status"] = int(status)
    else:
        request = urllib.request.Request(
            f"http://127.0.0.1:{port}/control-status/{stable_id}",
            headers={
                "X-User-Id": "local-agent",
                "X-Channel": "chat",
                "X-Conversation-Id": execution.state.session_id or "default",
                **gateway_client_credentials(execution.agent).headers(),
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                decoded = json.loads(response.read().decode("utf-8", "replace"))
                body = decoded if isinstance(decoded, dict) else {}
        except urllib.error.HTTPError as exc:
            body = _http_error_body(exc)
        except (urllib.error.URLError, OSError, json.JSONDecodeError):
            return ConversationControlResult(
                "unsupported",
                False,
                "控制操作状态暂时无法读取。",
                operation_id=stable_id,
                control_state="transport_unknown",
            )
    return _gateway_control_result_from_body(
        str(body.get("kind") or "unsupported"),
        body,
    )


# LLM: HTTP控制响应把操作身份、投递状态、error_code及类型化详情与本地化文案分开保留；调用方不得从文字推断中断、重试安全性或恢复数量。
# 函数用途: 把控制 HTTP 字典恢复成含结构化错误码和详情的共享 ConversationControlResult。
def _gateway_control_result_from_body(
    fallback_kind: str,
    body: dict[str, object],
) -> ConversationControlResult:
    delivery_status = str(body.get("delivery_status") or "")
    if delivery_status not in {"", "accepted", "rejected", "unknown"}:
        delivery_status = ""
    control_state = str(body.get("control_state") or "")
    error_code = str(body.get("error_code") or "")
    try:
        http_status = int(body.get("_http_status") or 0)
    except (TypeError, ValueError):
        http_status = 0
    if error_code == "IDEMPOTENCY_CONFLICT":
        control_state = "conflict"
    elif http_status in {400, 401, 403}:
        control_state = "rejected"
    elif http_status >= 429:
        control_state = "transport_unknown"
    elif (http_status == 200 and fallback_kind == "status" and not control_state
          and not body.get("operation_id") and _is_finished_status_snapshot(body)):
        control_state = "completed"
    kind = str(body.get("kind") or fallback_kind or "unsupported")
    message = body.get("message") or body.get("error")
    if kind == "stop" and not message and control_state in {"terminal_unknown", "physical_exit_unconfirmed"}:
        from ...agent.conversation.control_commands import unconfirmed_stop_message

        message = unconfirmed_stop_message()
    details = dict(body["details"]) if isinstance(body.get("details"), dict) else None
    if (kind == "model" and http_status == 503 and body.get("ok") is False
            and body.get("effect_outcome") == "not_started" and body.get("retryable") is True):
        if not delivery_status:
            delivery_status = "rejected"
        if details is None:
            details = {"effect_outcome": "not_started", "retryable": True}
    return ConversationControlResult(
        kind,
        bool(body.get("ok")),
        str(message or "控制命令没有返回结果。"),
        request_id=str(body.get("request_id") or ""),
        status=_conversation_task_status_from_body(body.get("task_status")),
        delivery_status=delivery_status,
        guidance_dedupe_key=str(body.get("guidance_dedupe_key") or ""),
        operation_id=str(body.get("operation_id") or ""),
        control_state=control_state,
        error_code=error_code,
        details=details,
    )


def _is_finished_status_snapshot(body: dict[str, object]) -> bool:
    """只读快照没有持久操作编号。完整回执可结清本次 TUI 查询。"""
    if (body.get("kind"), body.get("status"), body.get("disposition")) != ("status", "control", "system_command"):
        return False
    task_status = body.get("task_status")
    if body.get("ok") is True:
        return (body.get("delivery_status") == "accepted" and isinstance(task_status, dict)
                and task_status.get("state") in ("idle", "queued", "running", "stopping"))
    error = body.get("error_code")
    return (body.get("ok") is False and body.get("effect_outcome") == "not_started"
            and not body.get("delivery_status") and isinstance(error, str) and bool(error.strip()))


# LLM: HTTP任务状态是不可信适配输入，只恢复冻结标量字段及有界持久工作记录；畸形值不得成为压缩边界或运行状态。
# 函数用途: 将Gateway任务状态与原模型指标安全恢复为共享dataclass，保留真实Compact代数与同会话累计，不从正文推断。
def _conversation_task_status_from_body(value: object) -> ConversationTaskStatus | None:
    if not isinstance(value, dict):
        return None
    state = str(value.get("state") or "idle").strip().lower()
    if state not in {"idle", "queued", "running", "stopping"}:
        state = "idle"
    compact_generation = _optional_nonnegative_int(value.get("compact_generation"))
    durable_work: list[NamedConversationWorkStatus] = []
    raw_work = value.get("durable_work")
    if isinstance(raw_work, list | tuple):
        for row in raw_work[:64]:
            if not isinstance(row, dict):
                continue
            kind = str(row.get("kind") or "").strip().lower()
            name = str(row.get("name") or "").strip()
            if kind != "goal" or not name:
                continue
            durable_work.append(
                NamedConversationWorkStatus(
                    kind=kind,
                    name=name[:64],
                    status=str(row.get("status") or "")[:32],
                    elapsed_seconds=_nonnegative_float(row.get("elapsed_seconds")),
                )
            )
    return ConversationTaskStatus(
        state=state,
        task=str(value.get("task") or ""),
        elapsed_seconds=_nonnegative_float(value.get("elapsed_seconds")),
        queued_count=_optional_nonnegative_int(value.get("queued_count")),
        recent_progress=str(value.get("recent_progress") or ""),
        subagent_total=_optional_nonnegative_int(value.get("subagent_total")),
        subagent_running=_optional_nonnegative_int(value.get("subagent_running")),
        subagent_done=_optional_nonnegative_int(value.get("subagent_done")),
        subagent_failed=_optional_nonnegative_int(value.get("subagent_failed")),
        subagent_other_labels=_label_counts(value.get("subagent_other_labels")),
        model_name=value["model_name"] if isinstance(value.get("model_name"), str) else None,
        compact_generation=compact_generation,
        context_usage=_status_context_usage(value.get("context_usage")),
        model_timing=_status_model_timing(value.get('model_timing')),
        model_usage=public_model_metrics(value.get('model_usage')),
        im_task_status=value["im_task_status"] if isinstance(value.get("im_task_status"), dict) else None,
        user_role=str(value.get("user_role") or ""),
        permission_mode=str(value.get("permission_mode") or ""),
        verbose_level=str(value.get("verbose_level") or ""),
        durable_work=tuple(durable_work) if isinstance(raw_work, (list, tuple)) else None,
        monitors=value["monitors"] if isinstance(value.get("monitors"), dict) else None,
        quarantined_wakes=_nonnegative_int(value.get("quarantined_wakes")),
        background_roots=[row for row in value["background_roots"] if isinstance(row, dict)]
        if isinstance(value.get("background_roots"), list) else [],
        active_mcp_subprocess_count=_optional_nonnegative_int(value.get("active_mcp_subprocess_count")),
    )


# LLM: 数值控制投影拒绝布尔值和畸形字符串，不得静默把它们转换成状态权威。
# 函数用途: 将控制结果中的整数计数安全收口为非负值。
# LLM: 只接受 Gateway 算好的 [标签, 非负整数] 对；有界复制，畸形项跳过，客户端不重算或另写失败类型映射。
# 函数用途: 解析 /status 里“异常”子代理按界面标签的细分。
def _label_counts(value: object) -> tuple[tuple[str, int], ...]:
    if not isinstance(value, (list, tuple)):
        return ()
    rows = []
    for item in value[:_STATUS_LABEL_LIMIT_COUNT]:
        if not (isinstance(item, (list, tuple)) and len(item) == 2 and isinstance(item[0], str)):
            continue
        count = _nonnegative_int(item[1])
        if 0 < len(item[0]) <= _STATUS_LABEL_MAX_CHARS and count:
            rows.append((item[0], count))
    return tuple(rows)


# LLM: 本地CLI控制执行依赖；保留当前线程和原命令语义，不从展示值推运行状态，联测控制运输。
# 函数用途: 把CLI状态计数转成非负整数，不以坏值推断运行成功。
def _nonnegative_int(value: object) -> int:
    if isinstance(value, bool):
        return 0
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


# LLM: 可选压缩代次必须区分字段缺失与规范零代。
# 函数用途: 安全读取可选的 Compact 代数，非法输入返回空。
def _optional_nonnegative_int(value: object) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return None


# LLM: 已用时只供展示，不接受运输层传来的负数或非数值。
# 函数用途: 将控制结果中的耗时安全收口为非负秒数。
def _nonnegative_float(value: object) -> float:
    if isinstance(value, bool):
        return 0.0
    try:
        return max(0.0, float(value or 0.0))
    except (TypeError, ValueError):
        return 0.0


# LLM: 幂等冲突等结构化HTTP错误是终态协议事实；读取其JSON正文，防止客户端把它们当运输故障重试。
# 函数用途: 从 urllib HTTPError 中读取控制接口的结构化错误对象。
def _http_error_body(exc: urllib.error.HTTPError) -> dict[str, object]:
    try:
        with exc:
            payload = json.loads(exc.read().decode("utf-8", "replace"))
    except (OSError, json.JSONDecodeError, ValueError):
        return {}
    result = payload if isinstance(payload, dict) else {}
    result["_http_status"] = int(exc.code)
    return result


# LLM: 窗口只选择精确 request；停止委托原 worker 句柄和正式运行绑定，不能读另一线程的当前参数猜身份。
# 函数用途: 本地压缩status只读既有会话；其余控制保留中断、资源停止与Gateway专属操作的边界。
# context/compact/recover/endtask/wakes/effort、/model 文字形式、/skills、/settings 与会话插件控制依赖 Gateway 的 canonical 会话、运行库和 owner 解析，本地模式直接拒绝并提示改用 Gateway。
# /new 在停止分支前单独处理；忙态拒绝而不发送停止或修改后台资源。
def _execute_local_control(
    execution: ChatControlExecution,
    command: ConversationControlCommand,
) -> ConversationControlResult:
    state = execution.state
    request_id = str(state.request_id or "").strip()
    if command.kind == "stop" and command.operation in {"session", "thread"}:
        return ConversationControlResult(
            "stop", False, "按范围停止需要连接 Gateway。本地直连请使用 /stop 停止当前回合。",
            control_state="rejected",
        )
    if command.kind == 'route':
        try:
            from ...agent.conversation.route_mode import execute_route_control

            thread = _chat_existing_thread(execution.agent, state.session_id)
            result = execute_route_control(execution.agent, command, thread,
                                           actor_id=str(getattr(thread, 'canonical_user_id', '') or ''), channel='chat')
            if result.ok:
                # 本地直连模式不经 Gateway 受理，设置照常保存，但只有经 Gateway 的新请求才会按它委派。
                result = fast_replace(
                    result, message=result.message + '本地直连模式不经 Gateway 受理：设置已保存，经 Gateway 的新请求才按它委派。',
                )
            return result
        except (ImportError, OSError, ValueError, TypeError, AttributeError, RuntimeError):
            return ConversationControlResult('route', False, '当前会话路由控制不可用，设置结果未确认。',
                                             delivery_status='unknown')
    if command.kind == "new":
        if state.running or state.queued_count:
            return ConversationControlResult("new", False, "前台回合仍在运行；请等待完成或先 /stop 再 /new。",
                                             error_code="NEW_SESSION_BUSY")
        from ...agent.conversation.new_session import new_session_result
        store = execution.agent.conversation_store
        home = getattr(execution.agent, "home_paths", None)
        thread, error = store.threads.resolve_report(channel="chat", channel_conversation_id=state.session_id or "default",
            channel_user_id="local-agent")
        if error:
            return ConversationControlResult("new", False, "会话绑定不可读，未切换。", error_code="THREAD_BINDING_UNAVAILABLE")
        if thread is None:
            thread = store.threads.get_or_create({"canonical_user_id": "local-agent", "channel": "chat",
                "channel_conversation_id": state.session_id or "default", "channel_user_id": "local-agent",
                "owner_id": getattr(home, "owner_id", ""), "owner_home": str(getattr(home, "owner_home_dir", "") or ""),
                "cwd": str(getattr(execution.agent, "root", "") or "")})
        binding = next((row for row in thread.channel_bindings if row.channel == "chat" and row.channel_user_id == "local-agent"
            and row.channel_conversation_id == (state.session_id or "default")), None)
        if binding is None:
            return ConversationControlResult("new", False, "当前通道绑定不一致，未切换。", error_code="THREAD_SUCCESSOR_CHANNEL_MISMATCH")
        # LLM: expected owner/home取当前Agent，不取被索引到的记录；继任原文件锁内重验，不能因坏索引跨owner归档。
        # 函数用途: 拒绝Direct入口的外来或并发换主记录。
        def validate_owner(latest):
            if home is not None and (latest.owner_id, latest.owner_home) != (home.owner_id, str(home.owner_home_dir)):
                raise ValueError("THREAD_SUCCESSOR_OWNER_MISMATCH")
        return new_session_result(store, thread.thread_id, title=command.value, binding=binding, validate=validate_owner)
    if command.kind == "compact" and command.operation == "status":
        from ...agent.conversation.compact_threshold_policy import compact_status_result

        store = execution.agent.conversation_store
        thread = (store.threads.load(state.session_id) if state.session_id.startswith("thread-")
                  else store.threads.resolve(channel="chat", channel_conversation_id=state.session_id, channel_user_id="local-agent"))
        return compact_status_result(execution.agent, thread)
    if command.kind in {"context", "compact", "recover", "endtask", "wakes", "model", "effort", "skills", "settings", "plugins"}:
        return ConversationControlResult(
            command.kind,
            False,
            f"/{command.kind} 需要使用 canonical Gateway 会话；请用 chat --gateway。",
        )
    if command.kind == "status":
        from ...agent.user_space import owner_storage_status

        status = _local_status(execution)
        storage = owner_storage_status(getattr(execution.agent, "home_paths", None))
        return ConversationControlResult(
            "status",
            True,
            render_conversation_task_status(status, storage_status=storage),
            request_id=request_id,
            status=status,
        )
    if command.kind == "goal":
        return ConversationControlResult(
            command.kind,
            False,
            "命名持续任务需要 Gateway 的持久会话和后台续跑；"
            "请使用默认 my-agent 或 chat --gateway。",
        )
    if command.kind == "verbose":
        return _execute_local_verbose(execution, command)
    if command.kind == "steer":
        if not state.running or not request_id:
            return ConversationControlResult(
                "steer",
                False,
                "当前没有运行中的内容，补充要求未保存。",
            )
        try:
            execution.agent.conversation_store.guidance.append(
                {
                    "target_type": "request",
                    "target_id": request_id,
                    "message": command.value,
                    "sender": "local-cli",
                    "priority": "high",
                    "delivery": "current_request",
                }
            )
        except Exception:
            return ConversationControlResult("steer", False, "当前任务的补充通道暂时不可用。")
        return ConversationControlResult(
            "steer",
            True,
            "已补充到当前任务；代理会在下一个安全点按新要求调整。",
            request_id=request_id,
        )
    return _execute_local_stop(execution, command)


# LLM: 与 Gateway 入口同一事实源：只追加 runtime_events（runtime_db.user_interrupt），用本次调用已发布的精确身份；
#   还没发布身份（模型启动前就中断）或运行库不可用时不记，失败静默退回旧行为，不影响中断本身。
# 函数用途: 本地入口中断到一轮时记下“这是用户中断的”，账本自愈据此在续接窗口内保留原任务。
def _record_local_user_interrupt(execution: ChatControlExecution, binding: dict[str, str]) -> None:
    from ...agent.runtime_db.user_interrupt import record_user_interrupt

    repo = getattr(getattr(execution.agent, "subagents", None), "runtime_db", None)
    task_id = str(binding.get("task_id") or "").strip()
    if repo is None or not task_id:
        return
    try:
        record_user_interrupt(repo, task_id, source="local_interrupt", binding=binding)
    except Exception:  # noqa: BLE001 记录是续接的附加事实，失败只退回旧行为
        return


# LLM: interrupt 不关闭执行权和资源；stop 在原 task guard 内关权并冻结，迟到回调由同一调用句柄拒绝。
#   没有运行中回合不代表没有遗留资源：回合被 /interrupt 后托管后台进程按设计继续跑，因此 /stop 再退一步
#   回收本会话登记的资源，而不是直接回"没有运行中的内容"（D10 验收发现用户当时无路可走）。没有回合时的
#   /interrupt 不走这条回收（中断不冒充资源清理，C12a 2026-10-01 与 Gateway 入口对齐）。
# 函数用途: 中断本地当前回合；无回合时 /stop 回收本会话遗留资源、/interrupt 如实回无可中断；冻结失败单列未知，不伪报全部退出。
def _execute_local_stop(
    execution: ChatControlExecution, command: ConversationControlCommand,
) -> ConversationControlResult:
    request_id = str(execution.state.request_id or "").strip()
    control = execution.state.local_run
    if not request_id and command.operation == "interrupt":
        # 中断不冒充资源清理（R10）：没有运行中回合时 /interrupt 什么都不停，遗留资源只归 /stop 收。
        return ConversationControlResult("stop", False, "当前没有执行中的回合，无需中断。")
    if not request_id:
        return _stop_session_background_resources(execution, command)
    if control is not None and control.request_id != request_id:
        return ConversationControlResult(
            "stop", False, "当前回合控制身份发生变化，请重新查看状态。", request_id=request_id,
            error_code="TASK_CONTROL_IDENTITY_CONFLICT",
        )
    if command.operation == "interrupt":
        interrupted = (
            control.request_interrupt() if control is not None
            else interrupt_by_name(conversation_request_interrupt_name(request_id))
        )
        if interrupted and control is not None:
            _record_local_user_interrupt(execution, control.runtime_authority())
        return ConversationControlResult(
            "stop", interrupted, "已中断本轮模型与工具执行链。" if interrupted else "当前回合已结束。",
            request_id=request_id,
        )
    try:
        from ...agent.conversation.local_run_control import prepare_local_task_stop

        if control is None:
            raise ValueError("当前消息没有正式的运行绑定入口")
        resources = prepare_local_task_stop(execution.agent, control)
    except (OSError, RuntimeError, TypeError, ValueError, KeyError):
        return ConversationControlResult(
            "stop", False, "本次任务资源停止尚未确认，请查看运行状态。", request_id=request_id,
            delivery_status="unknown", error_code="TASK_RESOURCE_STOP_UNCONFIRMED",
        )
    _retire_local_guidance(execution.agent, request_id)
    _cleanup_local_resources(request_id, resources)
    if resources is not None and resources.unconfirmed:
        return ConversationControlResult(
            "stop", False, "本轮已中断，部分任务资源停止尚未确认。", request_id=request_id,
            delivery_status="unknown", error_code="TASK_RESOURCE_STOP_UNCONFIRMED",
        )
    return ConversationControlResult(
        "stop", True, "已受理停止请求，正在清理本任务资源。", request_id=request_id,
        delivery_status="accepted",
    )


# LLM: 只回收本会话（精确 thread_id）登记且仍在运行的托管资源；没有登记就如实回"没有运行中的内容"，
#   不把空结果说成失败。停止走与 gateway 侧同一条路径（登记表冻结意图 + 原 host 按进程组回收），
#   不新增第二套停止实现；未确认停止时报 unknown 并给错误码，不伪报已停。
# 函数用途: 在无运行中回合时，回收本会话遗留的后台资源并返回控制结果。
def _stop_session_background_resources(
    execution: ChatControlExecution, command: ConversationControlCommand,
) -> ConversationControlResult:
    thread_id = str(execution.state.session_id or "").strip()
    try:
        from ...agent.gateway_parts.background_resource_report import (
            background_resource_lines,
            background_store_root,
            list_running_background_processes,
            session_background_processes,
            stop_background_processes,
        )

        owner_home = str(getattr(getattr(execution.agent, "home_paths", None), "owner_home_dir", "") or "")
        # 与后台进程写入端同源：ShellTool 用 effective_workspace_root 构造 store 根
        # （tooling/shell.py:1199），这里不能换成 agent.root 或 owner_home，否则会读错目录。
        workspace = str(getattr(execution.agent, "effective_workspace_root", "") or "")
        store_root = background_store_root(workspace, owner_home)
        running, errors = list_running_background_processes(store_root)
        mine = session_background_processes(running, thread_id)
    except (OSError, RuntimeError, TypeError, ValueError, KeyError):
        return ConversationControlResult(
            "stop", False, "本会话资源状态暂时不可读，请稍后重试。", delivery_status="unknown",
            error_code="TASK_RESOURCE_STOP_UNCONFIRMED",
        )
    if errors:
        return ConversationControlResult(
            "stop", False, "本会话资源登记表存在损坏记录，未执行停止。", delivery_status="unknown",
            error_code="TASK_RESOURCE_STOP_UNCONFIRMED",
        )
    if not mine:
        return ConversationControlResult("stop", False, "当前没有运行中的内容，无需停止。")
    try:
        results = stop_background_processes(store_root, mine)
    except (OSError, RuntimeError, TypeError, ValueError, KeyError):
        return ConversationControlResult(
            "stop", False, "本会话资源停止尚未确认，请查看运行状态。", delivery_status="unknown",
            error_code="TASK_RESOURCE_STOP_UNCONFIRMED",
        )
    if any(not row["stopped"] for row in results):
        return ConversationControlResult(
            "stop", False,
            f"已受理停止 {len(results)} 个后台资源，部分尚未确认退出：\n"
            + "\n".join(background_resource_lines(mine, results)),
            delivery_status="unknown", error_code="TASK_RESOURCE_STOP_UNCONFIRMED",
        )
    return ConversationControlResult(
        "stop", True,
        f"已停止本会话遗留的 {len(results)} 个后台资源：\n"
        + "\n".join(background_resource_lines(mine, results)),
        delivery_status="accepted",
    )


# LLM: 插话持久操作经 guidance 领域组件； Local stop retires only the interrupted request's pending steer inputs.
# 函数用途:防止本地窗口停止后，旧 `/btw` 在后续新一轮里意外生效。
def _retire_local_guidance(agent: object, request_id: str) -> None:
    try:
        store = agent.conversation_store
        entries = store.guidance.pending("request", request_id, limit=0)
        store.guidance.ledger.mark_delivered([entry.guidance_id for entry in entries])
    except Exception:
        return


# LLM: 本地详细输出与Gateway持久化同一逐线程设置，不开启模型回合。
# 函数用途:在本地直跑窗口读取或修改过程显示档位，并直接返回系统回执。
def _execute_local_verbose(
    execution: ChatControlExecution,
    command: ConversationControlCommand,
) -> ConversationControlResult:
    try:
        from ...agent.conversation.verbose import effective_verbose_level, initial_verbose_settings

        client = {"client_capabilities": {"tui_streaming": execution.tui_streaming}}
        store = execution.agent.conversation_store
        thread = store.threads.get_or_create(
            {
                "canonical_user_id": "local-agent",
                "channel": "chat",
                "channel_conversation_id": execution.state.session_id or "default",
                "channel_user_id": "local-agent",
                **initial_verbose_settings(execution.agent.config, client),
                "title": "会话设置",
            }
        )
        if command.value:
            thread = store.threads.update_verbose_level(thread.thread_id, command.value)
        return ConversationControlResult(
            "verbose",
            True,
            render_verbose_control(
                effective_verbose_level(thread, client),
                command,
            ),
        )
    except Exception:
        return ConversationControlResult(
            "verbose",
            False,
            "当前会话的详细过程设置暂时不可用，请稍后重试。",
        )


# LLM: 本地/status与Gateway共用角色、权限、上下文及原模型累计快照，不创建线程、写快照或调用模型。
# 函数用途:生成本地直跑任务的即时状态快照。
def _local_status(execution: ChatControlExecution) -> ConversationTaskStatus:
    from types import SimpleNamespace

    from ...agent.gateway_parts.status_projection import status_display_facts

    state = execution.state
    facts = status_display_facts(execution.agent, scope=SimpleNamespace(
        channel="chat", conversation_id=state.session_id or "default", user_id="local-agent"))
    status = "running" if state.running else "queued" if state.queued_count else "idle"
    return ConversationTaskStatus(
        state=status,
        task=state.prompt if state.running else "",
        elapsed_seconds=(
            max(0.0, time.perf_counter() - state.started_at)
            if state.running and state.started_at
            else 0.0
        ),
        queued_count=state.queued_count,
        recent_progress="正在处理" if state.running else "",
        model_name=str(
            getattr(getattr(execution.agent, "config", None), "model_name", "") or ""
        ),
        context_usage=facts["context_usage"],
        user_role=facts["user_role"],
        permission_mode=facts["permission_mode"],
        im_task_status=facts["im_task_status"],
        model_timing=facts['model_timing'],
        model_usage=facts['model_usage'],
    )


# LLM: 只接收原控制事务固定的主/子资源，不携带当前 agent、任务身份或重新查询能力。
# 函数用途: 锁外异步清理本次停止清单，控制界面不等待进程退出。
def _cleanup_local_resources(request_id: str, resources: object | None) -> None:
    if resources is None:
        return
    from ...agent.conversation.task_resources import cleanup_task_resources

    threading.Thread(
        target=cleanup_task_resources, args=(resources,), name=f"cancel-{request_id}", daemon=True,
    ).start()


# LLM: /recover 的 owner 确认码和普通编号必须从结构化字段逐字还原，不能依赖展示文案或丢掉作用域。
# 函数用途: 将结构化恢复命令还原成 Gateway 共用的 /recover 原文。
def _recover_command_text(command: ConversationControlCommand) -> str:
    if command.operation == "owner_view":
        return "/recover owner"
    if command.operation in {"owner_preview", "owner_apply"}:
        confirmation = f" --confirm {command.confirmation_code}" if command.confirmation_code else ""
        return f"/recover owner {command.value}{confirmation}".rstrip()
    return f"/recover {command.value} {command.target_id}".rstrip()


# LLM: 序列化显式控制操作，尤其不能将 interrupt 降级为暂停目标的 /stop；/recover 委托专用还原器保留作用域，/model 保留 default 前缀，
#   /effort revert 保留子命令（解析后 value 只剩编号）；插件 value 已是完整命令，不能再拼第二个前缀；
#   /dir 目录、/fork 截止消息与标题、/restart 原因同样要带上，否则 Gateway 只收到裸命令。
# 函数用途: 还原服务端控制协议，保留/new标题、/compact status与threshold前缀、用户管理和候选原参数，仅用于活请求运输。
def _command_text(command: ConversationControlCommand) -> str:
    if command.kind == "plugins":
        return command.value
    if command.kind == "stop" and command.operation == "interrupt":
        return "/interrupt"
    if command.kind == "context":
        return "/context"
    if command.kind == "compact":
        if command.operation == "status":
            return "/compact status"
        if command.operation == "threshold":
            return f"/compact threshold {command.value}"
        return f"/compact {command.value}".rstrip()
    if command.kind == "effort":
        # revert 的 value 只是编号，要把子命令拼回去
        return f"/effort {'revert ' if command.operation == 'revert' else ''}{command.value}".rstrip()
    if command.kind == "steer":
        return f"/btw {command.value}"
    if command.kind == "goal":
        operation = command.operation or "view"
        if operation == "view":
            return "/goal"
        if operation == "create":
            if command.duration_seconds is not None and command.name:
                return (
                    f"/goal {_duration_token(command.duration_seconds)} "
                    f"{command.name} {command.value}"
                )
            return f"/goal {command.value}"
        if operation == "edit":
            return f"/goal edit {command.value}"
        if command.name:
            return f"/goal {command.name} {operation}"
        return f"/goal {operation}"
    if command.kind == "recover":
        return _recover_command_text(command)
    if command.kind == "endtask":
        # value 是任务 ID，apply 表示带 confirm；Gateway 端按同一解析器重新解析。
        return f"/endtask {command.value}{' confirm' if command.operation == 'apply' else ''}".rstrip()
    if command.kind == "wakes":
        # list 不带参数；view/apply 的 value 是唤醒 ID，apply 表示带 confirm；Gateway 端按同一解析器重新解析。
        if command.operation == "list":
            return "/wakes"
        return f"/wakes replay {command.value}{' confirm' if command.operation == 'apply' else ''}".rstrip()
    if command.kind == "model":
        # vector 必须原样带上子命令，否则 Gateway 会把 /model <编号> 当成选对话模型。
        prefix = {"set_default": "/model default", "vector": "/model vector"}.get(command.operation, "/model")
        return f"{prefix} {command.value}".rstrip()
    # 这些命令的 value 已由解析器规范化，包含完整参数（包括设置值内的空格）；
    # 已退役的 /delegate 也原样保留参数，便于原解析器往返识别并给出迁移提示。
    if command.kind in {
        "route", "new", "users", "verbose", "skills", "settings", "restart",
        "agents", "memory", "schedule", "group", "sessions", "help", "delegate", "workflow", "script", "skill",
    }:
        return f"/{command.kind} {command.value}".rstrip()
    if command.kind == "dir":
        # 目录与分叉截止点、标题都按 shlex 引用还原，Gateway 端同一解析器按 shlex 重新切分。
        return f"/dir {shlex.quote(command.value)}" if command.value else "/dir"
    if command.kind == "fork":
        cutoff = f" {shlex.quote(command.value)}" if command.value else ""
        if getattr(command, "fork_at", 0):
            cutoff = f" --at {command.fork_at}"
        title = f" --title {shlex.quote(command.name)}" if command.name else ""
        return f"/fork{cutoff}{title}"
    if command.kind == "unsupported":
        return f"/{command.operation or 'unsupported'}"
    return f"/{command.kind}"


# LLM: 只解析现有canonical绑定；查询route不能get_or_create，避免底栏刷新产生会话。
# 函数用途: 查找终端当前线程，保留原通道身份和解析错误。
def _chat_existing_thread(agent: object, session_id: str):
    if not session_id:
        return None
    threads = agent.conversation_store.threads
    if session_id.startswith('thread-'):
        return threads.load(session_id)
    thread, error = threads.resolve_report(channel='chat', channel_conversation_id=session_id, channel_user_id='local-agent')
    if error:
        raise ValueError('THREAD_BINDING_UNAVAILABLE')
    return thread


# LLM: 共享模块尚未集成或读取失败都明确未知，不能把false默认值当作实际观察。
# 函数用途: 为TUI有界后台刷新提供只读route快照。
def chat_route_setting(agent: object, session_id: str) -> dict:
    try:
        from ...agent.conversation.route_mode import route_setting

        thread = _chat_existing_thread(agent, session_id)
        if thread is None:
            return {'enabled': None, 'source': 'unknown', 'revision': None}
        setting = route_setting(agent, thread, actor_id=str(getattr(thread, 'canonical_user_id', '') or ''), channel='chat')
        if (isinstance(setting, dict) and isinstance(setting.get('enabled'), bool)
                and setting.get('source') in ('thread', 'default')
                and type(setting.get('revision')) is int and setting['revision'] >= 0):
            return dict(setting)
    except (ImportError, OSError, ValueError, TypeError, AttributeError, RuntimeError):
        pass
    return {'enabled': None, 'source': 'unknown', 'revision': None}


# LLM: 手动压缩可能真实调用一次摘要模型，客户端超时须覆盖供应商请求超时；其他轻量控制仍用有界服务命令超时。
# 函数用途: 为普通控制和手动压缩选择不同的 HTTP 等待上限。
def _gateway_control_timeout(
    execution: ChatControlExecution,
    command: ConversationControlCommand,
) -> float:
    if command.kind != "compact":
        return GATEWAY_SERVICE_COMMAND_TIMEOUT_SECONDS
    config = getattr(execution.agent, "config", None)
    provider_timeout = max(
        0.0,
        float(getattr(config, "request_timeout", 0) or 0),
    )
    return max(GATEWAY_SERVICE_COMMAND_TIMEOUT_SECONDS, provider_timeout + 30.0)


# LLM: 本地CLI控制执行依赖；保留当前线程和原命令语义，不从展示值推运行状态，联测控制运输。
# 函数用途: 解析控制命令中的时长词元，不改变业务任务正文。
def _duration_token(seconds: int) -> str:
    if seconds % 86400 == 0:
        return f"{seconds // 86400}d"
    if seconds % 3600 == 0:
        return f"{seconds // 3600}h"
    return f"{max(1, seconds // 60)}m"


__all__ = [
    "ChatControlExecution",
    "ChatControlState",
    "execute_chat_control",
    "im_only_control_result",
]


# LLM: 传输只接原状态投影的整数，复用同一字段名单；未知旧客户端或恶意文本不制造耗时。
# 函数用途: 校验 Gateway 状态中的匿名模型时间，供 TUI 使用。
def _status_model_timing(value: object) -> dict[str, int]:
    from ...agent.gateway_parts.status_projection import public_model_timing

    if not isinstance(value, dict):
        return {}
    return public_model_timing({'request_' + key: item for key, item in value.items() if isinstance(key, str)})


# LLM: 客户端只验证 Gateway 的公开数值快照，不根据显示正文重新计算上下文或角色。
# 函数用途: 跨进程保留 /status 的上下文数字，坏数据仍按未知显示。
def _status_context_usage(value: object) -> dict[str, object]:
    from ...agent.conversation.context_usage import public_context_usage

    return public_context_usage(value)
