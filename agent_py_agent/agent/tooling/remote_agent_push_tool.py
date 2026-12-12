# LLM: 只发固定/remote-agent/push，凭据只从宿主加密节点库取；原Registry负责审批/操作账，不开放任意HTTP或明文token参数。
# 模块用途: 将事件及脱敏历史单向投递到已配置节点；结果标记连同序列化边界核验，不向操作账回显秘密。
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import re
import socket
import time
import uuid
from collections.abc import Mapping
from dataclasses import fields
from urllib.parse import quote, unquote, urlsplit

from ..common.json_io import locked_json_path
from ..contracts.gates.network_safety import ipv4_projected, private_host_or_ip_is_allowlisted
from ..conversation.remote_push_context import export_remote_context, sanitize_remote_context
from ..gateway_parts.remote_push_service import (
    MAX_PUSH_BYTES,
    RemotePushError,
    persist_push_json,
    read_push_json,
    validate_push_payload,
)
from ..user_space.owner_policy import owner_network_scope
from .models import (
    BaseTool,
    EffectResolverPolicy,
    IdempotencyPolicy,
    ToolAvailability,
    ToolHandlerOutcome,
    ToolModelHints,
    ToolModelSpec,
    ToolRuntimePolicy,
)
from .web_fetch_runtime import FetchRawRequest, PinResult, RawResponseParts, fetch_raw_response


# LLM: 只允许固定单向路径，不接受用户信息、查询、fragment和控制字符；此函数不发DNS或网络请求。
# 函数用途: 校验远端推送URL的协议和闭合路径。
def validate_push_url(url):
    if not isinstance(url, str) or len(url) > 4096 or any(ord(char) < 33 for char in url):
        raise RemotePushError("REMOTE_PUSH_ENDPOINT_INVALID")
    parts = urlsplit(url)
    if (parts.scheme not in {"http", "https"} or not parts.hostname or parts.path != "/remote-agent/push"
            or parts.username is not None or parts.password is not None or parts.query or parts.fragment
            or parts.port == 0):
        raise RemotePushError("REMOTE_PUSH_ENDPOINT_INVALID")
    return url


# LLM: 仅宿主节点管理入口调用，不暴露成模型操作；凭据复用原owner私密密钥派生的Fernet，不落明文。
# 函数用途: 保存当前owner的远端节点及加密Token，供后续别名投递。
def save_remote_endpoint(agent, reference, url, secret, *, allowed_private_hosts=()):
    from ..user_space.task_credentials import _cipher

    validate_push_url(url)
    if (not isinstance(reference, str) or re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", reference) is None
            or not isinstance(secret, str) or not 32 <= len(secret) <= 512
            or not isinstance(allowed_private_hosts, (list, tuple))
            or any(not isinstance(item, str) for item in allowed_private_hosts)):
        raise RemotePushError("REMOTE_PUSH_ENDPOINT_INVALID")
    home = agent.home_paths.owner_home_dir
    encrypted = _cipher(home).encrypt(secret.encode()).decode()
    path = home / "config" / "remote_endpoints.json"
    with locked_json_path(path):
        data = read_push_json(path.parent, path.name)
        data.setdefault("endpoints", {})[reference] = {"endpoint_url": url, "token_ciphertext": encrypted,
            "allowed_private_hosts": list(allowed_private_hosts), "enabled": True}
        persist_push_json(path, data)


# LLM: 显式URL也须匹配已配置的准确目标，不允许模型从另一origin搬凭据；host节点须显式caller ACL，owner节点只给本人。
# 函数用途: 从当前用户或宿主节点库解析目标和密文，不输出凭据。
def resolve_remote_endpoint(agent, params):
    from ..user_space.task_credentials import _cipher

    reference, explicit = params.get("endpoint_ref"), params.get("endpoint_url")
    if bool(reference) == bool(explicit):
        raise RemotePushError("REMOTE_PUSH_ENDPOINT_INVALID")
    home = agent.home_paths.owner_home_dir
    locations = [(home / "config", "remote_endpoints.json", home, False)]
    host_home = resolve_owner_main_home(agent)
    locations.append((agent.home_paths.root / "remote_push", "endpoints.json", host_home, True))
    for root, name, key_home, host in locations:
        endpoints = read_push_json(root, name).get("endpoints", {}) if root.is_dir() else {}
        rows = [endpoints.get(reference)] if reference else [row for row in endpoints.values()
            if isinstance(row, dict) and row.get("endpoint_url") == explicit]
        for row in rows:
            if not isinstance(row, dict) or row.get("enabled") is not True:
                continue
            if host and agent.home_paths.owner_id not in row.get("allowed_callers", ["local/main"]):
                continue
            url = validate_push_url(row["endpoint_url"])
            secret = _cipher(key_home, existing_only=True).decrypt(row["token_ciphertext"].encode()).decode()
            # 只有显式别名才有节点私网许可；直接URL不能借同源配置扩大SSRF范围。
            return url, secret, tuple(row.get("allowed_private_hosts", ())) if reference else ()
    raise RemotePushError("REMOTE_PUSH_ENDPOINT_NOT_CONFIGURED")


# LLM: 规范main home只用于显式host节点密文的解密，不能从模型路径取密钥。
# 函数用途: 取得宿主管理员节点库所用的原加密密钥位置。
def resolve_owner_main_home(agent):
    from ..user_space.owner_resolver import OwnerIdentity, resolve_owner_home

    return resolve_owner_home(agent.home_paths.root, OwnerIdentity.local_main()).home_dir


# LLM: 默认标记仅在原/URL解码秘密不含两端方括号且无四字符包装碰撞时保留；否则选字符及百分号表示不相交的非空隔断。
# 不读凭据库或记录派生片段；字符不相交保证跨标记边界的窗口无法复原秘密，scrub_push_outcome仍守原8字符清洗和机器事实。
# 函数用途: 不依赖字段名长度猜边界，安全时保留可读标记，碰撞时使用与秘密不相交的符号。
def _safe_redaction_marker(secret):
    marker = "[REDACTED_PUSH_SECRET]"
    values = (secret.casefold(), unquote(secret).casefold())
    excluded = set("".join(values))
    # 任一端点字符出现在秘密中，默认标记就不再具备与未知字段名边界的不相交证明。
    if not {"[", "]"} & excluded:
        wrapped = (marker, json.dumps(marker), repr(marker), f'\\"{marker}\\"', f" {marker} ",
                   json.dumps({"": marker}), json.dumps({marker: ""}), json.dumps([marker]),
                   json.dumps({"": marker}, separators=(",", ":")), repr({"": marker}),
                   json.dumps(dict.fromkeys(("reported_output_preview", "error", "detail", "message"), marker)))
        wrapped += tuple(json.dumps(text) for text in wrapped)
        surfaces = {text.casefold() for text in wrapped}
        surfaces.update(quote(text, safe="").casefold() for text in wrapped)
        surfaces.update("".join(f"%{byte:02x}" for byte in text.encode()) for text in wrapped)
        if not any(value[index:index + min(4, len(value))] in surface
                   for value in values if value
                   for index in range(len(value) - min(4, len(value)) + 1) for surface in surfaces):
            return marker
    # 配置秘密至多512字符；只选可打印非字母数字符号，不使用会被JSON转义的引号/反斜杠或百分号。
    for codepoint in range(33, 0x110000):
        char = chr(codepoint)
        if not (char.isprintable() and not char.isalnum() and char not in '\\"\'% ' and char not in excluded):
            continue
        encoded = (f"%{ord(char):02x}", "".join(f"%{byte:02x}" for byte in char.encode()))
        if not any(token in value for token in encoded for value in values):
            return char * 8
    raise ValueError("REMOTE_PUSH_REDACTION_MARKER_UNAVAILABLE")


# LLM: 全部8字符窗口覆盖任意更长片段；核字面/UTF8百分号组合及unquote，整字段清洗并保守选择包装安全标记，不改机器事实。
# 函数用途: 防止出站Token及片段、URL编码变体进入模型结果、恢复提示或操作账预览。
def scrub_push_outcome(result, secret):
    fragments = {secret[index:index + 8] for index in range(max(0, len(secret) - 7))} if len(secret) >= 8 else {secret} - {""}
    characters = {char: "(?:" + re.escape(char) + "|" + "".join(f"%{byte:02x}" for byte in char.encode()) + ")"
                  for char in set(secret)}
    pattern = re.compile("|".join("".join(characters[char] for char in fragment)
                         for fragment in sorted(fragments)), re.IGNORECASE) if fragments else None
    folded_fragments = {fragment.casefold() for fragment in fragments}

    # LLM: 模式仅含固定8字符的有限选择，不枚举所有长度或递归解码；不依赖URL解码对字面百分号的歧义解释。
    # 函数用途: 识别字面/百分号混合片段以及解码后的大小写变体。
    def contains_secret(text):
        if pattern is None:
            return False
        if pattern.search(text):
            return True
        decoded = unquote(text).casefold()
        return any(fragment in decoded for fragment in folded_fragments)

    marker = _safe_redaction_marker(secret)
    # 仍保留原编码模式核验，避免安全标记选择改变已有片段/大小写/混合编码拒绝合同。
    replacement = "" if contains_secret(marker) else marker

    # LLM: 命中后整字段替换，不保留尾段；展示标记碰撞则使用安全非空隔断，二次调用幂等，机器事实不变。
    # 函数用途: 遍历结果文本及嵌套键值，保留布尔、数字及其它宿主机器事实。
    def scrub(value):
        if isinstance(value, str):
            return replacement if contains_secret(value) else value
        if isinstance(value, dict):
            return {scrub(key): scrub(item) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return type(value)(scrub(item) for item in value)
        return value

    for field in fields(result):
        setattr(result, field.name, scrub(getattr(result, field.name)))
    return result


# LLM: 消费原Registry冻结权限，兼容宿主直接调用边界；持久owner上界只可收紧，禁网返回推送专用合同码。
# 函数用途: 在解密节点或DNS前拒绝禁网任务，不能由endpoint_ref或endpoint_url绕过。
def assert_push_network(agent, context):
    if context is not None:
        permissions = context.execution_permission_context or {}
        denied = permissions.get("network_access_mode") == "disabled" or permissions.get("network_enabled") is False
    else:
        boundary = getattr(getattr(agent, "_current_run_params", None), "write_boundary", None)
        boundary = boundary if isinstance(boundary, Mapping) else {}
        effective = boundary.get("effective_permissions") or {}
        denied = boundary.get("network_access_mode") == "disabled" or (
            isinstance(effective, Mapping) and effective.get("network_enabled") is False)
    if denied or getattr(agent, "home_paths", None) is None or not owner_network_scope(agent)[0]:
        raise RemotePushError("REMOTE_AGENT_PUSH_NETWORK_DISABLED", 403)


# LLM: 所有DNS回答先核验再固定连接IP；原地址和IPv4投影各自核白名单，任何一侧的元数据/link-local永久拒绝。
# 函数用途: 为固定单向URL解析安全连接地址，不允许DNS重绑定或代理环境劫持。
def remote_push_pin(url, allowed_private_hosts):
    parts = urlsplit(validate_push_url(url))
    answers = tuple(dict.fromkeys(item[4][0] for item in socket.getaddrinfo(parts.hostname, parts.port or 443,
        type=socket.SOCK_STREAM)))
    if not answers:
        raise RemotePushError("REMOTE_PUSH_ENDPOINT_DENIED")
    for value in answers:
        address = ipaddress.ip_address(value)
        for candidate in {address, ipv4_projected(address) or address}:
            if (candidate.is_link_local or candidate.is_multicast or candidate.is_unspecified
                    or str(candidate) in {"100.100.100.200", "fd00:ec2::254"}):
                raise RemotePushError("REMOTE_PUSH_ENDPOINT_DENIED")
            restricted = (not candidate.is_global or candidate.is_private or candidate.is_loopback or candidate.is_reserved)
            if restricted and not private_host_or_ip_is_allowlisted(str(candidate), allowed_private_hosts):
                raise RemotePushError("REMOTE_PUSH_ENDPOINT_DENIED")
        if parts.scheme != "https" and not private_host_or_ip_is_allowlisted(value, allowed_private_hosts):
            raise RemotePushError("REMOTE_PUSH_ENDPOINT_DENIED")
    return answers[0]


# LLM: 当前请求只签一次nonce/body；resolve_pin只放行第一次解析，同址/异址重定向都在下一跳连接前拒绝。
# 函数用途: 通过既有固定IP/取消/总超时HTTP传输发送一条推送，响应仅作接收回执。
def send_remote_push(url, secret, body, allowed_private_hosts, timeout):
    raw = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    if len(raw) > MAX_PUSH_BYTES:
        raise RemotePushError("REMOTE_PUSH_CONTEXT_TOO_LARGE")
    pin = remote_push_pin(url, allowed_private_hosts)
    timestamp, nonce = str(int(time.time())), uuid.uuid4().hex
    signature = hmac.digest(secret.encode(), f"{timestamp}.{nonce}.{hashlib.sha256(raw).hexdigest()}".encode(), "sha256").hex()
    headers = {"Content-Type": "application/json", "X-Agent-Push-Token": secret,
        "X-Agent-Timestamp": timestamp, "X-Agent-Nonce": nonce, "X-Agent-Signature": signature}
    resolved = False
    # LLM: 每次调用独立闭包只提供一次pin；即使同URL的307/308也不能重放签名POST。
    # 函数用途: 给原HTTP传输提供单次固定地址，任何第二跳立即拒绝。
    def resolve(target):
        nonlocal resolved
        if resolved or target != url:
            return PinResult(None, ToolHandlerOutcome("remote_agent_push", False, "拒绝推送重定向",
                error_code="REMOTE_PUSH_REDIRECT_DENIED", effect_outcome="unknown"))
        resolved = True
        return PinResult(pin, None)

    # LLM: 不返回远端错误正文，避免其回显Token、路径或注入指令；明确HTTP拒绝也不自动重放POST。
    # 函数用途: 将远端HTTP错误压缩成安全的机器回执。
    def http_error(_tool, exc, _max_chars):
        return ToolHandlerOutcome("remote_agent_push", False, f"远端拒绝接收（HTTP {exc.code}）",
            error_code="REMOTE_PUSH_HTTP_REJECTED", result_envelope={"http_status": exc.code}, effect_outcome="unknown")

    result = fetch_raw_response(FetchRawRequest("remote_agent_push", url, "POST", headers, raw, timeout,
        max_bytes=4096, authorization_origin=""), format_http_error=http_error, resolve_pin=resolve)
    if not isinstance(result, RawResponseParts):
        if isinstance(result, ToolHandlerOutcome):
            result.effect_outcome = "unknown"
        return scrub_push_outcome(result, secret)
    try:
        receipt = json.loads(result.body)
        if (result.status != 202 or not isinstance(receipt, dict) or receipt.get("ok") is not True
                or receipt.get("status") != "accepted" or secret in json.dumps(receipt)):
            raise ValueError("invalid receipt")
        public = {key: receipt[key] for key in ("push_id", "thread_id", "run_id", "status")}
        if any(not isinstance(value, str) or re.fullmatch(r"[A-Za-z0-9_.:-]{1,256}", value) is None for value in public.values()):
            raise ValueError("invalid receipt")
        if receipt.get("duplicate") is True:
            public["duplicate"] = True
        return ToolHandlerOutcome("remote_agent_push", True, json.dumps(public, ensure_ascii=False), result_envelope=public)
    except (ValueError, KeyError, TypeError):
        return ToolHandlerOutcome("remote_agent_push", False, "远端接收回执无效，未确认是否入队。",
            error_code="REMOTE_PUSH_RECEIPT_INVALID", effect_outcome="unknown")


# LLM: agent只由组合根绑定；模型仅选择配置别名及事件正文，构造不读盘/解密/联网。
# 类用途: 为主代理和监控提供单向事件投递及上下文分叉工具。
class RemoteAgentPushTool(BaseTool):
    model_spec = ToolModelSpec("remote_agent_push", "向已配置远端节点单向投递事件；只返回接收回执，不查询报告。",
        {"type": "object", "properties": {
            "endpoint_ref": {"type": "string", "description": "宿主已登记的远端节点配置别名（优先于 endpoint_url 使用）。"},
            "endpoint_url": {"type": "string", "description": "已配置白名单允许的目标远端节点 HTTPS/HTTP 接收地址；通常省略并改用 endpoint_ref。"},
            "target_owner": {"type": "string", "description": "远端节点上的目标接收者 owner 标识（如 local/alice）。"},
            "instruction": {"type": "string", "description": "单向投递给远端代理处理的明确任务指令正文。"},
            "title": {"type": "string", "description": "可选远端会话或事件简短标题。"},
            "idempotency_key": {"type": "string", "description": "本次推送的业务幂等键；同一事件重试须保持不变以防重复入队。"},
            "source_thread_id": {"type": "string", "description": "可选本端来源会话 thread_id，需属于当前 owner 方可附加脱敏上下文。"},
            "thread_reuse_key": {"type": "string", "description": "thread_mode=reuse_key 时用于复用远端同一会话的稳定键。"},
            "thread_mode": {"type": "string", "enum": ["new_thread", "reuse_key"], "description": "远端会话投递模式：new_thread 新建会话，reuse_key 按 thread_reuse_key 复用会话。"},
            "context_payload": {"type": "object", "description": "随事件单向附带的结构化脱敏上下文字典（勿放密钥或原始凭据）。"}},
         "required": ["target_owner", "instruction", "idempotency_key"], "additionalProperties": False},
        hints=ToolModelHints(category="network",
            use_cases=(
                "向宿主已配置信任的远端 my-agent 节点单向推送告警事件或跟进指令",
                "将当前会话脱敏上下文摘要分叉投递给远端节点异步处理",
            ),
            avoid_when=(
                "同一宿主本用户不同会话间发消息或派任务时用 send_session_message / create_session_task",
                "本会话内并行拆分子任务时用 create_subagents；跨用户投递脚本/Skill 资产时用 asset_delivery",
            ),
            keywords=("远端", "推送", "节点", "事件", "remote", "push"),
            examples=(
                '{"target_owner":"local/alice","endpoint_ref":"ops-node","instruction":"核查最新巡检告警并汇总","idempotency_key":"alert-20261114-01"}',
            ),
            default_deferred=True, deferred_summary="单向推送事件与脱敏上下文到已配置节点"))
    runtime_policy = ToolRuntimePolicy(effect_resolver=EffectResolverPolicy(default_effect="mutating"),
        idempotency_policy=IdempotencyPolicy(scope="business"))

    # LLM: agent是当前owner实际依赖，不接收模型注入；无IO副作用。
    # 函数用途: 绑定所属用户的节点密钥和会话库。
    def __init__(self, agent, *, timeout=15):
        self.agent, self.timeout = agent, timeout

    # LLM: 无agent时不猜root；只报告组合根是否接线，不读私密配置。
    # 函数用途: 让未接入宿主的纯Registry明确显示不可用。
    def availability(self):
        return ToolAvailability.ready() if self.agent is not None else ToolAvailability.unavailable("未接入宿主节点配置")

    # LLM: 业务幂等域覆盖节点、owner和显式键；正文变更由远端同键摘要冲突拒绝，原工具操作账仍核完整参数。
    # 函数用途: 为同一投递生成稳定的内部操作身份。
    def business_idempotency_key(self, params):
        return hashlib.sha256(json.dumps([params.get(key) for key in
            ("endpoint_ref", "endpoint_url", "target_owner", "idempotency_key")], sort_keys=True).encode()).hexdigest()

    # LLM: 正式Registry入口仅运输本次冻结权限，不改共享handler或读取别的并发任务边界。
    # 函数用途: 将宿主网络开关传给当前一次投递。
    def execute_scoped(self, params, context):
        return self.execute(params, _context=context)

    # LLM: 网络门在凭据/DNS前，source所有权在外发前；成功与失败都在原操作账记录之前统一脱敏，不重试未知效果。
    # 函数用途: 发送事件，按需携带原会话上下文，并返回短接收结果。
    def execute(self, params, *, _context=None):
        from cryptography.fernet import InvalidToken

        sending, secret = False, ""
        try:
            if self.agent is None:
                raise RemotePushError("REMOTE_PUSH_UNAVAILABLE")
            assert_push_network(self.agent, _context)
            snapshot = None
            if params.get("source_thread_id"):
                snapshot = export_remote_context(self.agent.conversation_store, params["source_thread_id"], self.agent.home_paths.owner_id)
            url, secret, allowed = resolve_remote_endpoint(self.agent, params)
            body = {key: value for key, value in params.items() if key not in {"endpoint_ref", "endpoint_url", "source_thread_id"}}
            if snapshot is not None:
                body["context_snapshot"] = snapshot
            body = validate_push_payload(sanitize_remote_context(body, secrets=(secret,)))
            sending = True
            return scrub_push_outcome(send_remote_push(url, secret, body, allowed, self.timeout), secret)
        except (OSError, ValueError, TypeError, KeyError, RuntimeError, InvalidToken) as exc:
            code = exc.error_code if isinstance(exc, RemotePushError) else str(exc) if str(exc) in {
                "REMOTE_PUSH_SOURCE_THREAD_DENIED", "REMOTE_PUSH_CONTEXT_TOO_LARGE"} else "REMOTE_PUSH_UNAVAILABLE"
            next_action = {
                "REMOTE_PUSH_ENDPOINT_INVALID": "已登记的 endpoint_ref 与 endpoint_url 二选一，请核对并只填一项。",
                "REMOTE_PUSH_ENDPOINT_NOT_CONFIGURED": "未找到可用节点，请核对已授权的节点别名或完整接收地址。",
                "REMOTE_AGENT_PUSH_NETWORK_DISABLED": "当前范围禁止联网，请停止推送并说明所需网络权限。",
                "REMOTE_PUSH_SOURCE_THREAD_DENIED": "请核对本人的 source_thread_id，不附带会话时省略。",
                "REMOTE_PUSH_CONTEXT_TOO_LARGE": "请缩减附带上下文并核对接收状态。",
                "REMOTE_PUSH_ENDPOINT_DENIED": "节点地址不在允许范围，请核对已授权的节点别名。",
            }.get(code, "请核对节点配置和接收状态，勿盲目重发。")
            return scrub_push_outcome(ToolHandlerOutcome("remote_agent_push", False, code, error_code=code,
                next_action=next_action, effect_outcome="unknown" if sending else "not_started"), secret)
