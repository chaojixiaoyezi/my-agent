# LLM: 请求头仅由显式配置和宿主会话身份生成；禁止覆盖认证/传输边界，主子及辅助请求复用此实现。
# 模块用途: 校验请求头，绑定宿主来源的匿名会话编号与排队 owner；身份不赋予权限、不复制其它客户端。
from __future__ import annotations

import hashlib
import re
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from uuid import UUID, uuid4

from ..common import hot_json

_SESSION: ContextVar[str] = ContextVar("provider_session", default="")
# 仅区分传输链/缓存亲和，不作为owner、线程、账本或授权身份。
_TRANSPORT_PURPOSE: ContextVar[str] = ContextVar("provider_transport_purpose", default="")
# ChatGPT 订阅接口按这个请求头决定提示缓存亲和（官方 Codex codex-rs/core/src/client.rs 的 responses_session_id；
#   codex-api build_session_headers 的头名）。不带它时同一会话的请求会落到不同缓存分片，命中率低。
CHATGPT_SESSION_HEADER_PROTOCOL = "session-id"
# LLM: 探测记账只在该 scope 内生效：宿主在探测前绑定账本与请求身份，http 探测每次真实请求按它记账；
#   没有 scope 的调用（测试直调 backend、旧路径）保持不记账，不改变探测行为与缓存。
_PROBE_ACCOUNTING: ContextVar[object | None] = ContextVar("probe_accounting", default=None)


# LLM: ledger 是唯一模型调用账本；request_id/run_id 决定探测用量归到哪个请求的累计 scope，
#   与主请求收尾的快照同一身份；思考选项只承接同run设置，不授予身份、权限或模型切换。
# 类用途: 保存工具能力探测的账本归属及同一主设置解析出的请求级思考选项，不含密钥或正文。
@dataclass(frozen=True)
class ProbeAccountingScope:
    ledger: object
    request_id: str = ""
    run_id: str = ""
    thinking_disabled: bool = False
    reasoning_effort: str = ""
    # 仅供同一调用的能力判定；不写入账本或传输层。
    owner_home: object | None = None
    tool_schema: str = ""
    verify_schema: bool = False


# LLM: 嵌套探测不可能发生（单线程内 select_tool_protocol 同步调用）；scope 退出必须恢复原值，防止串到相邻请求。
# 函数用途: 在探测调用期间绑定记账范围，退出即恢复。
@contextmanager
def probe_accounting_scope(scope: ProbeAccountingScope):
    token = _PROBE_ACCOUNTING.set(scope)
    try:
        yield
    finally:
        _PROBE_ACCOUNTING.reset(token)


# 函数用途: 读取当前线程的探测记账范围；没有绑定时返回 None（不记账）。
def current_probe_accounting() -> ProbeAccountingScope | None:
    value = _PROBE_ACCOUNTING.get()
    return value if isinstance(value, ProbeAccountingScope) else None
_NAME = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")
_PROTECTED = frozenset({
    "host", "content-length", "transfer-encoding", "connection", "proxy-authorization",
    "proxy-authenticate", "te", "trailer", "upgrade", "accept-encoding", "content-type",
    "authorization", "x-api-key", "x-goog-api-key", "cookie", "set-cookie",
    "chatgpt-account-id", "session_id", "x-client-request-id", "x-codex-window-id", "x-codex-turn-state",
    "forwarded", "x-forwarded-for", "x-real-ip", "cf-connecting-ip",
})


# LLM: 参考 CCSwitch header override 防护；错误只含固定文案，不输出可能含密钥的字段值。
# 函数用途: 拒绝头注入、认证替换和大小写重复，返回独立配置副本。
def validate_headers(value: object) -> dict[str, str]:
    if not isinstance(value, dict) or len(value) > 32:
        raise ValueError("自定义请求头须为最多 32 项的 JSON 对象。")
    result = {}
    seen = set()
    for name, text in value.items():
        if not isinstance(name, str) or not _NAME.fullmatch(name) or len(name) > 128:
            raise ValueError("请求头名称不合法。")
        lower = name.lower()
        if lower in _PROTECTED or lower in seen:
            raise ValueError("请求头重复或属于认证/传输保护字段，请使用专门配置项。")
        if not isinstance(text, str) or len(text) > 4096 or any(ord(c) < 32 or ord(c) > 126 for c in text):
            raise ValueError("请求头值须为不含换行的 ASCII 文本。")
        result[name] = text
        seen.add(lower)
    return result


# LLM: 只读暴露当前线程绑定的稳定会话编号；未绑定时返回空串，绝不生成随机键，供请求体缓存键等公开入口复用。
# 函数用途: 返回当前 provider 会话编号（owner+thread 的 sha256），未绑定会话时返回空串；Responses 请求体用它做提示缓存键。
def current_provider_session() -> str:
    return _SESSION.get()


def current_provider_affinity() -> str:
    """按真实会话与宿主用途派生稳定亲和键；普通/compact调用保持原会话键。"""
    session, purpose = _SESSION.get(), _TRANSPORT_PURPOSE.get()
    if not session or not purpose:
        return session
    return hashlib.sha256(hot_json.dumps([session, "transport-purpose.v1", purpose], ensure_ascii=True).encode()).hexdigest()


@contextmanager
def provider_transport_scope(purpose: str = ""):
    """临时回复独立传输链；退出复位，当前真实线程及公平owner始终不变。"""
    token = _TRANSPORT_PURPOSE.set(purpose)
    try:
        yield
    finally:
        _TRANSPORT_PURPOSE.reset(token)


# LLM: 订阅登录（auth mode=chatgpt）专用的会话编号形态：官方 Codex 根代理的 session-id 头与 prompt_cache_key 是同一个 UUID，
#   服务端按 session-id 把同一会话路由到同一份提示缓存。这里把宿主会话编号（owner+thread 的 sha256）前 128 位排成 UUID：
#   同线程稳定、跨线程不同、不含凭据；未绑定会话返回空串（缓存亲和是优化，不是协议必需），绝不生成随机值。
#   改动同步 test_responses_cache_key 与 test_model_oauth 的订阅用例。
# 函数用途: 返回订阅接口用的会话 UUID；没有绑定宿主会话时返回空串。
def chatgpt_session_uuid() -> str:
    session = current_provider_affinity()
    return str(UUID(hex=session[:32])) if session else ""


# LLM: 动态会话头名称是配置，值永远来自宿主身份，不能接受静态 UUID 冒充会话。
# 函数用途: 校验可选会话头；空字符串表示不附加。
def validate_session_header(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("会话头名称须为字符串。")
    if value:
        validate_headers({value: "session"})
        if value.lower() in {"user-agent", "accept", "anthropic-version"}:
            raise ValueError("会话头不能占用客户端或协议字段。")
    return value


# LLM: 宿主身份决定归属；会话哈希含 thread，公平标签只含 owner，防止多开会话抢占轮转。
#   空身份进入未知桶，嵌套与 context 复制继承归属；退出恢复，不改变权限或请求头。
# 函数用途: 同时绑定稳定会话编号和匿名排队 owner，不改共享 backend。
@contextmanager
def provider_session_scope(owner: tuple[str, ...], thread_id: str):
    from .request_scope import provider_owner_scope

    identity = hashlib.sha256(hot_json.dumps([*owner, thread_id], ensure_ascii=True).encode()).hexdigest() if thread_id else ""
    owner_key = _opaque_owner_key(owner)
    token = _SESSION.set(identity)
    try:
        with provider_owner_scope(owner_key):
            yield
    finally:
        _SESSION.reset(token)


def _provider_owner_parts(agent: object) -> tuple[str, str, str]:
    home = getattr(agent, "home_paths", None)
    return (
        str(getattr(home, "owner_provider", "")),
        str(getattr(home, "owner_kind", "")),
        str(getattr(home, "owner_id", "")),
    )


# LLM: 标签只来自已解析 agent 的 home_paths，不能重读原始通道 user_id；线程入口显式绑定，退出复位。
# 函数用途: 给后台派工和 runner 线程安装同一 owner 公平标签，不改会话、权限或共享后端。
@contextmanager
def provider_agent_owner_scope(agent: object):
    from .request_scope import provider_owner_scope

    owner = _provider_owner_parts(agent)
    with provider_owner_scope(_opaque_owner_key(owner)):
        yield



# LLM: 与会话无关的 owner 哈希只有这一处算法；不透明标签不是鉴权结果，缺身份进未知桶。
# 函数用途: 将宿主 owner 三元组转为匿名公平标签，不存正文或凭据。
def _opaque_owner_key(owner: tuple[str, ...]) -> str:
    return hashlib.sha256(hot_json.dumps(owner, ensure_ascii=True).encode()).hexdigest() if any(owner) else ""


# LLM: 受管Agent的原代次先只收窄绑定并复核，再进入会话；普通Agent无代次时不变，绑定不授予任何权限。
# 函数用途: 在整个工作片外层绑定受管原代次与供应商会话。
@contextmanager
def provider_runtime_scope(agent: object, params: object):
    from ..user_space.managed_owner_generation import (
        bind_managed_owner_generation,
        require_managed_owner_generation,
    )

    with bind_managed_owner_generation(getattr(agent, "_managed_owner_generation", None)):
        require_managed_owner_generation("provider_runtime")
        with _provider_session_runtime_scope(agent, params):
            yield


# LLM: 优先使用宿主 agent_thread_id，子代理不借父 thread；无持久身份的一次独立调用只生成一次临时会话。
# 函数用途: 在整个工作片外层绑定会话，让探针、正文、Compact 和保护线程一致继承。
@contextmanager
def _provider_session_runtime_scope(agent: object, params: object):
    attrs = getattr(params, "task_attributes", None) or {}
    thread_id = str(attrs.get("agent_thread_id") or attrs.get("conversation_thread_id") or "")
    thread_id = thread_id or str(getattr(params, "thread_id", "") or "")
    if not thread_id and _SESSION.get():
        yield
        return
    thread_id = thread_id or str(getattr(params, "run_id", "") or getattr(params, "task_id", "") or uuid4())
    owner = _provider_owner_parts(agent)
    with provider_session_scope(owner, thread_id):
        yield


# LLM: 缺宿主会话时拒绝发送所需 session header，不生成每轮随机 ID 破坏路由和缓存；不热改配置。
# 函数用途: 合并已验证请求头，保留宿主认证，并按需追加会话号。
def request_headers(headers: dict[str, str], custom: dict[str, str], session_header: str) -> dict[str, str]:
    merged = {"User-Agent": "my-agent/1.0", **headers}
    for name, value in validate_headers(custom).items():
        merged = {key: text for key, text in merged.items() if key.lower() != name.lower()}
        merged[name] = value
    if session_header:
        validate_session_header(session_header)
        if not _SESSION.get():
            raise ValueError("此服务商需要会话编号，但当前请求没有绑定宿主会话。")
        merged = {key: text for key, text in merged.items() if key.lower() != session_header.lower()}
        merged[session_header] = current_provider_affinity()
    return merged


# LLM: 只规范化显式 endpoint 后缀，不猜模型或跨域改路由；基础路径前缀必须原样保留。
# 函数用途: 避免粘贴完整接口或 /v1 基础地址时重复拼出 /v1/v1/messages。
def endpoint_parts(base: str, path: str) -> tuple[str, str]:
    base = base.rstrip("/")
    if base.endswith(path):
        return base, ""
    if base.endswith("/v1") and path.startswith("/v1/"):
        return base, path[3:]
    return base, path
