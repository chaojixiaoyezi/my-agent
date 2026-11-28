# LLM: auto/queue仅选原活跃路由；认证/C准备/摘要保持；冷通知任一规范库解析损坏即失败，不能用旧库回放掩盖错误。
# LLM: /ask与/control合法控制共用唯一领域分派，模型元数据/管理/普通远端各守原HTTP来源；正文各取原词法权威，Count0及G1拒绝保持。
# LLM: HTTP handlers preserve authenticated owner/thread boundaries and raw HTTPMessage header copies before identity checks;
# process stream identity affects only display cursors, never model requests or authorization.
# 公开progress只接原已确认模型过程；退休raw draft不能因再次batch净化而恢复公开资格，原chunk/native不改。
# 原C等待只投影同prepared来源，隔离202须原T耐久确认；main认证/HostActor/media/摘要与F4活封印不变，B2服务缺失严格503。
# 控制 workspace 沿持久输入保存，共用宿主权限门；HTTP 投影不自行判定目录权限。
# 首次受理在完整prepared摘要之前冻结owner/IM快照；已有回执重放不热读绑定，C只沿原lease和constructor配置来源。
# 冷C历史仅复用认证owner的原只读Store与同一分页叶子；读取前后核原HTTP来源，不扩其他client或补业务Agent。
# 模块用途: 接收Gateway HTTP输入；原控制来源不变，通知快照独立报告绑定可信度与机器原因，不按文案裁决安全。
from __future__ import annotations

from ..contracts.model_call_ledger import model_call_inflight_snapshot

"""Endpoint handlers used by the gateway HTTP server.

`POST /ask` is the canonical ingress for both ordinary channel messages and
typed slash commands. System commands must resolve before active-turn steering
or queue writes so their syntax never reaches transcript or model execution.
"""

import hashlib
import json
import sqlite3
import threading
import time
from collections.abc import Callable, Mapping
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass, replace
from enum import Enum
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from ..auth.middleware import (
    LOCAL_CREDENTIAL_REQUIRED,
    _handler_peer_ip,
    require_admin_handler,
    require_trusted_source,
)
from ..backends.bounded_call import BoundedCallExitUnconfirmedError
from ..backends.http import unaccounted_probe_attempt_count
from ..common.build_identity import get_build_identity
from ..common.capacity_profile import capacity_profile_status
from ..common.fast_dataclass import fast_replace
from ..common.log_redaction import redact_sensitive_value
from ..common.memory_headroom import memory_admission_status
from ..common.request_execution_ports import (
    RequestExecutionContextUnavailable,
    RequestExecutionOutcomeUncertainError,
)
from ..common.runtime_manifest import runtime_manifest_status
from ..common.tool_write_context import ToolWriteContextUnavailable
from ..conversation.agent_activity import (
    PROJECTION_REASON_PREFIX,
    PROJECTION_TRANSIENT_WARNING,
    ConversationAgentActivity,
    conversation_agent_activity,
)
from ..conversation.agent_control import (
    AgentControlError,
    enqueue_agent_stop,
    list_authorized_task_panel,
    read_agent_view,
    resolve_agent_permission,
    send_agent_guidance,
)
from ..conversation.background_transcript import read_background_transcript_events
from ..conversation.channels import (
    PROACTIVE_PUSH_CHANNELS,
    host_paths_visible_to_viewer,
    project_host_paths_for_channel,
    project_user_reply,
    redact_host_absolute_paths,
)
from ..conversation.control_commands import (
    ConversationControlCommand,
    ConversationControlResult,
    parse_conversation_control,
    parse_conversation_task_command,
)
from ..conversation.message_stream import NoticeDisplayCapabilities
from ..conversation.store_usage import unknown_purpose_key_counts
from ..plugin_host.errors import HostAPIError
from ..runtime_errors import DataCorruptionError, runtime_error_report
from .channel_health import adapter_process_facts
from .client_service import execute_gateway_client_memory, read_gateway_client_history
from .control_operation_service import (
    GatewayControlOperationConflict,
    GatewayControlOperationIdentityRequired,
    execute_gateway_control_operation,
    gateway_control_operation_status_payload,
    read_gateway_control_operation,
    reconcile_gateway_control_operation,
)
from .control_service import (
    GatewayControlScope,
    active_turn_guidance_dedupe_key,
    request_gateway_memory_curator_lifecycle,
    resolve_gateway_scope_agent,
    resolve_gateway_scope_owner,
    resolve_loaded_gateway_scope_agent,
    steer_active_conversation_if_running,
)
from .daemon_control import (
    get_running_pid,
    stop_request_targets_process,
    write_targeted_gateway_stop_request,
)
from .event_points import prompt_queued
from .execution_target import execution_target_payload
from .http_input_receipt import gateway_http_input_status_payload
from .http_lanes import lane_queue_ms
from .inbox_fairness import GatewayInboxRefused, reserve_gateway_inbox
from .input_delivery_service import (
    bind_gateway_input_active_locked,
    gateway_input_guidance_binding,
    gateway_input_transition,
    load_or_prepare_gateway_input_locked,
    queue_gateway_input_locked,
    read_gateway_input_receipt,
    reconcile_gateway_input_request,
)
from .input_identity import http_input_identity
from .io import (
    GatewayHTTPEffectReference,
    GatewayLockDeadlineExpired,
    bind_gateway_http_effect_reference,
    gateway_http_effect_reference,
    gateway_request_counts,
    gateway_request_effect_started,
    read_json_snapshot,
    write_json_file_atomic,
)
from .loop_health import evaluate_background_main_stall, evaluate_dispatcher_stall, loop_health
from .multiprocess_global_write import GlobalWriteError
from .owner_retention import GatewayArchiveCoveragePending
from .paths import GatewayPaths
from .progress_reader import read_progress_lines
from .read_views import ReadView, directory_stamp, register_gateway_read_view
from .request_client import GatewayAskExecutionOptions
from .response_renderer import read_gateway_terminal_envelope_report
from .workspace_scope import GatewayWorkspaceScopeError


# LLM: 结果读取只携认证所得用户与原权限对象，冻结容器不创建授权；修改同步结果ACL测试。
# 类用途: 保存一次结果请求的精确身份和权限，避免多个读取出口各自猜测范围。
@dataclass(frozen=True)
class _ResultAccessContext:

    request_id: str
    user_id: str
    permission: Any


# LLM: 保留原认证/解析请求上下文，字段不是新的owner或执行授权；调用方仍走原准入门。
# 类用途: 在HTTP提交链路中传递原请求正文、身份和路径信息。
@dataclass(frozen=True)
class _AskRequestContext:

    body: dict
    goal: str
    request_id: str
    user_id: str
    channel: str
    preserve_host_paths: bool = False


# LLM: 只限制已由启动门核过的C缺业务Agent状态，不签角色/owner或加载Agent；调用方须先原认证拒门，Count0 None保持原契约。
# 函数用途: 让尚未接通的C业务入口明确返回等待，避免冒充未初始化崩溃或自动创建业务资源。
def _coordinator_business_wait(server) -> dict[str, Any]:
    if getattr(server, "control_plane", None) is not None and getattr(server, "agent", None) is None:
        return {"error_code": "COORDINATOR_BUSINESS_NOT_READY", "status": "waiting", "terminal": False}
    return {}


# LLM: 原HTTPMessage的重复字段必须交同一middleware裁决，不能先dict折叠而把冲突变成本机管理员；无mw只属合法单机。
# 函数用途: 为正式读写handler投影当前准确身份和权限，不改变原角色/owner门。
def _request_identity(handler) -> tuple[str, Any]:
    mw = getattr(handler, "_auth_middleware", None)
    if mw is None:
        return "admin", None
    peer_ip = _handler_peer_ip(handler)
    user_id, _ = mw.extract_identity(handler.headers, peer_ip)
    return user_id, mw.get_permission(handler.headers, peer_ip)


# LLM: /result、/input-status、/progress 三个读端点不挂 require_trusted_source，它们先把身份降为匿名，
#   再由各自的 _can_read_* 判 403，或在记录不存在时先判 404。降级后这两种拒绝对客户端长得和
#   "真的越权"或"这条记录不存在"一模一样。本函数只补一个机器可读的区分码：当中间件报告这是
#   "强制档 + 回环 + 没带凭据"时，把 LOCAL_CREDENTIAL_REQUIRED 加进响应体；判定只读结构化事实
#   （mw.needs_local_credential），不解析路径、正文或文案，也不改变任何状态码。
#   这三个端点自己判的每一处拒绝都必须经本函数返回，别再手写裸 403：handle_progress 的读权限拒绝与
#   记录缺失（403/404）、handle_input_status 的读权限拒绝、_send_archived_terminal_result 的归档读不出与读权限拒绝、
#   _send_pending_state 的损坏与非本人两个分支——否则同一条降级路径上会出现"有的 403 带码、有的
#   不带"，客户端又只能靠状态码猜。原头必须保留冲突副本，歧义不是缺凭据。管理员侧（500/200）不受影响：本函数只在"强制档 + 回环 +
#   没带凭据"这一格为真，而那一格普通用户恒走 403。
# 函数用途: 给降级拒绝或记录缺失的响应体按需补上本机凭据缺失码。
def _denial_body(handler, body: dict[str, Any]) -> dict[str, Any]:
    mw = getattr(handler, "_auth_middleware", None)
    checker = getattr(mw, "needs_local_credential", None)
    if not callable(checker):
        return body
    headers = getattr(handler, "headers", {}) or {}
    if checker(_handler_peer_ip(handler), headers):
        return {**body, "error_code": LOCAL_CREDENTIAL_REQUIRED}
    return body


# LLM: 通道和用户来自原未经折叠的HTTPMessage与middleware，不把body或缺/冲突头当新身份源。
# 函数用途: 给持久回执读取校验当前用户和渠道，保留重复字段的拒绝事实。
def _request_channel(handler) -> tuple[str, str]:
    mw = getattr(handler, "_auth_middleware", None)
    if mw is None:
        return "admin", "chat"
    return mw.extract_identity(handler.headers, _handler_peer_ip(handler))


# LLM: 只消费既有permission与payload归属，不从正文猜权限；跨用户放行仍限原管理员能力。
# 函数用途: 在HTTP返回前核对结果是否属于当前用户或其已有全用户读取范围。
def _can_read_payload(payload: dict, user_id: str, permission: Any) -> bool:
    if permission is None or permission.can_access_all_users:
        return True
    payload_user = payload.get("user_id", payload.get("metadata", {}).get("user_id", ""))
    return payload_user == user_id


# LLM: Control receipts are issued to an authenticated channel+user pair. Raw user ids can collide
# across providers, so ordinary callers must match both facts; only explicit all-user permission
# may cross this boundary.
# 函数用途: 校验当前 HTTP 身份是否可以读取指定控制操作回执。
def _can_read_control_operation(handler, receipt) -> bool:
    user_id, channel = _request_channel(handler)
    _permission_user_id, permission = _request_identity(handler)
    if permission is None or bool(getattr(permission, "can_access_all_users", False)):
        return True
    headers = getattr(handler, "headers", {})
    conversation_id = str(headers.get("X-Conversation-Id") or "").strip()
    chat_type = str(headers.get("X-Channel-Chat-Type") or "").strip().lower()
    chat_id = str(headers.get("X-Channel-Chat-Id") or "").strip()
    return (
        receipt.user_id == user_id
        and receipt.channel == channel
        and receipt.conversation_id == conversation_id
        and receipt.channel_chat_type == chat_type
        and receipt.channel_chat_id == chat_id
    )


# LLM: 用量账的两项进程内诊断计数只在 Gateway 进程内存里，所以和 loop_health 一样挂 GET /status，不进按 owner 范围的
#   audit_records：两项都是进程级、跨 owner 的计数，放进 owner 审计会把别的用户的探测次数泄露给当前用户。
#   只读、不清零、不写盘；计数定义在 backends/http.py 与 conversation/store_usage.py，这里只投影，字段名与那两处的测试同步。
# 函数用途: 组装 /status 的 usage_accounting 段：没绑记账范围的探测次数、持久用量账里读到的未知用途键。
def _usage_accounting_diagnostics() -> dict[str, Any]:
    return {
        "unaccounted_probe_attempt_count": unaccounted_probe_attempt_count(),
        "unknown_purpose_keys": unknown_purpose_key_counts(),
    }


_STATUS_COUNTS_REFRESH_SECONDS = 2.0
_STATUS_COUNT_VIEWS_LOCK = threading.Lock()


def _status_counts_view(server) -> ReadView:
    existing = getattr(server, "status_request_counts_view", None)
    if existing is not None:
        return existing
    with _STATUS_COUNT_VIEWS_LOCK:
        view = getattr(server, "status_request_counts_view", None)
        if view is None:
            view = server.status_request_counts_view = register_gateway_read_view(server.paths, ReadView(
                "status_request_counts", refresh_interval_seconds=_STATUS_COUNTS_REFRESH_SECONDS,
                export_dir=server.paths.root / "read_views"))
        return view


# LLM: status 公开，只投影宿主白名单字段：本进程模型调用账本的在途数字、G4/G5 隔离事实、凭据状态码、无凭据回环计数的模板/count/last_at；
#   不投影 owner、请求身份或正文；模型仅公开配置可用布尔值，默认模型名称只给可信来源。
#   派发卡死使用与心跳相同的纯投影及本次pending计数，不领取诊断episode、不触发采集或写盘。
# 函数用途: 汇总公开 Gateway 状态、在途模型调用数、本机凭据状态和本次启动以来的无凭据回环计数，不含请求编号或身份。
# L07 开工前锁忙 503 建议客户端等待的秒数（Retry-After）。
GATEWAY_LOCK_BUSY_RETRY_AFTER_SECONDS = 1


def send_gateway_lock_busy(handler, error: GatewayLockDeadlineExpired | None = None) -> None:
    started = gateway_request_effect_started() or (error is not None and error.effect_outcome != "not_started")
    outcome = "unknown" if started else "not_started"
    details = {}
    reference = gateway_http_effect_reference() if started else None
    if reference is not None:
        identifier_key, status_route = {
            "control": ("operation_id", "/control-status/"),
            "input": ("request_id", "/input-status/"),
            "request": ("request_id", "/result/"),
        }[reference.kind]
        details.update({identifier_key: reference.identifier, "status_path": status_route + reference.identifier})
        if reference.reconciliation_owner:
            details["reconciliation_owner"] = reference.reconciliation_owner
    if started:
        message = ("Gateway 写入结果待确认，请通过 status_path 查询原回执。"
                   if reference is not None else "Gateway 已进入写入，结果待确认。请核对原操作状态后再处理。")
    else:
        message = "Gateway 记录正忙，本次未执行，请稍后用同一请求重试。"
    body = json.dumps({"ok": False, "error_code": GatewayLockDeadlineExpired.error_code,
                       "effect_outcome": outcome, "retryable": not started, "message": message, **details},
                      ensure_ascii=False).encode("utf-8")
    handler.close_connection = True
    handler.send_response(503)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    if not started:
        handler.send_header("Retry-After", str(GATEWAY_LOCK_BUSY_RETRY_AFTER_SECONDS))
    handler.send_header("Connection", "close")
    handler.end_headers()
    if getattr(handler, "command", None) != "HEAD":
        handler.wfile.write(body)


def _send_inbox_refused(handler, error: GatewayInboxRefused) -> None:
    if error.error_code == "GATEWAY_INBOX_ADMISSION_BUSY":
        message = "Gateway 入队账本正忙，本次未受理。"
        next_action = "等待 Retry-After 后用同一请求 ID 重试。"
    elif error.error_code == "GATEWAY_INBOX_ADMISSION_UNAVAILABLE":
        message = "Gateway 入队账本无法核验，本次未受理。"
        next_action = "如再次失败，请检查 Gateway 运行日志中的账本错误后再试。"
    elif error.retryable:
        message = "Gateway 待处理队列已达到本次适用的容量，本次未受理。"
        next_action = "等待 Retry-After 后用同一请求 ID 重试。"
    else:
        message = "请求超过入队字节上限，本次未受理。"
        next_action = "缩小请求后以新请求 ID 发送。"
    payload = {"ok": False, "error_code": error.error_code, "effect": error.effect_outcome,
               "effect_outcome": error.effect_outcome, "retryable": error.retryable,
               "message": message, "next_action": next_action, "bound": error.bound, "limit": error.limit,
               "occupied": error.occupied, "requested": error.requested}
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    handler.close_connection = True
    handler.send_response(503 if error.retryable else 413)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    if error.retryable:
        handler.send_header("Retry-After", str(error.retry_after))
    handler.send_header("Connection", "close")
    handler.end_headers()
    handler.wfile.write(body)


def handle_status(handler, server) -> None:
    if server is None:
        handler._send_json(500, {"error": "server not initialized"})
        return
    state, state_load_error = _read_state_report(server.paths.state)
    paths = server.paths
    view, scope = _status_counts_view(server), str(paths.root)

    def build_counts():
        before = counts_stamp()
        if None in before:
            return {}, "unavailable"
        counts = gateway_request_counts(paths, include_archives=False)
        return counts, "complete" if counts_stamp() == before else "partial"

    def counts_stamp():
        return directory_stamp(paths.inbox, paths.processing)

    counts_snapshot, counts_view = view.read(scope, build_counts, stamp=counts_stamp)
    counts = counts_snapshot.data if counts_snapshot is not None else {}
    phase = state.get("status", "unknown")
    if phase == "running":
        # /stop 应答前已原子发表同启动代的停止请求，状态读直接验证该持久事实。
        marker = read_json_snapshot(paths.stop_request, context="gateway.status.stop")
        process = state.get("process_identity") or {"pid": state.get("pid")}
        if isinstance(marker.payload.get("target_process"), dict) and stop_request_targets_process(
                marker.payload, process, process_started_at=state.get("started_at") or 0.0):
            phase = "stopping"
    response = {
        "status": phase,
        "pid": state.get("pid"),
        "uptime": time.time() - state.get("started_at", time.time()),
        "requests": counts,
        "read_views": {"requests": counts_view},
        "runtime_prefix": str(state.get("runtime_prefix") or ""),
        "build_identity": get_build_identity(),
        # S0-1：解释器构建、实际 GIL 与 SQLite 版本/源码标识；SQLite 处在 WAL-reset 缺陷范围内时 warnings 非空。
        "runtime_manifest": runtime_manifest_status(),
        # S0-3：宿主容量画像（C/M/F 及来源）、NOFILE 的 requested/effective/reason 与 §2.2 派生值；非 Gateway 进程为 null。
        "capacity_profile": capacity_profile_status(),
        # S5-9：新工作内存准入闸（requested / effective / reason、可用余量与水位）；非 Gateway 进程为 unarmed。
        "memory_gate": memory_admission_status(),
    }
    in_flight_count, oldest_in_flight_age = model_call_inflight_snapshot()
    response["in_flight_model_call_count"] = in_flight_count
    response["oldest_in_flight_model_call_age_seconds"] = round(oldest_in_flight_age, 3)
    # 派发线程存活与最近一次 tick 直接读进程内账本（不经磁盘）：有 pending 却没人派发时一眼能看出派发已死或卡住。
    health_snapshot = loop_health.snapshot()
    response.update(evaluate_dispatcher_stall(health_snapshot, pending_count=counts.get("pending", 0)))
    # 后台主循环进展年龄与卡死投影（60-TUI 实测后台主循环冻结 41 分钟而 /status 看不出）。
    response.update(evaluate_background_main_stall(health_snapshot))
    # 用量账两项进程内诊断计数同样直接读内存：没绑记账范围的探测次数、用量账里读到的未知用途键。
    response["usage_accounting"] = _usage_accounting_diagnostics()
    # G4/G5：模型命令沙箱对本机 Gateway 端口的隔离事实（applied / unavailable:<原因> / not_applicable），与沙箱对象同一来源。
    from ..attempt.sandbox import gateway_bound_ports, gateway_isolation_status

    response["gateway_isolation"] = gateway_isolation_status(gateway_bound_ports())
    # Layer 3：owner 出站代理状态（not_started / running / closed、计数与最近一次 egress=unavailable:<原因>）；
    #   不含令牌、socket 路径或 owner 列表。
    from ..attempt.egress_broker import egress_status

    response["egress"] = egress_status()
    middleware = getattr(server, "auth_middleware", None)
    from .status_model_summary import status_model_summary

    # 状态页保持公开；这里只检查可信度，不调用会主动发送 403 的认证入口。
    trusted = middleware is None or middleware.check_trusted(
        getattr(handler, "headers", None) or {}, _handler_peer_ip(handler),
    )
    response.update(status_model_summary(server, trusted=trusted))
    response["uncredentialed_loopback_by_endpoint"] = middleware.uncredentialed_loopback_snapshot() if middleware else {}
    # G2a 凭据状态：只给 ok / unavailable:<原因码>，不给路径、内容或异常文字。
    response["local_credential"] = getattr(server, "local_credential_status", "unavailable:not_prepared")
    # 适配器是否真活着按 adapter.pid 的进程存活判定，状态文件只作补充；事实读取失败不影响 /status 本身。
    try:
        response.update(adapter_process_facts(server.paths))
    except Exception as exc:  # noqa: BLE001 - 状态页不能因为适配器事实读取失败而 500
        response["adapter_facts_error"] = runtime_error_report(exc, context="gateway.status.adapter_facts")
    # S0-5：常开的轻量健康观测；读取失败只记错误码，状态页本身不能因此 500。
    try:
        from .status_health import status_health

        response["health"] = status_health(server)
    except Exception as exc:  # noqa: BLE001 - 健康观测失败不影响状态页
        response["health_error"] = runtime_error_report(exc, context="gateway.status.health")
    if state_load_error:
        response["state_load_error"] = state_load_error
    if isinstance(state.get("server_error"), dict):
        response["server_error"] = state["server_error"]
    # 安全重启排空阶段（turn_wait/tool_drain/cancelled）只做展示投影，状态源在 restart_service。
    if isinstance(state.get("restart_drain"), dict):
        response["restart_drain"] = state["restart_drain"]
    handler._send_json(200, response)


# LLM: 兼容原仅需字典的只读入口；诊断完整性由_read_state_report保存，不恢复或重写状态。
# 函数用途: 为旧状态消费者读取Gateway状态对象。
def _read_state(state_path) -> dict:
    state, _ = _read_state_report(state_path)
    return state


# LLM: 文件缺失与坏JSON分开报告；只读状态，不创建目录或把解析失败改成健康状态。
# 函数用途: 读取Gateway状态及结构化错误，供HTTP展示实际可用性。
def _read_state_report(state_path) -> tuple[dict, dict[str, Any] | None]:
    try:
        payload = json.loads(state_path.read_bytes())
    except FileNotFoundError:
        return {}, None
    except (json.JSONDecodeError, OSError, UnicodeDecodeError) as exc:
        return {}, _state_load_error(state_path, exc)
    if isinstance(payload, dict):
        return payload, None
    return {}, _state_load_error(
        state_path,
        ValueError(f"gateway state JSON root is {type(payload).__name__}, expected object"),
    )


# LLM: 复用runtime_error_report保留原类型和上下文，不解析异常文案裁决安全或修改状态。
# 函数用途: 为状态读取失败附上可复核路径诊断。
def _state_load_error(state_path, exc: BaseException) -> dict[str, Any]:
    report = runtime_error_report(exc, context="gateway.http_state.read")
    report["path"] = str(state_path)
    return report


# LLM: 原canonical终态优先及原owner ACL保持；pending等待只沿同次server传入，不往原权限DTO塞新身份或修队列。
# 函数用途: 返回当前用户可见的原请求结果，仍在队列时附只读C隔离等待。
def handle_result(handler, server, *, terminal_only: bool = False) -> None:
    request_id = handler.path[len("/result/"):]
    if server is None:
        handler._send_json(500, {"error": "server not initialized"})
        return
    if not request_id or request_id != request_id.replace("/", "").replace("\\", ""):
        handler._send_json(400, {"error": "invalid request id"})
        return
    if terminal_only:
        # SSE 本拍未发现终态且仍有活动记录时，仅继续等待。实际交付依然经过下方原归属门。
        basename = f"{request_id}.json"
        paths = server.paths
        if not (paths.terminal / basename).exists() and (
            (paths.processing / basename).exists() or (paths.inbox / basename).exists()
        ):
            return
    user_id, permission = _request_identity(handler)
    access = _ResultAccessContext(request_id, user_id, permission)
    if _send_archived_terminal_result(
        handler,
        server,
        access,
    ):
        return
    if _send_pending_state(handler, server.paths.processing, "processing", access, server=server):
        return
    if _send_pending_state(handler, server.paths.inbox, "queued", access, server=server):
        return
    # 终态可能在两次热队列检查之间提交，再读一次 canonical；独立 response
    # 或 done/failed 投影永远不能把请求提升为完成。热队列都没有时才查封存索引（原件已封存删除的老请求）。
    if _send_archived_terminal_result(
        handler,
        server,
        access,
        include_sealed=True,
    ):
        return
    handler._send_json(404, _denial_body(handler, {"error": "not found", "request_id": request_id}))


# LLM: Input delivery status is authorized from the stored authenticated prepared request, not
# caller-supplied owner fields. It exposes the stable ingress state without creating a model job.
# 函数用途: 返回一条普通消息是在活动回合等待、已消费、已排队还是终态未知。
# LLM: 先按原receipt的认证owner ACL，再只读原C等待；GET不补接收、不执行任务或确认权限。
# 函数用途: 查询原输入回执及当前隔离原因，consumed不再附等待。
def handle_input_status(handler, server) -> None:
    request_id = handler.path[len("/input-status/") :]
    if server is None:
        handler._send_json(500, {"error": "server not initialized"})
        return
    if not request_id or request_id != request_id.replace("/", "").replace("\\", ""):
        handler._send_json(400, {"error": "invalid request id"})
        return
    try:
        receipt = read_gateway_input_receipt(server.paths, request_id, snapshot_only=True)
    except (OSError, sqlite3.Error, DataCorruptionError) as exc:
        handler._send_json(503, {
            "error": "输入回执暂时无法核验。",
            "error_code": "INPUT_STATUS_UNAVAILABLE",
            "reason": getattr(exc, "reason_code", None) or type(exc).__name__,
            "request_id": request_id,
            "effect_outcome": "not_started",
            "next_action": "通过原 request_id 重读输入状态。",
        })
        return
    if receipt is None:
        handler._send_json(404, _denial_body(handler, {"error": "not found", "request_id": request_id}))
        return
    user_id, permission = _request_identity(handler)
    if not _can_read_payload(receipt.prepared_request, user_id, permission):
        handler._send_json(403, _denial_body(handler, {"error": "forbidden", "request_id": request_id}))
        return
    from .control_plane import server_wait_projection

    wait = server_wait_projection(server, receipt.prepared_request) if receipt.state != "consumed" else {}
    handler._send_json(202 if wait else 200, {**gateway_http_input_status_payload(receipt), **wait})


# 规范归档已包含完整答复，显示端直接读取，响应投影由独立维修循环维护。
def _send_archived_terminal_result(
    handler,
    server,
    access: _ResultAccessContext,
    *,
    include_sealed: bool = False,
) -> bool:
    paths = server.paths
    archive_path = paths.terminal / f"{access.request_id}.json"
    # 原件优先；原件缺失时只有历史读口（include_sealed）才查封存索引，在途轮询不打开索引。
    loose = archive_path.exists()
    if not loose and not include_sealed:
        return False
    terminal_report = read_gateway_terminal_envelope_report(
        archive_path,
        request_id=access.request_id,
        context="gateway.http_terminal_archive.read",
        include_sealed=include_sealed,
    )
    payload = terminal_report.payload
    if terminal_report.lock_busy and _all_user_access(access):
        pending = (terminal_report.load_error or {}).get("error_type") == GatewayArchiveCoveragePending.__name__
        handler._send_json(503, {
            "request_id": access.request_id,
            "ok": False,
            "status": "initializing" if pending else "waiting",
            "error_code": "GATEWAY_ARCHIVE_INDEX_PENDING" if pending else "GATEWAY_LOCK_BUSY",
            "effect_outcome": "not_started",
            "next_action": "稍后重新查询原请求的结果。请勿重发任务。",
        })
        return True
    if not loose and terminal_report.load_error is None and not payload:
        return False
    if terminal_report.load_error is not None:
        # 归档读不出时同样在"降匿名读路径"上：普通用户拿 403、管理员拿 500 + 诊断。403 那一侧
        # 必须与同一端点其它拒绝同口径带码，否则客户端在"归档坏掉"时又只能靠状态码猜；
        # _denial_body 只在"强制档 + 回环 + 没带凭据"为真，而那一格普通用户恒走 403，管理员侧不受影响。
        status = 500 if _all_user_access(access) else 403
        body = {"error": "terminal result unavailable", "request_id": access.request_id}
        if _all_user_access(access):
            body.update(error_code="GATEWAY_TERMINAL_RECORD_UNAVAILABLE", effect_outcome="none",
                        next_action="核对原终态归档和 result_load_error 后重试读取；不要重发原任务。",
                        result_load_error=terminal_report.load_error)
        handler._send_json(status, _denial_body(handler, body))
        return True
    if not _can_read_payload(payload, access.user_id, access.permission):
        handler._send_json(403, _denial_body(handler, {"error": "forbidden", "request_id": access.request_id}))
        return True
    if terminal_report.durability_pending:
        handler._send_json(202, {"request_id": access.request_id, "status": "waiting",
                                 "status_phase": "closing",
                                 "status_message": "原终态已写入，正在确认持久提交。请查询原请求，无需重发。"})
        return True
    terminal_response = payload.get("terminal_response")
    if not isinstance(terminal_response, dict) or not terminal_response:
        handler._send_json(
            500,
            {"error": "terminal response is missing", "request_id": access.request_id},
        )
        return True
    handler._send_json(200, _archived_result_body(server, access, terminal_response))
    return True


# LLM: 读权限决定完整结果还是公开投影；管理员完整结果附续跑指向（结构化投影，不复制正文），公开投影不带这个键，
#   IM/TUI 展示不变。agent 取自 Gateway server（本机主账号的会话档案）：管理员看其他 owner 的请求时读不到对方档案，
#   按无续跑处理（已知局限，见 DESIGN_LEDGER contref 节）。
# 函数用途: 生成归档终态结果的返回体。
def _archived_result_body(server, access: _ResultAccessContext, terminal_response: dict) -> dict:
    if not _all_user_access(access):
        return _public_result(terminal_response)
    result = dict(terminal_response)
    projection = _continuation_result_projection(getattr(server, "agent", None), access.request_id)
    if projection:
        result["continuation"] = projection
    return result


# LLM: 管理员完整结果附「有续跑，最终回复见 …」的结构化指向；读取失败按无续跑处理，不影响原结果。
#   公开投影（IM/TUI 公开面）不带这个键，展示行为不变。
# 函数用途: 给管理员分支读一次续跑关联投影；无关联或读不到返回 None。
def _continuation_result_projection(agent: object | None, request_id: str) -> dict | None:
    if agent is None:
        return None
    from ..conversation.continuation_refs import read_continuation_projection

    try:
        return read_continuation_projection(agent, request_id)
    except Exception:
        return None


# LLM: progress 读取沿用 result 的请求 owner 鉴权；chunk 正文和 response 都不能自证身份。
#   记录不存在回 404、存在但无权限保持 403，与 /result、/input-status 同口径；两种拒绝都经
#   _denial_body 补"缺本机凭据"码，客户端不再需要从 403 里猜"记录不存在"。
# 函数用途: 按行游标返回当前 request 已启用的 typed 工具进度。
# LLM: 轮询者的当前权限只解析一次，展示标志不继承被读请求的管理员能力，也不改变读取ACL；
#   唯一例外是 IM 查看者就是该请求自己的通道和用户，且请求受理时冻结了 host_path_display=full（S12）。
# 函数用途: 按本次查看者投影有界进度事件。
def handle_progress(handler, server) -> None:
    parsed = urlsplit(handler.path)
    request_id = parsed.path[len("/progress/") :]
    if server is None:
        handler._send_json(500, {"error": "server not initialized"})
        return
    if not request_id or request_id != request_id.replace("/", "").replace("\\", ""):
        handler._send_json(400, {"error": "invalid request id"})
        return
    user_id, permission = _request_identity(handler)
    access = _ResultAccessContext(request_id, user_id, permission)
    access_state = _can_read_finished_request(server.paths, access)
    if access_state is _FinishedRequestAccess.NOT_FOUND:
        handler._send_json(404, _denial_body(handler, {"error": "not found", "request_id": request_id}))
        return
    if access_state is not _FinishedRequestAccess.ALLOWED:
        handler._send_json(403, _denial_body(handler, {"error": "forbidden", "request_id": request_id}))
        return
    query = parse_qs(parsed.query, keep_blank_values=True)
    include = frozenset(value.strip() for item in query.get("include", []) for value in item.split(",") if value.strip())
    if include - {"assistant_text_delta", "assistant_text_reset", "assistant_text_done", "workflow_step_progress"}:
        handler._send_json(400, {"error": "unknown progress include", "error_code": "INVALID_PROGRESS_INCLUDE"})
        return
    raw_since = query.get("since", ["0"])[0]
    try:
        since = max(0, int(raw_since))
    except (TypeError, ValueError):
        handler._send_json(400, {"error": "since must be a non-negative integer"})
        return
    channel = _request_channel(handler)[1]
    preserve_host_paths = host_paths_visible_to_viewer(
        channel, can_access_all_users=permission is None or permission.can_access_all_users,
        chat_type=(getattr(handler, "headers", {}) or {}).get("X-Channel-Chat-Type", "")
    ) or _progress_viewer_keeps_frozen_host_paths(server.paths, request_id, user_id, channel)
    from .progress_reader import ProgressArchiveUnavailable, read_request_progress_lines

    try:
        lines, next_cursor = read_request_progress_lines(server.paths, request_id, since)
    except ProgressArchiveUnavailable:
        handler._send_json(503, {"request_id": request_id, "error_code": "GATEWAY_PROGRESS_SOURCE_UNAVAILABLE",
                                 "events": [], "next": since})
        return
    events, next_cursor = _project_public_progress_rows(
        lines, channel=channel, include=include, preserve_host_paths=preserve_host_paths, next_cursor=next_cursor,
    )
    handler._send_json(
        200,
        {"request_id": request_id, "events": events, "next": next_cursor},
    )


# LLM: S12 只读被读请求受理时冻结的 host_path_display；仅对 IM 主动通道（查看者规则在这里恒为 basename）且查看者
#   就是该请求自己的通道和用户（IM 适配层替原私聊轮询）时沿用 full。本机/HTTP 查看者仍只按当前查看者裁决，
#   不继承历史请求资格。记录缺失、读不出或身份不同一律按否；读取 ACL 不变。
# 函数用途: 判断一次进度读取是否沿用请求冻结的完整路径展示。
def _progress_viewer_keeps_frozen_host_paths(paths, request_id: str, user_id: str, channel: str) -> bool:
    from .request_history import gateway_request_preserves_host_paths

    if str(channel or "").strip().lower() not in PROACTIVE_PUSH_CHANNELS:
        return False
    for folder in (paths.processing, paths.inbox, paths.terminal, paths.done, paths.failed):
        request_path = folder / f"{request_id}.json"
        report = read_json_snapshot(request_path, context="gateway.http_progress_display.read")
        if report.load_error is not None:
            return False
        payload = report.payload
        if not payload:
            continue
        metadata = payload.get("metadata") if isinstance(payload.get("metadata"), dict) else {}
        return (gateway_request_preserves_host_paths(payload)
                and str(metadata.get("channel") or "").strip().lower() == str(channel or "").strip().lower()
                and str(payload.get("user_id") or "").strip() == str(user_id or "").strip())
    return False


# LLM: /progress 只公开白名单事件：模型过程说明、请求尚未返回的数值等待、按档位的工具进度和工具审批（只含工具名与已脱敏摘要，
#   不含 binding、选项或参数原文）。审批事件只是提示，授权仍只能经 /approve、/deny 控制写入精确决定文件。
#   旧model_draft未提交正文不再公开；读取复用有界增量位置索引，半行不消费，超限只投影行号和字节数，等待/时间仍保留。
# 函数用途: 按行游标公开过程和真实等待；只在显式订阅时发送 stream 档位的安全正文候选，不发送思考。
def _read_public_progress_events(
    path, since: int, *, channel: str = "", include: frozenset[str] = frozenset(), preserve_host_paths: bool = False
) -> tuple[list[dict[str, object]], int]:
    lines, next_cursor = read_progress_lines(path, since)
    return _project_public_progress_rows(lines, channel=channel, include=include,
                                         preserve_host_paths=preserve_host_paths, next_cursor=next_cursor)


# LLM: One pure projection for legacy polling and durable SSE; no transport changes the whitelist, redaction or ordering.
# 函数用途: 用同一白名单投影完整原始行，轮询与流式返回完全相同的安全事件。
def _project_public_progress_rows(lines, *, channel="", include=frozenset(), preserve_host_paths=False, next_cursor=0):
    events: list[dict[str, object]] = []
    for line in lines:
        try:
            row = json.loads(line)
        except (json.JSONDecodeError, TypeError):
            continue
        if not isinstance(row, dict):
            continue
        if not isinstance(row.get("kind"), str):
            continue
        if row.get("kind") == "process_settings":
            if row.get("verbose_level") in {"off", "on", "full", "stream"}:
                events.append({"kind": "process_settings", "verbose_level": row["verbose_level"]})
            continue
        if row.get("kind") in {"assistant_text_delta", "assistant_text_reset", "assistant_text_done", "workflow_step_progress"}:
            extension = _public_progress_extension(row, include=include, channel=channel, preserve_host_paths=preserve_host_paths)
            if extension is not None:
                events.append(extension)
            continue
        if row.get("kind") == "assistant_commentary":
            # Model commentary is safe at every verbose level only after the
            # same user-facing projection used by final channel delivery.
            # 本机私有通道保留宿主绝对路径（用户要能直接复制），外部通道仍收敛成 basename。
            text = project_host_paths_for_channel(
                project_user_reply(row.get("text", "")).content,
                channel,
                preserve_host_paths=preserve_host_paths,
            ).strip()
            if text:
                events.append({"kind": str(row["kind"]), "text": text,
                               **_public_committed_call(row, include=include),
                               **_progress_preview_limit(row),
                               **_progress_update_time(row),
                               **({"level": "stream"} if row.get("verbose_level") == "stream" else {})})
            continue
        if row.get("kind") == "progress_oversize":
            events.append({"kind": "progress_oversize", "line": row.get("line"), "bytes": row.get("bytes")})
            continue
        if row.get("kind") == "permission_requested":
            permission_event = _public_permission_request_event(row, channel, preserve_host_paths=preserve_host_paths)
            if permission_event is not None:
                events.append(permission_event)
            continue
        if row.get("kind") == "permission_resolved":
            # 与完整请求 DTO 使用同一私有通道判据；决议只关闭原等待框，不创建授权。
            if host_paths_visible_to_viewer(channel, can_access_all_users=False):
                from ..contracts.tool_approval import ToolApprovalDecision

                try:
                    events.append({"kind": "permission_resolved", **ToolApprovalDecision.from_mapping(row).to_dict()})
                except (TypeError, ValueError, OverflowError):
                    pass
            continue
        if row.get("kind") == "model_liveness":
            progress = row.get("progress")
            if isinstance(progress, dict) and progress.get("wait_state") == "model_response":
                events.append({"kind": "model_liveness", "level": "stream" if row.get("verbose_level") == "stream" else "minimal",
                               **{key: progress[key] for key in ("model_call_id", "phase", "wait_state", "elapsed_seconds") if key in progress},
                               **_progress_preview_limit(row), **_progress_update_time(row)})
            continue
        if row.get("kind") != "tool_progress":
            continue
        level = str(row.get("verbose_level") or "off")
        progress = row.get("progress")
        if row.get("heartbeat") is True and isinstance(progress, dict) and progress.get("wait_state") == "handler_result":
            events.append({"level": "stream" if level == "stream" else "minimal", "kind": "tool_liveness",
                           **{key: progress[key] for key in ("call_id", "round", "call_index", "tool", "phase", "status", "elapsed_seconds", "wait_state") if key in progress},
                           **_progress_preview_limit(row), **_progress_update_time(row)})
            continue
        if level not in {"on", "full", "stream"} or not isinstance(progress, dict):
            continue
        events.append({"level": level, **progress, **_progress_preview_limit(row), **_progress_update_time(row), "kind": "tool_progress"})
    return events, next_cursor


def _public_committed_call(row: dict, *, include: frozenset[str]) -> dict:
    """仅透传公开候选已有的调用编号，不公开其余执行来源字段。"""
    if not include.intersection({"assistant_text_delta", "assistant_text_reset", "assistant_text_done"}):
        return {}
    source = row.get("model_source")
    call = source.get("call_id") if isinstance(source, dict) else None
    if isinstance(call, str) and call.strip() and len(call) <= 240:
        return {"model_source": {"call_id": call}}
    return {}


# LLM: 扩展事件必须显式订阅；只投影合同键，正文增量仍由 writer 的跨块脱敏门负责。
# 函数用途: 让 Web 读取新事件，同时保持不带 include 的 IM 轮询完全不受影响。
def _public_progress_extension(row: dict, *, include: frozenset[str], channel: str, preserve_host_paths: bool = False) -> dict | None:
    kind = row.get("kind")
    if kind == "workflow_step_progress":
        from .stream_events import workflow_step_event

        step = workflow_step_event(row.get("workflow_step"))
        if kind not in include or not step:
            return None
        return {**step, "kind": kind}
    if kind not in include and "assistant_text_delta" not in include:
        return None
    if row.get("verbose_level", row.get("level")) != "stream":
        return None
    call_id = row.get("model_call_id")
    if not isinstance(call_id, str) or not call_id.strip():
        return None
    event = {"kind": kind, "model_call_id": call_id}
    if kind == "assistant_text_reset":
        if not isinstance(row.get("reason"), str) or row["reason"] not in {"retry", "cancel", "tool_call", "superseded"}:
            return None
        event["reason"] = row["reason"]
    else:
        if type(row.get("seq")) is not int or row["seq"] < 0:
            return None
        event["seq"] = row["seq"]
        if kind == "assistant_text_delta":
            if not isinstance(row.get("text"), str):
                return None
            event.update(text=project_host_paths_for_channel(redact_sensitive_value(row["text"]), channel,
                preserve_host_paths=preserve_host_paths), level="stream")
    return redact_sensitive_value(event)


# LLM: 字符上限只由宿主 stream event 投影，不能从模型正文提取；畸形字段不下发，原记录和候选正文不改变。
# 函数用途: 把实际配置的短窗口上限带到 IM 投递端，防止配置只在一端生效。
def _progress_preview_limit(row: dict[str, object]) -> dict[str, int]:
    value = row.get("preview_max_chars")
    return {"preview_max_chars": value} if type(value) is int and 1 <= value <= 8000 else {}


# LLM: 更新时间来自宿主 chunk 事件，不采纳模型文字；合法带时区 ISO 时间才能进入公开投影。
# 函数用途: 将实际执行侧更新时间交给短窗口，避免用适配器的轮询时间伪装执行端活动。
def _progress_update_time(row: dict[str, object]) -> dict[str, str]:
    from datetime import datetime

    value = row.get("updated_at")
    if not isinstance(value, str) or len(value) > 40:
        return {}
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return {}
    return {"updated_at": value} if parsed.tzinfo is not None else {}


# LLM: 原请求ACL先通过；仅原私有通道判据允许完整且重新校验的DTO，管理员/路径展示标志不能给外部IM完整审批。
# 函数用途: 生成原摘要，并为私有TUI保留可写回同一等待方的规范审批对象。
def _public_permission_request_event(row: dict, channel: str, *, preserve_host_paths: bool = False) -> dict[str, object] | None:
    permission = row.get("permission")
    if not isinstance(permission, dict):
        return None
    tool = str(permission.get("tool_name") or "").strip()
    if not tool:
        return None
    summary = project_host_paths_for_channel(
        project_user_reply(str(permission.get("description") or "")).content,
        channel,
        preserve_host_paths=preserve_host_paths,
    )
    summary = " ".join(summary.split())[:200] or tool
    event = {"kind": "permission_requested", "tool": tool, "summary": summary}
    if host_paths_visible_to_viewer(channel, can_access_all_users=False):
        from ..contracts.tool_approval import ToolApprovalRequest

        try:
            event["permission"] = ToolApprovalRequest.from_mapping(permission).to_dict()
        except (TypeError, ValueError, OverflowError):
            pass
    return event


# LLM: 原ACL/坏JSON拒门先于等待投影；原权限DTO不含server，须由handle_result运输同次server；无payload不猜owner，不修队列。
# 函数用途: 将仍在排队或处理的原请求状态与同源C等待返回已获准客户端。
def _send_pending_state(handler, folder, status: str, access: _ResultAccessContext, *, server=None) -> bool:
    request_path = folder / f"{access.request_id}.json"
    if not request_path.exists():
        return False
    observed = read_json_snapshot(request_path, context="gateway.http_pending.read")
    payload, request_load_error = observed.payload, observed.load_error
    if not payload and request_load_error is None and not request_path.exists():
        return False  # 处理期间队列原子移出，应继续检查规范终态。
    if not payload and not _all_user_access(access):
        # 请求记录损坏时无法证明 owner；普通用户必须 fail-closed，不能顺带拿到
        # load report 中的服务器路径。管理员仍保留完整诊断视图。
        handler._send_json(403, _denial_body(handler, {"error": "forbidden", "request_id": access.request_id}))
        return True
    if payload and not _can_read_payload(payload, access.user_id, access.permission):
        handler._send_json(403, _denial_body(handler, {"error": "forbidden", "request_id": access.request_id}))
        return True
    response = {"status": status, "request_id": access.request_id}
    if payload and request_load_error is None:
        from .control_plane import server_wait_projection

        response.update(server_wait_projection(server, payload))
        for key in ("status_phase", "status_message", "updated_at", "tool_rounds"):
            if key in payload:
                response[key] = payload[key]
        if "model_wait_closeout" in payload:
            from .request_continuation import read_model_wait_closeout

            model_wait = read_model_wait_closeout(payload)
            phase = model_wait["phase"] if model_wait else None
            if phase in {"stop", "timeout"}:
                response["model_wait_closeout"] = {
                    "phase": phase,
                    "error_code": "INTERRUPTED" if phase == "stop" else "PROVIDER_TIMEOUT",
                    "physical_pending": True,
                    **({"reason": model_wait["reason"]} if "reason" in model_wait else {}),
                }
    if request_load_error:
        response["request_load_error"] = request_load_error
    handler._send_json(202, response)
    return True


# LLM: 只读取原访问上下文的全用户能力，调用者不得用此投影创建权限或替代身份认证。
# 函数用途: 统一判断结果读取是否沿原管理员范围允许跨用户查看。
def _all_user_access(access: _ResultAccessContext) -> bool:
    return access.permission is None or access.permission.can_access_all_users


_PUBLIC_RESULT_FIELDS = (
    "id",
    "request_id",
    "kind",
    "ok",
    "status",
    "status_phase",
    "status_message",
    "updated_at",
    "created_at",
    "started_at",
    "ended_at",
    "duration_seconds",
    "response",
    "error_code",
    "user_error",
    "backend",
    "used_memories",
    "tool_rounds",
    "attempts",
    "current_context_token_estimate",
    "prompt_token_estimate",
    "runtime_injection_token_estimate",
    "turn_token_estimate",
    "cumulative_token_estimate",
    "model_accounted_input_tokens",
    "model_output_tokens",
    "model_total_tokens",
    "model_cached_input_tokens",
    "model_cache_creation_input_tokens",
    "model_provider_usage_call_count",
    "model_estimated_usage_call_count",
    # LLM: 公开结果保留 provider/estimated 原始分栏，客户端不得从兼容总数反推计费真值。
    "model_usage_breakdown",
    "memory_resume_context_injected",
    "memory_resume_context_matches",
    "memory_resume_context_token_estimate",
    "conversation_persist_degraded",
)


# LLM: USER 的 HTTP result 是对内部 response record 的白名单投影；新增运行字段
# 默认不公开，但无正文的模型 token/cache 计数可供当前 owner 成本观测。channel_delivery.host_notices 是宿主写给
# 本用户的提示（IM 适配层渲染在正文前），同样公开。
# 函数用途: 保留客户端需要的状态/正文/计数，同时移除路径、lease、prompt 和内部错误细节。
def _public_result(result: dict) -> dict[str, object]:
    # 操作核验只转发已清洗的公开投影，不在 HTTP 层重建 call、路径或副作用引用。
    public = {key: result[key] for key in _PUBLIC_RESULT_FIELDS if key in result}
    reason = result.get("interruption_reason")
    if isinstance(reason, str) and reason in {
        "request_cancelled", "gateway_shutdown", "provider_wall_deadline", "previous_gateway_exit",
    }:
        public["interruption_reason"] = reason
    delivery = result.get("channel_delivery")
    if isinstance(delivery, dict):
        public["channel_delivery"] = {
            key: delivery[key]
            for key in (
                "content",
                "artifact_names",
                "internal_signal",
                "projection_status",
                "operation_verification",
                "host_notices",
            )
            if key in delivery
        }
    if result.get("ok") is False and result.get("error_code"):
        public["error"] = str(public.get("user_error") or "任务处理失败，请稍后重试。")
    return public


# LLM: /progress 读权限判定的三态：ALLOWED 放行；NOT_FOUND 表示请求记录在热队列与终态目录里
#   都不存在（调用方回 404）；DENIED 表示记录存在但读不出或身份不符（调用方保持 403）。
#   调用方只能按本枚举分流，不得把结果再压回 bool。
# 类用途: 描述一次 /progress 读权限判定的结果类别。
class _FinishedRequestAccess(Enum):
    ALLOWED = "allowed"
    NOT_FOUND = "not_found"
    DENIED = "denied"


# LLM: /progress 读权限的唯一权威判定：只看请求记录里的结构化 user_id 与当前身份，不读输出正文；
#   请求身份在记录从热队列移到终态目录期间始终是权威，记录不存在返回 NOT_FOUND（调用方回 404），
#   记录存在但读不出或身份不符返回 DENIED（回 403）；管理员保持全用户访问（ALLOWED），
#   普通用户的任何不确定情形都 fail-closed。
# 函数用途: 判定当前身份能否读取一条请求的进度流，并区分"记录不存在"与"无权限"。
def _can_read_finished_request(paths, access: _ResultAccessContext) -> _FinishedRequestAccess:
    if _all_user_access(access):
        return _FinishedRequestAccess.ALLOWED
    found_request = False
    for folder in (paths.processing, paths.inbox, paths.terminal, paths.done, paths.failed):
        request_path = folder / f"{access.request_id}.json"
        if not request_path.exists():
            continue
        found_request = True
        payload, load_error = _read_payload_report(request_path, context="gateway.http_result_request.read")
        if load_error or not _can_read_payload(payload, access.user_id, access.permission):
            return _FinishedRequestAccess.DENIED
    if found_request:
        return _FinishedRequestAccess.ALLOWED
    # 热队列与原件都没有时才查封存终态（原件已封存删除的老请求）；在途请求不打开封存索引。
    sealed = read_json_snapshot(paths.terminal / f"{access.request_id}.json",
                                   context="gateway.http_result_request.sealed_read")
    if sealed.load_error is None and not sealed.payload:
        return _FinishedRequestAccess.NOT_FOUND
    if sealed.load_error or not _can_read_payload(sealed.payload, access.user_id, access.permission):
        return _FinishedRequestAccess.DENIED
    return _FinishedRequestAccess.ALLOWED


# LLM: 旧字典读口沿同一report实现，不吞写回或恢复动作，完整诊断消费者应使用report入口。
# 函数用途: 兼容只需HTTP结果对象的既有调用方。
def _read_payload(path) -> dict:
    payload, _ = _read_payload_report(path, context="gateway.http_payload.read")
    return payload


# LLM: JSON根必须为对象，IO/编码/解析错误保留诊断；本函数只读，不授权文件来源。
# 函数用途: 读取HTTP结果文件并同时返回真实结构化读取错误。
def _read_payload_report(path, *, context: str) -> tuple[dict, dict[str, Any] | None]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError, UnicodeDecodeError) as exc:
        return {}, _payload_load_error(path, exc, context)
    if isinstance(payload, dict):
        return payload, None
    return {}, _payload_load_error(
        path,
        ValueError(f"gateway payload JSON root is {type(payload).__name__}, expected object"),
        context,
    )


# LLM: 原runtime错误结构加准确路径，不按异常正文改变权限、任务状态或重试路线。
# 函数用途: 构造结果文件读取失败的统一诊断。
def _payload_load_error(path, exc: BaseException, context: str) -> dict[str, Any]:
    report = runtime_error_report(exc, context=context)
    report["path"] = str(path)
    return report


# LLM: 原认证/HostActor/media/receipt-first不变；delivery_intent只选原auto/queue分派，坏值零准备，queue两Count禁活动追加且纳入digest。任务只由原goal/prompt解析，客户端system_task不授信。
# 函数用途: 接受一次原消息或命令，经宿主准备冻结owner后提交；明确新排队不误投已有回合，未指定仍沿原auto语义。
def _read_http_delegated_scope(handler, body: dict) -> bool | None:
    from .request_context import GatewayDelegatedScopeError, gateway_delegated_read_only

    try:
        return gateway_delegated_read_only(body)
    except GatewayDelegatedScopeError as error:
        handler._send_json(400, {"ok": False, "error_code": error.error_code,
                                 "effect_outcome": "not_started", "message": str(error)})
        return None


def _deny_delegated_http_control(handler) -> None:
    handler._send_json(403, {"ok": False, "error_code": "DELEGATED_SCOPE_DENIED",
                             "effect_outcome": "not_started",
                             "message": "只读委托不能更改会话、任务或控制状态。请使用只读查询。"})


@contextmanager
def native_control_scope(handler, body: dict, permits_read: Callable[[], bool] | None = None):
    """原生控制先验证请求范围，再将只读约束传入原处理链，退出时还原 worker。"""
    from ..tooling.delegated_scope import delegated_read_only_scope, is_delegated_read_only

    read_only = _read_http_delegated_scope(handler, body)
    if read_only is None:
        yield False
        return
    if permits_read is not None and is_delegated_read_only(read_only) and not permits_read():
        _deny_delegated_http_control(handler)
        yield False
        return
    with delegated_read_only_scope(read_only):
        yield True


def _deny_scoped_mutation(handler, body: dict) -> bool:
    read_only = _read_http_delegated_scope(handler, body)
    if read_only:
        _deny_delegated_http_control(handler)
    return read_only is not False


def _delegated_control_allowed(command) -> bool:
    return (command.kind in {"status", "help"} or command.kind == "model" and command.operation == "view"
            or command.kind == "effort" and command.operation in {"view", "help"})


def _require_general_ask_owner(server, user_id: str, channel: str) -> None:
    if channel.casefold() != "local" or user_id.casefold() in {"local-agent", "main"}:
        return
    from ..plugin_host.owner_context import require_unmanaged_pool_owner
    from ..user_space.owner_resolver import OwnerIdentity

    host = getattr(server, "control_plane", None) or getattr(server, "agent", None)
    if host is not None:
        root = getattr(host, "home_root", None) or getattr(getattr(host, "home_paths", None), "root", None)
        require_unmanaged_pool_owner(
            getattr(host, "config", None), OwnerIdentity.provider_user("local", user_id), home_root=root,
        )


def _send_ask_scope_error(handler, error, request_id: str = "") -> None:
    handler._send_json(400, {"ok": False, "error_code": error.error_code,
                             "effect_outcome": "not_started", "request_id": request_id, "message": str(error)})


def handle_ask(handler, server, request_id_factory: Callable[[], str]) -> None:
    if require_trusted_source(handler):
        return  # 不可信来源(远程无 token)拒绝派工:已发 403(回环本机/单机放行,渠道用户经适配器可提交)
    try:
        body = handler._read_json()
    except json.JSONDecodeError as exc:
        handler._send_json(400, {"error": f"invalid JSON: {exc}"})
        return
    body = dict(body)
    read_only = _read_http_delegated_scope(handler, body)
    if read_only is None:
        return
    if "verbose_level" in body and (
        not isinstance(body["verbose_level"], str) or body["verbose_level"] not in {"off", "on", "full", "stream"}
    ):
        handler._send_json(400, {"error": "verbose_level必须是off/on/full/stream之一。", "error_code": "INVALID_VERBOSE_LEVEL"})
        return
    delivery_intent = body.get("delivery_intent", "auto")
    if not isinstance(delivery_intent, str) or delivery_intent not in {"auto", "queue"}:
        handler._send_json(400, {"error": "delivery_intent必须是auto或queue。"})
        return
    user_id, channel = _request_channel(handler)
    try:
        _require_general_ask_owner(server, user_id, channel)
    except HostAPIError as exc:
        handler._send_json(exc.status, {"ok": False, "error_code": exc.code,
                                         "effect_outcome": "not_started", "error": exc.to_payload()})
        return
    body.pop("system_task", None)
    kind = body.get("kind", "ask")
    if kind == "session_lifecycle":
        if read_only:
            _deny_delegated_http_control(handler)
            return
        _handle_session_lifecycle_signal(
            handler,
            server,
            body,
            user_id=user_id,
            channel=channel,
        )
        return
    if kind != "ask":
        handler._send_json(400, {"error": f"unsupported kind: {kind}"})
        return
    goal = str(body.get("goal", body.get("prompt", "")) or "")
    if not goal:
        handler._send_json(400, {"error": "goal is required"})
        return
    if server is None:
        handler._send_json(500, {"error": "server not initialized"})
        return
    task_command = parse_conversation_task_command(goal)
    if read_only and task_command is not None:
        _deny_delegated_http_control(handler)
        return
    if task_command is not None and not task_command.valid:
        handler._send_json(
            200,
            {
                "kind": task_command.kind,
                "ok": False,
                "message": task_command.usage,
                "request_id": "",
                "status": "control",
                "disposition": "system_command",
            },
        )
        return
    if task_command is None:
        command = parse_conversation_control(goal, reject_unknown_slash=True)
        if command is not None:
            if read_only and not _delegated_control_allowed(command):
                _deny_delegated_http_control(handler)
                return
            if not command.valid:
                if server.agent is None:
                    waiting = _coordinator_business_wait(server)
                    handler._send_json(503 if waiting else 500,
                                       waiting or {'error': 'server control service not initialized'})
                    return
                payload = ConversationControlResult(
                    command.kind,
                    False,
                    command.usage,
                ).to_dict()
                payload.update({"status": "control", "disposition": "system_command"})
                handler._send_json(200, payload)
                return
            # goal优先于prompt；body.command不得覆盖/ask词法结果，原正文对象与handler路径均保持。
            _dispatch_parsed_conversation_control(handler, server, {**body, 'command': goal},
                                                  command, goal, user_id, channel)
            return
        request_id, client_input_digest = _http_idempotent_request_identity(
            body,
            goal=goal,
            user_id=user_id,
            channel=channel,
        )
        if request_id:
            _handle_idempotent_ordinary_ask(
                handler,
                server,
                body=body,
                goal=goal,
                user_id=user_id,
                channel=channel,
                request_id=request_id,
                client_input_digest=client_input_digest,
                allow_active_turn=delivery_intent != "queue" and not read_only,
            )
            return
    else:
        body = dict(body)
        body["system_task"] = task_command.to_request_payload()
        goal = task_command.prompt
    request_id, client_input_digest = _http_idempotent_request_identity(
        body,
        goal=goal,
        user_id=user_id,
        channel=channel,
    )
    if request_id:
        _handle_idempotent_ordinary_ask(
            handler,
            server,
            body=body,
            goal=goal,
            user_id=user_id,
            channel=channel,
            request_id=request_id,
            client_input_digest=client_input_digest,
            allow_active_turn=False,
        )
        return
    request_id = request_id_factory()
    bind_gateway_http_effect_reference(GatewayHTTPEffectReference("request", request_id))
    try:
        from .control_plane import prepare_coordinator_input

        scope = _gateway_control_scope(handler, body, user_id=user_id, channel=channel)
        request_data = _build_ask_request(_AskRequestContext(body, goal, request_id, user_id, channel,
            preserve_host_paths=scope.metadata["host_path_display"] == "full"))
        pending_path = server.paths.inbox / f"{request_id}.json"

        # LLM: 原随机ID入口仍用同一私有writer；C身份/偏好准备与写入须在原lease末门内，不能保存callback延寿。
        # 函数用途: 原子写入已冻结输入，保持旧JSON格式与队列路径，不产生另一份receipt。
        def commit(prepared):
            with reserve_gateway_inbox(server.paths, prepared, source="request"):
                write_json_file_atomic(pending_path, prepared, sort_keys=False, durability="admission")
            bind_gateway_http_effect_reference(GatewayHTTPEffectReference("request", request_id, "gateway_dispatch"))
            return prepared

        request_data = prepare_coordinator_input(
            server.paths, request_data,
            prepare_request=lambda prepared: _prepare_http_gateway_input(server, scope, prepared), commit=commit,
        )
        from ..observability.concurrency_metrics import gateway_request_enqueued

        gateway_request_enqueued()
        from .control_plane import server_wait_projection

        wait = server_wait_projection(server, request_data)
        if wait:
            from .wait_acceptance import confirm_wait_acceptance

            confirm_wait_acceptance(server.paths, request_id, wait)
    except GatewayInboxRefused as exc:
        _send_inbox_refused(handler, exc)
        return
    except GatewayLockDeadlineExpired:
        raise
    except GatewayWorkspaceScopeError as exc:
        _send_ask_scope_error(handler, exc, request_id)
        return
    except (DataCorruptionError, ValueError, OSError) as exc:
        handler._send_json(500, {"error": f"failed to write request: {exc}"})
        return
    if not wait:
        prompt_queued(server, request_data)
    if getattr(server, "control_plane", None) is None and getattr(server, "drain_runtime", None) is None:
        from .conversation_status_view import note_accepted_conversation_status_input

        note_accepted_conversation_status_input(server, request_data)
    from .http_input_receipt import gateway_http_workspace_projection

    handler._send_json(202, {"request_id": request_id, "status": "queued",
                             **gateway_http_workspace_projection(request_data), **wait})


# LLM: 原client digest先核actor/metadata/media；原T内先读receipt，fresh才准备host owner/IM快照，重放不读新role/绑定/偏好。
#   原完整prepared摘要和活动回合锁序不变，route不得后补字段；既有回执只有原恢复/排队能推进。
# LLM: 原receipt-first后才读等待；隔离只排原pending/同步原回执与队列，不重排active_pending/terminal_unknown、不热绑owner。
#   实际C冷/健康均接同HTTP work的固定receipt末门；Count0保持原body，不调用foreign Agent选活动目标。
# 函数用途: 幂等保存原完整输入，隔离时耐久确认后返回等待，重送复用原身份与处置。
def _handle_idempotent_ordinary_ask(
    handler,
    server,
    *,
    body: dict,
    goal: str,
    user_id: str,
    channel: str,
    request_id: str,
    client_input_digest: str,
    allow_active_turn: bool,
) -> None:
    bind_gateway_http_effect_reference(GatewayHTTPEffectReference("input", request_id))
    routed_body = dict(body)
    metadata = routed_body.get("metadata")
    metadata = dict(metadata) if isinstance(metadata, dict) else {}
    client_message_id = str(metadata.get("message_id") or "").strip()
    metadata.update(
        {
            "client_input_digest": client_input_digest,
            "gateway_input_request_id": request_id,
        }
    )
    routed_body["metadata"] = metadata
    scope = _gateway_control_scope(
        handler,
        routed_body,
        user_id=user_id,
        channel=channel,
    )
    prepared_request = _build_ask_request(
        _AskRequestContext(routed_body, goal, request_id, user_id, channel,
            preserve_host_paths=scope.metadata["host_path_display"] == "full")
    )
    from .im_dispatch_policy import IM_DISPATCH_KEY
    from .request_owner_binding import frozen_request_owner

    guidance_key = active_turn_guidance_dedupe_key(scope)
    if getattr(server, 'control_plane', None) is not None or getattr(server, 'drain_runtime', None) is not None:
        from .http_input_receipt import CoordinatorInputRequest, handle_coordinator_input

        try:
            handle_coordinator_input(handler, server, CoordinatorInputRequest(prepared_request=prepared_request, scope=scope,
                request_id=request_id, client_input_digest=client_input_digest, client_message_id=client_message_id,
                guidance_key=guidance_key, allow_active_turn=allow_active_turn))
        except GatewayInboxRefused as exc:
            _send_inbox_refused(handler, exc)
        return
    try:
        with gateway_input_transition(server.paths, request_id):
            receipt, created = load_or_prepare_gateway_input_locked(
                server.paths,
                request_id=request_id,
                client_input_digest=client_input_digest,
                client_message_id=client_message_id,
                guidance_dedupe_key=guidance_key,
                prepared_request=prepared_request,
                prepare_request=lambda prepared: _prepare_http_gateway_input(server, scope, prepared),
            )
            from .control_plane import server_wait_projection

            wait = server_wait_projection(server, receipt.prepared_request) if receipt.state != "consumed" else {}
            delegated = (receipt.prepared_request.get(IM_DISPATCH_KEY) or {}).get("mode") == "delegated"
            if created and receipt.state == "pending" and allow_active_turn and not delegated and not wait:
                active_turn = _route_ask_to_active_turn(
                    server,
                    body=routed_body,
                    prepared_request=receipt.prepared_request,
                    goal=goal,
                    user_id=user_id,
                    channel=channel,
                    resolved_owner=frozen_request_owner(receipt.prepared_request),
                )
                if active_turn is None or active_turn.delivery_status == "rejected":
                    receipt, _created = queue_gateway_input_locked(server.paths, receipt)
                else:
                    guidance_binding = None
                    binding_unreadable = False
                    try:
                        from .request_worker import _resolve_request_agent

                        owner_agent = _resolve_request_agent(
                            server.agent,
                            receipt.prepared_request,
                        )
                        guidance_binding = gateway_input_guidance_binding(
                            receipt,
                            owner_agent.conversation_store,
                        )
                    except GatewayLockDeadlineExpired:
                        raise
                    except Exception:
                        binding_unreadable = True
                    if guidance_binding is not None:
                        guidance, target_turn_id = guidance_binding
                        receipt = bind_gateway_input_active_locked(
                            server.paths,
                            receipt,
                            target_turn_id=target_turn_id,
                            guidance_dedupe_key=str(guidance.dedupe_key),
                        )
                    elif not binding_unreadable:
                        # A successful authoritative miss proves append never
                        # happened, so queueing cannot duplicate model input.
                        receipt, _created = queue_gateway_input_locked(
                            server.paths,
                            receipt,
                        )
            elif (created and receipt.state == "pending") or receipt.state == "queued":
                receipt, _created = queue_gateway_input_locked(server.paths, receipt)
    except GatewayInboxRefused as exc:
        _send_inbox_refused(handler, exc)
        return
    except GatewayWorkspaceScopeError as exc:
        _send_ask_scope_error(handler, exc, request_id)
        return
    except HostAPIError as exc:
        # 宿主结构化拒绝（如已登记普通用户不走本入口）同为ValueError子类，须先于幂等冲突按原状态码返回。
        handler._send_json(exc.status, {"error_code": exc.code, "error": exc.to_payload(), "request_id": request_id,
                                        "effect_outcome": exc.outcome})
        return
    except ValueError as exc:
        handler._send_json(
            409,
            {
                "error": str(exc),
                "error_code": "IDEMPOTENCY_CONFLICT",
                "request_id": request_id,
            },
        )
        return
    except DataCorruptionError as exc:
        handler._send_json(
            503,
            {
                "error": "gateway input receipt is temporarily unavailable",
                "error_code": type(exc).__name__,
            },
        )
        return
    except GatewayLockDeadlineExpired:
        raise
    except OSError as exc:
        handler._send_json(500, {"error": f"failed to persist input disposition: {exc}"})
        return
    wait = server_wait_projection(server, receipt.prepared_request) if receipt.state != "consumed" else {}
    if wait:
        from .wait_acceptance import confirm_wait_acceptance

        try:
            receipt = confirm_wait_acceptance(server.paths, request_id, wait, receipt=receipt)
        except GatewayLockDeadlineExpired:
            raise
        except (OSError, DataCorruptionError) as exc:
            handler._send_json(503, {"error": "input acceptance durability is unconfirmed",
                                    "error_code": type(exc).__name__, "request_id": request_id, "terminal": False})
            return
        if receipt.state == "consumed":
            wait = {}
    if receipt.state in {"pending", "active_pending", "terminal_unknown"} and not wait:
        try:
            from .request_worker import _resolve_request_agent

            owner_agent = _resolve_request_agent(server.agent, receipt.prepared_request)
            reconcile_gateway_input_request(
                server.paths,
                request_id=request_id,
                conversation_store=owner_agent.conversation_store,
                target_terminal=(receipt.state == "terminal_unknown"),
            )
            receipt = read_gateway_input_receipt(server.paths, request_id) or receipt
        except GatewayLockDeadlineExpired:
            raise
        except Exception:
            pass
    if created and receipt.state == 'queued' and not wait:
        prompt_queued(server, receipt.prepared_request)
    if receipt.state == "queued":
        from .conversation_status_view import note_accepted_conversation_status_input

        note_accepted_conversation_status_input(server, receipt.prepared_request)
    handler._send_json(202, {**gateway_http_input_status_payload(receipt), **wait})


# LLM: Count0复用原bind/capture但只在首次prepare调用；C只消费原lease控制对象、同owner配置和准确constructor root，不物化Agent。
# 函数用途: 读取受理时IM偏好并附加原host快照，配置/来源失败不伪装成有效委派。
def _freeze_http_ask_workspace(agent, prepared):
    if "workspace" not in prepared:
        return prepared
    from types import SimpleNamespace

    from ..owner_scoped_pool import _config_with_owner
    from ..user_space.owner_resolver import home_paths_with_owner, resolve_owner_home
    from .request_owner_binding import frozen_request_owner
    from .workspace_scope import GATEWAY_WORKSPACE_RECEIPT_KEY, prepare_gateway_workspace_receipt

    owner = frozen_request_owner(prepared)
    host = agent
    home = getattr(host, "home_paths", None)
    if home is not None and owner is not None:
        resolved = resolve_owner_home(home.root, owner)
        if resolved.owner_id != home.owner_id:
            host = SimpleNamespace(
                home_paths=home_paths_with_owner(home, resolved),
                config=_config_with_owner(agent.config, owner),
                root=getattr(agent, "root", None),
            )
    receipt = prepare_gateway_workspace_receipt(host, prepared)
    return {**prepared, GATEWAY_WORKSPACE_RECEIPT_KEY: receipt}


def _prepare_http_gateway_input(server, scope, payload):
    from . import multiprocess_coordinator as coordinator
    from .control_plane import GatewayControlPlane
    from .im_dispatch_policy import IM_DISPATCH_KEY, capture_gateway_input_context
    from .multiprocess_route import OwnerRouteMismatchError
    from .request_owner_binding import bind_request_owner, frozen_request_owner
    from .request_space import REQUEST_SPACE_KEY
    from .request_worker import admin_private_host_paths

    if REQUEST_SPACE_KEY in payload:
        raise ValueError("客户端不能指定宿主受理空间快照")
    lease = coordinator.coordinator_for_root(server.paths.root, context=server.paths)
    if lease is None:
        if coordinator.coordinator_role_present(server.paths.root, context=server.paths):
            raise OwnerRouteMismatchError("coordinator_input_source_changed")
        prepared = bind_request_owner(server.agent, payload)
        prepared = _freeze_http_ask_workspace(server.agent, prepared)
        # S12：首次受理才核对管理员私聊 + full-access；C 路径在 prepare_input 内用同一次绑定快照做同样的事。
        if server.agent is not None and admin_private_host_paths(
                server.agent.config, server.agent.home_paths.root, prepared):
            prepared = {**prepared, "metadata": {**prepared["metadata"], "host_path_display": "full"}}
        snapshot, space = capture_gateway_input_context(server.agent, replace(scope, resolved_owner=frozen_request_owner(prepared)))
    else:
        from ..owner_scoped_pool import _config_with_owner
        from ..user_space.home_layout import home_paths
        from ..user_space.owner_resolver import home_paths_with_owner, resolve_owner_home
        from .im_dispatch_policy import capture_gateway_input_context_for_owner

        control = lease.control_plane
        owner = frozen_request_owner(payload)
        if (type(control) is not GatewayControlPlane or owner is None
                or control.agent_root is None or not Path(control.agent_root).is_absolute()):
            raise OwnerRouteMismatchError("coordinator_input_source_required")
        home = home_paths_with_owner(home_paths(control.home_root), resolve_owner_home(control.home_root, owner))
        from types import SimpleNamespace

        config = _config_with_owner(control.config, owner)
        prepared = _freeze_http_ask_workspace(
            SimpleNamespace(home_paths=home, config=config, root=control.agent_root), payload,
        )
        snapshot, space = capture_gateway_input_context_for_owner(
            home_paths=home, config=config,
            scope=replace(scope, resolved_owner=owner), capability_root=control.agent_root,
            capability_config_path=control.capability_config_path,
        )
    if snapshot is not None:
        prepared[IM_DISPATCH_KEY] = snapshot
    if space is not None:
        prepared[REQUEST_SPACE_KEY] = space
    return prepared


# LLM: Lifecycle 请求只接受 close/reset 枚举且不进入模型队列；owner 仍由已认证 scope 解析。
# 函数用途: 接收渠道会话关闭/重置信号并登记统一 Curator durable reason。
def _handle_session_lifecycle_signal(
    handler,
    server,
    body: dict,
    *,
    user_id: str,
    channel: str,
) -> None:
    if server is None or getattr(server, "agent", None) is None:
        handler._send_json(500, {"error": "server memory curator is not initialized"})
        return
    event = str(body.get("event") or "").strip().lower()
    if event not in {"close", "reset"}:
        handler._send_json(400, {"error": "session lifecycle event must be close or reset"})
        return
    try:
        result = request_gateway_memory_curator_lifecycle(
            server.agent,
            scope=_gateway_control_scope(
                handler,
                body,
                user_id=user_id,
                channel=channel,
            ),
            event=event,
        )
    except GatewayLockDeadlineExpired:
        raise
    except Exception as exc:  # noqa: BLE001 - request failure must not enqueue a fake lifecycle event.
        handler._send_json(
            503,
            {
                "error": "memory curator lifecycle request failed",
                "error_code": type(exc).__name__,
            },
        )
        return
    payload = result.to_dict()
    payload.update({"status": "accepted", "disposition": "memory_curator_request"})
    handler._send_json(202, payload)


# LLM: 活动判断只用认证scope与原prepared owner；不在首输入已冻结后重新查绑定，不读正文决定路由。
# LLM: 顶层附件随原输入进入 scope，metadata 同名字段无效；活动写入边界继续核验 owner、文件和总量。
# 函数用途：把同一 owner/thread 运行期间的新普通输入交给当前轮；无活跃轮时保持普通入队。
# LLM: 沿原认证 scope 转交原输入，媒体只取顶层 input_media；不允许 metadata 冒充附件授权。
# 函数用途: 把等价普通输入及完整附件路由到原活动回合。
def _route_ask_to_active_turn(
    server,
    *,
    body: dict,
    prepared_request: dict | None = None,
    goal: str,
    user_id: str,
    channel: str,
    resolved_owner=None,
):
    agent = getattr(server, "agent", None)
    if agent is None:
        return None
    if "workspace" in body and prepared_request is None:
        return None
    metadata = body.get("metadata")
    metadata = dict(metadata) if isinstance(metadata, dict) else {}
    return steer_active_conversation_if_running(
        agent,
        server.paths,
        message=goal,
        prepared_request=prepared_request,
        scope=GatewayControlScope(
            user_id=user_id,
            channel=channel,
            conversation_id=_http_conversation_id(body),
            metadata=metadata,
            resolved_owner=resolved_owner,
            input_media=tuple(body.get("input_media") or ()),
        ),
    )


# LLM: /control保main认证、global-write-v1缺服务拒绝及command优先prompt；合法控制与/ask共用分派，所有写仍须原HTTP/work/owner/lease来源。
# 函数用途: 一次读取明确控制并解析原语法，把冷C模型元数据、规则/记忆管理与远端控制交给各自原领域，重送只读同一回执。
def _authenticated_control_capacity(handler, *, enabled=True):
    """只在原鉴权后为明确的生命周期控制使用短时预留。"""
    if not enabled or getattr(handler, "_auth_middleware", None) is None:
        return nullcontext()
    from ..io.sqlite_pool import sqlite_capacity_class

    return sqlite_capacity_class("control")


def handle_client_turn_stop(handler, server) -> None:
    if require_trusted_source(handler):
        return
    from .control_service import TurnStopTargetUnavailable, execute_client_turn_stop

    if server is None:
        handler._send_json(500, {"ok": False, "error_code": "CONTROL_SERVICE_UNAVAILABLE",
                                 "message": "停止服务未初始化，本次未执行。"})
        return
    try:
        body = handler._read_json()
        if _deny_scoped_mutation(handler, body):
            return
        with _authenticated_control_capacity(handler):
            result = execute_client_turn_stop((handler, server), body)
    except GatewayLockDeadlineExpired as error:
        send_gateway_lock_busy(handler, error)
        return
    except GatewayControlOperationIdentityRequired as error:
        handler._send_json(400, {"error": str(error), "error_code": "CONTROL_OPERATION_ID_REQUIRED"})
        return
    except TurnStopTargetUnavailable as error:
        handler._send_json(403, {"error": str(error), "error_code": "EXECUTION_TARGET_CHANGED"})
        return
    except GatewayControlOperationConflict as error:
        handler._send_json(409, {"error": str(error), "error_code": "IDEMPOTENCY_CONFLICT"})
        return
    except (GlobalWriteError, RequestExecutionContextUnavailable, RequestExecutionOutcomeUncertainError,
            BoundedCallExitUnconfirmedError, ToolWriteContextUnavailable, DataCorruptionError, OSError) as error:
        handler._send_json(500, {"ok": False, "error_code": getattr(error, "error_code", type(error).__name__),
                                 **({"reason": error.reason, "field": error.field} if isinstance(error, GlobalWriteError) else {}),
                                 "message": "停止回执暂时无法确认，请使用同一 message_id 对账。"})
        return
    except ValueError as error:
        handler._send_json(400, {"error": str(error), "error_code": "INVALID_ARGUMENTS"})
        return
    payload = result.to_dict()
    payload.update({"status": "control", "disposition": "system_command", "receipt_id": result.operation_id})
    payload.update(result.details or {})
    handler._send_json(200 if result.control_state == "completed" else 202, payload)


def handle_control(handler, server) -> None:
    if require_trusted_source(handler):
        return
    # B2原服务未接入；版本头不授任何权，当前只拒绝且不读正文或把信封降成普通控制。
    if (getattr(handler, "headers", None) or {}).get("X-My-Agent-Control") == "global-write-v1":
        handler._send_json(503, {"error_code": "GLOBAL_WRITE_SERVICE_UNAVAILABLE"})
        return
    if server is None or server.agent is None and getattr(server, "control_plane", None) is None:
        handler._send_json(500, {"error": "server control service not initialized"})
        return
    try:
        body = handler._read_json()
    except json.JSONDecodeError as exc:
        handler._send_json(400, {"error": f"invalid JSON: {exc}"})
        return
    read_only = _read_http_delegated_scope(handler, body)
    if read_only is None:
        return
    command_text = str(body.get("command", body.get("prompt", "")) or "")
    command = parse_conversation_control(
        command_text,
        reject_unknown_slash=True,
    )
    if command is None:
        handler._send_json(400, {"error": "unsupported conversation control"})
        return
    if read_only and not _delegated_control_allowed(command):
        _deny_delegated_http_control(handler)
        return
    if not command.valid:
        handler._send_json(
            200,
            ConversationControlResult(command.kind, False, command.usage).to_dict(),
        )
        return
    user_id, channel = _request_channel(handler)
    if getattr(handler, "_auth_middleware", None) is None:
        user_id = str(body.get("user_id") or user_id).strip()
        channel = str(body.get("channel") or channel).strip()
    if not _http_conversation_id(body):
        handler._send_json(400, {"error": "conversation_id is required"})
        return
    # 普通 /ask 虽共用下游分派，却不能获得明确 /control 的宿主配额预留。
    with _authenticated_control_capacity(handler, enabled=command.kind in {"stop", "new", "approve", "deny"}):
        _dispatch_parsed_conversation_control(handler, server, body, command, command_text, user_id, channel)


# LLM: 两entry各保认证/一次正文读取和自己的词法权威，本叶只选择已解析合法控制；实际source仍原HTTP path/work/owner/lease/Root，Count0不借C权限。
# 函数用途: 为/ask和/control共用唯一领域分派，不重读JSON、不改handler/body；cold管理、model元数据和普通远端控制各走原正式入口。
def _dispatch_parsed_conversation_control(handler, server, body, command, command_text, user_id, channel):
    from .model_metadata_transaction import coordinator_model_server, model_metadata_supported
    from .owner_management_control import is_owner_management_control

    coordinator = coordinator_model_server(server)
    if server.agent is None and not coordinator:
        handler._send_json(500, {'error': 'server control service not initialized'})
        return
    if command.kind == "status":
        from .conversation_status_view import (
            is_snapshot_conversation_control,
            read_snapshot_conversation_control,
        )

        if is_snapshot_conversation_control(command):
            if not _http_conversation_id(body):
                handler._send_json(400, {"error": "conversation_id is required"})
                return
            scope = _gateway_control_scope(handler, body, user_id=user_id, channel=channel)
            handler._send_json(200, read_snapshot_conversation_control(server, scope))
            return
    if coordinator and not _http_conversation_id(body):
        handler._send_json(400, {'error': 'conversation_id is required'})
        return
    model_coordinator = coordinator and (command.kind == 'model' or command.kind == 'effort' and command.operation == 'set')
    if server.agent is None and coordinator and is_owner_management_control(command.kind):
        _handle_cold_owner_management_control(handler, server, body)
        return
    if coordinator and not model_coordinator and not is_owner_management_control(command.kind):
        if _handle_coordinator_control_operation(handler, server, body) is not False:
            return
    if server.agent is None or model_coordinator:
        if not model_metadata_supported(handler, body):
            handler._send_json(503, {'ok': False, 'status': 'waiting', 'error_code': 'COORDINATOR_BUSINESS_NOT_READY', 'terminal': False})
            return
    _handle_persistent_control_operation(handler, server, command=command, command_text=command_text,
        scope=_gateway_control_scope(handler, body, user_id=user_id, channel=channel),
        **({'model_body': body} if model_coordinator else {}))


# LLM: 只由共用合法控制分派选择cold原管理域；实际HTTP source、G1/owner、T/CAS和错误投影原样，不构造Agent或代签来源。
# 函数用途: 调用已实现的C规则/记忆管理并返回原回执，复用/control原错误边界。
def _handle_cold_owner_management_control(handler, server, body):
    from .coordinator_owner_management import (
        MANAGEMENT_SOURCE_ERRORS,
        execute_coordinator_owner_management,
    )
    try:
        observed = execute_coordinator_owner_management(handler, server, body)
    except MANAGEMENT_SOURCE_ERRORS as error:
        handler._send_json(503, {'ok': False, 'error_code': getattr(error, 'error_code', 'GLOBAL_WRITE_REJECTED')})
        return
    except GatewayControlOperationIdentityRequired as error:
        handler._send_json(400, {'error': str(error), 'error_code': 'CONTROL_OPERATION_ID_REQUIRED'})
        return
    except GatewayControlOperationConflict as error:
        handler._send_json(409, {'error': str(error), 'error_code': 'IDEMPOTENCY_CONFLICT'})
        return
    except DataCorruptionError as error:
        handler._send_json(503, {'error': str(error), 'error_code': 'CONTROL_OPERATION_RECEIPT_CORRUPT'})
        return
    except GatewayLockDeadlineExpired:
        raise
    except (ValueError, OSError):
        handler._send_json(503, {'ok': False, 'error_code': 'COORDINATOR_BUSINESS_NOT_READY'})
        return
    if observed is None:
        handler._send_json(503, {'ok': False, 'status': 'waiting', 'error_code': 'COORDINATOR_BUSINESS_NOT_READY', 'terminal': False})
    else:
        payload = gateway_control_operation_status_payload(observed)
        status = 202 if observed.state != 'completed' or payload.get('delivery_status') == 'unknown' else 200
        handler._send_json(status, payload)
    return


# LLM: 正Count普通远端POST统一消费原HTTP源；typed错误原映射，ready本机owner返回False续原本机入口，cold本机仍waiting，Count0不调用。
# 函数用途: 冷或ready C都经同一首次发表门初始化远端owner并发布原回执，业务仍由Worker执行。
def _handle_coordinator_control_operation(handler, server, body):
    from .conversation_status_view import note_completed_conversation_status_stop
    from .coordinator_control_transport import execute_coordinator_control
    try:
        receipt = execute_coordinator_control(handler, server, body)
    except (GlobalWriteError, RequestExecutionContextUnavailable, RequestExecutionOutcomeUncertainError,
            BoundedCallExitUnconfirmedError, ToolWriteContextUnavailable) as error:
        handler._send_json(503, {'ok': False, 'error_code': error.error_code, 'error_stage': 'execution',
                                 **({'reason': error.reason, 'field': error.field} if isinstance(error, GlobalWriteError) else {}),
                                 'message': '控制宿主暂不可用，原已存状态保持。'})
        return
    except GatewayControlOperationIdentityRequired as error:
        handler._send_json(400, {'error': str(error), 'error_code': 'CONTROL_OPERATION_ID_REQUIRED'})
        return
    except GatewayControlOperationConflict as error:
        handler._send_json(409, {'error': str(error), 'error_code': 'IDEMPOTENCY_CONFLICT'})
        return
    except DataCorruptionError as error:
        handler._send_json(503, {'error': str(error), 'error_code': 'CONTROL_OPERATION_RECEIPT_CORRUPT'})
        return
    except GatewayLockDeadlineExpired:
        raise
    except OSError as error:
        handler._send_json(503, {'error': 'failed to persist control operation', 'error_code': type(error).__name__})
        return
    if receipt is None:
        if server.agent is not None:
            return False
        handler._send_json(503, {'ok': False, 'status': 'waiting',
            'error_code': 'COORDINATOR_BUSINESS_NOT_READY', 'terminal': False})
        return
    note_completed_conversation_status_stop(server.paths, receipt)
    payload = gateway_control_operation_status_payload(receipt)
    status = 202 if receipt.state != 'completed' or str(payload.get('delivery_status') or '') == 'unknown' else 200
    handler._send_json(status, payload)


# LLM: HTTP控制先准备原持久操作再执行；AGENTS及记忆候选只在当前认证栈封印实际命令，丢响应不重复副作用。
# command service. Response loss therefore replays the stored result instead of repeating effects.
#   事件中心（B6 观察计数）只有一个来源：本处从 server 取到后放进 scope.event_hub 沿控制链带下去；
#   绝不从 server.agent 取，也不为了展示新建 hub。
# 函数用途: 持久、幂等地执行一条 HTTP 控制命令，并返回独立 operation_id 供客户端对账。
# LLM: model_body只由当前冷C模型handler传入，首次菜单仍沿原receipt/schema/响应，不将它当MAC或泛化控制许可。
def _handle_persistent_control_operation(
    handler,
    server,
    *,
    command: ConversationControlCommand,
    command_text: str,
    scope: GatewayControlScope,
    model_body=None,
) -> None:
    try:
        from .agents_control_service import agents_http_ingress
        prepared = fast_replace(scope, event_hub=getattr(server, "plugin_event_hub", None))
        from .memory_candidate_control import memory_control_failure, memory_http_ingress
        permission = _request_identity(handler)[1] if command.kind in {"agents", "memory"} else None
        if command.kind in {"agents", "memory"} and permission is None:
            from .agents_control_service import _failure
            failure = (_failure("AGENTS_WRITE_NOT_USER_REQUEST") if command.kind == "agents"
                       else memory_control_failure("MEMORY_CONTROL_NOT_USER_REQUEST"))
            handler._send_json(403, {"status": "control", **failure.to_dict()})
            return
        factory = {"agents": agents_http_ingress, "memory": memory_http_ingress}.get(command.kind)
        boundary = factory(prepared, command, permission) if factory else nullcontext(prepared)
        with boundary as issued_scope:
            if model_body is None:
                receipt = execute_gateway_control_operation(
                    server.agent, server.paths, command, issued_scope, command_text=command_text,
                )
            else:
                from .model_metadata_transaction import execute_coordinator_model_metadata
                receipt = execute_coordinator_model_metadata(handler, server, model_body, command=command)
    except (GlobalWriteError, RequestExecutionContextUnavailable, RequestExecutionOutcomeUncertainError,
            BoundedCallExitUnconfirmedError, ToolWriteContextUnavailable) as exc:
        if model_body is None:
            raise
        handler._send_json(503, {"ok": False, "error_code": exc.error_code, "error_stage": "execution",
                                 "message": "模型设置宿主暂不可用，原已存状态保持。"})
        return
    except GatewayControlOperationIdentityRequired as exc:
        handler._send_json(
            400,
            {
                "error": str(exc),
                "error_code": "CONTROL_OPERATION_ID_REQUIRED",
            },
        )
        return
    except GatewayControlOperationConflict as exc:
        handler._send_json(
            409,
            {
                "error": str(exc),
                "error_code": "IDEMPOTENCY_CONFLICT",
            },
        )
        return
    except DataCorruptionError as exc:
        handler._send_json(
            503,
            {
                "error": str(exc),
                "error_code": "CONTROL_OPERATION_RECEIPT_CORRUPT",
            },
        )
        return
    except GatewayLockDeadlineExpired as error:
        send_gateway_lock_busy(handler, error)
        return
    except OSError as exc:
        handler._send_json(
            503,
            {
                "error": "failed to persist control operation",
                "error_code": type(exc).__name__,
            },
        )
        return
    payload = gateway_control_operation_status_payload(receipt)
    status = 202 if (
        receipt.state != "completed"
        or str(payload.get("delivery_status") or "") == "unknown"
    ) else 200
    handler._send_json(status, payload)


# LLM: Polling authenticates against the receipt owner before read-only reconciliation. A GET can
# refresh an existing `/btw` receipt but cannot execute any control effect.
# 函数用途: 返回一条持久控制操作的结果或投递三态，供 TUI、IM 和 Web 断线后继续对账。
# LLM: 正count普通控制沿actual work/原ACL只读原receipt，不seal或reconcile写；私卡v5已接领域在ready时保原对账，Count0不变。
def handle_control_status(handler, server) -> None:
    if require_trusted_source(handler):
        return
    from .conversation_status_view import note_completed_conversation_status_stop
    from .model_metadata_transaction import coordinator_model_server
    from .multiprocess_http_transport import capture_http_handler_work, require_http_handler_work
    coordinator = coordinator_model_server(server)
    if server is None or server.agent is None and not coordinator:
        handler._send_json(500, {"error": "server control service not initialized"})
        return
    operation_id = handler.path.split("?", 1)[0].removeprefix("/control-status/").strip()
    work = None
    if coordinator:
        try:
            work = capture_http_handler_work(handler, server)
        except (GlobalWriteError, ValueError) as exc:
            code = exc.error_code if isinstance(exc, GlobalWriteError) else GlobalWriteError.error_code
            handler._send_json(503, {"ok": False, "error_code": code})
            return
    try:
        receipt = read_gateway_control_operation(server.paths, operation_id, **({"read_only": True} if coordinator else {}))
    except GlobalWriteError as exc:
        handler._send_json(503, {"ok": False, "error_code": exc.error_code})
        return
    except (DataCorruptionError, ValueError) as exc:
        handler._send_json(
            503,
            {
                "error": str(exc),
                "error_code": "CONTROL_OPERATION_RECEIPT_CORRUPT",
            },
        )
        return
    if receipt is None:
        handler._send_json(404, {"error": "control operation not found"})
        return
    if not _can_read_control_operation(handler, receipt):
        handler._send_json(403, {"error": "forbidden"})
        return
    bind_gateway_http_effect_reference(GatewayHTTPEffectReference("control", receipt.operation_id))
    private_approval = (receipt.input_digest_version == 5
                        and getattr(receipt, 'private_approval', None) is not None)
    if coordinator and (not private_approval or server.agent is None):
        try:
            require_http_handler_work(work, handler, server)
        except GlobalWriteError as exc:
            handler._send_json(503, {"ok": False, "error_code": exc.error_code})
            return
        except ValueError:
            handler._send_json(503, {"ok": False, "error_code": GlobalWriteError.error_code})
            return
        note_completed_conversation_status_stop(server.paths, receipt)
        handler._send_json(200, gateway_control_operation_status_payload(receipt))
        return
    if server.agent is None:
        handler._send_json(503, {"ok": False, "status": "waiting", "error_code": "COORDINATOR_BUSINESS_NOT_READY", "terminal": False})
        return
    try:
        receipt = reconcile_gateway_control_operation(
            server.agent,
            server.paths,
            operation_id,
        ) or receipt
    except GatewayLockDeadlineExpired as error:
        send_gateway_lock_busy(handler, error)
        return
    except (DataCorruptionError, OSError, ValueError) as exc:
        handler._send_json(
            503,
            {
                "error": str(exc),
                "error_code": "CONTROL_OPERATION_RECONCILE_FAILED",
            },
        )
        return
    handler._send_json(200, gateway_control_operation_status_payload(receipt))


# LLM: 可信 owner/thread 选择分页；前台消息与实时过程独立声明去重能力，不授予执行权或隐式升级旧页。
# 函数用途: 读取显式显示能力并投影消息/检查点/活动；旧客户端保持旧类型，控制授权仍独立。
# 通知长轮询协议上限：单连接最多等25秒，不是可调业务策略。
NOTICES_MAX_WAIT_SECONDS = 25
_NOTICE_ARGUMENT_UNSET = object()


# 函数用途: 透传明确给出的同步通知读口参数。
def _read_client_notices_with_wait(
    reader, agent, *, hub, wait=0,
    scope=_NOTICE_ARGUMENT_UNSET, after=_NOTICE_ARGUMENT_UNSET,
    paths=_NOTICE_ARGUMENT_UNSET, event_after=_NOTICE_ARGUMENT_UNSET,
    event_stream_id=_NOTICE_ARGUMENT_UNSET, interactive_approvals=_NOTICE_ARGUMENT_UNSET,
    display=_NOTICE_ARGUMENT_UNSET,
):
    # 省略与显式None/False/0不同；只透传实际给出的原读口参数。
    kwargs = {name: value for name, value in {
        "scope": scope, "after": after, "paths": paths, "event_after": event_after,
        "event_stream_id": event_stream_id, "interactive_approvals": interactive_approvals,
        "display": display,
    }.items() if value is not _NOTICE_ARGUMENT_UNSET}
    return reader(agent, **kwargs)


# LLM: Same authenticated notices and ownership projection; wait is optional and bounded, never a completion fact.
# 函数用途: 返回原用户通知，可选等待提示后重读，不改变原请求与游标。
def handle_client_notices(handler, server) -> None:
    """S-BG1: 返回当前会话的进行中任务数和后台主代理轮完成通知。

    body: {"conversation_id": ..., "after": canonical 消息字节位置,
           "event_after": 过程事件游标, "event_stream_id": 当前过程流身份}
    响应同时返回 notices/cursor 与 transcript_events/event_cursor 两条独立增量流。
    """
    if require_trusted_source(handler):
        return
    if server is None or server.agent is None:
        handler._send_json(500, {"error": "server client service not initialized"})
        return
    try:
        body = handler._read_json()
    except json.JSONDecodeError as exc:
        handler._send_json(400, {"error": f"invalid JSON: {exc}"})
        return
    user_id, channel = _request_channel(handler)
    if not _http_conversation_id(body):
        handler._send_json(400, {"error": "conversation_id is required"})
        return
    after = _safe_request_int(body.get("after"))
    try:
        event_after = max(0, int(body.get("event_after") or 0))
    except (TypeError, ValueError):
        event_after = 0
    event_stream_id = body.get("event_stream_id", "")
    if not isinstance(event_stream_id, str):
        handler._send_json(400, {"error": "event_stream_id must be a string"})
        return
    from .idle_notice_page import capture_notice_watch

    cursor_thread_id = body.get("cursor_thread_id")
    if "cursor_thread_id" in body and (
        not isinstance(cursor_thread_id, str) or cursor_thread_id != cursor_thread_id.strip()
        or len(cursor_thread_id) > 256
    ):
        handler._send_json(400, {"error_code": "NOTICE_CURSOR_THREAD_INVALID",
            "message": "cursor_thread_id 须为不超过 256 字符的线程标识，首次读取传空字符串。",
            "effect": "not_started"})
        return
    try:
        wait = float(body.get("wait", 0))
        seconds = min(NOTICES_MAX_WAIT_SECONDS, wait) if wait > 0 else 0
    except (TypeError, ValueError, OverflowError):
        seconds = 0
    defer = getattr(getattr(handler, "server", None), "defer_http_response", None)
    watch = None

    def capture(store, thread_id, owner_agent):
        nonlocal watch
        watch = capture_notice_watch(store, thread_id, owner_agent)
        return watch

    scope = _gateway_control_scope(handler, body, user_id=user_id, channel=channel)
    result = read_gateway_client_notices(
        server.agent,
        paths=server.paths,
        scope=scope,
        after=after,
        event_after=event_after,
        event_stream_id=event_stream_id,
        interactive_approvals=bool(
            isinstance(body.get("client_capabilities"), dict)
            and body["client_capabilities"].get("tool_approval") is True
        ),
        display=NoticeDisplayCapabilities.from_payload(body.get("client_capabilities")),
        cursor_thread_id=cursor_thread_id,
        notice_watch=capture if seconds and callable(defer) else None,
    )
    if (watch is not None and result.get("ok") and result.get("binding_state") == "confirmed"
            and result.get("cursor") == after and result.get("event_cursor") == event_after
            and result.get("event_stream_id") == event_stream_id
            and not any(result.get(key) for key in ("notices", "transcript_events", "agent_permission_requests",
                                                    "cursor_reset", "events_truncated"))):
        from ..user_space.owner_resolver import resolve_owner_home

        try:
            owner = resolve_gateway_scope_owner(server.agent, scope)
            owner_id = resolve_owner_home(server.agent.home_paths.root, owner).owner_id
        except (ValueError, OSError, AttributeError):
            handler._send_json(403, {"ok": False, "binding_state": "invalid",
                "failure_kind": "permission_denied", "error_code": "NOTICE_WAIT_OWNER_UNAVAILABLE",
                "message": "无法确认本次通知等待的用户作用域，请重新连接当前会话。",
                "effect": "not_started"})
            return
        from .request_event_hub import bind_notice_target, hub_for_paths

        # 事件中心只作 owner 级唤醒提示；未绑定（ring=0）时停泊 reactor 按原节拍补查。
        # S5-4b：停泊前登记本会话存储根的提示目标，进程内写者写后发 ("notice", owner_id)。
        hub = hub_for_paths(getattr(server, "paths", None))
        bind_notice_target(watch.source_key[0], hub, owner_id)
        if defer(handler, {**body, "wait": 0}, owner_id=owner_id,
                 scope_key=(result["thread_id"], after, event_after, event_stream_id),
                 watch=watch, seconds=seconds, hub=hub):
            return
    handler._send_json(200, result)


# LLM: View requests reuse trusted-source middleware and one owner-resolved
# GatewayControlScope. The base Gateway agent must never read a scoped user's run.
# 函数用途: 从当前用户自己的 Agent 返回一个子代理详情或任务面板花名册。
def handle_client_agent_view(handler, server) -> None:
    body = _read_agent_control_body(handler, server)
    if body is None:
        return
    try:
        owner_agent, scope = _agent_control_context(handler, server, body, read_only=True)
        session_task_id = str(body.get("session_task_id") or "")
        bound_root_id = str(body.get("bound_root_id") or "")
        mode = str(body.get("mode") or "").strip().lower()
        if mode == "panel":
            result = list_authorized_task_panel(
                owner_agent,
                scope=scope,
                session_task_id=session_task_id,
                bound_root_id=bound_root_id,
                selected_run_id=str(body.get("selected_run_id") or body.get("run_id") or ""),
                event_after=max(0, _safe_request_int(body.get("event_after"))),
                task_limit=_safe_request_int(body.get("task_limit")) or 8,
                node_limit=_safe_request_int(body.get("node_limit")) or 32,
                projection_only=True,
            )
        else:
            result = read_agent_view(
                owner_agent,
                scope=scope,
                run_id=str(body.get("run_id") or ""),
                after=max(0, _safe_request_int(body.get("event_after"))),
                session_task_id=session_task_id,
                bound_root_id=bound_root_id,
            )
    except AgentControlError as exc:
        _send_agent_control_error(handler, exc)
        return
    handler._send_json(200, result)


# LLM: Guidance accepts ordinary user text only through the exact owner's
# idempotent mailbox service. It cannot fall back to the base Gateway owner.
# 函数用途: 将补充消息排进当前用户会话树内的指定子代理。
def handle_client_agent_guidance(handler, server) -> None:
    body = _read_agent_control_body(handler, server, allow_delegated=False)
    if body is None:
        return
    try:
        owner_agent, scope = _agent_control_context(handler, server, body)
        result = send_agent_guidance(
            owner_agent,
            scope=scope,
            run_id=str(body.get("run_id") or ""),
            message=str(body.get("message") or ""),
            message_id=str(body.get("message_id") or ""),
            session_task_id=str(body.get("session_task_id") or ""),
            bound_root_id=str(body.get("bound_root_id") or ""),
        )
    except AgentControlError as exc:
        _send_agent_control_error(handler, exc)
        return
    handler._send_json(202, result)


# LLM: Reuse authenticated client owner resolution, then the transport-neutral Goal controller; raw thread IDs are not accepted.
# 函数用途: 接收目标查看与明确保存操作，不在 HTTP 线程调用模型或改变权限。
def handle_client_goal(handler, server) -> None:
    from ..conversation.goal_control import execute_agent_goal_control

    body = _read_agent_control_body(
        handler, server, allow_delegated=lambda item: str(item.get("operation") or "view") == "view",
    )
    if body is None:
        return
    try:
        owner_agent, scope = _agent_control_context(handler, server, body)
        result = execute_agent_goal_control(owner_agent, scope=scope, payload=body)
    except AgentControlError as exc:
        _send_agent_control_error(handler, exc)
        return
    handler._send_json(200, result)


# LLM: 原owner解析之后先精确匹配当前前台pending DTO/run/会话/lease；未匹配才沿原后台服务，错误身份不释放waiter。
# 函数用途: 将认证私有TUI前台或原主/子后台审批写回各自原始等待调用。
def handle_client_agent_permission(handler, server) -> None:
    body = _read_agent_control_body(handler, server, allow_delegated=False)
    if body is None:
        return
    if body.get("action") == "renew_consumer":
        _renew_notice_approval_consumer(handler, server, body)
        return
    request = body.get("request")
    decision = body.get("decision")
    if not isinstance(request, dict) or not isinstance(decision, dict):
        handler._send_json(400, {"error": "request and decision are required"})
        return
    try:
        owner_agent, scope = _agent_control_context(handler, server, body)
        if body.get('background_view') is not None:
            from ..conversation.business_access import BusinessError
            from .background_approval_view import resolve_view_permission
            try:
                result = resolve_view_permission(owner_agent, scope, body)
            except (ValueError, PermissionError, BusinessError) as error:
                raise AgentControlError(403 if isinstance(error, PermissionError) else 409, str(getattr(error, 'code', '') or error),
                    '后台会话审批引用已失效或未授权；决定未写入，请重新进入原会话读取当前审批。') from error
        else:
            result = _resolve_foreground_tool_permission(server, scope, body)
        if result is None:
            result = resolve_agent_permission(
                owner_agent,
                scope=scope,
                run_id=str(body.get("run_id") or ""),
                request=request,
                decision=decision,
            )
    except AgentControlError as exc:
        _send_agent_control_error(handler, exc)
        return
    handler._send_json(200, result)


def _renew_notice_approval_consumer(handler, server, body):
    """明确续租当前认证会话接收能力；不接受外来任务或线程标识。"""
    from ..conversation.agent_tool_approval import (
        AGENT_TOOL_APPROVAL_CONSUMER_LEASE_SECONDS,
        _consumer_seen_at,
        renew_agent_tool_approval_consumer,
    )

    idle = {"ok": True, "state": "idle"}
    if any(key in body for key in ("root_task_id", "task_id", "thread_id", "run_id", "decision", "request")):
        handler._send_json(400, {
            "ok": False, "error_code": "APPROVAL_CONSUMER_SCOPE_INVALID", "effect_outcome": "not_started",
            "next_action": "只传 action=renew_consumer 和当前 conversation_id。",
        })
        return
    user_id, channel = _request_channel(handler)
    if channel != "chat":
        handler._send_json(403, {
            "ok": False, "error_code": "APPROVAL_CONSUMER_CHANNEL_DENIED", "effect_outcome": "not_started",
            "next_action": "在原 chat 会话的客户端续接审批。",
        })
        return
    from .request_worker import (
        _resolve_loaded_request_agent_for_owner,
        _resolve_request_agent_for_owner,
    )

    scope = _gateway_control_scope(handler, body, user_id=user_id, channel=channel)
    stage = "not_started"
    state = "idle"
    try:
        owner = resolve_gateway_scope_owner(server.agent, scope)
        # 只为已驻留会话续租；写入阶段按原 owner writer 租约固定同一宿主。
        if _resolve_loaded_request_agent_for_owner(server.agent, owner) is None:
            handler._send_json(200, idle)
            return
        with ExitStack() as leases:
            owner_agent = _resolve_request_agent_for_owner(server.agent, owner, lease_stack=leases)
            store = owner_agent.conversation_store
            thread = _resolve_gateway_notice_thread(store, scope)
            root_id = getattr(thread, "workspace_task_id", "")
            link, error = store.tasks.load_report(root_id) if root_id else (None, None)
            if error:
                raise LookupError("approval consumer root link unavailable")
            if (link is not None and link.thread_id == thread.thread_id and link.status == "active"
                    and thread.owner_id == owner_agent.home_paths.owner_id and owner_agent.home_paths.owner_kind != "group"):
                stage = "unknown"
                lease = renew_agent_tool_approval_consumer(owner_agent, root_task_id=root_id)
                seen_at = _consumer_seen_at(lease.parent, root_id)
                if not seen_at or not 0 <= time.time() - seen_at <= AGENT_TOOL_APPROVAL_CONSUMER_LEASE_SECONDS:
                    raise LookupError("approval consumer lease was not published")
                state = "renewed"
    except GatewayLockDeadlineExpired:
        raise
    except (AgentControlError, OSError, LookupError, AttributeError, RuntimeError, ValueError, TypeError) as exc:
        reason = _gateway_notice_failure_kind(exc, type(exc).__name__)
        handler._send_json(403 if reason in {"permission_denied", "owner_mismatch"} else 503, {
            "ok": False, "error_code": "APPROVAL_CONSUMER_UNAVAILABLE", "reason": reason,
            "effect_outcome": stage, "next_action": "使用同一已认证会话重新续租审批接收能力。",
        })
        return
    handler._send_json(200, {"ok": True, "state": state})


# LLM: pending_tool_approvals owns current owner/session/lease discovery; only its exact validated DTO plus binding.run_id may address the original file waiter.
# 函数用途: 为匹配的前台审批核对有限选项与原截止后写原决定文件；未匹配返回None保留后台链。
def _resolve_foreground_tool_permission(server, scope, body):
    from ..contracts.tool_approval import ToolApprovalDecision, approval_deadline
    from .admin_control_service import pending_tool_approvals
    from .permission_bridge import write_gateway_permission_decision

    for pending in pending_tool_approvals(server.agent, server.paths, scope):
        request = pending.request
        if (body["request"] != request.to_dict()
                or str(body.get("run_id") or "") != request.binding["run_id"]):
            continue
        try:
            decision = ToolApprovalDecision.from_mapping(body["decision"])
            if (decision.permission_id != request.permission_id
                    or time.time() >= approval_deadline(request)
                    or decision.decision not in {option["decision"] for option in request.options} | {"cancelled", "unavailable"}):
                raise ValueError("foreground approval mismatch or expired")
            write_gateway_permission_decision(pending.chunk_path, request, decision)
        except (TypeError, ValueError, OverflowError) as exc:
            raise AgentControlError(409, "AGENT_APPROVAL_MISMATCH", "工具审批身份不匹配或已到期，决定未写入。") from exc
        except OSError as exc:
            raise AgentControlError(503, "AGENT_APPROVAL_UNAVAILABLE", "工具审批暂时无法写回；没有重复批准。") from exc
        return {"ok": True, "run_id": request.binding["run_id"], "permission_id": request.permission_id,
            "decision": decision.decision}
    return None


# LLM: Stop accepts one exact run and opaque operation id after resolving the exact owner. The
# transport returns 202 once the owner-scoped worker is admitted; canonical cancellation remains
# asynchronous so slow projection flushes cannot turn a successful Esc into a false timeout.
# 函数用途: 快速接收当前用户对子代理的停止请求，终态由同一底层取消服务后台收口。
def handle_client_agent_stop(handler, server) -> None:
    body = _read_agent_control_body(handler, server, allow_delegated=False)
    if body is None:
        return
    try:
        owner_agent, scope = _agent_control_context(handler, server, body)
        result = enqueue_agent_stop(
            owner_agent,
            scope=scope,
            run_id=str(body.get("run_id") or ""),
            operation_id=str(body.get("operation_id") or ""),
            session_task_id=str(body.get("session_task_id") or ""),
            bound_root_id=str(body.get("bound_root_id") or ""),
        )
    except AgentControlError as exc:
        _send_agent_control_error(handler, exc)
        return
    handler._send_json(202 if result.get("status") == "accepted" else 200, result)


# LLM: All agent-control endpoints share identical transport validation;
# parsing failure or unavailable service ends the request before scope resolution.
# 函数用途: 读取并校验一条子代理控制 JSON 请求。
def _read_agent_control_body(handler, server, *, allow_delegated=True) -> dict[str, object] | None:
    if require_trusted_source(handler):
        return None
    try:
        body = handler._read_json()
    except json.JSONDecodeError as exc:
        handler._send_json(400, {"error": f"invalid JSON: {exc}"})
        return None
    read_only = _read_http_delegated_scope(handler, body)
    if read_only is None:
        return None
    if read_only and not (allow_delegated(body) if callable(allow_delegated) else allow_delegated):
        _deny_delegated_http_control(handler)
        return None
    if server is None or server.agent is None:
        handler._send_json(500, {"error": "server client service not initialized"})
        return None
    if not _http_conversation_id(body):
        handler._send_json(400, {"error": "conversation_id is required"})
        return None
    return body


# LLM: All delegated-agent HTTP operations must resolve the authenticated owner
# once, then pass that exact Agent and the unchanged scope through view/mutation.
# Resolution failure is fail-closed and can never fall back to server.agent.
# 函数用途: 为查看、插话、审批和停止统一找到当前用户自己的 Agent 与会话作用域。
def _agent_control_context(
    handler,
    server,
    body: dict[str, object],
    *,
    read_only: bool = False,
) -> tuple[object, GatewayControlScope]:
    user_id, channel = _request_channel(handler)
    scope = _gateway_control_scope(
        handler,
        body,
        user_id=user_id,
        channel=channel,
    )
    try:
        selector = resolve_loaded_gateway_scope_agent if read_only else resolve_gateway_scope_agent
        owner_agent = selector(server.agent, scope)
    except GatewayLockDeadlineExpired:
        raise
    except Exception as exc:
        raise AgentControlError(
            503,
            "AGENT_OWNER_UNAVAILABLE",
            "当前用户的子代理状态暂时不可用。",
        ) from exc
    if owner_agent is None:
        raise AgentControlError(
            503,
            "AGENT_OWNER_UNAVAILABLE",
            "当前用户的子代理状态暂时不可用。",
        )
    return owner_agent, scope


# LLM: Integer coercion is used only for display pagination and cannot affect
# run identity, permission, or lifecycle transitions.
# 函数用途: 将过程事件游标安全转换成非负整数。
def _safe_request_int(value: object) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


# LLM: Public control errors expose stable status/code/message fields only;
# nested exceptions and filesystem details never cross HTTP.
# 函数用途: 将子代理控制服务拒绝转换成结构化响应。
def _send_agent_control_error(handler, error: AgentControlError) -> None:
    handler._send_json(
        max(400, int(error.status or 500)),
        {
            "ok": False,
            "error_code": str(error.error_code or "AGENT_CONTROL_FAILED"),
            "error": str(error.message or "agent control failed"),
        },
    )


# LLM: 热/冷共用原异常/结构化错误分类，不解析正文；只有明确权限或owner码可升级为安全拒绝。
# 函数用途: 为通知产生点保留机器可判定的失败种类，未知错误保持原调用阶段的保守分类。
def _gateway_notice_failure_kind(error, default="corrupt_or_unknown"):
    import errno

    if isinstance(error, Mapping):
        values = [error.get("error_code"), error.get("reason_code")]
        number = error.get("errno")
        permission = error.get("error") == "PermissionError"
    else:
        values = [getattr(error, "error_code", None), getattr(error, "reason_code", None)]
        number = error.errno if isinstance(error, OSError) else None
        permission = isinstance(error, PermissionError)
    if "OWNER_MISMATCH" in values:
        return "owner_mismatch"
    if permission or "PERMISSION_DENIED" in values or (type(number) is int and number in {errno.EACCES, errno.EPERM}):
        return "permission_denied"
    return getattr(error, "failure_kind", default)


# LLM: 热/冷通知投影共用只读绑定解析，错误不能和正常无线程混淆；异常附机器分类由调用方输出。
# 函数用途: 读取精确会话线程，遇索引损坏或非法线程明确失败，不创建线程或恢复存储。
def _resolve_gateway_notice_thread(store: object, scope: GatewayControlScope) -> object | None:
    thread, load_error = store.threads.resolve_report(
        channel=str(scope.channel or "").strip(),
        channel_conversation_id=str(scope.conversation_id or "").strip(),
        channel_user_id=str(scope.user_id or "").strip(),
    )
    if load_error is not None:
        error = LookupError("thread index unavailable")
        error.failure_kind = _gateway_notice_failure_kind(load_error, "binding_invalid")
        raise error
    if thread is not None:
        value = getattr(thread, "thread_id", None)
        if not isinstance(value, str) or not value or value != value.strip():
            raise LookupError("thread identity invalid")
    return thread


def _notice_view_errors(messages_ok, activity=None):
    """按已知子视图覆盖报告错误，保留其它已核对结果及游标。"""
    views = [] if messages_ok else ["messages"]
    if activity is not None:
        for view, field in (
            ("active_tasks", "active_task_projection_ok"),
            ("goal", "goal_projection_ok"),
            ("subagents", "subagent_projection_ok"),
            ("task_progress", "task_progress_projection_ok"),
            ("context_usage", "context_usage_projection_ok"),
        ):
            if activity.get(field) is False:
                views.append(view)
    return [_notice_view_error(view, activity) for view in views]


# LLM: 只按 agent_activity 的结构化告警码区分；本地存储目录权限需属主修复时重读无效，须给出修复动作而非重试。
# 函数用途: 生成单个子视图的错误回执，权限待修复的子代理视图使用专属错误码。
def _notice_view_error(view, activity):
    warnings = activity.get("subagent_projection_warnings") if view == "subagents" and activity is not None else None
    if isinstance(warnings, list) and "projection_permission_repair_required" in warnings:
        return {
            "view": view,
            "error_code": "PROJECTION_PERMISSION_REPAIR_REQUIRED",
            "effect_outcome": "not_started",
            "next_action": "本地存储目录对组或其他用户开放；重启 Gateway（写端打开时自动收紧为 0700）后再刷新，修复前子代理列表保持未知。",
        }
    if isinstance(warnings, list) and PROJECTION_TRANSIENT_WARNING in warnings:
        # S1-6（V2-W5）：可重试的瞬态读失败单独分型，带结构化原因；下一步仍是用上次有效游标重读。
        reason = next((item.removeprefix(PROJECTION_REASON_PREFIX) for item in warnings
                       if isinstance(item, str) and item.startswith(PROJECTION_REASON_PREFIX)), "unspecified")
        return {
            "view": view,
            "error_code": "PROJECTION_READ_UNAVAILABLE",
            "effect_outcome": "not_started",
            "retryable": True,
            "failure_kind": "projection_transient",
            "reason": {"reason": reason, "retryable": True},
            "next_action": "使用同一会话和该视图上次有效的游标重读。",
        }
    return {
        "view": view,
        "error_code": "NOTICE_VIEW_UNAVAILABLE",
        "effect_outcome": "not_started",
        "next_action": "使用同一会话和该视图上次有效的游标重读。",
    }


# LLM: 规范线程持有任务候选，每个类型化任务链接负责自己的生命周期。响应从规范run添加有界直属子任务显示投影；
# 通知及投影都不能创建任务状态、授权工作、重试或决定完成。进程流身份和事件序列共同回显，与持久消息字节游标独立。
#   S4-5n：游标重置与等待水位在 notice_pre_read_stamps 内共用一次读前消息源观测；空页缓存的读后复核仍各自重新观测。
# 函数用途: 投影线程身份、正文与执行绑定及独立失败原因；消息页失败不伪报绑定失信，轮询不初始化owner。
def read_gateway_client_notices(
    agent: object,
    *,
    scope: GatewayControlScope,
    after: int,
    paths: GatewayPaths | None = None,
    event_after: int = 0,
    event_stream_id: str = "",
    interactive_approvals: bool = False,
    display: NoticeDisplayCapabilities | None = None,
    cursor_thread_id: str | None = None,
    notice_watch=None,
) -> dict[str, object]:
    """返回当前 thread 的活动投影、后台过程事件与 after 之后的通知。"""
    from ..conversation.store import ConversationStore

    display = display if display is not None else NoticeDisplayCapabilities()
    conversation_id = str(getattr(scope, "conversation_id", "") or "").strip()
    if not conversation_id:
        return _empty_gateway_notice_response(
            after,
            event_after,
            error="conversation_id required",
            binding_state="invalid", failure_kind="binding_invalid",
        )
    try:
        owner_agent = resolve_loaded_gateway_scope_agent(agent, scope)
    except Exception as exc:
        return _empty_gateway_notice_response(
            after,
            event_after,
            error="owner scope unavailable",
            binding_state="invalid", failure_kind=_gateway_notice_failure_kind(exc, "binding_invalid"),
        )
    if owner_agent is None:
        return _read_cold_owner_notice_projection(
            agent,
            scope=scope,
            after=after,
            event_after=event_after,
            event_stream_id=event_stream_id,
            display=display,
            cursor_thread_id=cursor_thread_id,
            notice_watch=notice_watch,
        )
    store = getattr(owner_agent, "conversation_store", None)
    if not isinstance(store, ConversationStore):
        return _empty_gateway_notice_response(
            after,
            event_after,
            error="conversation store unavailable",
            failure_kind="corrupt_or_unknown",
        )
    try:
        thread = _resolve_gateway_notice_thread(store, scope)
    except Exception as exc:
        return _empty_gateway_notice_response(
            after,
            event_after,
            error=f"thread resolve failed: {exc}",
            binding_state="invalid", failure_kind=_gateway_notice_failure_kind(exc, "binding_invalid"),
        )
    if thread is None:
        return _empty_gateway_notice_response(
            after,
            event_after,
            ok=True,
            event_stream_id=event_stream_id,
            agent_activity=ConversationAgentActivity().to_dict(),
        )
    thread_id = str(getattr(thread, "thread_id", "") or "")
    from .idle_notice_page import notice_pre_read_stamps

    # S4-5n：游标重置判定与等待水位共用同一次读前消息源观测（只在本次读取内有效）。
    with notice_pre_read_stamps():
        if reset := _gateway_notice_cursor_reset(store, thread_id, cursor_thread_id, after):
            return reset
        watch = notice_watch(store, thread_id, owner_agent) if notice_watch is not None else None
    permission_requests = _gateway_agent_permission_requests(
        owner_agent,
        thread,
        interactive_approvals=interactive_approvals,
    )
    transcript = read_background_transcript_events(
        owner_agent,
        thread_id=thread_id,
        after=event_after,
        stream_id=event_stream_id,
        observe_stamp=watch.anchor_transcript if watch is not None else None,
    )
    activity = conversation_agent_activity(owner_agent, store, thread_id, display_thread=thread)
    activity_payload = activity.to_dict()
    from .idle_notice_page import read_idle_message_page

    notices, cursor, notices_ok = read_idle_message_page(
        owner_agent, store, thread_id, scope=scope, after=after, display=display,
    )
    payload = {
        "ok": notices_ok,
        "snapshot_ok": notices_ok,
        "view_errors": _notice_view_errors(notices_ok, activity_payload),
        "binding_state": "confirmed",
        "failure_kind": "" if notices_ok else "corrupt_or_unknown",
        "thread_id": thread_id,
        "notices": notices,
        "cursor": cursor,
        "transcript_events": [row for row in transcript["events"] if display.foreground_transcript or not row.get("gateway_request_id")],
        "event_cursor": transcript["cursor"],
        "event_stream_id": transcript["stream_id"],
        "events_truncated": transcript["truncated"],
        "active_task_count": activity.active_task_count,
        "execution_target": execution_target_payload(paths, store, thread_id),
        "agent_activity": activity_payload,
        "agent_permission_requests": permission_requests,
    }
    if not notices_ok:
        payload["error"] = "notices read failed"
    return payload


# LLM: 冷owner保持未加载，但已提交通知不能因Gateway重启丢失。只解析已认证home，检查有限规范存储布局，
# 恢复最新精确通道绑定；不构造Agent/backend/tool。加载前易失活动和审批保持空，回显旧流游标直到新真实流存在。
#   S4-5n：游标重置与等待水位在 notice_pre_read_stamps 内共用一次读前消息源观测。
# 函数用途: 冷用户只读恢复精确线程；owner/索引错误独立拒绝，消息页失败保留可信线程，不拉起Agent。
def _read_cold_owner_notice_projection(
    base_agent: object,
    *,
    scope: GatewayControlScope,
    after: int,
    event_after: int,
    event_stream_id: str,
    display: NoticeDisplayCapabilities,
    cursor_thread_id: str | None = None,
    notice_watch=None,
) -> dict[str, object]:
    from ..conversation.store import ConversationStore
    from ..owner_wake_discovery import existing_conversation_store_roots
    from ..user_space.owner_resolver import resolve_owner_home

    idle_activity = ConversationAgentActivity().to_dict()
    payload = _empty_gateway_notice_response(
        after,
        event_after,
        ok=True,
        event_stream_id=event_stream_id,
        agent_activity=idle_activity,
    )
    payload["owner_state"] = "cold"
    home_paths = getattr(base_agent, "home_paths", None)
    home_root = getattr(home_paths, "root", None)
    if home_root is None:
        payload["ok"] = False
        payload["snapshot_ok"] = False
        payload["binding_state"] = "unavailable"
        payload["failure_kind"] = "corrupt_or_unknown"
        return payload
    try:
        owner = resolve_gateway_scope_owner(base_agent, scope)
        owner_home = resolve_owner_home(home_root, owner).home_dir
    except Exception as exc:
        return _empty_gateway_notice_response(after, event_after, binding_state="invalid",
            failure_kind=_gateway_notice_failure_kind(exc, "binding_invalid"), error="owner scope unavailable")

    candidates: list[tuple[float, str, object, object]] = []
    resolve_failed = False
    resolve_failure_kind = "binding_invalid"
    for store_root in existing_conversation_store_roots(owner_home):
        try:
            store = ConversationStore(store_root, initialize=False)
            thread = _resolve_gateway_notice_thread(store, scope)
        except Exception as exc:
            resolve_failed = True
            kind = _gateway_notice_failure_kind(exc, "binding_invalid")
            if resolve_failure_kind not in {"permission_denied", "owner_mismatch"}:
                resolve_failure_kind = kind
            continue
        if thread is None:
            continue
        candidates.append(
            (
                float(getattr(thread, "updated_at", 0.0) or 0.0),
                str(store_root),
                store,
                thread,
            )
        )
    if resolve_failed:
        payload["ok"] = False
        payload["snapshot_ok"] = False
        payload["binding_state"] = "invalid"
        payload["failure_kind"] = resolve_failure_kind
        payload["error"] = "thread resolve failed"
        return payload
    if not candidates:
        return payload

    _updated_at, _root_key, store, thread = max(candidates, key=lambda item: item[:2])
    thread_id = str(getattr(thread, "thread_id", "") or "").strip()
    from .idle_notice_page import notice_pre_read_stamps

    # S4-5n：与热 owner 路径相同，游标重置判定与等待水位共用一次读前消息源观测。
    with notice_pre_read_stamps():
        if reset := _gateway_notice_cursor_reset(store, thread_id, cursor_thread_id, after):
            return reset
        if notice_watch is not None:
            notice_watch(store, thread_id, None)
    payload["thread_id"] = thread_id
    payload["binding_state"] = "confirmed"
    from .idle_notice_page import read_idle_message_page

    notices, cursor, notices_ok = read_idle_message_page(
        base_agent, store, thread_id, scope=scope, after=after, display=display,
    )
    if not notices_ok:
        payload["ok"] = False
        payload["snapshot_ok"] = False
        payload["failure_kind"] = "corrupt_or_unknown"
        payload["error"] = "notices read failed"
        payload["view_errors"] = _notice_view_errors(False)
        return payload
    payload["notices"] = notices
    payload["cursor"] = cursor
    return payload


# LLM: 游标重置只在已鉴权线程与已核实消息源尺寸之上判定，返回稳定的重置响应形状。
# 函数用途: 需要重置游标时返回重置响应，否则返回 None。
def _gateway_notice_cursor_reset(store, thread_id, cursor_thread_id, after):
    from .idle_notice_page import notice_cursor_reset

    reason = notice_cursor_reset(store, thread_id, cursor_thread_id, after)
    if not reason:
        return None
    return {
        **_empty_gateway_notice_response(0, 0, ok=True, binding_state="confirmed"),
        "thread_id": thread_id,
        "cursor_reset": True,
        "cursor_reset_reason": reason,
    }


# LLM: 空或失败快照共享稳定传输形状，客户端无需猜测缺失审批及活动字段；空投影回显进程游标，不声明新流或创建任务状态。
# 函数用途: 构造无线程或失败快照，保留独立机器原因，未知旧错误不得假装是正常空绑定。
def _empty_gateway_notice_response(
    after: int,
    event_after: int,
    *,
    ok: bool = False,
    event_stream_id: str = "",
    error: str = "",
    agent_activity: Mapping[str, object] | None = None,
    binding_state: str | None = None,
    failure_kind: str | None = None,
) -> dict[str, object]:
    payload: dict[str, object] = {
        "ok": bool(ok),
        "snapshot_ok": bool(ok),
        "view_errors": [],
        "binding_state": binding_state if binding_state is not None else "empty" if ok else "unavailable",
        "failure_kind": failure_kind if failure_kind is not None else "" if ok else "corrupt_or_unknown",
        "thread_id": "",
        "notices": [],
        "cursor": after,
        "transcript_events": [],
        "event_cursor": max(0, int(event_after or 0)),
        "event_stream_id": event_stream_id,
        "events_truncated": False,
        "active_task_count": 0,
        "execution_target": None,
        "agent_permission_requests": [],
    }
    if error:
        payload["error"] = error
    if agent_activity is not None:
        payload["agent_activity"] = dict(agent_activity)
    return payload


# 显式声明工具审批能力只选择本页子视图；租约由原审批写路由单独续接。
def _gateway_agent_permission_requests(
    agent: object,
    thread: object,
    *,
    interactive_approvals: bool,
) -> list[dict[str, object]]:
    if not interactive_approvals:
        return []
    root_task_id = str(getattr(thread, "workspace_task_id", "") or "").strip()
    if not root_task_id:
        return []
    from ..conversation.agent_tool_approval import list_pending_agent_tool_approvals

    try:
        return list_pending_agent_tool_approvals(
            agent,
            root_task_id=root_task_id,
        )
    except (FileNotFoundError, OSError, RuntimeError, TypeError, ValueError):
        return []




# LLM: 原凭据/scope先行；正count只将search/remember接真实C资源，source首native/完整退出先于安全HTTP投影；recent/unknown/Count0原路径保持，不造readiness或Agent fallback。
# 函数用途: 从实际C原scope搜索或显式保存当前owner记忆，其它操作保持原只读与业务合同。
def handle_client_memory(handler, server) -> None:
    if require_trusted_source(handler):
        return
    if server is None or (server.agent is None and getattr(server, "control_plane", None) is None
            and getattr(server, "drain_runtime", None) is None):
        handler._send_json(500, {"error": "server client service not initialized"})
        return
    try:
        body = handler._read_json()
    except json.JSONDecodeError as exc:
        handler._send_json(400, {"error": f"invalid JSON: {exc}"})
        return
    if not isinstance(body, dict):
        handler._send_json(400, {"ok": False, "message": "记忆请求的 JSON 根须为对象。"})
        return
    with native_control_scope(handler, body, lambda: str(body.get("operation") or "").strip().lower() in {"recent", "search"}) as allowed:
        if not allowed:
            return
        user_id, channel = _request_channel(handler)
        if not _http_conversation_id(body):
            handler._send_json(400, {"error": "conversation_id is required"})
            return
        if (getattr(server, "control_plane", None) is not None
                or getattr(server, "drain_runtime", None) is not None):
            operation = str(body.get("operation") or "").strip().lower()
            if (getattr(getattr(server, "control_plane", None), "worker_count", 0) > 0
                    and operation in {"search", "remember"}):
                from .client_service import GatewayClientMemoryResult
                from .coordinator_client_memory import execute_coordinator_client_memory

                try:
                    result = execute_coordinator_client_memory(handler, server, body)
                except GatewayLockDeadlineExpired:
                    raise
                except Exception as exc:  # noqa: BLE001 已完整退出原source后才沿原HTTP安全错误投影
                    result = GatewayClientMemoryResult(operation, False, error_code=type(exc).__name__)
            else:
                result = _read_coordinator_client_memory(
                    server, _gateway_control_scope(handler, body, user_id=user_id, channel=channel),
                    operation=str(body.get("operation") or ""), limit=_request_limit(body, default=5),
                    include_status=body.get("include_status") is True,
                )
        else:
            result = execute_gateway_client_memory(
                server.agent,
                scope=_gateway_control_scope(
                    handler,
                    body,
                    user_id=user_id,
                    channel=channel,
                ),
                operation=str(body.get("operation") or ""),
                query=str(body.get("query") or ""),
                content=str(body.get("content") or ""),
                kind=str(body.get("kind") or "fact"),
                limit=_request_limit(body, default=5),
                include_status=body.get("include_status") is True,
            )
        handler._send_json(200, result.to_dict())


# LLM: 只消费本次原HTTP control/runtime/paths/lease，读前后重核；原scope/owner与memory_path resolver唯一，配置不签权，不建foreign Agent/owner/索引。
# 函数用途: 为C仅读本owner已有正式记忆，search/remember返回结构化未就绪；错误只公开安全类型。
def _read_coordinator_client_memory(server, scope, *, operation, limit, include_status=False):
    from ..user_space.home_layout import home_paths
    from ..user_space.owner_resolver import home_paths_with_owner, resolve_owner_home
    from ..user_space.runtime_paths import resolve_runtime_paths_for_agent
    from .client_service import GatewayClientMemoryResult, read_gateway_client_memory_from_path
    from .control_plane import GatewayControlPlane
    from .control_service import _scope_request_payload
    from .multiprocess_http_transport import require_http_transport
    from .request_worker import _resolve_request_owner_from_config

    normalized = str(operation or "").strip().lower()
    try:
        control, runtime, paths = server.control_plane, server.drain_runtime, server.paths
        if type(control) is not GatewayControlPlane:
            raise ValueError("http_original_control_required")
        require_http_transport(runtime, control=control, paths=paths)
        if normalized not in {"recent", "search", "remember"}:
            result = GatewayClientMemoryResult(normalized, False, error_code="UNSUPPORTED_OPERATION")
        elif normalized != "recent":
            result = GatewayClientMemoryResult(normalized, False, error_code="COORDINATOR_BUSINESS_NOT_READY")
        else:
            owner = _resolve_request_owner_from_config(control.config, _scope_request_payload(scope), control.home_root)
            base_home = home_paths(control.home_root)
            scoped_home = home_paths_with_owner(base_home, resolve_owner_home(control.home_root, owner))
            path = resolve_runtime_paths_for_agent(control.config, scoped_home.owner_home_dir, scoped_home).paths["memory_path"]
            status = _coordinator_extraction_status(control.config, scoped_home) if include_status else None
            result = read_gateway_client_memory_from_path(path, limit=limit, status=status)
        if server.control_plane is not control or server.drain_runtime is not runtime or server.paths is not paths:
            raise ValueError("http_original_control_required")
        require_http_transport(runtime, control=control, paths=paths)
        return result
    except GatewayLockDeadlineExpired:
        raise
    except Exception as exc:  # noqa: BLE001 不输出记忆、路径或异常正文，Count0原错误策略不变
        return GatewayClientMemoryResult(normalized, False, error_code=type(exc).__name__)


# LLM: C 没有 owner Agent：总闸读该 owner 的有效策略，档案按部署配置 + 该 owner 模型目录解析；不建后端、不读记忆正文。
#   冷却表是本进程的，后台整理若跑在别的进程，这里看不到那边的冷却。
# 函数用途: 为协调器 recent 回执给出该 owner 的后台记忆提取状态。
def _coordinator_extraction_status(config, scoped_home):
    from types import SimpleNamespace

    from ..user_space.owner_policy import resolve_effective_owner_policy
    from .client_service import owner_extraction_status

    policy = resolve_effective_owner_policy(scoped_home)
    return owner_extraction_status(SimpleNamespace(home_paths=scoped_home, config=config),
                                   memory_enabled=bool(policy.memory_enabled))


# LLM: 历史先守原认证/scope/游标；C control/runtime任一存在都进原只读leaf，缺失/坏/撤权来源不得回退base或foreign Agent；两者None的Count0原wrapper保持。
# 函数用途: 为冷/健康C读取同owner/actor原分页，拒绝复制/失活来源且不构造foreign写者，不扩其他client权限。
def handle_client_history(handler, server) -> None:
    if require_trusted_source(handler):
        return
    if server is None or (server.agent is None and getattr(server, "control_plane", None) is None):
        handler._send_json(500, {"error": "server client service not initialized"})
        return
    try:
        body = handler._read_json()
    except json.JSONDecodeError as exc:
        handler._send_json(400, {"error": f"invalid JSON: {exc}"})
        return
    user_id, channel = _request_channel(handler)
    if body.get("operation") == "list":
        from .client_session_list import handle_client_session_list

        handle_client_session_list(handler, server, body, user_id=user_id, channel=channel)
        return
    if not _http_conversation_id(body):
        handler._send_json(400, {"error": "conversation_id is required"})
        return
    before = body.get("before_message_cursor")
    if before is not None and (isinstance(before, bool) or not isinstance(before, int) or before < 0):
        handler._send_json(400, {"error": "invalid history cursor"})
        return
    scope = _gateway_control_scope(handler, body, user_id=user_id, channel=channel)
    if "target_thread_id" in body:
        from .client_session_list import handle_client_history_by_thread

        handle_client_history_by_thread(handler, server, body, scope, before=before)
        return
    if (getattr(server, "control_plane", None) is not None
            or getattr(server, "drain_runtime", None) is not None):
        result = _read_coordinator_client_history(
            server, scope, max_turns=_request_limit(body, default=20), before=before,
        )
    else:
        result = read_gateway_client_history(
            server.agent, scope=scope, max_turns=_request_limit(body, default=20), before_message_cursor=before,
        )
        # 只有显式成功且带线程身份的结果才补充活动投影；精简结果仍按原合同序列化。
        if getattr(result, "ok", False) and getattr(result, "thread_id", ""):
            from .client_inflight_projection import client_inflight_projection

            result = replace(result, **client_inflight_projection(server, scope, result.thread_id))
    handler._send_json(200, result.to_dict())


# LLM: 只消费原HTTP runtime/control/paths/lease，读前后均复核；config和canonical home不授写权，也不借替代C继续返回正文。
#   foreign只清空原runtime解析器列出的覆盖字段，与原Agent wrapper一致；不猜目录、不建Agent/池/线程/索引。
# 函数用途: 为冷C按原认证scope打开已有owner历史，任何读取或来源错误仍返回原安全load_errors。
def _read_coordinator_client_history(server, scope, *, max_turns, before):
    from dataclasses import replace

    from ..user_space.home_layout import home_paths
    from ..user_space.owner_resolver import (
        home_paths_with_owner,
        owner_identity_from_config,
        resolve_owner_home,
    )
    from ..user_space.runtime_paths import resolve_runtime_paths_for_agent
    from .client_service import (
        GatewayClientHistoryResult,
        _safe_load_error,
        read_gateway_client_history_from_store,
    )
    from .control_plane import GatewayControlPlane
    from .control_service import _scope_request_payload
    from .multiprocess_http_transport import require_http_transport
    from .owner_conversation_store import owner_conversation_store_from_config
    from .request_worker import _resolve_request_owner_from_config

    try:
        control, runtime, paths = server.control_plane, server.drain_runtime, server.paths
        if type(control) is not GatewayControlPlane:
            raise ValueError("http_original_control_required")
        require_http_transport(runtime, control=control, paths=paths)
        owner = _resolve_request_owner_from_config(control.config, _scope_request_payload(scope), control.home_root)
        base_home = home_paths(control.home_root)
        scoped_home = home_paths_with_owner(base_home, resolve_owner_home(control.home_root, owner))
        config = control.config
        if owner != owner_identity_from_config(config):
            fields = resolve_runtime_paths_for_agent(config, base_home.owner_home_dir, base_home).paths
            config = replace(config, **{name: "" for name in fields if hasattr(config, name)})
        store = owner_conversation_store_from_config(config, scoped_home, initialize=False)
        result = read_gateway_client_history_from_store(
            store, scope=scope, max_turns=max_turns, before_message_cursor=before,
        )
        if result.ok and result.thread_id:
            from .client_inflight_projection import client_inflight_projection

            # 新发现信息与正文共用下面的来源末门；读到一半关闭时整页一并丢弃。
            result = replace(result, **client_inflight_projection(server, scope, result.thread_id))
        if (server.control_plane is not control or server.drain_runtime is not runtime or server.paths is not paths):
            raise ValueError("http_original_control_required")
        require_http_transport(runtime, control=control, paths=paths)
        return result
    except GatewayLockDeadlineExpired:
        raise
    except Exception as exc:  # noqa: BLE001 历史读取只公开固定错误类别，不泄露路径或异常原文
        return GatewayClientHistoryResult(False, load_errors=(_safe_load_error(exc),))


# LLM: 前端数量只作为资源上限，非法值不能变成无限查询或改变 owner 路由。
# 函数用途: 从 HTTP JSON 中读取有界正整数条数。
def _request_limit(body: dict[str, Any], *, default: int) -> int:
    try:
        return max(1, min(200, int(body.get("limit") or default)))
    except (TypeError, ValueError):
        return default


# LLM: 身份由认证中间件决定；workspace 原样进入版本化控制回执，具体路径由命令服务共用权限门校验。
# 函数用途: 投影 HTTP 控制作用域，保留显式非法目录输入以返回错误，不静默改为默认目录。
def _gateway_control_scope(
    handler,
    body: dict,
    *,
    user_id: str,
    channel: str,
    turn_stop: bool = False,
) -> GatewayControlScope:
    permission_user_id, permission = _request_identity(handler)
    if getattr(handler, "_auth_middleware", None) is None:
        user_id = str(body.get("user_id") or user_id).strip()
        channel = str(body.get("channel") or channel).strip()
    metadata = body.get("metadata")
    metadata = metadata if isinstance(metadata, dict) else {}
    reserved_stop = {"stop_scope", "target_thread_id", "target_thread_ids", "selected_stop_thread_id",
                     "include_unbound_stop_turns", "unbound_stop_thread_id", "pending_stop_exact_requeue"}
    allowed_stop = {"stop_scope", "target_thread_id"} if turn_stop else set()
    metadata = {key: value for key, value in metadata.items() if key not in reserved_stop - allowed_stop}
    # 展示权限来自本次认证事实，覆盖外部同名字段；后续投影不再访问认证服务。
    metadata = {**metadata, "host_path_display": "full" if host_paths_visible_to_viewer(
        channel, can_access_all_users=permission is None or permission.can_access_all_users,
        chat_type=(getattr(handler, "headers", {}) or {}).get("X-Channel-Chat-Type", "")) else "basename"}
    return GatewayControlScope(
        user_id=user_id,
        channel=channel,
        conversation_id=_http_conversation_id(body),
        metadata=dict(metadata),
        workspace=(body.get("workspace") if body.get("workspace") is not None else {})
        if "workspace" in body else None,
        all_user_access=(
            permission is None
            or bool(getattr(permission, "can_access_all_users", False))
        )
        and permission_user_id == user_id,
    )


# LLM: HTTP ingress preserves typed conversation, workspace and execution options without
# validating host paths here; the shared worker gate is the one filesystem authority.
# 函数用途: 将 HTTP 请求整理成和文件队列客户端一致的 Gateway ask 载荷。
def _build_ask_request(context: _AskRequestContext) -> dict:
    from .request_context import GATEWAY_DELEGATED_SCOPE_KEY, gateway_delegated_read_only

    raw_metadata = context.body.get("metadata")
    metadata = dict(raw_metadata) if isinstance(raw_metadata, dict) else {}
    metadata.pop(GATEWAY_DELEGATED_SCOPE_KEY, None)
    if gateway_delegated_read_only(context.body):
        metadata[GATEWAY_DELEGATED_SCOPE_KEY] = {"mode": "read_only"}
    metadata["user_id"] = context.user_id
    metadata["channel"] = context.channel
    metadata["host_path_display"] = "full" if context.preserve_host_paths else "basename"
    payload = {
        "id": context.request_id,
        "request_id": context.request_id,
        "kind": "ask",
        "goal": context.goal,
        "metadata": metadata,
        "priority": "interactive",
        "source": f"http:{context.channel}",
        "submitted_at": time.time(),
        # 进队时刻(§6-A 排队等待直方图的起点):/ask 直写 inbox 不经 write_gateway_request,
        # 曾缺此字段致 queue_wait 探针在 HTTP 主路径恒 0 样本(压测实锤)。
        "created_at": time.time(),
        "user_id": context.user_id,
        "conversation": _http_conversation_payload(context),
    }
    if (queued_ms := lane_queue_ms.get()) is not None:
        payload["lane_queue_ms"] = queued_ms
    if "verbose_level" in context.body:
        payload["verbose_level"] = context.body["verbose_level"]
    system_task = context.body.get("system_task")
    if isinstance(system_task, dict):
        payload["system_task"] = dict(system_task)
    if "workspace" in context.body:
        raw_workspace = context.body.get("workspace")
        payload["workspace"] = (
            dict(raw_workspace)
            if isinstance(raw_workspace, dict)
            else {"invalid_payload_type": type(raw_workspace).__name__}
        )
    if _ask_body_has_execution_options(context.body):
        payload.update(GatewayAskExecutionOptions.from_payload(context.body).to_payload())
    return payload


# LLM: Legacy HTTP/IM callers may omit all execution options, but once any option is supplied the
# complete normalized snapshot is persisted so active-to-queued fallback cannot depend on defaults
# from a later process.
# 函数用途: 判断 `/ask` 是否显式携带执行选项或媒体 refs；引用仍须经过 owner 校验。
def _ask_body_has_execution_options(body: dict[str, Any]) -> bool:
    return any(
        key in body
        for key in (
            "inject",
            "prompt_files",
            "input_media",
            "save",
            "include_prompt",
            "resume_context",
            "client_capabilities",
        )
    )


# LLM: 身份公式只调用唯一http_input_identity；queue进入内容摘要防同ID切意图，省略/auto保持原摘要字节和重放合同。
# LLM: Stable request identity uses authenticated scope plus the opaque client message id. The
# separate input digest includes canonical content, so reusing that id for other input fails closed.
# 函数用途: 为可重试普通消息生成固定 Gateway 请求 ID 和服务端计算的内容指纹。
def _http_idempotent_request_identity(
    body: dict,
    *,
    goal: str,
    user_id: str,
    channel: str,
) -> tuple[str, str]:
    metadata = body.get("metadata")
    metadata = dict(metadata) if isinstance(metadata, dict) else {}
    message_id = str(metadata.get("message_id") or "").strip()
    if not message_id:
        return "", ""
    conversation_id = _http_conversation_id(body)
    request_id, identity = http_input_identity(user_id=user_id, channel=channel,
        conversation_id=conversation_id, message_id=message_id)
    canonical_metadata = {
        key: value
        for key, value in metadata.items()
        if key != "client_input_digest"
    }
    canonical_input = {
        **identity,
        "goal": str(goal or ""),
        "metadata": canonical_metadata,
        "system_task": body.get("system_task") if isinstance(body.get("system_task"), dict) else {},
        "workspace": body.get("workspace") if isinstance(body.get("workspace"), dict) else {},
        "execution_options": GatewayAskExecutionOptions.from_payload(body).to_payload(include_chunk_replay=False),
    }
    if "delegated_scope" in body:
        canonical_input["delegated_scope"] = body["delegated_scope"]
    # 省略/auto保原digest字节；显式queue绑定同ID语义，重放不能切换为活动插话。
    if body.get("delivery_intent", "auto") != "auto":
        canonical_input["delivery_intent"] = body["delivery_intent"]
    # 显式档位也是幂等输入的一部分；省略时保留旧摘要字节。
    if "verbose_level" in body:
        canonical_input["verbose_level"] = body["verbose_level"]
    input_json = json.dumps(
        canonical_input,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return request_id, hashlib.sha256(input_json.encode("utf-8")).hexdigest()


# LLM: 会话投影只来自原HTTP认证/请求上下文，不创建canonical线程或替代owner解析。
# 函数用途: 将一次提交的通道和显示会话字段交给原会话绑定链路。
def _http_conversation_payload(context: _AskRequestContext) -> dict:
    conversation_id = _http_conversation_id(context.body)
    return {
        "channel": str(context.channel or "http"),
        "channel_conversation_id": conversation_id,
        "channel_user_id": str(context.user_id or "anonymous"),
        "canonical_user_id": str(context.user_id or "anonymous"),
    }


# LLM: 沿既有字段优先级获取显示会话标识，default仅为原协议默认名，不证明canonical线程身份。
# 函数用途: 统一读取请求正文或metadata中的显示会话编号。
def _http_conversation_id(body: dict) -> str:
    if value := _first_conversation_id(body):
        return value
    metadata = body.get("metadata")
    if isinstance(metadata, dict):
        return _first_conversation_id(metadata) or "default"
    return "default"


# LLM: 只实现现有HTTP字段适配，不从标识或正文推出owner和权限；修改同步会话兼容测试。
# 函数用途: 按固定协议顺序取首个非空显示会话字段。
def _first_conversation_id(payload: dict) -> str:
    for key in ("conversation_id", "session_id", "thread_id", "channel_conversation_id"):
        value = str(payload.get(key) or "").strip()
        if value:
            return value
    return ""


# LLM: HTTP shutdown is admin-only and must target the PID generation currently recorded by this
# Gateway. A presence-only file can poison the next service-manager restart and is forbidden.
# 函数用途: 接收本机管理员停止请求，并把它精确投递给当前 Gateway 进程。
def handle_stop(handler, server) -> None:
    if require_admin_handler(handler):
        return  # 停网关需管理员:已发 403(鉴权未接线时返回 False,回环本机请求放行)
    headers = getattr(handler, "headers", None) or {}
    if headers.get("Content-Length") not in (None, "", "0"):
        try:
            body = handler._read_json()
        except (ValueError, TypeError):
            handler._send_json(400, {"ok": False, "error_code": "INVALID_ARGUMENTS",
                                     "effect_outcome": "not_started", "message": "停止请求正文无法解析。"})
            return
        if not isinstance(body, dict):
            handler._send_json(400, {"ok": False, "error_code": "INVALID_ARGUMENTS",
                                     "effect_outcome": "not_started", "message": "停止请求正文须为空或为对象。"})
            return
        if _deny_scoped_mutation(handler, body):
            return
    if server is None:
        handler._send_json(500, {"error": "server not initialized"})
        return
    server.paths.root.mkdir(parents=True, exist_ok=True)
    pid = get_running_pid(server.paths.pid, cleanup_stale=False)
    payload = write_targeted_gateway_stop_request(
        server.paths.pid,
        server.paths.stop_request,
        reason="http stop request",
        target_pid=pid,
        source="gateway_http",
    )
    if payload is None:
        handler._send_json(409, {"error": "gateway process identity unavailable"})
        return
    handler._send_json(200, {"status": "stopping"})


# LLM: 必须先经过原管理员认证，响应只投影既有跨通道绑定，不创建会话或执行任务。
# 函数用途: 返回指定会话的已绑定通道和主通道信息。
def handle_session_channels(handler, server) -> None:
    from ..auth.middleware import require_admin_handler

    if require_admin_handler(handler):
        return
    parts = handler.path.split("/")
    if len(parts) < 4:
        handler._send_json(400, {"error": "invalid path"})
        return
    if server is None or server.cross_channel is None:
        handler._send_json(500, {"error": "cross channel not initialized"})
        return
    session_id = parts[2]
    bound = server.cross_channel.get_bound_sessions(session_id)
    primary = server.cross_channel.get_primary_channel(session_id)
    handler._send_json(200, {"session_id": session_id, "bound_channels": bound, "primary_channel": primary})


# LLM: 管理员认证和原body检查先于跨通道绑定写入，不能从请求正文或展示字段授予权限。
# 函数用途: 将经授权的通道绑定请求交给原cross_channel服务并回传结果。
def handle_session_bind(handler, server) -> None:
    from ..auth.middleware import require_admin_handler

    if require_admin_handler(handler):
        return
    parts = handler.path.split("/")
    if len(parts) < 4:
        handler._send_json(400, {"error": "invalid path"})
        return
    body = _read_bind_body(handler)
    if body is None:
        return
    if _deny_scoped_mutation(handler, body):
        return
    if not body.get("channel"):
        handler._send_json(400, {"error": "channel is required"})
        return
    if server is None or server.cross_channel is None:
        handler._send_json(500, {"error": "cross channel not initialized"})
        return
    session_id = parts[2]
    success = server.cross_channel.bind_session(session_id, body["channel"], body.get("user_id", "admin"))
    handler._send_json(200, {"success": success, "session_id": session_id, "channel": body["channel"]})


# LLM: 只解析原JSON请求，坏JSON发送原400响应后终止该绑定链路，不修复或猜测参数。
# 函数用途: 读取跨通道绑定正文并统一处理JSON格式错误。
def _read_bind_body(handler) -> dict | None:
    try:
        return handler._read_json()
    except json.JSONDecodeError as exc:
        handler._send_json(400, {"error": f"invalid JSON: {exc}"})
        return None


# LLM: 摘要只在原管理员认证与查询服务就绪后读取，不用展示结果改变权限、任务或生命周期。
# 函数用途: 向管理员返回现有查询服务提供的运行摘要，缺服务明确返回错误。
def handle_admin_summary(handler, server) -> None:
    from ..auth.middleware import require_admin_handler

    if require_admin_handler(handler):
        return
    if server is None or server.admin_query is None:
        handler._send_json(500, {"error": "admin query not initialized"})
        return
    summary = server.admin_query.format_admin_summary("admin")
    handler._send_json(200, {"summary": summary})
