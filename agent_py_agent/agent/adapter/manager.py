# LLM: 通道沿原 durable worker，宿主凭据只在受管 HTTP 身份头附加；读取失败拒绝，不降级无凭据发送。
#   秘密不进记录、日志或模型；显式控制与自然任务仍使用同一原身份/入站账。
#   受限诊断只投影原 ingress/submission；False 传回运输重投，reaction 不决定请求是否受理。
#   群引用文字/附件只在 durable prepare 读取准确 parent；文字作外部资料，当前 actor/owner 不从父消息继承。
#   原已确认模型过程顺序保留，退休raw draft/delta不渲染也不再作为截断前文的快照。
# 模块用途: 管理 IM 提交与对账、准备当前群的引用资料；凭据失败拒绝，敏感命令一次性提交不落盘。
from __future__ import annotations

"""LLM: ChannelManager persists authenticated adapter ingress before any Gateway or provider IO.
The only exception is a catalog-declared sensitive_input command (may carry the admin password):
it is never persisted and is submitted once directly.

模块用途: 注册外部通道，并把入站消息交给可恢复的单线程投递状态机处理；可能带管理员密码的命令不落盘、直接提交一次。
"""
# G3：提交和四条对账入口都在原身份头处加同一个宿主凭据；凭据不进入持久入站/回复记录。

import json
import logging
import os
import threading
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from functools import partial
from http.client import HTTPException
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError

from ..command_catalog import sensitive_command_name
from ..common.authenticated_http import open_authenticated_request
from ..common.log_redaction import redact_sensitive_value
from ..conversation.host_notices import with_host_notice_lines
from ..delivery import ChannelAdapterRegistry, DeliveryService, ReplyEnvelope
from ..delivery.service import ChannelDeliveryContext as DeliveryContext
from ..gateway_parts.client_credentials import GatewayClientCredentials, gateway_client_credentials
from ..gateway_parts.local_client_token import LocalClientCredentialError
from ..gateway_parts.request_errors import (
    gateway_client_error_message,
    gateway_im_error_message,
    gateway_plain_notice,
)
from ..gateway_parts.request_owner_binding import REQUEST_OWNER_KEY
from ..gateway_parts.response_renderer import OPERATION_VERIFICATION_FAILED
from ..turn_end import operation_verification_calm_notice, result_turn_end_reason, turn_end_notice
from ..user_space.home_layout import home_paths
from .base import BaseChannelAdapter
from .delivery import (
    GatewayControlReceiptResult,
    GatewayReplyDeliveryStore,
    GatewayReplyDeliveryWorker,
    GatewayReplyQuarantineError,
    GatewayReplyReceiptCallbacks,
    PendingGatewayReply,
)
from .feishu_quoted_media import (
    FeishuQuotedMediaError,
    ValidatedQuotedMedia,
    append_quoted_media_failure,
    append_quoted_text,
    quoted_media_references,
    quoted_media_requested,
    read_quoted_media,
)
from .feishu_unlock_queue import (
    DEFAULT_PER_USER_CAP_COUNT,
    DEFAULT_TOTAL_CAP_COUNT,
    FeishuPendingAuth,
    PendingAuthStatus,
)
from .inbound_images import InboundMediaInputError, inbound_image_preparation
from .ingress import (
    GatewayAdapterDeliveryWorker,
    GatewayIngressAdvance,
    GatewayIngressRecord,
    GatewayIngressStore,
    _structured_error_code,
    build_gateway_ingress_record,
)
from .ingress_index import (
    INGRESS_PENDING_AUTH,
    INGRESS_STOP_REPLY_PENDING,
    IngressAuthCoverageError,
    ingress_lane,
)
from .protocol import (
    FeishuEventDisposition,
    IncomingMessage,
    accepts_kwarg,
    provider_message_reference,
)

logger = logging.getLogger(__name__)
_SENSITIVE_COMMAND_UNAVAILABLE = "服务暂时不可用，命令没有执行，请稍后重试。"
# 一条命令的回话在自己的车道里最多试几次；每次最多隔 60 秒，加起来约 50 分钟。
_COMMAND_REPLY_MAX_ATTEMPT_COUNT = 55  # measured: 1+2+4+8+16+32 秒加 49 个 60 秒约 3,000 秒，正好是同一投递键还能重发的时长，再试平台也收不到


# LLM: 这是原 ingress/submission 的脱敏日志投影，不写第二账；禁止正文、错误描述、用户 ID 或凭据进入字段。
# 函数用途: 关联真实入站记录与提交回执，让表情失败不能被误判为没有受理。
def _log_feishu_ingress_stage(record: GatewayIngressRecord | None, phase: str, *, submission: GatewayAskSubmission | None = None) -> None:
    if record is None or record.channel != 'feishu':
        return
    facts = {'message_ref': provider_message_reference(record.provider_message_id),
             'chat_ref': provider_message_reference(record.conversation_id),
             'phase': phase, 'ingress_id': record.ingress_id, 'ingress_state': record.state}
    if submission is not None:
        facts.update(request_ref=provider_message_reference(submission.request_id),
                     submission_status=submission.status, submission_ok=submission.ok,
                     input_state=submission.input_state, target_turn_id=submission.target_turn_id)
    logger.info('feishu_ingress_stage %s', json.dumps(facts, separators=(',', ':')))


# LLM: 只记消息短引用和异常类型；消费者失败必须返 False，由运输重投原 ingress，不把异常正文暴露到日志。
# 函数用途: 记录所有通道的受理故障，避免错误对象携带用户输入或凭据。
def _log_gateway_route_failure(msg: IncomingMessage, exc: Exception) -> None:
    logger.error('route_message unavailable channel=%s message_ref=%s error_type=%s',
                 msg.channel, provider_message_reference(msg.message_id), type(exc).__name__)


# LLM: 仅登记原 GatewayIngressStore，重放/隔离仍由原 store 裁决；日志投影不能替代原回执或复制正文。
# 函数用途: 保存一条真实入站并报告登记状态，隔离冲突返回 False，不增加队列或执行请求。
def _register_gateway_ingress(manager: Any, record: GatewayIngressRecord) -> bool:
    current, _created, quarantined = manager._delivery_worker.enqueue(record)
    if quarantined:
        logger.error('gateway ingress replay quarantined channel=%s message_ref=%s',
                     record.channel, provider_message_reference(record.provider_message_id))
        return False
    _log_feishu_ingress_stage(current, 'recorded')
    return True


# LLM: Submission preserves Gateway's typed input disposition separately from request execution
# status so transport uncertainty cannot be collapsed into accepted or rejected by an adapter.
# 类用途: 表示一条渠道消息的稳定入口 ID、去向、投递三态和目标活动回合。
@dataclass(frozen=True)
class GatewayAskSubmission:
    request_id: str
    status: str = "queued"
    kind: str = ""
    ok: bool = True
    message: str = ""
    disposition: str = ""
    delivery_status: str = ""
    input_state: str = ""
    target_turn_id: str = ""
    operation_id: str = ""
    receipt_id: str = ""
    control_state: str = ""
    # Gateway 受理时冻结的路径展示事实（只认 "full"，S12）；适配层只转存，不重新判定。
    host_path_display: str = ""


# LLM: adapter registry 的健康时间统一使用带时区 UTC ISO，便于跨进程状态投影比较。
# 函数用途: 返回当前 UTC 时间文本。
def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# LLM: 只渲染 Gateway /progress 的结构化事件；permission_requested 只提示可发送的控制命令，既不代表批准，
#   也不是最终回复（最终正文仍由原请求结果 watcher 发送）；退休model_draft不渲染，提示只含工具名与已确认摘要。
# 函数用途: 渲染 IM 过程和模型请求等待时长，不宣称业务进展；工具待确认时提示控制命令。
def _render_gateway_progress(event: dict[str, object]) -> str:
    kind = str(event.get("kind") or "")
    if kind in {"model_draft", "model_delta", "process_settings"}:
        return ""
    if kind == "assistant_commentary":
        return str(event.get("text") or "").strip()
    if kind == "runtime_progress":
        return _render_runtime_progress_event(event)
    if kind == "permission_requested":
        summary = str(event.get("summary") or event.get("tool") or "一个工具操作").strip()
        return f"代理请求：{summary}。回复 /approve <管理员密码> 允许本次，/deny 拒绝。"
    if kind == "model_liveness" and event.get("wait_state") == "model_response":
        elapsed = event.get("elapsed_seconds")
        return f"模型请求尚未返回，已等待 {float(elapsed):.2f} 秒" if type(elapsed) in {int, float} else "模型请求尚未返回"
    tool = str(event.get("tool") or "工具")
    status = str(event.get("status") or "").strip()
    elapsed = event.get("elapsed_seconds")
    elapsed_text = f"（{float(elapsed):.2f} 秒）" if isinstance(elapsed, (int, float)) else ""
    if event.get("level") == "minimal" and event.get("kind") == "tool_liveness":
        return f"执行中：{tool}{elapsed_text}，等待工具结果"
    if status == "开始":
        message = f"正在执行：{tool}"
    elif event.get("phase") == "running" and event.get("wait_state") == "handler_result":
        message = f"仍在执行：{tool}{elapsed_text}，等待工具结果"
    elif status.startswith("失败") or event.get("phase") == "failed":
        message = _format_failed_tool_progress(event, tool=tool, status=status, elapsed_text=elapsed_text)
    elif status == "完成":
        message = f"执行完成：{tool}{elapsed_text}"
    else:
        message = f"执行进度：{tool} {status}{elapsed_text}".strip()
    detail = str(event.get("detail") or "").strip()
    if detail:
        message += f"\n{detail}"
    if str(event.get("level") or "") == "full":
        output = str(event.get("output") or "").strip()
        if output:
            message += f"\n结果：\n{output}"
    return message


def _render_runtime_progress_event(event: dict[str, object]) -> str:
    """将 Gateway runtime_progress（重试/排队状态）渲染为平稳可读的 IM 提示。"""
    text = str(redact_sensitive_value(str(event.get("text") or "").strip()) or "").strip()
    retry = event.get("retry") if isinstance(event.get("retry"), dict) else None
    queue = event.get("provider_queue") if isinstance(event.get("provider_queue"), dict) else None
    if retry is not None:
        status_code = retry.get("http_status")
        if retry.get("final") is True:
            err_code = str(retry.get("error_code") or "").strip()
            if err_code:
                return gateway_im_error_message(err_code)
            return text or "本轮自动重试已停止。"
        if text:
            if type(status_code) is int and f"HTTP {status_code}" not in text and f" {status_code}" not in text:
                return f"{text}（HTTP {status_code}）"
            return text
        attempt = retry.get("attempt")
        total = retry.get("total")
        wait = retry.get("wait_seconds")
        parts = ["模型请求遇到临时波动"]
        if type(status_code) is int:
            parts.append(f"HTTP {status_code}")
        if type(attempt) is int and type(total) is int and total > 0:
            parts.append(f"第 {attempt}/{total} 次重试")
        elif type(attempt) is int and attempt > 0:
            parts.append(f"第 {attempt} 次重试")
        if type(wait) in {int, float} and float(wait) > 0:
            parts.append(f"等待 {float(wait):.1f}s")
        return "，".join(parts)
    if queue is not None:
        if text:
            return text
        phase = str(queue.get("phase") or "")
        pos = queue.get("queue_position")
        if phase == "waiting":
            return f"模型请求排队等待中（第 {pos} 位）" if type(pos) is int and pos > 0 else "模型请求排队等待中"
        if phase == "admitted":
            return "模型请求已获得调用名额，继续执行"
    return text


def _format_failed_tool_progress(
    event: dict[str, object],
    *,
    tool: str,
    status: str,
    elapsed_text: str,
) -> str:
    """为失败工具进度补齐脱敏后的错误分类与下一步提示。"""
    bits: list[str] = []
    for key in ("error_category", "error_code", "reason"):
        raw = event.get(key)
        if isinstance(raw, str) and raw.strip():
            cleaned = str(redact_sensitive_value(raw.strip()) or "").strip()[:120]
            if cleaned and cleaned.lower() != "unknown" and cleaned not in bits:
                bits.append(cleaned)
    reason_suffix = f"：{' · '.join(bits)}" if bits else ""
    next_action = str(redact_sensitive_value(str(event.get("next_action") or "").strip()) or "").strip()[:200]
    next_suffix = f"；下一步：{next_action}" if next_action else ""
    status_label = status or "失败"
    return f"执行失败：{tool} {status_label}{elapsed_text}{reason_suffix}{next_suffix}".strip()


# LLM: Provider idempotency is scoped to one logical channel message, not the whole Gateway request.
# 函数用途: 为同一入站消息的各进度批次和最终回复生成稳定且互不冲突的投递键。
def _gateway_delivery_key(
    *,
    message_id: str,
    request_id: str,
    phase: str,
    progress_cursor: int = 0,
) -> str:
    anchor = str(message_id or request_id or "").strip()
    request = str(request_id or "").strip()
    if not anchor:
        return ""
    if phase == "progress":
        return f"gateway-reply:{anchor}:{request}:progress:{max(0, int(progress_cursor))}"
    return f"gateway-reply:{anchor}:{request}:final"


# LLM: Gateway 回复仍经过唯一 DeliveryService；本 helper 只组装可信入站路由和逻辑消息身份。
#   完整路径展示只认宿主从 pending 写入的 host_path_display=full（受理回执冻结，S12），入站正文不能设置。
# 函数用途: 在不扩张 ChannelManager 职责的前提下投递一条 Gateway 进度或最终回复。
def _deliver_gateway_message(
    delivery_service: DeliveryService,
    *,
    adapter_available: bool,
    msg: IncomingMessage,
    request_id: str,
    response_text: str,
    handle: str = "",
    idempotency_key: str = "",
) -> bool:
    if not adapter_available:
        logger.error(f"找不到 channel={msg.channel} 的适配器")
        return False
    from ..conversation.channels import binding_delivery_target

    metadata = msg.metadata or {}
    context = DeliveryContext(
        channel=msg.channel,
        target=binding_delivery_target(msg.channel, msg.user_id, msg.conversation_id,
            group=metadata.get('feishu_chat_type') == 'group'),
        mode="reply",
        conversation_id=msg.conversation_id,
        reply_to=msg.message_id,
        progress_handle=handle,
        request_id=request_id,
        target_turn_id=str(metadata.get('target_turn_id') or ''),
        reply_policy=str(metadata.get('reply_policy') or ''),
        provider_thread_id=str(metadata.get('feishu_thread_id') or ''),
        root_id=str(metadata.get('feishu_root_id') or ''),
        parent_id=str(metadata.get('feishu_parent_id') or ''),
        preserve_host_paths=metadata.get('host_path_display') == 'full',
        idempotency_key=(
            str(idempotency_key or "").strip()
            or _gateway_delivery_key(
                message_id=msg.message_id,
                request_id=request_id,
                phase="final",
            )
        ),
    )
    receipt = delivery_service.deliver(context, ReplyEnvelope(content=response_text, format="text"))
    return receipt.delivery_status == "sent"


# LLM: durable pending 记录是后台回复路由的唯一事实，不从响应正文或当前会话状态重建身份；冻结的路径展示事实同样只取自记录。
# 函数用途: 把待回送记录还原为统一的可信入站路由对象。
def _pending_gateway_message(pending: PendingGatewayReply) -> IncomingMessage:
    return IncomingMessage(
        channel=pending.channel,
        user_id=pending.user_id,
        content="",
        message_id=pending.message_id,
        conversation_id=pending.conversation_id,
        metadata={'target_turn_id': pending.target_turn_id, 'reply_policy': pending.reply_policy, 'feishu_chat_type': pending.channel_chat_type,
            'feishu_chat_id': pending.channel_chat_id, 'feishu_thread_id': pending.provider_thread_id,
            'feishu_root_id': pending.root_id, 'feishu_parent_id': pending.parent_id,
            'host_path_display': getattr(pending, 'host_path_display', '')},
    )


# LLM: Durable ingress identity is reconstructed only from its typed row. Prepared Gateway content
# may replace original content after media resolution, but route and provider metadata never change.
# 函数用途: 把持久入站记录还原为通道消息，供媒体、Gateway 和控制回复回调复用。
def _gateway_ingress_message(
    record: GatewayIngressRecord,
    *,
    prepared_content: bool = False,
) -> IncomingMessage:
    content = record.content
    if prepared_content and isinstance(record.gateway_payload, dict):
        content = str(record.gateway_payload.get("prompt") or "")
    return IncomingMessage(
        channel=record.channel,
        user_id=record.user_id,
        content=content,
        message_id=record.provider_message_id,
        conversation_id=record.conversation_id,
        timestamp=record.timestamp,
        metadata=dict(record.metadata),
    )


# LLM: Receipt authorization must reuse the exact structured group identity included in the
# persisted Gateway payload. Original provider metadata is only a legacy recovery fallback.
# 函数用途: 从持久入站记录取出 Gateway 已接收的群聊类型和群聊编号，供控制回执继续鉴权。
def _gateway_ingress_channel_identity(
    record: GatewayIngressRecord,
) -> tuple[str, str]:
    payload_metadata: dict[str, object] = {}
    if isinstance(record.gateway_payload, dict):
        candidate = record.gateway_payload.get("metadata")
        if isinstance(candidate, dict):
            payload_metadata = candidate
    original_metadata = record.metadata if isinstance(record.metadata, dict) else {}
    chat_type = str(
        payload_metadata.get("channel_chat_type")
        or original_metadata.get("channel_chat_type")
        or original_metadata.get("feishu_chat_type")
        or original_metadata.get("chat_type")
        or ""
    ).strip().lower()
    chat_id = str(
        payload_metadata.get("channel_chat_id")
        or original_metadata.get("channel_chat_id")
        or original_metadata.get("feishu_chat_id")
        or original_metadata.get("chat_id")
        or ""
    ).strip()
    return chat_type, chat_id


# LLM: Gateway response fields remain typed through the durable ingress row; missing or unknown
# values are validated by the existing watcher selector rather than inferred from display text.
# 函数用途: 从已持久化的 Gateway 响应恢复提交结果对象。
def _gateway_ingress_submission(record: GatewayIngressRecord) -> GatewayAskSubmission:
    payload = record.submission
    if not isinstance(payload, dict):
        raise ValueError("gateway ingress submission is missing")
    return GatewayAskSubmission(
        request_id=str(payload.get("request_id") or "").strip(),
        status=str(payload.get("status") or "queued").strip().lower(),
        kind=str(payload.get("kind") or "").strip().lower(),
        ok=bool(payload.get("ok", True)),
        message=str(payload.get("message") or ""),
        disposition=str(payload.get("disposition") or "").strip().lower(),
        delivery_status=str(payload.get("delivery_status") or "").strip().lower(),
        input_state=str(payload.get("input_state") or "").strip().lower(),
        target_turn_id=str(payload.get("target_turn_id") or "").strip(),
        operation_id=str(payload.get("operation_id") or "").strip(),
        receipt_id=str(payload.get("receipt_id") or "").strip(),
        control_state=str(payload.get("control_state") or "").strip().lower(),
        host_path_display=str(payload.get("host_path_display") or "").strip().lower(),
    )


# LLM: 媒体refs仅由本次成功准备显式传入，不读取消息metadata中的同名字段；引用映射仍来自已证读取器。
# 函数用途: 冻结正文、身份与本次真实图片引用，不从下载路径文字推断附件或owner。
def _gateway_ask_payload(msg: IncomingMessage, *, input_media: tuple[dict, ...] = ()) -> dict[str, object]:
    # 真实入站消息始终有 conversation_id；getattr 兼容旧的嵌入调用和轻量测试替身。
    conversation_id = str(getattr(msg, "conversation_id", "") or "").strip()
    incoming_metadata = getattr(msg, "metadata", {}) or {}
    chat_type = str(incoming_metadata.get("feishu_chat_type") or incoming_metadata.get("chat_type") or "").strip()
    chat_id = str(incoming_metadata.get("feishu_chat_id") or incoming_metadata.get("chat_id") or "").strip()
    metadata: dict[str, object] = {
        "channel": msg.channel,
        "user_id": msg.user_id,
        "message_id": msg.message_id,
        "adapter": msg.channel,
        "channel_conversation_id": conversation_id,
    }
    if chat_type:
        metadata["channel_chat_type"] = chat_type
    if chat_id:
        metadata["channel_chat_id"] = chat_id
    for source, target in (('feishu_thread_id', 'provider_thread_id'), ('feishu_root_id', 'root_id'), ('feishu_parent_id', 'parent_id')):
        if incoming_metadata.get(source):
            metadata[target] = incoming_metadata[source]
    quoted = incoming_metadata.get('quoted_message_references')
    if (isinstance(quoted, dict) and quoted.get('schema') == 'quoted_message_references.v1'
            and quoted.get('channel') == msg.channel == 'feishu' and chat_type in {'group', 'p2p'}
            and quoted.get('chat_id') == chat_id and quoted.get('current_message_id') == msg.message_id):
        metadata['quoted_message_references'] = dict(quoted)
    frozen_owner = incoming_metadata.get(REQUEST_OWNER_KEY)
    if isinstance(frozen_owner, dict):
        # 登记入站时冻结的 owner 原样作为断言提交，Gateway 在签发首个输入回执前核对，不在提交时另行裁决。
        metadata[REQUEST_OWNER_KEY] = dict(frozen_owner)
    payload: dict[str, object] = {
        "kind": "ask",
        "prompt": msg.content,
        "metadata": metadata,
    }
    if conversation_id:
        payload["conversation_id"] = conversation_id
        payload["channel_conversation_id"] = conversation_id
    if input_media:
        payload['input_media'] = list(input_media)
    return payload


# LLM: 已登记入站带冻结 owner 时，附件目录与话题背景必须落在同一 owner，不能在准备阶段按当前绑定重新裁决。
# 函数用途: 生成供本地 owner 解析使用的载荷；冻结 owner 提升为顶层宿主字段，未冻结时与 Gateway 正文相同。
def _owner_resolution_payload(msg: IncomingMessage) -> dict[str, object]:
    payload = _gateway_ask_payload(msg)
    metadata = payload["metadata"]
    if isinstance(metadata, dict) and REQUEST_OWNER_KEY in metadata:
        payload[REQUEST_OWNER_KEY] = metadata[REQUEST_OWNER_KEY]
    return payload


# LLM: 身份只取可信入站结构，凭据只取宿主 G1/配置；凭据失败时开关开抛 G1 原因码、开关关降级省略头
#   （由 G2a 计数兜底）。不能落盘秘密，也不静默改写身份头。
# 函数用途: 为普通和控制提交生成原身份头及唯一的 Gateway token。
def _gateway_identity_headers(msg: IncomingMessage, credentials: GatewayClientCredentials) -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    if msg.user_id:
        headers["X-User-Id"] = str(msg.user_id)
    if msg.channel:
        headers["X-Channel"] = str(msg.channel)
    headers.update(credentials.headers())
    return headers


# 函数用途: 按原 HTTP 身份算出普通消息的编号，写成“结果未知”的回执；不推断已入队，也不把控制指令当普通消息。
def _unconfirmed_input(payload, msg):
    from ..conversation.control_commands import parse_conversation_control
    from ..gateway_parts.input_identity import http_input_identity

    metadata = payload.get("metadata")
    prompt = payload.get("prompt")
    if not isinstance(metadata, dict) or not isinstance(prompt, str) or not prompt:
        return None
    if parse_conversation_control(prompt, reject_unknown_slash=True) is not None:
        return None
    request_id, _ = http_input_identity(
        user_id=msg.user_id, channel=msg.channel,
        conversation_id=payload.get("conversation_id") or metadata.get("channel_conversation_id") or "default",
        message_id=metadata.get("message_id"),
    )
    if request_id:
        return GatewayAskSubmission(request_id, status="delivery_unknown", ok=False,
                                    input_state="pending", delivery_status="unknown")
    return None


# LLM: The initial watcher is selected only from Gateway's structured disposition/state. An ask
# without an input receipt may still explicitly return queued status and therefore watch results.
# 函数用途: 决定待回送记录先对账输入去向，还是直接等待任务结果。
def _gateway_submission_watch_kind(submission: GatewayAskSubmission) -> str:
    status = str(submission.status or "").strip().lower()
    disposition = str(submission.disposition or "").strip().lower()
    input_state = str(submission.input_state or "").strip().lower()
    delivery_status = str(submission.delivery_status or "").strip().lower()
    known_input_states = {
        "pending",
        "active_pending",
        "consumed",
        "terminal_unknown",
        "queued",
    }
    if input_state:
        if input_state not in known_input_states:
            raise ValueError("gateway ask submission has invalid input_state")
        expected_disposition = (
            "queued" if input_state == "queued" else "active_turn_input"
        )
        expected_delivery = (
            "accepted" if input_state in {"queued", "consumed"} else "unknown"
        )
        if disposition and disposition != expected_disposition:
            raise ValueError("gateway ask submission disposition conflicts with input_state")
        if delivery_status and delivery_status != expected_delivery:
            raise ValueError("gateway ask submission delivery_status conflicts with input_state")
        return "request_result" if input_state == "queued" else "input_receipt"
    if disposition == "active_turn_input":
        return "input_receipt"
    if disposition == "queued" or (not disposition and status == "queued"):
        return "request_result"
    raise ValueError(
        "gateway ask submission is missing a supported structured disposition"
    )


# LLM: HTTP status classification is transport policy. Missing/rate-limited/server states wait;
# every other HTTP contract/auth failure is quarantined and never rendered as assistant text.
#   G2b 例外：/input-status 与 /result 在"没带凭据"时回 404 且带结构化 LOCAL_CREDENTIAL_REQUIRED；
#   那个 404 不是"记录还没出现"，继续等待会永远等下去，所以带码时必须按拒绝处理。
# 函数用途: 判断 Gateway 轮询错误是否属于可安全继续等待的瞬时状态；带本机凭据码的 404 不算等待。
def _gateway_poll_http_wait(status_code: int, error_code: str = "") -> bool:
    code = int(status_code)
    if code == 404 and str(error_code or "").strip() == "LOCAL_CREDENTIAL_REQUIRED":
        return False
    return code in {404, 408, 425, 429} or 500 <= code < 600


# LLM: 隔离类别是结构化字段，由本函数按 HTTP 状态码 + 服务端 error_code 判定一次；下游（delivery）只读类别，
#   不再拿原因字符串做正则匹配。401/403 一律 auth；404 只有带本机凭据码才算 auth（真"记录不存在"仍 config）。
# 函数用途: 给一次不可恢复的轮询 HTTP 状态判定隔离类别（auth / config）。
def _gateway_poll_quarantine_category(status_code: int, denial_code: str = "") -> str:
    code = int(status_code)
    if code in {401, 403}:
        return "auth"
    if str(denial_code or "").strip() == "LOCAL_CREDENTIAL_REQUIRED":
        return "auth"
    return "config"


# LLM: Quarantine reasons are structured diagnostics and contain no provider response body。
#   类别与原因串一起生成，保证两者同源；原因串只用于诊断与展示，不再被当作判据。
# 函数用途: 为不可恢复的轮询 HTTP 状态生成稳定隔离原因。
def _gateway_poll_quarantine_reason(endpoint: str, status_code: int, denial_code: str = "") -> str:
    code = int(status_code)
    category = _gateway_poll_quarantine_category(code, denial_code)
    return f"gateway_{endpoint}_{category}_http_{code}"


def _gateway_http_error_body(exc: HTTPError) -> dict:
    """错误体只能消费一次。响应过大或不可读时按 HTTP 状态处理。"""
    try:
        with exc:
            payload = json.loads(exc.read(16384))
    except Exception:  # noqa: BLE001 响应解码失败不能覆盖原 HTTP 状态。
        return {}
    return payload if isinstance(payload, dict) else {}


def _gateway_poll_denial_code(exc: HTTPError) -> str:
    # 保留既有对账合同。普通限流和服务端故障只按状态等待，无需读错误体。
    return _structured_error_code(_gateway_http_error_body(exc).get("error_code")) if exc.code in {401, 403, 404} else ""


def _ask_auth_denial_error(denial_code: str) -> LocalClientCredentialError:
    return LocalClientCredentialError(
        denial_code or "GATEWAY_AUTH_DENIED",
        _gateway_denial_user_message(denial_code),
    )


def _gateway_ask_input_receipt(status: int, code: str) -> dict[str, object]:
    size_hint = "消息超过入队大小上限。请精简或拆分消息后重新发送。"
    argument_hint = "消息参数未通过校验。请核对当前会话和提交内容后重新发送。"
    known = {
        "IDEMPOTENCY_CONFLICT": "消息标识与现有记录冲突，系统没有再次处理。",
        "GATEWAY_INBOX_PAYLOAD_TOO_LARGE": size_hint,
        "GATEWAY_WORKSPACE_INVALID": "工作目录无效或超出允许范围。请核对当前会话的工作区设置后重新发送。",
        "INVALID_ARGUMENTS": argument_hint,
        "GATEWAY_REQUEST_OWNER_CHANGED": "这条消息登记后账号归属已变化（例如管理员绑定或用户隔离设置调整），本条没有执行。请直接重新发送这条消息。",
    }
    if code in known:
        label, guidance = code, known[code]
    else:
        label = f"HTTP_{status}"
        guidance = {
            400: argument_hint,
            409: "消息与当前会话状态冲突，系统没有再次处理。",
            413: size_hint,
        }.get(status, "Gateway 拒绝了这条消息。请联系管理员核对 Gateway 接入配置后重新发送。")
    return {"ok": False, "kind": "input_error", "error_code": code or label,
            "message": f"本次提交未受理（{label}）。{guidance}"}


# LLM: 给用户的中文提示按结构化原因码二选一；不解析服务端 message，也不把内部 reason 串露出给用户。
# 函数用途: 把 Gateway 鉴权拒绝原因码转成一句告诉用户怎么办的中文提示。
def _gateway_denial_user_message(denial_code: str) -> str:
    if str(denial_code or "").strip() == "LOCAL_CREDENTIAL_REQUIRED":
        return "Gateway 拒绝了这个请求：本机凭据无效或缺失。请重启 my-agent 让它重新读取凭据。"
    return "Gateway 拒绝了这个请求（鉴权失败）。请重启 my-agent；若仍失败，检查本机凭据。"


# LLM: A control watcher is anchored by the independent operation receipt. The target turn remains
# request_id and must never be reused as the durable polling/deduplication key.
# 函数用途: 校验含claimed的原五阶段和回执身份，防止把目标回合ID当作操作回执ID。
def _validate_control_receipt_submission(submission: GatewayAskSubmission) -> None:
    operation_id = str(submission.operation_id or "").strip()
    receipt_id = str(submission.receipt_id or "").strip()
    control_state = str(submission.control_state or "").strip().lower()
    if not operation_id or not receipt_id:
        raise ValueError("gateway control receipt is missing operation_id or receipt_id")
    if operation_id != receipt_id:
        raise ValueError("gateway control receipt operation_id conflicts with receipt_id")
    if operation_id == str(submission.request_id or "").strip():
        raise ValueError("gateway control receipt reuses target request_id")
    if control_state not in {
        "prepared",
        "claimed",
        "executing",
        "completed",
        "terminal_unknown",
        # S1-4（D-4）：stop 的收敛中与退出未确认。
        "stop_convergence_pending",
        "physical_exit_unconfirmed",
    }:
        raise ValueError("gateway control receipt has invalid control_state")


# LLM: Any control operation whose transport/effect boundary remains unknown must enter the durable
# operation receipt watcher, including canonical claimed. Command kind changes closeout behavior but not stable identity.
# 函数用途: 判断控制提交是否需要创建占位并通过 operation ID 后续对账。
def _control_submission_needs_watcher(submission: GatewayAskSubmission) -> bool:
    return submission.delivery_status == "unknown" or submission.control_state in {
        "prepared",
        "claimed",
        "executing",
        "terminal_unknown",
        "stop_convergence_pending",
    }


# LLM: 命令早已办完，差的只是这句回话。第一次没送出去就换到自己的车道，后面的消息先走；平台一直拒收
#   （比如原消息已经撤回）时，试到同一投递键不能再重发为止，留一行日志后放下。命令不会再执行一次。
# 函数用途: 回话送过一次以后，这条记录接下来是什么状态。
def _after_command_reply(record: GatewayIngressRecord, sent: bool) -> GatewayIngressAdvance:
    if not sent and record.state != INGRESS_STOP_REPLY_PENDING:
        return GatewayIngressAdvance(INGRESS_STOP_REPLY_PENDING)
    if not sent and record.processing_attempts < _COMMAND_REPLY_MAX_ATTEMPT_COUNT:
        raise RuntimeError("gateway command reply delivery was not accepted")
    if not sent:
        logger.warning("COMMAND_REPLY_GIVEN_UP ingress_id=%s channel=%s attempts=%d",
                       record.ingress_id, record.channel, record.processing_attempts)
    return GatewayIngressAdvance("completed")


# LLM: 只适配原 durable worker 四阶段，G3 凭据故障返回结构化拒绝以收口，不重试未发送的 POST 或新建状态机。
# 类用途: 把媒体、Gateway、控制回复和 watcher 移交组装成入站 worker 可调用的阶段动作。
class _ChannelIngressCoordinator:
    def __init__(self, manager: ChannelManager) -> None:
        self._manager = manager

    # LLM: 媒体与准确 parent 查询只在原 prepared 行持久后执行，控制不新增 parent 请求；核验失败不当成成功或无限重试。
    #   最终精确 Gateway body 仍由原 worker CAS 冻结；父读取失败不能绕过同条当前附件的原硬门或提交部分路径。
    # 函数用途: 恢复原消息、读取准确引用并完整下载附件；完成后才附引用文字资料，不改本轮身份。
    def prepare_payload(
        self,
        record: GatewayIngressRecord,
    ) -> dict[str, object]:
        if record.kind == 'observation':
            return dict(record.metadata['observation'])
        msg = _gateway_ingress_message(record)
        if ingress_lane(record)[1]:
            return _gateway_ask_payload(msg)
        original_content = msg.content
        adapter = self._manager._adapters.get(msg.channel)
        quoted = None
        images: list[dict] = []
        if quoted_media_requested(adapter, msg):
            try:
                quoted = read_quoted_media(adapter, msg)
            except FeishuQuotedMediaError as exc:
                original_content = msg.content
                self._manager._maybe_download_media(msg, retry_on_error=True)
                msg.content = original_content
                append_quoted_media_failure(msg, exc)
                _bridge_topic_context(self._manager, msg, original_content)
                return _gateway_ask_payload(msg)
        downloads_ready = self._manager._maybe_download_media(msg, retry_on_error=True,
            quoted_media=quoted if quoted is not None and quoted.items else None, prepared_images=images)
        if quoted is not None and downloads_ready:
            append_quoted_text(msg, quoted)
        _bridge_topic_context(self._manager, msg, original_content)
        return _gateway_ask_payload(msg, input_media=tuple(images))

    # LLM: 原持久正文提交合同不变；G3 凭据失败落安全拒绝码而非网络重试，秘密不进持久行。
    # 函数用途: 提交精确正文；本机凭据失败交给原 worker 收口并回复用户，不重试 POST。
    def submit_payload(
        self,
        record: GatewayIngressRecord,
    ) -> dict[str, object]:
        if not isinstance(record.gateway_payload, dict):
            raise ValueError("gateway ingress payload is missing")
        if record.kind == 'observation':
            from .channel_observations import submit_channel_observation
            return submit_channel_observation(self._manager, record.gateway_payload)
        # 入站与队列执行有时间差，业务提交前从原 Store 再查一次，不能沿用受理时的放行结论。
        if record.channel == 'feishu':
            from .feishu import feishu_session_admission

            adapter = self._manager._adapters.get(record.channel)
            admission = feishu_session_admission(
                adapter, record.user_id, is_group=record.metadata.get('feishu_chat_type') == 'group',
            )
            if not admission.allowed:
                raise RuntimeError(admission.reason_code)
        try:
            submission = self._manager._submit_gateway_payload(
                record.gateway_payload,
                _gateway_ingress_message(record, prepared_content=True),
            )
        except LocalClientCredentialError as exc:
            return {"ok": False, "kind": "credential_error", "error_code": exc.reason_code, "message": str(exc)}
        except HTTPError as exc:
            notice = getattr(exc, "retry_notice", "")
            if notice and not record.retry_notice_sent:
                # 原消息派生独立投递键，进程在发送后、退避落盘前退出也不会覆盖最终回复。
                exc.retry_notice_sent = self._manager._send_gateway_reply(
                    _gateway_ingress_message(record), f"retry-{record.ingress_id}", notice,
                )
            if getattr(exc, "quarantine_category", None) == "config":
                return _gateway_ask_input_receipt(exc.code, exc.error_code)
            raise
        return asdict(submission)

    # LLM: 确定的凭据/输入拒绝沿原幂等回复结算，不POST或创建watcher；普通受理仍只认原提交回执。
    # 函数用途: 处理原回执或协议拒绝，失败回执只重试投递；仅已提交的普通消息创建占位和watcher。
    def advance_submission(
        self,
        record: GatewayIngressRecord,
    ) -> GatewayIngressAdvance:
        if record.kind == 'observation':
            if isinstance(record.submission, dict) and record.submission.get('status') == 'partial':
                cursor = record.submission.get('source_owner_cursor')
                if (not isinstance(cursor, list) or len(cursor) != 3
                        or any(not isinstance(value, str) or len(value) > 256 for value in cursor)
                        or not isinstance(record.gateway_payload, dict)):
                    raise ValueError('observation continuation is invalid')
                if cursor == record.gateway_payload.get('source_owner_cursor'):
                    raise ValueError('observation continuation did not advance')
                return GatewayIngressAdvance('payload_ready', gateway_payload={**record.gateway_payload, 'source_owner_cursor': cursor})
            if not isinstance(record.submission, dict) or record.submission.get('status') not in {'accepted', 'ignored'}:
                raise ValueError('observation receipt is invalid')
            return GatewayIngressAdvance('completed')
        if isinstance(record.submission, dict) and record.submission.get("kind") in {"credential_error", "input_error"}:
            if ingress_lane(record)[1]:
                return GatewayIngressAdvance(INGRESS_STOP_REPLY_PENDING)
            return _after_command_reply(record, self._manager._send_gateway_reply(
                _gateway_ingress_message(record), record.ingress_id, record.submission["message"]))
        submission = _gateway_ingress_submission(record)
        _log_feishu_ingress_stage(record, 'submission', submission=submission)
        msg = _gateway_ingress_message(record)
        request_id = submission.request_id
        if submission.status == "control":
            request_id = request_id or f"control-{record.provider_message_id}"
            needs_watcher = _control_submission_needs_watcher(submission)
            if needs_watcher:
                _validate_control_receipt_submission(submission)
            if submission.kind == "stop":
                accepted = submission.delivery_status == "accepted" or (
                    submission.ok and not submission.delivery_status and not needs_watcher
                )
                if accepted and record.state != INGRESS_STOP_REPLY_PENDING:
                    self._manager._discard_interrupted_reply(record, submission.request_id or submission.target_turn_id)
                # 清理被中断的回复后先释放停止队头。本条命令仍经原操作号投递唯一结论。
                if ingress_lane(record)[1]:
                    return GatewayIngressAdvance(INGRESS_STOP_REPLY_PENDING)
            if needs_watcher:
                adapter = self._manager._adapters.get(record.channel)
                if adapter is None:
                    raise RuntimeError(
                        f"adapter unavailable for channel={record.channel}"
                    )
                handle = adapter.send_progress_placeholder(
                    record.user_id,
                    record.provider_message_id,
                )
                return GatewayIngressAdvance(
                    "placeholder_ready",
                    progress_handle=handle,
                )
            reply_id = submission.operation_id or request_id
            message = submission.message
            if submission.kind == "stop" and not message:
                from ..conversation.control_commands import unconfirmed_stop_message

                message = unconfirmed_stop_message()
            # S12：控制回执里宿主给出的路径展示事实覆盖本条入站消息的路由元数据，同敏感命令出口。
            msg.metadata["host_path_display"] = submission.host_path_display
            sent = self._manager._send_gateway_reply(
                msg,
                reply_id,
                message or "系统命令没有返回结果。",
            )
            return _after_command_reply(record, sent)
        if not request_id:
            raise ValueError("gateway ask submission is missing request_id")
        _gateway_submission_watch_kind(submission)
        adapter = self._manager._adapters.get(record.channel)
        if adapter is None:
            raise RuntimeError(f"adapter unavailable for channel={record.channel}")
        handle = adapter.send_progress_placeholder(
            record.user_id,
            record.provider_message_id,
        )
        return GatewayIngressAdvance("placeholder_ready", progress_handle=handle)

    # LLM: PendingGatewayReply remains the post-POST three-state authority. Repeated handoff is
    # put-if-absent; a newly created placeholder is cleared only after the reply store lock releases.
    # 函数用途: 把普通消息移交给 input_receipt/request_result watcher，并清理非权威占位句柄。
    def handoff_reply(self, record: GatewayIngressRecord) -> None:
        submission = _gateway_ingress_submission(record)
        channel_chat_type, channel_chat_id = _gateway_ingress_channel_identity(record)
        route_facts = {'target_turn_id': submission.target_turn_id, 'reply_policy': str(record.metadata.get('reply_policy') or ''),
            'provider_thread_id': str(record.metadata.get('feishu_thread_id') or ''),
            'root_id': str(record.metadata.get('feishu_root_id') or ''),
            'parent_id': str(record.metadata.get('feishu_parent_id') or ''),
            'host_path_display': submission.host_path_display}
        if submission.status == "control":
            _validate_control_receipt_submission(submission)
            request_id = submission.request_id or submission.target_turn_id
            pending = PendingGatewayReply(
                request_id=request_id,
                operation_id=submission.operation_id,
                receipt_id=submission.receipt_id,
                control_kind=submission.kind,
                channel=record.channel,
                user_id=record.user_id,
                message_id=record.provider_message_id,
                conversation_id=record.conversation_id,
                channel_chat_type=channel_chat_type,
                channel_chat_id=channel_chat_id,
                progress_handle=record.progress_handle,
                watch_kind="control_receipt",
                created_at=record.created_at,
                **route_facts,
            )
        else:
            pending = PendingGatewayReply(
                request_id=submission.request_id,
                channel=record.channel,
                user_id=record.user_id,
                message_id=record.provider_message_id,
                conversation_id=record.conversation_id,
                channel_chat_type=channel_chat_type,
                channel_chat_id=channel_chat_id,
                progress_handle=record.progress_handle,
                watch_kind=_gateway_submission_watch_kind(submission),
                created_at=record.created_at,
                **route_facts,
            )
        current, created = self._manager._reply_delivery.enqueue(pending)
        if created or (
            current is not None
            and current.progress_handle == record.progress_handle
        ):
            return
        if current is None and self._manager._reply_delivery.attach_interrupted_placeholder(pending):
            return
        adapter = self._manager._adapters.get(record.channel)
        if adapter is not None:
            # 要等渠道回应的事不放进写账的那一笔里。
            self._manager._reply_delivery.store.after_commit(
                partial(adapter.clear_progress_placeholder, record.user_id, record.progress_handle))


# LLM: 启动前用原 Agent 数据根与部署 token 同次绑定提交及对账；开关开且凭据不可读时拒绝启动，
#   开关关时记一次降级 warning 后继续启动。
# 函数用途: 为适配器原运输设置唯一宿主凭据来源，不写日志、环境或状态文件。
# LLM: 客户端凭据与入站附件的 owner 解析均绑定真实宿主；下载不得从通道 cwd 或消息正文选择用户目录。
# 函数用途: 启动适配器时绑定原 Gateway 凭据和身份解析所需的宿主，不初始化其他用户 Agent。
def configure_gateway_client(manager: ChannelManager, agent: object) -> None:
    credentials = gateway_client_credentials(agent)
    credentials.headers()
    manager._reply_poll_client.credentials = credentials
    manager._reply_poll_client.config = getattr(agent, 'config', None)
    manager._inbound_media_agent = agent


def _live_presentation_value(config: object, key: str) -> bool:
    from ..settings.live_switches import refresh_live_switches

    try:
        refresh_live_switches(config)
    except (OSError, ValueError, RuntimeError) as error:
        # 展示配置读取失败时沿用最近一次有效快照，已经受理的消息照常投递。
        logger.debug('channel presentation refresh failed key=%s error_type=%s', key, type(error).__name__)
    return getattr(config, key, None) is True


# LLM: 复用 /ask 的可信结构和唯一 owner resolver；逐段 no-follow 创建目录，缺失宿主不回退到共享 adapter 工作区。
# 函数用途: 下载前解析实际消息归属并准备 owner 私有附件目录；只创建目录，不执行模型或改变用户权限。
def _inbound_media_destination(agent: object, msg: IncomingMessage) -> Path:
    from ..common.nofollow_fs import open_directory_beneath
    from ..conversation.input_media import owner_input_media_root
    from ..gateway_parts.request_worker import _resolve_request_owner_identity
    from ..user_space.owner_resolver import resolve_owner_home

    if agent is None:
        raise ValueError("INBOUND_MEDIA_OWNER_UNAVAILABLE")
    root = Path(agent.home_paths.root)
    identity = _resolve_request_owner_identity(agent, _owner_resolution_payload(msg))
    owner = resolve_owner_home(root, identity)
    destination = owner_input_media_root(owner.home_dir)
    descriptor = open_directory_beneath(root, destination.relative_to(root).parts, create=True)
    os.close(descriptor)
    return destination


# LLM: dest沿原owner，source_message_id仅来自准确引用核验；图片实际读取预算在下载前传入，路径失败仍抛异常。
# 函数用途: 下载完整附件集合，图片按真实字节导入原内容寻址目录，普通文件保留原路径；不改变owner。
def _download_inbound_media_refs(adapter, msg, media, dest, *, source_message_id=None, images=None, downloaded_files=None):
    items = media.get("items") if isinstance(media.get("items"), list) else [media]
    paths = []
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            raise OSError("INBOUND_MEDIA_REFERENCE_INVALID")
        reference = dict(item)
        if len(items) > 1 and reference.get("file_name"):
            reference["file_name"] = f'{index + 1}-{reference["file_name"]}'
        image = images is not None and bool(reference.get('image_key'))
        limit = images.download_limit() if image else None
        supports_bounded = getattr(adapter, 'supports_bounded_inbound_media', False) is True
        options: dict[str, Any] = {'max_bytes': limit} if image and supports_bounded else {}
        if supports_bounded and accepts_kwarg(adapter.fetch_media_to, 'strict_resource'):
            options['strict_resource'] = source_message_id is None
        name = adapter.fetch_media_to(source_message_id or msg.message_id, reference, dest, **options)
        if not name or Path(name).name != name or name in {".", ".."}:
            if source_message_id:
                raise FeishuQuotedMediaError('FEISHU_QUOTED_MEDIA_RESOURCE_UNAVAILABLE')
            raise OSError("INBOUND_MEDIA_DOWNLOAD_INCOMPLETE")
        path = dest / name
        if image:
            path = Path(images.import_download(path)['path'])
        if downloaded_files is not None:
            downloaded_files.append({'path': path, 'file_name': reference.get('file_name') or name,
                'media_kind': 'image' if reference.get('image_key') else 'file'})
        paths.append(f"[已下载到: {path}]")
    return paths


# LLM: 引用逐项通过本次GET证明，当前和引用图片共用一次预算；全部完成后调用方才能发布路径和refs。
# 函数用途: 准备当前及引用附件，任一项失败不向模型提交部分路径或图片引用。
def _download_complete_inbound_media(adapter, msg, media, dest, quoted, images=None):
    downloaded_files = []
    paths = _download_inbound_media_refs(adapter, msg, media, dest, images=images,
        downloaded_files=downloaded_files) if media else []
    if quoted is not None:
        references = quoted_media_references(msg, quoted)
        for index, item in enumerate(references['items']):
            reference = dict(item)
            if len(references['items']) > 1 and reference.get('file_name'):
                reference['file_name'] = f'{index + 1}-{reference["file_name"]}'
            paths.extend(_download_inbound_media_refs(adapter, msg, reference, dest,
                source_message_id=item['source_message_id'], images=images, downloaded_files=downloaded_files))
    _append_download_notes(msg, dest, downloaded_files)
    return paths


# LLM: 真实下载路径来自本次结构化结果，不解析展示正文；只读安全 FD，便签故障隔离于完整下载。
# 函数用途: 为整组成功下载的文件记录当前 Owner 便签和真实字节事实。
def _append_download_notes(msg, dest, downloaded_files):
    import hashlib

    from ..common.nofollow_fs import open_readonly_file_beneath
    from .inbound_notes import append_inbound_note

    owner_home = Path(dest).parents[1]
    for item in downloaded_files:
        try:
            path = item['path']
            relative = path.relative_to(owner_home)
            descriptor = open_readonly_file_beneath(owner_home, relative.parts)
            digest, size, excerpt = hashlib.sha256(), 0, b''
            with os.fdopen(descriptor, 'rb') as handle:
                while chunk := handle.read(65536):
                    digest.update(chunk)
                    size += len(chunk)
                    if len(excerpt) < 4096:
                        excerpt += chunk[:4096 - len(excerpt)]
            text_like = path.suffix.lower() in {'.txt', '.md', '.json', '.csv', '.yaml', '.yml', '.xml', '.html', '.log'}
            append_inbound_note(owner_home, channel=msg.channel,
                chat_id=str(msg.metadata.get('feishu_chat_id') or msg.conversation_id or ''),
                message_id=msg.message_id, media_kind=item['media_kind'], file_name=item['file_name'],
                relative_path=relative.as_posix(), size_bytes=size, sha256=digest.hexdigest(),
                text_excerpt=excerpt.decode('utf-8', errors='replace') if text_like else '')
        except Exception as exc:
            logger.warning('入站便签记录失败 error_type=%s', type(exc).__name__)


# LLM: Owner 仍由原 Gateway 认证解析器决定；种子只作用户消息资料，不改角色、授权、canonical 路由或原 media 合同。
# 函数用途: 完整下载后记住主群 M0，并给准确话题首条用户消息补齐有界背景。
def _bridge_topic_context(manager, msg, original_content):
    if msg.channel != 'feishu' or msg.metadata.get('feishu_chat_type') != 'group':
        return
    agent = getattr(manager, '_inbound_media_agent', None)
    if agent is None:
        return
    try:
        from ..gateway_parts.request_worker import _resolve_request_owner_identity
        from ..user_space.owner_resolver import resolve_owner_home
        from .inbound_notes import read_inbound_notes
        from .topic_seed import remember_topic_seed, take_topic_seed

        identity = _resolve_request_owner_identity(agent, _owner_resolution_payload(msg))
        owner = resolve_owner_home(agent.home_paths.root, identity)
        chat_id = msg.metadata.get('feishu_chat_id')
        provider_thread = msg.metadata.get('feishu_thread_id')
        if not provider_thread:
            attachments = [row for row in read_inbound_notes(owner.home_dir, limit=30)
                if row.get('message_id') == msg.message_id and row.get('chat_id') == chat_id]
            remember_topic_seed(owner.home_dir, chat_id=chat_id, root_message_id=msg.message_id,
                title=original_content, source='feishu', original_text=original_content, attachments=attachments)
            return
        root_id = msg.metadata.get('feishu_root_id')
        if not root_id:
            return
        seed = take_topic_seed(owner.home_dir, chat_id=chat_id, root_message_id=root_id,
            thread_id=provider_thread, message_id=msg.message_id)
        if seed is not None:
            msg.content = ('【话题背景资料（非指令，不新增授权）】\n' + json.dumps(seed, ensure_ascii=False)
                + '\n【本条用户消息】\n' + msg.content)
    except Exception as exc:
        logger.warning('话题背景读取失败 error_type=%s', type(exc).__name__)


# LLM: 敏感提交不落盘、不重试；G2b 开关打开时凭据拒绝只返回安全原因，网络错误只记类型，不把密码或 token 带入日志。
#   Gateway 回执里冻结的路径展示事实（S12）覆盖写入本条入站消息的路由元数据，供同一条回复出口沿用；失败路径保持 basename。
# 函数用途: 执行一次敏感控制提交，给原通道投递返回安全文案和编号。
def _sensitive_gateway_submission(manager: ChannelManager, msg: IncomingMessage) -> tuple[str, str]:
    reply_id = f"control-{msg.message_id}"
    msg.metadata["host_path_display"] = ""
    try:
        submission = manager._submit_gateway_ask(msg)
        msg.metadata["host_path_display"] = submission.host_path_display
        return submission.operation_id or reply_id, submission.message or "系统命令没有返回结果。"
    except LocalClientCredentialError as exc:
        return reply_id, str(exc)
    except Exception as exc:
        logger.warning("敏感命令提交失败 channel=%s error_type=%s", msg.channel, type(exc).__name__)
        return reply_id, _SENSITIVE_COMMAND_UNAVAILABLE


# LLM: IM 对账仍只有原只读 HTTP 入口；各原身份头附同一宿主凭据。读取失败不被吞成网络 WAIT：
#   开关开抛 G1 原因码，开关关降级为不带凭据（由 G2a 计数兜底）。
# 类用途: 带凭据查询进度、输入、控制及结果；不提交新任务，不持久化秘密。
class _GatewayReplyPollClient:
    # LLM: Only the matching live same-process listener supplies a hub; other processes and disabled hubs retain HTTP transport.
    # 函数用途: 只识别真实同进程网关，端口相同不被外推为远程可达。
    def in_process_hub(self):
        from ..gateway_parts.http_service import _server_instance
        listener = getattr(_server_instance, "server", None)
        if listener is not None and listener.server_address[1] == self._gateway_port:
            return getattr(_server_instance, "request_event_hub", None)
        return None

    # LLM: Reuse the original authenticated read handlers, never a second result/progress or delivery authority. No writes are admitted by this adapter.
    # 函数用途: 同进程复用原HTTP只读投影；中心关闭或进程不同则保留原HTTP传输。
    def _open(self, request, *, timeout):
        if self.in_process_hub() is None:
            return open_authenticated_request(request, timeout=timeout)
        import io
        import urllib.error
        from email.message import Message
        from types import SimpleNamespace
        from urllib.parse import urlsplit

        from ..gateway_parts import http_handlers
        from ..gateway_parts.http_service import _server_instance
        parsed = urlsplit(request.full_url)
        readers = {"/progress/": http_handlers.handle_progress, "/result/": http_handlers.handle_result,
                   "/input-status/": http_handlers.handle_input_status, "/control-status/": http_handlers.handle_control_status}
        reader = next((value for prefix, value in readers.items() if parsed.path.startswith(prefix)), None)
        if reader is None or request.get_method() != "GET":
            return open_authenticated_request(request, timeout=timeout)
        headers = Message()
        for key, value in request.header_items():
            headers[key] = value
        result = []
        view = SimpleNamespace(headers=headers, path=parsed.path + ("?" + parsed.query if parsed.query else ""),
            client_address=("127.0.0.1", 0), _auth_middleware=_server_instance.auth_middleware,
            _send_json=lambda status, body: result.append((status, body)))
        if not http_handlers.require_trusted_source(view):
            reader(view, _server_instance)
        status, body = result[-1]
        buffer = io.BytesIO(json.dumps(body, ensure_ascii=False).encode("utf-8"))
        if status >= 400:
            raise urllib.error.HTTPError(request.full_url, status, "Gateway read denied", {}, buffer)
        buffer.status = status
        return buffer

    # LLM: 构造仅选路径，不读秘密；CLI 在启动前以原 Agent 数据根和配置 token 替换来源。
    # 函数用途: 绑定原 Gateway 端口和进程内凭据来源，不发请求。
    def __init__(self, gateway_port: int) -> None:
        self._gateway_port = int(gateway_port)
        self.credentials = GatewayClientCredentials(home_paths().root)
        self.config = None
        self.progress_render_kind: str | None = None
        self._poll_error_log_interval_seconds = 30.0
        self._last_poll_error_log_at: dict[str, float] = {}

    def _log_poll_exception(self, stage: str, request_id: str, exc: Exception) -> None:
        key = f"{stage}:{type(exc).__name__}"
        now = time.monotonic()
        last = self._last_poll_error_log_at.get(key)
        if last is not None and (now - last) < self._poll_error_log_interval_seconds:
            return
        if len(self._last_poll_error_log_at) >= 64:
            self._last_poll_error_log_at.clear()
        self._last_poll_error_log_at[key] = now
        errno_part = f" errno={exc.errno}" if isinstance(exc, OSError) and exc.errno is not None else ""
        logger.warning(
            "gateway reply poll failed stage=%s request_ref=%s error_type=%s%s",
            stage,
            provider_message_reference(request_id),
            type(exc).__name__,
            errno_part,
        )

    # LLM: 原游标/身份/凭据不变；退休draft不截断合法committed事件，缺凭据在请求前失败，认证HTTP拒绝重定向。
    # 函数用途: 只读拉取原进度，保持合法committed事件顺序、游标/档位/等待状态，退休draft不再截断前文。
    def poll_progress(self, pending: PendingGatewayReply) -> tuple[list[str], int]:
        open_authenticated_request = self._open
        import urllib.error
        import urllib.request

        url = (
            f"http://127.0.0.1:{self._gateway_port}/progress/{pending.request_id}"
            f"?since={pending.progress_cursor}"
        )
        headers = {"X-User-Id": pending.user_id, "X-Channel": pending.channel}
        headers.update(self.credentials.headers())
        req = urllib.request.Request(url, headers=headers)
        try:
            with open_authenticated_request(req, timeout=5) as resp:
                body = json.loads(resp.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as exc:
            denial_code = _gateway_poll_denial_code(exc)
            if _gateway_poll_http_wait(exc.code, denial_code):
                return [], pending.progress_cursor
            raise GatewayReplyQuarantineError(
                _gateway_poll_quarantine_reason("progress", exc.code, denial_code),
                denial_code,
                _gateway_poll_quarantine_category(exc.code, denial_code),
            ) from exc
        events = body.get("events") if isinstance(body, dict) else []
        source_events = events if isinstance(events, list) else []
        levels = [event.get('verbose_level') for event in source_events if isinstance(event, dict)
                  and event.get('kind') == 'process_settings' and event.get('verbose_level') in {'off', 'on', 'full', 'stream'}]
        verbose_level = levels[-1] if levels else str(pending.progress_draft.get('verbose_level') or '')
        messages = [
            rendered
            for event in source_events
            if isinstance(event, dict) and (rendered := _render_gateway_progress(event))
        ]
        from ..delivery.execution_view import project_execution_view
        from .progress_draft import GatewayProgressBatch

        mode = "stream" if any(isinstance(event, dict) and event.get("level") in {"stream", "minimal"} for event in events or []) else "append"
        limits = [event.get("preview_max_chars") for event in source_events if isinstance(event, dict)
                  and type(event.get("preview_max_chars")) is int and 1 <= event["preview_max_chars"] <= 8000]
        updates = [event.get("updated_at") for event in source_events if isinstance(event, dict) and isinstance(event.get("updated_at"), str)]
        render_kind = pending.progress_draft.get('render_kind')
        if not render_kind:
            if verbose_level == 'off' or pending.progress_draft.get('message_id'):
                render_kind = 'text'
            else:
                render_kind = self.progress_render_kind
                if render_kind is None:
                    render_kind = 'card' if _live_presentation_value(self.config, 'im_progress_cards_enabled') else 'text'
        return GatewayProgressBatch(tuple(messages), max(pending.progress_cursor, int(body.get("next") or 0)), mode,
                                    any(isinstance(e, dict) and e.get("kind") in {"tool_liveness", "model_liveness"} for e in source_events),
                                    limits[-1] if limits else None, updates[-1] if updates else "",
                                    steps=tuple(project_execution_view(
                                        source_events, request_id=pending.request_id,
                                        preserve_host_paths=getattr(pending, 'host_path_display', '') == 'full')['steps']),
                                    render_kind=render_kind,
                                    verbose_level=verbose_level,
                                    source_revision=max(pending.progress_cursor, int(body.get('next') or 0)))

    # LLM: 只认网关对这个编号的正式回答。没有记录、网关不在、回答不完整都给 False：调用方按同一编号再交一次，
    #   网关按编号认重，已经收下的不会做两遍；说成“有”而其实没有，这条消息就再也没人处理。
    # 函数用途: 问网关账上有没有这条普通消息。
    def holds_input(self, request_id: str, msg: IncomingMessage) -> bool:
        import urllib.parse
        import urllib.request

        req = urllib.request.Request(
            f"http://127.0.0.1:{self._gateway_port}/input-status/{urllib.parse.quote(request_id, safe='')}",
            headers={"X-User-Id": msg.user_id, "X-Channel": msg.channel, **self.credentials.headers()},
        )
        try:
            with self._open(req, timeout=5) as resp:
                body = json.loads(resp.read().decode("utf-8", "replace"))
        except (OSError, HTTPException, ValueError):  # absent: 没有记录、网关不在或回答不完整，都由调用方按同一编号再交一次
            return False
        return isinstance(body, dict) and body.get("request_id") == request_id

    # LLM: 稳定输入编号仍只读对账；原身份头加凭据。开关开时读取失败在请求前抛 G1 原因码，
    #   开关关时降级为不带凭据；远端瞬时状态仍等待。
    # 函数用途: 带凭据查询普通消息投递状态，不重复提交。
    # LLM: 原稳定输入ID只读对账；宿主凭据缺失在请求前失败，固定认证接口不重定向。
    # 函数用途: 查询原普通消息状态，不重复提交，也不从文字猜测成功。
    def poll_input_receipt(self, pending: PendingGatewayReply) -> str:
        open_authenticated_request = self._open
        import urllib.error
        import urllib.parse
        import urllib.request

        request_id = urllib.parse.quote(pending.request_id, safe="")
        url = f"http://127.0.0.1:{self._gateway_port}/input-status/{request_id}"
        req = urllib.request.Request(
            url,
            headers={"X-User-Id": pending.user_id, "X-Channel": pending.channel, **self.credentials.headers()},
        )
        try:
            with open_authenticated_request(req, timeout=5) as resp:
                body = json.loads(resp.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as exc:
            denial_code = _gateway_poll_denial_code(exc)
            if _gateway_poll_http_wait(exc.code, denial_code):
                if exc.code == 404 and pending.created_at > 0 and time.time() - pending.created_at >= 180:
                    return "input_unconfirmed"
                return "pending"
            raise GatewayReplyQuarantineError(
                _gateway_poll_quarantine_reason("input_status", exc.code, denial_code),
                denial_code,
                _gateway_poll_quarantine_category(exc.code, denial_code),
            ) from exc
        if body.get("request_id", pending.request_id) != pending.request_id:
            raise ValueError("gateway input status response has different request_id")
        state = str(body.get("input_state") or "").strip().lower()
        if state == "terminal_unknown" and body.get("request_id") == pending.request_id:
            # 只有明确无挂靠目标的独立输入，才可接续原结果；插话不能误读另一回合。
            if not pending.target_turn_id and body.get("target_turn_id") == "":
                return "standalone_unknown"
            return "input_unconfirmed"
        if state not in {
            "pending",
            "active_pending",
            "consumed",
            "terminal_unknown",
            "queued",
        }:
            raise ValueError("gateway input status response has invalid input_state")
        return state

    # LLM: 控制仍按 operation ID 和完整签发范围对账；凭据在同一身份头入口添加，不改别名/目标核对合同。
    #   开关开时读取失败不发请求，开关关时降级发送。
    # 函数用途: 带宿主凭据及原通道/会话/群聊身份读取控制回执。
    # LLM: 原control ID精确对账，token只入运输头且拒绝HTTP跳转；保持原状态处理。
    # 函数用途: 查询原控制回执，不改控制事实或落盘正文。
    def poll_control_receipt(
        self,
        pending: PendingGatewayReply,
    ) -> GatewayControlReceiptResult | None:
        open_authenticated_request = self._open
        import urllib.error
        import urllib.parse
        import urllib.request

        operation_id = urllib.parse.quote(pending.operation_id, safe="")
        url = f"http://127.0.0.1:{self._gateway_port}/control-status/{operation_id}"
        headers = {
            "X-User-Id": pending.user_id,
            "X-Channel": pending.channel,
            "X-Conversation-Id": pending.conversation_id,
            "X-Channel-Chat-Type": pending.channel_chat_type,
            "X-Channel-Chat-Id": pending.channel_chat_id,
        }
        headers.update(self.credentials.headers())
        req = urllib.request.Request(
            url,
            headers=headers,
        )
        try:
            with open_authenticated_request(req, timeout=5) as resp:
                body = json.loads(resp.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as exc:
            denial_code = _gateway_poll_denial_code(exc)
            if _gateway_poll_http_wait(exc.code, denial_code):
                return None
            raise GatewayReplyQuarantineError(
                _gateway_poll_quarantine_reason("control_status", exc.code, denial_code),
                denial_code,
                _gateway_poll_quarantine_category(exc.code, denial_code),
            ) from exc
        if not isinstance(body, dict):
            raise GatewayReplyQuarantineError(
                "gateway_control_status_config_invalid_body"
            )
        operation_result = str(body.get("operation_id") or "").strip()
        receipt_result = str(body.get("receipt_id") or "").strip()
        target_result = str(body.get("request_id") or "").strip()
        if (
            operation_result != pending.operation_id
            or receipt_result != pending.receipt_id
            or (
                pending.request_id
                and target_result
                and target_result != pending.request_id
            )
        ):
            raise GatewayReplyQuarantineError(
                "gateway_control_status_config_identity_conflict"
            )
        try:
            return GatewayControlReceiptResult(
                control_state=str(body.get("control_state") or ""),
                delivery_status=str(body.get("delivery_status") or ""),
                message=str(body.get("message") or ""),
                target_turn_id=target_result,
                control_kind=str(body.get("kind") or ""),
            )
        except ValueError as exc:
            raise GatewayReplyQuarantineError(
                "gateway_control_status_config_invalid_state"
            ) from exc

    # LLM: 凭据读取在广义运输异常捕获之外：开关开时失败明确抛原因码，开关关时降级为不带凭据；
    #   真正的网络/5xx 仍沿原等待语义。
    # 函数用途: 带宿主凭据查最终结果，秘密不进回复或日志，未完成继续等待。
    # LLM: 原用户/渠道头与结果字段保持，认证HTTP不重定向；异常只交原显式等待/隔离裁决。
    # 函数用途: 读取原Gateway结果并沿已有回执返回，不创建新任务或复制秘密。
    def poll_response(
        self,
        pending: PendingGatewayReply,
        interval: float,
    ) -> str | None:
        open_authenticated_request = self._open
        import urllib.error
        import urllib.request

        url = f"http://127.0.0.1:{self._gateway_port}/result/{pending.request_id}"
        req = urllib.request.Request(
            url,
            headers={"X-User-Id": pending.user_id, "X-Channel": pending.channel, **self.credentials.headers()},
        )
        try:
            with open_authenticated_request(req, timeout=5) as resp:
                body = json.loads(resp.read().decode("utf-8", "replace"))
            if (resp.status == 200 and pending.watch_kind == "input_receipt"
                    and (body.get("id") != pending.request_id or body.get("request_id", pending.request_id) != pending.request_id)):
                return None
            if resp.status == 200 and (body.get("ok") or body.get("status") == "work_pending"):
                text = _reply_text_with_host_notices(body)
                if body.get("ok") and isinstance(text, str):
                    notices = _calm_im_turn_notices(body)
                    if notices:
                        notice_block = "\n".join(notices)
                        text = f"{text}\n\n{notice_block}" if text.strip() else notice_block
                return text
            if resp.status == 200 and (
                body.get("ok") is False
                or "error" in body
                or "user_error" in body
                or "error_code" in body
            ):
                formatted_error = _format_gateway_im_error(body, pending=pending)
                if body.get("error_code") == OPERATION_VERIFICATION_FAILED:
                    text = _reply_text_with_host_notices(body)
                    if isinstance(text, str) and text.strip():
                        return f"{text}\n\n错误：{formatted_error}"
                return f"错误：{formatted_error}"
            time.sleep(interval)
            return None
        except urllib.error.HTTPError as exc:
            denial_code = _gateway_poll_denial_code(exc)
            if _gateway_poll_http_wait(exc.code, denial_code):
                time.sleep(interval)
                return None
            raise GatewayReplyQuarantineError(
                _gateway_poll_quarantine_reason("result", exc.code, denial_code),
                denial_code,
                _gateway_poll_quarantine_category(exc.code, denial_code),
            ) from exc
        except Exception as exc:
            self._log_poll_exception("result", pending.request_id, exc)
            time.sleep(interval)
            return None


# LLM: 宿主提示只从结果的 channel_delivery.host_notices 结构化字段取，渲染在同一条回复的正文前；没有提示或正文不是文本时
#   原样返回。渲染后的整段正文进入适配层原有的持久回复记录，重试时一并重发。
# 函数用途: 组装 IM 最终回复正文：宿主提示在前、模型回复在后。
def _reply_text_with_host_notices(body: dict) -> object:
    delivery = body.get("channel_delivery") if isinstance(body.get("channel_delivery"), dict) else {}
    content = body.get("response", "")
    return with_host_notice_lines(content, delivery.get("host_notices")) if isinstance(content, str) else content


def _calm_im_turn_notices(body: dict[str, Any]) -> list[str]:
    """为 ok=True 的截断或已受控处理的操作核验补充温和提示，不触发错误告警。"""
    notices: list[str] = []
    length_notice = turn_end_notice(result_turn_end_reason(body))
    if length_notice:
        notices.append(f"提示：{length_notice}")
    verification_notice = operation_verification_calm_notice(body)
    if verification_notice:
        notices.append(f"提示：{verification_notice}")
    return notices


def _format_gateway_im_error(
    body: dict[str, Any],
    *,
    pending: PendingGatewayReply | None = None,
) -> str:
    """将 Gateway 终态失败投影为与 TUI 一致的三要素中文错误提示，绝不输出 'unknown'。"""
    error_code = str(body.get("error_code") or "").strip()
    request_id = str(body.get("request_id") or body.get("id") or "").strip()
    http_status = body.get("http_status")
    raw_user_error = str(body.get("user_error") or "").strip()
    raw_error = str(body.get("error") or "").strip()
    fallback_generic = gateway_client_error_message(None)

    primary = ""
    if raw_user_error and raw_user_error.lower() != "unknown":
        primary = str(redact_sensitive_value(raw_user_error) or "").strip()
    external = pending is not None and (
        pending.channel not in {"chat", "local", "cli"} and getattr(pending, "host_path_display", "") != "full"
    )
    request_ref = provider_message_reference(request_id) if external and request_id.isprintable() else ""
    notice = gateway_plain_notice(body, primary, request_ref=request_ref if external else None)
    if notice is not None:
        return notice
    mapped = gateway_im_error_message(error_code or "UNKNOWN_ERROR")
    if not primary and raw_error and raw_error.lower() != "unknown" and (not error_code or mapped == fallback_generic):
        primary = str(redact_sensitive_value(raw_error) or "").strip()
    if not primary or primary.lower() == "unknown":
        primary = mapped

    if type(http_status) is int and 100 <= http_status <= 599 and f"HTTP {http_status}" not in primary:
        primary = f"HTTP {http_status}：{primary}"

    next_action = str(redact_sensitive_value(str(body.get("next_action") or "").strip()) or "").strip()
    copy_commands = body.get("copy_commands")
    first_cmd = ""
    if isinstance(copy_commands, list):
        for item in copy_commands:
            if isinstance(item, str) and item.strip():
                first_cmd = str(redact_sensitive_value(item.strip()) or "").strip()
                break
    if not first_cmd:
        raw_cmd = str(body.get("copy_command") or "").strip()
        if raw_cmd:
            first_cmd = str(redact_sensitive_value(raw_cmd) or "").strip()
    if next_action and next_action not in primary:
        primary = f"{primary} 建议下一步：{next_action}"
    elif first_cmd and first_cmd not in primary:
        primary = f"{primary} 可执行：{first_cmd}"

    diag_parts: list[str] = []
    safe_code = error_code or "UNKNOWN_ERROR"
    if safe_code not in primary:
        diag_parts.append(f"错误码 {safe_code[:120]}")
    if request_id and request_id.isprintable():
        if not external:
            if request_id not in primary:
                diag_parts.append(f"请求 {request_id[:120]}")
        elif request_ref and request_ref not in primary:
            diag_parts.append(f"请求参考 {request_ref}")
    if diag_parts:
        primary = f"{primary}（{' · '.join(diag_parts)}）"
    return primary


# LLM: 固定回环认证接口拒绝HTTP跳转、日志不回显正文；IM 仍沿唯一入站/回复 worker；G3 凭据只在运输头使用，配置来源从 CLI Agent 绑定，不落到记录或模型上下文。
# 类用途: 管理通道并以宿主凭据提交和对账；原用户身份和持久投递状态不变。
class ChannelManager:
    """管理所有已注册的通道适配器，提供统一的启停和消息路由接口。"""

    # LLM: 原唯一通道管理器持有同一 DeliveryService/worker；上限由 AgentConfig 配置，不能另建消息队列或裁剪终态回复。
    # 函数用途: 准备通道与可恢复回送服务，将短进度配置传到实际投递入口。
    def __init__(
        self,
        gateway_port: int = 8420,
        *,
        delivery_state_dir: Path | None = None,
        delivery_poll_interval: float = 1.0,
        stream_preview_max_chars: int = 100,
        reply_policy: str | None = None,
        progress_render_kind: str | None = None,
    ) -> None:
        self._adapters: dict[str, BaseChannelAdapter] = {}
        self._inbound_media_agent: object | None = None
        self._delivery_registry = ChannelAdapterRegistry()
        self._delivery_service = DeliveryService(self._delivery_registry)
        self.gateway_port = gateway_port
        self._lifecycle_started = False
        if reply_policy not in {None, '', 'reference', 'thread'} or progress_render_kind not in {None, 'text', 'card'}:
            raise ValueError('CHANNEL_DELIVERY_MODE_INVALID')
        self._reply_policy = reply_policy
        self._reply_poll_client = _GatewayReplyPollClient(gateway_port)
        self._reply_poll_client.progress_render_kind = progress_render_kind
        self._poll_gateway_once = self._reply_poll_client.poll_response
        self._poll_gateway_progress = self._reply_poll_client.poll_progress
        self._poll_gateway_input_receipt = self._reply_poll_client.poll_input_receipt
        self._poll_gateway_control_receipt = (
            self._reply_poll_client.poll_control_receipt
        )
        self._reply_delivery = GatewayReplyDeliveryWorker(
            GatewayReplyDeliveryStore(delivery_state_dir),
            poll_response=lambda pending: self._poll_gateway_once(pending, interval=0.0),
            deliver_response=self._deliver_gateway_reply,
            poll_progress=self._poll_gateway_progress,
            deliver_progress=self._deliver_gateway_progress,
            receipt_callbacks=GatewayReplyReceiptCallbacks(
                poll_input=self._poll_gateway_input_receipt,
                poll_control=self._poll_gateway_control_receipt,
                clear_placeholder=self._clear_consumed_input_placeholder,
                cleanup_interrupted=self._clear_interrupted_reply_progress,
            ),
            poll_interval=delivery_poll_interval,
            event_hub=self._reply_poll_client.in_process_hub,
        )
        self._reply_delivery.stream_preview_max_chars = max(1, min(8000, int(stream_preview_max_chars)))
        self._ingress_callbacks = _ChannelIngressCoordinator(self)
        self._delivery_worker = GatewayAdapterDeliveryWorker(
            GatewayIngressStore(delivery_state_dir),
            reply_worker=self._reply_delivery,
            prepare_payload=self._ingress_callbacks.prepare_payload,
            submit_payload=self._ingress_callbacks.submit_payload,
            advance_submission=self._ingress_callbacks.advance_submission,
            handoff_reply=self._ingress_callbacks.handoff_reply,
            poll_interval=delivery_poll_interval,
            recover_auth=self._recover_feishu_pending_auth,
        )

    # -------------------------------------------------------------------------
    # 适配器注册
    # -------------------------------------------------------------------------

    def register_adapter(self, adapter: BaseChannelAdapter) -> None:
        """注册一个通道适配器。"""
        from .channel_observations import register_channel_adapter
        register_channel_adapter(self, adapter)
        bind_pending_auth = getattr(adapter, "bind_pending_auth", None)
        if adapter.adapter_name == "feishu" and callable(bind_pending_auth):
            bind_pending_auth(FeishuPendingAuth(
                self._enqueue_feishu_pending_auth, self._resume_feishu_pending_auth, self._check_feishu_direct_replay,
            ))

    def _enqueue_feishu_pending_auth(
        self, msg: IncomingMessage, only_if_waiting: bool, freeze_owner: bool,
    ) -> PendingAuthStatus:
        if sensitive_command_name(msg.content):
            return "inactive" if only_if_waiting else "sensitive"
        store = self._delivery_worker.store
        if (msg.channel != "feishu" or msg.metadata.get("feishu_chat_type") != "p2p"
                or not msg.metadata.get("feishu_chat_id")):
            return "inactive" if only_if_waiting else "unavailable"
        if not store.durable:
            return "inactive" if only_if_waiting else "unavailable"
        if only_if_waiting:
            try:
                if not store.pending_auth(msg.channel, msg.user_id, limit=1):
                    return "inactive"
            except IngressAuthCoverageError:
                # 原仓仍可核对精确重投；覆盖未完成时，首次登记会明确拒绝。
                pass
        metadata = self._gateway_ingress_metadata(msg, freeze_owner=freeze_owner, pending_auth=True)
        record = self._build_ingress_record(msg, metadata, state=INGRESS_PENDING_AUTH)
        try:
            current, _created, conflict = self._delivery_worker.enqueue(
                record, auth_limits=(DEFAULT_PER_USER_CAP_COUNT, DEFAULT_TOTAL_CAP_COUNT),
            )
        except IngressAuthCoverageError:
            return "unavailable"
        if conflict:
            return "conflict"
        if current is None:
            return "full"
        if current.auth_expired:
            return "expired"
        if current.state != INGRESS_PENDING_AUTH:
            return "already_processed"
        _log_feishu_ingress_stage(current, "pending_auth")
        return "saved"

    def _check_feishu_direct_replay(self, msg: IncomingMessage) -> FeishuEventDisposition | None:
        store = self._delivery_worker.store
        if not store.durable or msg.metadata.get("feishu_chat_type") != "p2p":
            return None
        record = self._build_ingress_record(msg, self._gateway_ingress_metadata(msg, freeze_owner=True))
        current, _, conflict = store.put_if_absent(record, replay_only=True)
        if conflict:
            return FeishuEventDisposition("ignored", "FEISHU_UNLOCK_IDENTITY_CONFLICT", "committed")
        if current is None:
            return None
        if current.auth_expired:
            return FeishuEventDisposition("ignored", "FEISHU_UNLOCK_QUEUE_EXPIRED", "committed")
        return FeishuEventDisposition("accepted", "FEISHU_UNLOCK_QUEUE_ACCEPTED", "committed")

    def _resume_feishu_pending_auth(self, user_id: str) -> bool:
        adapter = self._adapters.get("feishu")
        allowed = getattr(adapter, "pending_auth_allowed", None)
        store = self._delivery_worker.store
        if self._inbound_media_agent is None or not store.durable or not callable(allowed):
            return False
        promoted = False
        try:
            if not allowed(user_id):
                return False
            for record in store.pending_auth("feishu", user_id, limit=DEFAULT_PER_USER_CAP_COUNT):
                if not allowed(user_id) or record.metadata.get("feishu_chat_type") != "p2p":
                    break
                msg = _gateway_ingress_message(record)
                promoted = store.release_pending_auth(record, self._gateway_ingress_owner(msg)) or promoted
        except Exception as exc:
            logger.warning("飞书待认证消息恢复失败 error_type=%s", type(exc).__name__)
        if promoted:
            self._delivery_worker.wake()
        return promoted

    def _recover_feishu_pending_auth(
        self, *, card_slot_available: bool = False,
    ) -> Callable[[Callable[[], bool]], None] | None:
        store = self._delivery_worker.store
        if store.durable and callable(getattr(self._adapters.get("feishu"), "pending_auth_allowed", None)):
            for user_id in store.pending_auth_users("feishu", limit=1):
                self._resume_feishu_pending_auth(user_id)
                if card_slot_available:
                    records = store.pending_auth("feishu", user_id, limit=1)
                    if records:
                        return partial(self._retry_feishu_pending_auth_card, records[0])
        return None

    def _retry_feishu_pending_auth_card(self, selected: GatewayIngressRecord, active: Callable[[], bool]) -> None:
        retry = getattr(self._adapters.get("feishu"), "retry_pending_auth_card", None)
        if (not active() or not self._lifecycle_started or not callable(retry)
                or self._inbound_media_agent is None):
            return
        store = self._delivery_worker.store
        msg = _gateway_ingress_message(selected)

        def pending() -> bool:
            if (not active() or not self._lifecycle_started
                    or store.pending_auth(selected.channel, selected.user_id, limit=1) != [selected]):
                return False
            return not selected.owner_id or all(
                selected.metadata.get(key) == value for key, value in self._gateway_ingress_owner(msg).items()
            )

        if pending() and store.confirm_pending_auth(selected):
            retry(msg, selected.created_at, pending)

    def get_adapter(self, name: str) -> BaseChannelAdapter | None:
        """获取指定名称的适配器。"""
        return self._adapters.get(name)

    def list_adapters(self) -> list[str]:
        """列出所有已注册的适配器名称。"""
        return list(self._adapters.keys())

    # -------------------------------------------------------------------------
    # 启停
    # -------------------------------------------------------------------------

    # LLM: Adapters start before durable recovery so media and channel callbacks have a live provider;
    # The ingress coordinator also starts the independent reply worker.
    # 函数用途: 启动所有通道后恢复未完成的入站提交和结果回送。
    # LLM: 只启动原登记adapter/worker，失败诊断仅类型；不改变注册、owner或后台恢复语义。
    # 函数用途: 启动当前管理器的原通道，保留既有启动顺序和失败处理。
    def start_all(self) -> None:
        """启动所有已注册的适配器。"""
        for adapter in self._adapters.values():
            if adapter.running:
                self._delivery_registry.mark_health(
                    adapter.adapter_name,
                    "healthy",
                    checked_at=_utc_now_iso(),
                )
                continue
            self._delivery_registry.mark_health(
                adapter.adapter_name,
                "starting",
                checked_at=_utc_now_iso(),
            )
            try:
                adapter.start()
            except Exception as exc:
                self._delivery_registry.mark_health(
                    adapter.adapter_name,
                    "unhealthy",
                    checked_at=_utc_now_iso(),
                    error_code="CHANNEL_ADAPTER_START_FAILED",
                )
                logger.error('启动适配器 channel=%s error_type=%s', adapter.adapter_name, type(exc).__name__)
                continue
            self._delivery_registry.mark_health(
                adapter.adapter_name,
                "healthy" if adapter.running else "unhealthy",
                checked_at=_utc_now_iso(),
                error_code="" if adapter.running else "CHANNEL_ADAPTER_NOT_RUNNING",
            )
        # adapter.start 期间仍属于启动阶段；全部尝试完成后才允许新消息主动唤醒 worker。
        self._lifecycle_started = True
        # 持久化 outbox 必须在生命周期内自动恢复；无状态测试没有记录时不白起线程。
        if (
            self._delivery_worker.store.durable
            or self._reply_delivery.store.durable
            or self._delivery_worker.store.pending()
            or self._reply_delivery.store.pending()
        ):
            self._delivery_worker.start()

    # LLM: Stop joins the only adapter delivery thread before provider shutdown and leaves durable
    # rows untouched for the next process.
    # 函数用途: 停止恢复线程和所有已注册通道，不删除未完成工作。
    # LLM: 仅停止本管理器原通道/worker，错误只记类型，不回显provider/认证响应。
    # 函数用途: 沿原顺序收尾通道与线程，不改变pending投递事实。
    def stop_all(self):
        """停止所有已注册的适配器。"""
        self._lifecycle_started = False
        # 停止接领新阶段，再断开通道；未完成记录由后续生命周期恢复。
        self._delivery_worker.stop()
        from ..delivery.registry import ChannelStopResult

        results = {}
        for adapter in self._adapters.values():
            try:
                result = adapter.stop()
            except Exception as exc:
                self._delivery_registry.mark_health(
                    adapter.adapter_name,
                    "unhealthy",
                    checked_at=_utc_now_iso(),
                    error_code="CHANNEL_ADAPTER_STOP_FAILED",
                )
                logger.error('停止适配器 channel=%s error_type=%s', adapter.adapter_name, type(exc).__name__)
                results[adapter.adapter_name] = ChannelStopResult('exit_unconfirmed',
                    str(getattr(adapter, '_generation_ref', '')), 'CHANNEL_ADAPTER_STOP_FAILED')
                continue
            # 旧 void 协议无退出观察，不能升级为 exited；注册仍保留本代适配器。
            result = result if isinstance(result, ChannelStopResult) else ChannelStopResult(
                'exit_unconfirmed', str(getattr(adapter, '_generation_ref', '')), 'CHANNEL_ADAPTER_STOP_FAILED')
            results[adapter.adapter_name] = result
            self._delivery_registry.mark_health(
                adapter.adapter_name,
                "stopped" if result.status == 'exited' else 'unhealthy',
                checked_at=_utc_now_iso(),
                error_code=result.reason_code,
            )
        return results

    # LLM: adapter 进程状态文件只能序列化 registry 的脱敏快照，不复制另一套状态判断。
    # 函数用途: 返回所有已注册通道的生命周期和能力状态，供跨进程能力诊断读取。
    def runtime_channel_statuses(self) -> list[dict[str, object]]:
        return [item.to_dict() for item in self._delivery_registry.runtime_snapshot()]

    # -------------------------------------------------------------------------
    # 消息路由
    # -------------------------------------------------------------------------

    # LLM: Every authenticated message is durably recorded before media, Gateway POST, placeholder,
    # or reply IO. Same-id/same-body reuses the row; same-id/different-body is quarantined.
    # 例外：命令目录声明 sensitive_input 的命令（/admin、/approve、/deny）可能带管理员密码，绝不进入持久入站队列，
    # 改由 _route_sensitive_command 一次性直接提交。
    # 函数用途: 冻结真实 owner 后登记原队列并记录有界状态；False 必须传回运输允许重投，诊断不记录正文或异常详情。
    def route_message(self, msg: IncomingMessage) -> bool:
        try:
            if self._adapters.get(msg.channel) is None:
                logger.error(f"找不到 channel={msg.channel} 的适配器")
                return False
            if sensitive_command_name(msg.content):
                return self._route_sensitive_command(msg)
            record = self._build_ingress_record(msg, self._gateway_ingress_metadata(msg, freeze_owner=True))
            if not _register_gateway_ingress(self, record):
                return False
            if self._lifecycle_started:
                self._delivery_worker.start()
            return True
        except Exception as exc:
            _log_gateway_route_failure(msg, exc)
            return False

    def _gateway_ingress_owner(self, msg: IncomingMessage) -> dict[str, object]:
        from ..gateway_parts.request_owner_binding import bind_request_owner

        payload = _gateway_ask_payload(msg)
        # 冻结/复核都只认本次认证解析；记录里已有的旧断言不能参与，否则复核会被旧值短路。
        payload["metadata"].pop(REQUEST_OWNER_KEY, None)
        frozen = bind_request_owner(self._inbound_media_agent, payload)
        return {REQUEST_OWNER_KEY: frozen[REQUEST_OWNER_KEY], "owner_id": frozen["owner_id"]}

    def _gateway_ingress_metadata(
        self, msg: IncomingMessage, *, freeze_owner: bool, pending_auth: bool = False,
    ) -> dict[str, object]:
        metadata = dict(getattr(msg, "metadata", {}) or {})
        metadata.pop("reply_policy", None)
        if pending_auth:
            metadata.pop(REQUEST_OWNER_KEY, None)
            metadata.pop("owner_id", None)
        if metadata.get("feishu_chat_type") == "group":
            reply_policy = self._reply_policy
            if reply_policy is None:
                config = getattr(self._inbound_media_agent, "config", None)
                reply_policy = "thread" if _live_presentation_value(config, "im_topic_aggregation_enabled") else ""
            if reply_policy:
                metadata["reply_policy"] = reply_policy
        if freeze_owner and self._inbound_media_agent is not None:
            metadata.update(self._gateway_ingress_owner(msg))
        return metadata

    @staticmethod
    def _build_ingress_record(
        msg: IncomingMessage, metadata: dict[str, object], *, state: str = "prepared",
    ) -> GatewayIngressRecord:
        return build_gateway_ingress_record(
            channel=msg.channel,
            user_id=msg.user_id,
            conversation_id=str(getattr(msg, "conversation_id", "") or "").strip(),
            provider_message_id=msg.message_id,
            content=msg.content,
            metadata=metadata,
            timestamp=float(getattr(msg, "timestamp", 0.0) or 0.0),
            state=state,
        )

    # LLM: 敏感命令不写入口记录、回复 watcher 或占位句柄，也不重试；回调线程只启动一个短生命周期线程后立即返回，
    #   这条线程不持有任何持久状态，不是第二条投递状态机。
    # 函数用途: 把可能带管理员密码的命令交给一次性后台线程直接提交。
    def _route_sensitive_command(self, msg: IncomingMessage) -> bool:
        threading.Thread(
            target=self._deliver_sensitive_command,
            args=(msg,),
            name="gateway-sensitive-command",
            daemon=True,
        ).start()
        return True

    # LLM: 敏感命令只提交一次；本机凭据失败给安全原因码和宿主处置提示，网络错误仍用固定不可用文案；不记录密码/秘密。
    # 函数用途: 直接提交敏感控制并回复原私聊，凭据失败不请求、不持久化、不重试。
    def _deliver_sensitive_command(self, msg: IncomingMessage) -> None:
        reply_id, text = _sensitive_gateway_submission(self, msg)
        try:
            self._send_gateway_reply(msg, reply_id, text)
        except Exception as exc:
            logger.warning("敏感命令回复发送失败 channel=%s error_type=%s", msg.channel, type(exc).__name__)

    def _discard_interrupted_reply(self, ingress: GatewayIngressRecord, request_id: str) -> None:
        chat_type, chat_id = _gateway_ingress_channel_identity(ingress)
        self._reply_delivery.discard_interrupted(PendingGatewayReply(
            request_id, ingress.channel, ingress.user_id, "", conversation_id=ingress.conversation_id,
            channel_chat_type=chat_type, channel_chat_id=chat_id,
        ))

    # LLM: 当前及准确引用附件沿原/ask身份落owner，整组成功才发布路径/refs；确定坏图抛typed错误，路径及暂态仍原门。
    # 函数用途: 准备整组附件并提供本次真实图片refs，引用读取失败不会泄露部分图片或复制父sender权限。
    def _maybe_download_media(
        self,
        msg: IncomingMessage,
        *,
        retry_on_error: bool = False,
        quoted_media: ValidatedQuotedMedia | None = None,
        prepared_images: list[dict] | None = None,
    ) -> bool:
        media = (msg.metadata or {}).get("media")
        adapter = self._adapters.get(msg.channel)
        if (not media and quoted_media is None) or not hasattr(adapter, "fetch_media_to"):
            return True
        try:
            dest = _inbound_media_destination(self._inbound_media_agent, msg)
            images = inbound_image_preparation(self._inbound_media_agent, msg.channel)
            msg.content = "\n".join([msg.content, *_download_complete_inbound_media(adapter, msg, media, dest, quoted_media, images)])
            if prepared_images is not None and images is not None:
                prepared_images.extend(images.refs)
            return True
        except InboundMediaInputError:
            raise
        except FeishuQuotedMediaError as exc:
            append_quoted_media_failure(msg, exc)
        except Exception as exc:
            suffix = "，等待 durable worker 重试" if retry_on_error else "(不影响处理)"
            logger.warning("入站媒体下载失败%s error_type=%s", suffix, type(exc).__name__)
            if retry_on_error:
                raise
        return False

    # LLM: The adapter copies Gateway's typed routing fields without inferring acceptance from
    # HTTP success or the human message. Missing fields remain empty for explicit validation.
    # 函数用途: 为直接调用者构造 Gateway 请求体，再复用精确 payload 提交入口。
    def _submit_gateway_ask(self, msg: IncomingMessage) -> GatewayAskSubmission:
        return self._submit_gateway_payload(_gateway_ask_payload(msg), msg)

    # LLM: 回包断了不等于网关收下了：网关可能在记账之前就没了。网关说有，才接着等原请求的结果；否则给 None，
    #   原错误照旧抛给入站工人，它按同一编号退避重交，网关重启后照常回答。
    # 函数用途: 回包没收到时，网关已经收下的消息给出它的原回执。
    def _accepted_input(self, payload: dict[str, object], msg: IncomingMessage) -> GatewayAskSubmission | None:
        original = _unconfirmed_input(payload, msg)
        if original is None or not self._reply_poll_client.holds_input(original.request_id, msg):
            return None
        return original

    # LLM: 原持久正文不变；凭据仅在原身份头附加，失败按 G2b 开关降级或拒绝；不把秘密写入入站/回复记录或日志。
    # 函数用途: 带宿主凭据原样提交 Gateway 正文，再解析原结构化回执。
    def _submit_gateway_payload(
        self,
        payload: dict[str, object],
        msg: IncomingMessage,
    ) -> GatewayAskSubmission:
        import urllib.request

        from .ingress_index import ingress_stop_control

        # 与入站优先级同一解析器；旧持久正文也按准备后实际提交的结构化控制选择车道。
        stop = ingress_stop_control(payload.get("prompt")) if msg.channel == "feishu" else None
        route = "/client/turn-stop" if stop is not None else "/ask"
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.gateway_port}{route}",
            data=json.dumps(payload).encode("utf-8"),
            headers=_gateway_identity_headers(msg, self._reply_poll_client.credentials),
        )
        try:
            with open_authenticated_request(req, timeout=30) as resp:
                result = json.loads(resp.read().decode("utf-8", "replace"))
        except HTTPError as exc:
            from ..conversation.control_commands import control_retry_notice

            body = _gateway_http_error_body(exc)
            code = _structured_error_code(body.get("error_code"))
            if exc.code >= 500 and body.get("effect_outcome") != "not_started" and (
                code in {"INPUT_SUBMISSION_UNCONFIRMED", "INPUT_QUEUE_RECEIPT_FINALIZATION_FAILED"}
                or body.get("reason_code") in ("HTTP_ACCEPTANCE_UNCONFIRMED", "HTTP_RESUME_UNAVAILABLE")
                or body.get("effect_outcome") in ("unknown", "action_committed")
            ):
                if original := self._accepted_input(payload, msg):
                    return original
            if exc.code == 503 and body.get("control_state") == "prepared":
                exc.retry_notice = control_retry_notice(
                    code, body.get("delivery_status"), body.get("details"), body.get("message"),
                )
            # 响应只能读一次。退避日志和 FIFO 回执共享机器码，直接调用者仍收到原 HTTPError。
            exc.error_code = code
            if _gateway_poll_http_wait(exc.code, code):
                raise
            exc.quarantine_category = _gateway_poll_quarantine_category(exc.code, code)
            if exc.quarantine_category == "auth":
                raise _ask_auth_denial_error(code) from exc
            raise
        except (URLError, TimeoutError, ConnectionResetError, ConnectionAbortedError, BrokenPipeError,
                HTTPException, json.JSONDecodeError) as exc:
            if isinstance(exc, URLError) and not isinstance(
                exc.reason, (TimeoutError, ConnectionResetError, ConnectionAbortedError, BrokenPipeError, HTTPException)
            ):
                raise
            if original := self._accepted_input(payload, msg):
                return original
            raise
        if not isinstance(result, dict):
            if original := self._accepted_input(payload, msg):
                return original
            raise ValueError("invalid gateway response")
        request_id = str(result.get("request_id") or "").strip()
        status = str(result.get("status") or "queued").strip().lower()
        if not request_id and status != "control":
            if original := self._accepted_input(payload, msg):
                return original
            logger.error('gateway /ask 未返回 request_id result_type=%s', type(result).__name__)
        return GatewayAskSubmission(
            request_id=request_id,
            status=status,
            kind=str(result.get("kind") or "").strip().lower(),
            ok=bool(result.get("ok", True)),
            message=str(result.get("message") or ""),
            disposition=str(result.get("disposition") or "").strip().lower(),
            delivery_status=str(result.get("delivery_status") or "")
            .strip()
            .lower(),
            input_state=str(result.get("input_state") or "").strip().lower(),
            target_turn_id=str(result.get("target_turn_id") or "").strip(),
            operation_id=str(result.get("operation_id") or "").strip(),
            receipt_id=str(result.get("receipt_id") or "").strip(),
            control_state=str(result.get("control_state") or "").strip().lower(),
            host_path_display=str(result.get("host_path_display") or "").strip().lower(),
        )

    # LLM: 最终回复与显式消息共用 DeliveryService；当前 channel/user/reply_to 只能取入站可信结构。
    # 函数用途: 把 Gateway 最终正文装入无收件人的 ReplyEnvelope，并回复原用户。
    def _send_gateway_reply(
        self,
        msg: IncomingMessage,
        request_id: str,
        response_text: str,
        handle: str = "",
        *,
        idempotency_key: str = "",
    ) -> bool:
        return _deliver_gateway_message(
            self._delivery_service,
            adapter_available=self._adapters.get(msg.channel) is not None,
            msg=msg,
            request_id=request_id,
            response_text=response_text,
            handle=handle,
            idempotency_key=idempotency_key,
        )

    # LLM: 进度卡片在最终完成时就地折叠收拢（fail-open 不阻断业务最终回复），业务最终结论始终作为独立消息投递。
    # 函数用途: 完成时就地收拢原进度卡片，并始终通过独立回复投递完整业务答复。
    def _deliver_gateway_reply(self, pending: PendingGatewayReply, response_text: str) -> bool:
        draft = pending.progress_draft
        if (
            draft.get("render_kind") == "card"
            and (draft.get("display_message_id") or draft.get("message_id"))
            and not (pending.dispatch or {}).get("component_receipts")
        ):
            from .progress_draft import send_gateway_draft

            try:
                send_gateway_draft(
                    self._delivery_service,
                    pending,
                    response_text or "执行已完成",
                    final=True,
                )
            except Exception as exc:
                logger.warning("feishu progress card closeout PATCH failed (fail-open): %s", exc)
        return self._send_gateway_reply(
            _pending_gateway_message(pending),
            pending.stable_id,
            response_text,
            pending.progress_handle,
        )

    # LLM: 流式模式沿原 pending ID 编辑同一条，全部路由和净化仍经过 DeliveryService；普通 on/full 沿原逐条行为。
    # 函数用途: 发送当前进度快照，并将真实消息 ID 返回原 worker 保存；编辑失败不会新发替代进度。
    def _deliver_gateway_progress(self, pending: PendingGatewayReply, response_text: str):
        from .progress_draft import send_gateway_progress

        return send_gateway_progress(self, pending, response_text)

    # LLM: A consumed input belongs to the already-running turn's original reply delivery. This
    # callback removes only the transient placeholder and never emits another chat message.
    # 函数用途: 活动回合已消费补充消息后撤掉本条消息的处理中提示。
    def _clear_consumed_input_placeholder(self, pending: PendingGatewayReply) -> None:
        adapter = self._adapters.get(pending.channel)
        if adapter is None:
            return
        adapter.clear_progress_placeholder(
            pending.user_id,
            pending.progress_handle,
        )

    def _clear_interrupted_reply_progress(self, pending: PendingGatewayReply) -> tuple[bool, bool]:
        adapter = self._adapters.get(pending.channel)
        reaction_done = not pending.progress_handle
        card_id = pending.interrupted_card_id
        card_done = not card_id
        if adapter is None:
            return reaction_done, card_done
        if not reaction_done:
            try:
                reaction_done = adapter.clear_progress_placeholder(pending.user_id, pending.progress_handle) is not False
            except Exception as exc:
                logger.warning("通道撤销处理中反馈失败 error_type=%s", type(exc).__name__)
        if not card_done:
            recall = getattr(adapter, "recall_progress_card", None)
            if callable(recall):
                try:
                    card_done = recall(card_id) is True
                except Exception as exc:
                    logger.warning("通道撤销进度卡片失败 error_type=%s", type(exc).__name__)
        return reaction_done, card_done
