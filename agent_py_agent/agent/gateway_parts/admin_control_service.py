# LLM: /admin、/approve、/deny 的唯一 Gateway 执行入口。作用域只信任已认证 scope 的 channel/user_id/会话和 adapter 给出的
#   私聊类型；密码只在 command.value 里用于一次校验，结果、日志与回执都不带它（回执正文已由 control_operation_service 脱敏）。
#   /approve、/deny 只把决定写进既有 permission bridge 的精确决定文件：owner、会话、请求号、permission_id 逐项核对；
#   跨入口审批保留认证 IM 身份，仅由内部选中的本人 TUI scope 查原 pending，不伪造渠道身份，
#   由原等待方再核对 binding 后继续；本模块不直接执行或跳过工具。改动时同步 control_service 分派、request_worker 的
#   管理员身份匹配和 test_admin_identity_gateway.py。
# 模块用途: 让管理员在飞书等 IM 私聊里用密码绑定管理员身份，并对本会话当前唯一等待确认的工具操作做一次批准或拒绝。

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from pathlib import Path

from ..common.json_io import jsonl_lines
from ..common.opaque_id import is_opaque_id
from ..contracts.tool_approval import ToolApprovalDecision, ToolApprovalRequest, approval_deadline
from ..conversation.agent_control import AgentControlError
from ..conversation.channels import project_host_paths_for_channel, project_user_reply
from ..conversation.control_commands import (
    ConversationControlCommand,
    ConversationControlResult,
    control_command_carries_secret,
)
from ..user_space.admin_channel_identity import (
    AdminChannelIdentity,
    AdminIdentityStoreError,
    bind_admin_channel_identity,
    find_admin_channel_identity,
    list_admin_channel_identities,
    normalize_admin_channel_identity,
    remove_admin_channel_identity,
)
from ..user_space.admin_password import (
    AdminPasswordError,
    admin_password_refusal_message,
    verify_admin_password,
)
from .control_service import (
    GatewayControlScope,
    _GatewayRequestRecord,
    _live_window_requests,
    _record_id,
    _request_accepts_active_input,
    _request_matches_scope,
    _scope_request_payload,
    resolve_gateway_scope_owner,
)
from .io import read_json_snapshot
from .paths import GatewayPaths, claimed_request_chunk_path
from .permission_bridge import gateway_permission_decision_path, write_gateway_permission_decision

# 管理操作汇总文本的最大字符数：超长只保留前 200 字，避免状态面板被刷屏。
_SUMMARY_MAX_CHARS = 200
_BASE_CHANNEL_REFUSAL = (
    "本机终端已经是管理员；/admin、/approve、/deny 只用于飞书等 IM 私聊，终端里的工具确认请直接在审批面板中选择。"
)
_PRIVATE_ONLY_REFUSAL = "/admin、/approve、/deny 只能在与机器人的一对一私聊中使用，群聊不支持。"
_DISABLED_REFUSAL = "本服务没有启用 IM 管理员身份（需要本机主用户部署，且 admin_channel_identity_enabled 为 true）。"
_STORE_UNAVAILABLE = "管理员身份记录暂时无法读写，没有做任何更改；请稍后重试。"
_CORRUPT_BINDING_STATUS = (
    "管理员身份绑定记录已损坏或无法读取，当前未按管理员运行；"
    "请在本飞书私聊发送 /admin <管理员密码> 重新登录，验证通过后系统会将损坏记录移存保留并替换为新的绑定记录。"
)
_CORRUPT_BINDING_LOGOUT = (
    "管理员身份绑定记录已损坏或无法读取，没有做任何更改；"
    "请管理员在与机器人的飞书私聊中发送 /admin <管理员密码> 重新登录，系统会将损坏记录移存保留并替换为新的绑定记录。"
)
_NOT_BOUND = "本私聊还没有绑定管理员身份，不能批准；请先发送 /admin <管理员密码> 完成验证。"
_NO_PENDING = "本会话当前没有等待确认的操作。"
_AMBIGUOUS = "本会话有多个等待确认的操作，系统不猜测处理哪一个；请先用 /stop 结束当前回合。"
_LOGIN_DONE = (
    "已验证管理员身份：本私聊之后按本机管理员运行（使用本机主用户的会话空间、记忆和权限设置），"
    "需要确认的工具操作会在这里请你用 /approve 批准。"
)
_LOGOUT_DONE = "已解除本私聊的管理员身份，之后回到你自己的用户空间。"
_LOGOUT_NOOP = "本私聊本来就没有绑定管理员身份。"
_DELETE_HINT = "聊天软件会保留原消息，建议撤回或删除刚才含密码的那条消息。"
_EXPOSED_HINT = "如果刚才的消息里有管理员密码，请立即撤回，并在本机用 my-agent admin-password set 更换密码。"


# LLM: 三个字段一起冻结一条待决审批的精确身份；decision 必须写到由 chunk_path 与 request 推导的唯一文件。
# 类用途: 表示本会话活动回合里一条仍在等待决定的工具审批。
@dataclass(frozen=True)
class PendingToolApproval:
    request_id: str
    chunk_path: Path
    request: ToolApprovalRequest
    # 目标请求受理时冻结了 host_path_display=full，且其通道与用户就是查询作用域自己的（S12）；其它情形为 False。
    preserve_host_paths: bool = False


# LLM: 先核作用域（非本机通道、功能开启、一对一私聊），再按 kind 分派；/approve 另需当前身份已绑定管理员并校验密码，
#   /deny 不需要密码但同样只作用于本会话自己的待决审批。返回值只含固定文案、错误码和目标请求号。
# 跨入口只接受同 owner 的原终端目标，绑定管理员和密码仍验证原 IM actor；决定仍落原请求/执行代次。
# 函数用途: 执行管理员身份或单次审批控制，可对内部已核验的本人原 TUI 会话写决定。
def execute_admin_channel_control(
    agent: object,
    paths: GatewayPaths,
    command: ConversationControlCommand,
    scope: GatewayControlScope,
    *, approval_scope: GatewayControlScope | None = None,
) -> ConversationControlResult:
    identity, refusal = _private_admin_scope(agent, command, scope)
    if refusal is not None:
        return refusal
    home_root = getattr(getattr(agent, "home_paths", None), "root", None)
    if not home_root:
        return _refusal(command.kind, _STORE_UNAVAILABLE, "ADMIN_IDENTITY_STORE_UNAVAILABLE")
    if command.kind == "admin":
        return _execute_admin_identity(home_root, command, identity)
    if command.kind == "approve" and find_admin_channel_identity(home_root, *identity) is None:
        return _refusal("approve", _NOT_BOUND, "ADMIN_IDENTITY_NOT_BOUND")
    selected = approval_scope or scope
    if approval_scope is not None:
        from ..conversation.channels import supports_transcript_delivery
        if (find_admin_channel_identity(home_root, *identity) is None
                or not supports_transcript_delivery(selected.channel)
                or resolve_gateway_scope_owner(agent, selected) != resolve_gateway_scope_owner(agent, scope)):
            return _refusal(command.kind, "只能管理本人原终端会话。", "APPROVAL_TARGET_SCOPE_INVALID")
    pending = pending_tool_approvals(agent, paths, selected, include_decided=False)
    if not pending:
        return _refusal(command.kind, _NO_PENDING, "APPROVAL_NOT_PENDING")
    if len(pending) > 1:
        return _refusal(command.kind, _AMBIGUOUS, "APPROVAL_AMBIGUOUS")
    # 跨入口目标（本人 TUI 会话）的冻结展示属于本机查看者，回到 IM 时一律按 basename。
    return _decide_pending_approval(home_root, command, identity, pending[0],
                                    preserve_host_paths=approval_scope is None and pending[0].preserve_host_paths)


# LLM: 只读：从本会话仍开放的精确前台回合里找未决审批；请求 owner 必须与控制作用域 owner 一致，请求号必须等于回合号，
#   只认本次认领（lease_started_at）之后发布的请求——Gateway 重启前旧执行留下的请求已没有等待方；
#   精确客户端可同时定位仍在有效期的首决回执。无审批 ID 的 /approve、/deny 只发现未决项。
# 函数用途: 从当前会话定位精确审批或尚未决定的审批。
def pending_tool_approvals(
    agent: object,
    paths: GatewayPaths,
    scope: GatewayControlScope,
    *,
    include_decided: bool = True,
    exact_request: ToolApprovalRequest | None = None,
) -> list[PendingToolApproval]:
    from .request_worker import OwnerScopeUnavailableError, _resolve_request_owner_identity

    try:
        scope_owner = resolve_gateway_scope_owner(agent, scope)
    except OwnerScopeUnavailableError:
        return []
    pending: list[PendingToolApproval] = []
    records = (_live_window_requests(paths, scope) if exact_request is None
               else _exact_live_approval_request(paths, scope, exact_request.request_id))
    for record in records:
        request_id = _record_id(record)
        try:
            request_owner = _resolve_request_owner_identity(agent, record.payload)
        except OwnerScopeUnavailableError:
            continue
        if not request_id or record.path is None or request_owner != scope_owner:
            continue
        chunk_path = claimed_request_chunk_path(record.path, request_id)
        keep = _request_keeps_host_paths(record.payload, scope)
        now = time.time()
        for request, resolved in _permission_requests(chunk_path, _lease_started_at(record.payload)):
            if request.request_id != request_id or now >= approval_deadline(request):
                continue
            if exact_request is not None and request != exact_request:
                continue
            has_receipt = gateway_permission_decision_path(chunk_path, request).exists()
            if (has_receipt and include_decided) or (not has_receipt and not resolved):
                pending.append(PendingToolApproval(request_id, chunk_path, request, keep))
    return pending


def _exact_live_approval_request(paths, scope, request_id):
    if not is_opaque_id(request_id, kind="request_id"):
        return ()
    path = paths.processing / f"{request_id}.json"
    report = read_json_snapshot(path, context="gateway.approval.processing.read", trusted_root=paths.root)
    payload = report.payload
    if report.load_error is not None or not _request_matches_scope(payload, scope):
        return ()
    record = _GatewayRequestRecord(path, payload)
    if _record_id(record) != request_id or not _request_accepts_active_input(record):
        return ()
    return (record,)


# LLM: 基础通道（TUI/CLI/HTTP）直接拒绝，功能关闭或 base owner 不是 local/main 时拒绝，缺少显式私聊类型或群聊时拒绝；
#   身份只取 request_worker.private_channel_identity 的结构化结果。群聊等场合带着密码被拒时额外提醒撤回并更换密码。
# 函数用途: 确认命令来自允许的 IM 一对一私聊，并返回该私聊的 (channel, user_id)。
def _private_admin_scope(
    agent: object,
    command: ConversationControlCommand,
    scope: GatewayControlScope,
) -> tuple[tuple[str, str], ConversationControlResult | None]:
    from .request_worker import (
        _BASE_OWNER_CHANNELS,
        admin_channel_identity_enabled,
        private_channel_identity,
    )

    kind = command.kind
    channel = str(scope.channel or "").strip().casefold()
    if not channel or channel in _BASE_OWNER_CHANNELS:
        return ("", ""), _refusal(kind, _BASE_CHANNEL_REFUSAL, "ADMIN_IDENTITY_SCOPE_INVALID")
    if not admin_channel_identity_enabled(agent):
        return ("", ""), _refusal(kind, _DISABLED_REFUSAL, "ADMIN_IDENTITY_SCOPE_INVALID")
    identity = private_channel_identity(_scope_request_payload(scope))
    if identity is None:
        exposed = _EXPOSED_HINT if control_command_carries_secret(command) else ""
        return ("", ""), _refusal(kind, _PRIVATE_ONLY_REFUSAL + exposed, "ADMIN_IDENTITY_SCOPE_INVALID")
    return identity, None


# LLM: 有副作用：login 经密码校验通过后写绑定文件（若原绑定文件已损坏则移存保留后替换）、logout 删除绑定、status 只读；
#   密码校验失败或未授权调用绝不改动任何绑定记录。
# 函数用途: 执行 /admin 的登录、查看和解除三种操作。
def _execute_admin_identity(
    home_root: object,
    command: ConversationControlCommand,
    identity: tuple[str, str],
) -> ConversationControlResult:
    if command.operation == "status":
        try:
            wanted = normalize_admin_channel_identity(*identity)
            identities = list_admin_channel_identities(home_root)
        except AdminIdentityStoreError:
            return ConversationControlResult("admin", True, _CORRUPT_BINDING_STATUS)
        bound = next((item for item in identities if (item.channel, item.user_id) == wanted), None)
        return ConversationControlResult("admin", True, _status_message(bound))
    if command.operation == "logout":
        try:
            removed = remove_admin_channel_identity(home_root, *identity)
        except AdminIdentityStoreError:
            return _refusal("admin", _CORRUPT_BINDING_LOGOUT, "ADMIN_IDENTITY_STORE_UNAVAILABLE")
        return ConversationControlResult("admin", True, _LOGOUT_DONE if removed else _LOGOUT_NOOP)
    refusal = _password_refusal(home_root, command, identity)
    if refusal is not None:
        return refusal
    try:
        bind_admin_channel_identity(home_root, *identity, replace_corrupt=True)
    except AdminIdentityStoreError:
        return _refusal("admin", _STORE_UNAVAILABLE, "ADMIN_IDENTITY_STORE_UNAVAILABLE")
    return ConversationControlResult("admin", True, _LOGIN_DONE + _DELETE_HINT)


# LLM: 只读目标请求受理时冻结的 host_path_display（S12），不重新判定资格；通道和用户都须是查询作用域自己的，
#   记录缺字段或身份不同一律按否（basename）。
# 函数用途: 判断一条待决审批的回执摘要能否沿用目标请求冻结的完整路径展示。
def _request_keeps_host_paths(payload: dict, scope: GatewayControlScope) -> bool:
    from .request_history import gateway_request_preserves_host_paths

    metadata = payload.get("metadata") if isinstance(payload.get("metadata"), dict) else {}
    return (gateway_request_preserves_host_paths(payload)
            and str(metadata.get("channel") or "").strip().lower() == str(scope.channel or "").strip().lower()
            and str(payload.get("user_id") or "").strip() == str(scope.user_id or "").strip())


# LLM: 有副作用：/approve 先校验密码（失败计入节流），通过后与 /deny 一样只原子写一份精确决定文件；原等待方负责消费并执行或拒绝。
#   preserve_host_paths 只由调用方按目标请求冻结事实传入（S12），结果随回执带回 host_path_display=full 供 IM 出口沿用。
# 函数用途: 对唯一的待决审批写入“仅本次批准”或“拒绝”。
def _decide_pending_approval(
    home_root: object,
    command: ConversationControlCommand,
    identity: tuple[str, str],
    target: PendingToolApproval,
    *,
    preserve_host_paths: bool = False,
) -> ConversationControlResult:
    approving = command.kind == "approve"
    if approving:
        refusal = _password_refusal(home_root, command, identity)
        if refusal is not None:
            return refusal
    decision = ToolApprovalDecision(target.request.permission_id, "approved" if approving else "denied")
    try:
        write_gateway_permission_decision(target.chunk_path, target.request, decision)
    except AgentControlError as exc:
        return _refusal(command.kind, exc.message, exc.error_code)
    except ValueError:
        return _refusal(command.kind, "原审批已失效，本次选择未写入。请查看当前待办。", "APPROVAL_NOT_PENDING")
    summary = _approval_summary(target.request, identity[0], preserve_host_paths=preserve_host_paths)
    message = f"已批准本次操作：{summary}。{_DELETE_HINT}" if approving else f"已拒绝本次操作：{summary}。"
    return ConversationControlResult(command.kind, True, message, request_id=target.request_id,
                                     host_path_display="full" if preserve_host_paths is True else "")


# LLM: 节流键是可信渠道身份；节流或密码存储不可用时按拒绝处理（不放行），文案不区分密码错与锁定。
# 函数用途: 校验命令里的管理员密码，通过返回 None，否则返回拒绝结果。
def _password_refusal(
    home_root: object,
    command: ConversationControlCommand,
    identity: tuple[str, str],
) -> ConversationControlResult | None:
    try:
        check = verify_admin_password(home_root, command.value, attempt_key=":".join(identity))
    except (AdminPasswordError, OSError):
        return _refusal(command.kind, _STORE_UNAVAILABLE, "ADMIN_IDENTITY_STORE_UNAVAILABLE")
    if check.ok:
        return None
    return _refusal(command.kind, admin_password_refusal_message(check), "ADMIN_PASSWORD_REJECTED")


def _unresolved_permission_requests(chunk_path: Path, since: float) -> list[ToolApprovalRequest]:
    return [request for request, resolved in _permission_requests(chunk_path, since) if not resolved]


# 仅从本次执行的结构化事件恢复原审批 DTO。结算事件不能替代桥接层的首决回执。
def _permission_requests(chunk_path: Path, since: float) -> list[tuple[ToolApprovalRequest, bool]]:
    from ..user_space import kept_files

    if kept_files.active_ref(chunk_path, for_write=False) is not None:
        try:
            lines = jsonl_lines(kept_files.read(chunk_path).decode("utf-8", "replace"))
        except FileNotFoundError:  # absent: kept chunk row not present
            return []
    else:
        try:
            lines = jsonl_lines(chunk_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError):  # absent: missing or unreadable disk chunk stream yields no pending approvals
            return []
    requested: dict[str, tuple[ToolApprovalRequest, bool]] = {}
    for line in lines:
        try:
            row = json.loads(line)
        except (json.JSONDecodeError, TypeError):
            continue
        if not isinstance(row, dict) or _event_time(row) < since:
            continue
        if row.get("kind") == "permission_resolved":
            permission_id = str(row.get("permission_id") or "")
            if permission_id in requested:
                request, _ = requested[permission_id]
                requested[permission_id] = (request, True)
        elif row.get("kind") == "permission_requested" and isinstance(row.get("permission"), dict):
            try:
                request = ToolApprovalRequest.from_mapping(row["permission"])
            except (TypeError, ValueError):
                continue
            requested[request.permission_id] = (request, False)
    return list(requested.values())


# LLM: 认领时刻与事件时间都由同一台 Gateway 写入；缺失或坏值按 0 处理（旧请求不做过滤、坏事件视为最旧）。
# 函数用途: 读取请求本次被认领执行的时刻。
def _lease_started_at(payload: dict) -> float:
    try:
        return max(0.0, float(payload.get("lease_started_at") or 0.0))
    except (TypeError, ValueError):
        return 0.0


# LLM: chunk 事件由 write_chunk_event 写入 t 字段；缺失或坏值按 0 处理。
# 函数用途: 读取一条流事件的写入时刻。
def _event_time(row: dict) -> float:
    try:
        return float(row.get("t") or 0.0)
    except (TypeError, ValueError):
        return 0.0


# LLM: 摘要只用审批请求里已脱敏的 description，再按渠道收敛宿主路径并限长；不读工具参数原文。
#   preserve_host_paths 只来自目标请求冻结的展示事实（S12）；凭据遮蔽在任何取值下都生效。
# 函数用途: 生成回复里展示的工具操作摘要。
def _approval_summary(request: ToolApprovalRequest, channel: str, *, preserve_host_paths: bool = False) -> str:
    projected = project_host_paths_for_channel(project_user_reply(request.description or request.tool_name).content, channel,
                                               preserve_host_paths=preserve_host_paths is True)
    text = " ".join(projected.split()) or request.tool_name
    return text if len(text) <= _SUMMARY_MAX_CHARS else text[: _SUMMARY_MAX_CHARS - 1] + "…"


# LLM: 只展示绑定时间，不展示其他绑定身份。
# 函数用途: 生成 /admin status 的回复文案。
def _status_message(bound: AdminChannelIdentity | None) -> str:
    if bound is None:
        return "本私聊未绑定管理员身份；发送 /admin <管理员密码> 可以绑定。"
    bound_at = time.strftime("%Y-%m-%d %H:%M", time.localtime(bound.bound_at))
    return f"本私聊已绑定管理员身份（{bound_at} 绑定），按本机管理员运行；发送 /admin logout 可以解除。"


# LLM: 拒绝结果 ok=False 并带稳定错误码，客户端按错误码区分，不解析文案。
# 函数用途: 构造一条拒绝结果。
def _refusal(kind: str, message: str, error_code: str) -> ConversationControlResult:
    return ConversationControlResult(kind, False, message, error_code=error_code)


__all__ = [
    "PendingToolApproval",
    "execute_admin_channel_control",
    "pending_tool_approvals",
]
