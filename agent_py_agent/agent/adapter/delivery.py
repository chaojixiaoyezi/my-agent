from __future__ import annotations

"""LLM: Gateway 负责执行请求；本模块在原 pending/sent 中记录 dispatch 意图、进程身份和 epoch，禁止 TTL 直接授权重发。

模块用途: 让飞书等交互通道的回调立即返回，异常诊断只记录类型和匿名引用；长任务完成后由可恢复后台线程把真实结果送回用户。
"""

import hashlib
import heapq
import json
import logging
import math
import os
import random
import re
import sqlite3
import stat
import sys
import threading
import time
from collections import deque
from collections.abc import Callable, Iterable
from concurrent.futures import wait
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, fields, replace
from functools import partial
from itertools import islice
from pathlib import Path
from time import monotonic
from time import (
    monotonic as _io_clock,  # 读预算与 json_io.check_io_deadline 同一时钟；测试改 monotonic 不影响它。
)

from ..common.json_io import _sync_parent_directory, locked_json_path, terminal_json_path
from ..conversation.channels import UrgentOutcome
from ..delivery.registry import NOTIFY_CHANNEL
from ..delivery.urgent import ring_sent_message, urgent_identity
from ..gateway_parts.recovery_pending_index import directory_page, private_projection_connection
from ..io.projection_read_error import ProjectionReadUnavailableError
from ..io.readonly_sqlite import _regular_identity
from ..runtime_db.schema import CH_DELIVERY_SQL
from .dead_claims import claimant_name, release_dead_claims
from .ingress_index import (
    RetainedLegacyProjection,
    adopt_projection,
    projection_batch,
    projection_pages,
    refresh_gateway_kept_db_identity,
    settle_index_row,
    stale_projection_pages,
)
from .reply_lanes import ReplyLanes

_LOGGER = logging.getLogger(__name__)
_SCHEMA_VERSION = 8
# 已外发回执正文保留 7 天：足够排查与重放，又不长期占用会话存储。
_SENT_RECEIPT_RETENTION_SECONDS = 7 * 24 * 60 * 60
# 同一回送存储两次完整维护之间的最短间隔秒数。
_SENT_RECEIPT_MAINTENANCE_INTERVAL_SECONDS = 60.0
# sent 回执维护单片最多检查的文件数。
_SENT_RECEIPT_MAINTENANCE_SLICE_FILES = 128
# sent 回执维护单片墙钟预算毫秒数。
_SENT_RECEIPT_MAINTENANCE_SLICE_MS = 25
# 认领一次外部投递的默认租约 120 秒；已开始外发时还必须核验旧执行者，过期不等于死亡。
_DEFAULT_CLAIM_TTL_SECONDS = 120.0
# 投递循环同类异常日志的限频窗口 60 秒：轮询约每秒一轮，持续失败时同一异常在窗口内只记一次，
# 既保留"还在失败"的可观测性，又不把日志刷爆。
_LOOP_ERROR_LOG_INTERVAL_SECONDS = 60.0
# 首次确认尚在执行的控制回执定向重读前最多等待的秒数。
_INITIAL_CONTROL_REPOLL_SECONDS = 0.1
# 停机时最多等正在发出的消息这么久，让它们把“已发”记下。
# measured: 12-22 故障测试的 459 条回复，对方收下以后到记完账中位数 2 毫秒；对方一直卡住时，停机仍要在 5 秒内结束。
_SENDS_IN_FLIGHT_WAIT_SECONDS = 1.0
# 仅在发布后的这个秒数内安排控制回执的首次快速重读。
_INITIAL_CONTROL_MAX_AGE_SECONDS = 1.0
# 每轮可以安排快速重读的控制回执条数。
_INITIAL_CONTROL_BATCH_COUNT = 4
_INTERRUPTED_CLEANUP = "interrupted_cleanup"
# 供应商始终拒绝清理时，记录未确认回执并释放后台重试名额。
_INTERRUPTED_CLEANUP_MAX_ATTEMPT_COUNT = 8
_PENDING_WATCH_KINDS = frozenset(
    {"input_receipt", "request_result", "control_receipt", "host_delivery", _INTERRUPTED_CLEANUP}
)
# S1-4（D-4）：stop 新增收敛中（stop_convergence_pending，继续轮询）与退出未确认（physical_exit_unconfirmed，回送结论）。
_CONTROL_RECEIPT_STATES = frozenset(
    {"prepared", "claimed", "executing", "completed", "terminal_unknown",
     "stop_convergence_pending", "physical_exit_unconfirmed"}
)
# LLM: 隔离类别是结构化字段：manager 在生成隔离时按 HTTP 状态码 + 服务端 error_code 判定，delivery 只读它，
#   不再拿原因字符串做正则匹配（AGENTS.md：机器判断只用结构化事实）。`auth` 才给用户可见回复。
QUARANTINE_CATEGORY_AUTH = "auth"


# LLM: 新字段损坏时不能退回“未外发”；旧 schema 的空标记仍按原路径读取。
# 函数用途: 校验当前 pending 的外发意图，防止丢身份后错误重发。
def _validated_dispatch(value: object, epoch: int) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ValueError("invalid gateway reply dispatch marker")
    if not value:
        return {}
    marker = dict(value)
    if marker.get("state") not in {"dispatch-started", "retryable"}:
        raise ValueError("invalid gateway reply dispatch state")
    marker_epoch = int(marker.get("claim_epoch") or 0)
    if not 0 < marker_epoch <= epoch or not marker.get("owner"):
        raise ValueError("invalid gateway reply dispatch claim")
    if not marker.get("message_key") or not marker.get("message_sequence"):
        raise ValueError("missing gateway reply dispatch message identity")
    digest = str(marker.get("payload_sha256") or "")
    if len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
        raise ValueError("invalid gateway reply dispatch payload digest")
    return marker


# LLM: TTL 与 attempt 死亡是不同事实；结束后明确可重试的标记由当前 worker 持久提交，不靠墙钟猜。
# 函数用途: 决定旧外发是否阻止另一 worker 领取。
def _dispatch_claim_blocked(record: PendingGatewayReply) -> bool:
    marker = record.dispatch
    if not marker or marker.get("state") == "retryable":
        return False
    return _dispatch_owner_live(marker.get("owner_process")) is not False


# 函数用途: 领取租约还没到期时，只有外发意图里记的进程已证实死亡才可以提前接手，用同一投递键接着发。
def _claim_held(record: PendingGatewayReply, now: float) -> bool:
    return bool(record.claim_owner and record.claim_expires_at > now
                and (not record.dispatch or _dispatch_owner_live(record.dispatch.get("owner_process")) is not False))


# LLM: 原进程核验的 is_pid_alive 把所有 OSError 当死；先排除权限/不可读，再复用 host/PID/start_time 判定。
# 函数用途: 只在当前进程域有明确死亡证据时允许接管，异常与字段缺失一律未知。
def _dispatch_owner_live(identity: object) -> bool | None:
    from ..gateway_parts.daemon_metadata import process_host_id, process_identity_is_live

    if not isinstance(identity, dict) or identity.get("host_id") != process_host_id():
        return None
    try:
        pid = int(identity.get("pid") or 0)
        if pid <= 0:
            return None
        if os.name == "nt":
            from ..common.heartbeat import windows_process_alive

            observed = windows_process_alive(pid)
            if observed is not True:
                return observed
        else:
            os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except (OSError, ValueError, TypeError):
        return None
    try:
        return process_identity_is_live(identity)
    except Exception as exc:
        errno_part = f" errno={exc.errno}" if isinstance(exc, OSError) and exc.errno is not None else ""
        _LOGGER.debug("dispatch owner live check failed error_type=%s%s", type(exc).__name__, errno_part)
        return None


# LLM: 能力只取回调所属 adapter 或其唯一注册表，不按 channel 名/方法文本猜支持。
# 函数用途: 在不改 ChannelManager 接线的情况下取它已注册的实际 adapter；缺声明按不支持。
def _delivery_adapter(callback: object, channel: str) -> object | None:
    receiver = getattr(callback, "__self__", None)
    registry = getattr(receiver, "_delivery_registry", None)
    if registry is not None:
        return registry.adapter_for(channel)
    return receiver if receiver is not None else getattr(callback, "delivery_adapter", None)


# LLM: provider 去重可能只有有限窗口；时间倒退或超过首次 dispatch 的窗口都不能盲目重发。
# 函数用途: 核对原标记是否仍可用渠道稳定键安全重放。
def _provider_replay_allowed(adapter: object, marker: dict[str, object]) -> bool:
    from ..delivery.registry import provider_replay_allowed

    components = marker.get('component_receipts')
    if isinstance(components, (list, tuple)) and components:
        return all(isinstance(item, dict) and (
            item.get('phase') == 'send_confirmed' or
            (item.get('first_dispatch_at') is None and item.get('phase') in {'accepted', 'upload_confirmed'}) or
            provider_replay_allowed(adapter, item, now=time.time())) for item in components)
    return provider_replay_allowed(adapter, marker, now=time.time())


# LLM: message key 复用 manager 的既有结构生成器，不带 claim_epoch；epoch 只用于本地栅栏。
# 函数用途: 为当前逻辑消息构造外发前落盘的意图，进度与最终回复独立。
def _dispatch_marker(record: PendingGatewayReply, text: str, message: tuple[str, int]) -> dict[str, object]:
    from ..gateway_parts.daemon_metadata import build_process_identity
    from .manager import _gateway_delivery_key

    sequence, next_cursor = message
    phase = "progress" if sequence.startswith("progress:") else "final"
    return {
        "state": "dispatch-started", "owner": record.claim_owner,
        "claim_epoch": record.claim_epoch, "owner_process": build_process_identity(),
        "message_sequence": sequence, "next_cursor": next_cursor,
        "message_key": _gateway_delivery_key(
            message_id=record.message_id, request_id=record.stable_id,
            phase=phase, progress_cursor=(0 if record.progress_draft.get("mode") == "stream" and not record.progress_draft.get("message_id") else record.progress_cursor),
        ),
        "payload_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "started_at": record.dispatch.get("started_at", time.time()),
        'first_dispatch_at': record.dispatch.get('first_dispatch_at', time.time()) if not record.dispatch else record.dispatch.get('first_dispatch_at'),
        'component_receipts': list(record.dispatch.get('component_receipts',
            record.progress_draft.get('component_receipts', ()) if phase == 'progress' and record.progress_draft.get('reconcile_pending') else ())),
    }


# 函数用途: 在已领取的记录上写下“正要外发这条”。
def _with_dispatch(claimed: PendingGatewayReply, *, text: str, message: tuple[str, int]) -> PendingGatewayReply:
    return replace(claimed, dispatch=_dispatch_marker(claimed, text, message))


def _correlation_fields(record) -> dict[str, object]:
    from .protocol import provider_message_reference
    start, end = record.dispatch.get("started_at"), record.dispatch.get("completed_at")
    duration = max(0.0, end - start) if type(start) in (int, float) and type(end) in (int, float) else None
    return {"message_ref": provider_message_reference(record.message_id),
            "request_ref": provider_message_reference(record.request_id),
            "target_turn_id": record.target_turn_id,
            "dispatch_started_at": record.dispatch.get("started_at"),
            "dispatch_completed_at": end, "dispatch_duration_seconds": duration}


# LLM: 只装配原 sent 回执字段，持久化与 epoch CAS 仍由 store 负责，不产生另一份事实源。
# 函数用途: 集中构造当前逻辑消息的终态回执，避免写盘方法混入字段装配而越过尺寸边界。
def _terminal_claim_receipt(record: PendingGatewayReply, disposition: str, reason: str) -> dict[str, object]:
    receipt: dict[str, object] = {
        "schema_version": _SCHEMA_VERSION,
        **_correlation_fields(record),
        "request_id": record.request_id,
        "operation_id": record.operation_id,
        "sent_at": time.time(),
        "disposition": str(disposition or "unknown").strip().lower(),
        "claim_epoch": record.claim_epoch,
        "message_sequence": str(record.dispatch.get("message_sequence") or ""),
        "message_key": str(record.dispatch.get("message_key") or ""),
        'component_receipts': list(record.dispatch.get('component_receipts', ())),
        'channel': record.channel, 'target': record.user_id, 'reply_to': record.message_id,
        'conversation_id': record.conversation_id,
        'channel_chat_type': record.channel_chat_type, 'channel_chat_id': record.channel_chat_id,
        'reply_policy': record.reply_policy,
        'payload_sha256': record.dispatch.get('payload_sha256', ''),
        # 步骤散列只供在途卡片去重；终态仍需保留展示步骤与宿主投递摘要。
        'progress_draft': {key: value for key, value in record.progress_draft.items() if key != 'step_id_hashes'},
    }
    if reason:
        receipt["reason"] = str(reason)
    return receipt


# LLM: 用户可见文案按结构化原因码二选一；不解析服务端 message，也不把内部 reason 串露出给用户。
# 函数用途: 给鉴权拒绝生成一句中文的、告诉用户怎么办的提示。
def _gateway_denial_text(denial_code: str) -> str:
    if str(denial_code or "").strip() == "LOCAL_CREDENTIAL_REQUIRED":
        return "Gateway 拒绝了这个请求：本机凭据无效或缺失。请重启 my-agent 让它重新读取凭据。"
    return "Gateway 拒绝了这个请求（鉴权失败）。请重启 my-agent；若仍失败，检查本机凭据。"


# LLM: Auth/config failures are typed transport quarantine signals, never user-visible reply text.
# 类用途: 通知回送 worker 持久隔离无法继续对账的 Gateway watcher。
class GatewayReplyQuarantineError(RuntimeError):
    # LLM: category 只承载结构化类别（auth/config，见 QUARANTINE_CATEGORY_*）；denial_code 只承载服务端
    #   结构化 error_code（g2bfix1 约定的 LOCAL_CREDENTIAL_REQUIRED）。两者都缺省，缺省时按非 auth 处理。
    #   "要不要给用户回一句"由 delivery 的 _terminalize_quarantine 直接读 self.category 判定，
    #   这里不再提供字符串匹配的派生属性（AGENTS.md：机器判断只用结构化事实，且不留双份判据）。
    # 函数用途: 记录一次隔离的类别、原因与服务端原因码。
    def __init__(self, reason: str, denial_code: str = "", category: str = "") -> None:
        self.reason = str(reason or "gateway_reply_quarantine")
        self.denial_code = str(denial_code or "").strip()
        self.category = str(category or "").strip().lower()
        super().__init__(self.reason)


# LLM: Control polling returns structured operation and delivery state. Display text can be sent
# only after these fields establish a completed accepted/rejected outcome.
# 类用途: 表示一次 `/control-status` 查询的结构化结果，避免从提示文案推断控制操作是否送达。
@dataclass(frozen=True)
class GatewayControlReceiptResult:
    control_state: str
    delivery_status: str = ""
    message: str = ""
    target_turn_id: str = ""
    control_kind: str = ""

    # LLM: The closed state set mirrors the Gateway operation receipt schema; transport WAIT is
    # represented by a None poll result rather than an invented state string.
    # 函数用途: 校验控制操作阶段和投递三态，拒绝损坏的 Gateway 返回。
    def __post_init__(self) -> None:
        control_state = str(self.control_state or "").strip().lower()
        delivery_status = str(self.delivery_status or "").strip().lower()
        if control_state not in _CONTROL_RECEIPT_STATES:
            raise ValueError(f"invalid gateway control receipt state: {control_state}")
        if delivery_status not in {"", "accepted", "rejected", "unknown"}:
            raise ValueError(
                f"invalid gateway control delivery status: {delivery_status}"
            )
        object.__setattr__(self, "control_state", control_state)
        object.__setattr__(self, "delivery_status", delivery_status)
        object.__setattr__(
            self,
            "target_turn_id",
            str(self.target_turn_id or "").strip(),
        )
        object.__setattr__(
            self,
            "control_kind",
            str(self.control_kind or "").strip().lower(),
        )


# LLM: Claim configuration is one transport concern shared by ingress and reply workers. Empty
# owner means generate a process-unique owner; TTL is normalized once at composition time.
# 类用途: 集中配置 adapter worker 的跨进程租约身份和有效期，避免构造函数散落多个租约参数。
@dataclass(frozen=True)
class GatewayClaimLeaseConfig:
    owner: str = ""
    ttl_seconds: float = _DEFAULT_CLAIM_TTL_SECONDS

    # LLM: A caller-supplied owner is opaque but non-whitespace; TTL never falls below one second.
    # 函数用途: 规范化租约配置，供两个 worker 生成一致的 claim 行为。
    def __post_init__(self) -> None:
        object.__setattr__(self, "owner", str(self.owner or "").strip())
        object.__setattr__(
            self,
            "ttl_seconds",
            max(1.0, float(self.ttl_seconds)),
        )


# LLM: PendingGatewayReply 只保存回送身份及当前外发意图；正文只保存 SHA256，恢复前核同一消息序号和 epoch。
# 类用途: 表示一个已经提交 Gateway、等待送回原通道的回复。
@dataclass(frozen=True)
class PendingGatewayReply:
    request_id: str
    channel: str
    user_id: str
    message_id: str
    conversation_id: str = ""
    channel_chat_type: str = ""
    channel_chat_id: str = ""
    progress_handle: str = ""
    progress_cursor: int = 0
    progress_draft: dict[str, object] = field(default_factory=dict)
    created_at: float = 0.0
    delivery_attempts: int = 0
    next_delivery_at: float = 0.0
    watch_kind: str = "request_result"
    operation_id: str = ""
    receipt_id: str = ""
    control_kind: str = ""
    claim_owner: str = ""
    claim_epoch: int = 0
    claim_expires_at: float = 0.0
    dispatch: dict[str, object] = field(default_factory=dict)
    reply_policy: str = field(default='', kw_only=True)
    provider_thread_id: str = field(default='', kw_only=True)
    root_id: str = field(default='', kw_only=True)
    parent_id: str = field(default='', kw_only=True)
    target_turn_id: str = field(default='', kw_only=True)
    # Gateway 受理回执里冻结的路径展示事实（S12，只认 "full"）；旧记录缺省为空，按 basename 回送。
    host_path_display: str = field(default='', kw_only=True)

    # LLM: watch_kind 是结构化监听阶段；dispatch 身份损坏必须拒绝，不能丢掉外发意图后重新发送。
    # 函数用途: 在持久化或轮询前校验监听阶段、原路由和外发身份。
    def __post_init__(self) -> None:
        normalized = str(self.watch_kind or "").strip().lower()
        if normalized not in _PENDING_WATCH_KINDS:
            raise ValueError(f"invalid pending gateway reply watch_kind: {normalized}")
        claim_owner = str(self.claim_owner or "").strip()
        claim_epoch = max(0, int(self.claim_epoch or 0))
        claim_expires_at = max(0.0, float(self.claim_expires_at or 0.0))
        if claim_owner and claim_epoch <= 0:
            raise ValueError("pending gateway reply claim owner requires a positive epoch")
        if not claim_owner:
            claim_expires_at = 0.0
        operation_id = str(self.operation_id or "").strip()
        receipt_id = str(self.receipt_id or "").strip()
        control_kind = str(self.control_kind or "").strip().lower()
        channel_chat_type = str(self.channel_chat_type or "").strip().lower()
        channel_chat_id = str(self.channel_chat_id or "").strip()
        if normalized == "control_receipt":
            if not operation_id or not receipt_id or not control_kind:
                raise ValueError(
                    "control receipt watcher requires operation_id, receipt_id, and kind"
                )
            if operation_id != receipt_id:
                raise ValueError("control receipt operation_id conflicts with receipt_id")
        object.__setattr__(self, "watch_kind", normalized)
        object.__setattr__(self, "operation_id", operation_id)
        object.__setattr__(self, "receipt_id", receipt_id)
        object.__setattr__(self, "control_kind", control_kind)
        object.__setattr__(self, "channel_chat_type", channel_chat_type)
        object.__setattr__(self, "channel_chat_id", channel_chat_id)
        object.__setattr__(self, "claim_owner", claim_owner)
        object.__setattr__(self, "claim_epoch", claim_epoch)
        object.__setattr__(self, "claim_expires_at", claim_expires_at)
        object.__setattr__(self, "dispatch", _validated_dispatch(self.dispatch, claim_epoch))

    # LLM: schema 8 沿原记录保存单条流式进度 ID/有界草稿；旧 schema 7 无草稿时保持原逐条投递，不迁移路径或另建回执。
    # 函数用途: 把当前路由、租约和外发标记一起序列化。
    def to_dict(self) -> dict[str, object]:
        return {"schema_version": _SCHEMA_VERSION, **asdict(self)}

    # LLM: 旧记录无 dispatch 时按尚未外发读取；损坏的新标记必须拒绝，不能丢标记后重发。
    # 函数用途: 从原 pending JSON 恢复同一投递状态。
    @classmethod
    def from_dict(cls, data: dict[str, object]) -> PendingGatewayReply:
        request_id = str(data.get("request_id") or "").strip()
        channel = str(data.get("channel") or "").strip()
        user_id = str(data.get("user_id") or "").strip()
        watch_kind = str(data.get("watch_kind") or "request_result").strip().lower()
        operation_id = str(data.get("operation_id") or "").strip()
        if not (channel and user_id) or (
            watch_kind != "control_receipt" and not request_id
        ) or (watch_kind == "control_receipt" and not operation_id):
            raise ValueError("pending gateway reply is missing request/channel/user identity")
        return cls(
            request_id=request_id,
            channel=channel,
            user_id=user_id,
            message_id=str(data.get("message_id") or ""),
            conversation_id=str(data.get("conversation_id") or ""),
            channel_chat_type=str(data.get("channel_chat_type") or ""),
            channel_chat_id=str(data.get("channel_chat_id") or ""),
            progress_handle=str(data.get("progress_handle") or ""),
            watch_kind=watch_kind,
            operation_id=operation_id,
            receipt_id=str(data.get("receipt_id") or "").strip(),
            control_kind=str(data.get("control_kind") or "").strip().lower(),
            progress_cursor=max(0, int(data.get("progress_cursor") or 0)),
            progress_draft=dict(data.get("progress_draft") or {}),
            created_at=float(data.get("created_at") or 0.0),
            delivery_attempts=max(0, int(data.get("delivery_attempts") or 0)),
            next_delivery_at=max(0.0, float(data.get("next_delivery_at") or 0.0)),
            claim_owner=str(data.get("claim_owner") or "").strip(),
            claim_epoch=max(0, int(data.get("claim_epoch") or 0)),
            claim_expires_at=max(0.0, float(data.get("claim_expires_at") or 0.0)),
            dispatch=data.get("dispatch", {}),
            reply_policy=str(data.get('reply_policy') or ''),
            provider_thread_id=str(data.get('provider_thread_id') or ''),
            root_id=str(data.get('root_id') or ''),
            parent_id=str(data.get('parent_id') or ''),
            target_turn_id=str(data.get('target_turn_id') or ''),
            host_path_display=str(data.get('host_path_display') or ''),
        )

    # LLM: Control operations are keyed by their independent operation receipt, never by the target
    # turn request id. Ordinary input/result watchers retain request_id as their stable key.
    # 函数用途: 返回 pending 文件、claim 和终态回执共用的唯一稳定身份。
    @property
    def stable_id(self) -> str:
        return self.operation_id if self.watch_kind == "control_receipt" else self.request_id

    @property
    def interrupted_card_id(self) -> str:
        if self.progress_draft.get("render_kind") != "card" or self.progress_draft.get("interrupted_card_recalled") is True:
            return ""
        card_id = self.progress_draft.get("display_message_id") or self.progress_draft.get("message_id")
        if not card_id:
            card_id = next((entry.get("provider_message_id") for entry in self.dispatch.get("component_receipts", ())
                            if isinstance(entry, dict) and entry.get("component_id") == "progress:0"
                            and entry.get("phase") == "send_confirmed"), "")
        return str(card_id) if card_id and card_id != self.message_id else ""


@dataclass(frozen=True)
class _UnreadablePending:
    reason: str


def _pending_from_bytes(raw: bytes, stem: str) -> PendingGatewayReply | _UnreadablePending:
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError) as exc:
        return _UnreadablePending("invalid_json:" + type(exc).__name__)
    if not isinstance(data, dict):
        return _UnreadablePending("expected_object")
    try:
        record = PendingGatewayReply.from_dict(data)
    except (ValueError, TypeError, KeyError, OverflowError, RecursionError) as exc:
        return _UnreadablePending("invalid_pending_record:" + type(exc).__name__)
    if stem != _record_key(record.stable_id):
        return _UnreadablePending("canonical_key_mismatch")
    return record


# LLM: Input/control receipt polling and placeholder cleanup form one post-submit reconciliation
# capability; bundling them keeps worker construction small without creating a second execution path.
# 类用途: 组合输入回执、控制回执和占位清理回调，未配置的能力保持显式 None。
@dataclass(frozen=True)
class GatewayReplyReceiptCallbacks:
    poll_input: Callable[[PendingGatewayReply], str] | None = None
    poll_control: Callable[
        [PendingGatewayReply], GatewayControlReceiptResult | None
    ] | None = None
    clear_placeholder: Callable[[PendingGatewayReply], None] | None = None
    cleanup_interrupted: Callable[[PendingGatewayReply], tuple[bool, bool]] | None = None


# LLM: 外发返回的时刻只有诊断要看，跟着下一笔（已发、退避、不再重发）一起落库；这之前库里的原件还没有这一项，
#   别的字段，包括领取人、代次、正文摘要，一个都不能差。
# 函数用途: 库里的记录是不是手里拿着的这一条。
def _same_record(stored: PendingGatewayReply | None, held: PendingGatewayReply) -> bool:
    if stored == held or stored is None or "completed_at" not in held.dispatch:
        return stored == held
    return stored == replace(held, dispatch={key: value for key, value in held.dispatch.items() if key != "completed_at"})


# LLM: This mixin contains only per-record lease transitions. The concrete store supplies paths,
# locks, and receipt lookups; no network or provider callback belongs in these methods.
# 类用途: 把 claim/commit/release/退避集中成独立的跨进程 fencing 能力，缩短主存储类但不新增状态源。
class _GatewayReplyClaimStoreMixin:
    # LLM: claim 在原文件锁内递增 epoch；dispatch-started 即使已过期也要旧进程明确死亡才可接管。
    #   then 只在本机的账上再添一步（比如“正要外发”），和领取写在同一笔里。
    # 函数用途: 核验旧外发执行者后领取回送租约，不在锁内执行渠道 IO。
    def claim(
        self,
        observed: PendingGatewayReply,
        *,
        owner: str,
        now: float,
        ttl: float,
        then: Callable[[PendingGatewayReply], PendingGatewayReply] | None = None,
    ) -> PendingGatewayReply | None:
        normalized_owner = str(owner or "").strip()
        if not normalized_owner:
            raise ValueError("pending gateway reply claim owner is required")
        expires_at = float(now) + max(1.0, float(ttl))
        stable_id = observed.stable_id
        cleanup = observed.watch_kind == _INTERRUPTED_CLEANUP
        if self.root is None:
            with self._lock:
                if not cleanup and self.was_sent(stable_id):
                    return None
                current = self._volatile_pending.get(stable_id)
                if current != observed:
                    return None
                if _claim_held(current, now):
                    return None
                if not cleanup and _dispatch_claim_blocked(current):
                    return None
                claimed = replace(
                    current,
                    claim_owner=normalized_owner,
                    claim_epoch=current.claim_epoch + 1,
                    claim_expires_at=expires_at,
                )
                claimed = claimed if then is None else then(claimed)
                self._volatile_pending[stable_id] = claimed
                return claimed
        kept_target = self._kept_target(create=True)
        if kept_target is not None:
            from ..user_space import kept_files

            db_root, scope, pending_fam, _sent_fam, _active = kept_target
            path = self._pending_path(stable_id)
            # 领取时可一起写下外发意图。调用渠道前必须先把它落盘。
            durable = cleanup or then is not None
            with locked_json_path(path), kept_files.transaction(db_root, scope=scope, durable=durable) as conn:
                if not cleanup and self.was_sent(stable_id):
                    return None
                current = self._read_pending(path, include_sent=cleanup)
                if current != observed or current is None:
                    return None
                if _claim_held(current, now):
                    return None
                if not cleanup and _dispatch_claim_blocked(current):
                    return None
                if cleanup and not self.was_sent(stable_id):
                    self._write_interrupted_receipt(current, cleanup_pending=True)
                claimed = replace(
                    current,
                    claim_owner=normalized_owner,
                    claim_epoch=current.claim_epoch + 1,
                    claim_expires_at=expires_at,
                )
                claimed = claimed if then is None else then(claimed)
                self._write_kept_pending_in_tx(conn, pending_fam.name, path, claimed, durable=durable)
                return claimed
        self._ensure_dirs()
        path = self._pending_path(stable_id)
        with locked_json_path(path):
            if not cleanup and self.was_sent(stable_id):
                return None
            current = self._read_pending(path, include_sent=cleanup)
            if current != observed or current is None:
                return None
            if _claim_held(current, now):
                return None
            if not cleanup and _dispatch_claim_blocked(current):
                return None
            if cleanup and not self.was_sent(stable_id):
                self._write_interrupted_receipt(current, cleanup_pending=True)
            if cleanup:
                _sync_parent_directory(path)
                _sync_parent_directory(self._sent_path(stable_id))
            claimed = replace(
                current,
                claim_owner=normalized_owner,
                claim_epoch=current.claim_epoch + 1,
                claim_expires_at=expires_at,
            )
            claimed = claimed if then is None else then(claimed)
            self._write_pending(path, claimed)
            return claimed

    # LLM: Poll/provider results are valid only for the exact durable owner/epoch snapshot that
    # produced them. A takeover makes stale commits harmless.
    # 函数用途: 以同 epoch 提交 watcher/游标/退避结果，并按需释放租约。
    def commit_claim(
        self,
        expected: PendingGatewayReply,
        replacement: PendingGatewayReply,
        *,
        owner: str,
        epoch: int,
        release: bool = True,
    ) -> PendingGatewayReply | None:
        _ensure_same_pending_route(
            expected,
            replacement,
            allow_control_target_bind=True,
        )
        if expected.claim_owner != owner or expected.claim_epoch != int(epoch):
            return None
        committed = replace(
            replacement,
            claim_owner="" if release else owner,
            claim_epoch=int(epoch),
            claim_expires_at=0.0 if release else expected.claim_expires_at,
        )
        stable_id = expected.stable_id
        cleanup = expected.watch_kind == _INTERRUPTED_CLEANUP
        if self.root is None:
            with self._lock:
                if not cleanup and self.was_sent(stable_id):
                    return None
                current = self._volatile_pending.get(stable_id)
                if not _same_record(current, expected):
                    return None
                self._volatile_pending[stable_id] = committed
                return committed
        kept_target = self._kept_target(create=True)
        if kept_target is not None:
            from ..user_space import kept_files

            db_root, scope, pending_fam, _sent_fam, _active = kept_target
            path = self._pending_path(stable_id)
            durable = cleanup or committed.dispatch.get("state") == "dispatch-started"
            with locked_json_path(path), kept_files.transaction(db_root, scope=scope, durable=durable) as conn:
                if not cleanup and self.was_sent(stable_id):
                    return None
                current = self._read_pending(path, include_sent=cleanup)
                if not _same_record(current, expected):
                    return None
                self._write_kept_pending_in_tx(conn, pending_fam.name, path, committed, durable=durable)
                return committed
        self._ensure_dirs()
        path = self._pending_path(stable_id)
        with locked_json_path(path):
            if not cleanup and self.was_sent(stable_id):
                return None
            current = self._read_pending(path, include_sent=cleanup)
            if not _same_record(current, expected):
                return None
            self._write_pending(path, committed, durable=cleanup)
            return committed

    # LLM: WAIT releases only the current epoch, never a newer claimant.
    # 函数用途: 无状态变化时释放当前回送租约。
    def release_claim(
        self,
        record: PendingGatewayReply,
        *,
        owner: str,
        epoch: int,
    ) -> PendingGatewayReply | None:
        return self.commit_claim(
            record,
            record,
            owner=owner,
            epoch=epoch,
            release=True,
        )

    # LLM: Delivery backoff is fenced by the same owner/epoch as the failed provider call.
    # 函数用途: 当前租约的发送失败后写入有界退避并释放租约。
    def defer_claimed(
        self,
        record: PendingGatewayReply,
        *,
        owner: str,
        epoch: int,
    ) -> PendingGatewayReply | None:
        attempts = record.delivery_attempts + 1
        delay = min(300.0, max(1.0, 2.0 ** min(attempts - 1, 8)))
        return self.commit_claim(
            record,
            replace(
                record,
                delivery_attempts=attempts,
                next_delivery_at=time.time() + delay,
            ),
            owner=owner,
            epoch=epoch,
            release=True,
        )


# LLM: Store 用原子 JSON + 短期 sent receipt 做重启恢复；不能把 pending 当成重新执行任务的队列。
# 类用途: 保存待回送记录和已发送回执，进程重启后可继续同一个 Gateway 请求。
class GatewayReplyDeliveryStore(_GatewayReplyClaimStoreMixin):
    """原子 pending 记录和短期 sent 回执。"""

    # 诊断与旧回执回收共用单文件读取上限。
    _receipt_read_limit_bytes = 1024 * 1024

    # LLM: Only successful durable writes enter the time-ordered retirement map.
    # 函数用途: 保存同一存储共享的维护游标与成功落盘时刻。
    def __init__(self, root: Path | None) -> None:
        self.root = Path(root).expanduser() if root is not None else None
        self._volatile_pending: dict[str, PendingGatewayReply] = {}
        self._volatile_sent: set[str] = set()
        self._volatile_receipts: dict[str, dict[str, object]] = {}
        self._volatile_durable_at: dict[str, float] = {}
        # 外发已返回失败、结果却没写成（磁盘满）的记录：盘上仍是“正在外发”，只有发送的这个进程知道它已经结束。
        #   放在存储上：回复由一个投递线程反复处理，提醒和告警每次投递都新建 worker，两边都要在下一次记得。
        self.unwritten_failures: dict[str, PendingGatewayReply] = {}
        self._pending_index_identity: tuple = ()
        self._pending_storage_due_at = monotonic() + random.uniform(60.0, 75.0)
        self._pending_storage_tick_seen = False
        self._pending_migration_scan = None
        self._sent_cursor = ""
        self._sent_maintenance_due_at = 0.0
        self._sent_scan = None
        self._sent_maintenance_lock = threading.Lock()
        self._sent_scan_names: list[str] = []
        self._sent_window: list[str] | None = None
        self._sent_window_complete = False
        self._lock = threading.RLock()

    # LLM: 登记回复可能和收下消息并在同一笔里：这时别的线程还看不见它，叫早了等于白跑一趟，真正写完时反倒没人叫。
    # 函数用途: 等眼下这笔账写完再做；没有开着的事务就马上做。
    def after_commit(self, action: Callable[[], object]) -> None:
        from ..user_space import kept_files

        ref = None if self.root is None else kept_files.resolve_kept_dir_ref(self.root / "pending")
        if ref is None:
            action()
        else:
            kept_files.after_commit(ref.root, action, scope=ref.family.scope)

    @property
    def durable(self) -> bool:
        return self.root is not None

    # LLM: First writer owns the immutable channel route for one stable Gateway id. Replays may
    # observe that record, but a different owner/message route must fail before overwriting it.
    # 函数用途: 首次保存待回送记录；同路由重放返回原记录，身份冲突则拒绝。
    def put_if_absent(
        self,
        record: PendingGatewayReply,
    ) -> tuple[PendingGatewayReply | None, bool]:
        stable_id = record.stable_id
        if self.root is None:
            with self._lock:
                if self.was_sent(stable_id):
                    return None, False
                current = self._volatile_pending.get(stable_id)
                if current is not None and current.watch_kind == _INTERRUPTED_CLEANUP:
                    return None, False
                if current is not None:
                    _ensure_same_pending_route(
                        current,
                        record,
                        allow_initial_watch_replay=True,
                        allow_unbound_control_replay=True,
                    )
                    return current, False
                self._volatile_pending[stable_id] = record
                return record, True
        kept_target = self._kept_target(create=True)
        if kept_target is not None:
            from ..user_space import kept_files

            db_root, scope, pending_fam, _sent_fam, _active = kept_target
            path = self._pending_path(stable_id)
            with locked_json_path(path), kept_files.transaction(db_root, scope=scope, durable=False) as conn:
                if self.was_sent(stable_id):
                    return None, False
                has_row = kept_files.exists(path)
                current = self._read_pending(path) if has_row else None
                if has_row and current is None:
                    raise RuntimeError("pending gateway reply record is unreadable")
                if current is not None and current.watch_kind == _INTERRUPTED_CLEANUP:
                    return None, False
                if current is not None:
                    _ensure_same_pending_route(
                        current,
                        record,
                        allow_initial_watch_replay=True,
                        allow_unbound_control_replay=True,
                    )
                    return current, False
                self._write_kept_pending_in_tx(conn, pending_fam.name, path, record, durable=False)
                return record, True
        self._ensure_dirs()
        path = self._pending_path(stable_id)
        with locked_json_path(path):
            if self.was_sent(stable_id):
                return None, False
            current = self._read_pending(path) if path.exists() else None
            if path.exists() and current is None:
                raise RuntimeError("pending gateway reply record is unreadable")
            if current is not None and current.watch_kind == _INTERRUPTED_CLEANUP:
                return None, False
            if current is not None:
                _ensure_same_pending_route(
                    current,
                    record,
                    allow_initial_watch_replay=True,
                    allow_unbound_control_replay=True,
                )
                return current, False
            self._write_pending(path, record)
            return record, True

    # LLM: Mutable delivery state advances only from the exact record a worker observed. The
    # request id and trusted channel route remain immutable across every transition.
    # 函数用途: 以比较并交换更新 watcher、游标或退避状态，避免旧 worker 覆盖新状态。
    def compare_and_swap(
        self,
        expected: PendingGatewayReply,
        replacement: PendingGatewayReply,
    ) -> bool:
        _ensure_same_pending_route(expected, replacement)
        stable_id = expected.stable_id
        if stable_id != replacement.stable_id:
            raise ValueError("pending gateway reply CAS stable id conflict")
        if self.root is None:
            with self._lock:
                if self.was_sent(stable_id):
                    return False
                current = self._volatile_pending.get(stable_id)
                if current is None:
                    return False
                if current != expected:
                    return False
                _ensure_same_pending_route(current, replacement)
                self._volatile_pending[stable_id] = replacement
                return True
        kept_target = self._kept_target(create=True)
        if kept_target is not None:
            from ..user_space import kept_files

            db_root, scope, pending_fam, _sent_fam, _active = kept_target
            path = self._pending_path(stable_id)
            with locked_json_path(path), kept_files.transaction(db_root, scope=scope, durable=False) as conn:
                if self.was_sent(stable_id):
                    return False
                has_row = kept_files.exists(path)
                current = self._read_pending(path) if has_row else None
                if has_row and current is None:
                    raise RuntimeError("pending gateway reply record is unreadable")
                if current is None or current != expected:
                    return False
                _ensure_same_pending_route(current, replacement)
                self._write_kept_pending_in_tx(conn, pending_fam.name, path, replacement, durable=False)
                return True
        self._ensure_dirs()
        path = self._pending_path(stable_id)
        with locked_json_path(path):
            if self.was_sent(stable_id):
                return False
            current = self._read_pending(path) if path.exists() else None
            if path.exists() and current is None:
                raise RuntimeError("pending gateway reply record is unreadable")
            if current is None:
                return False
            if current != expected:
                return False
            _ensure_same_pending_route(current, replacement)
            self._write_pending(path, replacement)
            return True

    def pending(
        self, *, limit: int = 128, after: tuple[float, str] | None = None,
    ) -> list[PendingGatewayReply]:
        """只读列出有界待回送页，翻页键为 (created_at, stable_id)。"""
        return self.pending_page(limit=limit, after=after)[0]

    def pending_page(
        self, *, limit: int = 128, after: tuple[float, str] | None = None,
    ) -> tuple[list[PendingGatewayReply], tuple[float, str] | None]:
        """游标来自索引页，已发送或损坏行被跳过时仍可继续翻页。"""
        return self._pending_page(limit=limit, after=after)

    def due(
        self, now: float, *, after: tuple[float, float, str] | None = None,
    ) -> list[PendingGatewayReply]:
        return self.due_page(now, after=after)[0]

    def due_page(self, now: float, *, after: tuple[float, float, str] | None = None):
        return self._pending_page(limit=128, after=after, now=now)

    # 函数用途: 从续点往后取一页还没到点的记录（认领着的、退避着的）。
    def waiting_page(self, after: tuple[float, float, str]):
        return self._pending_page(limit=128, after=after, now=float("inf"))

    def due_cleanup(self, now: float, *, after: tuple[float, float, str] | None = None):
        return self._pending_page(limit=1, now=now, after=after, cleanup=True)

    def is_current_claim(self, expected: PendingGatewayReply) -> bool:
        stable_id = expected.stable_id
        if self.root is None:
            with self._lock:
                return not self.was_sent(stable_id) and self._volatile_pending.get(stable_id) == expected
        path = self._pending_path(stable_id)
        with locked_json_path(path):
            return self._read_pending(path) == expected

    def _pending_page(self, *, limit, after=None, now=None, cleanup=False):
        if not 1 <= limit <= 128:
            raise ValueError("reply pending limit must be between 1 and 128")
        sort_key = _reply_pending_key if now is None else _reply_due_key
        cursor = after or ((float('-inf'), '') if now is None else (float('-inf'), float('-inf'), ''))
        ordering = 'created_at, stable_id' if now is None else 'due_at, created_at, stable_id'
        if self.root is None:
            with self._lock:
                records = (record for record in self._volatile_pending.values()
                    if sort_key(record) > cursor
                    and (record.watch_kind == _INTERRUPTED_CLEANUP) == cleanup
                    and (now is None or (record.watch_kind != 'host_delivery' and _reply_due_at(record) <= now)))
                page = sorted(records, key=sort_key)[:limit]
                return page, sort_key(page[-1]) if len(page) == limit else None
        kept_target = self._kept_target(create=False, read_family="pending")
        if kept_target is not None:
            from ..user_space import kept_files

            db_root, scope, pending_fam, sent_fam, active = kept_target
            if not active:
                return [], None
            placeholders = ', '.join('?' for _ in cursor)
            watch_filter = "p.watch_kind = 'interrupted_cleanup'" if cleanup else "p.watch_kind != 'interrupted_cleanup'"
            order_cols = 'p.created_at, p.stable_id' if now is None else 'p.due_at, p.created_at, p.stable_id'
            terms = [f"({order_cols}) > ({placeholders})", watch_filter]
            args = list(cursor)
            if now is not None:
                terms += ["p.watch_kind != 'host_delivery'", "p.due_at <= ?"]
                args.append(now)
            with kept_files._borrow_read_connection(db_root, scope) as conn:
                if conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='ch_delivery_pending' LIMIT 1"
                ).fetchone() is None or conn.execute(
                    "SELECT 1 FROM ch_delivery_meta m JOIN kept_families f ON f.family=? "
                    "WHERE m.key='indexed_pending_v2' AND m.value=CAST(f.changes AS TEXT)",
                    (pending_fam.name,),
                ).fetchone() is None:
                    raise ProjectionReadUnavailableError("pending projection is not current",
                                                         reason="projection_incomplete", retryable=True)
                rows = conn.execute(
                    f"SELECT p.key, k.body, s.key IS NOT NULL, {order_cols} "
                    "FROM ch_delivery_pending p "
                    "LEFT JOIN kept_files k ON k.family = ? AND k.key = p.key || '.json' "
                    "LEFT JOIN kept_files s ON s.family = ? AND s.key = p.key || '.json' "
                    "WHERE " + " AND ".join(terms) + f" ORDER BY {order_cols} LIMIT ?",
                    (pending_fam.name, sent_fam.name, *args, limit),
                ).fetchall()
            sent_in_db = kept_files.is_writable_process() or kept_files.is_family_marked(db_root, sent_fam)
            page: list[PendingGatewayReply] = []
            for row in rows:
                stem = str(row[0])
                if not re.fullmatch(r'[a-f0-9]{64}', stem) or row[1] is None:
                    continue
                record = self._decode_pending_bytes(bytes(row[1]), stem, self.root / 'pending' / f'{stem}.json')
                if record is None:
                    continue
                saved_receipt = bool(row[2]) if sent_in_db else self._sent_path(record.stable_id).exists()
                already_sent = saved_receipt or record.stable_id in self._volatile_sent
                if not cleanup and already_sent:
                    continue
                if (record.watch_kind == _INTERRUPTED_CLEANUP) == cleanup and (
                    now is None or _reply_due_at(record) <= now
                ):
                    page.append(record)
            return page, tuple(rows[-1][3:]) if len(rows) == limit else None
        index = self.root / 'pending.sqlite3'
        if not index.exists():
            return [], None
        placeholders = ', '.join('?' for _ in cursor)
        watch_filter = "watch_kind = 'interrupted_cleanup'" if cleanup else "watch_kind != 'interrupted_cleanup'"
        terms = [f"({ordering}) > ({placeholders})", watch_filter]
        args = list(cursor)
        if now is not None:
            terms += ["watch_kind != 'host_delivery'", "due_at <= ?"]
            args.append(now)
        with private_projection_connection(index, read_only=True) as db:
            rows = db.execute(
                f"SELECT key, {ordering} FROM pending WHERE " + " AND ".join(terms)
                + f" ORDER BY {ordering} LIMIT ?", (*args, limit)).fetchall()
        records = (self._read_pending(self.root / 'pending' / (row[0] + '.json'), include_sent=cleanup)
                   for row in rows if re.fullmatch(r'[a-f0-9]{64}', row[0]))
        page = [record for record in records if record is not None
                and (record.watch_kind == _INTERRUPTED_CLEANUP) == cleanup
                and (now is None or _reply_due_at(record) <= now)]
        return page, tuple(rows[-1][1:]) if len(rows) == limit else None

    def _decode_pending_bytes(self, raw: bytes, stem: str, path: Path) -> PendingGatewayReply | None:
        record = _pending_from_bytes(raw, stem)
        if isinstance(record, _UnreadablePending):
            _LOGGER.error("pending channel reply record unreadable record_ref=%s reason=%s",
                hashlib.sha256(str(path).encode()).hexdigest()[:12], record.reason)
            return None
        return record

    def _read_pending(self, path: Path, *, include_sent: bool = False) -> PendingGatewayReply | None:
        from ..user_space import kept_files

        try:
            if kept_files.active_ref(path) is not None:
                raw = kept_files.read(path)
            else:
                raw = path.read_bytes()
            record = self._decode_pending_bytes(raw, path.stem, path)
            return None if record is not None and not include_sent and self.was_sent(record.stable_id) else record
        except FileNotFoundError:  # absent: this pending key has no stored row
            return None
        except (OSError, sqlite3.Error) as exc:  # keep: unreadable storage is logged; the original stays untouched
            errno_part = f" errno={exc.errno}" if isinstance(exc, OSError) and exc.errno is not None else ""
            _LOGGER.error("pending channel reply record unreadable record_ref=%s error_type=%s%s",
                hashlib.sha256(str(path).encode()).hexdigest()[:12], type(exc).__name__, errno_part)
            return None

    @staticmethod
    def _write_kept_pending_in_tx(
        conn: sqlite3.Connection,
        pending_family_name: str,
        path: Path,
        record: PendingGatewayReply,
        *,
        durable: bool = False,
    ) -> None:
        from ..user_space import kept_files

        encoded = json.dumps(record.to_dict(), ensure_ascii=False, sort_keys=True).encode("utf-8")
        kept_files.write(path, encoded, durable=durable)
        _settle_kept_delivery_pending_in_tx(conn, pending_family_name, path.stem, record)

    @staticmethod
    def _remove_kept_pending_in_tx(
        conn: sqlite3.Connection,
        pending_family_name: str,
        path: Path,
        *,
        missing_ok: bool = True,
        durable: bool = True,
    ) -> None:
        from ..user_space import kept_files

        removed = kept_files.remove(path, missing_ok=missing_ok, durable=durable)
        _settle_kept_delivery_pending_in_tx(conn, pending_family_name, path.stem, None, update_sync_token=removed)

    def _begin_pending(self, key: str) -> None:
        assert self.root is not None
        with private_projection_connection(self.root / 'pending.sqlite3') as db:
            db.execute("INSERT OR IGNORE INTO intents VALUES (?)", (key,))

    def _write_pending(self, path: Path, record: PendingGatewayReply, *, durable: bool = False) -> None:
        kept_target = self._kept_target(create=True)
        if kept_target is not None:
            from ..user_space import kept_files

            db_root, scope, pending_fam, _sent_fam, _active = kept_target
            with kept_files.transaction(db_root, scope=scope, durable=durable) as conn:
                self._write_kept_pending_in_tx(conn, pending_fam.name, path, record, durable=durable)
            return
        self._begin_pending(path.stem)
        _atomic_write_json(path, record.to_dict())
        if durable:
            _sync_parent_directory(path)
        try:
            self._settle_pending(path.stem, record)
        # keep: 记录已经写成，只差索引这一行（磁盘满）。再往外抛，调用方会当成没写：盘上的“正在外发”就没有人收，也不会再发。
        # 开头登记的待核对一项还在，下一拍 maintain_pending 照记录补上这一行。
        except (OSError, sqlite3.Error) as exc:
            _LOGGER.warning("reply pending index row left to the next pass error_type=%s", type(exc).__name__)

    def _settle_pending(self, key: str, record: PendingGatewayReply | None) -> None:
        assert self.root is not None
        with private_projection_connection(self.root / 'pending.sqlite3') as db:
            if record is None:
                db.execute("DELETE FROM pending WHERE key = ?", (key,))
            else:
                db.execute("INSERT OR REPLACE INTO pending VALUES (?, ?, ?, ?, ?, ?)",
                    (key, record.stable_id, record.created_at, _reply_due_at(record),
                     record.watch_kind, record.request_id))
            db.execute("DELETE FROM intents WHERE key = ?", (key,))

    def maintain_pending(self) -> None:
        """修复有限写前责任，并按原目录游标发现升级前的回送。"""
        if self.root is None:
            return
        if self._kept_in_database():
            with self._lock:
                now = monotonic()
                if now >= self._pending_storage_due_at:
                    self._pending_storage_due_at = now + random.uniform(60.0, 75.0)
                    self._pending_storage_tick_seen = True
            return
        self._ensure_dirs()
        index = self.root / 'pending.sqlite3'
        directory = self.root / 'pending'
        # 非必要快照不排队，也不在超时后转借写连接。未读到的 intent/游标保留，下一拍照常重读。
        deadline = _io_clock() + _SENT_RECEIPT_MAINTENANCE_SLICE_MS / 1000.0
        try:
            with private_projection_connection(index, read_only=True, blocking=False, deadline=deadline) as db:
                db.execute('BEGIN')
                intents = [row[0] for row in db.execute("SELECT key FROM intents ORDER BY key LIMIT 128")]
                legacy, cookie = db.execute("SELECT legacy, cookie FROM migration").fetchone()
        except ProjectionReadUnavailableError as exc:
            # 读预算用完、别处正关掉本库最后一条连接并回 WAL，都只是这次没读到；外抛会让本拍到期的回复全部晚一拍。
            if not exc.retryable:
                raise
            return
        except BlockingIOError as exc:
            # 连接包装器入口也检查同一绝对截止，此处尚未进入结构化的只读错误分类。
            if exc.errno is not None or _io_clock() < deadline:
                raise
            return
        names, next_cookie, complete = self._pending_migration_page(directory, cookie) if legacy else ((), '', False)
        for key in dict.fromkeys((*intents, *(Path(name).stem for name in names if name.endswith('.json')))):
            if not re.fullmatch(r'[a-f0-9]{64}', key):
                continue
            path = directory / (key + '.json')
            with locked_json_path(path):
                item = self._read_pending(path, include_sent=True)
                if item is not None and item.watch_kind != _INTERRUPTED_CLEANUP and self.was_sent(item.stable_id):
                    # sent 墓碑由原保留策略管理，只退役对应旧 pending。
                    path.unlink(missing_ok=True)
                    item = None
                self._settle_pending(key, item)
        if legacy:
            with private_projection_connection(index) as db:
                db.execute("UPDATE migration SET legacy = ?, cookie = ? WHERE legacy = 1 AND cookie = ?",
                           (not complete, next_cookie, cookie))
        with self._lock:
            now = monotonic()
            if now < self._pending_storage_due_at:
                return
            self._pending_storage_due_at = now + random.uniform(60.0, 75.0)
            # 首次维护拍已到；即使本拍未能推进宿主首盘，后续拍也继续，不再重等一个周期。
            self._pending_storage_tick_seen = True
        _maintain_delivery_projection(index)

    def _pending_migration_page(self, directory: Path, cookie: str):
        if sys.platform != 'win32':
            return directory_page(directory, cookie)
        # Windows 的 os.scandir 提供状态化句柄，生命周期结束时关闭。
        with self._lock:
            if self._pending_migration_scan is None:
                self._pending_migration_scan = os.scandir(directory)
            try:
                names = tuple(entry.name for entry in islice(self._pending_migration_scan, 128))
            except BaseException:
                self.close()
                raise
            complete = len(names) < 128
            if complete:
                self.close()
            return names, '', complete

    def close(self) -> None:
        with self._lock:
            if self._pending_migration_scan is not None:
                self._pending_migration_scan.close()
                self._pending_migration_scan = None

    def _kept_target(self, *, create: bool = True, read_family=None):
        return _resolve_kept_delivery_target(self.root, create=create, read_family=read_family)

    # LLM: 只问"这本账归不归库管"，不建目录、不搬旧账、不读库。那些是收发进门时做的；维护是可做可不做的事，
    #   它读不到库也不能让已经备好的回复晚一拍。
    # 函数用途: 待回送这本账是不是在库里。
    def _kept_in_database(self) -> bool:
        from ..user_space import kept_files

        ref = kept_files.resolve_kept_dir_ref(self.root / "pending")
        return ref is not None and (kept_files.is_writable_process() or kept_files.is_family_marked(ref.root, ref.family))

    def was_sent(self, stable_id: str) -> bool:
        if stable_id in self._volatile_sent:
            return True
        if self.root is None:
            return False
        from ..user_space import kept_files

        path = self._sent_path(stable_id)
        return kept_files.exists(path) if _family_in_db(path) else path.exists()

    def _has_host_delivery_evidence(self, stable_id: str) -> bool | str:
        """存量记录可能已开始外发；拒绝本次地址不等于证明原操作未开始。只查当前物理域，不建锁。

        读不了的记录名答 'evidence_unreadable'（真值）：未知照旧当证据，既不覆盖也不报未发送。
        """
        with self._lock:
            if stable_id in self._volatile_sent or stable_id in self._volatile_pending:
                return True
        if self.root is not None:
            from ..user_space import kept_files

            for path in (self._pending_path(stable_id), self._sent_path(stable_id)):
                try:
                    if _family_in_db(path):
                        if kept_files.exists(path):
                            return True
                    else:
                        path.lstat()
                        return True
                except FileNotFoundError:  # absent: only this particular family has no persisted record
                    continue
                except (OSError, sqlite3.Error):
                    return 'evidence_unreadable'
        return False

    # LLM: Failed receipt writes retain their volatile proof without an expiry timestamp.
    # 函数用途: 记录已发送回执，只有成功落盘的内存标记允许日后退役。
    def mark_sent(self, record: PendingGatewayReply) -> None:
        self._mark_unfenced_terminal(record, "sent")

    def _mark_unfenced_terminal(self, record: PendingGatewayReply, disposition: str, reason: str = "") -> None:
        stable_id = record.stable_id
        terminal = {"request_id": record.request_id, "operation_id": record.operation_id, "disposition": disposition}
        if reason:
            terminal["reason"] = reason
        with self._lock:
            self._volatile_sent.add(stable_id)
            self._volatile_receipts[stable_id] = terminal
            if self.root is None:
                self._volatile_pending.pop(stable_id, None)
                return
            self._volatile_durable_at.pop(stable_id, None)
        kept_target = self._kept_target(create=True)
        if kept_target is not None:
            from ..user_space import kept_files

            db_root, scope, pending_fam, _sent_fam, _active = kept_target
            pending_path = self._pending_path(stable_id)
            sent_payload = {
                "schema_version": _SCHEMA_VERSION,
                **_correlation_fields(record),
                "sent_at": time.time(),
                **terminal,
            }
            encoded_sent = json.dumps(sent_payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
            with _delivery_terminal_path(pending_path), kept_files.transaction(db_root, scope=scope, durable=True) as conn:
                kept_files.write(self._sent_path(stable_id), encoded_sent, durable=True)
                self._remove_kept_pending_in_tx(conn, pending_fam.name, pending_path, missing_ok=True, durable=True)
            with self._lock:
                self._volatile_durable_at.pop(stable_id, None)
                self._volatile_durable_at[stable_id] = time.time()
            return
        self._ensure_dirs()
        pending_path = self._pending_path(stable_id)
        with terminal_json_path(pending_path) as cleanup:
            self._begin_pending(pending_path.stem)
            _atomic_write_json(
                self._sent_path(stable_id),
                {
                    "schema_version": _SCHEMA_VERSION,
                    **_correlation_fields(record),
                    "sent_at": time.time(),
                    **terminal,
                },
            )
            with self._lock:
                self._volatile_durable_at.pop(stable_id, None)
                self._volatile_durable_at[stable_id] = time.time()
            pending_path.unlink(missing_ok=True)
            self._settle_pending(pending_path.stem, None)
            cleanup()

    def needs_interrupted_discard(self, scope: PendingGatewayReply) -> bool:
        stable_id = scope.request_id
        if not stable_id or (scope.channel == "feishu" and not scope.conversation_id):
            return False
        if self.was_sent(stable_id):
            return False
        if self.root is None:
            with self._lock:
                current = self._volatile_pending.get(stable_id)
        else:
            path = self._pending_path(stable_id)
            kept_target = self._kept_target(create=False, read_family="pending")
            if kept_target is not None:
                from ..user_space import kept_files

                _db_root, _scope, _p_fam, _s_fam, active = kept_target
                if not active:
                    return True
                current = self._read_pending(path, include_sent=True)
                if current is None and kept_files.exists(path):
                    return False
            else:
                current = self._read_pending(path, include_sent=True)
                if current is None and path.exists():
                    return False
        return current is None or _matches_interrupted_scope(current, scope)

    def discard_interrupted(self, scope: PendingGatewayReply) -> bool:
        """在原稳定 ID 锁内撤销旧认领，并保全该回合的外发证据。"""
        stable_id = scope.request_id
        if not stable_id or (scope.channel == "feishu" and not scope.conversation_id):
            return False
        target = PendingGatewayReply(stable_id, scope.channel, scope.user_id, "",
                                    conversation_id=scope.conversation_id,
                                    channel_chat_type=scope.channel_chat_type, channel_chat_id=scope.channel_chat_id)
        if self.root is None:
            with self._lock:
                if self.was_sent(stable_id):
                    return False
                current = self._volatile_pending.get(stable_id)
                if current is not None and not _matches_interrupted_scope(current, scope):
                    return False
                record = current or target
                needs_cleanup = bool(record.progress_handle or record.interrupted_card_id)
                if needs_cleanup:
                    self._volatile_pending[stable_id] = _interrupted_cleanup(record)
                else:
                    self._volatile_pending.pop(stable_id, None)
                self._write_interrupted_receipt(record, cleanup_pending=needs_cleanup)
                return True
        kept_target = self._kept_target(create=True)
        if kept_target is not None:
            from ..user_space import kept_files

            db_root, scope_kind, pending_fam, _sent_fam, _active = kept_target
            path = self._pending_path(stable_id)
            with _delivery_terminal_path(path), kept_files.transaction(db_root, scope=scope_kind, durable=True) as conn:
                if self.was_sent(stable_id):
                    receipt = self.terminal_receipt(stable_id)
                    return _matches_stop_receipt(receipt, scope)
                has_row = kept_files.exists(path)
                current = self._read_pending(path) if has_row else None
                if current is None and has_row:
                    raise RuntimeError("pending gateway reply record is unreadable")
                if current is not None and not _matches_interrupted_scope(current, scope):
                    return False
                record = current or target
                needs_cleanup = bool(record.progress_handle or record.interrupted_card_id)
                if needs_cleanup and record.watch_kind != _INTERRUPTED_CLEANUP:
                    self._write_kept_pending_in_tx(conn, pending_fam.name, path, _interrupted_cleanup(record), durable=True)
                self._write_interrupted_receipt(record, cleanup_pending=needs_cleanup)
                if not needs_cleanup and current is not None:
                    self._remove_kept_pending_in_tx(conn, pending_fam.name, path, missing_ok=True, durable=True)
                return True
        self._ensure_dirs()
        path = self._pending_path(stable_id)
        with terminal_json_path(path) as cleanup:
            if self.was_sent(stable_id):
                receipt = self.terminal_receipt(stable_id)
                if not _matches_stop_receipt(receipt, scope):
                    return False
                _sync_parent_directory(path)
                _sync_parent_directory(self._sent_path(stable_id))
                return True
            current = self._read_pending(path)
            if current is None and path.exists():
                raise RuntimeError("pending gateway reply record is unreadable")
            if current is not None and not _matches_interrupted_scope(current, scope):
                return False
            record = current or target
            needs_cleanup = bool(record.progress_handle or record.interrupted_card_id)
            if needs_cleanup and record.watch_kind != _INTERRUPTED_CLEANUP:
                self._write_pending(path, _interrupted_cleanup(record), durable=True)
            if needs_cleanup:
                _sync_parent_directory(path)
            self._write_interrupted_receipt(record, cleanup_pending=needs_cleanup)
            if not needs_cleanup:
                if current is not None:
                    self._begin_pending(path.stem)
                    path.unlink()
                    _sync_parent_directory(path)
                    self._settle_pending(path.stem, None)
                cleanup()
            return True

    def _write_interrupted_receipt(self, record: PendingGatewayReply, *, cleanup_pending: bool) -> None:
        receipt = _terminal_claim_receipt(record, "discarded", "conversation_user_stop")
        receipt.update(
            effect_outcome="unknown" if record.dispatch else "not_started",
            cleanup_status="pending" if cleanup_pending else "not_required",
        )
        if self.root is None:
            self._volatile_sent.add(record.stable_id)
            self._volatile_receipts[record.stable_id] = receipt
        else:
            from ..user_space import kept_files

            path = self._sent_path(record.stable_id)
            if kept_files.active_ref(path) is not None:
                kept_files.write(
                    path,
                    json.dumps(receipt, ensure_ascii=False, sort_keys=True).encode("utf-8"),
                    durable=True,
                )
            else:
                _atomic_write_json(path, receipt)
                _sync_parent_directory(path.parent)
                _sync_parent_directory(path)

    def attach_interrupted_placeholder(self, record: PendingGatewayReply) -> bool:
        """接回在旧回合取消之后才取得的精确占位句柄。"""
        if not record.progress_handle or record.watch_kind not in {"request_result", "input_receipt"}:
            return False
        stable_id = record.stable_id
        if self.root is None:
            with self._lock:
                receipt = self.terminal_receipt(stable_id)
                if not _matches_absent_stop_receipt(receipt, record) or stable_id in self._volatile_pending:
                    return False
                self._volatile_pending[stable_id] = _interrupted_cleanup(record)
                receipt["cleanup_status"] = "pending"
                return True
        kept_target = self._kept_target(create=True)
        if kept_target is not None:
            from ..user_space import kept_files

            db_root, scope_kind, pending_fam, _sent_fam, _active = kept_target
            path = self._pending_path(stable_id)
            receipt_path = self._sent_path(stable_id)
            with locked_json_path(path), kept_files.transaction(db_root, scope=scope_kind, durable=True) as conn:
                receipt = self.terminal_receipt(stable_id)
                if not _matches_absent_stop_receipt(receipt, record) or kept_files.exists(path):
                    return False
                self._write_kept_pending_in_tx(conn, pending_fam.name, path, _interrupted_cleanup(record), durable=True)
                receipt["cleanup_status"] = "pending"
                kept_files.write(
                    receipt_path,
                    json.dumps(receipt, ensure_ascii=False, sort_keys=True).encode("utf-8"),
                    durable=True,
                )
                return True
        self._ensure_dirs()
        path = self._pending_path(stable_id)
        with locked_json_path(path):
            receipt = self.terminal_receipt(stable_id)
            if not _matches_absent_stop_receipt(receipt, record) or path.exists():
                return False
            self._write_pending(path, _interrupted_cleanup(record), durable=True)
            receipt["cleanup_status"] = "pending"
            receipt_path = self._sent_path(stable_id)
            _atomic_write_json(receipt_path, receipt)
            _sync_parent_directory(receipt_path)
            return True

    def attach_interrupted_card(self, record: PendingGatewayReply, components: tuple[dict, ...]) -> bool:
        """只接收原 claim 已开始的 progress:0 回传的供应商卡片 ID。"""
        acknowledged = _confirmed_progress_card(record, components)
        if acknowledged is None:
            return False
        stable_id = record.stable_id
        if self.root is None:
            with self._lock:
                receipt = self._volatile_receipts.get(stable_id)
                current = self._volatile_pending.get(stable_id)
                resumed = _late_interrupted_card(record, acknowledged, receipt, current)
                if resumed is None:
                    return False
                self._volatile_pending[stable_id] = resumed
                receipt.update(cleanup_status="pending", interrupted_card_id=resumed.interrupted_card_id)
                return True
        kept_target = self._kept_target(create=True)
        if kept_target is not None:
            from ..user_space import kept_files

            db_root, scope_kind, pending_fam, _sent_fam, _active = kept_target
            path = self._pending_path(stable_id)
            receipt_path = self._sent_path(stable_id)
            with locked_json_path(path), kept_files.transaction(db_root, scope=scope_kind, durable=True) as conn:
                receipt = self.terminal_receipt(stable_id)
                has_row = kept_files.exists(path)
                current = self._read_pending(path, include_sent=True) if has_row else None
                if current is None and has_row:
                    raise OSError("GATEWAY_REPLY_STOP_CLEANUP_UNREADABLE")
                resumed = _late_interrupted_card(record, acknowledged, receipt, current)
                if resumed is None:
                    return False
                self._write_kept_pending_in_tx(conn, pending_fam.name, path, resumed, durable=True)
                receipt.update(cleanup_status="pending", interrupted_card_id=resumed.interrupted_card_id)
                kept_files.write(
                    receipt_path,
                    json.dumps(receipt, ensure_ascii=False, sort_keys=True).encode("utf-8"),
                    durable=True,
                )
                return True
        self._ensure_dirs()
        path = self._pending_path(stable_id)
        with locked_json_path(path):
            receipt = self.terminal_receipt(stable_id)
            current = self._read_pending(path, include_sent=True)
            if current is None and path.exists():
                raise OSError("GATEWAY_REPLY_STOP_CLEANUP_UNREADABLE")
            resumed = _late_interrupted_card(record, acknowledged, receipt, current)
            if resumed is None:
                return False
            self._write_pending(path, resumed, durable=True)
            receipt.update(cleanup_status="pending", interrupted_card_id=resumed.interrupted_card_id)
            receipt_path = self._sent_path(stable_id)
            _atomic_write_json(receipt_path, receipt)
            _sync_parent_directory(receipt_path)
            return True

    def finish_interrupted_cleanup(self, record: PendingGatewayReply, *, reaction_done: bool, card_done: bool) -> bool:
        """提交已领取清理的最终结果，原停止回执与供应商投递证据保持原样。"""
        status = "completed" if reaction_done and card_done else "unconfirmed"
        stable_id = record.stable_id
        if self.root is None:
            with self._lock:
                if self._volatile_pending.get(stable_id) != record:
                    return False
                receipt = self._volatile_receipts[stable_id]
                receipt.update(cleanup_status=status, cleanup_claim_epoch=record.claim_epoch,
                               reaction_cleared=reaction_done, progress_card_recalled=card_done)
                self._volatile_pending.pop(stable_id)
                return True
        kept_target = self._kept_target(create=True)
        if kept_target is not None:
            from ..user_space import kept_files

            db_root, scope_kind, pending_fam, _sent_fam, _active = kept_target
            path = self._pending_path(stable_id)
            receipt_path = self._sent_path(stable_id)
            with _delivery_terminal_path(path), kept_files.transaction(db_root, scope=scope_kind, durable=True) as conn:
                if self._read_pending(path, include_sent=True) != record:
                    return False
                receipt = self.terminal_receipt(stable_id)
                if receipt is None:
                    raise OSError("GATEWAY_REPLY_STOP_RECEIPT_MISSING")
                receipt.update(
                    cleanup_status=status,
                    cleanup_claim_epoch=record.claim_epoch,
                    reaction_cleared=reaction_done,
                    progress_card_recalled=card_done,
                )
                kept_files.write(
                    receipt_path,
                    json.dumps(receipt, ensure_ascii=False, sort_keys=True).encode("utf-8"),
                    durable=True,
                )
                self._remove_kept_pending_in_tx(conn, pending_fam.name, path, missing_ok=False, durable=True)
                return True
        path = self._pending_path(stable_id)
        with terminal_json_path(path) as cleanup:
            if self._read_pending(path, include_sent=True) != record:
                return False
            receipt = self.terminal_receipt(stable_id)
            if receipt is None:
                raise OSError("GATEWAY_REPLY_STOP_RECEIPT_MISSING")
            receipt.update(cleanup_status=status, cleanup_claim_epoch=record.claim_epoch,
                           reaction_cleared=reaction_done, progress_card_recalled=card_done)
            self._begin_pending(path.stem)
            receipt_path = self._sent_path(stable_id)
            _atomic_write_json(receipt_path, receipt)
            _sync_parent_directory(receipt_path)
            path.unlink()
            _sync_parent_directory(path)
            self._settle_pending(path.stem, None)
            cleanup()
            return True

    # LLM: 原 sent 回执保留逻辑消息序号和实际 claim epoch；旧 owner/epoch 不能覆盖新的 unknown/sent。
    # 函数用途: 以同一文件 CAS 提交外发终态及其消息身份，成功后删除 pending。
    def mark_terminal_claimed(
        self,
        record: PendingGatewayReply,
        *,
        owner: str,
        epoch: int,
        disposition: str,
        reason: str = "",
    ) -> bool:
        if record.claim_owner != owner or record.claim_epoch != int(epoch):
            return False
        receipt = _terminal_claim_receipt(record, disposition, reason)
        stable_id = record.stable_id
        if self.root is None:
            with self._lock:
                if self.was_sent(stable_id):
                    return False
                current = self._volatile_pending.get(stable_id)
                if not _same_record(current, record):
                    return False
                self._volatile_sent.add(stable_id)
                self._volatile_receipts[stable_id] = dict(receipt)
                self._volatile_pending.pop(stable_id, None)
                return True
        kept_target = self._kept_target(create=True)
        if kept_target is not None:
            from ..user_space import kept_files

            db_root, scope_kind, pending_fam, _sent_fam, _active = kept_target
            pending_path = self._pending_path(stable_id)
            sent_path = self._sent_path(stable_id)
            encoded_sent = json.dumps(receipt, ensure_ascii=False, sort_keys=True).encode("utf-8")
            with _delivery_terminal_path(pending_path), kept_files.transaction(
                db_root, scope=scope_kind, durable=True
            ) as conn:
                if self.was_sent(stable_id):
                    return False
                current = self._read_pending(pending_path) if kept_files.exists(pending_path) else None
                if not _same_record(current, record):
                    return False
                kept_files.write(sent_path, encoded_sent, durable=True)
                self._remove_kept_pending_in_tx(conn, pending_fam.name, pending_path, missing_ok=True, durable=True)
            with self._lock:
                self._volatile_durable_at.pop(stable_id, None)
                self._volatile_durable_at[stable_id] = time.time()
                self._volatile_sent.add(stable_id)
            return True
        self._ensure_dirs()
        pending_path = self._pending_path(stable_id)
        with terminal_json_path(pending_path) as cleanup:
            if self.was_sent(stable_id):
                return False
            current = self._read_pending(pending_path) if pending_path.exists() else None
            if not _same_record(current, record):
                return False
            self._begin_pending(pending_path.stem)
            _atomic_write_json(self._sent_path(stable_id), receipt)
            with self._lock:
                self._volatile_durable_at.pop(stable_id, None)
                self._volatile_durable_at[stable_id] = time.time()
            pending_path.unlink(missing_ok=True)
            self._settle_pending(pending_path.stem, None)
            cleanup()
            with self._lock:
                self._volatile_sent.add(stable_id)
            return True

    # LLM: Receipt inspection is a diagnostic projection for typed terminal state, not a second
    # execution source.
    # 函数用途: 读取指定 request 的 sent/discarded/unknown/quarantined 回执。
    def terminal_receipt(self, stable_id: str) -> dict[str, object] | None:
        if self.root is None:
            with self._lock:
                receipt = self._volatile_receipts.get(stable_id)
                return dict(receipt) if receipt is not None else None
        path = self._sent_path(stable_id)
        if _family_in_db(path):
            from ..user_space import kept_files

            try:
                payload = json.loads(kept_files.read(path).decode("utf-8"))
            except (OSError, sqlite3.Error, json.JSONDecodeError, UnicodeDecodeError):  # absent: missing or unreadable receipt returns None
                return None
            return payload if isinstance(payload, dict) else None
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            return None
        return payload if isinstance(payload, dict) else None

    # LLM: 加急没有提供方幂等键。持回执锁写下 unknown，连目录一起落盘后才返回 None，只有这一方可以调用一次；
    #   已有记录就返回原记录。旧版本按名取字段，看不到 urgent，也不会因此改变消息的已发状态。
    # 函数用途: 在已发回执里占下一种加急方式。
    def begin_urgent(self, stable_id: str, outcome: UrgentOutcome) -> dict | None:
        return self._record_urgent(stable_id, outcome, claim=True)

    # 函数用途: 把飞书对这种加急的答复写回同一条已发回执。
    def finish_urgent(self, stable_id: str, outcome: UrgentOutcome) -> None:
        self._record_urgent(stable_id, outcome, claim=False)

    def _record_urgent(self, stable_id: str, outcome: UrgentOutcome, *, claim: bool) -> dict | None:
        path = self._sent_path(stable_id)
        pending_path = self._pending_path(stable_id)
        kept_target = self._kept_target(create=True)
        if kept_target is not None:
            from ..user_space import kept_files

            db_root, scope_kind, _p_fam, _s_fam, _active = kept_target
            with _delivery_terminal_path(pending_path), kept_files.transaction(db_root, scope=scope_kind, durable=True):
                receipt = json.loads(kept_files.read(path).decode("utf-8"))
                facts = receipt.get("urgent", {})
                taken = facts.get(outcome.kind) if claim else None
                if taken is None:
                    receipt["urgent"] = {**facts, outcome.kind: asdict(outcome)}
                    kept_files.write(
                        path,
                        json.dumps(receipt, ensure_ascii=False, sort_keys=True).encode("utf-8"),
                        durable=True,
                    )
                return taken
        with terminal_json_path(pending_path) as cleanup:
            receipt = json.loads(path.read_text(encoding="utf-8"))
            facts = receipt.get("urgent", {})
            taken = facts.get(outcome.kind) if claim else None
            if taken is None:
                receipt["urgent"] = {**facts, outcome.kind: asdict(outcome)}
                _atomic_write_json(path, receipt)
                _sync_parent_directory(path)
            if taken is not None or not claim:
                cleanup()
            return taken

    # LLM: All workers share this store's cursor/deadline; disk-failed markers never enter retirement.
    # 函数用途: 每拍有限清理七天前的持久回执及其内存去重标记。
    def maintain_sent_receipts(self, *, now: float | None = None, force: bool = False) -> dict:
        if self.root is None:
            return {"ran": False, "reason": "not_durable"}
        now = time.time() if now is None else now
        with self._sent_maintenance_lock:
            if not force and now < self._sent_maintenance_due_at:
                return {"ran": False}
            deadline = monotonic() + _SENT_RECEIPT_MAINTENANCE_SLICE_MS / 1000.0
            cutoff = now - _SENT_RECEIPT_RETENTION_SECONDS
            report = {"ran": True, "complete": False, "scanned": 0, "deleted": 0,
                      "freed_bytes": 0, "volatile_retired": 0, "kept": {},
                      "oldest_due_age_seconds": 0.0}
            with self._lock:
                while self._volatile_durable_at and report["volatile_retired"] < _SENT_RECEIPT_MAINTENANCE_SLICE_FILES and monotonic() < deadline:
                    stable_id = next(iter(self._volatile_durable_at))
                    if self._volatile_durable_at[stable_id] > cutoff:
                        break
                    self._volatile_durable_at.pop(stable_id)
                    self._volatile_sent.discard(stable_id)
                    self._volatile_receipts.pop(stable_id, None)
                    report["volatile_retired"] += 1
                volatile_due = bool(self._volatile_durable_at and next(iter(self._volatile_durable_at.values())) <= cutoff)
            window = _sent_receipt_window(self, deadline)
            if window is None:
                self._sent_maintenance_due_at = now
                return report
            decided = 0
            for name in window:
                if monotonic() >= deadline:
                    break
                report["scanned"] += 1
                diagnostics = {}
                reason, freed, age = _maintain_sent_receipt(self, name, cutoff, diagnostics=diagnostics)
                report["oldest_due_age_seconds"] = max(report["oldest_due_age_seconds"], age)
                if reason in {"deleted", "deleted_cleanup_failed"}:
                    report["deleted"] += 1
                    report["freed_bytes"] += freed
                else:
                    report["kept"][reason] = report["kept"].get(reason, 0) + 1
                # 本项保留不等于整片未访问：推进原窗口，下一轮完整 sweep 再核该项。
                if reason in {"lock_busy", "io_error", "identity_changed", "deleted_cleanup_failed"}:
                    report["deferred"] = report.get("deferred", 0) + 1
                    report.setdefault("deferred_records", []).append({
                        "record_ref": hashlib.sha256(name.encode()).hexdigest()[:16], "code": "SENT_RECEIPT_" + reason.upper(),
                        "effect_outcome": "preserved", "next_action": "retry_next_sweep_after_identity_and_lock_recheck",
                        **diagnostics})
                self._sent_cursor = name
                decided += 1
            complete = self._sent_window_complete and decided == len(window)
            self._sent_window = window[decided:] or None
            if complete:
                self._sent_cursor = ""
            report["complete"] = complete and not volatile_due
            self._sent_maintenance_due_at = now + _SENT_RECEIPT_MAINTENANCE_INTERVAL_SECONDS if report["complete"] else now
            return report

    def _ensure_dirs(self) -> None:
        assert self.root is not None
        if self._kept_target(create=True) is not None:
            return
        with self._lock:
            directory = self.root / "pending"
            legacy = directory.exists()
            directory.mkdir(parents=True, exist_ok=True)
            (self.root / "sent").mkdir(parents=True, exist_ok=True)
            index = self.root / 'pending.sqlite3'
            # 库会在运行中被留存换新。只看文件在不在，会把还没建表的新库当成已经装好。
            if _regular_identity(index) == self._pending_index_identity:
                return
            with private_projection_connection(index) as db:
                db.executescript("""
                    CREATE TABLE IF NOT EXISTS pending (
                        key TEXT PRIMARY KEY, stable_id TEXT NOT NULL, created_at REAL NOT NULL,
                        due_at REAL NOT NULL, watch_kind TEXT NOT NULL, request_id TEXT NOT NULL);
                    CREATE INDEX IF NOT EXISTS pending_order ON pending(created_at, stable_id);
                    CREATE INDEX IF NOT EXISTS pending_request ON pending(request_id, created_at, stable_id);
                    CREATE INDEX IF NOT EXISTS pending_due ON pending(due_at, created_at, stable_id)
                        WHERE watch_kind != 'host_delivery';
                    CREATE INDEX IF NOT EXISTS pending_cleanup_due ON pending(due_at, created_at, stable_id)
                        WHERE watch_kind = 'interrupted_cleanup';
                    CREATE INDEX IF NOT EXISTS pending_delivery_due ON pending(due_at, created_at, stable_id)
                        WHERE watch_kind != 'host_delivery' AND watch_kind != 'interrupted_cleanup';
                    CREATE TABLE IF NOT EXISTS intents (key TEXT PRIMARY KEY);
                    CREATE TABLE IF NOT EXISTS migration (legacy INTEGER NOT NULL, cookie TEXT NOT NULL);
                """)
                db.execute("INSERT INTO migration SELECT ?, '' WHERE NOT EXISTS (SELECT 1 FROM migration)", (legacy,))
            self._pending_index_identity = _regular_identity(index)

    def _pending_path(self, stable_id: str) -> Path:
        assert self.root is not None
        return self.root / "pending" / f"{_record_key(stable_id)}.json"

    def _sent_path(self, stable_id: str) -> Path:
        assert self.root is not None
        return self.root / "sent" / f"{_record_key(stable_id)}.json"


# LLM: 隔离收口与"无正文终态"是所有回送状态机共用的能力（input / control / 普通回复三条路都调）；
#   单独成一个 mixin，既让每类能力的尺寸可审计，也避免把 receipt 状态机和隔离语义堆进同一个类。
# 类用途: 提供"清理占位并写终态"、"按结构化类别收口隔离"和"包装可能抛隔离的步骤"三个共用方法。
class _GatewayQuarantineTerminalizeMixin:
    # LLM: A no-reply terminal state clears the transient provider placeholder first, then writes a
    # same-epoch unknown/discarded/quarantined receipt. Cleanup failure keeps the row retryable.
    # 函数用途: 清理占位并把无需发送正文的 watcher 收成持久终态。
    def _terminalize_without_reply(
        self,
        record: PendingGatewayReply,
        *,
        disposition: str,
        reason: str,
    ) -> bool:
        try:
            if self._discard_input_receipt is not None:
                self._discard_input_receipt(record)
        except Exception as exc:
            _LOGGER.warning(
                "gateway terminal placeholder cleanup failed request_id=%s error=%s",
                record.request_id,
                exc,
            )
            self.store.defer_claimed(
                record,
                owner=self._claim_owner,
                epoch=record.claim_epoch,
            )
            return False
        return self.store.mark_terminal_claimed(
            record,
            owner=self._claim_owner,
            epoch=record.claim_epoch,
            disposition=disposition,
            reason=reason,
        )

    # LLM: 沿同一 dispatch 栅栏发送鉴权提示，失败日志只类型；异常时返回原快照供既有隔离收口，不新增外发路径。
    # 函数用途: 把鉴权提示的发送与异常降级抽平，未获 claim 时返回 None 阻止旧回执提交。
    def _dispatch_auth_denial(self, record: PendingGatewayReply, denial_code: str) -> PendingGatewayReply | None:
        try:
            started, _sent = self._dispatch_message(record, _gateway_denial_text(denial_code), ("final", 0))
            return started
        except Exception as exc:
            errno_part = f" errno={exc.errno}" if isinstance(exc, OSError) and exc.errno is not None else ""
            _LOGGER.warning("gateway auth denial reply failed request_id=%s error_type=%s%s", record.request_id, type(exc).__name__, errno_part)
            return record

    # LLM: 隔离的统一收口：auth 类（构造时按状态码 + error_code 定的结构化类别，见 QUARANTINE_CATEGORY_*）
    #   先给用户一句可见原因，再写终态；其它隔离保持静默（清占位 + 写 quarantined），两种语义同时成立，
    #   互不覆盖。发不出去也不改变终态结果。判据只读 category 字段，不做原因字符串匹配。
    # 函数用途: 收口一条隔离记录，鉴权拒绝额外回用户一条失败原因。
    def _terminalize_quarantine(
        self,
        record: PendingGatewayReply,
        *,
        reason: str,
        denial_code: str = "",
        category: str = "",
    ) -> bool:
        if str(category or "").strip().lower() == QUARANTINE_CATEGORY_AUTH:
            record = self._dispatch_auth_denial(record, denial_code)
            if record is None:
                return False
        return self._terminalize_without_reply(
            record,
            disposition="quarantined",
            reason=reason,
        )


# 回执读取和持久状态跃迁分开，读取待定状态时无需认领。
class _GatewayReplyReceiptWorkerMixin(_GatewayQuarantineTerminalizeMixin):
    def _process_input_receipt(self, record: PendingGatewayReply, state: str) -> int:
        if state == "terminal_unknown":
            self._terminalize_without_reply(
                record,
                disposition="unknown",
                reason="active_turn_input_terminal_unknown",
            )
            return 0
        if state == "queued":
            switched = replace(record, watch_kind="request_result")
            try:
                if self.store.commit_claim(
                    record,
                    switched,
                    owner=self._claim_owner,
                    epoch=record.claim_epoch,
                    release=True,
                ) is not None:
                    self._wake.set()
            except Exception as exc:
                _LOGGER.error(
                    "gateway input receipt watcher CAS failed request_id=%s error=%s",
                    record.request_id,
                    exc,
                )
                self.store.release_claim(
                    record,
                    owner=self._claim_owner,
                    epoch=record.claim_epoch,
                )
            return 0
        if state == "consumed":
            self._terminalize_without_reply(
                record,
                disposition="discarded",
                reason="active_turn_input_consumed",
            )
            return 0
        _LOGGER.error(
            "gateway input receipt returned invalid state request_id=%s state=%s",
            record.request_id,
            state,
        )
        self._terminalize_without_reply(
            record,
            disposition="quarantined",
            reason=f"invalid_input_state:{state or 'missing'}",
        )
        return 0

    # LLM: 无正文终态、隔离收口与"可能抛隔离的步骤"包装统一放在 _GatewayQuarantineTerminalizeMixin
    #   （见下方该类）；本 mixin 只保留 input receipt 的对账状态机，避免单一 mixin 越过尺寸阈值。


class _PendingStopCleanup(partial):
    """只撤消已停止回合的本地待发项并释放领取，不调用渠道发送。"""


class _FinalInHand(partial):
    """要说的话已经在手（text），领到就发；领取和“正要外发”因此写成一笔。"""


# LLM: Control receipt reconciliation is separated from input receipt transitions only to keep
# each capability auditable; both remain methods of the single concrete delivery worker loop.
# 类用途: 集中处理控制操作轮询、目标绑定和明确终态投递，不创建线程或第二份状态源。
class _GatewayControlReceiptWorkerMixin(_GatewayQuarantineTerminalizeMixin):
    # LLM: Unknown control delivery is reconciled only through its independent operation receipt.
    # 停止终态即使未能证明送达也须回复真实结论，只有确证 accepted 才移除被停止回合的待投递消息。
    # 函数用途: 轮询 `/btw` 等控制操作的稳定回执，并在明确终态后更新原占位消息。
    def _process_control_receipt(
        self, record: PendingGatewayReply, result: GatewayControlReceiptResult, *,
        initial_controls: list[PendingGatewayReply] | None,
    ) -> int:
        bound = self._bind_control_target(record, result)
        if bound is None:
            return 0
        record = bound
        if record.control_kind == "stop":
            if (result.delivery_status == "accepted"
                    and result.control_state in {"completed", "stop_convergence_pending", "physical_exit_unconfirmed"}):
                self.discard_interrupted(record)
            if result.control_state in {"completed", "physical_exit_unconfirmed", "terminal_unknown"}:
                from ..conversation.control_commands import unconfirmed_stop_message

                return self._deliver_final(record, result.message or unconfirmed_stop_message())
        if result.control_state in {"prepared", "claimed", "executing", "stop_convergence_pending"}:
            released = self.store.release_claim(
                record,
                owner=self._claim_owner,
                epoch=record.claim_epoch,
            )
            if released is not None and released.claim_epoch == 1:
                self._queue_initial_control_repoll(released, initial_controls)
            return 0
        if result.control_state == "terminal_unknown" or result.delivery_status == "unknown":
            # 停止已在上方回送唯一结论。其它控制只有插话的投递事实还可能变化。
            if record.control_kind == "steer":
                self.store.release_claim(record, owner=self._claim_owner, epoch=record.claim_epoch)
            else:
                suffix = "terminal_unknown" if result.control_state == "terminal_unknown" else "delivery_unknown"
                self._terminalize_without_reply(record, disposition="unknown", reason=f"control_{record.control_kind}_{suffix}")
            return 0
        return self._deliver_control_receipt_result(record, result)

    # LLM: Only completed accepted/rejected receipts with server-authored text can cross the
    # provider boundary; failed provider IO keeps the same claimed record retryable.
    # 函数用途: 校验明确的控制终态并更新原通道占位，成功后写同 stable ID 的 sent 回执。
    def _deliver_control_receipt_result(
        self,
        record: PendingGatewayReply,
        result: GatewayControlReceiptResult,
    ) -> int:
        if result.delivery_status not in {"accepted", "rejected"}:
            self._terminalize_without_reply(
                record,
                disposition="quarantined",
                reason="invalid_control_delivery_status",
            )
            return 0
        if not result.message:
            self._terminalize_without_reply(
                record,
                disposition=result.delivery_status,
                reason="control_receipt_completed_without_message",
            )
            return 0
        return self._deliver_final(record, result.message)

    # LLM: The first non-empty target observed for a control operation is a same-epoch one-way bind.
    # Later GET responses may omit it but can never replace it with another turn.
    # 函数用途: 绑定控制操作首次确认的目标回合，并隔离 kind 或目标漂移。
    def _bind_control_target(
        self,
        record: PendingGatewayReply,
        result: GatewayControlReceiptResult,
    ) -> PendingGatewayReply | None:
        if result.control_kind and result.control_kind != record.control_kind:
            self._terminalize_without_reply(
                record,
                disposition="quarantined",
                reason="control_receipt_kind_conflict",
            )
            return None
        target_turn_id = result.target_turn_id
        if record.request_id:
            if target_turn_id and target_turn_id != record.request_id:
                self._terminalize_without_reply(
                    record,
                    disposition="quarantined",
                    reason="control_receipt_target_conflict",
                )
                return None
            return record
        if not target_turn_id:
            return record
        return self.store.commit_claim(
            record,
            replace(record, request_id=target_turn_id),
            owner=self._claim_owner,
            epoch=record.claim_epoch,
            release=False,
        )

# LLM: 共用原 worker/store，以消息序号持久意图后才调用渠道；恢复必须先核验进程与 provider 能力。
# 类用途: 封装最终/进度消息的外发栅栏和 unknown 收口，不引入另一套线程或账本。
class _GatewayReplyDispatchWorkerMixin:
    # LLM: progress 和 final 分别消费各自已配置的 callback，能力声明来自该 callback 的宿主注册事实。
    # 函数用途: 按结构化消息序号取当前渠道发送入口。
    def _dispatch_callback(self, sequence: str):
        return self._deliver_progress if sequence.startswith("progress:") else self._deliver_response

    # LLM: marker 的 owner 已在 claim 中确认死亡；无幂等/查询能力时绝不调用第二次渠道发送。
    # 函数用途: 对账旧外发意图，返回可继续的记录或已收口的终态计数。
    def _observe_dispatch(self, record: PendingGatewayReply) -> tuple[object, bool | None]:
        marker = record.dispatch
        adapter = _delivery_adapter(self._dispatch_callback(str(marker["message_sequence"])), record.channel)
        return adapter, self._query_dispatch(adapter, str(marker["message_key"]))

    def _reconcile_dispatch(
        self, record: PendingGatewayReply, observation: tuple[object, bool | None] | None = None,
    ) -> tuple[PendingGatewayReply | None, int]:
        marker = record.dispatch
        if not marker:
            return record, 0
        adapter, confirmed = observation if observation is not None else self._observe_dispatch(record)
        if confirmed is True:
            return self._acknowledge_dispatch(record)
        if confirmed is False:
            if marker.get("state") == "retryable" and marker.get("retry_reason") == "not_started":
                return record, 0
            updated = replace(record, dispatch={**marker, "state": "retryable", "retry_reason": "not_started"})
            return self.store.commit_claim(record, updated, owner=self._claim_owner, epoch=record.claim_epoch, release=False), 0
        if marker.get("retry_reason") == "not_started" or _provider_replay_allowed(adapter, marker):
            return record, 0
        if marker["message_sequence"].startswith("progress:") and record.progress_draft.get("mode") == "stream":
            return self.store.commit_claim(record, replace(record,
                progress_cursor=int(marker["next_cursor"]), dispatch={},
                progress_draft={**record.progress_draft, "disabled": True, "error_code": "CHANNEL_PROGRESS_UNKNOWN"}),
                owner=self._claim_owner, epoch=record.claim_epoch, release=False), 0
        self._terminalize_without_reply(record, disposition="unknown", reason="channel_dispatch_unverifiable")
        return None, 0

    # LLM: 查询是显式声明的只读能力；只接受 bool，缺接口、异常及模糊结果一律未知。
    # 函数用途: 用稳定 message key 查询外部消息是否已接受。
    def _query_dispatch(self, adapter: object, key: str) -> bool | None:
        if getattr(adapter, "provider_delivery_queryable", False) is not True:
            return None
        query = getattr(adapter, "query_delivery", None)
        if not callable(query):
            return None
        try:
            result = query(key)
            return result if type(result) is bool else None
        except Exception as exc:
            errno_part = f" errno={exc.errno}" if isinstance(exc, OSError) and exc.errno is not None else ""
            _LOGGER.warning("gateway dispatch query failed error_type=%s%s", type(exc).__name__, errno_part)
            return None

    # LLM: 已查询确认的 progress 只推进原游标；final 才写 sent 终态，两种身份不互相消费。
    # 函数用途: 不重发消息，把查询回执提交到原 pending/sent。
    def _acknowledge_dispatch(self, record: PendingGatewayReply) -> tuple[PendingGatewayReply | None, int]:
        if record.dispatch["message_sequence"] == "final":
            return None, int(self._record_sent(record))
        updated = replace(record, progress_cursor=int(record.dispatch["next_cursor"]), dispatch={})
        return self.store.commit_claim(record, updated, owner=self._claim_owner, epoch=record.claim_epoch, release=False), 0

    # LLM: 重放必须保持同一逻辑序号和正文摘要；新 epoch 只替换本地 owner，不改变 provider message key。
    #   draft 是这次要发的新草稿，和“正要外发”写在同一笔里。领取时已经写下的意图和现在算出来的一样，就不再写第二遍。
    # 函数用途: 同 epoch 持久写 dispatch-started；落盘失败或旧 claim 失权时不触发外发。
    def _start_dispatch(
        self, record: PendingGatewayReply, text: str, message: tuple[str, int], draft: dict[str, object] | None = None,
    ) -> PendingGatewayReply | None:
        drafted = record if draft is None else replace(record, progress_draft=draft)
        marker = _dispatch_marker(drafted, text, message)
        if record.dispatch and (
            record.dispatch["message_sequence"] != marker["message_sequence"]
            or record.dispatch["payload_sha256"] != marker["payload_sha256"]
            or record.dispatch["message_key"] != marker["message_key"]
        ):
            self._terminalize_without_reply(record, disposition="unknown", reason="channel_dispatch_payload_changed")
            return None
        started = replace(drafted, dispatch=marker)
        return record if started == record else self.store.commit_claim(
            record, started, owner=self._claim_owner,
            epoch=record.claim_epoch, release=False,
        )

    # LLM: callback 不持 store 锁；已知 ID 编辑有界恢复，未知卡片仅在提供方窗口内沿原键续收，BaseException 保留原冻结意图。
    #   进度条发完，结果和游标写成一笔（last 说明这一轮就到这里，连租约也一起放掉）；最终回复的返回时刻随“已发”一起写。
    # 函数用途: 先写外发意图，再调用原渠道 callback，返回实际使用的 claim 快照。
    def _dispatch_message(
        self, record: PendingGatewayReply, text: str, message: tuple[str, int], *,
        draft: dict[str, object] | None = None, last: bool = False,
    ) -> tuple[PendingGatewayReply | None, bool]:
        started = self._start_dispatch(record, text, message, draft)
        if started is None:
            return None, False
        from ..delivery.registry import ComponentDeliveryState, component_delivery_scope

        def persist_components(receipts):
            nonlocal started
            marker = {**started.dispatch, 'component_receipts': list(receipts)}
            first = [row['first_dispatch_at'] for row in receipts if row.get('first_dispatch_at') is not None]
            if first:
                marker['first_dispatch_at'] = min(first)
            committed = self.store.commit_claim(started, replace(started, dispatch=marker),
                owner=self._claim_owner, epoch=started.claim_epoch, release=False)
            if committed is None:
                if self.store.attach_interrupted_card(started, receipts):
                    self._wake_cleanup.set()
                raise RuntimeError('CHANNEL_SEND_FAILED')
            started = committed

        def require_current():
            if not self.store.is_current_claim(started):
                raise RuntimeError('CHANNEL_REPLY_CLAIM_REVOKED')

        components = ComponentDeliveryState(started.dispatch.get('component_receipts', ()), persist=persist_components,
            require_current=require_current,
            reply_policy=str(getattr(started, 'reply_policy', '') or ''))
        try:
            with component_delivery_scope(components):
                result = self._dispatch_callback(message[0])(started, text)
            from ..delivery.progress import ProgressDeliveryReceipt

            if isinstance(result, ProgressDeliveryReceipt):
                identity = result.message_id or str(started.progress_draft.get("message_id") or "")
                failures = 0 if result.ok else int(started.progress_draft.get("failures") or 0) + 1
                reconcile_pending = not identity and result.reconcile_pending and failures < 3
                recoverable = (bool(identity) or reconcile_pending) and result.failure_kind != "permanent" and failures < 3
                updated = replace(started, progress_cursor=message[1], dispatch={}, progress_draft={**started.progress_draft,
                    "message_id": identity, "disabled": not result.ok and not recoverable,
                    'display_message_id': identity, 'render_kind': started.progress_draft.get('render_kind', result.render_kind),
                    'component_receipts': list(components.snapshot()),
                    'reconcile_pending': reconcile_pending, 'frozen_next_cursor': message[1],
                    "failures": failures, "failure_kind": result.failure_kind,
                    "error_code": result.error_code, "sent_at": time.time(),
                    "retry_at": 0 if result.ok else time.time() + min(30, 2 ** failures)})
                try:
                    committed = self.store.commit_claim(started, updated, owner=self._claim_owner, epoch=started.claim_epoch, release=last)
                except OSError:
                    committed = self.store.commit_claim(started, updated, owner=self._claim_owner, epoch=started.claim_epoch, release=last)
                return committed, bool(result)
            return replace(started, dispatch={**started.dispatch, 'completed_at': time.time()}), bool(result)
        except Exception as exc:
            errno_part = f" errno={exc.errno}" if isinstance(exc, OSError) and exc.errno is not None else ""
            _LOGGER.warning("gateway reply dispatch failed request_id=%s error_type=%s%s", record.request_id, type(exc).__name__, errno_part)
            return started, False

    # LLM: bool False 不证明未发生；只有仍在去重窗口内的 provider 才能退避原键重发，其余收 unknown。结论写不下时记在内存里，
    #   下一拍由 _process_record 先补写：本进程活着，别的投递者和租约到期都不会接手这条记录。
    # 函数用途: 明确记录当前发送尝试已返回，决定安全退避或停止自动重发。
    def _dispatch_failed(self, record: PendingGatewayReply) -> None:
        self._unwritten_failures[record.stable_id] = record
        adapter = _delivery_adapter(self._deliver_response, record.channel)
        if not _provider_replay_allowed(adapter, record.dispatch):
            self._terminalize_without_reply(record, disposition="unknown", reason="channel_dispatch_result_unknown")
            self._unwritten_failures.pop(record.stable_id, None)
            return
        finished = replace(record, dispatch={**record.dispatch, "state": "retryable", "retry_reason": "provider_idempotent"})
        committed = self.store.commit_claim(record, finished, owner=self._claim_owner, epoch=record.claim_epoch, release=False)
        self._unwritten_failures.pop(record.stable_id, None)
        if committed is not None:
            self.store.defer_claimed(committed, owner=self._claim_owner, epoch=committed.claim_epoch)

    # LLM: 普通最终回复和控制回执共用同一外发栅栏，sent 回执必须提交实际调用渠道的快照。
    # 函数用途: 安全发送一次最终消息并写入同 epoch 终态。
    def _deliver_final(self, record: PendingGatewayReply, text: str) -> int:
        started, sent = self._dispatch_message(record, text, ("final", 0))
        if started is None:
            return 0
        if not sent:
            self._dispatch_failed(started)
            return 0
        return int(self._record_sent(started))

    # LLM: 已发送进度的游标写入偶发失败时，仅原 attempt 立即重试同 epoch 本地提交一次，不再调用 provider。
    #   last 说明这一轮到此为止，租约在同一笔里放掉。
    # 函数用途: 原子推进进度游标并清除当前外发意图；持续写失败仍保留可恢复标记。
    def _commit_progress(self, record: PendingGatewayReply, next_cursor: int, *, last: bool = False) -> PendingGatewayReply | None:
        if record.progress_cursor == next_cursor and not record.dispatch:
            return record  # 外发结果那一笔已经带上了
        updated = replace(record, progress_cursor=next_cursor, dispatch={})
        try:
            return self.store.commit_claim(record, updated, owner=self._claim_owner, epoch=record.claim_epoch, release=last)
        except OSError:
            return self.store.commit_claim(record, updated, owner=self._claim_owner, epoch=record.claim_epoch, release=last)


# LLM: Worker 永久轮询既有 request_id，模型耗时不设 60 秒终止窗；外发恢复沿 dispatch 合同而非盲目退避。
# 类用途: 在一个后台线程中恢复并送达待回送结果，成功后写回执防止重发。
class GatewayReplyDeliveryWorker(
    _GatewayReplyReceiptWorkerMixin,
    _GatewayControlReceiptWorkerMixin,
    _GatewayReplyDispatchWorkerMixin,
):
    """单一轮询给就绪会话分工；模型尚未答复的记录不占发送工位。"""

    # LLM: 仅初始化原投递 worker；短进度上限消费宿主配置，claim/dispatch 身份与最终结果原样保持，不在此发网络请求。
    # 函数用途: 配置可恢复投递循环和流式短窗口，启动仍由原生命周期入口负责。
    def __init__(
        self,
        store: GatewayReplyDeliveryStore,
        *,
        poll_response: Callable[[PendingGatewayReply], str | None],
        deliver_response: Callable[[PendingGatewayReply, str], bool],
        poll_progress: Callable[[PendingGatewayReply], tuple[list[str], int]] | None = None,
        deliver_progress: Callable[[PendingGatewayReply, str], bool] | None = None,
        receipt_callbacks: GatewayReplyReceiptCallbacks | None = None,
        poll_interval: float = 1.0,
        lease: GatewayClaimLeaseConfig | None = None,
        event_hub=None,
    ) -> None:
        receipt_callbacks = receipt_callbacks or GatewayReplyReceiptCallbacks()
        lease = lease or GatewayClaimLeaseConfig()
        self.store = store
        self._poll_response = poll_response
        self._deliver_response = deliver_response
        self._poll_progress = poll_progress
        self._deliver_progress = deliver_progress
        self._poll_input_receipt = receipt_callbacks.poll_input
        self._poll_control_receipt = receipt_callbacks.poll_control
        self._discard_input_receipt = receipt_callbacks.clear_placeholder
        self._cleanup_interrupted = receipt_callbacks.cleanup_interrupted
        self._poll_interval = max(0.01, float(poll_interval))
        self.stream_preview_max_chars = 100
        self._claim_owner = lease.owner or claimant_name("adapter-reply")
        self._claim_ttl = lease.ttl_seconds
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._wake_cleanup = threading.Event()
        self._event_hub = event_hub
        self._hub_subscriptions = {}
        self._state_lock = threading.Lock()
        self._run_lock = threading.Lock()
        self._send_signals = deque()
        self._lanes = ReplyLanes(self._state_lock, self._stop, self._send_error)
        self._thread: threading.Thread | None = None
        self._cleanup_thread: threading.Thread | None = None
        self._initial_controls: list[PendingGatewayReply] = []
        self._unwritten_failures = store.unwritten_failures
        self._recent_initial_controls: deque[str] = deque(maxlen=_INITIAL_CONTROL_BATCH_COUNT)
        # 投递循环和发送工位共同记录；沿用生命周期锁更新限频计数。
        self._due_after: tuple[float, float, str] | None = None
        self._cleanup_after: tuple[float, float, str] | None = None
        self._loop_error_last = ""
        self._loop_error_key = ""
        self._loop_error_log_at = 0.0
        self._loop_error_suppressed = 0

    # LLM: Enqueue is put-if-absent; the caller receives the authoritative existing record so a
    # duplicate inbound callback cannot replace another user's route or progress handle.
    # 函数用途: 登记一条持久 watcher 并唤醒后台线程，返回权威记录和是否首次创建。
    def enqueue(
        self,
        record: PendingGatewayReply,
    ) -> tuple[PendingGatewayReply | None, bool]:
        current, created = self.store.put_if_absent(record)
        self.store.after_commit(self._wake.set)
        return current, created

    def discard_interrupted(self, scope: PendingGatewayReply) -> None:
        if self.store.discard_interrupted(scope):
            self._wake_cleanup.set()

    def attach_interrupted_placeholder(self, record: PendingGatewayReply) -> bool:
        if not self.store.attach_interrupted_placeholder(record):
            return False
        self.store.after_commit(self._wake_cleanup.set)
        return True

    def start(self) -> None:
        with self._state_lock:
            if self._thread is not None and self._thread.is_alive():
                self._wake.set()
                return
            if self._cleanup_thread is not None and self._cleanup_thread.is_alive():
                return
            self._stop.clear()
            self._lanes.start_locked()
            self._thread = threading.Thread(target=self._run, name="gateway-reply-delivery", daemon=True)
            self._thread.start()
            if self._cleanup_interrupted is not None:
                self._cleanup_thread = threading.Thread(target=self._run_cleanup, name="gateway-reply-cleanup", daemon=True)
                self._cleanup_thread.start()

    def stop(self, timeout: float = 6.0) -> None:
        deadline = monotonic() + max(0.0, timeout)
        self._stop.set()
        self._wake.set()
        self._wake_cleanup.set()
        with self._state_lock:
            sending = self._lanes.stop_locked()
            thread = self._thread
            cleanup = self._cleanup_thread
        # 对方已经收到、这边还没记“已发”就退出的话，重启后要再核对一次才知道不用重发。对方一直不返回的不等。
        wait(sending, timeout=min(_SENDS_IN_FLIGHT_WAIT_SECONDS, max(0.0, deadline - monotonic())))
        for running in (thread, cleanup):
            if running is not None and running is not threading.current_thread():
                running.join(timeout=max(0.0, deadline - monotonic()))
        if thread is None or not thread.is_alive():
            self.store.close()

    def run_once(self) -> int:
        """Poll and deliver each currently ready record once. Useful for deterministic tests too."""
        now = time.time()
        with self._run_lock:
            self.store.maintain_pending()
            records, self._due_after = self.store.due_page(now, after=self._due_after)
            self._sync_hub_subscriptions(records)
        initial_controls = None
        if threading.current_thread() is self._thread and self._poll_interval > _INITIAL_CONTROL_REPOLL_SECONDS:
            initial_controls = self._initial_controls
        delivered = self._process_ready_records(records, now, initial_controls=initial_controls)
        if self._cleanup_thread is None:
            self._cleanup_once(now)
        try:
            from .host_delivery_settlement import advance_shared

            self.store.maintain_sent_receipts(now=now)
            advance_shared(_HostSettlementIO, self.store, now)
        except InterruptedError:
            raise
        except Exception as exc:
            self._log_loop_error(exc)
        return delivered

    def _run_cleanup(self) -> None:
        while not self._stop.is_set():
            self._wake_cleanup.clear()
            try:
                if self._cleanup_once(time.time()):
                    continue
            except Exception as exc:
                _LOGGER.warning("gateway reply cleanup pass failed error_type=%s", type(exc).__name__)
            self._wake_cleanup.wait(self._poll_interval)

    def _cleanup_once(self, now: float) -> bool:
        callback = self._cleanup_interrupted
        if callback is None or self._stop.is_set():
            return False
        records, self._cleanup_after = self.store.due_cleanup(now, after=self._cleanup_after)
        for record in records:
            claimed = self.store.claim(record, owner=self._claim_owner, now=now, ttl=self._claim_ttl)
            if claimed is None:
                continue
            try:
                receipt = self.store.terminal_receipt(claimed.stable_id) or {}
                if (receipt.get("cleanup_status") in {"completed", "unconfirmed"}
                        and receipt.get("cleanup_claim_epoch") == record.claim_epoch):
                    reaction_done = receipt.get("reaction_cleared") is True
                    card_done = receipt.get("progress_card_recalled") is True
                    self.store.finish_interrupted_cleanup(claimed, reaction_done=reaction_done, card_done=card_done)
                    return True
                reaction_done, card_done = callback(claimed)
            except Exception as exc:
                _LOGGER.warning("gateway reply cleanup failed request_ref=%s error_type=%s",
                                _record_key(claimed.stable_id)[:16], type(exc).__name__)
                reaction_done, card_done = False, False
            attempts = claimed.delivery_attempts + 1
            if reaction_done and card_done or attempts >= _INTERRUPTED_CLEANUP_MAX_ATTEMPT_COUNT:
                self.store.finish_interrupted_cleanup(claimed, reaction_done=reaction_done, card_done=card_done)
                if not (reaction_done and card_done):
                    _LOGGER.warning("gateway stop feedback cleanup unconfirmed request_ref=%s",
                                    _record_key(claimed.stable_id)[:16])
            else:
                draft = dict(claimed.progress_draft)
                if card_done:
                    draft["interrupted_card_recalled"] = True
                updated = replace(claimed, progress_handle="" if reaction_done else claimed.progress_handle,
                                  progress_draft=draft, delivery_attempts=attempts,
                                  next_delivery_at=time.time() + 2 ** (attempts - 1))
                self.store.commit_claim(claimed, updated, owner=self._claim_owner, epoch=claimed.claim_epoch)
            return True
        return False

    def _process_ready_records(
        self, records: Iterable[PendingGatewayReply], now: float, *,
        initial_controls: list[PendingGatewayReply] | None = None,
    ) -> int:
        delivered = 0
        for record in records:
            try:
                delivered += self._process_record(record, max(now, time.time()), initial_controls=initial_controls)
            except InterruptedError:
                raise
            except Exception as exc:
                # 未知外发意图留给原 claim/dispatch 恢复协议核验。
                self._log_record_error(record, exc, stage="processing", delivery_outcome="unknown")
        return delivered

    def _process_record(
        self, record: PendingGatewayReply, now: float, *, initial_controls: list[PendingGatewayReply] | None = None,
    ) -> int:
        if record.watch_kind == "host_delivery" or self._stop.is_set() or _reply_due_at(record) > now:
            return 0
        if self._lanes.contains(record):
            return 0
        if record.stable_id in self._unwritten_failures:
            return self._lanes.submit(record, partial(self._settle_unwritten, record))
        if record.dispatch and _dispatch_claim_blocked(record):
            return 0

        # 普通轮询先读。未确认结束的旧外发先核验并认领，再进入恢复协议。
        marker = record.dispatch
        dispatch_observation = None
        if marker.get("state") == "retryable":
            dispatch_observation = self._observe_dispatch(record)
        poll_before_claim = not marker or dispatch_observation is not None
        work = self._observe_work(record, initial_controls=initial_controls) if poll_before_claim else None
        if work is None and not record.claim_owner:
            if not marker:
                return 0
            if dispatch_observation is not None:
                adapter, confirmed = dispatch_observation
                known_not_started = marker.get("retry_reason") == "not_started"
                if ((confirmed is False and known_not_started)
                        or (confirmed is None and (known_not_started or _provider_replay_allowed(adapter, marker)))):
                    return 0
        ready = partial(self._run_observed, record, now, dispatch_observation, work)
        if not marker and isinstance(work, _PendingStopCleanup):
            return ready()
        return self._lanes.submit(record, ready)

    def _settle_unwritten(self, record):
        self._dispatch_failed(self._unwritten_failures[record.stable_id])
        return 0

    def _run_observed(self, record, now, dispatch_observation, work):
        if self._stop.is_set():
            return 0
        fresh_final = isinstance(work, _FinalInHand) and not record.dispatch
        try:
            claimed = self.store.claim(
                record,
                owner=self._claim_owner,
                now=max(now, time.time()),
                ttl=self._claim_ttl,
                then=partial(_with_dispatch, text=work.keywords["text"], message=("final", 0)) if fresh_final else None,
            )
        except InterruptedError:
            raise
        except Exception as exc:
            self._log_record_error(record, exc, stage="claim", delivery_outcome="not_started")
            return 0
        if claimed is None:
            return 0
        if record.dispatch:
            before_reconciliation = claimed
            claimed, reconciled = self._reconcile_dispatch(claimed, dispatch_observation)
            if claimed is None:
                return reconciled
            if dispatch_observation is None or claimed != before_reconciliation:
                work = self._observe_work(claimed, initial_controls=None)
        if work is None:
            if claimed.dispatch.get("state") == "dispatch-started":
                # 原进程已证实死亡，重放仍受原提供方窗口控制。只退休旧执行权一次。
                ready = replace(claimed, dispatch={**claimed.dispatch, "state": "retryable"})
                self.store.commit_claim(claimed, ready, owner=self._claim_owner, epoch=claimed.claim_epoch)
            else:
                self.store.release_claim(claimed, owner=self._claim_owner, epoch=claimed.claim_epoch)
            return 0
        return work(claimed)

    def _observe_work(
        self, record: PendingGatewayReply, *, initial_controls: list[PendingGatewayReply] | None,
    ) -> Callable[[PendingGatewayReply], int] | None:
        try:
            if record.watch_kind == "input_receipt":
                if self._poll_input_receipt is None:
                    _LOGGER.error("gateway input receipt watcher has no poller request_id=%s", record.request_id)
                    return None
                state = str(self._poll_input_receipt(record) or "").strip().lower()
                if state in {"pending", "active_pending"}:
                    return None
                if state in {"standalone_unknown", "input_unconfirmed"}:
                    # 回执已结算不代表没有答案：本来要插进上一轮的话，没赶上会自己排队跑完，可能快到两次查看之间。
                    # 只按它自己的编号取，仍在原 claim 上交付，不从旁路发送或切换请求。
                    response = self._poll_response(record)
                    if response is not None:
                        return _FinalInHand(self._deliver_final, text=response)
                    if state == "standalone_unknown" and (not record.created_at or time.time() - record.created_at < 180):
                        return None
                    return _FinalInHand(self._deliver_final, text="暂时无法确认这条消息的处理结果，系统不会重复提交。")
                return lambda claimed: self._process_input_receipt(claimed, state)
            if record.watch_kind == "control_receipt":
                return self._observe_control(record, initial_controls=initial_controls)

            response = self._poll_response(record)
            batch = None
            final_first = response is not None and not record.dispatch
            if not final_first or (
                record.progress_draft.get("render_kind") == "card" and
                (record.progress_draft.get("display_message_id") or record.progress_draft.get("message_id"))
            ):
                batch = self._read_progress(record, force=final_first)
            if batch is None and (response is None or str(record.dispatch.get("message_sequence") or "").startswith("progress:")):
                return None
            if batch is None:
                return _FinalInHand(self._deliver_final, text=response)
            return partial(self._deliver_observed_reply, response=response, batch=batch, final_update=final_first)
        except GatewayReplyQuarantineError as exc:
            return partial(self._deliver_observed_quarantine, reason=exc.reason,
                           denial_code=exc.denial_code, category=exc.category)
        except InterruptedError:
            raise
        except Exception as exc:
            self._log_record_error(record, exc, stage="poll", delivery_outcome="not_started")
            return None

    def _deliver_observed_quarantine(
        self,
        record: PendingGatewayReply,
        *,
        reason: str,
        denial_code: str = "",
        category: str = "",
    ) -> int:
        self._terminalize_quarantine(
            record,
            reason=reason,
            denial_code=denial_code,
            category=category,
        )
        return 0

    def _observe_control(
        self, record: PendingGatewayReply, *, initial_controls: list[PendingGatewayReply] | None,
    ) -> Callable[[PendingGatewayReply], int] | None:
        if self._poll_control_receipt is None:
            _LOGGER.error("gateway control receipt watcher has no poller operation_id=%s", record.operation_id)
            return None
        try:
            result = self._poll_control_receipt(record)
        except InterruptedError:
            raise
        except OSError:
            if record.control_kind != "stop":
                raise
            result = None
        if result is None:
            if record.control_kind == "stop":
                from ..conversation.control_commands import unreadable_stop_message
                from ..gateway_parts.stop_convergence import STOP_CONVERGENCE_DEADLINE_SECONDS

                # 本次仍先读原回执；只有读不到时才在原投递领取权内回送一次未确认结论。
                if time.time() >= record.created_at + STOP_CONVERGENCE_DEADLINE_SECONDS:
                    return _FinalInHand(self._deliver_final, text=unreadable_stop_message())
            return None
        if ((result.control_kind and result.control_kind != record.control_kind)
                or (result.target_turn_id and result.target_turn_id != record.request_id)):
            return partial(self._process_control_receipt, result=result, initial_controls=None)
        if result.control_state in {"prepared", "claimed", "executing", "stop_convergence_pending"}:
            if (record.control_kind == "stop" and result.delivery_status == "accepted"
                    and result.control_state == "stop_convergence_pending"
                    and self.store.needs_interrupted_discard(record)):
                return _PendingStopCleanup(self._process_control_receipt, result=result,
                                           initial_controls=initial_controls if not record.dispatch else None)
            if record.claim_epoch == 0:
                self._queue_initial_control_repoll(record, initial_controls)
            return None
        if record.control_kind == "steer" and (
            result.control_state == "terminal_unknown"
            or (result.control_state == "completed" and result.delivery_status == "unknown")
        ):
            return None
        return partial(self._process_control_receipt, result=result, initial_controls=None)

    def _queue_initial_control_repoll(
        self, record: PendingGatewayReply, initial_controls: list[PendingGatewayReply] | None,
    ) -> None:
        if (initial_controls is not None and len(initial_controls) < _INITIAL_CONTROL_BATCH_COUNT
                and record.stable_id not in self._recent_initial_controls
                and time.time() - record.created_at <= _INITIAL_CONTROL_MAX_AGE_SECONDS):
            self._recent_initial_controls.append(record.stable_id)
            initial_controls.append(record)

    def _read_progress(self, record: PendingGatewayReply, *, force: bool):
        if self._poll_progress is None or self._deliver_progress is None:
            return None
        if record.dispatch.get("message_sequence") == "final":
            return None
        from .progress_draft import GatewayProgressBatch

        try:
            batch = self._poll_progress(record)
            draft = record.progress_draft
            if (not isinstance(batch, GatewayProgressBatch) and draft.get("mode") == "stream"):
                batch = GatewayProgressBatch(tuple(batch[0]), batch[1], "stream")
            if force:
                return batch
            if record.dispatch:
                # 独立进度没有持久正文，等原批次可重放后再领租约。
                messages, _ = batch
                return batch if draft.get("mode") == "stream" or messages else None
            if not isinstance(batch, GatewayProgressBatch):
                _, next_cursor = batch
                return batch if next_cursor > record.progress_cursor else None
            if batch.verbose_level in {"off", "on", "full", "stream"} and batch.verbose_level != draft.get("verbose_level"):
                return batch
            cursor_advanced = batch.next_cursor > record.progress_cursor
            if draft.get("disabled"):
                return batch if cursor_advanced else None
            now = time.time()
            if now < float(draft.get("retry_at") or 0):
                return None
            if draft.get("reconcile_pending"):
                return batch
            render_kind = draft.get("render_kind") or (
                "text" if draft.get("message_id") or draft.get("verbose_level") == "off" else batch.render_kind
            )
            card = render_kind == "card"
            revision_advanced = batch.source_revision > int(draft.get("source_revision") or 0)
            if card and not cursor_advanced and not revision_advanced:
                return None
            if (batch.mode == "stream" or card or batch.verbose_level in {"off", "on", "full", "stream"}
                    or draft.get("mode") == "stream") and 0 <= now - float(draft.get("sent_at") or 0) < 1.0:
                return None
            return batch if cursor_advanced or (card and revision_advanced and (batch.messages or batch.steps)) else None
        except (GatewayReplyQuarantineError, InterruptedError):
            raise
        except Exception as exc:
            self._log_record_error(record, exc, stage="progress_poll", delivery_outcome="not_started")
            return None

    def _deliver_observed_reply(self, record: PendingGatewayReply, *, response, batch, final_update: bool) -> int:
        if batch is not None:
            try:
                progressed = self._deliver_available_progress(record, batch, final_update=final_update, last=response is None)
            except GatewayReplyQuarantineError as exc:
                return self._deliver_observed_quarantine(record, reason=exc.reason,
                    denial_code=exc.denial_code, category=exc.category)
            except InterruptedError:
                raise
            except Exception as exc:
                if not final_update:
                    self._log_record_error(record, exc, stage="progress", delivery_outcome="unknown")
                    self.store.release_claim(record, owner=self._claim_owner, epoch=record.claim_epoch)
                    return 0
                progressed = record  # 展示末批故障不能吞掉已就绪的最终回复。
            if progressed is None:
                return 0
            record = progressed
        if response is None:
            if record.claim_owner:
                self.store.release_claim(record, owner=self._claim_owner, epoch=record.claim_epoch)
            return 0
        if self.store.was_sent(record.stable_id):
            return 0
        return self._deliver_final(record, response)

    def _deliver_available_progress(
        self,
        record: PendingGatewayReply,
        batch,
        *, final_update: bool = False, last: bool = False,
    ) -> PendingGatewayReply | None:
        from .progress_draft import GatewayProgressBatch, deliver_stream_progress

        if isinstance(batch, GatewayProgressBatch) and (
            record.progress_draft.get("mode") == "stream" or (
                not record.dispatch and (
                    batch.mode == "stream" or batch.render_kind == "card"
                    or batch.verbose_level in {"off", "on", "full", "stream"}
                )
            )
        ):
            return deliver_stream_progress(self, record, batch, force=final_update, last=last)
        messages, next_cursor = batch
        if messages:
            record, _sent = self._dispatch_message(record, "\n".join(messages), (f"progress:{record.progress_cursor}", next_cursor))
            if record is None:
                return None
            # 原 attempt 收到返回后按原 at-most-once 合同消费进度，不因 False 反复刷屏。
        if next_cursor <= record.progress_cursor:
            return record
        return self._commit_progress(record, next_cursor, last=last)

    # LLM: sent 只提交实际 dispatch 快照；失败保留 dispatch，活进程/未知进程不能重领并再次发送。
    # 函数用途: 持久写同 epoch sent 回执；写失败不丢外发意图，不把旧回执覆盖到新状态。
    def _record_sent(self, record: PendingGatewayReply) -> bool:
        try:
            return self.store.mark_terminal_claimed(
                record,
                owner=self._claim_owner,
                epoch=record.claim_epoch,
                disposition="sent",
            )
        except OSError as exc:
            # 外部通道已接受消息；本进程内必须防重发，同时把落回执故障明确写日志。
            _LOGGER.error(
                "channel reply sent but receipt persistence failed request_id=%s error=%s",
                record.request_id,
                exc,
            )
            return False

    # LLM: Subscribe before canonical rereads using only the existing wake Event; hints never authorize delivery, mutate claims or enter callbacks under the hub lock.
    # 函数用途: 为待回送请求绑定有界订阅，收口或中心切换后释放旧订阅。
    def _sync_hub_subscriptions(self, records):
        hub = self._event_hub() if callable(self._event_hub) else self._event_hub
        wanted = {record.request_id for record in records if record.request_id}
        for request_id in tuple(self._hub_subscriptions):
            old_hub, subscription = self._hub_subscriptions[request_id]
            if request_id not in wanted or old_hub is not hub:
                subscription.close()
                del self._hub_subscriptions[request_id]
        if hub is not None:
            for request_id in wanted:
                if len(self._hub_subscriptions) >= hub.topic_capacity:
                    break
                if request_id not in self._hub_subscriptions:
                    self._hub_subscriptions[request_id] = (hub, hub.subscribe(("request", request_id), wake_event=self._wake))

    # LLM: Clear before the durable tick, never after; a commit during the tick remains visible to the following wait.
    # 函数用途: 有通知提前对账，无通知按原间隔兜底，结束时释放全部订阅。
    def _run(self) -> None:
        try:
            release_dead_claims(self.store)
            while True:
                self._wake.clear()
                if self._send_signals:
                    raise self._send_signals.popleft()
                if self._stop.is_set():
                    break
                # LLM: 单轮意外异常（例如持续落盘失败时 release_claim 抛错）不能让投递线程静默退出——
                #   线程一死，之后所有通道回复都停了，而且没有任何信号。这里记 warning 并按轮询间隔退避后继续，
                #   既保留可观测性又不打满 CPU；停止请求仍然生效。
                #   InterruptedError 是项目约定的停止信号（OSError 子类），必须显式放行交给上层，不能被兜底吞掉；
                #   KeyboardInterrupt/SystemExit 等 BaseException 同样穿过本兜底。BlockingIOError 不放行：
                #   本项目用它表示“锁正忙”（json_io 非阻塞锁、目录锁），是临时状态——放行会让一次锁冲突
                #   就永久停掉投递线程，所以按普通单轮异常记录（限频）后下一轮再试。
                initial_controls = self._initial_controls
                initial_controls.clear()
                try:
                    self.run_once()
                except InterruptedError:
                    raise
                except Exception as exc:  # noqa: BLE001 投递线程必须活着，异常只记录不上抛
                    self._log_loop_error(exc)
                next_poll_at = monotonic() + self._poll_interval
                if initial_controls and not self._wake.wait(_INITIAL_CONTROL_REPOLL_SECONDS):
                    # 事件先触发原全局轮询。超时只重读这几条，保留普通回复节拍。
                    self._process_ready_records(initial_controls, time.time())
                self._wake.wait(max(0.0, next_poll_at - monotonic()))
        finally:
            self._stop.set()
            with self._state_lock:
                self._lanes.stop_locked()
            with self._run_lock:
                for _, subscription in self._hub_subscriptions.values():
                    subscription.close()
                self._hub_subscriptions.clear()

            self.store.close()

    def _send_error(self, record, exc):
        # 旧投递循环明确放行停止信号和 BaseException；守护池也要把它们交回原线程。
        if isinstance(exc, InterruptedError) or not isinstance(exc, Exception):
            self._send_signals.append(exc)
            self._wake.set()
        else:
            self._log_record_error(record, exc, stage="processing", delivery_outcome="unknown")

    def _log_record_error(self, record: PendingGatewayReply, exc: BaseException, *, stage: str, delivery_outcome: str) -> None:
        """每项每拍最多一次尝试；复用原日志限频，不保存无界坏项字典或异常正文。"""
        error_number = getattr(exc, "errno", None)
        error_number = error_number if type(error_number) is int else None
        details = (f"code=GATEWAY_REPLY_RECORD_{stage.upper()}_FAILED "
                   f"record_ref={_record_key(record.stable_id)[:16]} stage={stage} "
                   f"error_type={type(exc).__name__} errno={error_number} "
                   f"delivery_outcome={delivery_outcome} storage_outcome=unknown "
                   "next_action=verify_original_claim_receipt_and_sidecar_before_next_poll; "
                   "recovery_authority=canonical_claim_dispatch_receipt siblings_continue=true")
        self._log_loop_error(RuntimeError(details), key=f"record:{stage}:{type(exc).__name__}:{error_number}:{delivery_outcome}")

    # LLM: 同类异常按时间窗限频：轮询约每秒一轮，持续失败时不能一秒一条 warning 刷日志；
    #   窗口内相同异常只累计计数，下一次真正记录时先输出被抑制的次数。投递线程和发送工位共用同一组计数。
    # 函数用途: 记录投递循环的意外异常，并对持续重复的同一异常限频。
    def _log_loop_error(self, exc: BaseException, *, key: str = "") -> None:
        now = monotonic()
        message = f"{type(exc).__name__}: {exc}"
        error_key = key or message
        with self._state_lock:
            if error_key == self._loop_error_key and now - self._loop_error_log_at < _LOOP_ERROR_LOG_INTERVAL_SECONDS:
                self._loop_error_suppressed += 1
                return
            if self._loop_error_suppressed:
                _LOGGER.warning(
                    "gateway reply delivery loop error repeated %d more times: %s",
                    self._loop_error_suppressed,
                    self._loop_error_last,
                )
            _LOGGER.warning("gateway reply delivery loop error: %s", message)
            self._loop_error_last = message
            self._loop_error_key = error_key
            self._loop_error_log_at = now
            self._loop_error_suppressed = 0


# LLM: Immutable route comparison covers stable id, one-way watch transition, operation receipt,
# kind, and the full external issuer scope. Only same-epoch control commit may bind an empty target.
# 函数用途: 校验稳定请求的通道、用户、会话和群聊身份不漂移，并禁止目标回合绑定后改变。
def _ensure_same_pending_route(
    current: PendingGatewayReply,
    candidate: PendingGatewayReply,
    *,
    allow_control_target_bind: bool = False,
    allow_initial_watch_replay: bool = False,
    allow_unbound_control_replay: bool = False,
) -> None:
    watch_matches = current.watch_kind == candidate.watch_kind
    if current.watch_kind == "input_receipt" and candidate.watch_kind == "request_result":
        watch_matches = True
    if (
        allow_initial_watch_replay
        and current.watch_kind == "request_result"
        and candidate.watch_kind == "input_receipt"
    ):
        watch_matches = True
    target_matches = current.request_id == candidate.request_id
    if (
        allow_control_target_bind
        and current.watch_kind == "control_receipt"
        and not current.request_id
        and bool(candidate.request_id)
    ):
        target_matches = True
    if (
        allow_unbound_control_replay
        and current.watch_kind == "control_receipt"
        and bool(current.request_id)
        and not candidate.request_id
    ):
        target_matches = True
    current_route = (
        current.stable_id,
        current.operation_id,
        current.receipt_id,
        current.control_kind,
        current.channel,
        current.user_id,
        current.message_id,
        current.conversation_id,
        current.channel_chat_type,
        current.channel_chat_id,
        current.reply_policy, current.provider_thread_id, current.root_id, current.parent_id,
    )
    candidate_route = (
        candidate.stable_id,
        candidate.operation_id,
        candidate.receipt_id,
        candidate.control_kind,
        candidate.channel,
        candidate.user_id,
        candidate.message_id,
        candidate.conversation_id,
        candidate.channel_chat_type,
        candidate.channel_chat_id,
        candidate.reply_policy, candidate.provider_thread_id, candidate.root_id, candidate.parent_id,
    )
    if current_route != candidate_route or not target_matches or not watch_matches:
        raise ValueError(
            f"pending gateway reply route conflict for request_id={candidate.request_id}"
        )


def _matches_interrupted_scope(current: PendingGatewayReply, scope: PendingGatewayReply) -> bool:
    if current.watch_kind not in {"request_result", "input_receipt", _INTERRUPTED_CLEANUP}:
        return False
    return (
        (current.request_id, current.channel, current.user_id, current.conversation_id)
        == (scope.request_id, scope.channel, scope.user_id, scope.conversation_id)
        and all(not original or not bound or original == bound for original, bound in (
            (current.channel_chat_type, scope.channel_chat_type),
            (current.channel_chat_id, scope.channel_chat_id),
        ))
    )


def _matches_stop_receipt(receipt: dict[str, object] | None, record: PendingGatewayReply) -> bool:
    return (
        receipt is not None and receipt.get("reason") == "conversation_user_stop"
        and receipt.get("disposition") == "discarded"
        and (receipt.get("request_id"), receipt.get("channel"), receipt.get("target"), receipt.get("conversation_id"))
        == (record.request_id, record.channel, record.user_id, record.conversation_id)
        and all(not original or not bound or original == bound for original, bound in (
            (receipt.get("channel_chat_type"), record.channel_chat_type),
            (receipt.get("channel_chat_id"), record.channel_chat_id),
        ))
    )


def _matches_absent_stop_receipt(receipt: dict[str, object] | None, record: PendingGatewayReply) -> bool:
    return (_matches_stop_receipt(receipt, record) and not receipt.get("reply_to")
            and receipt.get("cleanup_status") == "not_required")


def _interrupted_cleanup(record: PendingGatewayReply) -> PendingGatewayReply:
    return replace(record, watch_kind=_INTERRUPTED_CLEANUP, claim_owner="", claim_expires_at=0.0,
                   delivery_attempts=0, next_delivery_at=0.0)


def _confirmed_progress_card(record: PendingGatewayReply, components: tuple[dict, ...]) -> dict | None:
    if (record.progress_draft.get("render_kind") != "card"
            or not str(record.dispatch.get("message_sequence") or "").startswith("progress:")):
        return None
    return next((row for row in components if row.get("component_id") == "progress:0"
                 and row.get("phase") == "send_confirmed"
                 and isinstance(row.get("provider_message_id"), str)
                 and row["provider_message_id"].startswith("om_")
                 and row["provider_message_id"] != record.message_id), None)


def _late_interrupted_card(record: PendingGatewayReply, acknowledged: dict, receipt: dict | None,
                           current: PendingGatewayReply | None) -> PendingGatewayReply | None:
    card_id = acknowledged["provider_message_id"]
    if (not _matches_stop_receipt(receipt, record)
            or receipt.get("claim_epoch") != record.claim_epoch
            or receipt.get("message_key") != record.dispatch.get("message_key")
            or receipt.get("interrupted_card_id") == card_id
            or (current is not None and (
                current.watch_kind != _INTERRUPTED_CLEANUP or not _matches_interrupted_scope(current, record)
                or bool(current.interrupted_card_id)
            ))):
        return None
    if not any(isinstance(row, dict) and row.get("component_id") == "progress:0"
               and row.get("first_dispatch_at") is not None
               and all(row.get(field) == acknowledged.get(field) for field in ("message_key", "payload_sha256", "first_dispatch_at"))
               for row in receipt.get("component_receipts", ())):
        return None
    base = current or record
    epoch = max(base.claim_epoch, int(receipt.get("cleanup_claim_epoch") or 0)) + 1
    draft = {**base.progress_draft, "display_message_id": card_id, "interrupted_card_recalled": False}
    handle = "" if receipt.get("reaction_cleared") is True else base.progress_handle
    return replace(_interrupted_cleanup(base), claim_epoch=epoch, progress_draft=draft, progress_handle=handle)


def _maintain_delivery_projection(path: Path) -> None:
    """在业务提交之后有界维护索引，繁忙时留给下一轮。"""
    from ..gateway_parts.recovery_pending_index import maintain_private_projection

    try:
        with private_projection_connection(path, blocking=False) as db:
            maintain_private_projection(db)
    except BlockingIOError:
        return


def _reply_due_at(record: PendingGatewayReply) -> float:
    return max(record.next_delivery_at, record.claim_expires_at if record.claim_owner else 0.0)


def _reply_pending_key(record: PendingGatewayReply) -> tuple[float, str]:
    return record.created_at, record.stable_id


def _reply_due_key(record: PendingGatewayReply) -> tuple[float, float, str]:
    return _reply_due_at(record), record.created_at, record.stable_id


def _record_key(stable_id: str) -> str:
    return hashlib.sha256(stable_id.encode("utf-8", "replace")).hexdigest()


# LLM: Reverse comparison keeps the largest selected name at heap[0], bounded to one window.
# 类用途: 用标准最小堆保存最多一片候选里字典序最小的文件名。
class _SentReceiptName(str):
    # LLM: Heap elements are only these string names; no filesystem access occurs in comparisons.
    # 函数用途: 倒转字符串比较，让更大的文件名先被替换。
    def __lt__(self, other: str) -> bool:
        return str.__gt__(self, other)


# LLM: Resume both discovery and selected windows across deadlines, under the store lock.
# 函数用途: 大目录按预算续扫，选好的窗口来不及清理时留到下一拍，避免反复零进展。
_CH_DELIVERY_DDL = CH_DELIVERY_SQL


@contextmanager
def _delivery_terminal_path(path: Path, *, blocking: bool = True):
    from ..user_space import kept_files

    if kept_files.will_use_kept(path):
        with locked_json_path(path, blocking=blocking):
            yield lambda: None
        return
    with terminal_json_path(path, blocking=blocking) as cleanup:
        yield cleanup


def _settle_kept_delivery_pending_in_tx(
    conn: sqlite3.Connection,
    pending_family_name: str,
    stem: str,
    record: PendingGatewayReply | None,
    *,
    update_sync_token: bool = True,
) -> None:
    if update_sync_token:
        conn.execute("DELETE FROM ch_delivery_meta WHERE key IN (?,?)",
                     ("unreadable_pending:" + stem, "retained_pending:" + stem))
    settle_index_row(conn, "ch_delivery_pending", stem, None if record is None else (
        record.stable_id, record.created_at, _reply_due_at(record), record.watch_kind, record.request_id))
    if update_sync_token:
        changes = conn.execute("SELECT changes FROM kept_families WHERE family=?", (pending_family_name,)).fetchone()[0]
        conn.execute("UPDATE ch_delivery_meta SET value=? WHERE key='indexed_pending_v2' AND value IN (?,?)",
                     (str(changes), str(changes - 1), str(changes)))


def _adopt_delivery_cookie(old_db, conn, _first, older):
    with older.database(old_db) as old:
        if old is None or old.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='migration'").fetchone() is None:
            return
        rows = old.execute("SELECT legacy,cookie FROM migration LIMIT 2").fetchall()
        if len(rows) > 1:
            raise RetainedLegacyProjection("ambiguous_settlement_cookie", len(rows))
        if rows and rows[0][0] == 0 and rows[0][1]:
            cookie = rows[0][1]
            current = conn.execute("SELECT value FROM ch_delivery_meta WHERE key='host_settle_cursor'").fetchone()
            if current is not None and current[0] not in ("", cookie):
                raise RetainedLegacyProjection("settlement_cookie_conflict", 1)
            conn.execute("INSERT OR REPLACE INTO ch_delivery_meta VALUES ('host_settle_cursor',?)", (cookie,))


# LLM: 每次收发都从这里过，好多人同一秒一起进来。目录真过期了才重建；重建到一半有人存了新的一份，这一遍就作废，
#   换成拿着写锁再来一遍，别人插不进来，一定做得完。不能把"作废"报给正在送结果的人：那一份结果会晚 30 秒才到。
# 函数用途: 保证送达清单的定位表是齐的。
def _ensure_kept_delivery_tables(spool_root, db_root, scope, pending_fam, sent_fam):
    from ..user_space import kept_files

    if not kept_files.is_writable_process():
        return
    try:
        _settle_kept_delivery_tables(spool_root, db_root, scope, pending_fam, sent_fam)
    except ProjectionReadUnavailableError as exc:
        if exc.reason != "source_changed":
            raise
    else:
        return
    with kept_files.transaction(db_root, scope=scope, durable=True):
        _settle_kept_delivery_tables(spool_root, db_root, scope, pending_fam, sent_fam)


def _settle_kept_delivery_tables(spool_root, db_root, scope, pending_fam, sent_fam):
    from ..user_space import kept_files

    adoption = pending_fam.name + "_ledger"
    old_db = spool_root / "pending.sqlite3"
    if not kept_files.is_name_marked(db_root, adoption, scope=scope):
        with kept_files.transaction(db_root, scope=scope, durable=False) as conn:
            for stmt in _CH_DELIVERY_DDL:
                conn.execute(stmt)
    # 新用户的文件夹和库到这里才有：两类记录在这之后接手，下面才读得到它们的改动号。
    kept_files.active_dir(spool_root / "pending")
    kept_files.active_dir(spool_root / "sent")

    def source_token(conn):
        changes = dict(conn.execute("SELECT family,changes FROM kept_families WHERE family IN (?,?)",
                                    (pending_fam.name, sent_fam.name)))
        return changes[pending_fam.name], changes[sent_fam.name]

    adopt = partial(adopt_projection, db_root, scope, adoption, old_db, partial(_adopt_delivery_cookie, old_db), source_token,
                    tables=_CH_DELIVERY_DDL)
    # 改动号和目录写到的号是同一笔提交一起改的，要用一条语句一起看：分两条看，中间别人提交一笔，好好的目录就被当成过期的。
    with kept_files.read_connection(db_root, scope=scope) as conn:
        pending, sent, covered = conn.execute(
            "SELECT (SELECT changes FROM kept_families WHERE family=?),(SELECT changes FROM kept_families WHERE family=?),"
            "(SELECT value FROM ch_delivery_meta WHERE key='indexed_pending_v2')",
            (pending_fam.name, sent_fam.name)).fetchone()
    expected = pending, sent
    if covered == str(pending):
        adopt(expected)
        return
    for names in projection_pages(spool_root / "pending", limit=_SENT_RECEIPT_MAINTENANCE_SLICE_FILES):
        marks = ",".join("?" for _ in names)
        with kept_files.read_connection(db_root, scope=scope) as conn:
            records = [(key.removesuffix(".json"), _pending_from_bytes(bytes(raw), key.removesuffix(".json")), sent, retained)
                       for key, raw, sent, retained in conn.execute(
                           "SELECT p.key,p.body,s.key IS NOT NULL,m.key IS NOT NULL FROM kept_files p "
                           "LEFT JOIN kept_files s ON s.family=? AND s.key=p.key "
                           "LEFT JOIN ch_delivery_meta m ON m.key='retained_pending:'||substr(p.key,1,length(p.key)-5) "
                           f"WHERE p.family=? AND p.key IN ({marks})", (sent_fam.name, pending_fam.name, *names))]
        with projection_batch(db_root, scope, source_token, expected) as conn:
            for key, record, sent, retained in records:
                issue_key = "unreadable_pending:" + key
                if isinstance(record, _UnreadablePending):
                    conn.execute("INSERT OR REPLACE INTO ch_delivery_meta VALUES (?,?)", (issue_key, record.reason))
                    _settle_kept_delivery_pending_in_tx(conn, pending_fam.name, key, None, update_sync_token=False)
                else:
                    conn.execute("DELETE FROM ch_delivery_meta WHERE key=?", (issue_key,))
                    if record.watch_kind != _INTERRUPTED_CLEANUP and (sent or retained):
                        # 只有同名回执，不能证明可丢原件：不排重发，原件原样保留，一键记一项。
                        conn.execute("INSERT OR IGNORE INTO ch_delivery_meta VALUES (?, 'receipt_key_present')",
                                     ("retained_pending:" + key,))
                        record = None
                    _settle_kept_delivery_pending_in_tx(conn, pending_fam.name, key, record, update_sync_token=False)
    for table, raw_name, condition in (
        ("ch_delivery_pending", "p.key||'.json'", ""),
        ("ch_delivery_meta", "substr(p.key,instr(p.key,':')+1)||'.json'",
         "AND (p.key GLOB 'unreadable_pending:*' OR p.key GLOB 'retained_pending:*')"),
    ):
        query = (f"SELECT p.key FROM {table} p WHERE p.key>? {condition} AND NOT EXISTS "
                 f"(SELECT 1 FROM kept_files k WHERE k.family=? AND k.key={raw_name}) ORDER BY p.key LIMIT ?")
        for keys in stale_projection_pages(db_root, scope, query, (pending_fam.name,),
                                           limit=_SENT_RECEIPT_MAINTENANCE_SLICE_FILES):
            with projection_batch(db_root, scope, source_token, expected) as conn:
                conn.executemany(f"DELETE FROM {table} WHERE key=?", ((key,) for key in keys))

    def publish(conn):
        conn.execute("INSERT OR REPLACE INTO ch_delivery_meta VALUES ('indexed_pending_v2',?)", (str(expected[0]),))

    adopt(expected, publish)


def _family_in_db(path: Path) -> bool:
    from ..user_space import kept_files

    ref = kept_files.resolve_kept_path(path)
    return ref is not None and kept_files.is_family_marked(ref.root, ref.family)


def _resolve_kept_delivery_target(spool_root: Path | None, *, create: bool = True, read_family=None, snapshot=False):
    if spool_root is None:
        return None
    from ..user_space import kept_files

    p_dir = spool_root / "pending"
    s_dir = spool_root / "sent"
    p_ref = kept_files.resolve_kept_dir_ref(p_dir)
    s_ref = kept_files.resolve_kept_dir_ref(s_dir)
    if p_ref is None or s_ref is None:
        return None
    db_root, scope = p_ref.root, p_ref.family.scope
    p_marked = kept_files.is_family_marked(db_root, p_ref.family)
    s_marked = kept_files.is_family_marked(db_root, s_ref.family)
    if snapshot:
        # 清点的 25ms 页只读现成介质；首次建索引归原来的 store 维护，不在这一页抢默认写锁。
        if p_marked and s_marked and kept_files.is_name_marked(db_root, p_ref.family.name + "_ledger", scope=scope):
            return db_root, scope, p_ref.family, s_ref.family, True
        if p_marked or s_marked:
            raise ProjectionReadUnavailableError("settlement projection is not ready",
                                                 reason="projection_incomplete", retryable=True)
        return None if spool_root.exists() else (db_root, scope, p_ref.family, s_ref.family, False)
    if p_marked and s_marked:
        _ensure_kept_delivery_tables(spool_root, db_root, scope, p_ref.family, s_ref.family)
        return db_root, scope, p_ref.family, s_ref.family, True
    if p_marked != s_marked:
        if read_family is not None:
            if not (p_marked if read_family == "pending" else s_marked):
                return None
            if read_family == "sent" or not kept_files.is_writable_process():
                return db_root, scope, p_ref.family, s_ref.family, True
        elif not kept_files.is_writable_process():
            raise ProjectionReadUnavailableError("channel ledger families are partially migrated",
                                                 reason="migration_incomplete", retryable=True)
    if not kept_files.is_writable_process():
        return None
    if not create and not p_marked and not s_marked and not spool_root.exists():
        return db_root, scope, p_ref.family, s_ref.family, False
    _ensure_kept_delivery_tables(spool_root, db_root, scope, p_ref.family, s_ref.family)
    return db_root, scope, p_ref.family, s_ref.family, True


def _sent_receipt_window(store: GatewayReplyDeliveryStore, deadline: float) -> list[str] | None:
    if store._sent_window is not None:
        return store._sent_window
    if monotonic() >= deadline:
        return None
    assert store.root is not None
    kept_target = _resolve_kept_delivery_target(store.root, create=False, read_family="sent")
    if kept_target is not None:
        from ..user_space import kept_files

        db_root, scope, _p_fam, sent_fam, active = kept_target
        if not active:
            store._sent_window = []
            store._sent_window_complete = True
            return []
        with kept_files._borrow_read_connection(db_root, scope) as conn:
            rows = conn.execute(
                "SELECT key FROM kept_files WHERE family = ? AND key > ? ORDER BY key LIMIT ?",
                (sent_fam.name, store._sent_cursor, _SENT_RECEIPT_MAINTENANCE_SLICE_FILES),
            ).fetchall()
        names = [str(r[0]) for r in rows if str(r[0]).endswith(".json") and not str(r[0]).startswith(".")]
        store._sent_window = names
        store._sent_window_complete = len(rows) < _SENT_RECEIPT_MAINTENANCE_SLICE_FILES
        return names
    if store._sent_scan is None:
        directory = store.root / "sent"
        try:
            if directory.is_symlink():
                raise FileNotFoundError("sent directory is a symlink")
            store._sent_scan = os.scandir(directory)
        except FileNotFoundError:
            store._sent_window = []
            store._sent_window_complete = True
            return []
    try:
        while monotonic() < deadline:
            try:
                entry = next(store._sent_scan)
            except StopIteration:
                store._sent_scan.close()
                store._sent_scan = None
                names = sorted(str(name) for name in store._sent_scan_names)
                store._sent_scan_names = []
                store._sent_window = names
                store._sent_window_complete = len(names) < _SENT_RECEIPT_MAINTENANCE_SLICE_FILES
                return names
            name = entry.name
            if not name.endswith(".json") or name.startswith(".") or name <= store._sent_cursor:
                continue
            candidate = _SentReceiptName(name)
            if len(store._sent_scan_names) < _SENT_RECEIPT_MAINTENANCE_SLICE_FILES:
                heapq.heappush(store._sent_scan_names, candidate)
            elif name < str(store._sent_scan_names[0]):
                heapq.heapreplace(store._sent_scan_names, candidate)
    except OSError:
        store._sent_scan.close()
        store._sent_scan = None
        store._sent_scan_names = []
        raise
    return None


def _receipt_file_version(info: os.stat_result) -> tuple[int, ...]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


# LLM: Only the existing pending-lock holder may unlink a receipt and then its own lock name.
# 函数用途: 核验文件、活跃 pending 和终态后才删除，未知或隔离回执永久保留。
def _maintain_sent_receipt(store: GatewayReplyDeliveryStore, name: str, cutoff: float, *, diagnostics: dict | None = None) -> tuple[str, int, float]:
    assert store.root is not None
    return _maintain_spool_receipt(store.root, store._receipt_read_limit_bytes, name, cutoff, diagnostics=diagnostics)


def _maintain_kept_spool_receipt(
    root: Path,
    kept_target: tuple,
    read_limit: int,
    name: str,
    cutoff: float,
    *,
    diagnostics: dict | None = None,
    only_host_reasons=None,
    meter=None,
) -> tuple[str, int, float]:
    from ..user_space import kept_files
    from .host_delivery_settlement import _bounded_kept_record

    db_root, scope, _p_fam, _s_fam, active = kept_target
    if not active:
        return "missing", 0, 0.0
    path, pending = root / "sent" / name, root / "pending" / name
    try:
        before = kept_files.stat(path)
        before_mtime = before.st_mtime_ns / 1_000_000_000.0
        if before_mtime >= cutoff:
            return "young", 0, 0.0
        if before.st_size > read_limit:
            return "oversized", 0, 0.0
        with _delivery_terminal_path(pending, blocking=False):
            snap = (kept_files.read_with_stat(path) if only_host_reasons is None
                    else _bounded_kept_record(path, read_limit, meter))
            if snap is None:
                return "missing", 0, 0.0
            raw, cur = snap
            if cur.revision != before.revision:
                return "identity_changed", 0, 0.0
            if kept_files.exists(pending) if _family_in_db(pending) else (pending.exists() or pending.is_symlink()):
                return "pending_active", 0, 0.0
            oversized = cur.st_size > 64 * 1024
            if cur.st_size > read_limit:
                return "oversized", 0, 0.0
            cur_mtime = cur.st_mtime_ns / 1_000_000_000.0
            if oversized and cur_mtime >= cutoff:
                return "young", 0, 0.0
            try:
                payload = json.loads(raw)
            except (ValueError, RecursionError):
                return "oversized" if oversized else "unreadable", 0, 0.0
            if not isinstance(payload, dict):
                return "unreadable", 0, 0.0
            if payload.get("disposition", "sent") not in ("sent", "discarded"):
                return "disposition_protected", 0, 0.0
            if only_host_reasons is not None and (
                payload.get('disposition') != 'discarded'
                or not isinstance(payload.get('reason'), str)
                or payload['reason'] not in only_host_reasons
                or payload.get('cleanup_status') == 'pending'
                or not isinstance(payload.get('request_id'), str)
                or not payload['request_id'].startswith('host-delivery:')
                or _record_key(payload['request_id']) + '.json' != name
            ):
                return "disposition_protected", 0, 0.0
            if oversized:
                stable_id = payload.get("operation_id") or payload.get("request_id")
                if not isinstance(stable_id, str) or not stable_id or _record_key(stable_id) + '.json' != name:
                    return "identity_mismatch", 0, 0.0
                if payload.get("cleanup_status") == "pending":
                    return "pending_active", 0, 0.0
            stamp = payload.get("sent_at")
            sent_at = stamp if type(stamp) in (int, float) and math.isfinite(stamp) else cur_mtime
            if sent_at > cutoff:
                return "young", 0, 0.0
            # LLM: 另一个进程（加急结果、补发）可能刚改过这张回执；删除和重核必须在同一个事务里。
            with kept_files.transaction(db_root, scope=scope, durable=False, wait_ms=0):
                if kept_files.stat(path).revision != cur.revision:
                    return "identity_changed", 0, 0.0
                if kept_files.exists(pending):
                    return "pending_active", 0, 0.0
                kept_files.remove(path, missing_ok=False, durable=False)
            return "deleted", cur.st_size, max(0.0, cutoff - sent_at)
    except InterruptedError:
        raise
    except (OSError, sqlite3.Error, ValueError, UnicodeDecodeError, OverflowError) as exc:
        if diagnostics is not None:
            diagnostics.update(error_type=type(exc).__name__, errno=exc.errno if isinstance(exc, OSError) else None)
        reason = (
            "lock_busy" if isinstance(exc, BlockingIOError)
            else "missing" if isinstance(exc, FileNotFoundError)
            else "io_error" if isinstance(exc, (OSError, sqlite3.Error))
            else "unreadable"
        )
        return reason, 0, 0.0


def _maintain_spool_receipt(root, read_limit, name, cutoff, *, diagnostics=None, only_host_reasons=None, meter=None):
    kept_target = _resolve_kept_delivery_target(
        Path(root),
        create=False,
        read_family="sent" if only_host_reasons is None else None,
        snapshot=only_host_reasons is not None,
    )
    if kept_target is not None:
        return _maintain_kept_spool_receipt(
            Path(root), kept_target, read_limit, name, cutoff,
            diagnostics=diagnostics, only_host_reasons=only_host_reasons, meter=meter,
        )
    path, pending = root / "sent" / name, root / "pending" / name
    deleted_size = None
    try:
        before = path.lstat()
        if not stat.S_ISREG(before.st_mode):
            return "not_regular", 0, 0.0
        if before.st_mtime >= cutoff:
            try:
                pending.with_suffix(pending.suffix + ".lock").lstat()
            except FileNotFoundError:
                return "young", 0, 0.0
        with terminal_json_path(pending, blocking=False) as cleanup:
            current = path.lstat()
            if (current.st_dev, current.st_ino) != (before.st_dev, before.st_ino) or not stat.S_ISREG(current.st_mode):
                return "identity_changed", 0, 0.0
            if pending.exists() or pending.is_symlink():
                return "pending_active", 0, 0.0
            oversized = current.st_size > 64 * 1024
            if current.st_size > read_limit:
                return "oversized", 0, 0.0
            if oversized and current.st_nlink != 1:
                return "not_regular", 0, 0.0
            if oversized and current.st_mtime >= cutoff:
                return "young", 0, 0.0
            version = _receipt_file_version(current)
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as handle:
                opened = os.fstat(handle.fileno())
                if _receipt_file_version(opened) != version:
                    return "identity_changed", 0, 0.0
                raw = handle.read(opened.st_size)
            if len(raw) != opened.st_size:
                return "identity_changed", 0, 0.0
            try:
                payload = json.loads(raw)
            except (ValueError, RecursionError):
                return "oversized" if oversized else "unreadable", 0, 0.0
            if not isinstance(payload, dict):
                return "unreadable", 0, 0.0
            if payload.get("disposition", "sent") not in ("sent", "discarded"):
                return "disposition_protected", 0, 0.0
            if only_host_reasons is not None and (
                payload.get('disposition') != 'discarded' or not isinstance(payload.get('reason'), str)
                or payload['reason'] not in only_host_reasons or payload.get('cleanup_status') == 'pending'
                or not isinstance(payload.get('request_id'), str) or not payload['request_id'].startswith('host-delivery:')
                or _record_key(payload['request_id']) + '.json' != name
            ):
                return "disposition_protected", 0, 0.0
            if oversized:
                # 旧控制回执以 operation_id 命名，普通回执以 request_id 命名。
                stable_id = payload.get("operation_id") or payload.get("request_id")
                if not isinstance(stable_id, str) or not stable_id or _record_key(stable_id) + '.json' != name:
                    return "identity_mismatch", 0, 0.0
                if payload.get("cleanup_status") == "pending":
                    return "pending_active", 0, 0.0
            stamp = payload.get("sent_at")
            sent_at = stamp if type(stamp) in (int, float) and math.isfinite(stamp) else current.st_mtime
            if sent_at > cutoff:
                cleanup()
                return "young", 0, 0.0
            final = path.lstat()
            if _receipt_file_version(final) != version:
                return "identity_changed", 0, 0.0
            path.unlink()
            deleted_size = final.st_size
            cleanup()
            return "deleted", final.st_size, max(0.0, cutoff - sent_at)
    except InterruptedError:
        raise
    except (OSError, ValueError, UnicodeDecodeError, OverflowError) as exc:
        if diagnostics is not None:
            diagnostics.update(error_type=type(exc).__name__, errno=getattr(exc, "errno", None))
            if deleted_size is not None:
                diagnostics.update(effect_outcome="receipt_deleted_sidecar_cleanup_failed",
                                   next_action="verify_sidecar_identity_before_any_cleanup")
        if deleted_size is not None:
            return "deleted_cleanup_failed", deleted_size, 0.0
        reason = ("lock_busy" if isinstance(exc, BlockingIOError) else
                  "missing" if isinstance(exc, FileNotFoundError) else
                  "io_error" if isinstance(exc, OSError) else "unreadable")
        return reason, 0, 0.0


def _atomic_write_json(path: Path, payload: dict[str, object]) -> None:
    temp_path = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    try:
        with temp_path.open("wb") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp_path, 0o600)
        os.replace(temp_path, path)
    finally:
        temp_path.unlink(missing_ok=True)


def _host_target_refusal(registry, store, context, receipt):
    """只按冻结的实际收件人和已声明渠道的地址合同拒绝新投递，不看 chat 元数据、健康或凭据。"""
    if str(context.target or '').strip():
        decision = registry.validate_target(context.channel, context.target)
        if (decision.allowed or decision.error_code not in {'CHANNEL_TARGET_MISSING', 'CHANNEL_TARGET_INVALID'}
                or not registry.declares_channel(context.channel)):
            return None
    if store._has_host_delivery_evidence(receipt.receipt_id):
        return receipt  # 已发/进行中/无法核实的旧证据既不覆盖，也不报告未发送。
    return replace(receipt, delivery_status='rejected', error_code='DELIVERY_TARGET_MISSING',
                   effect_outcome='not_started', receipt_id='')


# LLM: 这份文字的 SHA256 是同键投递是不是同一件事的唯一口径（host_payload_sha256）；没有加急时与旧版本逐字节相同，旧记录才对得上。
# 函数用途: 给一封宿主投递生成内容身份，要加急时连同加急的方式和人。
def host_payload(envelope) -> str:
    payload = {'content': envelope.content, 'format': envelope.format,
        'attachments': [(item.artifact_id, item.sha256, item.size_bytes) for item in envelope.attachments],
        'evidence_refs': envelope.evidence_refs}
    if envelope.urgent:
        payload['urgent'] = urgent_identity(envelope)
    return json.dumps(payload, sort_keys=True, ensure_ascii=False)


# LLM: 加急在消息落成已发之后才做，它失败、没有答复或进程在中途退出，都改变不了消息已送达的记录，也不会引出第二条消息。
def deliver_host_envelope(service, store, context, envelope, *, reply_policy: str = '', send_prepared=None):
    """显式宿主/工具投递复用原 pending/sent、claim 与分组件 CAS，不另起消费队列。"""
    receipt = _deliver_host_message(service, store, context, envelope,
                                    reply_policy=reply_policy, send_prepared=send_prepared)
    if envelope.urgent:
        receipt = replace(receipt, urgent=ring_sent_message(service.registry, store, context, envelope, receipt))
    return receipt


def _deliver_host_message(service, store, context, envelope, *, reply_policy, send_prepared):
    from ..delivery.service import ComponentDeliveryReceipt

    payload = host_payload(envelope)
    digest = hashlib.sha256(payload.encode()).hexdigest()
    stable_id = 'host-delivery:' + context.idempotency_key
    base = ComponentDeliveryReceipt(context.channel, context.target, envelope.content,
        thread_id=context.thread_id, task_id=context.task_id, delivery_status='unknown',
        receipt_id=stable_id)
    hold = context.mode == 'proactive' and getattr(context, 'hold_recipient_rejection', False) is True
    terminal = store.terminal_receipt(stable_id)
    if terminal is not None:
        same = (terminal.get('channel'), terminal.get('target'), terminal.get('reply_to'),
            terminal.get('conversation_id'), terminal.get('reply_policy'), terminal.get('payload_sha256')) == (
            context.channel, context.target, context.reply_to, context.conversation_id, reply_policy, digest)
        if (hold and same and terminal.get('disposition') == 'discarded'
                and terminal.get('reason') == 'CHANNEL_RECIPIENT_REJECTED'):
            return replace(base, delivery_status='failed', error_code='CHANNEL_RECIPIENT_REJECTED',
                phase='recipient_rejected', effect_outcome='not_started',
                component_receipts=tuple(terminal.get('component_receipts') or ()))
        return replace(base, delivery_status='sent' if same and terminal.get('disposition') == 'sent' else 'unknown',
            component_receipts=tuple(terminal.get('component_receipts') or ()))
    refusal = _host_target_refusal(service.registry, store, context, base)
    if refusal is not None:
        return refusal
    pending = PendingGatewayReply(stable_id, context.channel, context.target, context.reply_to,
        conversation_id=context.conversation_id, watch_kind='host_delivery', created_at=time.time(),
        reply_policy=reply_policy, target_turn_id=context.target_turn_id, progress_draft={'host_payload_sha256': digest})
    current, _created = store.put_if_absent(pending)
    if current is None or current.progress_draft.get('host_payload_sha256') != digest:
        return base
    if not _created:
        from .host_delivery_settlement import settle_before_explicit_retry

        if settle_before_explicit_retry(_HostSettlementIO, store, current, time.time()):
            return replace(base, component_receipts=tuple(current.dispatch.get('component_receipts') or ()))
    receipts = []

    def send(record, _text):
        receipt = service.deliver(context, envelope, reply_policy=reply_policy) if send_prepared is None else send_prepared()
        receipts.append(receipt)
        return receipt.delivery_status == 'sent'

    send.delivery_adapter = service.registry.adapter_for(context.channel)
    unwritten = store.unwritten_failures.get(stable_id)
    worker = GatewayReplyDeliveryWorker(store, poll_response=lambda _: None, deliver_response=send,
        lease=None if unwritten is None else GatewayClaimLeaseConfig(owner=unwritten.claim_owner))
    if unwritten is not None:
        # 上一次外发已经返回，结论却没写下（磁盘满）；先以原领取人补写，下一次投递再按原键重发。
        worker._dispatch_failed(unwritten)
        return base
    claimed = store.claim(current, owner=worker._claim_owner, now=time.time(), ttl=worker._claim_ttl)
    if claimed is None:
        return replace(base, component_receipts=tuple(current.dispatch.get('component_receipts') or ()))
    claimed, _count = worker._reconcile_dispatch(claimed)
    if claimed is None:
        return replace(base, component_receipts=tuple(current.dispatch.get('component_receipts') or ()))
    started, sent = worker._dispatch_message(claimed, payload, ('final', 0))
    if started is not None:
        if sent:
            worker._record_sent(started)
        elif (hold and receipts and getattr(receipts[-1], 'error_code', '') == 'CHANNEL_RECIPIENT_REJECTED'
              and getattr(receipts[-1], 'effect_outcome', '') == 'not_started'):
            # 这代投递明确未发生。原键重复进入时仍能恢复同一个拒收事实，不积压宿主 pending。
            if not store.mark_terminal_claimed(started, owner=worker._claim_owner, epoch=started.claim_epoch,
                                               disposition='discarded', reason='CHANNEL_RECIPIENT_REJECTED'):
                return base
        else:
            worker._dispatch_failed(started)
        base = replace(base, component_receipts=tuple(started.dispatch.get('component_receipts') or ()))
    return receipts[-1] if receipts else base


class _HostSettlementIO:
    """Existing store operations used by both maintenance lanes. No provider, worker or new lock."""
    schema_version = _SCHEMA_VERSION
    # 两个飞书机器人的单聊投递按同一套拒收码和去重窗结清。
    channels = ("feishu", NOTIFY_CHANNEL)
    retention_seconds = _SENT_RECEIPT_RETENTION_SECONDS
    pending_fields = frozenset(f.name for f in fields(PendingGatewayReply)) | {'schema_version'}
    pending_record = staticmethod(PendingGatewayReply.from_dict)
    record_key = staticmethod(_record_key)
    terminal_record = staticmethod(_terminal_claim_receipt)
    terminal_path = staticmethod(_delivery_terminal_path)
    projection = staticmethod(private_projection_connection)
    reclaim = staticmethod(_maintain_spool_receipt)
    resolve_kept_target = staticmethod(partial(_resolve_kept_delivery_target, snapshot=True))
    prepare_kept_target = staticmethod(partial(_resolve_kept_delivery_target, create=False))
    settle_kept_pending_in_tx = staticmethod(_settle_kept_delivery_pending_in_tx)

    @staticmethod
    def valid_route(record):
        from ..delivery.registry import _builtin_target_validator
        from .manager import _gateway_delivery_key

        target = _builtin_target_validator(record.channel)(record.channel, record.user_id)
        return (target.allowed and target.target_kind in ('open_id', 'union_id')
                and record.dispatch.get('message_key') == _gateway_delivery_key(
                    message_id=record.message_id, request_id=record.stable_id, phase='final'))


def maintain_owner_host_delivery(request):
    from .host_delivery_settlement import advance_owner

    return advance_owner(_HostSettlementIO, request)


def read_shared_host_discard_summary(index):
    from ..user_space import kept_files
    from .host_delivery_settlement import _decode_kept_shared_cursor, _shared_cursor, _summary

    index_path = Path(index)
    spool_root = index_path.parent
    p_ref = kept_files.resolve_kept_dir_ref(spool_root / "pending")
    if p_ref is not None:
        db_root, scope = p_ref.root, p_ref.family.scope
        if scope == "gateway":
            refresh_gateway_kept_db_identity(db_root)
        pending_in_db = kept_files.is_family_marked(db_root, p_ref.family)
        if pending_in_db:
            with kept_files.read_connection(db_root, scope=scope) as conn:
                if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='ch_delivery_meta'").fetchone():
                    state = dict(conn.execute("SELECT key,value FROM ch_delivery_meta "
                                              "WHERE key IN ('host_settle_cursor','indexed_pending_v2')"))
                    if 'host_settle_cursor' in state:
                        return _summary(_decode_kept_shared_cursor(state['host_settle_cursor'])[1])
                    if 'indexed_pending_v2' in state:
                        return _summary({})
        if not index_path.is_file():
            if pending_in_db:
                return {"state": "unavailable"}
            raise FileNotFoundError(str(index_path))
    with private_projection_connection(index_path, read_only=True, blocking=False) as db:
        return _summary(_shared_cursor(db)[1])


__all__ = [
    "GatewayClaimLeaseConfig",
    "GatewayControlReceiptResult",
    "GatewayReplyDeliveryStore",
    "GatewayReplyDeliveryWorker",
    "GatewayReplyQuarantineError",
    "GatewayReplyReceiptCallbacks",
    "PendingGatewayReply",
]
