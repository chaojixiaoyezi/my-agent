# LLM: 插件宿主只读 API 的唯一实现：令牌只发给包描述声明了 host_api=["read"] 的插件激活，按激活绑定、每次请求复核激活仍是
#   同一代（停用、卸载、换代即失效）；只返回公开白名单投影（线程列表、活动/上下文数字、插件列表），不含消息正文、路径、配置或密钥，
#   不提供任何写入或控制。地址只在 Gateway HTTP 服务运行时存在（只绑回环）。修改须同步 PLUGIN_HOST_API.md 与 test_plugin_host_api。
#   部署者给全局 mcp_servers 条目显式写 host_identity_mode: owner_readonly 时，同表另发 MCP 身份凭据，只能解析绑定owner本人
#   （plugin_host/mcp_identity.py），随客户端/子进程关闭或本表清空失效，修改须同步 test_mcp_host_identity_credential。
# 模块用途: 让网页控制台、桌面窗口这类界面型插件能读取宿主运行状态，而不需要拿到 owner 身份或直接调用 Gateway 内部接口。

from __future__ import annotations

import os
import secrets
import threading
import time
from dataclasses import dataclass

from .plugin_host_broker_topics import TOPIC_ACTIONS, query_broker_topics

HOST_API_READ = "read"
HOST_API_URL_ENV = "MY_AGENT_HOST_API_URL"
HOST_API_TOKEN_ENV = "MY_AGENT_HOST_API_TOKEN"
HOST_API_PATH = "/plugin-host/query"
HOST_API_TOPICS = ("threads", "activity", "plugins", "gateway", *TOPIC_ACTIONS)
# 宿主 API 最多同时报告的线程数；防止宿主状态面板列出全部线程。
MAX_THREAD_COUNT = 20
# 宿主 API 标题的最大字符数；超长截断，保持面板标题一行显示。
_TITLE_CHARS = 60

_LOCK = threading.Lock()
_BASE_URL: str | None = None
_GRANTS: dict[str, _Grant | _IdentityGrant] = {}


# LLM: 令牌绑定固定激活；v9额外冻结原批准JSON，不缓存有效性或owner实例。
# 类用途: 记录一枚宿主 API 令牌属于哪个插件激活。
@dataclass(frozen=True)
class _Grant:
    activation_ref: object
    plugin_id: str
    host_api_grant_json: str | None = None

    # LLM: 旧安装保留鲜活read声明；v9必须走新协议，不可借旧Broker读入口绕过范围。
    # 函数用途: 为Broker提供同一激活的只读权限视图。
    @property
    def activation(self) -> dict:
        current = self.activation_ref.require()
        if self.host_api_grant_json is not None:
            return {"host_api": ()}
        return {'host_api': getattr(getattr(current, 'manifest', None), 'host_api', ())}


# LLM: MCP身份凭据与插件令牌同表但类型不同：插件令牌校验永不返回它；只绑定规范owner与发放它的客户端租约，有效性逐次现查不缓存。
# 类用途: 记录一枚只能解析绑定owner本人身份的全局MCP凭据。
@dataclass(frozen=True)
class _IdentityGrant:
    owner: object
    lease: object


# LLM: 只由 Gateway HTTP 服务在启动/停止时调用；None 表示当前进程没有可用的宿主 API（例如直连模式）。
# 函数用途: 设置或清除宿主 API 的回环地址。
def set_host_api_base(url: str | None) -> None:
    global _BASE_URL
    with _LOCK:
        _BASE_URL = url
        if url is None:
            _GRANTS.clear()


# LLM: 构造插件客户端时调用；v9绑定固定授权并改用v2入口，旧地址不变；服务未开返回空，不给准备代公开调用权。
# 函数用途: 为一个插件激活发放宿主 API 地址和令牌，返回要放进插件进程环境的变量。
def issue_host_api_env(activation_ref, plugin_id: str) -> dict[str, str]:
    from .plugin_activation_ref import PluginActivationRef
    from .plugin_permissions.host_grant_validation import validate_installation_grant

    host_json = None
    if isinstance(activation_ref, PluginActivationRef):
        current = activation_ref.require(allow_preparing=True)
        if current.manifest.plugin_id != plugin_id:
            raise ValueError("令牌插件身份不一致")
        if current.manifest.host_api_v9:
            validate_installation_grant(current)
            host_json = current.activation.host_api_grant_json
    with _LOCK:
        if _BASE_URL is None:
            return {}
        token = secrets.token_urlsafe(32)
        _GRANTS[token] = _Grant(activation_ref, plugin_id, host_json)
        path = "/plugin-host/v2/call" if host_json is not None else HOST_API_PATH
        return {HOST_API_URL_ENV: _BASE_URL + path, HOST_API_TOKEN_ENV: token}


# LLM: 仅宿主MCP注册层在启动子进程前调用；只给管理员与普通用户owner发放，群owner或服务未开返回空，不注入任何变量。
#   地址固定v2调用入口；租约由调用方持有，撤销即从本表删除，表大小只随存活客户端增长。
# 函数用途: 为一个全局MCP子进程发放只读身份凭据，返回要叠加到子进程环境的变量。
def issue_identity_env(owner, lease) -> dict[str, str]:
    if getattr(getattr(owner, "identity", None), "owner_kind", None) not in ("main", "user"):
        return {}
    with _LOCK:
        if _BASE_URL is None:
            return {}
        token = secrets.token_urlsafe(32)
        _GRANTS[token] = _IdentityGrant(owner, lease)
        return {HOST_API_URL_ENV: _BASE_URL + "/plugin-host/v2/call", HOST_API_TOKEN_ENV: token}


# LLM: 客户端关闭、子进程断开或替换时调用；只删MCP身份凭据，插件令牌不受影响；重复调用和未知令牌均无副作用。
# 函数用途: 立即从令牌表删除一枚MCP身份凭据。
def revoke_identity_token(token: str) -> None:
    with _LOCK:
        if type(_GRANTS.get(token)) is _IdentityGrant:
            del _GRANTS[token]


# LLM: 只认本表登记的MCP身份凭据；租约已撤销、客户端已关闭或子进程读端EOF即删除并返回None，按未知令牌处理。
# 函数用途: 返回仍然存活的MCP身份凭据授权，供HTTP入口在插件授权前分流。
def identity_grant(token: str) -> _IdentityGrant | None:
    with _LOCK:
        grant = _GRANTS.get(token)
    if type(grant) is not _IdentityGrant:
        return None
    if grant.lease.alive():
        return grant
    with _LOCK:
        if _GRANTS.get(token) is grant:
            del _GRANTS[token]
    return None


# LLM: 停用/卸载/换代/授权修订/到期即不可逆删除令牌；每次读原安装，不追随同名新授权。MCP身份凭据不是插件授权，一律不返回。
# 函数用途: 校验令牌并返回仍然有效的授权。
def verify_host_api_token(token: str) -> _Grant | None:
    with _LOCK:
        grant = _GRANTS.get(token)
    if type(grant) is not _Grant:
        return None
    try:
        current = grant.activation_ref.require()
        valid = getattr(current.activation, "activation_id", None) == grant.activation_ref.scope.activation_id
        if grant.host_api_grant_json is not None:
            from .plugin_permissions.host_grant_validation import (
                expiry_timestamp,
                validate_installation_grant,
            )

            live = validate_installation_grant(current)
            expiry = expiry_timestamp(live["expires_at"]) if live is not None else 0
            valid = (valid and current.activation.host_api_grant_json == grant.host_api_grant_json
                     and (expiry is None or expiry > time.time()))
    except (OSError, ValueError, TypeError):
        valid = False
    if not valid:
        with _LOCK:
            _GRANTS.pop(token, None)
        return None
    return grant


# LLM: 线程只给编号、截短标题、状态、时间与压缩代次；读取失败的线程直接跳过，不暴露错误路径。
# 函数用途: 生成 owner 最近线程的公开列表。
def _threads(owner_agent) -> list[dict]:
    store = getattr(owner_agent, "conversation_store", None)
    if store is None:
        return []
    threads, _errors = store.threads.list_report(limit=MAX_THREAD_COUNT)
    rows = []
    for thread in reversed(threads):
        title = " ".join(str(getattr(thread, "title", "") or "").split())
        rows.append({"thread_id": thread.thread_id, "title": title[:_TITLE_CHARS], "status": str(thread.status or ""),
                     "updated_at": float(getattr(thread, "updated_at", 0.0) or 0.0),
                     "compact_generation": int(getattr(thread, "compact_generation", 0) or 0)})
    return rows


# LLM: 复用展示服务的主题投影（活动、运行状态、上下文数字），与面板看到的是同一份公开数据。
# 函数用途: 返回某个线程的活动与上下文投影。
def _activity(owner_agent, thread_id: str) -> dict:
    from .conversation.agent_activity import conversation_agent_activity
    from .plugin_display.service import project_topics

    store = getattr(owner_agent, "conversation_store", None)
    if store is None or not thread_id or store.threads.load(thread_id) is None:
        return {}
    activity = conversation_agent_activity(owner_agent, store, thread_id).to_dict()
    return project_topics(activity, ("activity", "run_state", "context"))


# LLM: 插件列表只含 ID、版本、启用状态与简介，不含设置、环境路径或激活编号。
# 函数用途: 返回本 owner 已安装插件的公开列表。
def _plugins(owner) -> list[dict]:
    from .plugin_install_store import PluginInstallStore

    return [{"plugin_id": row.manifest.plugin_id, "version": row.manifest.version, "enabled": bool(row.enabled),
             "summary": row.manifest.summary} for row in PluginInstallStore(owner).snapshot()]


# LLM: 旧只读主题保持原行为；v9拒绝进入旧入口，必须经过新协议范围检查。
# 函数用途: 按请求的主题组装只读结果，或委托 PluginBrokerService 执行同 Owner 的资产/遥测查询。
def query_host(base_agent, grant: _Grant, body: dict, *, gateway_status: dict | None = None) -> dict:
    from .gateway_parts.request_worker import _resolve_loaded_request_agent_for_owner

    if grant.host_api_grant_json is not None:
        raise ValueError("该插件须使用宿主API v2")
    if isinstance(body, dict) and "action" in body and "topics" not in body:
        from .gateway_parts.plugin_broker_api import PluginBrokerService

        return PluginBrokerService.from_grant(grant).dispatch(body.get("action"), body.get("payload"))
    topics = body.get("topics")
    if not isinstance(topics, list) or not topics or any(topic not in HOST_API_TOPICS for topic in topics):
        raise ValueError("topics 必须是非空数组，且只能取 " + "、".join(HOST_API_TOPICS))
    owner = grant.activation_ref.owner()
    owner_agent = _resolve_loaded_request_agent_for_owner(base_agent, owner.identity)
    result: dict[str, object] = {"owner_loaded": owner_agent is not None, "at": time.time()}
    if "threads" in topics:
        result["threads"] = _threads(owner_agent) if owner_agent is not None else []
    if "activity" in topics:
        thread_id = body.get("thread_id")
        if not isinstance(thread_id, str):
            raise ValueError("activity 主题需要 thread_id")
        result["activity"] = _activity(owner_agent, thread_id) if owner_agent is not None else {}
    if "plugins" in topics:
        result["plugins"] = _plugins(owner)
    if "gateway" in topics:
        result["gateway"] = dict(gateway_status or {})
    broker_topics = [topic for topic in topics if topic in TOPIC_ACTIONS]
    if broker_topics and getattr(owner, "home_dir", None) is not None:
        owner_id = str(getattr(owner, "owner_id", "") or getattr(owner, "identity", "") or "")
        result.update(query_broker_topics(owner.home_dir, owner_id, {"topics": broker_topics}, grant=grant))
    return result


# LLM: 插件令牌档（G2b）：有效令牌必须同时来自本机回环（插件进程从 127.0.0.1 连入），开关开、关同一口径；
#   令牌无效时才回落原来源检查（非回环来源仍被拒）；令牌只在头部，不接受查询参数；错误不回显令牌。
#   MCP身份凭据不能读任何主题：只对回环来源先于正文读取返回403及not_started，原响应形状只追加code/outcome；
#   非回环来源不查身份凭据，与无效令牌走同一拒绝，不形成令牌有效性旁证。
# 函数用途: 处理 POST /plugin-host/query。
def handle_plugin_host_query(handler, server) -> None:
    from .auth.middleware import _handler_peer_ip, _is_loopback_peer
    from .gateway_parts.http_handlers import require_trusted_source

    token = str(handler.headers.get("X-Plugin-Host-Token") or "")
    if _is_loopback_peer(_handler_peer_ip(handler) or "") and identity_grant(token) is not None:
        from .plugin_host.mcp_identity import scope_denied

        error = scope_denied()
        handler._send_json(error.status, {"ok": False, "error": error.message, "code": error.code,
                                          "outcome": error.outcome})
        return
    grant = verify_host_api_token(token)
    if grant is None:
        if require_trusted_source(handler):
            return
        handler._send_json(403, {"ok": False, "error": "宿主 API 令牌无效或插件已停用"})
        return
    if not _is_loopback_peer(_handler_peer_ip(handler) or ""):
        handler._send_json(403, {"ok": False, "error": "宿主 API 仅限本机回环访问"})
        return
    try:
        body = handler._read_json()
        status = {"pid": os.getpid(), "port": getattr(server, "port", None)}
        handler._send_json(200, {"ok": True, **query_host(server.agent, grant, body if isinstance(body, dict) else {},
                                                          gateway_status=status)})
    except (ValueError, TypeError) as exc:
        handler._send_json(400, {"ok": False, "error": str(exc)})
