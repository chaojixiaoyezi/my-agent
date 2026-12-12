"""本人门户提交只生产原 Gateway 收件记录和受限 worker 归属。"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict, replace
from types import SimpleNamespace

from ..auth.models import Role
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
    if owner.owner_id != user_id:
        return None
    if managed_local_user_id(root, owner) is not None:
        return owner
    from ..plugin_host.owner_context import validate_local_user_id

    try:
        uid = validate_local_user_id(user_id)
    except HostAPIError:
        return None
    if LocalUserStore(root).deletion_receipt(uid):
        raise HostAPIError("USER_NOT_FOUND", 403, message="账号已删除，未受理消息。请重新选择有效账号。")
    return None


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
    if _header_value(headers, "Sec-Fetch-Site") not in {"", "same-origin", "none"}:
        raise HostAPIError("CAPABILITY_DENIED", 403, message="请从受信门户本人会话重新提交，不接受跨站请求。")
    if _header_value(headers, "X-Channel-Chat-Type") not in {"", "p2p", "private"}:
        raise HostAPIError("GATEWAY_WORKSPACE_INVALID", 403, message="个人工作区会话只接收本人私有门户身份。")
    principal = managed_portal_owner(root, user_id, channel)
    if (principal is None or principal != owner or middleware.get_permission(headers, peer).role is not Role.USER):
        raise HostAPIError("GATEWAY_WORKSPACE_INVALID", 403, message="请使用已登记的本地普通用户本人和个人工作区。")
    store = LocalUserStore(root)
    return store.require_enabled(principal.owner_id)


@contextmanager
def personal_control_server(server, user, *, resident_only=False):
    """只在本次调用内借本人受限实例。原 Gateway 队列和回执不变，不能替换共享 server.agent。"""
    if user is None:
        yield server
        return
    from ..user_space.managed_owner_generation import bind_managed_owner_generation
    from .managed_owner_runtime import managed_owner_pool_for_agent

    # 普通消息仅探测已有执行者；首次入队不为插话构造冷 Agent，也不在账号事务中重入池。
    pool = (getattr(server.agent, "_managed_owner_pool", None) if resident_only
            else managed_owner_pool_for_agent(server.agent))
    if pool is None:
        yield None
        return
    with pool.acquire_pinned(user.owner, resident_only=resident_only) as agent:
        if agent is None:
            yield None
            return
        generation = agent._managed_owner_generation
        if generation.user_id != user.user_id or generation.account_revision != user.revision:
            raise HostAPIError("USER_REVISION_CHANGED", 409, message="账号状态已变化，控制未执行。请刷新本人会话重试。")
        with bind_managed_owner_generation(generation):
            yield SimpleNamespace(agent=agent, paths=server.paths, plugin_event_hub=getattr(server, "plugin_event_hub", None))


def managed_ingress_owner(record):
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
            or record.get("source") not in {"http:local", "business:sessions.submit"}
            or type(conv) is not dict or type(metadata) is not dict
            or metadata.get("channel") != "local" or metadata.get("user_id") != owner.owner_id
            or conv.get("channel") != "local" or conv.get("channel_user_id") != owner.owner_id
            or conv.get("canonical_user_id") != owner.owner_id
            or not scope["conversation_id"] or conv.get("channel_conversation_id") != scope["conversation_id"]
            or not scope["thread_id"] or conv.get("thread_id") != scope["thread_id"]):
        raise HostAPIError("GATEWAY_WORKSPACE_INVALID", 403, message="原请求身份或线程绑定无效，请核对原受理回执。")
    return owner


def _bound_thread(store, home, scope, policy, workspace, *, requested_thread, goal, recheck_principal,
                  receipt):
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
        elif metadata_workspace_is_unbound(thread):
            thread = threads.bind_initial_workspace(thread.thread_id, cwd=receipt["workspace_path"],
                roots=tuple(receipt["workspace_roots"]), validate=validate_initial)
        else:
            require_gateway_workspace_thread(receipt, thread)
    return thread.thread_id, receipt, changed


def prepare_portal_input(agent, scope, payload, *, requested_thread, user):
    """仅为 /ask 的首次受理冻结个人工作区；幂等、回执及入队仍由普通入口负责。"""
    from ..user_space.owner_resolver import home_paths_with_owner
    from .managed_owner_runtime import managed_owner_config
    from .owner_conversation_store import owner_conversation_store_from_config
    from .request_owner_binding import MANAGED_BUSINESS_INGRESS_KEY, bind_request_owner
    from .workspace_scope import (
        GATEWAY_WORKSPACE_RECEIPT_KEY,
        GatewayWorkspaceScopeError,
        prepare_gateway_workspace_receipt,
        revalidate_gateway_workspace_receipt,
    )

    accounts = LocalUserStore(agent.home_paths.root)
    owner = OwnerIdentity.local_user(user.user_id)
    home = home_paths_with_owner(agent.home_paths, accounts.owner_home(user.user_id))
    config = managed_owner_config(home.root, owner, agent.config)
    policy = SimpleNamespace(config=replace(config, access_mode=restricted_permission().access_mode), home_paths=home)
    store = owner_conversation_store_from_config(config, home, initialize=False)
    workspace = payload.get("workspace")
    if workspace is None:
        current, error = store.threads.resolve_report(channel=scope.channel,
            channel_conversation_id=scope.conversation_id, channel_user_id=scope.user_id)
        if error:
            raise HostAPIError("HOST_NOT_READY", 503, message="会话目录暂不可读，请稍后重试原消息。")
        workspace = ({"cwd": current.cwd, "roots": list(current.runtime_workspace_roots)}
                     if current and current.cwd else {"cwd": str(home.owner_home_dir / "workspace")})
    receipt = prepare_gateway_workspace_receipt(policy, {"workspace": workspace}, managed_personal=True)
    # 本地登记身份高于是否开启通用多用户分区的部署开关，不能降级到 main。
    prepared = bind_request_owner(agent, {**payload, REQUEST_OWNER_KEY: asdict(owner)})

    def recheck():
        accounts.require_enabled(user.user_id, user.revision)

    thread_id, _, changed = _bound_thread(store, home, scope, policy, workspace,
        requested_thread=requested_thread, goal=payload["goal"], receipt=receipt, recheck_principal=recheck)
    try:
        current, error = store.threads.resolve_report(channel=scope.channel,
            channel_conversation_id=scope.conversation_id, channel_user_id=scope.user_id)
        if error or current is None or current.thread_id != thread_id or current.owner_id != home.owner_id:
            raise GatewayWorkspaceScopeError("会话绑定已改变，请核对当前会话后重新提交。")
        revalidate_gateway_workspace_receipt(policy, receipt, thread=current, managed_personal=True,
                                            request={"workspace": workspace})
        recheck()
    except (GatewayWorkspaceScopeError, HostAPIError) as exc:
        if not changed:
            raise
        raise HostAPIError(getattr(exc, "code", "GATEWAY_WORKSPACE_INVALID"), getattr(exc, "status", 400),
            "committed", f"{exc} 已保存会话绑定元数据，输入未入队；请核对本人会话和账号状态。") from None
    # 上一版把 source 当作受限收件格式的一部分；兼容标记只在冻结后的持久记录中写入。
    # 实际 HTTP 入口由当前宿主记录，不把请求改投已退役接口。
    return {**prepared, "source": "business:sessions.submit",
            "metadata": {**prepared["metadata"], "ingress_source": prepared["source"]},
            "workspace": workspace, GATEWAY_WORKSPACE_RECEIPT_KEY: receipt,
            "conversation": {**prepared["conversation"], "thread_id": thread_id},
            MANAGED_BUSINESS_INGRESS_KEY: {"user_id": user.user_id,
                "conversation_id": scope.conversation_id, "thread_id": thread_id}}
