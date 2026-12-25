from __future__ import annotations

"""LLM: This module owns the adapter-side durable ingress outbox before any provider or Gateway IO.

模块用途: 先保存外部消息的可信身份和规范正文，再由一个后台线程推进媒体、Gateway 提交、占位和结果回送。
"""

import errno
import hashlib
import json
import logging
import os
import random
import re
import sqlite3
import stat
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from dataclasses import asdict, dataclass, replace
from functools import partial
from pathlib import Path
from queue import Empty, Queue
from typing import TYPE_CHECKING
from urllib.error import HTTPError

from ..common.json_io import locked_json_path
from ..common.nofollow_fs import ensure_private_dir
from ..gateway_parts.recovery_pending_index import directory_page
from ..gateway_parts.request_owner_binding import REQUEST_OWNER_KEY, frozen_request_owner
from ..settings.defaults import DEFAULT_RETENTION_SCAN_SLICE_MS
from .dead_claims import claimant_name, release_dead_claims
from .delivery import (
    GatewayClaimLeaseConfig,
    GatewayReplyDeliveryWorker,
    _maintain_delivery_projection,
)
from .inbound_images import InboundMediaInputError
from .ingress_index import (
    INGRESS_PENDING_AUTH,
    INGRESS_STOP_REPLY_PENDING,
    IngressIndex,
    KeptIngressIndex,
    ingress_due_at,
    ingress_lane,
    resolve_kept_ingress_root,
    stop_lane_of,
)

if TYPE_CHECKING:
    from ..settings.config import AgentConfig

_LOGGER = logging.getLogger(__name__)
_SCHEMA_VERSION = 3
# 入站记录保留 7 天：足够排查与审计，又不长期占用存储。
_TERMINAL_RETENTION_SECONDS = 7 * 24 * 60 * 60
# 入站索引漂移每小时抽查，写前 intent 则逐拍恢复。
_DRIFT_AUDIT_INTERVAL_SECONDS = 3600
_INGRESS_STATES = frozenset(
    {INGRESS_PENDING_AUTH, "prepared", "payload_ready", "submitted", INGRESS_STOP_REPLY_PENDING, "placeholder_ready", "completed"}
)
_NON_DISPATCHABLE_STATES = frozenset({INGRESS_PENDING_AUTH, "completed"})
# 到了这两步，下一步只和本机的网关、本机的账打交道；别的步要等渠道那边回应。
_NEXT_STEP_IS_LOCAL_STATES = frozenset({"payload_ready", "placeholder_ready"})


def _structured_error_code(value: object) -> str:
    """只接受可放入回执和单行日志的机器码。"""
    code = value.strip() if isinstance(value, str) else ""
    return code if re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]{0,127}", code) else ""


# LLM: The digest covers the authenticated route and original provider body before media creates
# a machine-local path; the persisted payload must remain JSON-canonical and replayable.
# 类用途: 保存一条外部消息从首次接收直到移交结果 watcher 的完整持久状态。
@dataclass(frozen=True)
class GatewayIngressRecord:
    ingress_id: str
    channel: str
    user_id: str
    conversation_id: str
    provider_message_id: str
    canonical_payload_digest: str
    content: str
    metadata: dict[str, object]
    kind: str = 'message'
    timestamp: float = 0.0
    state: str = "prepared"
    gateway_payload: dict[str, object] | None = None
    submission: dict[str, object] | None = None
    progress_handle: str = ""
    created_at: float = 0.0
    updated_at: float = 0.0
    processing_attempts: int = 0
    next_attempt_at: float = 0.0
    claim_owner: str = ""
    claim_epoch: int = 0
    claim_expires_at: float = 0.0
    auth_expired: bool = False
    retry_notice_sent: bool = False

    # LLM: owner 编号来自配置宿主在 route_message 解析后的元数据；纯运输测试和旧记录的空值不表示主 owner。
    # 函数用途: 对外投影明确记录归属，不通过物理队列位置猜 owner。
    @property
    def owner_id(self) -> str:
        return str(self.metadata.get('owner_id') or '')

    # LLM: Closed transport states and required provider identity are validated at every disk read;
    # malformed records remain visible on disk and never enter an IO callback.
    # 函数用途: 拒绝缺身份或状态损坏的入站记录，避免错误路由继续推进。
    def __post_init__(self) -> None:
        state = str(self.state or "").strip().lower()
        if state not in _INGRESS_STATES:
            raise ValueError(f"invalid gateway ingress state: {state}")
        required = (
            self.ingress_id,
            self.channel,
            self.provider_message_id,
            self.canonical_payload_digest,
        )
        if self.kind not in {'message', 'observation'} or (self.kind == 'message' and not self.user_id):
            raise ValueError('invalid gateway ingress sender kind')
        if self.kind == 'observation' and (self.user_id or not isinstance(self.metadata.get('observation'), dict)):
            raise ValueError('observation cannot carry a human actor')
        if not all(str(value or "").strip() for value in required):
            raise ValueError("gateway ingress record is missing authenticated identity")
        claim_owner = str(self.claim_owner or "").strip()
        claim_epoch = max(0, int(self.claim_epoch or 0))
        claim_expires_at = max(0.0, float(self.claim_expires_at or 0.0))
        if claim_owner and claim_epoch <= 0:
            raise ValueError("gateway ingress claim owner requires a positive epoch")
        if state == INGRESS_PENDING_AUTH and (
            self.kind != "message" or not self.conversation_id or claim_owner or claim_epoch
            or self.gateway_payload is not None or self.submission is not None or self.progress_handle
        ):
            raise ValueError("gateway ingress awaiting authentication must be an unclaimed original message")
        if self.auth_expired and (state != "completed" or self.kind != "message"
                or claim_owner or claim_epoch or self.gateway_payload is not None
                or self.submission is not None or self.progress_handle):
            raise ValueError("gateway ingress authentication expiry must be an unclaimed terminal receipt")
        if not claim_owner:
            claim_expires_at = 0.0
        object.__setattr__(self, "state", state)
        object.__setattr__(self, "claim_owner", claim_owner)
        object.__setattr__(self, "claim_epoch", claim_epoch)
        object.__setattr__(self, "claim_expires_at", claim_expires_at)

    # LLM: Disk schema is explicit and versioned; callers must not serialize an ad-hoc subset.
    # 函数用途: 把完整入站状态转换为可原子写入的 JSON 对象。
    def to_dict(self) -> dict[str, object]:
        row = {"schema_version": _SCHEMA_VERSION, **asdict(self), 'owner_id': self.owner_id}
        if not self.auth_expired:
            row.pop("auth_expired")
        return row

    # LLM: Recovery reconstructs only the versioned typed record and does not infer route or state
    # from filenames, logs, or user-visible text.
    # 函数用途: 从持久 JSON 恢复入站记录并重新执行同一套校验。
    @classmethod
    def from_dict(cls, data: dict[str, object]) -> GatewayIngressRecord:
        metadata = data.get("metadata")
        gateway_payload = data.get("gateway_payload")
        submission = data.get("submission")
        return cls(
            kind=str(data.get('kind') or 'message'),
            ingress_id=str(data.get("ingress_id") or "").strip(),
            channel=str(data.get("channel") or "").strip(),
            user_id=str(data.get("user_id") or "").strip(),
            conversation_id=str(data.get("conversation_id") or "").strip(),
            provider_message_id=str(data.get("provider_message_id") or "").strip(),
            canonical_payload_digest=str(
                data.get("canonical_payload_digest") or ""
            ).strip(),
            content=str(data.get("content") or ""),
            metadata=dict(metadata) if isinstance(metadata, dict) else {},
            timestamp=float(data.get("timestamp") or 0.0),
            state=str(data.get("state") or "prepared"),
            gateway_payload=(
                dict(gateway_payload) if isinstance(gateway_payload, dict) else None
            ),
            submission=dict(submission) if isinstance(submission, dict) else None,
            progress_handle=str(data.get("progress_handle") or ""),
            created_at=float(data.get("created_at") or 0.0),
            updated_at=float(data.get("updated_at") or 0.0),
            processing_attempts=max(0, int(data.get("processing_attempts") or 0)),
            next_attempt_at=max(0.0, float(data.get("next_attempt_at") or 0.0)),
            claim_owner=str(data.get("claim_owner") or "").strip(),
            claim_epoch=max(0, int(data.get("claim_epoch") or 0)),
            claim_expires_at=max(0.0, float(data.get("claim_expires_at") or 0.0)),
            auth_expired=data.get("auth_expired") is True,
            retry_notice_sent=data.get("retry_notice_sent") is True,
        )


# LLM: Submission handling returns only the next typed ingress state and optional provider handle;
# the worker owns the CAS and never lets channel callbacks mutate durable state directly.
# 类用途: 表示 Gateway 已响应后，控制回复已完成或普通消息已创建占位的推进结果。
@dataclass(frozen=True)
class GatewayIngressAdvance:
    state: str
    progress_handle: str = ""
    gateway_payload: dict[str, object] | None = None

    # LLM: Only worker-recognized post-submission transitions are accepted.
    # 函数用途: 防止回调跳过 watcher 移交或写入未知状态。
    def __post_init__(self) -> None:
        if self.state not in {"placeholder_ready", "completed", "payload_ready", INGRESS_STOP_REPLY_PENDING}:
            raise ValueError(f"invalid gateway ingress advance state: {self.state}")
        if (self.state == "payload_ready") != (isinstance(self.gateway_payload, dict)):
            raise ValueError("invalid gateway ingress continuation")


# LLM: Canonicalization is a strict JSON round trip so digest equality means byte-equivalent
# structured input, independent of dictionary insertion order.
# 函数用途: 生成用于防重复和冲突隔离的规范入站正文。
def canonical_ingress_payload(
    *,
    channel: str,
    user_id: str,
    conversation_id: str,
    provider_message_id: str,
    content: str,
    metadata: dict[str, object],
) -> dict[str, object]:
    payload = {
        "channel": str(channel or "").strip(),
        "user_id": str(user_id or "").strip(),
        "conversation_id": str(conversation_id or "").strip(),
        "provider_message_id": str(provider_message_id or "").strip(),
        "content": str(content or ""),
        "metadata": metadata,
    }
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    decoded = json.loads(encoded)
    if not isinstance(decoded, dict):  # pragma: no cover - JSON object built above.
        raise ValueError("canonical gateway ingress payload must be an object")
    return decoded


# LLM: The digest algorithm and compact JSON encoding are stable protocol details shared by
# duplicate detection and quarantine evidence.
# 函数用途: 计算规范入站正文的稳定 SHA-256 摘要。
def canonical_payload_digest(payload: dict[str, object]) -> str:
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


# LLM: 唯一的入站身份算法；落盘记录名与只读时间线按通道+平台消息编号定位同一记录，不得各自复制公式。
# 函数用途: 计算一条平台消息的稳定入站记录编号。
def gateway_ingress_id(channel: str, provider_message_id: str) -> str:
    anchor = json.dumps(
        [str(channel or "").strip(), str(provider_message_id or "").strip()],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(anchor.encode("utf-8")).hexdigest()


# LLM: One provider message has one stable adapter identity. User/conversation/content stay in the
# canonical digest so a replay with changed authenticated facts is quarantined under that identity.
# 函数用途: 从可信通道消息字段创建首次落盘的 prepared 记录。
def build_gateway_ingress_record(
    *,
    channel: str,
    user_id: str,
    conversation_id: str,
    provider_message_id: str,
    content: str,
    metadata: dict[str, object],
    timestamp: float,
    now: float | None = None,
    state: str = "prepared",
) -> GatewayIngressRecord:
    normalized_channel = str(channel or "").strip()
    normalized_message_id = str(provider_message_id or "").strip()
    ingress_id = gateway_ingress_id(normalized_channel, normalized_message_id)
    canonical = canonical_ingress_payload(
        channel=normalized_channel,
        user_id=user_id,
        conversation_id=conversation_id,
        provider_message_id=normalized_message_id,
        content=content,
        metadata=metadata,
    )
    created_at = time.time() if now is None else float(now)
    canonical_metadata = canonical.get("metadata")
    return GatewayIngressRecord(
        ingress_id=ingress_id,
        channel=normalized_channel,
        user_id=str(canonical.get("user_id") or ""),
        conversation_id=str(canonical.get("conversation_id") or ""),
        provider_message_id=normalized_message_id,
        canonical_payload_digest=canonical_payload_digest(canonical),
        content=str(canonical.get("content") or ""),
        metadata=(
            dict(canonical_metadata) if isinstance(canonical_metadata, dict) else {}
        ),
        timestamp=float(timestamp or 0.0),
        state=state,
        created_at=created_at,
        updated_at=created_at,
    )


# LLM: The store is the adapter ingress authority. Same-id/same-body returns the existing record;
# same-id/different-body never overwrites it and writes separate quarantine evidence.
# 类用途: 原子保存入站记录、执行 CAS 推进并保留冲突隔离证据，供进程重启恢复。
class GatewayIngressStore:
    # LLM: 索引与扫描位置只属于当前 spool，不复用其它根的缓存。
    # 函数用途: 初始化规范存储、投影和有界维护运行态。
    def __init__(self, root: Path | None) -> None:
        self.root = Path(root).expanduser() if root is not None else None
        self._volatile_records: dict[str, GatewayIngressRecord] = {}
        self._volatile_quarantine: list[dict[str, object]] = []
        self._lock = threading.RLock()
        self._scan_lock = threading.Lock()
        self._native_directory_stamps: dict[str, str] = {}
        self._index: IngressIndex | None = None
        self._kept_idx: KeptIngressIndex | None = None
        self._kept_symlink_checked = False
        self._index_storage_due_at = time.monotonic() + random.uniform(60.0, 75.0)
        self.audit_slice_ms = DEFAULT_RETENTION_SCAN_SLICE_MS
        self._audit_due_at = time.monotonic() + _DRIFT_AUDIT_INTERVAL_SECONDS + random.uniform(0, 60)
        self._audit_cursors = {False: "", True: ""}
        self._discovery_cursor = ""
        self._unknown_records: list[str] = []
        self._discovery_due_at: dict[str, float] = {}
        self._external_records_scan = False
        self._intent_cursor = ""
        self._scans: dict[str, object] = {}
        self._scan_stamps: dict[str, str] = {}

    @property
    def durable(self) -> bool:
        return self.root is not None

    # LLM: 首写者拥有消息身份；规范文件、intent 与投影在同一路径锁内发布，冲突证据在锁外另存。
    # 函数用途: 首次登记消息；完全相同的重放复用原记录，正文或路由变化则隔离。
    def put_if_absent(
        self,
        record: GatewayIngressRecord,
        *,
        auth_limits: tuple[int, int] | None = None,
        replay_only: bool = False,
    ) -> tuple[GatewayIngressRecord | None, bool, bool]:
        awaiting_auth = record.state == INGRESS_PENDING_AUTH
        if awaiting_auth and (not self.durable or auth_limits is None):
            raise ValueError("pending authentication requires a durable ingress store and capacity limits")
        conflict: tuple[GatewayIngressRecord, GatewayIngressRecord] | None = None
        if self.root is None:
            with self._lock:
                current = self._volatile_records.get(record.ingress_id)
                if current is None:
                    if replay_only:
                        return None, False, False
                    self._volatile_records[record.ingress_id] = record
                    return record, True, False
                if not _same_ingress_body(current, record):
                    conflict = (current, record)
                else:
                    return current, False, False
        else:
            kept_ctx = self._resolve_kept(create=not replay_only)
            if kept_ctx is not None:
                from ..user_space import kept_files

                gw_root, kidx = kept_ctx
                if kidx is None:
                    return None, False, False
                path = self._record_path(record.ingress_id)
                if replay_only and not kept_files.exists(path):
                    return None, False, False
                with locked_json_path(path), kept_files.transaction(gw_root, scope="gateway", durable=True) as conn:
                    current = self._read_kept_record_or_raise(path)
                    if current is None:
                        if replay_only:
                            return None, False, False
                        if awaiting_auth:
                            assert auth_limits is not None
                            if not kidx.reserve_auth_in_tx(conn, record, auth_limits):
                                return None, False, False
                        self._write_kept_indexed_in_tx(conn, kidx, path, record)
                        return record, True, False
                    if not _same_ingress_body(current, record):
                        conflict = (current, record)
                    else:
                        now = time.time()
                        if _pending_auth_expired(current, now):
                            terminal = replace(current, state="completed", updated_at=now, auth_expired=True)
                            self._write_kept_indexed_in_tx(conn, kidx, path, terminal)
                            return terminal, False, False
                        return current, False, False
            else:
                self._ensure_dirs()
                path = self._record_path(record.ingress_id)
                if replay_only and not path.exists():
                    return None, False, False
                with locked_json_path(path):
                    current = self._read_record(path) if path.exists() else None
                    if path.exists() and current is None:
                        raise RuntimeError("gateway ingress record is unreadable")
                    if current is None:
                        if replay_only:
                            return None, False, False
                        if awaiting_auth:
                            assert self._index is not None and auth_limits is not None
                            if not self._index.reserve_auth(record, auth_limits):
                                return None, False, False
                        self._write_indexed(path, record, intent_reserved=awaiting_auth)
                        return record, True, False
                    if not _same_ingress_body(current, record):
                        conflict = (current, record)
                    else:
                        now = time.time()
                        if _pending_auth_expired(current, now):
                            return self._complete_auth_expiry(path, current, now), False, False
                        if awaiting_auth or current.state == INGRESS_PENDING_AUTH or current.auth_expired:
                            assert self._index is not None
                            if self._index.auth_projection_needs_sync(
                                current.ingress_id, awaiting_auth=current.state == INGRESS_PENDING_AUTH,
                            ):
                                _sync_ingress_directory(path.parent)
                                self._index.settle(current.ingress_id, current)
                        return current, False, False
        assert conflict is not None
        self._quarantine_conflict(*conflict)
        return conflict[0], False, True

    def pending_auth(self, channel: str, user_id: str, *, limit: int) -> list[GatewayIngressRecord]:
        kept_ctx = self._resolve_kept(create=False)
        if kept_ctx is not None:
            _gw_root, kidx = kept_ctx
            if kidx is None:
                return []
            now = time.time()
            rows = kidx.auth_keys(channel, user_id, cutoff=now - _TERMINAL_RETENTION_SECONDS, limit=limit)
            records = (self._decode_record_bytes(raw, key) for key, raw in rows)
            return [
                record
                for record in records
                if record is not None
                and record.state == INGRESS_PENDING_AUTH
                and (record.channel, record.user_id) == (channel, user_id)
                and not _pending_auth_expired(record, now)
            ]
        self._ensure_dirs()
        assert self._index is not None
        now = time.time()
        keys = self._index.auth_keys(channel, user_id, cutoff=now - _TERMINAL_RETENTION_SECONDS, limit=limit)
        records = (self._read_record(self._record_path(key)) for key in keys)
        return [record for record in records if record is not None and record.state == INGRESS_PENDING_AUTH
                and (record.channel, record.user_id) == (channel, user_id) and not _pending_auth_expired(record, now)]

    def pending_auth_users(self, channel: str, *, limit: int) -> list[str]:
        kept_ctx = self._resolve_kept(create=False)
        if kept_ctx is not None:
            _gw_root, kidx = kept_ctx
            return [] if kidx is None else kidx.auth_users(channel, limit=limit)
        self._ensure_dirs()
        assert self._index is not None
        return self._index.auth_users(channel, limit=limit)

    def confirm_pending_auth(self, record: GatewayIngressRecord) -> bool:
        kept_ctx = self._resolve_kept(create=False)
        if kept_ctx is not None:
            _gw_root, kidx = kept_ctx
            if kidx is None or record.state != INGRESS_PENDING_AUTH:
                return False
            current = self._read_record(self._record_path(record.ingress_id))
            return current == record and not _pending_auth_expired(record, time.time())
        self._ensure_dirs()
        return (record.state == INGRESS_PENDING_AUTH and self._project_id(record.ingress_id) == record
                and not _pending_auth_expired(record, time.time()))

    def release_pending_auth(self, record: GatewayIngressRecord, owner_metadata: dict[str, object]) -> bool:
        if record.state != INGRESS_PENDING_AUTH:
            return False
        if (set(owner_metadata) != {REQUEST_OWNER_KEY, "owner_id"} or not frozen_request_owner(owner_metadata)
                or not isinstance(owner_metadata["owner_id"], str) or not owner_metadata["owner_id"]):
            raise ValueError("invalid authenticated ingress owner fields")
        metadata = dict(record.metadata) | owner_metadata
        return self.compare_and_swap(record, replace(record, state="prepared", metadata=metadata,
            canonical_payload_digest=_body_digest(record, metadata), updated_at=time.time()))

    # LLM: 持原路径锁核对完整前像；规范状态先发布，查找投影错误留下可重放 intent。
    # 函数用途: 用比较并交换持久推进一条入站记录，避免旧 worker 覆盖恢复后的新状态。
    def compare_and_swap(
        self,
        expected: GatewayIngressRecord,
        replacement: GatewayIngressRecord,
    ) -> bool:
        _ensure_same_ingress_identity(expected, replacement)
        if self.root is None:
            with self._lock:
                current = self._volatile_records.get(expected.ingress_id)
                if current != expected:
                    return False
                self._volatile_records[expected.ingress_id] = replacement
                return True
        kept_ctx = self._resolve_kept(create=True)
        if kept_ctx is not None:
            from ..user_space import kept_files

            gw_root, kidx = kept_ctx
            assert kidx is not None
            path = self._record_path(expected.ingress_id)
            with locked_json_path(path), kept_files.transaction(gw_root, scope="gateway", durable=True) as conn:
                current = self._read_kept_record_or_raise(path)
                if current != expected:
                    return False
                if current.state == INGRESS_PENDING_AUTH and replacement.state == "prepared":
                    now = time.time()
                    if _pending_auth_expired(current, now):
                        terminal = replace(current, state="completed", updated_at=now, auth_expired=True)
                        self._write_kept_indexed_in_tx(conn, kidx, path, terminal)
                        return False
                self._write_kept_indexed_in_tx(conn, kidx, path, replacement)
                return True
        self._ensure_dirs()
        path = self._record_path(expected.ingress_id)
        with locked_json_path(path):
            current = self._read_record(path) if path.exists() else None
            if path.exists() and current is None:
                raise RuntimeError("gateway ingress record is unreadable")
            if current != expected:
                return False
            if current.state == INGRESS_PENDING_AUTH and replacement.state == "prepared":
                now = time.time()
                if _pending_auth_expired(current, now):
                    self._complete_auth_expiry(path, current, now)
                    return False
            self._write_indexed(path, replacement)
            return True

    # LLM: 原跨进程 CAS 持续保护 owner/epoch，过期接管只能增加 epoch；锁内不执行运输回调。
    #   ahead 是不碰外面就已经做完的下一步：核对的仍是 observed，核对过了，领取和这一步写在同一笔里。
    # 函数用途: 为一次外部 IO 阶段领取跨进程租约，返回带 owner/epoch/expiry 的权威快照。
    def claim(
        self,
        observed: GatewayIngressRecord,
        *,
        owner: str,
        now: float,
        ttl: float,
        ahead: GatewayIngressRecord | None = None,
    ) -> GatewayIngressRecord | None:
        normalized_owner = str(owner or "").strip()
        if not normalized_owner:
            raise ValueError("gateway ingress claim owner is required")
        ahead = observed if ahead is None else ahead
        _ensure_same_ingress_identity(observed, ahead)
        expires_at = float(now) + max(1.0, float(ttl))
        if self.root is None:
            with self._lock:
                current = self._volatile_records.get(observed.ingress_id)
                if current != observed or current.state in _NON_DISPATCHABLE_STATES:
                    return None
                if current.claim_owner and current.claim_expires_at > now:
                    return None
                claimed = replace(
                    ahead,
                    claim_owner=normalized_owner,
                    claim_epoch=current.claim_epoch + 1,
                    claim_expires_at=expires_at,
                )
                self._volatile_records[current.ingress_id] = claimed
                return claimed
        kept_ctx = self._resolve_kept(create=True)
        if kept_ctx is not None:
            from ..user_space import kept_files

            gw_root, kidx = kept_ctx
            assert kidx is not None
            path = self._record_path(observed.ingress_id)
            with locked_json_path(path), kept_files.transaction(gw_root, scope="gateway", durable=True) as conn:
                current = self._read_record(path)
                if current != observed or current is None or current.state in _NON_DISPATCHABLE_STATES:
                    return None
                if current.claim_owner and current.claim_expires_at > now:
                    return None
                claimed = replace(
                    ahead,
                    claim_owner=normalized_owner,
                    claim_epoch=current.claim_epoch + 1,
                    claim_expires_at=expires_at,
                )
                self._write_kept_indexed_in_tx(conn, kidx, path, claimed)
                return claimed
        self._ensure_dirs()
        path = self._record_path(observed.ingress_id)
        with locked_json_path(path):
            current = self._read_record(path) if path.exists() else None
            if current != observed or current is None or current.state in _NON_DISPATCHABLE_STATES:
                return None
            if current.claim_owner and current.claim_expires_at > now:
                return None
            claimed = replace(
                ahead,
                claim_owner=normalized_owner,
                claim_epoch=current.claim_epoch + 1,
                claim_expires_at=expires_at,
            )
            self._write_indexed(path, claimed)
            return claimed

    # LLM: 只有原 owner/epoch 的完整规范前像可提交，释放清空 owner/expiry 但保留 epoch 历史。
    #   同一个 worker 接着做下一步时不释放，租期改到 hold_until：放掉再领一次只是多写一笔，中间也没有别人该插进来。
    # 函数用途: 提交当前租约阶段的结果；租约被接管时拒绝旧 worker 写回。
    def commit_claim(
        self,
        expected: GatewayIngressRecord,
        replacement: GatewayIngressRecord,
        *,
        owner: str,
        epoch: int,
        release: bool = True,
        hold_until: float = 0.0,
    ) -> GatewayIngressRecord | None:
        _ensure_same_ingress_identity(expected, replacement)
        if expected.claim_owner != owner or expected.claim_epoch != int(epoch):
            return None
        committed = replace(
            replacement,
            claim_owner="" if release else owner,
            claim_epoch=int(epoch),
            claim_expires_at=0.0 if release else hold_until or expected.claim_expires_at,
        )
        if self.root is None:
            with self._lock:
                current = self._volatile_records.get(expected.ingress_id)
                if current != expected:
                    return None
                self._volatile_records[expected.ingress_id] = committed
                return committed
        kept_ctx = self._resolve_kept(create=True)
        if kept_ctx is not None:
            from ..user_space import kept_files

            gw_root, kidx = kept_ctx
            assert kidx is not None
            path = self._record_path(expected.ingress_id)
            with locked_json_path(path), kept_files.transaction(gw_root, scope="gateway", durable=True) as conn:
                current = self._read_record(path)
                if current != expected:
                    return None
                self._write_kept_indexed_in_tx(conn, kidx, path, committed)
                return committed
        self._ensure_dirs()
        path = self._record_path(expected.ingress_id)
        with locked_json_path(path):
            current = self._read_record(path) if path.exists() else None
            if current != expected:
                return None
            self._write_indexed(path, committed)
            return committed

    # LLM: A WAIT result releases only the matching epoch; a newer claimant cannot be cleared by a
    # stale worker.
    # 函数用途: 当前阶段没有状态变化时释放租约，供下一个轮询周期继续。
    def release_claim(
        self,
        record: GatewayIngressRecord,
        *,
        owner: str,
        epoch: int,
    ) -> GatewayIngressRecord | None:
        return self.commit_claim(
            record,
            record,
            owner=owner,
            epoch=epoch,
            release=True,
        )

    # LLM: Retry backoff is also a same-epoch commit, so a timed-out worker cannot defer a record
    # already reclaimed and advanced elsewhere.
    # 函数用途: 当前租约的外部 IO 失败后写退避并释放租约。
    def defer_claimed(
        self,
        record: GatewayIngressRecord,
        *,
        owner: str,
        epoch: int,
        retry_notice_sent: bool = False,
    ) -> GatewayIngressRecord | None:
        attempts = record.processing_attempts + 1
        delay = min(60.0, max(1.0, 2.0 ** min(attempts - 1, 6)))
        now = time.time()
        return self.commit_claim(
            record,
            replace(
                record,
                processing_attempts=attempts,
                retry_notice_sent=record.retry_notice_sent or retry_notice_sent,
                next_attempt_at=now + delay,
                updated_at=now,
            ),
            owner=owner,
            epoch=epoch,
            release=True,
        )


    # LLM: 非完成态合同不含退避判断；只核一批索引候选，绝不调用全量诊断 records。
    # 函数用途: 返回按创建时间排序的有界未完成规范记录。
    def pending(
        self, *, limit: int = 128, after: tuple[float, str] | None = None,
    ) -> list[GatewayIngressRecord]:
        return self.pending_page(limit=limit, after=after)[0]

    def pending_page(
        self, *, limit: int = 128, after: tuple[float, str] | None = None,
    ) -> tuple[list[GatewayIngressRecord], tuple[float, str] | None]:
        if not 1 <= limit <= 128:
            raise ValueError("ingress pending limit must be between 1 and 128")
        if self.root is None:
            with self._lock:
                rows = sorted((r for r in self._volatile_records.values() if r.state not in _NON_DISPATCHABLE_STATES
                               and (after is None or (r.created_at, r.ingress_id) > after)),
                              key=lambda r: (r.created_at, r.ingress_id))[:limit]
                return rows, (rows[-1].created_at, rows[-1].ingress_id) if len(rows) == limit else None
        kept_ctx = self._resolve_kept(create=False)
        if kept_ctx is not None:
            _gw_root, kidx = kept_ctx
            if kidx is None:
                return [], None
            raw_rows, next_after = kidx.pending_rows(limit=limit, after=after)
            records = (self._decode_record_bytes(raw, key) for key, raw in raw_rows)
            page = [record for record in records if record is not None and record.state not in _NON_DISPATCHABLE_STATES]
            return page, next_after
        keys = IngressIndex.pending_keys(self.root / "ingress" / "index.sqlite3", limit=limit, after=after)
        records = (self._read_record(self._record_path(key)) for _, key in keys)
        page = [record for record in records if record is not None and record.state not in _NON_DISPATCHABLE_STATES]
        return page, keys[-1] if len(keys) == limit else None

    # LLM: 只有库里的记录才翻得了页；内存里的随进程一起没了，旧布局照旧等租约到期。
    # 函数用途: 从续点往后取一页还没到点的记录（认领着的、退避着的）。
    def waiting_page(
        self, after: tuple[float, float, str],
    ) -> tuple[list[GatewayIngressRecord], tuple[float, float, str] | None]:
        kept_ctx = None if self.root is None else self._resolve_kept(create=False)
        if kept_ctx is None or kept_ctx[1] is None:
            return [], None
        rows, next_after = kept_ctx[1].waiting_rows(after=after)
        records = (self._decode_record_bytes(raw, key) for key, raw in rows)
        return [record for record in records if record is not None], next_after

    # LLM: 调度使用独立 due 部分索引，前一批退避或有效租约不能饿死后面的活跃行。
    # 函数用途: 返回当前可尝试推进的有界候选，执行前仍走原 claim CAS。
    def due(self, now: float) -> list[GatewayIngressRecord]:
        return self._candidates("due", now=now)

    def due_lane_heads(self, now: float, *, urgent: bool, limit: int) -> list[GatewayIngressRecord]:
        if self.root is None:
            with self._lock:
                heads = {}
                rows = sorted(self._volatile_records.values(), key=lambda row: (row.created_at, row.ingress_id))
                for row in rows:
                    if row.state not in _NON_DISPATCHABLE_STATES:
                        scope, priority = ingress_lane(row)
                        # 按先后走：轮到普通消息时停止车道已经有人，说明有更早的停止还没交出去，这条先等着。
                        if priority or stop_lane_of(scope) not in heads:
                            heads.setdefault(scope, row)
                return sorted((item for scope, item in heads.items()
                               if ingress_lane(item)[1] == urgent and ingress_due_at(item) <= now),
                              key=lambda item: (ingress_due_at(item), item.ingress_id))[:limit]
        kept_ctx = self._resolve_kept(create=False)
        if kept_ctx is not None:
            _gw_root, kidx = kept_ctx
            if kidx is None:
                return []
            raw_rows = kidx.lane_head_rows(now=now, urgent=urgent, limit=limit)
            rows = (self._decode_record_bytes(raw, key) for key, raw in raw_rows)
            return [
                row
                for row in rows
                if row is not None
                and row.state not in _NON_DISPATCHABLE_STATES
                and ingress_due_at(row) <= now
                and ingress_lane(row)[1] == urgent
            ]
        self._ensure_dirs()
        assert self._index is not None
        keys = self._index.lane_heads(now=now, urgent=urgent, limit=limit)
        rows = (self._read_record(self._record_path(key)) for key in keys)
        return [row for row in rows if row is not None and row.state not in _NON_DISPATCHABLE_STATES
                and ingress_due_at(row) <= now and ingress_lane(row)[1] == urgent]

    # LLM: 每条候选重新核读规范 JSON；索引过时只能降低本轮数量，不能授权外部 IO。
    # 函数用途: 从部分索引查询并核验活跃状态。
    def _candidates(self, kind: str, *, now: float = 0.0) -> list[GatewayIngressRecord]:
        if self.root is None:
            with self._lock:
                rows = sorted((r for r in self._volatile_records.values() if r.state not in _NON_DISPATCHABLE_STATES),
                              key=lambda r: (r.created_at, r.ingress_id))
                if kind == "due":
                    rows = [r for r in rows if r.next_attempt_at <= now
                            and (not r.claim_owner or r.claim_expires_at <= now)]
                return rows[:128]
        kept_ctx = self._resolve_kept(create=False)
        if kept_ctx is not None:
            _gw_root, kidx = kept_ctx
            if kidx is None:
                return []
            result = []
            for ingress_id, raw in kidx.candidate_rows(kind, now=now):
                if not raw:
                    continue
                record = self._decode_record_bytes(raw, ingress_id)
                if record is not None and record.state not in _NON_DISPATCHABLE_STATES:
                    if kind != "due" or (
                        record.next_attempt_at <= now and (not record.claim_owner or record.claim_expires_at <= now)
                    ):
                        result.append(record)
            return result
        self._ensure_dirs()
        assert self._index is not None
        result = []
        for ingress_id in self._index.candidates(kind, now=now):
            record = self._read_record(self._record_path(ingress_id))
            if record is not None and record.state not in _NON_DISPATCHABLE_STATES:
                if kind != "due" or (record.next_attempt_at <= now
                        and (not record.claim_owner or record.claim_expires_at <= now)):
                    result.append(record)
        return result

    # LLM: Records include terminal idempotency receipts so duplicate callbacks remain suppressed
    # across restarts until bounded retention pruning.
    # 函数用途: 返回所有有效入站记录，供恢复、测试和诊断读取。
    def records(self) -> list[GatewayIngressRecord]:
        if self.root is None:
            with self._lock:
                records = list(self._volatile_records.values())
        else:
            kept_ctx = self._resolve_kept(create=False)
            if kept_ctx is not None:
                from ..user_space import kept_files

                _gw_root, kidx = kept_ctx
                if kidx is None:
                    return []
                rec_dir = self.root / "ingress" / "records"
                records = [
                    record
                    for name in kept_files.listing(rec_dir, "*.json")
                    if (record := self._read_record(rec_dir / name)) is not None
                ]
            else:
                self._ensure_dirs()
                records = [
                    record
                    for path in sorted((self.root / "ingress" / "records").glob("*.json"))
                    if (record := self._read_record(path)) is not None
                ]
        return sorted(records, key=lambda item: (item.created_at, item.ingress_id))

    # LLM: Conflict evidence is a separate projection and cannot become executable ingress state.
    # 函数用途: 返回 same-id/different-body 的隔离记录，便于定向测试和运维诊断。
    def quarantine_records(self) -> list[dict[str, object]]:
        if self.root is None:
            with self._lock:
                return [dict(item) for item in self._volatile_quarantine]
        kept_ctx = self._resolve_kept(create=False)
        if kept_ctx is not None:
            from ..user_space import kept_files

            _gw_root, kidx = kept_ctx
            if kidx is None:
                return []
            quar_dir = self.root / "ingress" / "quarantine"
            rows: list[dict[str, object]] = []
            for name in kept_files.listing(quar_dir, "*.json"):
                try:
                    payload = json.loads(kept_files.read(quar_dir / name).decode("utf-8"))
                except (OSError, json.JSONDecodeError, UnicodeDecodeError):  # keep: unreadable quarantine diagnostic row is skipped without hiding readable ones
                    continue
                if isinstance(payload, dict):
                    rows.append(payload)
            return rows
        self._ensure_dirs()
        rows = []
        for path in sorted((self.root / "ingress" / "quarantine").glob("*.json")):
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError, UnicodeDecodeError):
                continue
            if isinstance(payload, dict):
                rows.append(payload)
        return rows

    # 固定批次回收，状态和保留期以原路径锁内读取的规范记录为准。
    def prune_terminal_records(self, *, now: float | None = None) -> None:
        if self.root is None:
            return
        current_time = time.time() if now is None else float(now)
        cutoff = current_time - _TERMINAL_RETENTION_SECONDS
        kept_ctx = self._resolve_kept(create=False)
        if kept_ctx is not None:
            from ..user_space import kept_files

            gw_root, kidx = kept_ctx
            if kidx is None:
                return
            for ingress_id, _raw in kidx.candidate_rows("expires", now=current_time):
                path = self._record_path(ingress_id)
                with locked_json_path(path), kept_files.transaction(gw_root, scope="gateway", durable=False) as conn:
                    exists = kept_files.exists(path)
                    record = self._read_record(path) if exists else None
                    retired = False
                    if record is not None and record.state == "completed" and record.updated_at < cutoff:
                        retired = kept_files.remove(path, missing_ok=True, durable=False)
                        exists, record = False, None
                    if not exists or record is not None:
                        kidx.settle_in_tx(conn, ingress_id, record, update_token=retired)
            for ingress_id in kidx.expired_auth_keys(cutoff):
                path = self._record_path(ingress_id)
                try:
                    with locked_json_path(path), kept_files.transaction(gw_root, scope="gateway", durable=True) as conn:
                        record = self._read_record(path)
                        if record is not None and _pending_auth_expired(record, current_time):
                            terminal = replace(record, state="completed", updated_at=current_time, auth_expired=True)
                            self._write_kept_indexed_in_tx(conn, kidx, path, terminal)
                        elif not kept_files.exists(path):
                            kidx.settle_in_tx(conn, ingress_id, None, update_token=False)
                except (OSError, ValueError) as exc:  # keep: unreadable or busy pending-auth row stays preserved for next prune pass
                    _LOGGER.warning("cannot expire pending gateway ingress id=%r error=%s", ingress_id, exc)
            for name in kidx.quarantine_expired(current_time):
                if re.fullmatch(r"[0-9a-f]{64}-[0-9a-f]{16}\.json", name) is None:
                    raise ValueError("invalid ingress quarantine projection key")
                path = self.root / "ingress" / "quarantine" / name
                with locked_json_path(path), kept_files.transaction(gw_root, scope="gateway", durable=False) as conn:
                    try:
                        st = kept_files.stat(path)
                    except FileNotFoundError:  # absent: quarantine row already removed
                        kidx.quarantine_drop_in_tx(conn, name, update_token=False)
                    else:
                        mtime_s = st.st_mtime_ns / 1_000_000_000.0
                        if mtime_s < cutoff:
                            retired = kept_files.remove(path, missing_ok=True, durable=False)
                            kidx.quarantine_drop_in_tx(conn, name, update_token=retired)
                        else:
                            kidx.quarantine_put_in_tx(conn, name, mtime_s + _TERMINAL_RETENTION_SECONDS, update_token=False)
            return
        self._ensure_dirs()
        assert self._index is not None
        for ingress_id in self._index.candidates("expires", now=current_time):
            path = self._record_path(ingress_id)
            with locked_json_path(path):
                record = self._read_record(path) if path.exists() else None
                if record is not None and record.state == "completed" and record.updated_at < cutoff:
                    self._index.begin(ingress_id)
                    path.unlink(missing_ok=True)
                    _sync_ingress_directory(path.parent)
                    record = None
                self._index.settle(ingress_id, record, unreadable=path.exists() and record is None, check=True)
        for ingress_id in self._index.expired_auth_keys(cutoff):
            try:
                self._project_id(ingress_id, expire_auth_at=current_time)
            except (OSError, ValueError) as exc:
                _LOGGER.warning("cannot expire pending gateway ingress id=%r error=%s", ingress_id, exc)
        for name in self._index.quarantine_expired(current_time):
            if re.fullmatch(r"[0-9a-f]{64}-[0-9a-f]{16}\.json", name) is None:
                raise ValueError("invalid ingress quarantine projection key")
            path = self.root / "ingress" / "quarantine" / name
            with locked_json_path(path):
                try:
                    if path.exists() and path.stat().st_mtime < cutoff:
                        path.unlink(missing_ok=True)
                    if not path.exists():
                        self._index.quarantine_drop(name)
                    else:
                        self._index.quarantine_put(name, path.stat().st_mtime + _TERMINAL_RETENTION_SECONDS)
                except OSError as exc:
                    _LOGGER.warning("cannot prune ingress quarantine path=%s error=%s", path, exc)

    def maintenance(self) -> None:
        if self.root is None:
            return
        kept_ctx = self._resolve_kept(create=False)
        if kept_ctx is not None:
            return
        self._ensure_dirs()
        with self._scan_lock:
            self._repair_intents()
            now = time.monotonic()
            audit_due = now >= self._audit_due_at
            if audit_due:
                self._audit_due_at = now + _DRIFT_AUDIT_INTERVAL_SECONDS + random.uniform(0, 60)
                self._audit_projection(auth=False, limit=128)
                self._audit_projection(auth=True, limit=32)
            try:
                skipped_records = not self._scan_batch("records")
                self._scan_batch("quarantine")
                if audit_due and skipped_records:
                    self._sample_unknown_records()
            except BaseException:
                self.close()
                raise
            now = time.monotonic()
            if now < self._index_storage_due_at:
                return
            self._index_storage_due_at = now + random.uniform(60.0, 75.0)
            path = self._index.path
        _maintain_delivery_projection(path)

    # LLM: 原生发现每页已经关闭；兼容旧调用方的close不清持久cookie或恢复责任。投影写连接复用（预算写连接缓存）
    #   会让索引库在 close 后仍占一个描述符；close 退休本库的空闲缓存写连接（借出中的由借用者归还时关闭），
    #   重新打开时按需再建，不改变持久位置或恢复责任。
    # 函数用途: 清理运行态提示并释放本库缓存的写连接，重启仍从持久位置继续。
    def close(self) -> None:
        with self._lock:
            self._scans.clear()
            self._scan_stamps.clear()
        if self._index is not None:
            from ..io.sqlite_pool import discard_budgeted_writer

            discard_budgeted_writer(self._index.path)

    # LLM: 单批最多128个真实目录项；内核cookie与本轮inode落盘，目录增删不重置尚未完成的旧积压。
    # 函数用途: 关闭每页目录句柄并提交可重启的发现位置，只有EOF才确认本轮迁移完成。
    def _scan_batch(self, kind: str) -> bool:
        assert self.root is not None and self._index is not None
        directory = self.root / "ingress" / kind
        stamp = self._directory_stamp(directory)
        key = f"dir_{kind}"
        value = directory.stat()
        identity = f"{value.st_dev}:{value.st_ino}"
        cookie = self._index.get(f"cookie_{kind}")
        if self._index.get(f"identity_{kind}") != identity:
            cookie = ""
        fully_discovered = (
            self._index.get("legacy") != "1" and self._index.get("correlation_legacy") != "1"
            and self._index.get("auth_coverage") == "1"
        )
        now = time.monotonic()
        if fully_discovered and now < self._discovery_due_at.get(kind, 0.0):
            return False
        if not cookie:
            with self._lock:
                native_stamp = self._native_directory_stamps.get(kind)
            # 已知写入不启动连续扫库，间隔抽查仍可发现与写入重叠的外部文件。
            if fully_discovered and stamp in (native_stamp, self._index.get(key)):
                return False
            if kind == "records":
                # 看到本进程未发布的改动时，允许核对被外部工具恢复的规范记录。
                self._external_records_scan = native_stamp is not None and stamp != native_stamp
            self._index.set(f"pass_stamp_{kind}", stamp)
        names, position, complete = directory_page(directory, cookie)
        confirmed = self._index.confirmed_terminal_ids(
            [name[:-5] for name in names if re.fullmatch(r"[0-9a-f]{64}\.json", name)]
        ) if kind == "records" and fully_discovered and not self._external_records_scan else set()
        for name in names:
            if name[:-5] in confirmed:
                continue
            path = directory / name
            try:
                regular = stat.S_ISREG(path.lstat().st_mode)
            except FileNotFoundError:
                continue
            if not name.endswith(".json") or not regular:
                continue
            if kind == "records":
                if re.fullmatch(r"[0-9a-f]{64}\.json", name):
                    self._project_id(path.stem)
            else:
                if re.fullmatch(r"[0-9a-f]{64}-[0-9a-f]{16}\.json", name):
                    with locked_json_path(path):
                        try:
                            current = path.lstat()
                        except FileNotFoundError:
                            continue
                        if stat.S_ISREG(current.st_mode):
                            self._index.quarantine_put(name, current.st_mtime + _TERMINAL_RETENTION_SECONDS)
        self._index.set(f"identity_{kind}", identity)
        self._index.set(f"cookie_{kind}", "" if complete else position)
        if complete:
            self._index.set(key, self._index.get(f"pass_stamp_{kind}", stamp))
            self._index.set(f"scan_after_{kind}", str(time.time() + 3600))
            if kind == "records":
                self._index.set("legacy", "0")
                self._index.set("correlation_legacy", "0")
                self._index.set("auth_coverage", "1")
        if fully_discovered:
            # 重启后本机 stamp 可能落后，持续发现每次仅一页，旧库回填仍逐拍推进。
            self._discovery_due_at[kind] = now + random.uniform(300.0, 360.0)
        return True

    def _sample_unknown_records(self) -> None:
        assert self.root is not None and self._index is not None
        directory = self.root / "ingress" / "records"
        # 一次只读一页目录；不论页里有多少已确认记录，都不重复打开规范文件。
        deadline = time.monotonic() + self.audit_slice_ms / 3000
        if not self._unknown_records:
            try:
                names, position, complete = directory_page(directory, self._discovery_cursor)
                ids = [name[:-5] for name in names if re.fullmatch(r"[0-9a-f]{64}\.json", name)]
                self._unknown_records = self._index.unprojected_ids(ids, deadline=deadline)
            except (BlockingIOError, FileNotFoundError):
                return
            self._discovery_cursor = "" if complete else position
        while self._unknown_records and time.monotonic() < deadline:
            ingress_id = self._unknown_records.pop()
            try:
                if stat.S_ISREG(self._record_path(ingress_id).lstat().st_mode):
                    self._project_id(ingress_id, deadline=deadline)
            except (BlockingIOError, FileNotFoundError):
                # 其他文件继续前进，这条在下一轮目录遍历时重试。
                continue

    # LLM: 目录戳仅决定是否需要发现新文件，绝不决定是否可执行消息。
    # 函数用途: 读取目录变化标记，不枚举文件。
    def _directory_stamp(self, directory: Path) -> str:
        value = directory.stat()
        return f"{value.st_dev}:{value.st_ino}:{value.st_mtime_ns}"

    def _repair_intents(self) -> None:
        assert self._index is not None
        limit = 128
        ids = self._index.audit_ids(intents=True, after=self._intent_cursor, limit=limit)
        if not ids and self._intent_cursor:
            ids = self._index.audit_ids(intents=True, limit=limit)
        for ingress_id in ids:
            self._project_id(ingress_id, repair_intent=True)
            self._intent_cursor = ingress_id
        # 已处理完的短页不需要维持位置，新产生的 intent 可在下一轮立即补结算。
        if len(ids) < limit:
            self._intent_cursor = ""

    def _audit_projection(self, *, auth: bool, limit: int) -> None:
        assert self._index is not None
        deadline = time.monotonic() + self.audit_slice_ms / 3000
        try:
            ids = self._index.audit_ids(auth=auth, after=self._audit_cursors[auth], limit=limit, deadline=deadline)
            confirmed = set() if auth else self._index.confirmed_terminal_ids(ids, deadline=deadline)
        except BlockingIOError:
            return
        for ingress_id in ids:
            if time.monotonic() >= deadline:
                return
            if ingress_id not in confirmed:
                try:
                    self._project_id(ingress_id, deadline=deadline)
                except BlockingIOError:
                    # 竞争中的记录留给下一轮，继续推进抽查游标。
                    pass
            self._audit_cursors[auth] = ingress_id
        if len(ids) < limit:
            self._audit_cursors[auth] = ""

    # 修复与写入共用规范路径锁，避免旧文件内容覆盖更新的投影。
    def _project_id(
        self, ingress_id: str, *, expire_auth_at: float | None = None, deadline: float | None = None,
        repair_intent: bool = False,
    ) -> GatewayIngressRecord | None:
        assert self._index is not None
        path = self._record_path(ingress_id)
        lock_options = {"blocking": False} if deadline is not None else {}
        with locked_json_path(path, **lock_options):
            exists = path.exists()
            record = self._read_record(path) if exists else None
            if expire_auth_at is not None and record is not None and _pending_auth_expired(record, expire_auth_at):
                return self._complete_auth_expiry(path, record, expire_auth_at)
            if (repair_intent and (record is not None or not exists)) or (
                record is not None and self._index.auth_projection_needs_sync(
                    ingress_id, awaiting_auth=record.state == INGRESS_PENDING_AUTH, deadline=deadline,
                )
            ):
                _sync_ingress_directory(path.parent)
            self._index.settle(ingress_id, record, unreadable=exists and record is None, check=True, deadline=deadline)
            return record

    def _complete_auth_expiry(self, path: Path, record: GatewayIngressRecord, now: float) -> GatewayIngressRecord:
        # 复用终态去重窗口，保留首条正文摘要，并在投影确认后释放认证容量。
        terminal = replace(record, state="completed", updated_at=now, auth_expired=True)
        self._write_indexed(path, terminal)
        return terminal

    # LLM: intent 先提交；规范文件与投影之间任何错误都留下可核读责任，不把异常当成未发布证明。
    # 函数用途: 在已持规范路径锁时发布单条状态及其索引。
    def _write_indexed(self, path: Path, record: GatewayIngressRecord, *, intent_reserved: bool = False) -> None:
        assert self._index is not None
        if not intent_reserved:
            self._index.begin(record.ingress_id)
        _write_private_json(path, record.to_dict())
        self._index.settle(record.ingress_id, record)
        self._note_native_directory_write("records", path.parent)

    def _note_native_directory_write(self, kind: str, directory: Path) -> None:
        # 已投影的本进程写入只作扫描提示，只有实际扫到 EOF 才更新持久覆盖。
        stamp = self._directory_stamp(directory)
        with self._lock:
            self._native_directory_stamps[kind] = stamp

    # LLM: 损坏记录和路径身份不符只记诊断并保留原文件，不把投影当作执行或删除许可。
    # 函数用途: 读取并校验单条入站记录，损坏时保留原文件供修复。
    @staticmethod
    def _stored_record(raw: bytes, expected_stem: str) -> GatewayIngressRecord | str:
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (ValueError, RecursionError) as exc:
            return "invalid_json:" + type(exc).__name__
        if not isinstance(payload, dict):
            return "expected_object"
        try:
            record = GatewayIngressRecord.from_dict(payload)
        except (ValueError, TypeError, KeyError, OverflowError, RecursionError) as exc:
            return "invalid_ingress_record:" + type(exc).__name__
        if record.ingress_id != expected_stem:
            return "canonical_key_mismatch"
        return record

    def _decode_record_bytes(self, raw: bytes, expected_stem: str) -> GatewayIngressRecord | None:
        record = self._stored_record(raw, expected_stem)
        if isinstance(record, str):
            _LOGGER.error("gateway ingress record unreadable id=%s reason=%s", expected_stem, record)
            return None
        return record

    def _read_kept_record_or_raise(self, path: Path) -> GatewayIngressRecord | None:
        from ..user_space import kept_files

        try:
            raw = kept_files.read(path)
        except FileNotFoundError:  # absent: ingress record row does not exist yet
            return None
        record = self._decode_record_bytes(raw, path.stem)
        if record is None:
            raise RuntimeError("gateway ingress record is unreadable")
        return record

    @staticmethod
    def _write_kept_indexed_in_tx(conn, kidx: KeptIngressIndex, path: Path, record: GatewayIngressRecord) -> None:
        from ..user_space import kept_files

        encoded = json.dumps(record.to_dict(), ensure_ascii=False, sort_keys=True).encode("utf-8")
        kept_files.write(path, encoded, durable=True, indexed=True)
        kidx.settle_in_tx(conn, record.ingress_id, record, update_token=False)

    # 函数用途: 记录在网关的库里时，把接下来的几笔账并成一笔提交，要么都在要么都不在；旧文件布局照旧一件一件写。
    @contextmanager
    def one_commit(self) -> Iterator[bool]:
        from ..user_space import kept_files

        kept_ctx = self._resolve_kept(create=True)
        with nullcontext() if kept_ctx is None else kept_files.one_commit(kept_ctx[0], durable=True):
            yield kept_ctx is not None

    def _resolve_kept(self, *, create: bool = True) -> tuple[Path, KeptIngressIndex | None] | None:
        if self.root is None:
            return None
        if not self._kept_symlink_checked:
            for path in (self.root / "ingress", self.root / "ingress" / "records", self.root / "ingress" / "quarantine"):
                if path.is_symlink():
                    raise ValueError("ingress directory link rejected")
            self._kept_symlink_checked = True
        resolved = resolve_kept_ingress_root(self.root, create=create)
        if resolved is None:
            return None
        gw_root, active = resolved
        if not active:
            return gw_root, None
        with self._lock:
            if self._kept_idx is None or self._kept_idx.gw_root != gw_root:
                self._kept_idx = KeptIngressIndex(gw_root, self.root)
            kidx = self._kept_idx
        kidx.ensure_ready(self._stored_record)
        return gw_root, kidx

    def _read_record(self, path: Path) -> GatewayIngressRecord | None:
        from ..user_space import kept_files

        try:
            if kept_files.active_ref(path) is not None:
                try:
                    raw = kept_files.read(path)
                except FileNotFoundError:  # absent: kept ingress row missing
                    return None
                return self._decode_record_bytes(raw, path.stem)
            payload = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(payload, dict):
                raise ValueError("gateway ingress JSON root must be an object")
            record = GatewayIngressRecord.from_dict(payload)
            if record.ingress_id != path.stem:
                raise ValueError("gateway ingress canonical path identity mismatch")
            return record
        except Exception as exc:
            _LOGGER.error("gateway ingress record unreadable path=%s error=%s", path, exc)
            return None

    # LLM: 隔离证据独立保存两份摘要及尝试正文，过期投影不改变首条规范记录。
    # 函数用途: 为同一 provider message 的冲突重放写入独立诊断证据。
    def _quarantine_conflict(
        self,
        current: GatewayIngressRecord,
        candidate: GatewayIngressRecord,
    ) -> None:
        evidence: dict[str, object] = {
            "schema_version": _SCHEMA_VERSION,
            "reason": "same_provider_message_id_different_body",
            "ingress_id": current.ingress_id,
            "channel": candidate.channel,
            "user_id": candidate.user_id,
            "conversation_id": candidate.conversation_id,
            "provider_message_id": candidate.provider_message_id,
            "current_payload_digest": current.canonical_payload_digest,
            "attempted_payload_digest": candidate.canonical_payload_digest,
            "attempted_content": candidate.content,
            "attempted_metadata": candidate.metadata,
            "quarantined_at": time.time(),
        }
        if self.root is None:
            with self._lock:
                if evidence not in self._volatile_quarantine:
                    self._volatile_quarantine.append(evidence)
            return
        suffix = candidate.canonical_payload_digest[:16]
        path = self.root / "ingress" / "quarantine" / f"{candidate.ingress_id}-{suffix}.json"
        kept_ctx = self._resolve_kept(create=True)
        if kept_ctx is not None:
            from ..user_space import kept_files

            gw_root, kidx = kept_ctx
            assert kidx is not None
            encoded = json.dumps(evidence, ensure_ascii=False, sort_keys=True).encode("utf-8")
            now_ns = time.time_ns()
            with locked_json_path(path), kept_files.transaction(gw_root, scope="gateway", durable=True) as conn:
                kept_files.write(path, encoded, mtime_ns=now_ns, durable=True)
                kidx.quarantine_put_in_tx(conn, path.name, now_ns / 1_000_000_000.0 + _TERMINAL_RETENTION_SECONDS)
            return
        self._ensure_dirs()
        with locked_json_path(path):
            _write_private_json(path, evidence)
            assert self._index is not None
            self._index.quarantine_put(path.name, path.stat().st_mtime + _TERMINAL_RETENTION_SECONDS)
            self._note_native_directory_write("quarantine", path.parent)

    # LLM: 初始化不扫描旧记录；只记录是否存在迁移责任，正常登记不等待回填。
    # 函数用途: 创建入站目录并懒加载当前 spool 的私有投影。
    def _ensure_dirs(self) -> None:
        assert self.root is not None
        if self._resolve_kept(create=True) is not None:
            return
        for path in (self.root / "ingress", self.root / "ingress" / "records", self.root / "ingress" / "quarantine"):
            if path.is_symlink():
                raise ValueError("ingress directory link rejected")
        legacy = (self.root / "ingress" / "records").exists()
        ensure_private_dir(self.root / "ingress" / "records")
        ensure_private_dir(self.root / "ingress" / "quarantine")
        with self._lock:
            if self._index is None:
                self._index = IngressIndex(self.root / "ingress", legacy=legacy)
                if not legacy:
                    for kind in ("records", "quarantine"):
                        self._index.set(f"dir_{kind}", self._directory_stamp(self.root / "ingress" / kind))
                        self._index.set(f"scan_after_{kind}", str(time.time() + 3600))

    # LLM: 投影返回键也不可信，必须先核已冻结的SHA256格式，不能先拼路径再比较正文身份。
    # 函数用途: 在任何打开或锁操作之前校验入站键并返回规范路径。
    def _record_path(self, ingress_id: str) -> Path:
        assert self.root is not None
        if re.fullmatch(r"[0-9a-f]{64}", ingress_id) is None:
            raise ValueError("invalid ingress projection key")
        return self.root / "ingress" / "records" / f"{ingress_id}.json"


# 类用途: 管理有限入站阶段并发和独立回送 worker，继续使用原规范行与租约。
class GatewayAdapterDeliveryWorker:
    def __init__(
        self,
        store: GatewayIngressStore,
        *,
        reply_worker: GatewayReplyDeliveryWorker,
        prepare_payload: Callable[[GatewayIngressRecord], dict[str, object]],
        submit_payload: Callable[[GatewayIngressRecord], dict[str, object]],
        advance_submission: Callable[[GatewayIngressRecord], GatewayIngressAdvance],
        handoff_reply: Callable[[GatewayIngressRecord], None],
        poll_interval: float = 1.0,
        lease: GatewayClaimLeaseConfig | None = None,
        recover_auth: Callable[..., Callable[[Callable[[], bool]], None] | None] | None = None,
        config: AgentConfig | None = None,
    ) -> None:
        lease = lease or GatewayClaimLeaseConfig()
        self.store = store
        self.reply_worker = reply_worker
        self._prepare_payload = prepare_payload
        self._submit_payload = submit_payload
        self._advance_submission = advance_submission
        self._handoff_reply = handoff_reply
        self._recover_auth = recover_auth
        self._config = config
        self._poll_interval = max(0.01, float(poll_interval))
        self._claim_owner = lease.owner or claimant_name("adapter-ingress")
        self._claim_ttl = lease.ttl_seconds
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._state_lock = threading.Lock()
        self._run_lock = threading.Lock()
        self._thread: threading.Thread | None = None

    # LLM: Enqueue performs only local durable IO. Provider media, Gateway POST, and channel IO are
    # deferred until after route_message returns and all store locks are released.
    # 函数用途: 登记外部消息并唤醒后台线程，返回是否首次创建或发生冲突隔离。
    def enqueue(
        self,
        record: GatewayIngressRecord,
        *,
        auth_limits: tuple[int, int] | None = None,
    ) -> tuple[GatewayIngressRecord | None, bool, bool]:
        result = self.store.put_if_absent(record) if auth_limits is None else self.store.put_if_absent(
            record, auth_limits=auth_limits,
        )
        self._wake.set()
        return result

    def wake(self) -> None:
        self._wake.set()

    # 函数用途: 启动单个入站调度器及独立回送循环。
    def start(self) -> None:
        with self._state_lock:
            if self._thread is not None and self._thread.is_alive():
                self._wake.set()
                return
            self.reply_worker.start()
            self._stop.clear()
            self._thread = threading.Thread(
                target=self._run,
                name="gateway-adapter-delivery",
                daemon=True,
            )
            self._thread.start()

    # LLM: 停机不删除未完责任；线程确已结束后显式释放流式迁移游标。
    # 函数用途: 停止后台线程并保留所有未完成状态。
    def stop(self, timeout: float = 6.0) -> None:
        deadline = time.monotonic() + max(0.0, timeout)
        self._stop.set()
        self._wake.set()
        self.reply_worker.stop(timeout=max(0.0, deadline - time.monotonic()))
        with self._state_lock:
            thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=max(0.0, deadline - time.monotonic()))
        if thread is None or not thread.is_alive():
            self.store.close()

    # LLM: 同一入口完成定批维护、到期调度与既有回复轮询；所有运输回调都在存储锁外运行。
    # 函数用途: 推进当前可运行的入站记录，再轮询一次既有三态回复 watcher。
    def run_once(self) -> int:
        if not self._run_lock.acquire(blocking=False):
            return 0
        try:
            now = time.time()
            self.store.maintenance()
            if self._recover_auth is not None:
                self._recover_auth()
            self.store.prune_terminal_records(now=now)
            ingresses = sum(
                self._process_record(record, now) for record in self.store.due(now)
            )
            return ingresses + self.reply_worker.run_once()
        finally:
            self._run_lock.release()

    # LLM: A record may cross all successful stages in one wakeup. Each external call precedes a
    # CAS, so response loss leaves the prior durable stage available for exact-body replay.
    #   下一步只在本机时不放手，接着做完。要等渠道回应的那一步之前看一眼 crowded：工位都占着就先放手，让给同时进来的别的消息，
    #   还有空工位就没有人在等，拿着接着做，少领一次。停止命令的回话不占停止工位，照旧先放手。
    # 函数用途: 按状态推进单条记录；失败只退避，不把瞬时错误写成用户最终消息。
    def _process_record(
        self, record: GatewayIngressRecord, now: float, *, steps: int = 5, crowded: Callable[[], bool] | None = None,
    ) -> int:
        if self._stop.is_set() or record.next_attempt_at > now:
            return 0
        current = record
        claimed = None
        for step in range(steps):
            if self._stop.is_set():
                if claimed is not None:
                    self.store.release_claim(claimed, owner=self._claim_owner, epoch=claimed.claim_epoch)
                return 0
            ahead = self._prepared_ahead(current) if claimed is None else None
            claimed = claimed or self.store.claim(
                current,
                owner=self._claim_owner,
                now=time.time(),
                ttl=self._claim_ttl,
                ahead=ahead,
            )
            if claimed is None:
                return 0
            try:
                replacement = self._next_record(claimed)
            except Exception as exc:
                status = exc.code if isinstance(exc, HTTPError) else getattr(exc, "http_status", None)
                code = _structured_error_code(getattr(exc, "error_code", None))
                _LOGGER.warning(
                    "gateway ingress stage failed ingress_id=%s state=%s error_type=%s http_status=%s error_code=%s",
                    claimed.ingress_id,
                    claimed.state,
                    type(exc).__name__,
                    status if isinstance(status, int) else "-",
                    code or "-",
                )
                self.store.defer_claimed(
                    claimed,
                    retry_notice_sent=getattr(exc, "retry_notice_sent", False) is True,
                    owner=self._claim_owner,
                    epoch=claimed.claim_epoch,
                )
                return 0
            if replacement is None:
                self.store.release_claim(
                    claimed,
                    owner=self._claim_owner,
                    epoch=claimed.claim_epoch,
                )
                return 1 if claimed.state == "completed" else 0
            if replacement.state == "placeholder_ready" and self._handed_over(claimed, replacement):
                return 1
            hold = step + 1 < steps and (replacement.state in _NEXT_STEP_IS_LOCAL_STATES or (
                replacement.state == "submitted" and not (crowded is not None and crowded())))
            committed = self.store.commit_claim(
                claimed,
                replacement,
                owner=self._claim_owner,
                epoch=claimed.claim_epoch,
                release=not hold,
                hold_until=self._held_until(claimed),
            )
            if committed is None:
                return 0
            current = committed
            if current.state == "completed":
                return 1
            claimed = committed if hold else None
            if crowded is not None and not hold:
                return 0
        return 0

    # LLM: 附件、引用、群话题要下载或留下资料，必须先领取再动手。纯文字的正文只由记录本身算出来，谁来算都一样，
    #   所以先算好再领取，“领取”和“正文备好”就是一笔。
    # 函数用途: 不碰外面就能备好正文的消息，给出备好以后的样子；别的返回 None，照旧先领取再准备。
    def _prepared_ahead(self, record: GatewayIngressRecord) -> GatewayIngressRecord | None:
        facts = record.metadata
        if (record.state != "prepared" or record.kind != "message" or facts.get("media") or facts.get("feishu_parent_id")
                or facts.get("feishu_chat_type") == "group"):
            return None
        return replace(record, state="payload_ready", gateway_payload=self._prepare_payload(record),
                       updated_at=time.time(), processing_attempts=0, next_attempt_at=0.0)

    # 函数用途: 接着做下一步时租期续到哪；剩下的还过半就不动，省得只为改个时间多写几页。
    def _held_until(self, claimed: GatewayIngressRecord) -> float:
        now, ttl = time.time(), max(1.0, self._claim_ttl)
        return claimed.claim_expires_at if claimed.claim_expires_at - now > ttl / 2 else now + ttl

    # LLM: 占位已经发给对方，剩下的全是本机的账：回复登记和“这条消息办完了”写成一笔。没写成就一样也没留下，
    #   返回 False 由调用方照原来的两步走，先把占位编号记住，下一轮接着登记，不会再发一个占位。
    # 函数用途: 把消息交给回复这一头并收尾，一笔写成返回 True。
    def _handed_over(self, claimed: GatewayIngressRecord, ready: GatewayIngressRecord) -> bool:
        try:
            with self.store.one_commit() as joined:
                # 等渠道返回时租约可能已被接手。同一笔里先核实领取人，旧文件仍分两步走。
                if not joined or self.store.commit_claim(
                    claimed, replace(ready, state="completed"), owner=self._claim_owner, epoch=claimed.claim_epoch,
                ) is None:
                    return False
                self._handoff_reply(ready)
                return True
        except (OSError, sqlite3.Error, RuntimeError, ValueError) as exc:  # keep: 占位编号随后照原来的两步记下，消息不丢
            _LOGGER.warning("gateway ingress handoff left to the next step ingress_id=%s error_type=%s",
                            claimed.ingress_id, type(exc).__name__)
            return False

    # LLM: prepare确定的媒体错误只冻结原input_error协议回执；暂态/权限/路径错误仍原样退避，所有阶段沿原CAS。
    # 函数用途: 推进原入站状态，坏图片不提交模型任务，也不在prepared无限重试或丢图继续文字。
    def _next_record(
        self,
        record: GatewayIngressRecord,
    ) -> GatewayIngressRecord | None:
        now = time.time()
        common = {
            "updated_at": now,
            "processing_attempts": 0,
            "next_attempt_at": 0.0,
        }
        if record.state == "prepared":
            try:
                payload = self._prepare_payload(record)
            except InboundMediaInputError as exc:
                return replace(record, state='submitted', submission={'ok': False, 'kind': 'input_error',
                    'error_code': exc.error_code, 'message': str(exc)}, **common)
            except OSError as exc:
                # 同一附件名每次重试都会同样超长；按原输入错误收口，不能无限退避堵住同会话队头。
                if not _filename_too_long(exc):
                    raise
                return replace(record, state='submitted', submission={'ok': False, 'kind': 'input_error',
                    'error_code': InboundMediaInputError.error_code, 'message': _FILENAME_TOO_LONG_MESSAGE}, **common)
            return replace(
                record,
                state="payload_ready",
                gateway_payload=payload,
                **common,
            )
        if record.state == "payload_ready":
            submission = self._submit_payload(record)
            return replace(
                record,
                state="submitted",
                submission=submission,
                **common,
            )
        if record.state in {"submitted", INGRESS_STOP_REPLY_PENDING}:
            advance = self._advance_submission(record)
            if advance.gateway_payload is not None and record.kind != "observation":
                raise ValueError("message cannot use observation continuation")
            return replace(
                record,
                state=advance.state,
                gateway_payload=advance.gateway_payload if advance.gateway_payload is not None else record.gateway_payload,
                progress_handle=advance.progress_handle,
                **common,
            )
        if record.state == "placeholder_ready":
            self._handoff_reply(record)
            return replace(record, state="completed", **common)
        if record.state == "completed":
            return None
        raise ValueError(f"unsupported gateway ingress state: {record.state}")

    def _runtime_config(self) -> AgentConfig:
        from ..settings.config import AgentConfig

        if self._config is not None:
            return self._config
        # 宿主在适配器启动前通过 configure_gateway_client 绑定同一份配置。
        manager = getattr(self._recover_auth, "__self__", None)
        config = getattr(getattr(manager, "_reply_poll_client", None), "config", None)
        return config if isinstance(config, AgentConfig) else AgentConfig()

    def _run(self) -> None:
        from ..gateway_parts.http_lanes import http_stop_lane_workers
        from ..settings.config import MAX_IM_INGRESS_STAGE_WORKER_COUNT
        from ..settings.live_switches import refresh_live_switches

        config = self._runtime_config()
        self.store.audit_slice_ms = config.retention_scan_slice_ms
        release_dead_claims(self.store)
        # 跨会话并发上限跟随宿主停止池。同一会话仍只派发一个队头，普通入站热调不占用停止槽。
        control_capacity = http_stop_lane_workers()
        auth_jobs: Queue[Callable[[Callable[[], bool]], None]] = Queue(maxsize=1)
        auth_busy = threading.Event()
        auth_stop = threading.Event()
        auth_thread: threading.Thread | None = None

        def run_auth_cards() -> None:
            while not auth_stop.is_set():
                try:
                    retry = auth_jobs.get(timeout=min(1.0, self._poll_interval))
                except Empty:
                    continue
                try:
                    if not auth_stop.is_set():
                        retry(lambda: not auth_stop.is_set() and not self._stop.is_set())
                except Exception as exc:
                    _LOGGER.warning("gateway auth card retry failed error_type=%s", type(exc).__name__)
                finally:
                    auth_busy.clear()

        try:
            with (
                ThreadPoolExecutor(max_workers=MAX_IM_INGRESS_STAGE_WORKER_COUNT, thread_name_prefix="gateway-im-stage") as ordinary,
                ThreadPoolExecutor(max_workers=control_capacity, thread_name_prefix="gateway-im-control") as control,
            ):
                capacity = config.im_ingress_stage_workers
                active = {False: {}, True: {}}
                maintenance_at = 0.0
                while True:  # measured: 每 poll_interval（1 秒）一趟是原来就有的；12-25 连续两趟库出错，第三趟就把积着的消息办完
                    # 后续阶段的提交或新入站可能发生在本轮查询期间，保留这些唤醒到下一轮。
                    self._wake.clear()
                    if self._stop.is_set():
                        break
                    try:
                        now = time.time()
                        if now >= maintenance_at:
                            maintenance_at = now + self._poll_interval
                            self.store.maintenance()
                            if self._recover_auth is not None:
                                retry_card = self._recover_auth(card_slot_available=not auth_busy.is_set())
                                if retry_card is not None and not auth_busy.is_set():
                                    if auth_thread is None:
                                        auth_thread = threading.Thread(target=run_auth_cards,
                                                                       name="gateway-im-auth-card", daemon=True)
                                        auth_thread.start()
                                    auth_busy.set()
                                    auth_jobs.put_nowait(retry_card)
                            self.store.prune_terminal_records(now=now)
                        try:
                            refresh_live_switches(config)
                            capacity = min(MAX_IM_INGRESS_STAGE_WORKER_COUNT, max(1, config.im_ingress_stage_workers))
                        except (OSError, ValueError, RuntimeError) as exc:
                            _LOGGER.debug("gateway ingress configuration refresh failed error_type=%s", type(exc).__name__)
                        for urgent, executor, slots in ((False, ordinary, capacity), (True, control, control_capacity)):
                            running = active[urgent]
                            for key, future in tuple(running.items()):
                                if not future.done():
                                    continue
                                del running[key]
                                if (error := future.exception()) is not None:
                                    _LOGGER.warning("gateway ingress stage failed error_type=%s", type(error).__name__)
                            free = slots - len(running)
                            if free <= 0:
                                continue
                            # 已完成 Future 的规范提交时间可能晚于维护开始时间。
                            ready_at = time.time()
                            for record in self.store.due_lane_heads(ready_at, urgent=urgent, limit=slots):
                                key, _ = ingress_lane(record)
                                if key in running:
                                    continue
                                future = executor.submit(self._process_record, record, ready_at,
                                                         crowded=partial(_all_taken, running, slots))
                                running[key] = future
                                future.add_done_callback(lambda _: self._wake.set())
                                free -= 1
                                if not free:
                                    break
                    except (OSError, sqlite3.Error) as exc:  # keep: 这一趟作罢，消息都还在库里；循环停了就要等下一条新消息才有人接着办
                        _LOGGER.warning("gateway adapter delivery pass failed error_type=%s", type(exc).__name__)
                    self._wake.wait(self._poll_interval)
        finally:
            auth_stop.set()
            self.store.close()


# 函数用途: 工位是不是都占着；都占着才可能有消息在等。
def _all_taken(running: dict[str, object], slots: int) -> bool:
    return len(running) >= slots


_FILENAME_TOO_LONG_MESSAGE = '附件文件名过长，无法保存，本条消息没有提交。请缩短附件文件名后重新发送。'


# LLM: 只认结构化 errno（含有界异常链），不解析异常文案；其余 OSError 仍是暂态/权限/路径问题，沿原退避。
# 函数用途: 判断准备附件失败是否为确定的文件名超长。
def _filename_too_long(exc: BaseException) -> bool:
    current: BaseException | None = exc
    for _ in range(4):
        if current is None:
            return False
        if isinstance(current, OSError) and current.errno == errno.ENAMETOOLONG:
            return True
        current = current.__cause__ or current.__context__
    return False


# LLM: Immutable ingress identity includes authenticated route and canonical body digest; state,
# prepared payload, submission, placeholder, and retry timing are the only mutable fields.
# 函数用途: 校验 CAS 前后仍是同一条外部消息。
def _ensure_same_ingress_identity(
    current: GatewayIngressRecord,
    candidate: GatewayIngressRecord,
) -> None:
    if (current.state == INGRESS_PENDING_AUTH and candidate.state == "prepared"
            and not _has_owner_binding(current) and _has_owner_binding(candidate)):
        candidate = _without_owner_binding(candidate)
    current_identity = (
        current.ingress_id,
        current.channel,
        current.user_id,
        current.conversation_id,
        current.provider_message_id,
        current.canonical_payload_digest,
        current.content,
        current.metadata,
    )
    candidate_identity = (
        candidate.ingress_id,
        candidate.channel,
        candidate.user_id,
        candidate.conversation_id,
        candidate.provider_message_id,
        candidate.canonical_payload_digest,
        candidate.content,
        candidate.metadata,
    )
    if current_identity != candidate_identity:
        raise ValueError(f"gateway ingress identity conflict for id={candidate.ingress_id}")


def _pending_auth_expired(record: GatewayIngressRecord, now: float) -> bool:
    return record.state == INGRESS_PENDING_AUTH and record.created_at < now - _TERMINAL_RETENTION_SECONDS


# 重投可跨配置代次。通道管理器写入的回复展示策略沿用首次持久值，其余身份和正文仍按原摘要核验。
def _same_ingress_body(
    current: GatewayIngressRecord,
    candidate: GatewayIngressRecord,
) -> bool:
    if _has_owner_binding(current) != _has_owner_binding(candidate):
        if (current.state == INGRESS_PENDING_AUTH or current.auth_expired) and not _has_owner_binding(current):
            candidate = _without_owner_binding(candidate)
        elif (candidate.state == INGRESS_PENDING_AUTH or candidate.auth_expired) and not _has_owner_binding(candidate):
            current = _without_owner_binding(current)
    if (current.kind == candidate.kind == "message"
            and current.metadata.get("reply_policy") != candidate.metadata.get("reply_policy")):
        metadata = {key: value for key, value in candidate.metadata.items() if key != "reply_policy"}
        if "reply_policy" in current.metadata:
            metadata["reply_policy"] = current.metadata["reply_policy"]
        payload = canonical_ingress_payload(
            channel=candidate.channel, user_id=candidate.user_id, conversation_id=candidate.conversation_id,
            provider_message_id=candidate.provider_message_id, content=candidate.content, metadata=candidate.metadata,
        )
        if canonical_payload_digest(payload) != candidate.canonical_payload_digest:
            return False
        payload["metadata"] = metadata
        candidate = replace(candidate, metadata=metadata, canonical_payload_digest=canonical_payload_digest(payload))
    try:
        _ensure_same_ingress_identity(current, candidate)
    except ValueError:
        return False
    return True


def _body_digest(record: GatewayIngressRecord, metadata: dict[str, object]) -> str:
    return canonical_payload_digest(canonical_ingress_payload(channel=record.channel, user_id=record.user_id,
        conversation_id=record.conversation_id, provider_message_id=record.provider_message_id,
        content=record.content, metadata=metadata))


def _has_owner_binding(record: GatewayIngressRecord) -> bool:
    return REQUEST_OWNER_KEY in record.metadata or 'owner_id' in record.metadata


def _without_owner_binding(record: GatewayIngressRecord) -> GatewayIngressRecord:
    if _body_digest(record, record.metadata) != record.canonical_payload_digest:
        raise ValueError('invalid canonical gateway ingress digest')
    metadata = {key: value for key, value in record.metadata.items() if key not in {REQUEST_OWNER_KEY, 'owner_id'}}
    return replace(record, metadata=metadata, canonical_payload_digest=_body_digest(record, metadata))


# LLM: 私有文件原子发布并同步父目录，只有耐久成功后才能确认写前责任标记。
# 函数用途: 在调用方已持路径锁时原子写入私有 JSON 文件。
def _write_private_json(path: Path, payload: dict[str, object]) -> None:
    temp_path = path.with_name(
        f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    )
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    try:
        with temp_path.open("wb") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp_path, 0o600)
        os.replace(temp_path, path)
        _sync_ingress_directory(path.parent)
    finally:
        temp_path.unlink(missing_ok=True)


# LLM: POSIX 先耐久目录项再确认 intent；无 O_DIRECTORY 平台沿原文件同步语义，不假称目录同步。
# 函数用途: 同步规范文件发布或删除后的父目录。
def _sync_ingress_directory(directory: Path) -> None:
    if hasattr(os, "O_DIRECTORY"):
        descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


__all__ = [
    "GatewayAdapterDeliveryWorker",
    "GatewayIngressAdvance",
    "GatewayIngressRecord",
    "GatewayIngressStore",
    "build_gateway_ingress_record",
    "canonical_ingress_payload",
    "canonical_payload_digest",
]
