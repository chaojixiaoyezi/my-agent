# LLM: 本模块只运输原认证Gateway合同，不构造业务Agent；通知以机器状态区分快照失败与绑定拒绝，不能解析文案。
# 模块用途: 提供轻量聊天客户端和原HTTP读写运输；凭据、控制DTO、游标和owner来源保持宿主权威。
from __future__ import annotations

import json
import urllib.error
import urllib.request
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from time import monotonic

from ..agent.gateway_parts.client_credentials import (
    GatewayClientCredentials,
    gateway_client_credentials,
)
from ..agent.gateway_parts.request_client import (
    GatewayAskExecutionOptions,
    gateway_request_workspace_payload,
)
from ..agent.settings import AgentConfig, load_config
from ..agent.settings.services.runtime_config_env import apply_runtime_config_environment
from ..agent.user_space.home_layout import home_paths
from ..agent.user_space.home_root import configured_home_root
from ..agent.user_space.owner_resolver import (
    OwnerIdentity,
    home_paths_with_owner,
    owner_identity_from_config,
    resolve_owner_home,
)
from ..agent.user_space.runtime_paths import (
    apply_runtime_paths_to_config,
    resolve_runtime_paths_for_agent,
)
from .workspace_resolution import (
    config_with_owner_permission_mode,
    explicit_workspace_roots,
    owner_home_workspace_root,
    resolve_workspace_roots,
    validate_requested_workspace_roots,
)

# Gateway 客户端套接字操作允许采用的最小超时值。
_MIN_GATEWAY_SOCKET_TIMEOUT_SECONDS = 0.1

# LLM: Gateway HTTP 在原身份头加 G3 唯一凭据，读取失败按 G2b 开关分流——开关关（默认）降级不带凭据发送并记一次
#   warning，开关开才抛 G1 码；TUI 启动（make_gateway_chat_client）按同一开关预检一次，开关开且不可用即拒绝启动；
#   凭据不写日志、环境或可见状态。
# Gateway chat clients need config, owner-scoped paths, and UI metadata—not a model backend,
# tool registry, scheduler, memory curator, or subagent runtime. Every operation stays on an
# explicit Gateway HTTP/file contract; this process must never promote itself to SimpleAgent.
# 后台易失游标必须携带服务端流身份；canonical 消息位置与模型上下文独立于重连。
# 模块用途: 为 Gateway TUI 构造始终轻量的客户端；聊天、记忆、历史和生命周期都交给已经
# 运行的 Gateway，不在终端进程重复初始化完整智能体。
# G3 的秘密只在现有身份头构造时读取；开关开时失败在网络前抛 G1 原因码，开关关时降级为不带凭据传输（G2a 计数）。


# LLM: Transport delivery is deliberately tri-state. UNKNOWN is never false/rejected because the
# Gateway may have committed the same client id after the HTTP response path was lost.
# UNCONFIRMED is the server's terminal_unknown receipt: still not rejected (never resend), but final,
# so the client stops reconciling and shows the unconfirmed outcome.
# 类用途: 表示活动回合补充消息已接收、明确拒绝、仍需对账，或已最终定为未获确认。
class ActiveTurnInputDelivery(str, Enum):
    ACCEPTED = "accepted"
    QUEUED = "queued"
    REJECTED = "rejected"
    PAYLOAD_TOO_LARGE = "payload_too_large"
    CONFLICT = "conflict"
    UNKNOWN = "unknown"
    UNCONFIRMED = "unconfirmed"


# LLM: The client must retain the server's canonical queued request id; a bare enum cannot attach
# the TUI worker after active-turn fallback without submitting the same message again.
# 类用途: 返回普通输入最终进入当前回合、下一轮队列或仍待确认，并携带真实请求 ID。
@dataclass(frozen=True)
class ActiveTurnInputResult:
    delivery: ActiveTurnInputDelivery
    request_id: str = ""
    disposition: str = ""
    # LLM: 只承载服务端返回的结构化原因码（如 LOCAL_CREDENTIAL_REQUIRED）；UI 按它挑提示文案，不解析 message。
    reason_code: str = ""
    # LLM: 由状态码决定的结构化"这次是鉴权拒绝"标志（401/403，以及带码 404）。UI 按它分流到
    #   鉴权专用提示，不按 reason_code 是否为空分流——不带码的 401/403 同样是鉴权拒绝，只是文案用通用的。
    auth_denied: bool = False
    payload_limit_bytes: int | None = None


# LLM: G2b 拒绝的结构化判据只有响应体里的 error_code 字段；缺失或类型不对时留空，由 UI 用通用鉴权文案兜底。
# 函数用途: 从 Gateway 拒绝响应体里取机器可读原因码。
def _gateway_denial_reason_code(body: object) -> str:
    if not isinstance(body, dict):
        return ""
    raw = body.get("error_code")
    return str(raw).strip() if isinstance(raw, str) else ""


# LLM: Identity projection is a pure transport helper shared by HTTP headers and JSON bodies.
# It must use only the typed owner identity and never infer an owner from a conversation id.
# 函数用途: 把当前 TUI 的 owner 身份转换成单 Gateway 使用的用户、通道和群聊字段。
def _gateway_request_identity(owner_identity: OwnerIdentity) -> dict[str, str]:
    if owner_identity == OwnerIdentity.local_main():
        user_id, channel = "local-agent", "chat"
    else:
        user_id, channel = str(owner_identity.owner_id), str(owner_identity.provider)
    identity = {"user_id": user_id, "channel": channel}
    if owner_identity.owner_kind == "group":
        identity.update(
            {
                "channel_chat_type": "group",
                "channel_chat_id": str(owner_identity.owner_id),
            }
        )
    return identity


# LLM: 身份与正文沿同一投影；凭据在此唯一身份头入口附加，配置 token 优先；读取失败时开关开不发请求、
#   开关关降级省略凭据头。
# 函数用途: 生成当前用户访问本机 Gateway 的身份、会话和唯一凭据头，不写日志或环境。
def _gateway_headers(
    owner_identity: OwnerIdentity,
    *,
    json_body: bool = False,
    conversation_id: str = "",
    credentials: GatewayClientCredentials,
) -> dict[str, str]:
    identity = _gateway_request_identity(owner_identity)
    headers = {
        "X-User-Id": identity["user_id"],
        "X-Channel": identity["channel"],
    }
    if identity.get("channel_chat_type") == "group":
        headers.update(
            {
                "X-Channel-Chat-Type": "group",
                "X-Channel-Chat-Id": identity["channel_chat_id"],
            }
        )
    selected_conversation = str(conversation_id or "").strip()
    if selected_conversation:
        headers["X-Conversation-Id"] = selected_conversation
    if json_body:
        headers["Content-Type"] = "application/json"
    headers.update(credentials.headers())
    return headers


# LLM: Body identity mirrors authenticated headers; caller payloads are copied and group metadata
# is extended without mutating the original mapping.
# 函数用途: 给请求正文补上当前用户身份，避免不同 TUI 都退化成 local-agent。
def _with_client_identity(
    owner_identity: OwnerIdentity,
    payload: dict[str, object],
) -> dict[str, object]:
    identity = _gateway_request_identity(owner_identity)
    normalized = dict(payload)
    normalized.update({"user_id": identity["user_id"], "channel": identity["channel"]})
    if identity.get("channel_chat_type") == "group":
        raw_metadata = normalized.get("metadata")
        metadata = dict(raw_metadata) if isinstance(raw_metadata, dict) else {}
        metadata.update(
            {
                "channel_chat_type": "group",
                "channel_chat_id": identity["channel_chat_id"],
            }
        )
        normalized["metadata"] = metadata
    return normalized


# LLM: 薄客户端标记不授权服务端操作；HTTP 沿原身份入口带宿主凭据，读取失败按 G2b 开关降级或拒绝，
#   不初始化第二份 Agent。
# 类用途: 保存界面配置和路径，通过带凭据的原 Gateway 请求完成操作；秘密不进入可见状态。
class GatewayChatClientAgent:
    gateway_client_only = True

    # LLM: 只接宿主解析的配置、owner路径和工作区，不能初始化业务Agent或派生额外权限。
    # 函数用途: 构造轻量客户端的界面元数据与HTTP访问上下文，不启动模型或后台服务。
    def __init__(
        self,
        args,
        config,
        root: Path,
        workspace_roots: list[Path],
        scoped_home,
        *,
        owner_identity: OwnerIdentity | None = None,
    ) -> None:
        del args
        self.config = config
        self.root = root
        self.workspace_roots = workspace_roots
        self.home_paths = scoped_home
        self.owner_identity = owner_identity or OwnerIdentity.local_main()

    # LLM: HTTP requests and file-queue asks must consume this exact identity projection. Keeping
    # a public typed projection prevents the idle-submit path from falling back to local-agent.
    # 函数用途: 返回薄 TUI 提交任何 Gateway 请求时统一使用的用户、通道和群聊身份。
    def gateway_request_identity(self) -> dict[str, str]:
        return _gateway_request_identity(self.owner_identity)

    # LLM: 模型表单以独立payload映射走authenticated owner接口；身份字段由宿主覆盖，不进入ask/history或自动重发密钥。
    # 函数用途: 管理当前用户模型；显式决策测试沿用户秒数加运输余量，既有短测/目录/认证上限保持，回执须脱敏。
    def request_models(self, *, session_id: str, operation: str, payload: dict[str, object] | None = None) -> dict:
        timeout = 180.0 if operation == "probe" else 45.0 if operation in {"auth_start", "auth_poll", "auth_browser_complete"} else 30.0 if operation == "discover" else 10.0
        if operation == "decision_probe":
            from ..agent.settings.decision_settings_schema import positive_seconds

            timeout = positive_seconds((payload or {}).get("timeout_seconds", 4.0)) + 10.0
        status, body = self.post_gateway_json("/client/models", {
            **(payload or {}), "operation": operation, "conversation_id": session_id,
        }, timeout=timeout)
        if body:
            return body
        return {"ok": False, "http_status": status, "message": "Gateway 未确认操作结果；请重新打开列表确认。"}

    # LLM: 复用薄客户端唯一认证身份；只发送显式模式枚举，不携带权限根、owner 路径或聊天指令。
    # 函数用途: 读取或保存审批模式，网络结果不确定时提示重新读取，绝不假报已开启。
    def request_permissions(self, *, session_id: str, operation: str, mode: str | None = None) -> dict:
        status, body = self.post_gateway_json("/client/permissions", {
            "operation": operation, "mode": mode, "conversation_id": session_id,
        }, timeout=10.0)
        return body or {"ok": False, "http_status": status, "message": "Gateway 未确认权限设置；请重新打开 /permissions 核对。"}

    # LLM: Session lifecycle is submitted to the already running Gateway's typed HTTP contract,
    # preserving owner resolution without constructing another local MemoryCuratorService.
    # 函数用途: 退出或重置会话时通知 Gateway 登记记忆策展事件，失败按 best-effort 返回 False。
    def request_session_lifecycle(self, session_id: str, *, event: str) -> bool:
        payload = {
            "kind": "session_lifecycle",
            "event": event,
            "user_id": "local-agent",
            "channel": "chat",
            "conversation_id": str(session_id or "default"),
        }
        status, body = self.post_gateway_json("/ask", payload, timeout=1.0)
        return status == 202 and body.get("disposition") == "memory_curator_request"

    # LLM: Memory commands are executed by the already initialized owner Agent in Gateway; the
    # client sends only operation/content/query and exact conversation identity. A lost remember
    # response is UNKNOWN rather than failed because the Gateway may have committed the write.
    # 函数用途: 查询最近记忆、搜索记忆或显式保存一条事实；写回执丢失时明确返回结果未知。
    def request_memory(
        self,
        *,
        operation: str,
        session_id: str,
        query: str = "",
        content: str = "",
        limit: int = 5,
        include_status: bool = False,
    ) -> dict[str, object]:
        payload: dict[str, object] = {
            "operation": operation,
            "query": query,
            "content": content,
            "kind": "fact",
            "limit": max(1, int(limit or 5)),
            "user_id": "local-agent",
            "channel": "chat",
            "conversation_id": str(session_id or "default"),
        }
        if include_status:
            # 只有裸 /memory 要后台提取状态；其它请求的正文保持原样。
            payload["include_status"] = True
        status, body = self.post_gateway_json("/client/memory", payload, timeout=10.0)
        if body:
            return {**body, "http_status": status}
        if str(operation or "").strip().lower() == "remember":
            return {
                "ok": False,
                "outcome": "unknown",
                "http_status": status,
                "error_code": "MEMORY_WRITE_RESULT_UNKNOWN",
            }
        return {
            "ok": False,
            "http_status": status,
            "error_code": "GATEWAY_UNAVAILABLE",
        }

    # LLM: 历史及向前分页只访问同 owner Gateway，不打开服务端路径；分页不提交模型任务。
    # 函数用途: 读取最新或给定完整行边界之前的一页会话显示。
    def request_chat_history(
        self, session_id: str, *, max_turns: int, before_message_cursor: int | None = None,
    ) -> dict[str, object]:
        _status, body = self.post_gateway_json(
            "/client/history",
            {
                "limit": max(1, int(max_turns or 1)),
                "user_id": "local-agent",
                "channel": "chat",
                "conversation_id": str(session_id or "default"),
                **({"before_message_cursor": before_message_cursor} if before_message_cursor is not None else {}),
            },
            timeout=10.0,
        )
        return body or {
            "ok": False,
            "turns": [],
            "load_errors": [{"error_code": "GATEWAY_UNAVAILABLE"}],
        }

    # LLM: Immutable display pages use the same authenticated owner identity as history; callers
    # run this blocking client method outside the TUI event loop and never open a server path.
    # 函数用途: 按公开引用读取一页完整原文；网络失败不清空已有预览或重新提交模型任务。
    def request_display_page(
        self, *, session_id: str, reference: dict[str, object], page_index: int,
    ) -> dict[str, object]:
        _status, body = self.post_gateway_json(
            "/client/display-page",
            {"conversation_id": session_id, "reference": reference, "page_index": page_index},
            timeout=10.0,
        )
        return body or {"ok": False, "error_code": "GATEWAY_UNAVAILABLE", "message": "完整原文暂时不可读取。"}

    # LLM: canonical游标不随进程流重置；401/403优先硬拒绝，已知繁忙状态才是瞬态，未知旧响应不解析文案猜身份。
    # 函数用途: 五秒预算拉取通知并保留HTTP机器原因，失败不改控制DTO、游标或已有显示。
    supports_notice_thread_cursor = True

    def request_background_notices(
        self,
        session_id: str,
        *,
        after: int,
        event_after: int = 0,
        event_stream_id: str = "",
        cursor_thread_id: str | None = None,
        wait: float = 0.0,
    ) -> dict[str, object]:
        cfg = getattr(self, "config", None)
        base_socket_timeout = float(
            getattr(cfg, "gateway_http_socket_timeout_seconds", AgentConfig.gateway_http_socket_timeout_seconds)
        )
        wait_seconds = min(25.0, float(wait)) if wait > 0 else 0.0
        client_socket_timeout = base_socket_timeout + max(0.0, wait_seconds)
        status, body = self.post_gateway_json(
            "/client/notices",
            {
                "after": max(0, int(after or 0)),
                "event_after": max(0, int(event_after or 0)),
                "event_stream_id": event_stream_id,
                **({"cursor_thread_id": cursor_thread_id} if cursor_thread_id is not None else {}),
                **({"wait": wait_seconds} if wait > 0 else {"client_timeout_seconds": client_socket_timeout}),
                "client_capabilities": {"tool_approval": True, "foreground_messages": True, "foreground_transcript": True, "display_checkpoints": True},
                "user_id": "local-agent",
                "channel": "chat",
                "conversation_id": str(session_id or "default"),
            },
            timeout=client_socket_timeout,
        )
        if status in {401, 403}:
            return {**body, "ok": False, "binding_state": "invalid", "failure_kind": "permission_denied",
                    "http_status": status}
        kind = body.get("failure_kind")
        kind = kind if isinstance(kind, str) else None
        if status in {408, 429, 502, 503, 504} and kind not in {"permission_denied", "owner_mismatch", "binding_invalid"}:
            return {**body, "ok": False, "binding_state": "unavailable", "failure_kind": "transport_transient",
                    "http_status": status}
        if body:
            if 200 <= status < 300 and body.get("ok") is True:
                return {**body, "http_status": status} if "agent_activity" in body else body
            return {**body, "ok": False, "http_status": status}
        return {
            "ok": False,
            "binding_state": "unavailable",
            "failure_kind": "corrupt_or_unknown",
            "http_status": status,
            "notices": [],
            "cursor": after,
            "transcript_events": [],
            "event_cursor": max(0, int(event_after or 0)),
            "event_stream_id": event_stream_id,
            "active_task_count": 0,
            "agent_permission_requests": [],
        }

    # LLM: Agent detail polling is an explicit owner-scoped HTTP projection. The
    # thin client sends one run id and display cursor and never opens child files; the timeout is five seconds.
    # 函数用途: 用五秒预算拉取当前选中子代理的状态、过程事件、Todo、直属下级和最终回复。
    def request_agent_view(
        self,
        session_id: str,
        *,
        run_id: str,
        event_after: int = 0,
    ) -> dict[str, object]:
        status, body = self.post_gateway_json(
            "/client/agent-view",
            {
                "user_id": "local-agent",
                "channel": "chat",
                "conversation_id": str(session_id or "default"),
                "run_id": str(run_id or "").strip(),
                "event_after": max(0, int(event_after or 0)),
            },
            timeout=5.0,
        )
        if 200 <= status < 300 and body.get("ok") is True:
            return body
        return {**(body or {"error_code": "GATEWAY_UNAVAILABLE"}), "ok": False, "http_status": status}

    def renew_agent_approval_consumer(self, session_id: str) -> dict[str, object]:
        """触发当前会话审批接收端的注册或续租，由 Gateway 核定原任务身份。"""
        status, body = self.post_gateway_json(
            "/client/agent-permission",
            {"action": "renew_consumer", "conversation_id": str(session_id or "default")},
            timeout=2.0,
        )
        if status == 200 and body.get("ok") is True and body.get("state") in ("renewed", "idle"):
            return body
        return {**body, "ok": False, "http_status": status}

    # LLM: Child guidance carries a stable client message id to the dedicated
    # mailbox endpoint. It cannot fall back to /ask or create a main-agent job.
    # 函数用途: 给正在工作的指定子代理插入一条普通自然语言补充要求。
    def request_agent_guidance(
        self,
        session_id: str,
        *,
        run_id: str,
        message: str,
        message_id: str,
    ) -> dict[str, object]:
        status, body = self.post_gateway_json(
            "/client/agent-guidance",
            {
                "user_id": "local-agent",
                "channel": "chat",
                "conversation_id": str(session_id or "default"),
                "run_id": str(run_id or "").strip(),
                "message": str(message or ""),
                "message_id": str(message_id or "").strip(),
            },
            timeout=2.0,
        )
        return {**body, "http_status": status} if body else {
            "ok": False,
            "http_status": status,
            "error_code": "GATEWAY_UNAVAILABLE",
        }

    # LLM: Child approval submission carries the exact server-projected request
    # and typed decision to its dedicated endpoint. It never retries as chat text
    # or turns a transport failure into an approval.
    # 函数用途: 把用户在 TUI 里选择的子代理工具审批结果写回单 Gateway。
    def request_agent_permission(
        self,
        session_id: str,
        *,
        run_id: str,
        request: dict[str, object],
        decision: dict[str, object],
    ) -> dict[str, object]:
        status, body = self.post_gateway_json(
            "/client/agent-permission",
            {
                "user_id": "local-agent",
                "channel": "chat",
                "conversation_id": str(session_id or "default"),
                "run_id": str(run_id or "").strip(),
                "request": dict(request),
                "decision": dict(decision),
            },
            timeout=2.0,
        )
        return {**body, "http_status": status} if body else {
            "ok": False,
            "http_status": status,
            "error_code": "GATEWAY_UNAVAILABLE",
        }

    # LLM: Esc in a child view maps to one exact owner-scoped cancellation request; the client
    # never selects a process, pid, role name, or visible row index. The Gateway acknowledges
    # admission quickly while canonical terminal state continues asynchronously.
    # 函数用途: 请求停止当前正在查看的子代理，并接收服务端的快速排队回执。
    def request_agent_stop(
        self,
        session_id: str,
        *,
        run_id: str,
        operation_id: str,
    ) -> dict[str, object]:
        status, body = self.post_gateway_json(
            "/client/agent-stop",
            {
                "user_id": "local-agent",
                "channel": "chat",
                "conversation_id": str(session_id or "default"),
                "run_id": str(run_id or "").strip(),
                "operation_id": str(operation_id or "").strip(),
            },
            timeout=10.0,
        )
        return {**body, "http_status": status} if body else {
            "ok": False,
            "http_status": status,
            "error_code": "GATEWAY_UNAVAILABLE",
        }

    # LLM: Ordinary TUI input carries both 会话运行时 expected turn id and an opaque client id.
    # Only a typed rejected response permits queue fallback; transport failure remains UNKNOWN so
    # the caller can reconcile the same id without duplicating work.
    # 函数用途: 把运行中的普通补充消息送进精确回合，并返回接收、拒绝或未知三态。
    def request_active_turn_input(
        self,
        session_id: str,
        *,
        message: str,
        message_id: str,
        expected_turn_id: str,
        execution_options: GatewayAskExecutionOptions | None = None,
        expected_execution: dict | None = None,
    ) -> ActiveTurnInputResult:
        content = str(message or "").strip()
        client_message_id = str(message_id or "").strip()
        turn_id = str(expected_turn_id or "").strip()
        if not content or not client_message_id or not turn_id:
            return ActiveTurnInputResult(ActiveTurnInputDelivery.REJECTED)
        payload: dict[str, object] = {
            "goal": content,
            "user_id": "local-agent",
            "channel": "chat",
            "conversation_id": str(session_id or "default"),
            "metadata": {
                "message_id": client_message_id,
                "expected_turn_id": turn_id,
            },
        }
        workspace = self.gateway_request_workspace()
        if expected_execution is not None:
            payload["metadata"]["expected_execution"] = expected_execution
        if workspace:
            payload["workspace"] = workspace
        if execution_options is not None:
            payload.update(execution_options.to_payload())
        timeout = 2.0
        deadline = monotonic() + timeout
        status, body = self.post_gateway_json("/client/turn-input", payload, timeout=timeout)
        if status == 404 and body == {"error": "not found"}:
            # 旧 Gateway 未匹配到路由，尚未受理；沿原凭据与同一消息身份继续。
            remaining = deadline - monotonic()
            if remaining >= _MIN_GATEWAY_SOCKET_TIMEOUT_SECONDS:
                status, body = self.post_gateway_json("/ask", payload, timeout=remaining)
        return _active_turn_input_result(status, body, submission=True)

    # LLM: Only local-main may propose a host cwd. A scoped user already selects its canonical
    # owner home through authenticated identity; serializing that path as a remote-owner cwd
    # override would cross the Gateway's hard authority boundary and break every first request.
    # 函数用途: 本机管理员返回显式会话目录；普通用户省略目录，由 Gateway 固定到自己的家目录。
    def gateway_request_workspace(self) -> dict[str, object]:
        if self.owner_identity != OwnerIdentity.local_main():
            return {}
        return gateway_request_workspace_payload(self.root, self.workspace_roots)

    # LLM: Once POST returns the stable ingress id, all later reconciliation is read-only. This
    # prevents a TUI session from resubmitting text merely because a consumed event was missed.
    # 函数用途: 查询一条补充消息的 Gateway 持久投递状态。
    def request_active_turn_input_status(self, request_id: str) -> ActiveTurnInputResult:
        stable_id = str(request_id or "").strip()
        if not stable_id:
            return ActiveTurnInputResult(ActiveTurnInputDelivery.UNKNOWN)
        status, body = self.get_gateway_json(
            f"/input-status/{stable_id}",
            timeout=2.0,
        )
        return _active_turn_input_result(status, body)

    # LLM: GET 沿同一身份/凭据入口；精确会话权限保持，凭据失败在运输 try 之前处理（开关开抛出、开关关降级），
    #   不能被归成 UNKNOWN。
    # 函数用途: 带宿主凭据查询 Gateway 状态；仅真正的网络失败保留原未知语义。
    def get_gateway_json(
        self,
        path: str,
        *,
        timeout: float,
        conversation_id: str = "",
    ) -> tuple[int, dict[str, object]]:
        port = int(getattr(self.config, "gateway_port", 0) or 0)
        if port <= 0:
            return 0, {}
        request = urllib.request.Request(
            f"http://127.0.0.1:{port}{path}",
            headers=_gateway_headers(
                self.owner_identity,
                conversation_id=conversation_id,
                credentials=gateway_client_credentials(self),
            ),
        )
        try:
            with urllib.request.urlopen(request, timeout=max(_MIN_GATEWAY_SOCKET_TIMEOUT_SECONDS, float(timeout))) as response:
                body = json.loads(response.read().decode("utf-8", "replace"))
                status = int(response.status)
        except urllib.error.HTTPError as exc:
            return _http_error_json(exc)
        except (urllib.error.URLError, OSError, json.JSONDecodeError, ValueError):
            return 0, {}
        return status, body if isinstance(body, dict) else {}
    # LLM: 薄客户端与 plain 共用原写传输；数据根和配置 token 从当前宿主取，凭据失败按 G2b 开关降级或拒绝。
    # 函数用途: 用当前身份和唯一凭据发送 JSON，真正的网络不确定仍按原合同返回。
    def post_gateway_json(
        self,
        path: str,
        payload: dict[str, object],
        *,
        timeout: float,
    ) -> tuple[int, dict[str, object]]:
        return post_gateway_json(self, path, payload, timeout=timeout)


# LLM: 薄/完整客户端共用原 JSON 写传输；身份沿显式 owner/原配置解析器，凭据在 try 前读取，不自动重试；
#   开关关时凭据不可用降级为不带凭据继续发送，开关开时异常只带原因码和处置提示。
#   /client/business 的冻结请求 schema 是封闭的：正文只序列化调用方已准备好的副本，个人/群身份只走认证头；
#   其它端点保留原正文身份合同。
# 函数用途: 在原Gateway地址发送一次认证请求；真实超时/连接异常保留机器原因，未知错误不伪装瞬态。
def post_gateway_json(
    agent: object, path: str, payload: dict[str, object], *, timeout: float, conversation_id: str = "",
) -> tuple[int, dict[str, object]]:
    port = int(getattr(agent.config, "gateway_port", 0) or 0)
    if port <= 0:
        return 0, {}
    owner_identity = getattr(agent, "owner_identity", None) or owner_identity_from_config(agent.config)
    normalized_payload = (dict(payload) if path == "/client/business"
                          else _with_client_identity(owner_identity, payload))
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}",
        data=json.dumps(normalized_payload, ensure_ascii=False).encode("utf-8"),
        headers=_gateway_headers(owner_identity, json_body=True, conversation_id=conversation_id,
                                 credentials=gateway_client_credentials(agent)),
    )
    status = 0
    read_projection = path in {"/client/notices", "/client/agent-view"}
    try:
        with urllib.request.urlopen(request, timeout=max(_MIN_GATEWAY_SOCKET_TIMEOUT_SECONDS, float(timeout))) as response:
            status = int(response.status)
            body = json.loads(response.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        return _http_error_json(exc)
    except (urllib.error.URLError, OSError) as exc:
        reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
        error_name = type(reason).__name__ if isinstance(reason, BaseException) else type(exc).__name__
        details = {"transport_error": error_name} if read_projection else {}
        if isinstance(reason, PermissionError):
            return 0, {"ok": False, "binding_state": "invalid", "failure_kind": "permission_denied", **details}
        if isinstance(reason, (TimeoutError, ConnectionError)):
            return 0, {"ok": False, "binding_state": "unavailable", "failure_kind": "transport_transient", **details}
        return 0, details
    except (json.JSONDecodeError, ValueError):
        return (status, {"error_code": "GATEWAY_INVALID_JSON"}) if read_projection else (0, {})
    if isinstance(body, dict):
        return status, body
    return status, {"error_code": "GATEWAY_INVALID_JSON"} if read_projection else {}


# LLM: POST /client/turn-input and GET /input-status share one result decoder. Client UI decisions rely only on
# typed disposition/delivery/input_state fields and retain the server's canonical request id.
# 函数用途: 把 Gateway 普通消息状态转换成 TUI 使用的结果（接收、排队、拒绝、冲突、未知或最终未确认）。
def _active_turn_input_result(
    status: int,
    body: dict[str, object],
    *,
    submission: bool = False,
) -> ActiveTurnInputResult:
    # 只接受原提交的拒收回执。查状态时收到 413 无法证明原消息未受理。
    if (
        submission
        and status == 413
        and body.get("error_code") == "GATEWAY_INBOX_PAYLOAD_TOO_LARGE"
        and body.get("retryable") is False
        and body.get("effect_outcome") == "not_started"
    ):
        limit = body.get("limit")
        return ActiveTurnInputResult(
            ActiveTurnInputDelivery.PAYLOAD_TOO_LARGE,
            reason_code="GATEWAY_INBOX_PAYLOAD_TOO_LARGE",
            payload_limit_bytes=limit if type(limit) is int and limit >= 0 else None,
        )
    if status == 409 and str(body.get("error_code") or "") == "IDEMPOTENCY_CONFLICT":
        return ActiveTurnInputResult(
            ActiveTurnInputDelivery.CONFLICT,
            request_id=str(body.get("request_id") or "").strip(),
        )
    # LLM: G2b 拒绝路径：401/403 是确定性的鉴权拒绝；/input-status 与 /result 在"没带凭据"时回
    #   404 并带结构化 LOCAL_CREDENTIAL_REQUIRED（真"记录不存在"的 404 不带码）。两种都是重启即可，
    #   重试不会变好，按 REJECTED 收口并带原因码，不能在 TUI 侧退化成 UNKNOWN 无限重排。
    #   判据只用状态码和 error_code 字段，不解析文案。
    reason_code = _gateway_denial_reason_code(body)
    if status in {401, 403} or (status == 404 and reason_code):
        return ActiveTurnInputResult(
            ActiveTurnInputDelivery.REJECTED,
            reason_code=reason_code,
            auth_denied=True,
        )
    if status not in {200, 202}:
        return ActiveTurnInputResult(ActiveTurnInputDelivery.UNKNOWN)
    request_id = str(body.get("request_id") or "").strip()
    disposition = str(body.get("disposition") or "").strip()
    delivery_status = str(body.get("delivery_status") or "").strip().lower()
    if disposition == "queued" and request_id:
        return ActiveTurnInputResult(
            ActiveTurnInputDelivery.QUEUED,
            request_id=request_id,
            disposition=disposition,
        )
    if disposition == "active_turn_input" and delivery_status == "accepted":
        return ActiveTurnInputResult(
            ActiveTurnInputDelivery.ACCEPTED,
            request_id=request_id,
            disposition=disposition,
        )
    if disposition == "active_turn_input" and delivery_status == "unknown":
        # 服务端回执已收成 terminal_unknown：目标回合结束、确认无从证明，之后不会再变，客户端据此停止对账。
        terminal = str(body.get("input_state") or "").strip() == "terminal_unknown"
        return ActiveTurnInputResult(
            ActiveTurnInputDelivery.UNCONFIRMED if terminal else ActiveTurnInputDelivery.UNKNOWN,
            request_id=request_id,
            disposition=disposition,
        )
    if delivery_status == "rejected":
        return ActiveTurnInputResult(
            ActiveTurnInputDelivery.REJECTED,
            request_id=request_id,
            disposition=disposition,
        )
    return ActiveTurnInputResult(ActiveTurnInputDelivery.UNKNOWN, request_id=request_id)


# LLM: urllib raises HTTPError for structured 4xx/5xx bodies; preserving status and JSON lets the
# typed delivery decoder stop retrying deterministic idempotency conflicts.
# 函数用途: 从 HTTP 异常读取 Gateway 的结构化 JSON 响应，解析失败时保留状态和空对象。
def _http_error_json(exc: urllib.error.HTTPError) -> tuple[int, dict[str, object]]:
    try:
        with exc:
            payload = json.loads(exc.read().decode("utf-8", "replace"))
    except (OSError, json.JSONDecodeError, ValueError):
        payload = {}
    return int(exc.code), payload if isinstance(payload, dict) else {}


# LLM: G2b 开关打开时 TUI 启动即预检本机凭据（与 IM 适配器 configure_gateway_client 同一口径）：凭据不可用
#   直接抛 G1 原因码拒绝启动，不让错误在十几个请求方法里裸抛到后台轮询和启动调用方；开关关时预检走降级路径
#   （不拦启动、只记一次 warning），预检与请求时读的是同一个 gateway_client_credentials。
# 函数用途: 在 TUI 启动阶段确认凭据可用性；只读凭据文件，不发送网络请求。
def preflight_gateway_credential(agent: object) -> None:
    gateway_client_credentials(agent).headers()


# LLM: Reuse canonical config layers and owner paths, but bind all thin clients to the local-main
# process service. The scoped owner still owns sessions/workspace/memory and travels in HTTP auth.
# This function may create the workspace directory but must not initialize model/tool services.
# Workspace overrides are validated via validate_requested_workspace_roots (CAP-DIR: local/main in
# workspace-write/full-access may bind safe external project directories; restricted/workspace-only
# or non-admin owners must stay inside owner_home), checked before mkdir or credential IO.
# G2b：本机模式构造后立即预检；网络模式必须先绑定显式远程运输，不能读取本机G1作为远端启动前提。
# 函数用途: 构造连接同一个后台 Gateway、但会话和工作目录属于当前用户的轻量客户端。
def make_gateway_chat_client(args) -> GatewayChatClientAgent:
    config = apply_runtime_config_environment(load_config(args.config))
    # 一次声明多个目录时，整串会被当成一条路径——必须逐项解析后再写回配置。
    base_home = home_paths(configured_home_root(config))
    owner_identity = owner_identity_from_config(config)
    owner = resolve_owner_home(base_home.root, owner_identity)
    scoped_home = home_paths_with_owner(base_home, owner)
    config = config_with_owner_permission_mode(config)
    explicit_roots = explicit_workspace_roots(args)
    if explicit_roots:
        config.workspace_root = [str(root) for root in explicit_roots]
    roots = resolve_workspace_roots(
        config,
        args.config,
        current_dir=owner_home_workspace_root(config),
    )
    validate_requested_workspace_roots(config, roots)
    root = roots[0]
    root.mkdir(parents=True, exist_ok=True)
    base_owner = resolve_owner_home(base_home.root, OwnerIdentity.local_main())
    base_scoped_home = home_paths_with_owner(base_home, base_owner)
    shared_gateway_workspace = resolve_runtime_paths_for_agent(
        config,
        base_owner.home_dir,
        base_scoped_home,
    ).paths["gateway_workspace"]
    resolution = resolve_runtime_paths_for_agent(config, root, scoped_home)
    apply_runtime_paths_to_config(config, resolution)
    config.gateway_workspace = str(shared_gateway_workspace)
    client = GatewayChatClientAgent(
        args,
        config,
        root,
        roots,
        scoped_home,
        owner_identity=owner_identity,
    )
    from .chat_parts.gateway_client import network_gateway_observer

    if network_gateway_observer(client) is None:
        preflight_gateway_credential(client)
    return client


__all__ = [
    "ActiveTurnInputDelivery",
    "ActiveTurnInputResult",
    "GatewayChatClientAgent",
    "make_gateway_chat_client",
    "preflight_gateway_credential",
]
