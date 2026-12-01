"""本人门户提交只生产原 Gateway 收件记录和受限 worker 归属。"""
from __future__ import annotations

import hashlib
import json
import time
from dataclasses import asdict, replace
from types import SimpleNamespace

from ..auth.models import Role
from ..conversation.control_commands import (
    parse_conversation_control,
    parse_conversation_task_command,
)
from ..plugin_host.contracts import DomainResult
from ..plugin_host.errors import HostAPIError
from ..plugin_host.owner_context import restricted_permission
from ..user_space.local_user_store import LocalUserStore
from ..user_space.owner_resolver import OwnerIdentity
from .request_owner_binding import REQUEST_OWNER_KEY, frozen_request_owner


def managed_portal_owner(root, user_id, channel):
    from .managed_owner_runtime import managed_local_user_id

    if channel != "local":
        return None
    owner = OwnerIdentity.provider_user("local", user_id)
    return owner if owner.owner_id == user_id and managed_local_user_id(root, owner) is not None else None


def require_managed_portal_principal(handler, owner, root, user_id, channel):
    """验证本次传输凭据、唯一本人主体和最新账号状态。"""
    from ..auth.middleware import _handler_peer_ip, _header_value

    middleware = getattr(handler, "_auth_middleware", None)
    headers = getattr(handler, "headers", None)
    peer = _handler_peer_ip(handler)
    if (middleware is None or headers is None or middleware.credential_kind(headers) not in {"local", "deployment"}
            or not middleware.check_trusted(headers, peer)
            or middleware.extract_identity(headers, peer) != (user_id, channel)):
        raise HostAPIError("CAPABILITY_DENIED", 403, message="请使用原宿主凭据和本人的显式身份重新连接。")
    if _header_value(headers, "X-Channel-Chat-Type") not in {"", "p2p", "private"}:
        raise HostAPIError("GATEWAY_WORKSPACE_INVALID", 403, message="个人工作区会话只接收本人私有门户身份。")
    principal = managed_portal_owner(root, user_id, channel)
    if (principal is None or principal != owner or middleware.get_permission(headers, peer).role is not Role.USER):
        raise HostAPIError("GATEWAY_WORKSPACE_INVALID", 403, message="请使用已登记的本地普通用户本人和个人工作区。")
    store = LocalUserStore(root)
    return store.require_enabled(principal.owner_id)


def managed_business_ingress_owner(record):
    """执行端只读原收件记录中的宿主事实，缺失时保留普通入口。"""
    from .request_context import MANAGED_BUSINESS_INGRESS_KEY

    if MANAGED_BUSINESS_INGRESS_KEY not in record:
        return None
    scope = record[MANAGED_BUSINESS_INGRESS_KEY]
    owner = frozen_request_owner(record)
    conv = record.get("conversation")
    metadata = record.get("metadata")
    if (type(scope) is not dict or set(scope) != {"user_id", "conversation_id", "thread_id"}
            or owner is None or (owner.provider, owner.owner_kind) != ("local", "user")
            or scope["user_id"] != owner.owner_id or record.get("user_id") != owner.owner_id
            or record.get("source") != "business:sessions.submit"
            or type(conv) is not dict or type(metadata) is not dict
            or metadata.get("channel") != "local" or metadata.get("user_id") != owner.owner_id
            or conv.get("channel") != "local" or conv.get("channel_user_id") != owner.owner_id
            or conv.get("canonical_user_id") != owner.owner_id
            or not scope["conversation_id"] or conv.get("channel_conversation_id") != scope["conversation_id"]
            or not scope["thread_id"] or conv.get("thread_id") != scope["thread_id"]):
        raise HostAPIError("GATEWAY_WORKSPACE_INVALID", 403, message="原业务请求身份或线程绑定无效，请核对原受理回执。")
    return owner


def _bound_thread(store, home, scope, policy, workspace, *, requested_thread, goal, recheck_principal,
                  receipt, replay):
    from ..conversation.learning_source import user_dialogue_projection
    from ..conversation.store_threads import metadata_workspace_is_unbound
    from .workspace_scope import (
        GatewayWorkspaceScopeError,
        require_gateway_workspace_thread,
        revalidate_gateway_workspace_receipt,
    )

    binding = {"channel": scope.channel, "channel_conversation_id": scope.conversation_id,
               "channel_user_id": scope.user_id}
    threads = store.threads
    changed = False

    def validate_initial(latest):
        nonlocal changed
        recheck_principal()
        revalidate_gateway_workspace_receipt(policy, receipt, managed_personal=True, request={"workspace": workspace})
        require_gateway_workspace_thread(receipt, latest, allow_metadata_unbound=True)
        changed = metadata_workspace_is_unbound(latest)

    with threads.channel_transition(**binding):
        thread, error = threads.resolve_report(**binding)
        if error:
            raise HostAPIError("HOST_NOT_READY", 503, message="原会话目录读取失败，请先修复会话绑定。")
        if requested_thread is not None and (thread is None or thread.thread_id != requested_thread):
            raise GatewayWorkspaceScopeError("thread_id 不属于当前认证会话")
        if thread is not None and (thread.owner_id != home.owner_id or thread.owner_home != str(home.owner_home_dir)):
            raise GatewayWorkspaceScopeError("thread_id 不属于当前工作区 owner")
        if thread is None:
            recheck_principal()
            revalidate_gateway_workspace_receipt(policy, receipt, managed_personal=True, request={"workspace": workspace})
            thread = threads._create({
                **binding, "canonical_user_id": scope.user_id,
                "owner_id": home.owner_id, "owner_home": str(home.owner_home_dir),
                "cwd": receipt["workspace_path"], "runtime_workspace_roots": receipt["workspace_roots"],
                "learning_source": user_dialogue_projection(), "title": goal[:80],
            })
            changed = True
        elif not replay and metadata_workspace_is_unbound(thread):
            thread = threads.bind_initial_workspace(thread.thread_id, cwd=receipt["workspace_path"],
                roots=tuple(receipt["workspace_roots"]), validate=validate_initial)
        else:
            require_gateway_workspace_thread(receipt, thread)
    return thread.thread_id, receipt, changed


def submit_managed_workspace(handler, server, base, home, scope, params, *, idempotency_key):
    from .control_service import active_turn_guidance_dedupe_key
    from .http_input_receipt import accept_prepared_queued_http_input
    from .inbox_fairness import GatewayInboxRefused
    from .input_delivery_service import GatewayInputPreparation, read_gateway_input_receipt
    from .input_identity import http_input_identity
    from .managed_owner_runtime import managed_owner_config
    from .owner_conversation_store import owner_conversation_store_from_config
    from .request_context import (
        GATEWAY_DELEGATED_SCOPE_KEY,
        MANAGED_BUSINESS_INGRESS_KEY,
        GatewayDelegatedScopeError,
        gateway_delegated_read_only,
    )
    from .workspace_scope import (
        GATEWAY_WORKSPACE_RECEIPT_KEY,
        GatewayWorkspaceScopeError,
        prepare_gateway_workspace_receipt,
        revalidate_gateway_workspace_receipt,
    )

    owner = scope.resolved_owner

    def recheck_principal():
        require_managed_portal_principal(handler, owner, home.root, scope.user_id, scope.channel)

    recheck_principal()
    goal = params["goal"]
    try:
        delegated = gateway_delegated_read_only(params)
    except GatewayDelegatedScopeError as exc:
        raise HostAPIError("DELEGATED_SCOPE_INVALID", 400, message=str(exc)) from None
    if (not goal.strip() or parse_conversation_control(goal, reject_unknown_slash=True) is not None
            or parse_conversation_task_command(goal) is not None):
        code = "DELEGATED_SCOPE_DENIED" if delegated else "INVALID_SCHEMA"
        raise HostAPIError(code, 403 if delegated else 400, message="请提交非空会话正文，控制和任务命令应使用其独立入口。")

    def digest(value):
        return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()

    client_message_id = "business-" + digest([home.owner_id, scope.conversation_id, idempotency_key])
    request_id, _ = http_input_identity(user_id=scope.user_id, channel=scope.channel,
        conversation_id=scope.conversation_id, message_id=client_message_id)
    client_input_digest = digest([goal, params.get("thread_id"), params["workspace"], delegated])
    previous = read_gateway_input_receipt(server.paths, request_id, snapshot_only=True)
    if previous is not None and (previous.client_input_digest != client_input_digest
            or managed_business_ingress_owner(previous.prepared_request) != owner):
        raise HostAPIError("IDEMPOTENCY_CONFLICT", 409, message="此幂等键已绑定原输入；请查询原请求或为不同输入换新键。")

    permission = restricted_permission()
    config = managed_owner_config(home.root, owner, base.config)
    policy = SimpleNamespace(config=replace(config, access_mode=permission.access_mode), home_paths=home)
    try:
        # 在失败路径不初始化会话存储。重放只核对原线程与原快照，不重新绑定。
        requested_thread = params.get("thread_id")
        if previous is not None:
            requested_thread = previous.prepared_request["conversation"]["thread_id"]
            frozen_workspace = previous.prepared_request.get(GATEWAY_WORKSPACE_RECEIPT_KEY)
            if not isinstance(frozen_workspace, dict):
                raise GatewayWorkspaceScopeError("原业务受理回执缺少工作区凭证")
            frozen_workspace = revalidate_gateway_workspace_receipt(policy, frozen_workspace, managed_personal=True,
                request={"workspace": params["workspace"]})
        else:
            frozen_workspace = prepare_gateway_workspace_receipt(policy, {"workspace": params["workspace"]}, managed_personal=True)
        store = owner_conversation_store_from_config(config, home, initialize=False)
        thread_id, workspace, metadata_changed = _bound_thread(store, home, scope, policy, params["workspace"],
            requested_thread=requested_thread, goal=goal, receipt=frozen_workspace, replay=previous is not None,
            recheck_principal=recheck_principal)
    except GatewayWorkspaceScopeError as exc:
        raise HostAPIError("GATEWAY_WORKSPACE_INVALID", 400, message=str(exc)) from None

    metadata = {"user_id": scope.user_id, "channel": scope.channel, "message_id": client_message_id,
                "host_path_display": "basename", "gateway_input_request_id": request_id,
                "client_input_digest": client_input_digest}
    if delegated:
        metadata[GATEWAY_DELEGATED_SCOPE_KEY] = {"mode": "read_only"}
    ts = time.time()
    payload = {
        "id": request_id, "request_id": request_id, "kind": "ask", "goal": goal, "priority": "interactive",
        "source": "business:sessions.submit", "submitted_at": ts, "created_at": ts,
        "user_id": scope.user_id, "owner_id": home.owner_id, REQUEST_OWNER_KEY: asdict(owner), "metadata": metadata,
        "conversation": {"channel": scope.channel, "channel_conversation_id": scope.conversation_id,
                         "channel_user_id": scope.user_id, "canonical_user_id": scope.user_id, "thread_id": thread_id},
        "workspace": params["workspace"], GATEWAY_WORKSPACE_RECEIPT_KEY: workspace,
        MANAGED_BUSINESS_INGRESS_KEY: {"user_id": scope.user_id, "conversation_id": scope.conversation_id, "thread_id": thread_id},
    }
    try:
        current, error = store.threads.resolve_report(channel=scope.channel, channel_conversation_id=scope.conversation_id,
                                                     channel_user_id=scope.user_id)
        if error:
            raise HostAPIError("HOST_NOT_READY", 503, message="无法核验当前会话，请稍后用原幂等键重试。")
        if (current is None or current.thread_id != thread_id or current.owner_id != home.owner_id
                or current.owner_home != str(home.owner_home_dir)):
            raise GatewayWorkspaceScopeError("工作区绑定后会话已切换，请核对当前会话再提交。")
        revalidate_gateway_workspace_receipt(policy, workspace, thread=current, managed_personal=True,
                                            request={"workspace": params["workspace"]})
        recheck_principal()
    except GatewayWorkspaceScopeError as drift:
        effect = "已保存会话绑定元数据，" if metadata_changed else ""
        raise HostAPIError("GATEWAY_WORKSPACE_INVALID", 400, "committed" if metadata_changed else "not_started",
            f"{drift}。{effect}输入未入队；请核对工作区和当前会话后重试。") from None
    except HostAPIError as rejected:
        if metadata_changed:
            raise HostAPIError(rejected.code, rejected.status, "committed",
                f"{rejected.message} 已保存会话绑定元数据，输入未入队；请核对本人会话和账号状态。") from None
        raise
    accepted_scope = replace(scope, metadata=metadata)
    try:
        receipt = accept_prepared_queued_http_input(server, GatewayInputPreparation(
            prepared_request=previous.prepared_request if previous is not None else payload,
            request_id=request_id, client_input_digest=client_input_digest,
            client_message_id=client_message_id, guidance_dedupe_key=active_turn_guidance_dedupe_key(accepted_scope),
            prepare_request=None,
        ))
    except GatewayInboxRefused as error:
        thread_effect = "已保存原会话绑定元数据；" if metadata_changed else ""
        next_action = "稍后用原幂等键重新提交。" if error.retryable else "缩小请求后换用新的幂等键。"
        denied = HostAPIError(error.error_code, 503 if error.retryable else 413,
            "committed" if metadata_changed else "not_started", thread_effect + "输入未入队。" + next_action)
        denied.details = {"bound": error.bound, "limit": error.limit, "occupied": error.occupied,
                          "requested": error.requested, "next_action": next_action}
        raise denied from None
    return _confirmed_receipt(receipt, owner, GATEWAY_WORKSPACE_RECEIPT_KEY)


# LLM: 已入队/已消费才算受理；同 owner 的其它状态把原请求编号和输入状态放进结构化细节，
#   重放者凭此核对原请求，不靠重发探测。终态未知用已登记的 OUTCOME_UNKNOWN（不可重放、需核对），
#   不能再报 HOST_NOT_READY 让客户端以为稍后同键重试会变化。owner 不符仍不透露任何编号。
# 函数用途: 把原输入回执转成 202 受理结果，或带原请求身份的结构化未确认错误。
def _confirmed_receipt(receipt, owner, key):
    prepared = receipt.prepared_request
    if managed_business_ingress_owner(prepared) != owner:
        raise HostAPIError("HOST_NOT_READY", 503, "unknown", "原受理处置尚不明确，请核对请求编号后再决定下一步。")
    if receipt.state not in {"queued", "consumed"}:
        if receipt.state == "terminal_unknown":
            next_action = "按 request_id 查询原请求结果和输入状态，确认前不要用原幂等键重发；需要再次提交时换用新的幂等键。"
            error = HostAPIError("OUTCOME_UNKNOWN", 503, "unknown",
                                 "原请求已结束，无法确认这条输入是否已被处理。" + next_action)
        else:
            next_action = "按 request_id 查询原输入状态后再决定下一步。"
            error = HostAPIError("HOST_NOT_READY", 503, "unknown", "原受理处置尚不明确，请核对请求编号后再决定下一步。")
        error.details = {"request_id": receipt.request_id, "input_state": receipt.state, "next_action": next_action}
        raise error
    workspace = prepared[key]
    return DomainResult(202, {"owner_id": prepared["owner_id"], "thread_id": prepared["conversation"]["thread_id"],
                              "request_id": receipt.request_id, "workspace_path": workspace["workspace_path"],
                              "workspace_roots": workspace["workspace_roots"]})
