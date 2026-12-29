

# LLM: 飞书入站返回显式 accepted/ignored/retryable；未核验或落盘失败不得提交运输去重，原锁与 owner 仍守权限。
# 模块用途: 管理飞书受理与固定认证接口，附件只消费已核验bytes并禁止重定向；实时投影WS健康，不创建第二队列或状态账。
from __future__ import annotations

import hashlib
import http.client
import json
import logging
import socket
import sqlite3
import threading
import time
import urllib.error
import urllib.request
import weakref
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import Future
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler
from io import BytesIO
from pathlib import Path
from typing import Any
from urllib.parse import quote

from ..common.authenticated_http import NoAuthenticatedRedirect
from ..common.authenticated_http import open_authenticated_request as _open_authenticated_request
from ..common.nofollow_fs import private_file_parts, resolve_owner_path, write_bytes_atomic_beneath
from ..common.strict_json import decode_strict_json, load_strict_json
from ..conversation.channels import UrgentOutcome, urgent_reason_text
from ..gateway_parts.bounded_http_server import GatewayBoundedHTTPServer
from ..settings.config import (
    DEFAULT_FEISHU_MEDIA_DOWNLOAD_TIMEOUT_SECONDS,
    MAX_IM_INGRESS_STAGE_WORKER_COUNT,
    AgentConfig,
)
from ..settings.live_switches import refresh_live_switches
from ..user_space.home_layout import home_paths
from .base import BaseChannelAdapter
from .feishu_attachment import FeishuAttachmentMixin
from .feishu_media import (
    MAX_FILE_BYTES,
    MAX_IMAGE_BYTES,
    build_multipart,
    file_message_type,
    file_upload_type,
    safe_media_filename,
    stream_multipart,
)
from .feishu_observations import FeishuObservationMixin
from .feishu_receipt_policy import FEISHU_REPLAY_WINDOW_SECONDS
from .feishu_receipt_policy import recipient_rejection as _recipient_rejection
from .feishu_render import build_outbound_payload, split_message, strip_markdown_to_plain_text
from .feishu_typing import FeishuTypingMixin
from .feishu_unlock_queue import FeishuPendingAuth, FeishuUnlockQueue, FeishuUnlockResumeMixin
from .inbound_images import InboundMediaInputError
from .protocol import (
    FeishuEventDisposition,
    IncomingMessage,
    OutgoingMessage,
    accepts_kwarg,
    feishu_to_incoming,
    parse_feishu_conversation_address,
    provider_message_reference,
)

logger = logging.getLogger(__name__)

_FEIHSU_API_BASE = "https://open.feishu.cn/open-apis"
# 幂等发送最多尝试 3 次：飞书接口偶发网络错误时重发，靠 message_id 去重防止重复投递。
_FEISHU_IDEMPOTENT_SEND_ATTEMPT_COUNT = 3
_FEISHU_RETRYABLE_HTTP_STATUS = frozenset({408, 429, 500, 502, 503, 504})
# 飞书说"太快了"的业务码；它和 HTTP 429 都表示这次请求没有执行。
_FEISHU_TOO_FAST_CODE = 99991400
# 飞书一次加急最多收 200 个人。
_FEISHU_URGENT_CALL_MEMBERS = 200
# 飞书发送失败时最多解析 16 KiB 错误体；超限不作为收件人拒绝的依据。
_SEND_ERROR_BYTES = 16_384
_FEISHU_IDENTITY_NAME_WRITE_BUSY = "FEISHU_IDENTITY_NAME_WRITE_BUSY"


def _token_expiry(seconds: float) -> tuple[float, float]:
    return time.time() + seconds, time.monotonic() + seconds


# 墙钟被拨回后，只按墙钟会把过期凭证多用拨回的那一段；虚拟机暂停时单调钟又不走。两个钟都没到期才继续用。
def _token_usable(expires_at: tuple[float, float]) -> bool:
    return time.time() < expires_at[0] - 60 and time.monotonic() < expires_at[1] - 60


@dataclass
class _TokenRefresh:
    token: str | None = None
    expires_at: tuple[float, float] = (0.0, 0.0)
    retry_at: float = 0.0
    # 最近一次飞书拒绝这组应用凭证时的数字码；取到凭证或只是连不上时为空。
    refused_code: int | None = None
    inflight: bool = False
    done: threading.Event = field(default_factory=threading.Event)


_TOKEN_REFRESH_LOCK = threading.Lock()
_TOKEN_REFRESHES: dict[tuple[str, str], _TokenRefresh] = {}


@dataclass
class _SharedConnection:
    home: str
    ready: threading.Event = field(default_factory=threading.Event)
    adapters: weakref.WeakSet = field(default_factory=weakref.WeakSet)
    client: Any = None
    thread: Any = None
    failed: bool = False
    stopping: bool = False
    closer: Any = None
    closing_started: threading.Event = field(default_factory=threading.Event)


_CONNECTIONS_LOCK = threading.Lock()
_CONNECTIONS: dict[tuple[str, str], _SharedConnection] = {}


# LLM: 同key共享运输采用全组停止；全局锁内只发布停止事实和唯一closer，调用方必须在锁外启动/等待。
# 函数用途: 让所有共享成员及新实例看到同一关闭屏障，不能因执行线程先退出就遗失SDK关闭责任。
def _reserve_shared_connection_stop(shared: _SharedConnection):
    with _CONNECTIONS_LOCK:
        shared.stopping = True
        start_closer = shared.closer is None
        if start_closer:
            def close_shared():
                try:
                    shared.client.close()
                except Exception as exc:
                    logger.warning('停止共享飞书运输失败 error_type=%s', type(exc).__name__)

            shared.closer = threading.Thread(target=close_shared, daemon=True)
        for member in tuple(shared.adapters):
            if getattr(member, '_shared_connection', None) is shared:
                member._running = False
                member._stop_event.set()
                member._ws_client, member._ws_thread = shared.client, shared.thread
                member._closing_thread = shared.closer
                member._closing_started = shared.closing_started
        return shared.closer, start_closer, shared.closing_started


# LLM: 标准 API 出站共用此入口；GET 不携带请求体，POST/PUT 仍发送 JSON，凭据只进认证头，不作为正文或日志。
# 函数用途: 调用机器人信息与消息接口，默认十秒超时；有总预算的成员查询显式传入剩余时间。
def _feishu_msg_api(method: str, path: str, body: dict[str, Any], token: str, *, timeout: float = 10) -> dict[str, Any]:
    """统一飞书消息 API 调用；GET 不携带正文，其余方法发送 JSON，返回响应对象。"""
    req = urllib.request.Request(
        f"{_FEIHSU_API_BASE}{path}",
        data=None if method in {"GET", "DELETE"} else json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json; charset=utf-8", "Authorization": f"Bearer {token}"},
        method=method,
    )
    if method == 'POST' and (path.startswith('/im/v1/messages?') or path.endswith('/reply')):
        return _post_feishu_message(req, timeout)
    if method == 'PATCH' and '/urgent_' in path:
        return _request_urgent(req, timeout)
    with open_authenticated_request(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def _provider_code(result: object) -> int | None:
    code = result.get('code') if isinstance(result, dict) else None
    return code if type(code) is int else None


def _log_send_failure(status: int | None, code: int | None) -> None:
    status = int(status) if isinstance(status, int) and 100 <= status <= 599 else None
    logger.error('飞书 send_message 失败 http_status=%s provider_code=%s', status, code)


class _SendFailure(dict):
    """业务错误只向上交付数值；HTTP 状态不取自供应商正文。"""

    def __init__(self, status: int | None, code: int | None):
        super().__init__(code=code)
        self.http_status = status


def _post_feishu_message(request: urllib.request.Request, timeout: float) -> dict[str, Any]:
    status = None
    try:
        with open_authenticated_request(request, timeout=timeout) as response:
            status = getattr(response, 'status', None)
            raw = response.read()
        result = decode_strict_json(raw)
        if _provider_code(result) == 0:
            return result
        # 成功响应可能含长消息回显；错误体必须有界，畸形或超限时不提供拒收证明。
        return _SendFailure(status, _send_error_code(raw))
    except Exception as exc:
        code = None
        if isinstance(exc, urllib.error.HTTPError):
            status = exc.code
            code = _http_error_code(exc)
        # 一次 POST 只记一次数字。异常继续原样上抛，由原 UUID 逻辑判断是否重试。
        exc._feishu_send_code = code
        _log_send_failure(status, code)
        raise


class _UrgentRefused(Exception):
    """飞书明确拒绝了这次加急，没有打扰任何人；只带 HTTP 状态和数字码。"""

    def __init__(self, status: int, code: int | None):
        super().__init__(f'FEISHU_URGENT_REFUSED http_status={status} provider_code={code}')
        self.code = code
        self.rate_limited = status == 429 or code == _FEISHU_TOO_FAST_CODE


# LLM: 只有带数字码的 4xx/200 答复和 429 才算明确拒绝；5xx、断线、超时和读不懂的正文都说不清有没有打出去，原样上抛，由调用方记成 unknown。
# 函数用途: 发出一次加急请求，明确拒绝时抛出数字码，正文不外传。
def _request_urgent(request: urllib.request.Request, timeout: float) -> dict[str, Any]:
    try:
        with open_authenticated_request(request, timeout=timeout) as response:
            status, raw = response.status, response.read()
        result = decode_strict_json(raw)
        code = _provider_code(result)
    except urllib.error.HTTPError as exc:
        status, code = exc.code, _http_error_code(exc)
        if status >= 500 or code is None and status != 429:
            raise
    if code == 0:
        return result
    if code is None and status != 429:
        raise ValueError('FEISHU_URGENT_ANSWER_UNREADABLE')
    raise _UrgentRefused(status, code)


def _send_error_code(raw: bytes) -> int | None:
    return _provider_code(load_strict_json(raw)) if len(raw) <= _SEND_ERROR_BYTES else None


def _http_error_code(error: urllib.error.HTTPError) -> int | None:
    try:
        with error:
            return _send_error_code(error.read(_SEND_ERROR_BYTES + 1))
    except (OSError, ValueError, TypeError, RecursionError, http.client.HTTPException):
        return None


def _send_succeeded(result: dict) -> bool:
    code = _provider_code(result)
    if code == 0:
        return True
    _log_send_failure(getattr(result, 'http_status', None), code)
    return False


# LLM: 只读取明确 message_id，不查历史；caller 必须核验 exact ID/chat/deleted/topic。凭据不进入响应事实。
# 函数用途: 用现有宿主认证单次查询被引用消息，认证不可用返回安全结构化原因。
def _fetch_message_by_id(adapter: Any, message_id: str) -> dict[str, Any]:
    from .feishu_quoted_media import FeishuQuotedMediaError

    token = adapter._get_tenant_access_token()
    if not token:
        raise FeishuQuotedMediaError('FEISHU_QUOTED_MEDIA_AUTH_UNAVAILABLE')
    return _feishu_msg_api('GET', '/im/v1/messages/' + quote(message_id, safe=''), {}, token)


def _feishu_msg_api_with_retry(
    method: str,
    path: str,
    body: dict[str, Any],
    token: str,
    *,
    require_active: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """只在请求带飞书原生 uuid 时重试传输故障，所有尝试复用同一 uuid；加急没有 uuid，只在飞书明确答复限流时再试。"""
    idempotent = bool(str(body.get("uuid") or "").strip())
    for attempt in range(_FEISHU_IDEMPOTENT_SEND_ATTEMPT_COUNT):
        if require_active is not None:
            require_active()
        _require_current_delivery()
        try:
            return _feishu_msg_api(method, path, body, token)
        except Exception as exc:
            if (
                attempt >= _FEISHU_IDEMPOTENT_SEND_ATTEMPT_COUNT - 1
                or not _feishu_retryable_send_error(exc, idempotent)
            ):
                raise
            time.sleep(float(2**attempt))
    raise RuntimeError("unreachable Feishu send retry state")


def _require_current_delivery() -> None:
    from ..delivery.registry import current_component_delivery

    state = current_component_delivery()
    if state is not None and state.require_current is not None:
        state.require_current()


def _feishu_retryable_send_error(exc: Exception, idempotent: bool) -> bool:
    if isinstance(exc, _UrgentRefused):
        return exc.rate_limited
    if not idempotent:
        return False
    if isinstance(exc, urllib.error.HTTPError):
        return int(getattr(exc, "code", 0) or 0) in _FEISHU_RETRYABLE_HTTP_STATUS
    return isinstance(
        exc,
        (TimeoutError, ConnectionError, urllib.error.URLError),
    )


def _feishu_request_uuid(
    idempotency_key: str,
    *,
    component: str,
    index: int,
) -> str:
    """飞书 uuid 最长 50 字符；每个长消息分片派生独立且可重放的 48 位值。"""
    key = str(idempotency_key or "").strip()
    if not key:
        return ""
    payload = f"{key}:{component}:{max(0, int(index))}".encode()
    return hashlib.sha256(payload).hexdigest()[:48]


def feishu_reply_fragment_uuid(idempotency_key: str, index: int) -> str:
    """为持久回复计划投影指定分片的飞书幂等键。"""
    return _feishu_request_uuid(idempotency_key, component='reply', index=index)


def _message_body(
    *,
    receive_id: str,
    msg_type: str,
    content: str,
    uuid_value: str,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "receive_id": receive_id,
        "msg_type": msg_type,
        "content": content,
    }
    if uuid_value:
        body["uuid"] = uuid_value
    return body


def _send_with_fallback(text: str, send: Callable[[str, str], dict[str, Any]], *,
                        component_id: str = '', message_key: str = '', provider=None, require_message_id: bool = False):
    """每段发送先提交原组件事实，未知响应不改正文或幂等键重发。"""
    from ..delivery.registry import current_component_delivery

    msg_type, content_json = build_outbound_payload(text)
    state = current_component_delivery() if component_id else None
    receipt = None
    if state is not None:
        receipt = state.ensure(component_id, message_key, hashlib.sha256(text.encode()).hexdigest())
        if receipt:
            return receipt
        prepared = state.before_send(receipt, provider)
        if prepared is None:
            return state.receipts[component_id]
        receipt = prepared
    result = send(msg_type, content_json)
    if _send_succeeded(result):
        return _confirm_feishu_fragment(state, receipt, result, require_message_id=require_message_id)
    if require_message_id:
        return receipt
    if msg_type == 'post' and type(result.get('code')) is int:
        fallback = json.dumps({'text': strip_markdown_to_plain_text(text)}, ensure_ascii=False)
        result = send('text', fallback)
        if _send_succeeded(result):
            return _confirm_feishu_fragment(state, receipt, result, require_message_id=require_message_id)
    return state.finish(receipt, result) if state is not None else False


def _confirm_feishu_fragment(state, receipt, result: dict, *, require_message_id: bool):
    if state is None:
        return True
    data = result.get('data')
    remote_id = data.get('message_id') if isinstance(data, dict) else None
    if require_message_id and (not isinstance(remote_id, str) or not remote_id.strip()):
        # 成功状态缺少供应商证明，保留发送前已经持久化的不确定结果。
        return receipt
    return state.finish(receipt, result)


# LLM: 地址来自原owner/origin投影；内部topic必须先由授权绑定选basechat，运输不自行剥topic借权，不回落管理员。
# 函数用途: 选择供应商接收编号类型，原始topic或坏群地址在发请求前拒绝。
def _message_send_path(target: str, *, union_id: bool = False) -> str:
    if union_id:
        # 通知机器人是另一个应用：只认跨应用通用的 union_id，拿 agent 机器人的 open_id 来发会找错人或被拒。
        if target.startswith('on_') and len(target) > 3:
            return '/im/v1/messages?receive_id_type=union_id'
        raise ValueError('CHANNEL_TARGET_INVALID')
    if target.startswith('ou_') and len(target) > 3:
        return '/im/v1/messages?receive_id_type=open_id'
    if target.startswith('oc_') and len(target) > 3:
        _chat, topic = parse_feishu_conversation_address(target)
        if topic:
            raise ValueError('CHANNEL_TARGET_INVALID')
        return '/im/v1/messages?receive_id_type=chat_id'
    raise ValueError('CHANNEL_TARGET_INVALID')


# LLM: 普通发送按准确接收编号构造一次逻辑消息，markdown 回落仍共用原 uuid；不能改变投递目标。
# 函数用途: 向用户或原群发送渲染后的文字。
def _send_feishu_rendered(
    user_id: str, text: str, token: str, uuid_value: str = '', *,
    component_id: str = '', provider=None, union_id: bool = False,
):
    """普通文字沿原渲染发送，可选记录同一分片的提供方事实。"""
    from ..delivery.registry import current_component_delivery

    def send(kind, content):
        try:
            result = _feishu_msg_api_with_retry(
                'POST', _message_send_path(user_id, union_id=union_id),
                _message_body(receive_id=user_id, msg_type=kind, content=content, uuid_value=uuid_value), token)
        except urllib.error.HTTPError as exc:
            # 不把 429、5xx 或认证错误正文中的码当作收件人拒绝。
            code = getattr(exc, '_feishu_send_code', None)
            if not component_id or exc.code != 400 or not _recipient_rejection(user_id, code):
                raise
        else:
            code = _provider_code(result)
            status = getattr(result, 'http_status', None)
            if not component_id or status not in (None, 200) or not _recipient_rejection(user_id, code):
                return result
            _log_send_failure(status, code)
        # 只保存明确的数字回执；不降级为纯文本再投，也不向同一无效地址发送后续分片。
        state = current_component_delivery()
        if state is not None:
            state.save(replace(state.receipts[component_id], phase='recipient_rejected',
                               effect_outcome='not_started', provider_code=code))
        raise _RecipientRejected

    return _send_with_fallback(text, send, component_id=component_id, message_key=uuid_value, provider=provider)


class _RecipientRejected(Exception):
    pass


def _reply_feishu_rendered(
    reply_to: str, text: str, token: str, uuid_value: str = '', *,
    require_active: Callable[[], None] | None = None,
    reply_in_thread: bool | None = None, component_id: str = '', provider=None, require_message_id: bool = False,
):
    """所有分片共用原锚点；话题策略只在提供方边界映射。"""
    def check_dispatch() -> None:
        from ..delivery.registry import current_component_delivery, provider_replay_allowed

        if require_active is not None:
            require_active()
        state = current_component_delivery()
        if require_message_id and (state is None or not provider_replay_allowed(provider, state.receipts[component_id])):
            raise RuntimeError('FEISHU_FRAGMENT_RECONCILIATION_REQUIRED')

    return _send_with_fallback(text, lambda mt, cj: _feishu_msg_api_with_retry(
        'POST', f'/im/v1/messages/{reply_to}/reply',
        {'msg_type': mt, 'content': cj, **({'uuid': uuid_value} if uuid_value else {}),
         **({'reply_in_thread': reply_in_thread} if reply_in_thread is not None else {})}, token,
        **({'require_active': check_dispatch} if require_active is not None or require_message_id else {})),
        component_id=component_id, message_key=uuid_value, provider=provider, require_message_id=require_message_id)


# LLM: 旧直接Path调用也要一次no-follow读成bytes，不在上传时重读；正式Delivery的同hash冻结内容走_upload_feishu_bytes。
# 函数用途: 保留直接附件调用的本地接口，安全读取后交同一bytes上传器；不会跟随符号链接。
def _upload_feishu(path: Path, kind: str, fields: dict[str, str], token: str) -> str | None:
    from ..common.nofollow_fs import read_bytes_beneath

    max_bytes = MAX_IMAGE_BYTES if kind == "image" else MAX_FILE_BYTES
    absolute = resolve_owner_path(path.parent) / path.name
    blob = read_bytes_beneath(Path(absolute.anchor), absolute.parts[1:], max_bytes=max_bytes, require_dir_fd=True)
    return _upload_feishu_bytes(blob, path.name, kind, fields, token) if blob is not None else None


# LLM: blob来自本次真实安全读；上传同一不可变bytes且限实际长度，固定认证接口禁止第二跳，失败日志不带API正文。
# 函数用途: 用原multipart格式上传已冻结附件字节，保留文件名、类型和供应商key，绝不重新打开path。
def _upload_feishu_bytes(blob: bytes, name: str, kind: str, fields: dict[str, str], token: str) -> str | None:
    if len(blob) > (MAX_IMAGE_BYTES if kind == 'image' else MAX_FILE_BYTES):
        return None
    body, content_type = build_multipart(fields, kind, name, blob)
    return _upload_feishu_multipart(kind, body, len(body), content_type, token)


def _upload_feishu_snapshot(item, name: str, kind: str, fields: dict[str, str], token: str) -> str | None:
    if item.size > (MAX_IMAGE_BYTES if kind == 'image' else MAX_FILE_BYTES):
        return None
    body, content_type, length = stream_multipart(fields, kind, name, item.iter_chunks(), item.size)
    return _upload_feishu_multipart(kind, body, length, content_type, token)


def _upload_feishu_multipart(kind, body, length, content_type, token):
    req = urllib.request.Request(f"{_FEIHSU_API_BASE}/im/v1/{kind}s", data=body,
        headers={"Content-Type": content_type, "Content-Length": str(length), "Authorization": f"Bearer {token}"})
    with open_authenticated_request(req, timeout=30) as resp:
        result = json.loads(resp.read().decode("utf-8", "replace"))
    data = result.get("data") or {}
    key = str(data.get("image_key") or data.get("file_key") or "")
    if key:
        return key
    logger.error('飞书上传失败 provider_code=%s', result.get('code') if type(result.get('code')) is int else None)
    return None


# LLM: 附件与文字共用原地址类型判断和 uuid，群目标不能降级为管理员 open_id。
# 函数用途: 向已授权的用户或群发送图片、文件和音视频。
def _send_feishu_media(
    user_id: str,
    msg_type: str,
    content: dict[str, str],
    token: str,
    uuid_value: str = "",
    *, reply_to: str = '', reply_in_thread: bool | None = None,
    component_receipt=None, provider=None,
) -> bool:
    """发图片/文件/音视频消息(content 含 image_key/file_key)。"""
    from ..delivery.registry import current_component_delivery

    state = current_component_delivery() if component_receipt is not None else None
    if state is not None:
        if component_receipt:
            return component_receipt
        prepared = state.before_send(component_receipt, provider)
        if prepared is None:
            return state.receipts[component_receipt.component_id]
        component_receipt = prepared
    body = _message_body(receive_id=user_id, msg_type=msg_type,
        content=json.dumps(content, ensure_ascii=False), uuid_value=uuid_value)
    if reply_to:
        body.pop('receive_id', None)
    if reply_in_thread is not None:
        body['reply_in_thread'] = reply_in_thread
    result = _feishu_msg_api_with_retry(
        "POST",
        f'/im/v1/messages/{reply_to}/reply' if reply_to else _message_send_path(user_id),
        body,
        token,
    )
    success = _send_succeeded(result)
    return state.finish(component_receipt, result) if state is not None else success


def _send_feishu_image(
    user_id: str,
    path: Path,
    token: str,
    idempotency_key: str = "",
) -> bool:
    key = _upload_feishu(path, "image", {"image_type": "message"}, token)
    return bool(key) and _send_feishu_media(
        user_id,
        "image",
        {"image_key": key},
        token,
        _feishu_request_uuid(idempotency_key, component="image", index=0),
    )


def _send_feishu_file(
    user_id: str,
    path: Path,
    token: str,
    idempotency_key: str = "",
) -> bool:
    fields = {"file_type": file_upload_type(path), "file_name": path.name}
    key = _upload_feishu(path, "file", fields, token)
    return bool(key) and _send_feishu_media(
        user_id,
        file_message_type(path),
        {"file_key": key},
        token,
        _feishu_request_uuid(idempotency_key, component="file", index=0),
    )


class FeishuMediaDeadlineExceeded(TimeoutError):
    error_code = "FEISHU_MEDIA_DOWNLOAD_DEADLINE_EXCEEDED"
    effect_outcome = "not_started"
    action = "系统将自动重试附件下载；若持续失败，请检查飞书网络连接或重新发送较小的附件。"

    def __init__(self) -> None:
        super().__init__(f"{self.error_code} 飞书附件下载已超时，当前附件尚未落盘。{self.action}")


_MEDIA_DEADLINE: ContextVar[float | None] = ContextVar("feishu_media_deadline", default=None)
_MEDIA_RESOLVER_SLOTS = threading.BoundedSemaphore(MAX_IM_INGRESS_STAGE_WORKER_COUNT)


def _media_time_left(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise FeishuMediaDeadlineExceeded()
    return remaining


def _resolve_media_address(address, deadline: float):
    try:
        return socket.getaddrinfo(*address, type=socket.SOCK_STREAM, flags=socket.AI_NUMERICHOST)
    except socket.gaierror:
        pass

    # 系统 DNS 不支持取消，直到解析调用实际退出才释放并发名额。
    if not _MEDIA_RESOLVER_SLOTS.acquire(timeout=_media_time_left(deadline)):
        raise FeishuMediaDeadlineExceeded()
    result = Future()

    def resolve():
        try:
            result.set_result(socket.getaddrinfo(*address, type=socket.SOCK_STREAM))
        except BaseException as exc:
            result.set_exception(exc)
        finally:
            _MEDIA_RESOLVER_SLOTS.release()

    try:
        threading.Thread(target=resolve, name="feishu-media-dns", daemon=True).start()
    except BaseException:
        _MEDIA_RESOLVER_SLOTS.release()
        raise
    try:
        return result.result(timeout=_media_time_left(deadline))
    except TimeoutError as exc:
        raise FeishuMediaDeadlineExceeded() from exc


def _connect_media_socket(address, timeout: float, source_address, deadline: float):
    error = OSError("No Feishu media addresses resolved")
    for family, kind, protocol, _, endpoint in _resolve_media_address(address, deadline):
        sock = socket.socket(family, kind, protocol)
        try:
            sock.settimeout(min(timeout, _media_time_left(deadline)))
            if source_address:
                sock.bind(source_address)
            sock.connect(endpoint)
            return sock
        except OSError as exc:
            sock.close()
            error = exc
    raise error


@contextmanager
def _open_media_request(request: urllib.request.Request, timeout: float, deadline: float):
    def connection_factory(host, *, timeout, context=None):
        if context is None:
            connection = http.client.HTTPConnection(host, timeout=timeout)
        else:
            connection = http.client.HTTPSConnection(host, timeout=timeout, context=context)
        connection._create_connection = connect
        return connection

    def connect(address, connect_timeout, source_address=None):
        sock = _connect_media_socket(address, connect_timeout, source_address, deadline)
        try:
            # 保留同一连接的副本，TLS 接管原描述符后仍可在截止时中断读写。
            interrupt_socket = sock.dup()
            try:
                watchdog = threading.Timer(_media_time_left(deadline), interrupt, args=(interrupt_socket,))
                watchdog.start()
            except BaseException:
                interrupt_socket.close()
                raise
            connections.append((watchdog, interrupt_socket))
            return sock
        except BaseException:
            sock.close()
            raise

    def interrupt(sock):
        with suppress(OSError):
            sock.shutdown(socket.SHUT_RDWR)

    class HttpHandler(urllib.request.HTTPHandler):
        def http_open(self, req):
            return self.do_open(connection_factory, req)

    class HttpsHandler(urllib.request.HTTPSHandler):
        def https_open(self, req):
            return self.do_open(connection_factory, req, context=self._context)

    connections = []
    try:
        opener = urllib.request.build_opener(NoAuthenticatedRedirect(), HttpHandler(), HttpsHandler())
        with opener.open(request, timeout=min(timeout, _media_time_left(deadline))) as response:
            _media_time_left(deadline)
            yield response
            _media_time_left(deadline)
    except (OSError, http.client.HTTPException) as exc:
        if time.monotonic() >= deadline:
            if isinstance(exc, urllib.error.HTTPError):
                exc.close()
            raise FeishuMediaDeadlineExceeded() from exc
        raise
    finally:
        for watchdog, sock in connections:
            watchdog.cancel()
            watchdog.join()
            sock.close()


def open_authenticated_request(request: urllib.request.Request, *, timeout: float):
    deadline = _MEDIA_DEADLINE.get()
    if deadline is None:
        return _open_authenticated_request(request, timeout=timeout)
    return _open_media_request(request, timeout, deadline)


# LLM: 原认证请求禁止重定向；实际读取有界，明确超限及主消息永久资源失效(400/404/410)抛typed输入错误，暂态/401/403仍返回None，不输出正文/token。
# 函数用途: 从原消息资源API下载有界附件；图片可使用本条剩余额度，普通文件保留原类型上限。
def _fetch_feishu_resource(
    message_id: str,
    key: str,
    kind: str,
    token: str,
    *,
    max_bytes: int | None = None,
    strict_resource: bool = False,
) -> bytes | None:
    """下载入站媒体 bytes;失败 None。"""
    req = urllib.request.Request(
        f"{_FEIHSU_API_BASE}/im/v1/messages/{quote(message_id, safe='')}/resources/{quote(key, safe='')}?type={kind}",
        headers={"Authorization": f"Bearer {token}"})
    deadline = _MEDIA_DEADLINE.get()
    scope = None
    if deadline is None:
        deadline = time.monotonic() + DEFAULT_FEISHU_MEDIA_DOWNLOAD_TIMEOUT_SECONDS
        scope = _MEDIA_DEADLINE.set(deadline)
    try:
        with open_authenticated_request(req, timeout=_media_time_left(deadline)) as resp:
            limit = max_bytes if max_bytes is not None else MAX_IMAGE_BYTES if kind == 'image' else MAX_FILE_BYTES
            with BytesIO() as data:
                while data.tell() <= limit:
                    _media_time_left(deadline)
                    chunk = resp.read(min(64 * 1024, limit + 1 - data.tell()))
                    if not chunk:
                        break
                    data.write(chunk)
                _media_time_left(deadline)
                if data.tell() > limit:
                    raise InboundMediaInputError('附件大小超过本次输入上限，请压缩或减少附件后重新发送。')
                return data.getvalue()
    except (FeishuMediaDeadlineExceeded, InboundMediaInputError):
        raise
    except Exception as exc:
        http_status = exc.code if isinstance(exc, urllib.error.HTTPError) else 0
        logger.warning('飞书媒体下载失败 error_type=%s http_status=%s', type(exc).__name__, http_status)
        if isinstance(exc, urllib.error.HTTPError):
            exc.close()
        if strict_resource and http_status in {400, 404, 410}:
            raise InboundMediaInputError('附件已撤回、过期或无法读取，请重新发送有效附件。') from exc
        return None
    finally:
        if scope is not None:
            _MEDIA_DEADLINE.reset(scope)


# LLM: 目录由原owner解析，实际下载上限贯穿HTTP；原子私有写不跟随链接，路径失败不能降级为坏图回执。
# 函数用途: 下载附件并按0600保存原owner目录，返回安全文件名；图片真实MIME随后由原生图片准备器验证。
def _fetch_media_to_dir(
    message_id: str,
    media: dict[str, str],
    dest_dir: Path,
    token: str,
    *,
    max_bytes: int | None = None,
    strict_resource: bool = False,
) -> str | None:
    """下载入站媒体落盘 dest_dir,返回文件名;无媒体/失败 None。"""
    if media.get("image_key"):
        key, kind, suffix = str(media["image_key"]), "image", ".png"
    elif media.get("file_key"):
        key, kind, suffix = str(media["file_key"]), "file", ".bin"
    else:
        return None
    options: dict[str, Any] = {'max_bytes': max_bytes} if max_bytes is not None else {}
    if strict_resource and accepts_kwarg(_fetch_feishu_resource, 'strict_resource'):
        options['strict_resource'] = True
    blob = _fetch_feishu_resource(message_id, key, kind, token, **options)
    if blob == b'' and kind == 'image':
        raise InboundMediaInputError('图片内容为空，请重新发送可读取的图片。')
    if not blob:
        return None
    name = safe_media_filename(message_id, media, key, suffix)
    write_bytes_atomic_beneath(*private_file_parts(dest_dir / name), blob)
    return name


# LLM: 密码、具体审批和长期设定分属原状态源；审批按钮只承运引用，错误不能回落成聊天或批准。
# 函数用途: 分发已验证卡片事件，私人审批原地返回回执，密码与长期设定保留原流程。
def _reply_after_card_action(adapter: Any, norm: dict[str, Any]) -> dict[str, Any] | None:
    """飞书卡片回调。三类分流:
    - 会话锁密码卡:密码走 form_value(绝不进聊天/日志),处理完【返回】就地整卡替换响应
      ({toast, card:{type:raw,data:已决卡}})→ 飞书把原密码卡(含输入框+已输的密码)当场替换消失,
      密码不残留、不另发新消息。这是从 参考实现 抄全的关键:回调同步返回卡片,而非 send 一条新卡。
    - persona 人设确认卡:落写/取消后另发一条确认消息给发起人,返回 None(不走就地替换)。
    - 工具审批卡:只提交 SDK actor/消息/聊天和签名引用，Gateway 核对原审批后原地返回回执。
    fail-open,绝不抛回长连。"""
    if not _remember_feishu_actor_name(adapter, norm.get("operator_open_id"), norm.get("operator_display_name"),
                                      norm.get("operator_name_observed_at")):
        return {"status": "retryable", "effect_outcome": "not_started", "error_code": _FEISHU_IDENTITY_NAME_WRITE_BUSY,
                "toast": {"type": "warning", "content": "姓名索引正在写入，卡片操作尚未执行。请稍后重试原卡。"}}
    value = norm.get("value") or {}
    password_matched, password_result = _password_card_action(adapter, norm, value)
    if password_matched:
        return password_result

    from .feishu_agent_panel import handle_panel_card_action

    panel_result = handle_panel_card_action(adapter, norm)
    if panel_result is not None:
        return panel_result

    from .private_controls import tool_approval_card_action

    approval_result = tool_approval_card_action(adapter, norm)
    if approval_result is not None:
        return approval_result
    try:
        from .feishu_card import apply_card_action

        result = apply_card_action(
            value,
            Path(adapter.my_agent_home),
            operator_open_id=str(norm.get("operator_open_id") or ""),
        )
        reply_to = str(result.get("owner_id") or norm.get("operator_open_id") or "")
        text = str(result.get("reply_text") or "")
        token = adapter._get_tenant_access_token() if (text and reply_to) else None
        if token:
            _send_feishu_rendered(reply_to, text, token)
    except Exception as exc:
        logger.error('飞书卡片回调处理异常(不影响长连) error_type=%s', type(exc).__name__)


# LLM: 卡片操作用户必须匹配目标；只有原密码服务成功，首设/解锁才能按原消息队列续送，失败不改认证。
# 函数用途: 处理密码卡并就地替换为不含密码的回执，成功后恢复暂存消息。
def _password_card_action(
    adapter: Any,
    norm: dict[str, Any],
    value: dict[str, Any],
) -> tuple[bool, dict[str, Any] | None]:
    """密码卡独立处理，返回 (是否匹配, 就地替换响应)；异常只结束该卡片回调。"""
    unlock = getattr(adapter, "_unlock", None)
    if unlock is None:
        return False, None
    try:
        from ..session_lock.feishu_cards import (
            build_password_resolved_card,
            is_password_action,
        )

        if not is_password_action(value):
            return False, None
        operator = str(norm.get("operator_open_id") or "").strip()
        expected_user = str(value.get("user_id") or "").strip()
        if not operator or operator != expected_user:
            return True, _password_operator_mismatch_response()
        from ..user_space.session_admission import username_setup_exempt
        from .feishu_password_card_control import resolve_password_card

        _refresh_feishu_live_config(adapter)
        action = value.get("session_lock_action")
        subject_to_policy = action in {"pwd_set", "pwd_unlock"} and not username_setup_exempt(
            getattr(adapter, "my_agent_home", None) or None, expected_user,
        )
        policy = getattr(adapter, "_login_username_policy", AgentConfig.feishu_login_username_policy)
        result = resolve_password_card(
            adapter, norm, value, require_username=subject_to_policy and action == "pwd_set",
            require_username_if_unbound=subject_to_policy and policy != "optional",
        )
        if result.resume_pending and feishu_session_admission(adapter, expected_user).allowed:
            adapter._resume_pending_unlock_messages(expected_user)
        if result.pending:
            return True, {"toast": {"type": "error", "content": result.message}}
        resolved = build_password_resolved_card(ok=result.ok, message=result.message)
        return True, {
            "toast": {"type": "success" if result.ok else "error", "content": "已处理" if result.ok else "未通过"},
            "card": {"type": "raw", "data": resolved},
        }
    except (sqlite3.Error, OSError) as exc:
        logger.warning('密码卡状态暂不可读 error_type=%s', type(exc).__name__)
        return True, {"toast": {"type": "error", "content": "暂时无法确认卡片结果。请先用 /account 核实绑定状态，再在原私聊重试。"}}
    except ValueError:
        return True, {"toast": {"type": "error", "content": "这张密码卡已失效或来源不匹配，请重新请求原私人卡。"}}
    except Exception as exc:
        logger.error('密码卡回调处理异常(不影响长连) error_type=%s', type(exc).__name__)
        return True, {"toast": {"type": "error", "content": "卡片结果暂无法确认。请用 /account 核实，再回原私聊打开所需卡片。"}}


def _password_operator_mismatch_response() -> dict[str, Any]:
    return {
        "toast": {"type": "error", "content": "身份不匹配"},
        "card": {
            "type": "raw",
            "data": {
                "config": {"wide_screen_mode": True},
                "header": {
                    "title": {"tag": "plain_text", "content": "⚠️ 未通过"},
                    "template": "grey",
                },
                "elements": [{"tag": "markdown", "content": "这张密码卡只能由对应用户操作。"}],
            },
        },
    }


# LLM: 启用时无密码、已锁或状态不可读都不能分发私聊；设置/解锁后沿原有界队列续送，群聊及显式关闭不受影响。
# 函数用途: 在正常分发前核对私聊认证状态，拦截时暂存原消息并发卡，不因卡片或数据库异常放行。
# LLM: 私聊认证和原解锁队列是唯一受理事实；服务不可读返回 retryable，只有保留消息或稳定拒绝才完成运输受理。
# 函数用途: 复用原密码门，区分待解锁、已放行与认证暂不可用，不让运输提前吞掉消息。
def _refresh_feishu_live_config(adapter: Any) -> None:
    config = getattr(adapter, "_live_config", None)
    if config is not None:
        refresh_live_switches(config)


def feishu_session_admission(adapter: Any, user_id: str, *, is_group: bool = False):
    from ..user_space import session_admission as admission

    if not is_group:
        _refresh_feishu_live_config(adapter)
    enabled = getattr(adapter, "_session_lock_enabled", True)
    if not enabled or is_group:
        return admission.SessionAdmission(True)
    ensure_lock = getattr(adapter, "_ensure_session_lock", None)
    if callable(ensure_lock):
        ensure_lock()
    return admission.check_session_admission(
        getattr(adapter, "_unlock", None), user_id,
        root=getattr(adapter, "my_agent_home", None) or None,
        username_policy=getattr(adapter, "_login_username_policy", AgentConfig.feishu_login_username_policy),
    )


def session_password_card_mode(status) -> str | None:
    if status.requires_password_setup:
        return "set"
    if status.locked:
        return "unlock"
    if status.requires_username_setup:
        return "set_username"
    return None


def _account_disposition(adapter: Any, user_id: str, argument: str) -> FeishuEventDisposition:
    from ..user_space.session_admission import username_setup_exempt

    def reply(text: str) -> FeishuEventDisposition:
        token = adapter._get_tenant_access_token()
        sent = bool(token) and _send_feishu_rendered(user_id, text, token)
        return FeishuEventDisposition("accepted" if sent else "retryable", "" if sent else "FEISHU_INGRESS_UNAVAILABLE")

    if argument not in {"", "set", "password"}:
        return reply("用 /account 查看、/account set 管理账号名、/account password 改密。密码只在卡片密码框输入。")
    status = feishu_session_admission(adapter, user_id)
    unlock = getattr(adapter, "_unlock", None)
    if unlock is None or not getattr(adapter, "_session_lock_enabled", True):
        return reply("私聊账号设置暂不可用。请确认私聊会话锁已启用，再发送 /account。")
    mode = session_password_card_mode(status)
    if not status.allowed and mode is None:
        return FeishuEventDisposition("retryable", status.reason_code, "not_started")
    current = unlock.store.login_username(user_id)
    if not argument:
        text = f"已绑定登录账号名：{current}。" if current else "尚未绑定登录账号名。"
        return reply(text + "发送 /account set 可管理账号名，发送 /account password 可更改解锁密码。")
    if argument == "password":
        card = "set" if status.requires_password_setup else "change"
        if status.locked and status.requires_username_setup:
            sent = adapter._send_password_card(user_id, card, require_username=True)
        else:
            sent = adapter._send_password_card(user_id, card)
        return FeishuEventDisposition("accepted" if sent else "retryable", "" if sent else "FEISHU_INGRESS_UNAVAILABLE")
    if username_setup_exempt(adapter.my_agent_home, user_id):
        return reply("此飞书号已绑定管理员身份。解除管理员绑定后可管理普通飞书登录账号名。")
    if current and not status.requires_password_setup:
        mode = "change_username"
    elif mode is None:
        mode = "set_username"
    if mode == "unlock":
        sent = adapter._send_password_card(user_id, mode, require_username=True)
    else:
        sent = adapter._send_password_card(user_id, mode)
    if sent:
        return FeishuEventDisposition("accepted")
    return FeishuEventDisposition("retryable", "FEISHU_INGRESS_UNAVAILABLE")


def _check_direct_message_replay(adapter: Any, msg: IncomingMessage) -> FeishuEventDisposition | None:
    pending_auth = getattr(adapter, "_pending_auth", None)
    if pending_auth is not None and pending_auth.check_replay is not None:
        return pending_auth.check_replay(msg)
    return None


def _session_message_lock_disposition(
    adapter: Any, msg: IncomingMessage, *, require_durable: bool = True,
) -> FeishuEventDisposition | None:
    chat_type = str((getattr(msg, "metadata", {}) or {}).get("feishu_chat_type", ""))
    try:
        user_id = str(getattr(msg, "user_id", "") or "")
        command = str(msg.content or "").strip().split(maxsplit=1)
        if command and command[0].casefold() == "/account":
            if chat_type != "p2p" or not user_id:
                return FeishuEventDisposition("ignored", "COMMAND_PRIVATE_CHAT_REQUIRED")
            if replay := _check_direct_message_replay(adapter, msg):
                return replay
            return _account_disposition(adapter, user_id, command[1].strip().casefold() if len(command) == 2 else "")
        if chat_type == "group" or not getattr(adapter, "_session_lock_enabled", True):
            return None
        if not user_id:
            return FeishuEventDisposition('ignored', 'FEISHU_EVENT_INVALID')
        status = feishu_session_admission(adapter, user_id)
        mode = session_password_card_mode(status)
        if not status.allowed and mode is None:
            return FeishuEventDisposition('retryable', status.reason_code, 'not_started')
        if mode and command and command[0].casefold() == "/help":
            from ..command_catalog import CommandAccessContext, render_command_help

            if replay := _check_direct_message_replay(adapter, msg):
                return replay
            token = adapter._get_tenant_access_token()
            sent = bool(token) and _send_feishu_rendered(user_id, render_command_help(
                    CommandAccessContext("im", False, private_chat=True, locked=True),
                    command[1] if len(command) == 2 else ""), token)
            return FeishuEventDisposition('accepted' if sent else 'retryable', '' if sent else 'FEISHU_INGRESS_UNAVAILABLE')
        pending_auth = getattr(adapter, "_pending_auth", None)
        if pending_auth is not None:
            result = _durable_unlock_disposition(adapter, msg, pending_auth, mode, status.requires_password_setup)
            if result is not None:
                return result
            adapter._unlock.record_activity(user_id)
            return None
        if require_durable:
            if mode:
                return FeishuEventDisposition('retryable', 'FEISHU_UNLOCK_STORE_UNAVAILABLE', 'not_started')
            adapter._unlock.record_activity(user_id)
            return None
        pending = getattr(adapter, "_pending_unlock_messages", None)
        if pending is not None and pending.was_resumed(msg):
            return FeishuEventDisposition('accepted', 'FEISHU_UNLOCK_QUEUE_ACCEPTED')
        pending_status = adapter._queue_if_unlock_pending(msg)
        if pending_status != "inactive":
            adapter._report_unlock_queue_status(msg, pending_status)
            if not pending.is_draining(user_id):
                if mode:
                    adapter._send_password_card(user_id, mode)
                else:
                    adapter._resume_pending_unlock_messages(user_id)
            return _unlock_queue_disposition(pending_status)
        if mode:
            queued = adapter._queue_locked_message(msg)
            adapter._report_unlock_queue_status(msg, queued)
            adapter._send_password_card(user_id, mode)
            return _unlock_queue_disposition(queued)
        adapter._unlock.record_activity(user_id)
        return None
    except Exception as exc:
        logger.warning("私聊会话锁状态不可读，消息未分发: %s", type(exc).__name__)
        return FeishuEventDisposition('retryable', 'FEISHU_SESSION_LOCK_UNAVAILABLE')


def _durable_unlock_disposition(
    adapter: Any, msg: IncomingMessage, pending_auth: FeishuPendingAuth, mode: str | None, first_password: bool,
) -> FeishuEventDisposition | None:
    from ..user_space.session_admission import username_setup_exempt

    owner_known = not first_password or username_setup_exempt(adapter.my_agent_home, msg.user_id)
    result = pending_auth.enqueue(msg, mode is None, owner_known)
    if result == "inactive":
        return None
    if result == "already_processed":
        return FeishuEventDisposition("accepted", "FEISHU_UNLOCK_QUEUE_ACCEPTED", "committed")
    if result == "expired":
        return FeishuEventDisposition("ignored", "FEISHU_UNLOCK_QUEUE_EXPIRED", "committed")
    if result == "conflict":
        return FeishuEventDisposition("ignored", "FEISHU_UNLOCK_IDENTITY_CONFLICT", "committed")
    if result == "unavailable":
        return FeishuEventDisposition("retryable", "FEISHU_UNLOCK_STORE_UNAVAILABLE", "not_started")
    if result == "sensitive":
        if adapter._send_password_card(msg.user_id, mode):
            return FeishuEventDisposition("ignored", "FEISHU_UNLOCK_RESEND_SENSITIVE_COMMAND", "committed")
        return FeishuEventDisposition("retryable", "FEISHU_UNLOCK_CARD_SEND_FAILED")
    if result not in {"saved", "full"}:
        raise ValueError("invalid pending authentication enqueue status")
    if mode:
        # 解锁提示沿原卡片身份独立发送，正文满额时仍允许用户完成认证。
        try:
            sent = adapter._send_password_card(msg.user_id, mode, expected_chat_id=msg.metadata["feishu_chat_id"])
        except Exception as exc:
            logger.warning("飞书解锁卡片发送异常 error_type=%s", type(exc).__name__)
            sent = False
        if not sent and result == "saved":
            return FeishuEventDisposition("retryable", "FEISHU_UNLOCK_CARD_SEND_FAILED", "committed")
    if result == "full":
        return FeishuEventDisposition("retryable", "FEISHU_UNLOCK_QUEUE_FULL", "not_started")
    if not mode:
        pending_auth.resume(msg.user_id)
    return FeishuEventDisposition("accepted", "FEISHU_UNLOCK_QUEUE_ACCEPTED", "committed")


# LLM: 只读原队列的结构化结果，overflow 沿原用户拒绝提示收口，不把未保留消息当作接受。
# 函数用途: 把既有解锁暂存结果变成运输回执，不建立第二认证或消息状态。
def _unlock_queue_disposition(status: str) -> FeishuEventDisposition:
    if status in {'added', 'duplicate'}:
        return FeishuEventDisposition('accepted', 'FEISHU_UNLOCK_QUEUE_ACCEPTED')
    if status == 'overflow':
        return FeishuEventDisposition('ignored', 'FEISHU_UNLOCK_QUEUE_FULL')
    return FeishuEventDisposition('retryable', 'FEISHU_SESSION_LOCK_UNAVAILABLE')


# LLM: 只记录供应商短引用、类型和结构判断，不输出消息正文、显示名、token、响应文本或异常详情。
# 函数用途: 为群门、解析和消费者受理生成一条有界诊断，供现场区分没收到与没表情。
def _feishu_admission_facts(message: dict[str, Any]) -> dict[str, object]:
    kind = str(message.get('message_type') or message.get('msg_type') or '')
    return {'message_ref': provider_message_reference(message.get('message_id')),
            'chat_ref': provider_message_reference(message.get('chat_id')),
            'message_type': kind if kind in {'text', 'post', 'image', 'file', 'audio', 'media', 'video', 'sticker', 'share_chat', 'system'} else 'other',
            'chat_type': message.get('chat_type') if message.get('chat_type') in {'group', 'p2p'} else 'other',
            'bot_known': False, 'mention_gate': 'not_required'}


# LLM: 只校验供应商事件包裹，不从缺字段推断身份； malformed 交原受理入口稳定拒绝，不抛正文异常。
# 函数用途: 读取同一消息对象，保持 WS/webhook 的格式处理一致。
def _feishu_event_message(payload: object) -> dict[str, Any]:
    event = payload.get('event') if isinstance(payload, dict) else None
    message = event.get('message') if isinstance(event, dict) else None
    return message if isinstance(message, dict) else {}


def _feishu_observation_millis(value: object) -> int:
    if isinstance(value, str) and value.isascii() and value.isdigit() and len(value) <= 19:
        value = int(value)
    return value if type(value) is int and 0 <= value < 2 ** 63 else 0


def _remember_feishu_actor_name(adapter: Any, open_id: object, display_name: object, observed_at: object) -> bool:
    root = getattr(adapter, "my_agent_home", None)
    if not root or not isinstance(open_id, str) or not isinstance(display_name, str) or not display_name.strip():
        return True
    from ..user_space.identity_store import remember_feishu_display_name

    try:
        remember_feishu_display_name(home_paths(root), open_id=open_id, display_name=display_name,
                                     observed_at_ms=_feishu_observation_millis(observed_at), raise_on_busy=True)
    except BlockingIOError:
        return False
    except (OSError, RuntimeError, ValueError) as exc:
        logger.warning("飞书显示名暂未写入身份索引 error_type=%s", type(exc).__name__)
    return True


# LLM: 此处只接原解析、认证、派发入口；受理以 callback 正常返回为准，显式 False 必须允许供应商重投。
# 函数用途: 完成一条已验证飞书事件的受理判断，把暂时失败留给原运输和入站幂等恢复。
def _admit_feishu_event(adapter: Any, payload: dict[str, Any], facts: dict[str, object]) -> FeishuEventDisposition:
    from .feishu_group_events import GROUP_EVENT_TYPES, admit_group_provider_event
    from .feishu_mentions import bot_mention_decision

    if (payload.get('header') or {}).get('event_type') in GROUP_EVENT_TYPES:
        return admit_group_provider_event(adapter, payload)

    message = _feishu_event_message(payload)
    if not isinstance(message, dict) or not message.get('message_id'):
        return FeishuEventDisposition('ignored', 'FEISHU_EVENT_INVALID')
    bot = adapter._resolve_bot_open_id() if message.get('chat_type') == 'group' else ''
    facts['bot_known'] = bool(bot)
    facts['bot_retry_in_seconds'] = max(0, round(getattr(adapter, '_bot_identity_retry_at', 0.0) - time.monotonic())) if not bot else 0
    sender = (payload.get('event') or {}).get('sender') or {}
    sender_type = sender.get('sender_type')
    if sender_type in {'bot', 'app'}:
        from .feishu_observations import admit_bot_observation
        return admit_bot_observation(adapter, payload, bot)
    if sender_type != 'user':
        return FeishuEventDisposition('ignored', 'FEISHU_SENDER_TYPE_UNVERIFIED')
    sender_id = sender.get("sender_id")
    if isinstance(sender_id, dict) and (sender.get("display_name") or sender.get("name")):
        from ..user_space.identity_store import feishu_actor_display_name

        header = payload.get("header")
        observed_at = message.get("create_time") or (header.get("create_time") if isinstance(header, dict) else None)
        if not _remember_feishu_actor_name(adapter, sender_id.get("open_id"), feishu_actor_display_name(sender), observed_at):
            return FeishuEventDisposition("retryable", _FEISHU_IDENTITY_NAME_WRITE_BUSY, "not_started")
    if message.get('chat_type') == 'group':
        # 群里贴出的本人授权回调地址带一次性授权码：在群观察记录、会话与派发之前截下，不兑换，只提示改到私聊发送。
        from .feishu_oauth_paste import group_paste_disposition

        refused = group_paste_disposition(feishu_to_incoming(payload, bot_open_id=bot), lambda text: _reply_group_oauth_paste(
            adapter, str(message['message_id']), text))
        if refused is not None:
            return refused
    if message.get('chat_type') == 'group' and adapter.group_require_bot_mention:
        decision = bot_mention_decision(message, bot)
        facts.update(mention_gate='matched' if decision.allowed else 'unmatched' if decision.verified else 'unverified',
                     mentions_count=decision.mentions_count, post_at_count=decision.post_at_count)
        if not decision.allowed:
            if not decision.verified:
                return FeishuEventDisposition('retryable', decision.reason_code, 'not_started')
            from .feishu_observations import admit_user_observation
            return admit_user_observation(adapter, payload, bot)
    msg = feishu_to_incoming(payload, bot_open_id=bot)
    if msg is None:
        return FeishuEventDisposition('ignored', 'FEISHU_MESSAGE_EMPTY')
    if not msg.user_id or not msg.conversation_id:
        return FeishuEventDisposition('ignored', 'FEISHU_EVENT_INVALID')
    # 私聊粘贴的授权回调地址带一次性授权码，必须在会话锁暂存与派发之前截下。
    from .feishu_agent_panel import _call_gateway_api
    from .feishu_oauth_paste import oauth_paste_disposition

    pasted = oauth_paste_disposition(adapter, msg, lambda text: _reply_oauth_paste(adapter, msg.user_id, text),
                                     _call_gateway_api)
    if pasted is not None:
        return pasted
    lock_result = _session_message_lock_disposition(adapter, msg)
    if lock_result is not None:
        return lock_result
    if adapter.my_agent_home:
        from .feishu_agent_panel import handle_panel_command_event, is_panel_command

        if is_panel_command(msg.content):
            if replay := _check_direct_message_replay(adapter, msg):
                return replay
            return handle_panel_command_event(adapter, msg)
    if adapter._dispatch(msg) is False:
        return FeishuEventDisposition('retryable', 'FEISHU_INGRESS_UNAVAILABLE')
    return FeishuEventDisposition('accepted')


def _reply_oauth_paste(adapter: Any, user_id: str, text: str) -> bool:
    token = adapter._get_tenant_access_token()
    return bool(token) and bool(_send_feishu_rendered(user_id, text, token))


def _reply_group_oauth_paste(adapter: Any, message_id: str, text: str) -> bool:
    token = adapter._get_tenant_access_token()
    return bool(token) and bool(_reply_feishu_rendered(message_id, text, token))


# LLM: 密码卡发送失败只能影响 onboarding/解锁提示，不得抛异常破坏 adapter 消息循环。
# 函数用途: 构造并发送设置或解锁密码卡，返回飞书是否接收成功。
def _password_card_username_field(adapter: Any, user_id: str, mode: str, current: str | None) -> str:
    from ..user_space.session_admission import username_setup_exempt

    if username_setup_exempt(getattr(adapter, "my_agent_home", None) or None, user_id):
        return "none"
    if mode in {"set", "set_username", "change_username"}:
        return "required"
    if mode == "change":
        return "optional"
    if mode == "unlock" and not current:
        policy = getattr(adapter, "_login_username_policy", AgentConfig.feishu_login_username_policy)
        return "optional" if policy == "optional" else "required"
    return "none"


def _send_session_password_card(
    adapter: Any, user_id: str, mode: str, *, require_username: bool = False, expected_chat_id: str = "",
    pending_since: float | None = None, delivery_allowed: Callable[[], bool] | None = None,
) -> bool:
    try:
        from ..session_lock.feishu_cards import build_password_card
        from .feishu_password_card_control import (
            bind_password_card,
            password_card_delivery_pending,
            prepare_password_card,
        )
        current = adapter._unlock.store.login_username(user_id)
        username_field = _password_card_username_field(adapter, user_id, mode, current)
        if require_username and username_field == "optional":
            username_field = "required"
        prepared = prepare_password_card(adapter, user_id, mode,
                                         username_field=username_field, expected_chat_id=expected_chat_id,
                                         pending_since=pending_since)
        if prepared is None:
            return True
        reference, payload = prepared
        card = build_password_card(mode=mode, user_id=user_id, reference=reference,
                                   username_field=username_field, login_username=current)
        if delivery_allowed is None:
            receipt = _send_feishu_control_card(adapter, user_id, card, idempotency_key=payload['nonce'])
        else:
            def require_current() -> None:
                if not delivery_allowed() or not password_card_delivery_pending(adapter, payload):
                    raise RuntimeError("FEISHU_UNLOCK_CARD_RETRY_NO_LONGER_CURRENT")

            require_current()
            receipt = _send_feishu_control_card(adapter, user_id, card, idempotency_key=payload['nonce'],
                                               require_active=require_current)
        if expected_chat_id and receipt.get('chat_id') != expected_chat_id:
            receipt = {}
        bind_password_card(adapter,payload,receipt)
        return bool(receipt.get('message_id') and receipt.get('chat_id'))
    except (OSError, RuntimeError, TypeError, ValueError, sqlite3.Error):
        logger.error('发送密码卡失败，未修改密码或解锁状态')
        return False



# LLM: 启动原唯一WS客户端与卡片回调；running仍是宿主生命周期，连接健康只由SDK实时事实投影。
# 函数用途: 接好既有长连接入站并启动线程，实际建连和重试由原WS客户端负责，不添加第二连接。
def _start_feishu_long_connection(adapter: Any) -> None:
    from .feishu_ws import FeishuWsClient, run_ws_client_thread

    key = (adapter.app_id, adapter.config_generation)
    with _CONNECTIONS_LOCK:
        shared = _CONNECTIONS.get(key)
        if shared is not None and shared.stopping:
            if not shared.closing_started.is_set() or shared.closer is None or shared.closer.is_alive() or (
                    shared.thread is None or shared.thread.is_alive()):
                raise RuntimeError('CHANNEL_ADAPTER_STOP_FAILED')
            _CONNECTIONS.pop(key)
            shared = None
        if shared is not None and shared.ready.is_set() and (shared.failed or (
                shared.thread is not None and not shared.thread.is_alive())):
            _CONNECTIONS.pop(key)
            shared = None
        leader = shared is None
        if shared is None:
            shared = _SharedConnection(adapter.my_agent_home)
            _CONNECTIONS[key] = shared
        if shared.home != adapter.my_agent_home:
            raise RuntimeError('CHANNEL_ADAPTER_START_FAILED')
        if shared.client is not None and getattr(shared.client, '_stopped', False):
            raise RuntimeError('CHANNEL_ADAPTER_STOP_FAILED')
        adapter._shared_connection = shared
        shared.adapters.add(adapter)
    if leader:
        # 发布与观察原连接句柄，不持全局缓存锁做网络、close 或 join。
        def on_payload(payload):
            with _CONNECTIONS_LOCK:
                consumers = tuple(shared.adapters)
            results = [item._handle_feishu_event(payload) for item in consumers if not item._stop_event.is_set()]
            if len(results) == 1:
                return results[0]
            if not results or any(result.status == 'retryable' for result in results):
                return FeishuEventDisposition('retryable', 'FEISHU_INGRESS_UNAVAILABLE')
            return FeishuEventDisposition('accepted' if any(result.status == 'accepted' for result in results) else 'ignored')

        def on_dead():
            with _CONNECTIONS_LOCK:
                consumers = tuple(shared.adapters)
            for item in consumers:
                if item._ws_client is shared.client:
                    item._running = False

        try:
            shared.client = FeishuWsClient(app_id=adapter.app_id, app_secret=adapter.app_secret,
                on_payload=on_payload, ws_proxy=adapter.ws_proxy)
            shared.client.generation_ref = adapter._generation_ref
            shared.client.on_card_action = adapter._handle_card_action if adapter.my_agent_home else None
            adapter._ws_client = shared.client
            shared.thread = run_ws_client_thread(shared.client, on_dead)
        except BaseException:
            shared.failed = True
            raise
        finally:
            shared.ready.set()
    elif not shared.ready.wait(5.0):
        raise RuntimeError('CHANNEL_ADAPTER_START_FAILED')
    with _CONNECTIONS_LOCK:
        if shared.stopping:
            raise RuntimeError('CHANNEL_ADAPTER_STOP_FAILED')
        if shared.failed:
            raise RuntimeError('CHANNEL_ADAPTER_START_FAILED')
        adapter._ws_client, adapter._ws_thread = shared.client, shared.thread
    logger.info("飞书适配器已启动(长连接 WS 模式,免公网/不绑端口)")


# LLM: 原running与WS连接分别投影，健康读取不产生网络或持久状态；原JSON health协议供registry直接消费。
# 函数用途: 将飞书运输的固定状态码转换成通道健康，不用日志文字或线程存活推断已连接。
def _feishu_runtime_health(adapter: Any) -> dict[str, str]:
    checked_at = datetime.now(timezone.utc).isoformat()
    if not adapter.running:
        retained = any(getattr(adapter, field, None) is not None for field in ('_ws_thread', '_server_thread', '_closing_thread'))
        requested = adapter._stop_event.is_set() and (adapter._ws_client is not None or adapter._server is not None)
        if retained or requested:
            return {'state': 'unhealthy', 'error_code': 'CHANNEL_ADAPTER_STOP_FAILED', 'checked_at': checked_at}
        return {"state": "stopped", "error_code": "CHANNEL_ADAPTER_NOT_RUNNING", "checked_at": checked_at}
    if not adapter._is_long_connection():
        return {"state": "healthy", "error_code": "", "checked_at": checked_at}
    state, error = "unhealthy", "FEISHU_WS_STATE_UNKNOWN"
    try:
        transport = adapter._ws_client.transport_health() if adapter._ws_client is not None else {
            "status": "degraded", "reason_code": "FEISHU_WS_CONNECTING"}
        state, error = {
            ("healthy", "FEISHU_WS_CONNECTED"): ("healthy", ""),
            ("degraded", "FEISHU_WS_CONNECTING"): ("starting", "FEISHU_WS_CONNECTING"),
            ("degraded", "FEISHU_WS_DISCONNECTED"): ("unhealthy", "FEISHU_WS_DISCONNECTED"),
            ("degraded", "FEISHU_WS_STATE_UNKNOWN"): ("unhealthy", "FEISHU_WS_STATE_UNKNOWN"),
            ("stopped", "FEISHU_WS_STOPPED"): ("unhealthy", "FEISHU_WS_STOPPED"),
        }.get((transport.get("status"), transport.get("reason_code")), (state, error))
    except (AttributeError, TypeError, ValueError, RuntimeError):
        pass
    return {"state": state, "error_code": error, "checked_at": checked_at}


# LLM: 原send/reply的uuid只保证窗口内幂等；runtime_health实时读入站运输，不以running替连接，也不改变REST出站权限。
# 类用途: 提供飞书发送、回复、准确消息/媒体读取与入站健康快照，没有UUID到消息的只读查询保证。
class FeishuAdapter(FeishuObservationMixin, FeishuUnlockResumeMixin, FeishuTypingMixin, FeishuAttachmentMixin, BaseChannelAdapter):
    # LLM: uuid 是有限窗口去重，不覆盖跨窗口重发；channel delivery 必须先查首次 dispatch 时间。
    # 字段用途: 向统一通道注册表声明 provider 原生幂等能力。
    provider_idempotent_delivery = True
    provider_delivery_queryable = False
    provider_idempotency_window_seconds = FEISHU_REPLAY_WINDOW_SECONDS

    adapter_name = "feishu"
    supports_edit_progress = True
    supports_control_cards = True
    supports_progress_cards = True
    supports_component_receipts = True
    supports_reply_policy = True

    # LLM: 创建原通道状态、认证服务和有界待送队列；显式关闭与初始化失败分开，不把未知状态当作认证成功。
    # 函数用途: 初始化飞书接入、引用文字/附件开关与私聊密码门，不启动消息服务或发送网络请求。
    def __init__(
        self,
        config: dict[str, Any],
        callback_port: int = 8421,
        workspace_root: Path | None = None,
        *,
        live_config: object | None = None,
    ) -> None:
        super().__init__(config)
        self._live_config = live_config
        from .feishu_replay_guard import FeishuReplayGuard

        self._replay_guard = FeishuReplayGuard()
        self.callback_port = callback_port
        self.workspace_root = workspace_root or Path.cwd()

        self.app_id = config.get("feishu_app_id", "")
        self.app_secret = config.get("feishu_app_secret", "")
        # 通知机器人按 union_id 发给全公司的人；agent 机器人只认自己应用里的 open_id 和群。
        self.sends_to_union_ids = config.get("sends_to_union_ids") is True
        # 未显式给代次的旧构造按有效配置摘要共享；摘要不进入用户回执。
        self.config_generation = str(config.get('config_generation') or config.get('feishu_config_generation')
            or hashlib.sha256(json.dumps([self.app_id, self.app_secret, config.get('feishu_ws_proxy', '')]).encode()).hexdigest())
        self._generation_ref = f'{self.config_generation}:0'
        self._generation_counter = 0
        self.verification_token = config.get("feishu_verification_token", "")
        self.encrypt_key = config.get("feishu_encrypt_key", "")
        # my_agent_home 根:卡片按钮回调据此读待确认记录、定位 owner 的 SOUL.md(与网关同一根)。
        self.my_agent_home = str(config.get("my_agent_home", "") or "")
        self._gateway_port = int(config.get("gateway_port", 8420))
        self._gateway_auth_token = str(config.get("gateway_auth_token", "") or "")
        # 默认长连接:免公网且能接密码/人格确认卡片回调；webhook 仍可显式选择。
        self.connection_mode = str(
            config.get("feishu_connection_mode", "long_connection") or "long_connection"
        ).strip().lower()
        self.ws_proxy = config.get("feishu_ws_proxy", "")
        self._bot_open_id = ""
        self._bot_identity_app_id = ""
        self._bot_identity_retry_at = 0.0
        self._bot_identity_lock = threading.Lock()

        self._server: GatewayBoundedHTTPServer | None = None
        self._server_thread: threading.Thread | None = None
        self._ws_client: Any = None
        self._ws_thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._lock = threading.Lock()

        self._tenant_access_token: str | None = None
        self._token_expires_at = (0.0, 0.0)
        self._token_generation_key = (self.app_id, self.config_generation)

        # 个人私聊会话锁默认开启；显式 false 才关闭。首次私聊要求设置密码，
        # 未设置密码也暂存原消息；群聊不受个人锁影响。初始化失败不允许私聊越过认证门。
        self._unlock = self._init_session_lock(config)
        self._pending_auth: FeishuPendingAuth | None = None
        self._pending_unlock_messages = (
            FeishuUnlockQueue() if self._unlock is not None else None
        )
        # 解锁续送线程启动前在生命周期锁内登记线程及代次；本代停止事件只置位不清除，start 换新事件，stop 锁外 join。
        self._unlock_drain_stop = threading.Event()
        self._unlock_drain_threads: dict[threading.Thread, str] = {}


    # LLM: 宿主开关从原AgentConfig读取，未传宿主的嵌入入口仍用原映射；不改凭据或其它启动配置。
    # 函数用途: 为现有入站读取点提供同一个实时开关来源。
    def _switch_value(self, key: str) -> object:
        return getattr(self._live_config, key, self.config.get(key, True))

    @property
    def group_require_bot_mention(self) -> bool:
        return str(self._switch_value('feishu_group_require_bot_mention')).lower() not in {'false', '0', 'off'}

    @group_require_bot_mention.setter
    def group_require_bot_mention(self, value) -> None:
        self.config['feishu_group_require_bot_mention'] = value

    @property
    def quoted_media_enabled(self) -> bool:
        return str(self._switch_value('feishu_quoted_media_enabled')).lower() not in {'false', '0', 'off'}

    @quoted_media_enabled.setter
    def quoted_media_enabled(self, value) -> None:
        self.config['feishu_quoted_media_enabled'] = value

    @property
    def quoted_text_enabled(self) -> bool:
        return str(self._switch_value('feishu_quoted_text_enabled')).lower() not in {'false', '0', 'off'}

    @property
    def _session_lock_enabled(self) -> bool:
        return str(self._switch_value('feishu_session_lock_enabled')).strip().lower() not in {'0', 'false', 'no', 'off'}

    @property
    def _login_username_policy(self) -> str:
        key = 'feishu_login_username_policy'
        return getattr(self._live_config, key, self.config.get(key, AgentConfig.feishu_login_username_policy))

    # LLM: 仅在私聊锁已开启且服务尚未装配时重试原初始化；失败保留不可用事实，由原锁门拒绝派发。
    # 函数用途: 支持关闭启动后首次启用会话锁，不要求重建适配器。
    def _ensure_session_lock(self) -> None:
        if self._unlock is None:
            with self._lock:
                if self._unlock is None:
                    unlock = self._init_session_lock(self.config)
                    if unlock is not None:
                        if self._pending_auth is None:
                            self._pending_unlock_messages = FeishuUnlockQueue()
                        # 队列先齐备，最后发布服务；并发首消息仍须等原初始化锁。
                        self._unlock = unlock

    # LLM: 每次读取当前开关；缺数据根或数据库失败返回不可用，由锁门拒绝私聊，不退化成关闭。
    # 函数用途: 打开原私聊密码库与解锁服务，失败只记类型，不记录凭据或回调正文。
    def _init_session_lock(self, config: dict[str, Any]) -> Any:
        if not self._session_lock_enabled:
            return None
        if not self.my_agent_home:
            return None
        try:
            from ..session_lock import DEFAULT_IDLE_SECONDS, SessionLockStore, UnlockService

            try:
                idle = int(config.get("feishu_personal_idle_lock_seconds", DEFAULT_IDLE_SECONDS) or DEFAULT_IDLE_SECONDS)
            except (TypeError, ValueError):
                idle = DEFAULT_IDLE_SECONDS
            db_path = Path(self.my_agent_home) / "session_lock" / "private_chat_locks.db"
            return UnlockService(SessionLockStore(db_path), idle_limit_seconds=idle)
        except Exception as exc:
            logger.warning("会话锁初始化失败，私聊将等待服务恢复: %s", type(exc).__name__)
            return None


    def start(self) -> None:
        if self._running:
            return
        with self._lock:
            if self._running:
                return
            if any(thread is not None and thread.is_alive() for thread in (
                    self._ws_thread, self._server_thread, getattr(self, '_closing_thread', None))):
                raise RuntimeError('CHANNEL_ADAPTER_STOP_FAILED')
            if getattr(self, '_closing_thread', None) is not None and not self._closing_started.is_set():
                raise RuntimeError('CHANNEL_ADAPTER_STOP_FAILED')
            if self._stop_event.is_set() and (self._ws_client is not None and self._ws_thread is None or
                    self._server is not None and self._server_thread is None):
                raise RuntimeError('CHANNEL_ADAPTER_STOP_FAILED')
            if self._unlock_drain_stop.is_set():
                # 已停止代次的解锁续送未 join 完不能重启；新代用新停止事件，旧线程不会因清除而复活。
                if any(thread.is_alive() for thread in self._unlock_drain_threads):
                    raise RuntimeError('CHANNEL_ADAPTER_STOP_FAILED')
                self._unlock_drain_threads.clear()
                self._unlock_drain_stop = threading.Event()
            self._closing_thread = None
            self._generation_counter += 1
            self._generation_ref = f'{self.config_generation}:{self._generation_counter}'
            self._stop_event.clear()
            self._running = True
            try:
                if self._is_long_connection():
                    self._start_long_connection()
                else:
                    self._start_webhook_server()
            except BaseException:
                self._running = False
                raise

    def _is_long_connection(self) -> bool:
        return self.connection_mode in ("long_connection", "longconn", "ws", "websocket")

    # LLM: 只投影原running与WS实时运输事实；不探测网络、不触发重连、不缓存第二份健康状态，registry读取本协议。
    # 函数用途: 区分适配器进程运行和入站连接可用，让SDK内部持续重试时也能如实显示未连接。
    def runtime_health(self) -> dict[str, str]:
        return _feishu_runtime_health(self)

    def _start_webhook_server(self) -> None:
        server = GatewayBoundedHTTPServer(
            ("0.0.0.0", self.callback_port),
            _FeishuCallbackHandler,
            config=self._live_config,
        )
        server.adapter = self  # type: ignore[attr-defined]
        thread = threading.Thread(target=self._serve, daemon=True)
        self._server = server
        self._server_thread = thread
        try:
            thread.start()
        except BaseException:
            self._server = None
            self._server_thread = None
            server.server_close()
            raise
        logger.info(f"飞书适配器已启动(webhook 模式)，回调端口={self.callback_port}")

    # LLM: 复用模块内原唯一WS接线，启动不代表连接成功；卡片仍仅在拥有home时注册。
    # 函数用途: 从既有生命周期入口启动长连接，健康状态由runtime_health独立读取。
    def _start_long_connection(self) -> None:
        _start_feishu_long_connection(self)

    # LLM: 原回调服务异常只记类型，不能回显消息/认证正文，不以日志推断已受理。
    # 函数用途: 维持原HTTP回调服务生命周期并安全记录失败。
    def _serve(self) -> None:
        if self._server is None:
            return
        try:
            self._server.serve_forever()
        except Exception as exc:
            # 原 except:pass 把异常静默吞掉 + _running 仍 True → 通道无声死亡而健康探测/supervisor 误判在线
            # (审计 #15)。记录异常并置 _running=False,让 running/状态检查感知它已死、可触发重启。
            logger.error('飞书回调服务器异常退出(通道已死,需重启) error_type=%s', type(exc).__name__)
            self._running = False

    # LLM: 锁内仅固定本代句柄和停止事实；退出观察在锁外，未退出保留旧代责任。
    # 函数用途: 有界请求停止并返回真实退出回执，不把关闭请求冒充线程退出。
    def stop(self, *, timeout: float = 5.0):
        from ..delivery.registry import ChannelStopResult

        with self._lock:
            self._running = False
            self._stop_event.set()
            self._unlock_drain_stop.set()
            drains = tuple(self._unlock_drain_threads)
            client, ws_thread = self._ws_client, self._ws_thread
            server, server_thread = self._server, self._server_thread
            generation = self._generation_ref
            shared = getattr(self, '_shared_connection', None)
            if client is not None and shared is not None and shared.client is client:
                closer, start_closer, closing_started = _reserve_shared_connection_stop(shared)
            else:
                # 非共享运输仍在本代锁内固定唯一关闭责任，启动和等待均留在锁外。
                start_closer = False
                closer = getattr(self, '_closing_thread', None)
                if closer is None and (client is not None or server is not None):
                    def close_handles():
                        try:
                            if client is not None:
                                client.close()
                            if server is not None:
                                server.shutdown()
                                server.server_close()
                        except Exception as exc:
                            logger.warning('停止飞书运输失败 error_type=%s', type(exc).__name__)
                    closer = threading.Thread(target=close_handles, daemon=True)
                    self._closing_thread = closer
                    self._closing_started = threading.Event()
                    start_closer = True
                closing_started = getattr(self, '_closing_started', None)
        deadline = time.monotonic() + max(0.0, timeout)
        if start_closer:
            closer.start()
            closing_started.set()
        ready = closer is None or closing_started is None or closing_started.wait(max(0.0, deadline - time.monotonic()))
        threads = (closer, ws_thread, server_thread, *drains)
        for thread in threads:
            if thread is closer and not ready:
                continue
            if thread is not None and thread is not threading.current_thread():
                thread.join(timeout=max(0.0, deadline - time.monotonic()))
        exited = ready and all(thread is None or not thread.is_alive() for thread in threads)
        if client is not None and ws_thread is None or server is not None and server_thread is None:
            exited = False  # 只有关闭请求，没有执行线程的退出观察，不能宣称已退出。
        with self._lock:
            for thread in drains:
                if not thread.is_alive():
                    self._unlock_drain_threads.pop(thread, None)
            if exited and generation == self._generation_ref:
                self._ws_client = self._ws_thread = self._server = self._server_thread = None
                self._closing_thread = None
        return ChannelStopResult('exited' if exited else 'stop_requested' if timeout <= 0 else 'exit_unconfirmed',
            generation, '' if exited else 'CHANNEL_ADAPTER_STOP_FAILED')

    # LLM: callback 结果必须显式返给 WS/webhook；异常仅记类型，暂时失败不伪装接受或永久忽略。
    # 函数用途: 经原群门与认证入口接收消息，返回运输回执并记录有界脱敏状态。
    def _handle_feishu_event(self, payload: dict[str, Any]) -> FeishuEventDisposition:
        message = _feishu_event_message(payload)
        facts = _feishu_admission_facts(message if isinstance(message, dict) else {})
        try:
            _refresh_feishu_live_config(self)
            result = _admit_feishu_event(self, payload, facts)
        except Exception as exc:
            facts['error_type'] = type(exc).__name__
            result = FeishuEventDisposition('retryable', 'FEISHU_INGRESS_UNAVAILABLE')
        logger.info('feishu_ingress %s', json.dumps({**facts, 'status': result.status, 'reason_code': result.reason_code}, separators=(',', ':')))
        return result

    # LLM: 身份绑定 app_id，API 失败按单调时间节流；只缓存 open_id，不记录 token、响应正文或用户内容。
    # 函数用途: 向飞书机器人信息接口取得本应用的 open_id，群聊判断不从昵称猜机器人。
    def _resolve_bot_open_id(self) -> str:
        with self._bot_identity_lock:
            if self._bot_identity_app_id != self.app_id:
                self._bot_identity_app_id = self.app_id
                self._bot_open_id = ""
                self._bot_identity_retry_at = 0.0
            if self._bot_open_id or time.monotonic() < self._bot_identity_retry_at:
                return self._bot_open_id
            self._bot_identity_retry_at = time.monotonic() + 30.0
            try:
                token = self._get_tenant_access_token()
                if not token:
                    return ""
                result = _feishu_msg_api("GET", "/bot/v3/info", {}, token)
                bot = result.get("bot") or (result.get("data") or {}).get("bot") or {}
                if result.get("code") == 0 and isinstance(bot, dict):
                    self._bot_open_id = str(bot.get("open_id") or "")
            except (OSError, ValueError, TypeError):
                logger.warning("飞书机器人身份暂不可用；群聊未派发，30 秒后可重试")
            return self._bot_open_id

    def bind_pending_auth(self, pending_auth: FeishuPendingAuth) -> None:
        self._pending_auth = pending_auth
        self._pending_unlock_messages = None

    def pending_auth_allowed(self, user_id: str) -> bool:
        return (not self._stop_event.is_set() and self._pending_auth is not None
                and feishu_session_admission(self, user_id).allowed and self._session_lock_enabled)

    def retry_pending_auth_card(
        self, msg: IncomingMessage, pending_since: float, still_pending: Callable[[], bool],
    ) -> None:
        chat_id = msg.metadata.get("feishu_chat_id")
        if (msg.channel != "feishu" or msg.metadata.get("feishu_chat_type") != "p2p"
                or not isinstance(chat_id, str) or not chat_id or self._stop_event.is_set()):
            return
        admission = feishu_session_admission(self, msg.user_id)
        mode = session_password_card_mode(admission)
        if not self._session_lock_enabled or mode is None:
            return

        def delivery_allowed() -> bool:
            if self._stop_event.is_set() or not still_pending():
                return False
            status = feishu_session_admission(self, msg.user_id)
            return self._session_lock_enabled and not status.allowed and session_password_card_mode(status) == mode

        if delivery_allowed():
            _send_session_password_card(self, msg.user_id, mode, expected_chat_id=chat_id,
                                        pending_since=pending_since, delivery_allowed=delivery_allowed)

    def _send_password_card(
        self, user_id: str, mode: str, *, require_username: bool = False, expected_chat_id: str = "",
    ) -> bool:
        return _send_session_password_card(self, user_id, mode, require_username=require_username,
                                           expected_chat_id=expected_chat_id)

    def _handle_card_action(self, norm: dict[str, Any]) -> dict[str, Any] | None:
        """飞书卡片按钮回调(长连):逻辑在模块级 _reply_after_card_action。密码卡返回就地替换响应
        (dict,交 WS 包成 P2CardActionTriggerResponse 同步返回飞书);persona 卡另发消息、返回 None。"""
        return _reply_after_card_action(self, norm)


    # LLM: 正文来自统一投递的净化结果；认证运输不重定向，异常只输出类型，不回显供应商或用户内容。
    # 函数用途: 沿原富文本/分片/uuid通路发送消息，不保存第二份投递记录。
    def send_message(self, user_id: str, message: OutgoingMessage) -> bool:
        try:
            token = self._get_tenant_access_token()
            if not token:
                _log_send_failure(None, None)
                return False
            # markdown→post 渲染 + 长消息(>8000字符)分片;逐片全发(list 不短路),任一失败即整体失败。
            pieces = split_message(message.content)
            idempotency_key = str(
                (message.metadata or {}).get("delivery_idempotency_key") or ""
            )
            from ..delivery.registry import current_component_delivery

            state = current_component_delivery()
            results = [
                _send_feishu_rendered(
                    user_id,
                    piece,
                    token,
                    _feishu_request_uuid(
                        idempotency_key,
                        component="message",
                        index=index,
                    ),
                    **({'component_id': f'text:{index}', 'provider': self} if state is not None else {}),
                    **({'union_id': True} if self.sends_to_union_ids else {}),
                )
                for index, piece in enumerate(pieces)
            ]
            return all(results)
        except _RecipientRejected:
            return False
        except Exception as exc:
            if not hasattr(exc, '_feishu_send_code'):
                _log_send_failure(None, None)
            return False

    # LLM: 加急没有提供方去重键，调用方必须先把"即将调用"落盘；这里只在飞书明确答复限流（什么都没发生）时再试。
    #   返回只带数字码、无效编号和本机的说明，飞书的文字不外传；超时与普通发送一样是十秒，三种都没答复时合计不超过一次普通发送的上限。
    # 函数用途: 把本机器人发出的一条消息对指定的人加急一次（app、sms 或 phone）。
    def make_urgent(self, message_id: str, kind: str, people: tuple[str, ...]) -> UrgentOutcome:
        return _make_feishu_urgent(self, message_id, kind, people)

    def reply_message(
        self,
        message_id: str,
        text: str,
        idempotency_key: str = "",
        *,
        reply_in_thread: bool | None = None,
        require_fragment_receipts: bool = False,
        require_active: Callable[[], None] | None = None,
        fragments: tuple[str, ...] | None = None,
    ) -> bool:
        """按原锚点顺序引用。持久回复要求每片都有供应商回执。"""
        from ..delivery.registry import current_component_delivery

        state = current_component_delivery()
        if require_fragment_receipts and (not idempotency_key.strip() or state is None or state.persist is None):
            raise ValueError('FEISHU_FRAGMENT_RECEIPTS_REQUIRED')
        if fragments is not None and (not require_fragment_receipts or not fragments):
            raise ValueError('FEISHU_FRAGMENT_PLAN_INVALID')
        token = self._get_tenant_access_token()
        if not token:
            return False
        options = {}
        if reply_in_thread is not None:
            options['reply_in_thread'] = reply_in_thread
        if require_fragment_receipts:
            options['require_message_id'] = True
        if require_active is not None:
            options['require_active'] = require_active
        results = []
        for index, piece in enumerate(split_message(text) if fragments is None else fragments):
            uuid_value = feishu_reply_fragment_uuid(idempotency_key, index)
            if state is not None:
                options.update(component_id=f'text:{index}', provider=self)
            args = (message_id, piece, token)
            result = _reply_feishu_rendered(*args, uuid_value, **options) if uuid_value else _reply_feishu_rendered(
                *args, **options)
            if require_fragment_receipts and (not result or not result.provider_message_id):
                return False
            results.append(bool(result))
        return all(results)

    # LLM: 首次进度固定 text 类型并使用稳定 provider uuid，返回真实 message_id；不拆片、不唤醒会话、不伪造成功 ID。
    # 函数用途: 创建可反复编辑的一条进度消息，后续统一投递服务用此 ID 更新同一条。
    def start_progress_message(self, user_id: str, text: str, *, reply_to: str = '', idempotency_key: str = '',
                               reply_in_thread: bool | None = None, render_kind: str = 'text', card: dict | None = None) -> str:
        return _start_feishu_progress(self, user_id, text, reply_to=reply_to, idempotency_key=idempotency_key,
            reply_in_thread=reply_in_thread, render_kind=render_kind, card=card)

    # LLM: 原生卡片不回落文本；目标是宿主解析的个人或原群身份，uuid 幂等；回执仅含真实身份或安全平台错误事实。
    # 函数用途: 发送原生控制卡，返回消息/聊天 ID 或明确拒绝诊断，不返回供应商正文。
    def send_control_card(
        self, user_id: str, card: dict, *, idempotency_key: str, uuid_value: str | None = None,
    ) -> dict[str, Any]:
        return _send_feishu_control_card(self, user_id, card, idempotency_key=idempotency_key, uuid_value=uuid_value)

    def send_agent_panel_card(
        self,
        target: str,
        *,
        actor_open_id: str = "",
        origin_conversation_id: str = "",
        chat_type: str = "p2p",
        session_task_id: str = "",
        bound_root_id: str = "",
        steps: Sequence[Mapping[str, Any]] = (),
        idempotency_key: str = "",
    ) -> dict[str, Any]:
        from .feishu_agent_panel import send_agent_panel_card

        return send_agent_panel_card(
            self,
            target,
            actor_open_id=actor_open_id,
            origin_conversation_id=origin_conversation_id,
            chat_type=chat_type,
            session_task_id=session_task_id,
            bound_root_id=bound_root_id,
            steps=steps,
            idempotency_key=idempotency_key,
        )

    # LLM: 进度始终使用首次创建的 text 类型，不能根据候选出现 Markdown/表格而改变消息类型；只编辑原 ID。
    # 函数用途: 更新原文本进度窗口。
    def edit_progress_message(self, message_id: str, text: str, *, render_kind: str = 'text', card: dict | None = None) -> bool:
        token = self._get_tenant_access_token()
        if not token:
            return False
        if render_kind == 'card':
            if not isinstance(card, dict):
                return False
            method = "PATCH"
            body = {"content": json.dumps(card, ensure_ascii=False)}
        else:
            method = "PUT"
            body = {"msg_type": "text", "content": json.dumps({"text": text}, ensure_ascii=False)}
        _require_current_delivery()
        result = _feishu_msg_api(method, f"/im/v1/messages/{message_id}", body, token)
        return result.get("code") == 0

    def recall_progress_card(self, message_id: str) -> bool:
        if not message_id.startswith("om_"):
            return False
        token = self._get_tenant_access_token()
        if not token:
            return False
        try:
            result = _feishu_msg_api("DELETE", "/im/v1/messages/" + quote(message_id, safe=""), {}, token)
        except urllib.error.HTTPError as exc:
            try:
                result = json.loads(exc.read(16384))
            except (OSError, ValueError):
                return False
            finally:
                exc.close()
        return isinstance(result, dict) and result.get("code") in {0, 230110}

    def send_image(
        self,
        user_id: str,
        path: Path,
        *,
        idempotency_key: str = "",
    ) -> bool:
        """上传并发送图片。"""
        token = self._get_tenant_access_token()
        return bool(token) and _send_feishu_image(
            user_id,
            path,
            token,
            idempotency_key,
        )

    def send_file(
        self,
        user_id: str,
        path: Path,
        *,
        idempotency_key: str = "",
    ) -> bool:
        """上传并发送文件(按扩展名路由类型)。"""
        token = self._get_tenant_access_token()
        return bool(token) and _send_feishu_file(
            user_id,
            path,
            token,
            idempotency_key,
        )

    supports_bounded_inbound_media = True

    @contextmanager
    def _media_request_deadline(self):
        try:
            _refresh_feishu_live_config(self)
        except (OSError, ValueError, RuntimeError) as exc:
            logger.debug("飞书附件超时配置刷新失败 error_type=%s", type(exc).__name__)
        raw_timeout = getattr(
            self._live_config,
            "feishu_media_download_timeout_seconds",
            self.config.get("feishu_media_download_timeout_seconds", DEFAULT_FEISHU_MEDIA_DOWNLOAD_TIMEOUT_SECONDS),
        )
        deadline = time.monotonic() + float(raw_timeout)
        scope = _MEDIA_DEADLINE.set(deadline)
        try:
            yield deadline
        finally:
            _MEDIA_DEADLINE.reset(scope)

    # LLM: message_id来自原当前或已核parent，max_bytes只承载宿主预算；不改变认证/重定向或owner边界。
    # 函数用途: 使用原资源源消息有界下载到当前owner私有目录，返回安全文件名。
    def fetch_media_to(
        self,
        message_id: str,
        media: dict[str, str],
        dest_dir: Path,
        *,
        max_bytes: int | None = None,
        strict_resource: bool = False,
    ) -> str | None:
        """下载入站媒体到 dest_dir,返回文件名;无媒体/失败 None。"""
        try:
            with self._media_request_deadline() as deadline:
                token = self._get_tenant_access_token()
                _media_time_left(deadline)
                if not token:
                    return None
                return _fetch_media_to_dir(
                    message_id,
                    media,
                    dest_dir,
                    token,
                    max_bytes=max_bytes,
                    strict_resource=strict_resource,
                )
        except FeishuMediaDeadlineExceeded as exc:
            logger.warning("飞书媒体下载超时 error_code=%s effect_outcome=%s action=%s",
                           exc.error_code, exc.effect_outcome, exc.action)
            raise

    # LLM: 只读取明确 message_id，不查历史或递归 root；caller 必须核验返回 exact ID/chat/deleted/topic 再下载。
    # 函数用途: 用宿主 token 单次查取被引用消息；认证失败只返回结构化原因，不暴露凭据。
    def fetch_message(self, message_id: str) -> dict[str, Any]:
        with self._media_request_deadline() as deadline:
            result = _fetch_message_by_id(self, message_id)
            _media_time_left(deadline)
            return result

    # LLM: 凭据仍沿原有效期缓存，失败日志只exceptiontype，不以异常正文形成用户回复。
    # 函数用途: 按原周期获取飞书token，失败明确不可发送。
    def _get_tenant_access_token(self) -> str | None:
        key = (self.app_id, self.config_generation)
        if key == self._token_generation_key and self._tenant_access_token and _token_usable(self._token_expires_at):
            return self._tenant_access_token
        with _TOKEN_REFRESH_LOCK:
            state = _TOKEN_REFRESHES.setdefault(key, _TokenRefresh())
            if state.token and _token_usable(state.expires_at):
                self._tenant_access_token, self._token_expires_at = state.token, state.expires_at
                self._token_generation_key = key
                return state.token
            if time.monotonic() < state.retry_at:
                return None
            leader = not state.inflight
            if leader:
                state.inflight = True
                state.done.clear()
        if not leader:
            deadline = _MEDIA_DEADLINE.get()
            wait = 11.0 if deadline is None else min(11.0, _media_time_left(deadline))
            if not state.done.wait(wait):
                if deadline is not None:
                    _media_time_left(deadline)
                return None
            if key != (self.app_id, self.config_generation):
                return None
            self._tenant_access_token, self._token_expires_at = state.token, state.expires_at
            self._token_generation_key = key
            return state.token
        token, expires_at, refused_code = None, (0.0, 0.0), None
        try:
            result = self._request_tenant_access_token()
            if result.get("code") == 0:
                token = str(result.get('tenant_access_token') or '') or None
                expires_at = _token_expiry(float(result.get('expire', 7200)))
            else:
                code = _provider_code(result)
                # "太快了"不是凭证不对，下次自然会再取。
                refused_code = None if code == _FEISHU_TOO_FAST_CODE else code
                logger.error('飞书没有给这个应用访问凭证 provider_code=%s', code)
        except FeishuMediaDeadlineExceeded:
            raise
        except Exception as exc:
            logger.error('获取飞书 token 失败 error_type=%s', type(exc).__name__)
        finally:
            with _TOKEN_REFRESH_LOCK:
                state.token, state.expires_at, state.refused_code = token, expires_at, refused_code
                state.retry_at = 0 if token else time.monotonic() + 1.0
                state.inflight = False
                state.done.set()
        if key != (self.app_id, self.config_generation):
            return None
        self._tenant_access_token, self._token_expires_at = token, expires_at
        self._token_generation_key = key
        return token

    # 函数用途: 当场向飞书要一次访问凭证，核实这个应用的凭证能不能用；不发消息，凭证本身不返回。
    def check_credentials(self) -> dict[str, Any]:
        self._get_tenant_access_token()
        return self.credential_facts()

    # LLM: 只投影原 token 缓存里的事实，不发请求；凭证被拒与连不上飞书分开，前者要改配置，后者会自己恢复。
    # 函数用途: 说明这个应用的凭证最近一次用起来怎么样：还没用过、可用，或被飞书拒绝（带数字码）。
    def credential_facts(self) -> dict[str, Any]:
        with _TOKEN_REFRESH_LOCK:
            state = _TOKEN_REFRESHES.get((self.app_id, self.config_generation), _TokenRefresh())
            if state.refused_code is not None:
                return {'state': 'refused', 'provider_code': state.refused_code}
            if state.token:
                return {'state': 'accepted', 'provider_code': None}
            return {'state': 'unreachable' if state.retry_at else 'not_used', 'provider_code': None}

    # LLM: 应用凭据仅发原固定认证目标且拒绝HTTP跳转，原token响应只供本adapter内存缓存。
    # 函数用途: 用原超时申请宿主token，不记录或导出凭据正文。
    def _request_tenant_access_token(self) -> dict[str, Any]:
        url = f"{_FEIHSU_API_BASE}/auth/v3/tenant_access_token/internal"
        payload = json.dumps({"app_id": self.app_id, "app_secret": self.app_secret}).encode("utf-8")
        req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"})
        try:
            with open_authenticated_request(req, timeout=10) as resp:
                return json.loads(resp.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as exc:
            code = _http_error_code(exc)
            if code is None or exc.code >= 500:
                raise
            return {'code': code}


def _feishu_webhook_max_body_bytes(adapter: FeishuAdapter) -> int:
    for source in (getattr(adapter, "_live_config", None), getattr(adapter, "config", None)):
        if isinstance(source, Mapping):
            raw = source.get("feishu_webhook_max_body_bytes")
        elif source is not None:
            raw = getattr(source, "feishu_webhook_max_body_bytes", None)
        else:
            raw = None
        if raw is None or isinstance(raw, bool):
            continue
        try:
            value = int(raw)
        except (TypeError, ValueError):
            continue
        if value >= 1:
            return value
    return 4 * 1024 * 1024


# LLM: webhook 必须先核验供应商签名，retryable 受理失败返回非成功 HTTP，卡片与验证挑战保持原合同。
# 类用途: 接收飞书官方 webhook 并将运输 ACK 与真实受理结果对齐。
class _FeishuCallbackHandler(BaseHTTPRequestHandler):

    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        pass  # 静默日志

    # LLM: 认证后的消息复用原 typed 入站；不能以 HTTP200 吞掉暂时失败，也不能把正文或凭据放错误响应。
    # 函数用途: 处理原回调路由，先校验长度上限再读取正文并核验签名，稳定接收返回成功，需要重投的消息返回503。
    def do_POST(self) -> None:
        if self.path != "/feishu/callback":
            self._write_json(404, {"error": "not found"})
            return

        adapter: FeishuAdapter | None = getattr(self.server, "adapter", None)
        if adapter is None:
            self._write_json(500, {"error": "adapter unavailable"})
            return

        if str(self.headers.get("Transfer-Encoding", "")).strip():
            self._write_json(400, {"error": "invalid content length"})
            return
        get_all = getattr(self.headers, "get_all", None)
        if callable(get_all):
            lengths = get_all("Content-Length")
            if not isinstance(lengths, (list, tuple)) or len(lengths) != 1:
                self._write_json(400, {"error": "invalid content length"})
                return
            raw_length = lengths[0]
        else:
            raw_length = self.headers.get("Content-Length")
        length_text = "" if raw_length is None or isinstance(raw_length, bool) else str(raw_length).strip()
        if not length_text or not length_text.isascii() or not length_text.isdigit():
            self._write_json(400, {"error": "invalid content length"})
            return
        content_length = int(length_text)
        max_body_bytes = _feishu_webhook_max_body_bytes(adapter)
        if content_length > max_body_bytes:
            self._write_json(413, {"error": "request body too large"})
            return
        raw_body = self.rfile.read(content_length)
        if len(raw_body) != content_length:
            self._write_json(400, {"error": "incomplete request body"})
            return
        from .feishu_crypto import (
            FeishuWebhookDecodeRequest,
            release_webhook_replay,
            verify_and_decode_webhook,
        )

        decode = FeishuWebhookDecodeRequest(
            raw_body=raw_body,
            encrypt_key=adapter.encrypt_key,
            verification_token=adapter.verification_token,
            timestamp=self.headers.get("X-Lark-Request-Timestamp", ""),
            nonce=self.headers.get("X-Lark-Request-Nonce", ""),
            signature=self.headers.get("X-Lark-Signature", ""),
            replay_guard=adapter._replay_guard,
            replay_claim=object(),
        )
        payload = verify_and_decode_webhook(decode)
        if payload is None:
            self._write_json(403, {"error": "signature mismatch"})
            return

        if payload.get("type") == "url_verification":
            self._write_json(200, {"challenge": payload.get("challenge", "")})
            return

        from .feishu_card import extract_webhook_card_action

        card_action = extract_webhook_card_action(payload)
        if card_action is not None:
            result = adapter._handle_card_action(card_action) if adapter.my_agent_home else None
            if isinstance(result, dict) and result.get("error_code") == _FEISHU_IDENTITY_NAME_WRITE_BUSY:
                if result.get("status") == "retryable" and result.get("effect_outcome") == "not_started":
                    release_webhook_replay(decode)
                self._write_json(503, result)
                return
            self._write_json(200, result if isinstance(result, dict) else {"code": 0})
            return

        result = adapter._handle_feishu_event(payload)
        if result.status == 'retryable' and result.effect_outcome == 'not_started':
            release_webhook_replay(decode)
        receipt = {'status': result.status, 'reason_code': result.reason_code}
        if result.effect_outcome:
            receipt['effect_outcome'] = result.effect_outcome
        self._write_json(503 if result.status == 'retryable' else 200, receipt)

    def do_GET(self) -> None:
        body = b"feishu adapter is running"
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def _write_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)


def _make_feishu_urgent(adapter: FeishuAdapter, message_id: str, kind: str, people: tuple[str, ...]) -> UrgentOutcome:
    if len(people) > _FEISHU_URGENT_CALL_MEMBERS:
        return UrgentOutcome(kind, 'rejected', reason=f'飞书一次最多加急 {_FEISHU_URGENT_CALL_MEMBERS} 人，这次没有加急')
    token = adapter._get_tenant_access_token()
    if not token:
        return UrgentOutcome(kind, 'rejected', reason='拿不到飞书的访问凭证，没有加急')
    id_type = 'union_id' if people[0].startswith('on_') else 'open_id'
    path = f"/im/v1/messages/{quote(message_id, safe='')}/urgent_{kind}?user_id_type={id_type}"
    try:
        answer = _feishu_msg_api_with_retry('PATCH', path, {'user_id_list': list(people)}, token)
    except _UrgentRefused as refused:
        code = _FEISHU_TOO_FAST_CODE if refused.rate_limited else refused.code
        return UrgentOutcome(kind, 'rejected', code, urgent_reason_text(code))
    except (OSError, http.client.HTTPException, ValueError) as exc:
        logger.error('飞书加急没有得到答复 kind=%s error_type=%s', kind, type(exc).__name__)
        return UrgentOutcome(kind, 'unknown', reason=urgent_reason_text(None))
    data = answer.get('data')
    listed = data.get('invalid_user_id_list') if isinstance(data, dict) else None
    invalid = tuple(item for item in listed if isinstance(item, str)) if isinstance(listed, list) else ()
    if set(invalid) >= set(people):
        return UrgentOutcome(kind, 'rejected', 230001, urgent_reason_text(230001), invalid)
    return UrgentOutcome(kind, 'confirmed', invalid_people=invalid)


# LLM: 首次进度固定 text 类型并沿真实 API/稳定 uuid 创建；响应 ID 是唯一后续编辑身份，无 fallback 或新会话唤醒。
# 函数用途: 执行飞书首次草稿创建并返回真实 message_id；适配器类保留公共入口，发送实现在本模块集中维护。
def _start_feishu_progress(adapter: FeishuAdapter, user_id: str, text: str, *, reply_to: str, idempotency_key: str,
                           reply_in_thread: bool | None = None, render_kind: str = 'text', card: dict | None = None) -> str:
    token = adapter._get_tenant_access_token()
    if not token:
        return ""
    identities = []
    from ..delivery.registry import current_component_delivery

    state = current_component_delivery()
    content = json.dumps(card if render_kind == 'card' else {'text': text}, ensure_ascii=False)
    if render_kind not in {'text', 'card'} or render_kind == 'card' and not isinstance(card, dict):
        return ''
    uuid_value = _feishu_request_uuid(idempotency_key, component='progress', index=0)
    receipt = None
    if state is not None:
        receipt = state.ensure('progress:0', uuid_value, hashlib.sha256(content.encode()).hexdigest())
        if receipt:
            return str(receipt.provider_message_id or '')
        receipt = state.before_send(receipt, adapter)
        if receipt is None:
            return ''

    # LLM: 渲染回落仍复用同一逻辑 uuid；只读取供应商成功响应的 message_id，不根据请求推导。
    # 函数用途: 发送一种已渲染格式并记下真实消息身份。
    def send(msg_type: str, content: str) -> dict[str, Any]:
        body = {"msg_type": msg_type, "content": content, "uuid": uuid_value}
        if reply_in_thread is not None:
            body['reply_in_thread'] = reply_in_thread
        path = f"/im/v1/messages/{reply_to}/reply" if reply_to else _message_send_path(user_id)
        if not reply_to:
            body["receive_id"] = user_id
        result = _feishu_msg_api_with_retry("POST", path, body, token)
        success = _send_succeeded(result)
        if state is not None:
            state.finish(receipt, result)
        if success:
            identities.append(str((result.get("data") or {}).get("message_id") or ""))
        return result

    send('interactive' if render_kind == 'card' else 'text', content)
    return next((identity for identity in identities if identity), "")


# LLM: 卡片只认供应商成功身份；明确拒绝仅保留数字code和固定宿主码，绝不回传供应商正文或秘密。
# 函数用途: 沿原认证、准确个人/群编号与稳定 UUID 发控制卡，保留精确回调来源。
def _send_feishu_control_card(
    adapter: FeishuAdapter, user_id: str, card: dict, *, idempotency_key: str, uuid_value: str | None = None,
    require_active: Callable[[], None] | None = None,
) -> dict[str, Any]:
    token = adapter._get_tenant_access_token()
    if not token:
        return {"error_code": "CHANNEL_CONTROL_AUTH_UNAVAILABLE", "effect_outcome": "not_started"}
    if uuid_value is None:
        uuid_value = _feishu_request_uuid(idempotency_key, component="control", index=0)
    path = _message_send_path(user_id)
    body = _message_body(receive_id=user_id, msg_type="interactive", content=json.dumps(card, ensure_ascii=False),
                         uuid_value=uuid_value)
    if require_active is None:
        result = _feishu_msg_api_with_retry("POST", path, body, token)
    else:
        require_active()
        result = _feishu_msg_api("POST", path, body, token)
    if not _send_succeeded(result):
        code = _provider_code(result)
        if code is None:
            return {}
        return {"error_code": "CHANNEL_CONTROL_PROVIDER_REJECTED", "provider_code": code, "effect_outcome": "not_started"}
    data = result.get("data")
    if not isinstance(data, dict):
        return {}
    return {"message_id": str(data.get("message_id") or ""), "chat_id": str(data.get("chat_id") or "")}
