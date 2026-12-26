# LLM: HTTP handlers preserve authenticated owner/thread boundaries and raw HTTPMessage header copies before identity checks;
# process stream identity affects only display cursors, never model requests or authorization.
# 公开progress只接原已确认模型过程；退休raw draft不能因再次batch净化而恢复公开资格，原chunk/native不改。
# 控制 workspace 沿持久输入保存，共用宿主权限门；HTTP 投影不自行判定目录权限。
# 首次受理冻结 owner 和 IM 快照，重放既有回执不再读取当前绑定。
# 模块用途: 接收Gateway HTTP输入；原控制来源不变，通知快照独立报告绑定可信度与机器原因，不按文案裁决安全。
from __future__ import annotations

from ..contracts.model_call_ledger import model_call_inflight_snapshot

"""Endpoint handlers used by the gateway HTTP server.

`POST /ask` is the canonical ingress for both ordinary channel messages and
typed slash commands. System commands must resolve before active-turn steering
or queue writes so their syntax never reaches transcript or model execution.
"""

import errno
import hashlib
import json
import math
import os
import re
import sqlite3
import threading
import time
from collections.abc import Callable, Mapping
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass, field, replace
from datetime import datetime
from enum import Enum
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any, NoReturn
from urllib.parse import parse_qs, urlsplit

from ..attempt import sandbox as attempt_sandbox
from ..attempt.egress_broker import egress_status
from ..auth.middleware import (
    LOCAL_CREDENTIAL_REQUIRED,
    _handler_peer_ip,
    _header_value,
    require_admin_handler,
    require_trusted_source,
)
from ..backends.bounded_call import BoundedCallExitUnconfirmedError
from ..backends.http import unaccounted_probe_attempt_count
from ..common import hot_json
from ..common.build_identity import get_build_identity
from ..common.capacity_profile import capacity_profile_status
from ..common.fast_dataclass import fast_replace
from ..common.json_io import _read_raw_file_bytes
from ..common.log_redaction import redact_sensitive_value
from ..common.memory_headroom import memory_admission_status
from ..common.opaque_id import is_opaque_id
from ..common.owner_write_errors import ToolWriteContextUnavailable
from ..common.runtime_manifest import runtime_manifest_status
from ..common.settled_files import settled_bytes
from ..contracts.tool_approval import ToolApprovalDecision, ToolApprovalRequest, approval_deadline
from ..conversation import agent_tool_approval
from ..conversation.agent_activity import (
    PROJECTION_REASON_PREFIX,
    PROJECTION_TRANSIENT_WARNING,
    ConversationAgentActivity,
    conversation_agent_activity,
)
from ..conversation.agent_control import (
    AgentControlError,
    enqueue_agent_stop,
    list_authorized_task_panel,
    read_agent_view,
    resolve_agent_permission,
    send_agent_guidance,
)
from ..conversation.background_transcript import read_background_transcript_events
from ..conversation.channels import (
    PROACTIVE_PUSH_CHANNELS,
    host_paths_visible_to_viewer,
    project_host_paths_for_channel,
    project_user_reply,
)
from ..conversation.continuation_refs import read_continuation_projection
from ..conversation.control_commands import (
    ConversationControlCommand,
    ConversationControlResult,
    parse_conversation_control,
)
from ..conversation.goal_control import execute_agent_goal_control
from ..conversation.message_stream import NoticeDisplayCapabilities
from ..conversation.store import ConversationStore
from ..conversation.store_usage import unknown_purpose_key_counts
from ..delivery.registry import NOTIFY_CHANNEL, notify_bot_facts
from ..io.projection_read_error import ProjectionReadUnavailableError
from ..io.sqlite_pool import sqlite_capacity_class
from ..io.sqlite_scope import sqlite_connection_reuse
from ..observability.concurrency_metrics import gateway_request_enqueued
from ..owner_scoped_pool import _config_with_owner
from ..owner_wake_discovery import existing_conversation_store_roots
from ..plugin_host.errors import HostAPIError
from ..runtime_errors import DataCorruptionError, runtime_error_report
from ..settings.config import AgentConfig
from ..tooling.delegated_scope import delegated_read_only_scope, is_delegated_read_only
from ..tooling.operation_verification import public_operation_verification
from ..turn_end import TURN_END_REASONS, result_turn_end_reason
from ..user_space import kept_files
from ..user_space.kept_file_families import resolve_kept_dir_ref, resolve_kept_path
from ..user_space.owner_resolver import (
    _owner_id,
    home_paths_with_owner,
    resolve_owner_home,
)
from . import (
    agents_control_service,
    bounded_http_server,
    control_service,
    managed_portal,
    memory_candidate_control,
    request_worker,
)
from . import client_inflight_projection as inflight_projection
from . import status_health as status_health_module
from .admin_control_service import pending_tool_approvals
from .channel_health import adapter_process_facts
from .client_service import execute_gateway_client_memory, read_gateway_client_history
from .client_session_list import handle_client_history_by_thread, handle_client_session_list
from .control_operation_service import (
    GatewayControlOperationConflict,
    GatewayControlOperationIdentityRequired,
    execute_gateway_control_operation,
    gateway_control_operation_status_payload,
    read_gateway_control_operation,
    reconcile_gateway_control_operation,
)
from .control_service import (
    GatewayControlScope,
    TurnStopTargetUnavailable,
    _request_matches_scope,
    _scope_request_payload,
    active_turn_guidance_dedupe_key,
    bind_gateway_control_scope_owner,
    execute_gateway_conversation_control,
    request_gateway_memory_curator_lifecycle,
    resolve_gateway_scope_agent,
    resolve_gateway_scope_owner,
    resolve_loaded_gateway_scope_agent,
    steer_active_conversation_if_running,
)
from .conversation_status_view import (
    _scope_key,
    _view,
    admin_binding_read_view,
    is_snapshot_conversation_control,
    note_accepted_conversation_status_input,
    notice_page_read_view,
    read_snapshot_conversation_control,
    request_admin_binding_refresh,
)
from .daemon_control import (
    get_running_pid,
    stop_request_targets_process,
    write_targeted_gateway_stop_request,
)
from .event_points import prompt_queued
from .execution_control import resolve_execution_control
from .execution_target import GatewayExecutionTarget, execution_target_payload
from .http_input_receipt import gateway_http_input_status_payload, gateway_http_workspace_projection
from .http_lanes import HTTP_STATUS_LANE_DEADLINE_SECONDS, http_enqueued_at, lane_queue_ms
from .idle_notice_page import (
    capture_notice_watch,
    notice_cursor_reset,
    notice_pre_read_stamps,
    read_idle_message_page,
)
from .im_dispatch_policy import IM_DISPATCH_KEY, capture_gateway_input_context
from .inbox_fairness import GatewayInboxRefused, reserve_gateway_inbox
from .input_delivery_service import (
    GatewayInputSubmissionProgress,
    bind_gateway_input_active_locked,
    gateway_input_guidance_binding,
    gateway_input_transition,
    load_or_prepare_gateway_input_locked,
    queue_gateway_input_locked,
    read_gateway_input_receipt,
    reconcile_gateway_input_request,
    track_gateway_input_submission,
)
from .input_identity import http_input_identity
from .io import (
    STREAM_CHUNK_READ_MAX_BYTES,
    GatewayHTTPEffectReference,
    GatewayLockDeadlineExpired,
    bind_gateway_http_effect_reference,
    gateway_http_effect_reference,
    gateway_record_exists,
    gateway_request_counts,
    gateway_request_deadline_scope,
    gateway_request_effect_started,
    gateway_request_remaining_seconds,
    gateway_turn_transition,
    read_json_snapshot,
    validated_gateway_request_fingerprint,
    write_json_file_atomic,
)
from .loop_health import evaluate_background_main_stall, evaluate_dispatcher_stall, loop_health
from .notice_page_delivery import NoticePage, NoticePageDelivery
from .owner_retention import GatewayArchiveCoveragePending
from .paths import GatewayPaths, gateway_chunk_path
from .permission_bridge import (
    read_consumed_gateway_permission_decision,
    write_gateway_permission_decision,
)
from .progress_reader import (
    ProgressArchiveUnavailable,
    open_request_progress,
    read_request_progress_lines,
)
from .read_views import (
    READ_VIEW_FIRST_WAIT_SECONDS,
    ReadView,
    register_gateway_read_view,
)
from .request_client import GatewayAskExecutionOptions
from .request_context import (
    GATEWAY_DELEGATED_SCOPE_KEY,
    GatewayDelegatedScopeError,
    gateway_delegated_read_only,
)
from .request_continuation import read_model_wait_closeout
from .request_errors import gateway_client_error_message
from .request_history import gateway_request_preserves_host_paths
from .request_owner_binding import REQUEST_OWNER_KEY, bind_request_owner, frozen_request_owner
from .request_space import REQUEST_SPACE_KEY
from .request_worker import (
    _admin_channel_identity_enabled_for_config,
    admin_private_host_paths,
    private_channel_identity,
)
from .response_renderer import (
    OPERATION_VERIFICATION_FAILED,
    project_gateway_result_for_delivery,
    read_gateway_terminal_envelope_report,
)
from .status_model_summary import status_model_summary
from .stream_events import workflow_step_event
from .workspace_scope import (
    GATEWAY_WORKSPACE_RECEIPT_KEY,
    GatewayWorkspaceScopeError,
    prepare_gateway_workspace_receipt,
)

# wait=0 即时通知在 socket 超时前留出的 503 JSON 序列化与回写余量（秒）。
_IMMEDIATE_NOTICE_RESPONSE_MARGIN_SECONDS = 0.25


# LLM: 结果读取只携认证所得用户、通道与原权限对象，冻结容器不创建授权；修改同步结果ACL测试。
#   channel=None 只给未传通道的旧调用方，按原 user_id 判定；本模块的读端点一律传入认证通道。
# 类用途: 保存一次结果请求的精确身份和权限，避免多个读取出口各自猜测范围。
@dataclass(frozen=True)
class _ResultAccessContext:

    request_id: str
    user_id: str
    permission: Any
    channel: str | None = None


# LLM: 保留原认证/解析请求上下文，字段不是新的owner或执行授权；调用方仍走原准入门。
# 类用途: 在HTTP提交链路中传递原请求正文、身份和路径信息。
@dataclass(frozen=True)
class _AskRequestContext:

    body: dict
    goal: str
    request_id: str
    user_id: str
    channel: str
    preserve_host_paths: bool = False
    allow_active_turn: bool = False


# JSON null 保留给各路由按原合同处理。
_BODY_REJECTED = object()


def _client_service_available(handler, server) -> bool:
    if server is None or server.agent is None:
        handler._send_json(500, {"error": "server client service not initialized"})
        return False
    return True


def _read_trusted_client_body(handler, server):
    if require_trusted_source(handler) or not _client_service_available(handler, server):
        return _BODY_REJECTED
    return _read_gateway_json(handler)


def _read_gateway_json(handler):
    try:
        return handler._read_json()
    except json.JSONDecodeError as exc:
        handler._send_json(400, {"error": f"invalid JSON: {exc}"})
        return _BODY_REJECTED


# LLM: 原HTTPMessage的重复字段必须交同一middleware裁决，不能先dict折叠而把冲突变成本机管理员；无mw只属合法单机。
# 函数用途: 为正式读写handler投影当前准确身份和权限，不改变原角色/owner门。
def _request_identity(handler) -> tuple[str, Any]:
    mw = getattr(handler, "_auth_middleware", None)
    if mw is None:
        return "admin", None
    peer_ip = _handler_peer_ip(handler)
    user_id, _ = mw.extract_identity(handler.headers, peer_ip)
    return user_id, mw.get_permission(handler.headers, peer_ip)


# LLM: /result、/input-status、/progress 三个读端点不挂 require_trusted_source，它们先把身份降为匿名，
#   再由各自的 _can_read_* 判 403，或在记录不存在时先判 404。降级后这两种拒绝对客户端长得和
#   "真的越权"或"这条记录不存在"一模一样。本函数只补一个机器可读的区分码：当中间件报告这是
#   "强制档 + 回环 + 没带凭据"时，把 LOCAL_CREDENTIAL_REQUIRED 加进响应体；判定只读结构化事实
#   （mw.needs_local_credential），不解析路径、正文或文案，也不改变任何状态码。
#   这三个端点自己判的每一处拒绝都必须经本函数返回，别再手写裸 403：handle_progress 的读权限拒绝与
#   记录缺失（403/404）、handle_input_status 的读权限拒绝、_send_archived_terminal_result 的归档读不出与读权限拒绝、
#   _send_pending_state 的损坏与非本人两个分支——否则同一条降级路径上会出现"有的 403 带码、有的
#   不带"，客户端又只能靠状态码猜。原头必须保留冲突副本，歧义不是缺凭据。管理员侧（500/200）不受影响：本函数只在"强制档 + 回环 +
#   没带凭据"这一格为真，而那一格普通用户恒走 403。
# 函数用途: 给降级拒绝或记录缺失的响应体按需补上本机凭据缺失码。
def _denial_body(handler, body: dict[str, Any]) -> dict[str, Any]:
    mw = getattr(handler, "_auth_middleware", None)
    checker = getattr(mw, "needs_local_credential", None)
    if not callable(checker):
        return body
    headers = getattr(handler, "headers", {}) or {}
    if checker(_handler_peer_ip(handler), headers):
        return {**body, "error_code": LOCAL_CREDENTIAL_REQUIRED}
    return body


def _send_request_denial(handler, status: int, message: str, request_id: str) -> None:
    body = _denial_body(handler, {"error": message, "request_id": request_id})
    handler._send_json(status, body)


# LLM: 通道和用户来自原未经折叠的HTTPMessage与middleware，不把body或缺/冲突头当新身份源。
# 函数用途: 给持久回执读取校验当前用户和渠道，保留重复字段的拒绝事实。
def _request_channel(handler) -> tuple[str, str]:
    mw = getattr(handler, "_auth_middleware", None)
    if mw is None:
        return "admin", "chat"
    return mw.extract_identity(handler.headers, _handler_peer_ip(handler))


# LLM: 只消费既有permission与payload归属，不从正文猜权限；跨用户放行仍限原管理员能力。
#   原始 user_id 会跨渠道重名，记录带认证通道（metadata.channel）时普通用户必须同通道同用户；
#   只有不带通道字段的旧记录沿原 user_id 判定，记录有通道时从不放宽。
# 函数用途: 在HTTP返回前核对结果是否属于当前用户或其已有全用户读取范围。
def _can_read_payload(payload: dict, user_id: str, permission: Any, channel: str | None = None) -> bool:
    if permission is None or permission.can_access_all_users:
        return True
    return _same_payload_owner(payload, user_id, channel)


def _same_payload_owner(payload: dict, user_id: str, channel: str | None) -> bool:
    metadata = payload.get("metadata", {})
    if not isinstance(metadata, dict):
        return False
    payload_user = payload.get("user_id", metadata.get("user_id", ""))
    if payload_user != user_id:
        return False
    payload_channel = metadata.get("channel")
    if channel is None or payload_channel is None or payload_channel == "":
        return True
    return _normalized_channel(payload_channel) == _normalized_channel(channel)


def _normalized_channel(value: object) -> str:
    return str(value or "").strip().casefold()


# 函数用途: 由认证身份构造一次结果/进度读取的访问上下文（含通道）。
def _result_access(handler, request_id: str) -> _ResultAccessContext:
    user_id, permission = _request_identity(handler)
    return _ResultAccessContext(request_id, user_id, permission, _request_channel(handler)[1])


# LLM: 群聊结构化身份与 X-User-Id/X-Channel 同一信任级别（来自已认证适配器头）；只转交群聊类型，
#   私聊/缺失/冲突副本一律不生效，私聊与本机管理员的 owner 裁决保持不变。
# 函数用途: 从请求头取出可交给 owner 解析器的群聊类型与群聊编号。
def _request_group_chat_metadata(handler) -> dict[str, str]:
    headers = getattr(handler, "headers", None)
    if headers is None:
        return {}
    chat_type = str(_header_value(headers, "X-Channel-Chat-Type") or "").strip().lower()
    chat_id = str(_header_value(headers, "X-Channel-Chat-Id") or "").strip()
    if chat_type in {"", "p2p", "private"} or not chat_id:
        return {}
    return {"channel_chat_type": chat_type, "channel_chat_id": chat_id}


# LLM: Control receipts are issued to an authenticated channel+user pair. Raw user ids can collide
# across providers, so ordinary callers must match both facts; only explicit all-user permission
# may cross this boundary.
# 函数用途: 校验当前 HTTP 身份是否可以读取指定控制操作回执。
def _can_read_control_operation(handler, receipt) -> bool:
    user_id, channel = _request_channel(handler)
    _permission_user_id, permission = _request_identity(handler)
    if permission is None or bool(getattr(permission, "can_access_all_users", False)):
        return True
    headers = getattr(handler, "headers", {})
    conversation_id = str(headers.get("X-Conversation-Id") or "").strip()
    chat_type = str(headers.get("X-Channel-Chat-Type") or "").strip().lower()
    chat_id = str(headers.get("X-Channel-Chat-Id") or "").strip()
    return (
        receipt.user_id == user_id
        and receipt.channel == channel
        and receipt.conversation_id == conversation_id
        and receipt.channel_chat_type == chat_type
        and receipt.channel_chat_id == chat_id
    )


# LLM: 用量账的两项进程内诊断计数只在 Gateway 进程内存里，所以和 loop_health 一样挂 GET /status，不进按 owner 范围的
#   audit_records：两项都是进程级、跨 owner 的计数，放进 owner 审计会把别的用户的探测次数泄露给当前用户。
#   只读、不清零、不写盘；计数定义在 backends/http.py 与 conversation/store_usage.py，这里只投影，字段名与那两处的测试同步。
# 函数用途: 组装 /status 的 usage_accounting 段：没绑记账范围的探测次数、持久用量账里读到的未知用途键。
def _usage_accounting_diagnostics() -> dict[str, Any]:
    return {
        "unaccounted_probe_attempt_count": unaccounted_probe_attempt_count(),
        "unknown_purpose_keys": unknown_purpose_key_counts(),
    }


_STATUS_COUNTS_REFRESH_SECONDS = 2.0
_STATUS_COUNT_VIEWS_LOCK = threading.Lock()
_STATUS_COUNTS_NEVER = float("-inf")


class _CountPagePending(Exception):
    """还有目录项未核；不可把前缀当成总数。"""


class _StatusRequestCounts(ReadView):
    """每个宿主仅一个 scope、一个构建者。只保留两个目录的计数和至多一个续读游标。"""

    entry_budget = 1024

    def __init__(self, paths):
        super().__init__("status_request_counts", refresh_interval_seconds=_STATUS_COUNTS_REFRESH_SECONDS,
                         export_dir=None, stamp_covers_build=True)
        self.paths = paths
        self._legacy_export_dir = paths.root / "read_views" / "status_request_counts"
        self._totals = {}
        self._cursor = None
        self._closed = False
        self._restarted = False
        self._last_complete = None
        self._audit_at = 0.0

    def _legacy_export_file(self, scope: str) -> Path:
        scope_tag = hashlib.sha256(scope.encode("utf-8")).hexdigest()[:24]
        return self._legacy_export_dir / (scope_tag + ".json")

    # 两只目录都在网关库里时，冷启动直接数行：计数不再另存一份，也就没有要写回的种子。
    def _counted_rows(self) -> dict[str, int] | None:
        folders = {"pending": self.paths.inbox, "processing": self.paths.processing}
        return kept_files.gateway_queue_counts(self.paths.root, folders)

    def _seed_from_export(self, entry) -> None:
        from ..common.nofollow_fs import read_bytes_beneath
        from .read_views import READ_VIEW_EXPORT_MAX_BYTES, ViewSnapshot

        seeded = None
        try:
            with kept_files.readonly_probe_scope(self.paths.root, scope="gateway"):
                counted = self._counted_rows()
        # keep: 冷启动播种读不到库时不阻断请求读取，由后台构建补齐。
        except (OSError, sqlite3.Error):
            return
        if counted is not None:
            seeded = (counted, time.time(), "complete")

        if seeded is None:
            legacy_file = self._legacy_export_file(entry.key)
            try:
                raw = read_bytes_beneath(
                    legacy_file.parent, (legacy_file.name,), max_bytes=READ_VIEW_EXPORT_MAX_BYTES + 4096,
                )
                if raw is not None:
                    payload = json.loads(raw)
                    if (isinstance(payload, dict) and payload.get("view") == self.name
                            and payload.get("scope") == entry.key):
                        published_at = float(payload["published_at"])
                        if math.isfinite(published_at) and published_at >= 0:
                            seeded = (payload["data"], published_at, str(payload.get("coverage") or "complete"))
            # keep: 旧导出文件损坏或不可读时按只读纯度原样保留，交由后台构建补齐。
            except (OSError, ValueError, KeyError, TypeError, RecursionError):
                seeded = None

        if seeded is None:
            return
        data, published_at, coverage = seeded
        encoded = hot_json.dumps(data, ensure_ascii=False, compact=True).encode("utf-8")
        with self._published:
            if entry.snapshot is not None or self._scopes.get(entry.key) is not entry:
                return
            if not self._reserve_snapshot_locked(entry, len(encoded)):
                return
            entry.snapshot = ViewSnapshot(
                encoded=encoded, owner=entry.owner, generation=0, applied_seq=0,
                published_at=published_at, built_monotonic=_STATUS_COUNTS_NEVER,
                published_monotonic=_STATUS_COUNTS_NEVER, coverage=coverage, stamp=None)
            self._published.notify_all()
        entry.notify_published()

    def stamp(self):
        folders = (self.paths.inbox, self.paths.processing)
        with kept_files.readonly_probe_scope(self.paths.root, scope="gateway"):
            # 同一次状态页采样的一对已迁移目录；同库同一 SELECT，不把版本或连接留到页后复查。
            if (versions := kept_files.change_tokens(folders)) is not None:
                return tuple(("kept", version) for version in versions)
            marks = []
            for folder in folders:
                if (version := kept_files.change_token(folder)) is not None:
                    marks.append(("kept", version))
                    continue
                try:
                    info = folder.stat()
                except OSError:
                    marks.append(None)
                else:
                    marks.append((info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns))
            return tuple(marks)

    def close(self):
        # 迭代器只归工位或停泊槽之一；关闭绝不与 next() 争用同一个描述符。
        with self._lock:
            self._closed = True
            cursor, self._cursor = self._cursor, None
        if cursor is not None:
            cursor[2].close()
        kept_files.close_connections(self.paths.root, scope="gateway")

    def _continue_build_locked(self, entry):
        return not self._closed and self._cursor is not None

    def _stale(self, entry, snapshot):
        return not self._closed and (self._cursor is not None or ReadView._stale(self, entry, snapshot))

    def _incomplete(self, coverage):
        if self._last_complete is None:
            # 跨重启的只读种子也不能被空前缀清掉；只沿用完整的两个非负计数。
            previous = self.peek_published(str(self.paths.root))
            if previous is not None and previous.coverage == "complete":
                data = previous.data
                if isinstance(data, dict) and all(type(data.get(k)) is int and data[k] >= 0
                                                  for k in ("pending", "processing")):
                    self._last_complete = {k: data[k] for k in ("pending", "processing")}
        return dict(self._last_complete or {}), coverage

    def _build_from_stamp(self, build, stamp_fn, stamp):
        # 计数页的前戳就是快照的前戳；读后的复查仍在 _page，且不跨等待共享。
        if build == self.build and stamp_fn == self.stamp and isinstance(stamp, tuple):
            return self._build_at(stamp)
        return build()

    def build(self):
        if self._closed:
            return self._incomplete("unavailable")
        return self._build_at(self.stamp())

    def _build_at(self, before):
        with self._lock:
            if self._closed:
                return self._incomplete("unavailable")
            cursor, self._cursor = self._cursor, None
        try:
            return self._page(cursor, before)
        except Exception:
            self._totals.clear()
            raise

    def _page(self, cursor, before):
        if None in before:
            if cursor is not None:
                cursor[2].close()
            self._totals.clear()
            return self._incomplete("unavailable")
        marks = dict(zip((self.paths.inbox, self.paths.processing), before, strict=True))
        if cursor is None:
            self._restarted = False
        elif before != cursor[3]:
            cursor[2].close()
            cursor = None
            # 每串续片允许一次即时重启。再次失效交回普通节拍，避免持续写入时热转。
            if self._restarted:
                return self._incomplete("partial")
            self._restarted = True
        now = time.monotonic()
        if cursor is None and now >= self._audit_at:
            self._totals.clear()
            self._audit_at = now + 60.0
        remaining = self.entry_budget

        def count_directory(folder):
            nonlocal remaining, cursor
            key = (folder, marks[folder])
            previous = self._totals.get(folder)
            if previous is not None and previous[0] == key:
                return previous[1]
            with kept_files.readonly_probe_scope(self.paths.root, scope="gateway"):
                if kept_files.active_dir(folder) is not None:
                    count = kept_files.count_dir(folder, "*.json")
                    self._totals[folder] = (key, count)
                    return count
            if cursor is not None and cursor[0] != key:
                cursor[2].close()
                cursor = None
            if cursor is None:
                cursor = (key, 0, os.scandir(folder), before)
            _, count, entries, _ = cursor
            while remaining > 0:
                if self._closed:
                    raise _CountPagePending
                item = next(entries, None)
                if item is None:
                    entries.close()
                    cursor = None
                    self._totals[folder] = (key, count)
                    return count
                remaining -= 1
                if item.name.endswith(".json") and item.is_file():
                    count += 1
            cursor = (key, count, entries, before)
            raise _CountPagePending

        try:
            counts = gateway_request_counts(self.paths, require_readable=True, count_directory=count_directory)
        except _CountPagePending:
            with self._lock:
                if not self._closed:
                    self._cursor, cursor = cursor, None
            return self._incomplete("unavailable" if self._closed else "partial")
        finally:
            if cursor is not None:
                cursor[2].close()
        if self.stamp() != before:
            return self._incomplete("partial")
        self._last_complete = dict(counts)
        return counts, "complete"


def _status_counts_view(server) -> _StatusRequestCounts:
    existing = getattr(server, "status_request_counts_view", None)
    if existing is not None:
        return existing
    with _STATUS_COUNT_VIEWS_LOCK:
        view = getattr(server, "status_request_counts_view", None)
        if view is None:
            view = server.status_request_counts_view = register_gateway_read_view(
                server.paths, _StatusRequestCounts(server.paths))
        return view


# LLM: status 公开，只投影宿主白名单字段：本进程模型调用账本的在途数字、G4/G5 隔离事实、凭据状态码、无凭据回环计数的模板/count/last_at；
#   不投影 owner、请求身份或正文；模型仅公开配置可用布尔值，默认模型名称只给可信来源。
#   派发卡死使用与心跳相同的纯投影及本次pending计数，不领取诊断episode、不触发采集或写盘。
# 函数用途: 汇总公开 Gateway 状态、在途模型调用数、本机凭据状态和本次启动以来的无凭据回环计数，不含请求编号或身份。
# L07 开工前锁忙 503 建议客户端等待的秒数（Retry-After）。
GATEWAY_LOCK_BUSY_RETRY_AFTER_SECONDS = 1


def _effect_status_details(reference):
    details = {}
    if reference is not None:
        identifier_key, status_route = {
            "control": ("operation_id", "/control-status/"),
            "input": ("request_id", "/input-status/"),
            "request": ("request_id", "/result/"),
        }[reference.kind]
        details.update({identifier_key: reference.identifier, "status_path": status_route + reference.identifier})
        if reference.reconciliation_owner:
            details["reconciliation_owner"] = reference.reconciliation_owner
    return details


def send_gateway_lock_busy(handler, error: GatewayLockDeadlineExpired | None = None) -> None:
    started = gateway_request_effect_started() or (error is not None and error.effect_outcome != "not_started")
    outcome = "unknown" if started else "not_started"
    reference = gateway_http_effect_reference() if started else None
    details = _effect_status_details(reference)
    if started:
        message = ("Gateway 写入结果待确认，请通过 status_path 查询原回执。"
                   if reference is not None else "Gateway 已进入写入，结果待确认。请核对原操作状态后再处理。")
    else:
        message = "Gateway 记录正忙，本次未执行，请稍后用同一请求重试。"
    body = hot_json.dumps({"ok": False, "error_code": GatewayLockDeadlineExpired.error_code,
                       "effect_outcome": outcome, "retryable": not started, "message": message, **details},
                      ensure_ascii=False).encode("utf-8")
    handler.close_connection = True
    handler.send_response(503)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    if not started:
        handler.send_header("Retry-After", str(GATEWAY_LOCK_BUSY_RETRY_AFTER_SECONDS))
    handler.send_header("Connection", "close")
    handler.end_headers()
    if getattr(handler, "command", None) != "HEAD":
        handler.wfile.write(body)


def _send_inbox_refused(handler, error: GatewayInboxRefused) -> None:
    if error.error_code == "GATEWAY_INBOX_ADMISSION_BUSY":
        message = "Gateway 入队账本正忙，本次未受理。"
        next_action = "等待 Retry-After 后用同一请求 ID 重试。"
    elif error.error_code == "GATEWAY_INBOX_ADMISSION_UNAVAILABLE":
        message = "Gateway 入队账本无法核验，本次未受理。"
        next_action = "如再次失败，请检查 Gateway 运行日志中的账本错误后再试。"
    elif error.retryable:
        message = "Gateway 待处理队列已达到本次适用的容量，本次未受理。"
        next_action = "等待 Retry-After 后用同一请求 ID 重试。"
    else:
        message = "请求超过入队字节上限，本次未受理。"
        next_action = "缩小请求后以新请求 ID 发送。"
    payload = {"ok": False, "error_code": error.error_code, "effect": error.effect_outcome,
               "effect_outcome": error.effect_outcome, "retryable": error.retryable,
               "message": message, "next_action": next_action, "bound": error.bound, "limit": error.limit,
               "occupied": error.occupied, "requested": error.requested}
    body = hot_json.dumps(payload, ensure_ascii=False).encode("utf-8")
    handler.close_connection = True
    handler.send_response(503 if error.retryable else 413)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    if error.retryable:
        handler.send_header("Retry-After", str(error.retry_after))
    handler.send_header("Connection", "close")
    handler.end_headers()
    handler.wfile.write(body)


def handle_status(handler, server) -> None:
    if server is None:
        handler._send_json(500, {"error": "server not initialized"})
        return
    middleware = server.auth_middleware
    trusted = middleware is None or middleware.check_trusted(
        getattr(handler, "headers", None) or {}, _handler_peer_ip(handler),
    )
    packet = server.status_publisher.read()
    handler._send_payload(200, "application/json; charset=utf-8", packet.trusted if trusted else packet.public)


def collect_gateway_status(server, *, watch_counts=None) -> dict:
    """收集单代宿主状态，仅从原状态源读取；采集线程保有可见性分流前的完整数据。"""
    state, state_load_error = _read_state_report(server.paths.state)
    paths = server.paths
    view, scope = _status_counts_view(server), str(paths.root)

    # 状态发布器与计数视图使用同一节拍。后台采样在既有预算内等待新帧，避免每拍只拿到上一拍的计数。
    counts_snapshot, counts_view = view.read(
        scope, view.build, stamp=view.stamp, wait_fresh_seconds=READ_VIEW_FIRST_WAIT_SECONDS,
    )
    if watch_counts is not None and counts_view["state"] != "ready":
        watch_counts(lambda wake: view.watch_complete_after(scope, counts_snapshot, wake))
    counts = counts_snapshot.data if counts_snapshot is not None else {}
    phase = state.get("status", "unknown")
    if phase == "running":
        # /stop 应答前已原子发表同启动代的停止请求，状态读直接验证该持久事实。
        marker = read_json_snapshot(paths.stop_request, context="gateway.status.stop")
        process = state.get("process_identity") or {"pid": state.get("pid")}
        if isinstance(marker.payload.get("target_process"), dict) and stop_request_targets_process(
                marker.payload, process, process_started_at=state.get("started_at") or 0.0):
            phase = "stopping"
    response = {
        "status": phase,
        "pid": state.get("pid"),
        "uptime": time.time() - state.get("started_at", time.time()),
        "requests": counts,
        "read_views": {"requests": counts_view},
        "runtime_prefix": str(state.get("runtime_prefix") or ""),
        "build_identity": get_build_identity(),
        # S0-1：解释器构建、实际 GIL 与 SQLite 版本/源码标识；SQLite 处在 WAL-reset 缺陷范围内时 warnings 非空。
        "runtime_manifest": runtime_manifest_status(),
        # S0-3：宿主容量画像（C/M/F 及来源）、NOFILE 的 requested/effective/reason 与 §2.2 派生值；非 Gateway 进程为 null。
        "capacity_profile": capacity_profile_status(),
        # S5-9：新工作内存准入闸（requested / effective / reason、可用余量与水位）；非 Gateway 进程为 unarmed。
        "memory_gate": memory_admission_status(),
    }
    in_flight_count, oldest_in_flight_age = model_call_inflight_snapshot()
    response["in_flight_model_call_count"] = in_flight_count
    response["oldest_in_flight_model_call_age_seconds"] = round(oldest_in_flight_age, 3)
    # 派发线程存活与最近一次 tick 直接读进程内账本（不经磁盘）：有 pending 却没人派发时一眼能看出派发已死或卡住。
    health_snapshot = loop_health.snapshot()
    response.update(evaluate_dispatcher_stall(health_snapshot, pending_count=counts.get("pending")))
    # 后台主循环进展年龄与卡死投影（60-TUI 实测后台主循环冻结 41 分钟而 /status 看不出）。
    response.update(evaluate_background_main_stall(health_snapshot))
    # 用量账两项进程内诊断计数同样直接读内存：没绑记账范围的探测次数、用量账里读到的未知用途键。
    response["usage_accounting"] = _usage_accounting_diagnostics()
    # G4/G5：模型命令沙箱对本机 Gateway 端口的隔离事实（applied / unavailable:<原因> / not_applicable），与沙箱对象同一来源。

    response["gateway_isolation"] = attempt_sandbox.gateway_isolation_status(attempt_sandbox.gateway_bound_ports())
    # Layer 3：owner 出站代理状态（not_started / running / closed、计数与最近一次 egress=unavailable:<原因>）；
    #   不含令牌、socket 路径或 owner 列表。

    response["egress"] = egress_status(agent_config=getattr(getattr(server, "agent", None), "config", None))
    middleware = getattr(server, "auth_middleware", None)

    response.update(status_model_summary(server, trusted=True))
    response["uncredentialed_loopback_by_endpoint"] = middleware.uncredentialed_loopback_snapshot() if middleware else {}
    # G2a 凭据状态：只给 ok / unavailable:<原因码>，不给路径、内容或异常文字。
    response["local_credential"] = getattr(server, "local_credential_status", "unavailable:not_prepared")
    # 适配器是否真活着按 adapter.pid 的进程存活判定，状态文件只作补充；事实读取失败不影响 /status 本身。
    # 通知机器人不归适配器进程管，单独说明配好没有、凭证用起来怎么样；这里只读内存，不联网。
    try:
        response.update(adapter_process_facts(server.paths))
        if server.agent is not None:
            response["notify_bot"] = notify_bot_facts(server.agent.config, server.agent.channel_registry.adapter_for(NOTIFY_CHANNEL))
    except Exception as exc:  # noqa: BLE001 - 状态页不能因为适配器事实读取失败而 500
        response["adapter_facts_error"] = runtime_error_report(exc, context="gateway.status.adapter_facts")
    # S0-5：常开的轻量健康观测；读取失败只记错误码，状态页本身不能因此 500。
    try:

        response["health"] = status_health_module.status_health(server)
    except Exception as exc:  # noqa: BLE001 - 健康观测失败不影响状态页
        response["health_error"] = runtime_error_report(exc, context="gateway.status.health")
    if state_load_error:
        response["state_load_error"] = state_load_error
    if isinstance(state.get("server_error"), dict):
        response["server_error"] = state["server_error"]
    # 安全重启排空阶段（turn_wait/tool_drain/cancelled）只做展示投影，状态源在 restart_service。
    if isinstance(state.get("restart_drain"), dict):
        response["restart_drain"] = state["restart_drain"]
    return response


# LLM: 文件缺失与坏JSON分开报告；只读状态，不创建目录或把解析失败改成健康状态。
# 函数用途: 读取Gateway状态及结构化错误，供HTTP展示实际可用性。
def _read_state_report(state_path) -> tuple[dict, dict[str, Any] | None]:
    try:
        payload = json.loads(settled_bytes(state_path, _read_raw_file_bytes))
    except FileNotFoundError:
        return {}, None
    except (json.JSONDecodeError, OSError, UnicodeDecodeError) as exc:
        return {}, _state_load_error(state_path, exc)
    if isinstance(payload, dict):
        return payload, None
    return {}, _state_load_error(
        state_path,
        ValueError(f"gateway state JSON root is {type(payload).__name__}, expected object"),
    )


# LLM: 复用runtime_error_report保留原类型和上下文，不解析异常文案裁决安全或修改状态。
# 函数用途: 为状态读取失败附上可复核路径诊断。
def _state_load_error(state_path, exc: BaseException) -> dict[str, Any]:
    report = runtime_error_report(exc, context="gateway.http_state.read")
    report["path"] = str(state_path)
    return report


def _request_resource_available(handler, server, request_id: str) -> bool:
    if server is None:
        handler._send_json(500, {"error": "server not initialized"})
        return False
    if not request_id or "/" in request_id or "\\" in request_id:
        handler._send_json(400, {"error": "invalid request id"})
        return False
    return True


# LLM: 原canonical终态优先及原owner ACL保持；pending等待只沿同次server传入，不往原权限DTO塞新身份或修队列。
# 函数用途: 返回当前用户可见的原请求结果，仍在队列时附只读C隔离等待。
def handle_result(handler, server, *, terminal_only: bool = False) -> None:
    request_id = handler.path[len("/result/"):]
    if not _request_resource_available(handler, server, request_id):
        return
    if terminal_only:
        # SSE 本拍未发现终态且仍有活动记录时，仅继续等待。实际交付依然经过下方原归属门。
        basename = f"{request_id}.json"
        paths = server.paths
        if not gateway_record_exists(paths.terminal / basename) and (
            gateway_record_exists(paths.processing / basename) or gateway_record_exists(paths.inbox / basename)
        ):
            return
    access = _result_access(handler, request_id)
    if _send_archived_terminal_result(
        handler,
        server,
        access,
    ):
        return
    if _send_pending_state(handler, server.paths.processing, "processing", access):
        return
    if _send_pending_state(handler, server.paths.inbox, "queued", access):
        return
    # 看处理中的时候还没领走，看排队的时候已经领走了：再看一眼处理中，不能回“没有这个请求”。
    if _send_pending_state(handler, server.paths.processing, "processing", access):
        return
    # 终态可能在两次热队列检查之间提交，再读一次 canonical；独立 response
    # 或 done/failed 投影永远不能把请求提升为完成。热队列都没有时才查封存索引（原件已封存删除的老请求）。
    if _send_archived_terminal_result(
        handler,
        server,
        access,
        include_sealed=True,
    ):
        return
    # 领取后可能又退回，前面分开看的三个位置都可能恰好错过它。
    paths = server.paths
    name = f"{request_id}.json"
    if _send_result_wait(handler, access, (paths.inbox / name, paths.processing / name, paths.terminal / name)):
        return
    _send_request_denial(handler, 404, "not found", request_id)


# LLM: Input delivery status is authorized from the stored authenticated prepared request, not
# caller-supplied owner fields. It exposes the stable ingress state without creating a model job.
# 函数用途: 返回一条普通消息是在活动回合等待、已消费、已排队还是终态未知。
def handle_input_status(handler, server) -> None:
    request_id = handler.path[len("/input-status/") :]
    if not _request_resource_available(handler, server, request_id):
        return
    try:
        receipt = read_gateway_input_receipt(server.paths, request_id, snapshot_only=True)
    except (OSError, sqlite3.Error, DataCorruptionError) as exc:
        handler._send_json(503, {
            "error": "输入回执暂时无法核验。",
            "error_code": "INPUT_STATUS_UNAVAILABLE",
            "reason": getattr(exc, "reason_code", None) or type(exc).__name__,
            "request_id": request_id,
            "effect_outcome": "not_started",
            "next_action": "通过原 request_id 重读输入状态。",
        })
        return
    if receipt is None:
        _send_request_denial(handler, 404, "not found", request_id)
        return
    access = _result_access(handler, request_id)
    if not _can_read_payload(receipt.prepared_request, access.user_id, access.permission, access.channel):
        _send_request_denial(handler, 403, "forbidden", request_id)
        return
    handler._send_json(200, gateway_http_input_status_payload(receipt))


def _result_wait_owner(payload: dict, access: _ResultAccessContext) -> bool:
    """等待回执只认原请求的认证用户和渠道。旧正文的兼容规则不赋予等待权限。"""
    metadata = payload.get("metadata")
    channel = _normalized_channel(access.channel)
    return (payload.get("id") == access.request_id and isinstance(metadata, dict)
            and isinstance(access.user_id, str) and access.user_id.strip() not in {"", "anonymous"}
            and payload.get("user_id") == access.user_id and metadata.get("user_id", access.user_id) == access.user_id
            and isinstance(access.channel, str) and channel not in {"", "unknown"}
            and isinstance(metadata.get("channel"), str)
            and _normalized_channel(metadata["channel"]) == channel)


def _result_wait_access(paths: tuple[Path, ...], access: _ResultAccessContext) -> _FinishedRequestAccess:
    """移动中的请求也须核实原请求身份。任何一份原件归属不符都不能透露等待状态。"""
    from .gateway_state_bounds import GATEWAY_RECORD_MAX_BYTES

    try:
        records = kept_files.gateway_request_records(paths, max_bytes=GATEWAY_RECORD_MAX_BYTES)
        if not records:
            return _FinishedRequestAccess.NOT_FOUND
        for raw in records:
            payload = json.loads(raw)
            if not isinstance(payload, dict) or not _result_wait_owner(payload, access):
                return _FinishedRequestAccess.DENIED
            validated_gateway_request_fingerprint(payload, access.request_id)
    # keep: 原件暂不可读时不能证明归属，不向客户端暴露存储位置或取数错误。
    except (OSError, sqlite3.Error, ValueError, DataCorruptionError, RecursionError):
        return _FinishedRequestAccess.DENIED
    return _FinishedRequestAccess.ALLOWED


def _send_result_wait(handler, access, paths) -> bool:
    state = _result_wait_access(paths, access)
    if state is _FinishedRequestAccess.NOT_FOUND:
        return False
    if state is _FinishedRequestAccess.ALLOWED:
        _send_record_busy(handler, access.request_id)
    else:
        _send_request_denial(handler, 403, "forbidden", access.request_id)
    return True


# 函数用途: 请客户端稍后按原编号再查，结果查询须先确认原请求归属。
def _send_record_busy(handler, request_id: str) -> None:
    handler._send_json(503, {"request_id": request_id, "ok": False, "status": "waiting",
                             "error_code": "GATEWAY_LOCK_BUSY", "effect_outcome": "not_started",
                             "next_action": "稍后按原 request_id 重新读取。请勿重发任务。"})


# 规范归档已包含完整答复，显示端直接读取，响应投影由独立维修循环维护。
def _send_archived_terminal_result(
    handler,
    server,
    access: _ResultAccessContext,
    *,
    include_sealed: bool = False,
) -> bool:
    paths = server.paths
    archive_path = paths.terminal / f"{access.request_id}.json"
    # 原件优先；原件缺失时只有历史读口（include_sealed）才查封存索引，在途轮询不打开索引。
    loose = gateway_record_exists(archive_path)
    if not loose and not include_sealed:
        return False
    terminal_report = read_gateway_terminal_envelope_report(
        archive_path,
        request_id=access.request_id,
        context="gateway.http_terminal_archive.read",
        include_sealed=include_sealed,
    )
    payload = terminal_report.payload
    if terminal_report.lock_busy or terminal_report.transient:
        if _result_wait_access((archive_path,), access) is not _FinishedRequestAccess.ALLOWED:
            _send_request_denial(handler, 403, "forbidden", access.request_id)
            return True
        pending = isinstance(terminal_report.source_error, GatewayArchiveCoveragePending)
        handler._send_json(503, {
            "request_id": access.request_id,
            "ok": False,
            "status": "initializing" if pending else "waiting",
            "error_code": "GATEWAY_ARCHIVE_INDEX_PENDING" if pending else "GATEWAY_LOCK_BUSY",
            "effect_outcome": "not_started",
            "next_action": "稍后重新查询原请求的结果。请勿重发任务。",
        })
        return True
    if not loose and terminal_report.load_error is None and not payload:
        return False
    if terminal_report.load_error is not None:
        # 归档读不出时同样在"降匿名读路径"上：普通用户拿 403、管理员拿 500 + 诊断。403 那一侧
        # 必须与同一端点其它拒绝同口径带码，否则客户端在"归档坏掉"时又只能靠状态码猜；
        # _denial_body 只在"强制档 + 回环 + 没带凭据"为真，而那一格普通用户恒走 403，管理员侧不受影响。
        status = 500 if _all_user_access(access) else 403
        body = {"error": "terminal result unavailable", "request_id": access.request_id}
        if _all_user_access(access):
            body.update(error_code="GATEWAY_TERMINAL_RECORD_UNAVAILABLE", effect_outcome="none",
                        next_action="核对原终态归档和 result_load_error 后重试读取；不要重发原任务。",
                        result_load_error=terminal_report.load_error)
        handler._send_json(status, _denial_body(handler, body))
        return True
    if not _can_read_payload(payload, access.user_id, access.permission, access.channel):
        _send_request_denial(handler, 403, "forbidden", access.request_id)
        return True
    if terminal_report.durability_pending:
        if not _result_wait_owner(payload, access):
            _send_request_denial(handler, 403, "forbidden", access.request_id)
            return True
        handler._send_json(202, {"request_id": access.request_id, "status": "waiting",
                                 "status_phase": "closing",
                                 "status_message": "原终态已写入，正在确认持久提交。请查询原请求，无需重发。"})
        return True
    terminal_response = payload.get("terminal_response")
    if not isinstance(terminal_response, dict) or not terminal_response:
        handler._send_json(
            500,
            {"error": "terminal response is missing", "request_id": access.request_id},
        )
        return True
    handler._send_json(200, _archived_result_body(server, access, terminal_response))
    return True


# LLM: 读权限决定完整结果还是公开投影；管理员完整结果附续跑指向（结构化投影，不复制正文），公开投影不带这个键，
#   IM/TUI 展示不变。agent 取自 Gateway server（本机主账号的会话档案）：管理员看其他 owner 的请求时读不到对方档案，
#   按无续跑处理（已知局限，见 DESIGN_LEDGER contref 节）。
# 函数用途: 生成归档终态结果的返回体。
def _archived_result_body(server, access: _ResultAccessContext, terminal_response: dict) -> dict:
    if not _all_user_access(access):
        return _public_result(terminal_response)
    result = dict(project_gateway_result_for_delivery(terminal_response))
    projection = _continuation_result_projection(getattr(server, "agent", None), access.request_id)
    if projection:
        result["continuation"] = projection
    return result


# LLM: 管理员完整结果附「有续跑，最终回复见 …」的结构化指向；读取失败按无续跑处理，不影响原结果。
#   公开投影（IM/TUI 公开面）不带这个键，展示行为不变。
# 函数用途: 给管理员分支读一次续跑关联投影；无关联或读不到返回 None。
def _continuation_result_projection(agent: object | None, request_id: str) -> dict | None:
    if agent is None:
        return None
    try:
        return read_continuation_projection(agent, request_id)
    except Exception:
        return None


# LLM: progress 读取沿用 result 的请求 owner 鉴权；chunk 正文和 response 都不能自证身份。
#   记录不存在回 404、存在但无权限保持 403，与 /result、/input-status 同口径；两种拒绝都经
#   _denial_body 补"缺本机凭据"码，客户端不再需要从 403 里猜"记录不存在"。
# 函数用途: 按行游标返回当前 request 已启用的 typed 工具进度。
# LLM: 轮询者的当前权限只解析一次，展示标志不继承被读请求的管理员能力，也不改变读取ACL；
#   唯一例外是 IM 查看者就是该请求自己的通道和用户，且请求受理时冻结了 host_path_display=full（S12）。
# 函数用途: 按本次查看者投影有界进度事件。
def handle_progress(handler, server) -> None:
    parsed = urlsplit(handler.path)
    request_id = parsed.path[len("/progress/") :]
    if not _request_resource_available(handler, server, request_id):
        return
    access = _result_access(handler, request_id)
    user_id, permission = access.user_id, access.permission
    access_state = _can_read_finished_request(server.paths, access)
    if access_state is _FinishedRequestAccess.NOT_FOUND:
        _send_request_denial(handler, 404, "not found", request_id)
        return
    if access_state is _FinishedRequestAccess.BUSY:
        _send_record_busy(handler, request_id)
        return
    if access_state is not _FinishedRequestAccess.ALLOWED:
        _send_request_denial(handler, 403, "forbidden", request_id)
        return
    query = parse_qs(parsed.query, keep_blank_values=True)
    include = frozenset(value.strip() for item in query.get("include", []) for value in item.split(",") if value.strip())
    if include - {"assistant_text_delta", "assistant_text_reset", "assistant_text_done", "workflow_step_progress"}:
        handler._send_json(400, {"error": "unknown progress include", "error_code": "INVALID_PROGRESS_INCLUDE"})
        return
    raw_since = query.get("since", ["0"])[0]
    try:
        since = max(0, int(raw_since))
    except (TypeError, ValueError):
        handler._send_json(400, {"error": "since must be a non-negative integer"})
        return
    channel = _request_channel(handler)[1]
    preserve_host_paths = host_paths_visible_to_viewer(
        channel, can_access_all_users=permission is None or permission.can_access_all_users,
        chat_type=(getattr(handler, "headers", {}) or {}).get("X-Channel-Chat-Type", "")
    ) or _progress_viewer_keeps_frozen_host_paths(server.paths, request_id, user_id, channel)
    try:
        lines, next_cursor = read_request_progress_lines(server.paths, request_id, since)
    except ProgressArchiveUnavailable:
        handler._send_json(503, {"request_id": request_id, "error_code": "GATEWAY_PROGRESS_SOURCE_UNAVAILABLE",
                                 "events": [], "next": since})
        return
    events, next_cursor = _project_public_progress_rows(
        lines, channel=channel, include=include, preserve_host_paths=preserve_host_paths, next_cursor=next_cursor,
    )
    handler._send_json(
        200,
        {"request_id": request_id, "events": events, "next": next_cursor},
    )


# LLM: S12 只读被读请求受理时冻结的 host_path_display；仅对 IM 主动通道（查看者规则在这里恒为 basename）且查看者
#   就是该请求自己的通道和用户（IM 适配层替原私聊轮询）时沿用 full。本机/HTTP 查看者仍只按当前查看者裁决，
#   不继承历史请求资格。记录缺失、读不出或身份不同一律按否；读取 ACL 不变。
# 函数用途: 判断一次进度读取是否沿用请求冻结的完整路径展示。
def _progress_viewer_keeps_frozen_host_paths(paths, request_id: str, user_id: str, channel: str) -> bool:
    if str(channel or "").strip().lower() not in PROACTIVE_PUSH_CHANNELS:
        return False
    for folder in (paths.processing, paths.inbox, paths.terminal, paths.done, paths.failed):
        request_path = folder / f"{request_id}.json"
        report = read_json_snapshot(request_path, context="gateway.http_progress_display.read")
        if report.load_error is not None:
            return False
        payload = report.payload
        if not payload:
            continue
        metadata = payload.get("metadata") if isinstance(payload.get("metadata"), dict) else {}
        return (gateway_request_preserves_host_paths(payload)
                and str(metadata.get("channel") or "").strip().lower() == str(channel or "").strip().lower()
                and str(payload.get("user_id") or "").strip() == str(user_id or "").strip())
    return False


# LLM: One pure projection for legacy polling and durable SSE; no transport changes the whitelist, redaction or ordering.
# 函数用途: 用同一白名单投影完整原始行，轮询与流式返回完全相同的安全事件。
def _project_public_progress_rows(lines, *, channel="", include=frozenset(), preserve_host_paths=False, next_cursor=0):
    events: list[dict[str, object]] = []
    for line in lines:
        try:
            row = json.loads(line)
        except (json.JSONDecodeError, TypeError):
            continue
        if not isinstance(row, dict):
            continue
        if not isinstance(row.get("kind"), str):
            continue
        if row.get("kind") == "process_settings":
            if row.get("verbose_level") in {"off", "on", "full", "stream"}:
                events.append({"kind": "process_settings", "verbose_level": row["verbose_level"]})
            continue
        if row.get("kind") in {"assistant_text_delta", "assistant_text_reset", "assistant_text_done", "workflow_step_progress"}:
            extension = _public_progress_extension(row, include=include, channel=channel, preserve_host_paths=preserve_host_paths)
            if extension is not None:
                events.append(extension)
            continue
        if row.get("kind") == "assistant_commentary":
            # Model commentary is safe at every verbose level only after the
            # same user-facing projection used by final channel delivery.
            # 本机私有通道保留宿主绝对路径（用户要能直接复制），外部通道仍收敛成 basename。
            text = project_host_paths_for_channel(
                project_user_reply(row.get("text", "")).content,
                channel,
                preserve_host_paths=preserve_host_paths,
            ).strip()
            if text:
                events.append({"kind": str(row["kind"]), "text": text,
                               **_public_committed_call(row, include=include),
                               **_progress_preview_limit(row),
                               **_progress_update_time(row),
                               **({"level": "stream"} if row.get("verbose_level") == "stream" else {})})
            continue
        if row.get("kind") == "progress_oversize":
            events.append({"kind": "progress_oversize", "line": row.get("line"), "bytes": row.get("bytes")})
            continue
        if row.get("kind") == "permission_requested":
            permission_event = _public_permission_request_event(row, channel, preserve_host_paths=preserve_host_paths)
            if permission_event is not None:
                events.append(permission_event)
            continue
        if row.get("kind") == "permission_resolved":
            # 与完整请求 DTO 使用同一私有通道判据；决议只关闭原等待框，不创建授权。
            if host_paths_visible_to_viewer(channel, can_access_all_users=False):
                try:
                    events.append({"kind": "permission_resolved", **ToolApprovalDecision.from_mapping(row).to_dict()})
                except (TypeError, ValueError, OverflowError):
                    pass
            continue
        if row.get("kind") == "model_liveness":
            progress = row.get("progress")
            if isinstance(progress, dict) and progress.get("wait_state") == "model_response":
                events.append({"kind": "model_liveness", "level": "stream" if row.get("verbose_level") == "stream" else "minimal",
                               **{key: progress[key] for key in ("model_call_id", "phase", "wait_state", "elapsed_seconds") if key in progress},
                               **_progress_preview_limit(row), **_progress_update_time(row)})
            continue
        if row.get("kind") == "runtime_progress":
            runtime_event = _public_runtime_progress_event(
                row,
                channel=channel,
                preserve_host_paths=preserve_host_paths,
            )
            if runtime_event is not None:
                events.append(runtime_event)
            continue
        if row.get("kind") != "tool_progress":
            continue
        level = str(row.get("verbose_level") or "off")
        progress = row.get("progress")
        if row.get("heartbeat") is True and isinstance(progress, dict) and progress.get("wait_state") == "handler_result":
            events.append({"level": "stream" if level == "stream" else "minimal", "kind": "tool_liveness",
                           **{key: progress[key] for key in ("call_id", "round", "call_index", "tool", "phase", "status", "elapsed_seconds", "wait_state") if key in progress},
                           **_progress_preview_limit(row), **_progress_update_time(row)})
            continue
        if level not in {"on", "full", "stream"} or not isinstance(progress, dict):
            continue
        events.append({"level": level, **progress, **_progress_preview_limit(row), **_progress_update_time(row), "kind": "tool_progress"})
    return events, next_cursor


_IPV4_ADDR_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
_UNSAFE_PROGRESS_MARKERS = (
    "http://",
    "https://",
    "url=",
    "host=",
    "error=",
    "<html",
    "</html>",
    "traceback",
)
_PUBLIC_TURN_END_REASONS = TURN_END_REASONS | frozenset(
    {"cancelled", "stopped", "unfinished", "failed", "work_pending"}
)


def _clean_runtime_progress_scalar(
    value: object,
    *,
    is_private_viewer: bool,
    channel: str,
    preserve_host_paths: bool,
) -> str:
    """清洗 runtime_progress 字符串标量；非私有通道屏蔽 URL、主机、IP 与原始错误片段。"""
    if not isinstance(value, str) or not value.strip():
        return ""
    cleaned = project_host_paths_for_channel(
        value.strip(),
        channel,
        preserve_host_paths=preserve_host_paths,
    )
    sanitized = str(redact_sensitive_value(cleaned) or "").strip()
    if not sanitized:
        return ""
    if not is_private_viewer:
        lower = sanitized.lower()
        if "\n" in sanitized or "\r" in sanitized:
            return ""
        if any(marker in lower for marker in _UNSAFE_PROGRESS_MARKERS) or _IPV4_ADDR_RE.search(sanitized):
            return ""
    return sanitized[:120]


def _safe_structured_runtime_progress_text(
    *,
    safe_retry: dict[str, object] | None,
    safe_queue: dict[str, object] | None,
) -> str:
    """仅从已白名单化的 retry/provider_queue 结构字段重建安全中文提示，绝不透传自由文本。"""
    if safe_retry:
        if safe_retry.get("final") is True:
            err_code = str(safe_retry.get("error_code") or "").strip()
            return (
                gateway_client_error_message(err_code)
                if err_code
                else "模型接口持续不可用，已到本轮自动重试总时长上限，本轮已停止。"
            )
        layer = "连接" if safe_retry.get("scope") == "transport" else "模型回合"
        attempt = safe_retry.get("attempt")
        total = safe_retry.get("total")
        wait = safe_retry.get("wait_seconds")
        http_status = safe_retry.get("http_status")
        if type(attempt) is int and type(total) is int and total > 0:
            counter = f"{layer} {attempt}/{total}"
        elif type(attempt) is int and attempt > 0:
            counter = f"{layer} 第 {attempt} 次"
        else:
            counter = layer
        status_suffix = f"（HTTP {http_status}）" if type(http_status) is int else ""
        if safe_retry.get("error_type") == "ProviderRetryBlocked":
            wait_clause = (
                f"，预计 {float(wait):g} 秒后继续"
                if type(wait) in (int, float) and float(wait) > 0
                else ""
            )
            return f"正在等待同端点共享退避放行{wait_clause}{status_suffix}（{counter}）"
        wait_clause = (
            f"，{float(wait):g} 秒后自动重连"
            if type(wait) in (int, float) and float(wait) > 0
            else ""
        )
        return f"模型服务暂时不可用{wait_clause}{status_suffix}（{counter}）"
    if safe_queue:
        phase = str(safe_queue.get("phase") or "")
        base = {
            "waiting": "模型接口排队中",
            "admitted": "模型接口排队结束，正在请求",
            "cancelled": "模型接口排队已结束",
        }.get(phase, "")
        pos = safe_queue.get("queue_position")
        if phase == "waiting" and type(pos) is int and pos > 0:
            return f"{base}（第 {pos} 位）"
        return base
    return ""


# LLM: runtime_progress 非私有通道只允许结构化 retry/provider_queue 并按白名单重建正文；
#   自由文本-only 行只在本地私有通道放行，防止非 rich 的 on_chunk(text) 兜底把内部 URL/IP/原始异常送到 /progress 与 SSE。
# 函数用途: 让 Feishu/IM 轮询与 SSE 客户端只接收安全结构化的退避与排队进度，不泄露内部端点或原始异常。
def _public_runtime_progress_event(
    row: dict[str, object],
    *,
    channel: str,
    preserve_host_paths: bool = False,
) -> dict[str, object] | None:
    is_private_viewer = host_paths_visible_to_viewer(channel, can_access_all_users=False)
    retry = row.get("retry") if isinstance(row.get("retry"), dict) else None
    provider_queue = row.get("provider_queue") if isinstance(row.get("provider_queue"), dict) else None
    if not is_private_viewer and retry is None and provider_queue is None:
        return None
    raw_level = row.get("verbose_level")
    if isinstance(raw_level, str) and raw_level in {"off", "on", "normal", "full", "stream"}:
        level = raw_level
    else:
        level = "normal" if (retry is not None or provider_queue is not None) else "off"
    if retry is None and provider_queue is None and level not in {"on", "normal", "full", "stream"}:
        return None

    safe_retry: dict[str, object] = {}
    if retry is not None:
        for key in ("scope", "error_type", "error_code", "stage", "reason", "cause_code"):
            cleaned = _clean_runtime_progress_scalar(
                retry.get(key),
                is_private_viewer=is_private_viewer,
                channel=channel,
                preserve_host_paths=preserve_host_paths,
            )
            if cleaned:
                safe_retry[key] = cleaned
        for key in ("attempt", "total"):
            value = retry.get(key)
            if type(value) is int and value >= 0:
                safe_retry[key] = value
        http_status = retry.get("http_status")
        if type(http_status) is int and 100 <= http_status <= 599:
            safe_retry["http_status"] = http_status
        wait_seconds = retry.get("wait_seconds")
        if type(wait_seconds) in (int, float) and math.isfinite(float(wait_seconds)) and float(wait_seconds) >= 0:
            safe_retry["wait_seconds"] = round(float(wait_seconds), 3)
        if type(retry.get("final")) is bool:
            safe_retry["final"] = retry["final"]

    safe_queue: dict[str, object] = {}
    if provider_queue is not None:
        phase = provider_queue.get("phase")
        if isinstance(phase, str) and phase in {"waiting", "admitted", "cancelled"}:
            safe_queue["phase"] = phase
        for key in ("admission_wait_reason", "reason"):
            cleaned = _clean_runtime_progress_scalar(
                provider_queue.get(key),
                is_private_viewer=is_private_viewer,
                channel=channel,
                preserve_host_paths=preserve_host_paths,
            )
            if cleaned:
                safe_queue[key] = cleaned
        for key in ("wait_seconds", "timeout_seconds"):
            value = provider_queue.get(key)
            if type(value) in (int, float) and math.isfinite(float(value)) and float(value) >= 0:
                safe_queue[key] = round(float(value), 3)
        for key in ("queue_position", "queued_count"):
            value = provider_queue.get(key)
            if type(value) is int and value >= 0:
                safe_queue[key] = value

    if not is_private_viewer and not safe_retry and not safe_queue:
        return None

    if is_private_viewer:
        raw_text = str(row.get("text") or "")
        sanitized_text = project_host_paths_for_channel(
            project_user_reply(raw_text).content,
            channel,
            preserve_host_paths=preserve_host_paths,
        )
        sanitized_text = str(redact_sensitive_value(sanitized_text) or "").strip()[:500]
        if not sanitized_text and (safe_retry or safe_queue):
            sanitized_text = _safe_structured_runtime_progress_text(
                safe_retry=safe_retry or None,
                safe_queue=safe_queue or None,
            )[:500]
    else:
        sanitized_text = _safe_structured_runtime_progress_text(
            safe_retry=safe_retry or None,
            safe_queue=safe_queue or None,
        )[:500]

    event: dict[str, object] = {"kind": "runtime_progress", "verbose_level": level}
    if sanitized_text:
        event["text"] = sanitized_text
    if safe_retry:
        event["retry"] = safe_retry
    if safe_queue:
        event["provider_queue"] = safe_queue
    if "text" not in event and "retry" not in event and "provider_queue" not in event:
        return None
    event.update(_progress_preview_limit(row))
    event.update(_progress_update_time(row))
    return event


def _public_committed_call(row: dict, *, include: frozenset[str]) -> dict:
    """仅透传公开候选已有的调用编号，不公开其余执行来源字段。"""
    if not include.intersection({"assistant_text_delta", "assistant_text_reset", "assistant_text_done"}):
        return {}
    source = row.get("model_source")
    call = source.get("call_id") if isinstance(source, dict) else None
    if isinstance(call, str) and call.strip() and len(call) <= 240:
        return {"model_source": {"call_id": call}}
    return {}


# LLM: 扩展事件必须显式订阅；只投影合同键，正文增量仍由 writer 的跨块脱敏门负责。
# 函数用途: 让 Web 读取新事件，同时保持不带 include 的 IM 轮询完全不受影响。
def _public_progress_extension(row: dict, *, include: frozenset[str], channel: str, preserve_host_paths: bool = False) -> dict | None:
    kind = row.get("kind")
    if kind == "workflow_step_progress":
        step = workflow_step_event(row.get("workflow_step"))
        if kind not in include or not step:
            return None
        return {**step, "kind": kind}
    if kind not in include and "assistant_text_delta" not in include:
        return None
    if row.get("verbose_level", row.get("level")) != "stream":
        return None
    call_id = row.get("model_call_id")
    if not isinstance(call_id, str) or not call_id.strip():
        return None
    event = {"kind": kind, "model_call_id": call_id}
    if kind == "assistant_text_reset":
        if not isinstance(row.get("reason"), str) or row["reason"] not in {"retry", "cancel", "tool_call", "superseded"}:
            return None
        event["reason"] = row["reason"]
    else:
        if type(row.get("seq")) is not int or row["seq"] < 0:
            return None
        event["seq"] = row["seq"]
        if kind == "assistant_text_delta":
            if not isinstance(row.get("text"), str):
                return None
            event.update(text=project_host_paths_for_channel(redact_sensitive_value(row["text"]), channel,
                preserve_host_paths=preserve_host_paths), level="stream")
    return redact_sensitive_value(event)


# LLM: 字符上限只由宿主 stream event 投影，不能从模型正文提取；畸形字段不下发，原记录和候选正文不改变。
# 函数用途: 把实际配置的短窗口上限带到 IM 投递端，防止配置只在一端生效。
def _progress_preview_limit(row: dict[str, object]) -> dict[str, int]:
    value = row.get("preview_max_chars")
    return {"preview_max_chars": value} if type(value) is int and 1 <= value <= 8000 else {}


# LLM: 更新时间来自宿主 chunk 事件，不采纳模型文字；合法带时区 ISO 时间才能进入公开投影。
# 函数用途: 将实际执行侧更新时间交给短窗口，避免用适配器的轮询时间伪装执行端活动。
def _progress_update_time(row: dict[str, object]) -> dict[str, str]:
    value = row.get("updated_at")
    if not isinstance(value, str) or len(value) > 40:
        return {}
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return {}
    return {"updated_at": value} if parsed.tzinfo is not None else {}


# LLM: 原请求ACL先通过；仅原私有通道判据允许完整且重新校验的DTO，管理员/路径展示标志不能给外部IM完整审批。
# 函数用途: 生成原摘要，并为私有TUI保留可写回同一等待方的规范审批对象。
def _public_permission_request_event(row: dict, channel: str, *, preserve_host_paths: bool = False) -> dict[str, object] | None:
    permission = row.get("permission")
    if not isinstance(permission, dict):
        return None
    tool = str(permission.get("tool_name") or "").strip()
    if not tool:
        return None
    summary = project_host_paths_for_channel(
        project_user_reply(str(permission.get("description") or "")).content,
        channel,
        preserve_host_paths=preserve_host_paths,
    )
    summary = " ".join(summary.split())[:200] or tool
    event = {"kind": "permission_requested", "tool": tool, "summary": summary}
    if host_paths_visible_to_viewer(channel, can_access_all_users=False):
        try:
            event["permission"] = ToolApprovalRequest.from_mapping(permission).to_dict()
        except (TypeError, ValueError, OverflowError):
            pass
    return event


# LLM: 原ACL/坏JSON拒门先于等待投影；原权限DTO不含server，须由handle_result运输同次server；无payload不猜owner，不修队列。
# 函数用途: 将仍在排队或处理的原请求状态与同源C等待返回已获准客户端。
def _send_pending_state(handler, folder, status: str, access: _ResultAccessContext) -> bool:
    request_path = folder / f"{access.request_id}.json"
    if not gateway_record_exists(request_path):
        return False
    observed = read_json_snapshot(request_path, context="gateway.http_pending.read")
    payload, request_load_error = observed.payload, observed.load_error
    if not payload and request_load_error is None:
        return _send_result_wait(handler, access, (request_path,))
    if observed.lock_busy or observed.transient:
        if not _send_result_wait(handler, access, (request_path,)):
            _send_request_denial(handler, 403, "forbidden", access.request_id)
        return True
    # 请求记录损坏时无法证明 owner；普通用户必须 fail-closed，不能顺带拿到
    # load report 中的服务器路径。管理员仍保留完整诊断视图。
    can_read = (
        _can_read_payload(payload, access.user_id, access.permission, access.channel)
        if payload else _all_user_access(access)
    )
    if not can_read:
        _send_request_denial(handler, 403, "forbidden", access.request_id)
        return True
    response = {"status": status, "request_id": access.request_id}
    if payload and request_load_error is None:
        for key in ("status_phase", "status_message", "updated_at", "tool_rounds"):
            if key in payload:
                response[key] = payload[key]
        if "model_wait_closeout" in payload:
            model_wait = read_model_wait_closeout(payload)
            phase = model_wait["phase"] if model_wait else None
            if phase in {"stop", "timeout"}:
                response["model_wait_closeout"] = {
                    "phase": phase,
                    "error_code": "INTERRUPTED" if phase == "stop" else "PROVIDER_TIMEOUT",
                    "physical_pending": True,
                    **({"reason": model_wait["reason"]} if "reason" in model_wait else {}),
                }
    if request_load_error:
        response["request_load_error"] = request_load_error
    handler._send_json(202, response)
    return True


# LLM: 只读取原访问上下文的全用户能力，调用者不得用此投影创建权限或替代身份认证。
# 函数用途: 统一判断结果读取是否沿原管理员范围允许跨用户查看。
def _all_user_access(access: _ResultAccessContext) -> bool:
    return access.permission is None or access.permission.can_access_all_users


_PUBLIC_RESULT_FIELDS = (
    "id",
    "request_id",
    "kind",
    "ok",
    "status",
    "turn_phase",
    "turn_end_reason",
    "status_phase",
    "status_message",
    "updated_at",
    "created_at",
    "started_at",
    "ended_at",
    "duration_seconds",
    "response",
    "error_code",
    "user_error",
    "backend",
    "used_memories",
    "tool_rounds",
    "attempts",
    "current_context_token_estimate",
    "prompt_token_estimate",
    "runtime_injection_token_estimate",
    "turn_token_estimate",
    "cumulative_token_estimate",
    "model_accounted_input_tokens",
    "model_output_tokens",
    "model_total_tokens",
    "model_cached_input_tokens",
    "model_cache_creation_input_tokens",
    "model_provider_usage_call_count",
    "model_estimated_usage_call_count",
    # LLM: 公开结果保留 provider/estimated 原始分栏，客户端不得从兼容总数反推计费真值。
    "model_usage_breakdown",
    "memory_resume_context_injected",
    "memory_resume_context_matches",
    "memory_resume_context_token_estimate",
    "conversation_persist_degraded",
)


# LLM: USER 的 HTTP result 是对内部 response record 的白名单投影；新增运行字段
# 默认不公开，但无正文的模型 token/cache 计数可供当前 owner 成本观测。channel_delivery.host_notices 是宿主写给
# 本用户的提示（IM 适配层渲染在正文前），同样公开。
# 函数用途: 保留客户端需要的状态/正文/计数，同时移除路径、lease、prompt 和内部错误细节。
def _public_result(result: dict) -> dict[str, object]:
    result = project_gateway_result_for_delivery(result)
    # 操作核验只转发已清洗的公开投影，不在 HTTP 层重建 call、路径或副作用引用。
    public = {key: result[key] for key in _PUBLIC_RESULT_FIELDS if key in result}
    raw_turn_end = public.get("turn_end_reason")
    if isinstance(raw_turn_end, str) and raw_turn_end.strip().lower() in _PUBLIC_TURN_END_REASONS:
        public["turn_end_reason"] = raw_turn_end.strip().lower()
    else:
        public.pop("turn_end_reason", None)
        if result_turn_end_reason(result) == "max-tokens":
            public["turn_end_reason"] = "max-tokens"
    if result.get("status") == "work_pending":
        public["error"] = ""
        work = result.get("foreground_work")
        if isinstance(work, dict) and work.get("foreground_ended") is True and work.get("work_pending") is True:
            public["foreground_work"] = {"foreground_ended": True, "work_pending": True}
    if result.get("error_code") == OPERATION_VERIFICATION_FAILED:
        public.update({key: result[key] for key in ("category", "retryable", "effect_outcome", "next_action") if key in result})
    reason = result.get("interruption_reason")
    if isinstance(reason, str) and reason in {
        "request_cancelled", "gateway_shutdown", "provider_wall_deadline", "previous_gateway_exit",
    }:
        public["interruption_reason"] = reason
    delivery = result.get("channel_delivery")
    public_delivery: dict[str, object] | None = None
    if isinstance(delivery, dict):
        public_delivery = {
            key: delivery[key]
            for key in (
                "content",
                "artifact_names",
                "internal_signal",
                "projection_status",
                "host_notices",
            )
            if key in delivery
        }
        delivery_verification = delivery.get("operation_verification")
        if isinstance(delivery_verification, dict):
            public_delivery["operation_verification"] = public_operation_verification(delivery_verification)
        public["channel_delivery"] = public_delivery
    raw_verification = result.get("operation_verification")
    if (
        (public_delivery is None or "operation_verification" not in public_delivery)
        and isinstance(raw_verification, dict)
        and raw_verification.get("schema") in ("operation_verification.v1", "operation_verification.public.v1")
    ):
        sanitized_verification = public_operation_verification(raw_verification)
        if sanitized_verification["operation_count"] > 0 or sanitized_verification["status"] != "none":
            public["operation_verification"] = sanitized_verification
    if result.get("ok") is False and result.get("status") != "work_pending":
        error_code = str(public.get("error_code") or result.get("error_code") or "").strip() or "UNKNOWN_ERROR"
        public["error_code"] = error_code
        raw_user_error = str(public.get("user_error") or result.get("user_error") or "").strip()
        if raw_user_error and raw_user_error.lower() != "unknown":
            user_error = str(redact_sensitive_value(raw_user_error) or "").strip()
        else:
            user_error = ""
        if not user_error or user_error.lower() == "unknown":
            user_error = gateway_client_error_message(error_code)
        public["user_error"] = user_error
        public["error"] = user_error
        http_status = result.get("http_status")
        if type(http_status) is int and 100 <= http_status <= 599:
            public["http_status"] = http_status
        copy_commands = result.get("copy_commands")
        if isinstance(copy_commands, list):
            safe_commands = [
                str(redact_sensitive_value(item.strip()) or "").strip()[:120]
                for item in copy_commands[:4]
                if isinstance(item, str) and item.strip()
            ]
            if safe_commands:
                public["copy_commands"] = safe_commands
        copy_command = result.get("copy_command")
        if isinstance(copy_command, str) and copy_command.strip():
            public["copy_command"] = str(redact_sensitive_value(copy_command.strip()) or "").strip()[:120]
        for key in ("cause_code", "next_action"):
            value = result.get(key)
            if isinstance(value, str) and value.strip():
                limit = 120 if key == "cause_code" else 300
                public[key] = str(redact_sensitive_value(value.strip()) or "").strip()[:limit]
    return public


# LLM: /progress 读权限判定的三态：ALLOWED 放行；NOT_FOUND 表示请求记录在热队列与终态目录里
#   都不存在（调用方回 404）；DENIED 表示记录存在但读不出或身份不符（调用方保持 403）。
#   调用方只能按本枚举分流，不得把结果再压回 bool。
# 类用途: 描述一次进度或结果等待回执的权限判定。
class _FinishedRequestAccess(Enum):
    ALLOWED = "allowed"
    NOT_FOUND = "not_found"
    DENIED = "denied"
    # 封存索引忙或覆盖初始化中：归属暂不可核，调用方回可重试 503。
    BUSY = "busy"


# LLM: /progress 读权限的唯一权威判定：只看请求记录里的结构化 user_id 与当前身份，不读输出正文；
#   请求身份在记录从热队列移到终态目录期间始终是权威，记录不存在返回 NOT_FOUND（调用方回 404），
#   记录存在但读不出或身份不符返回 DENIED（回 403）；管理员保持全用户访问（ALLOWED），
#   普通用户的任何不确定情形都 fail-closed。
# 函数用途: 判定当前身份能否读取一条请求的进度流，并区分"记录不存在"与"无权限"。
def _can_read_finished_request(paths, access: _ResultAccessContext) -> _FinishedRequestAccess:
    if _all_user_access(access):
        return _FinishedRequestAccess.ALLOWED
    found_request = False
    for folder in (paths.processing, paths.inbox, paths.terminal, paths.done, paths.failed):
        request_path = folder / f"{access.request_id}.json"
        if not gateway_record_exists(request_path):
            continue
        found_request = True
        observed = read_json_snapshot(request_path, context="gateway.http_progress_access.read")
        if observed.lock_busy or observed.transient or (observed.load_error is None and not observed.payload):
            return _FinishedRequestAccess.BUSY  # 刚被队列移到下一处，或暂时读不到：稍后再问，不是没有权限。
        if observed.load_error is not None or not isinstance(observed.payload, dict):
            return _FinishedRequestAccess.DENIED
        if not _can_read_payload(observed.payload, access.user_id, access.permission, access.channel):
            return _FinishedRequestAccess.DENIED
    if found_request:
        return _FinishedRequestAccess.ALLOWED
    # 热队列与原件都没有时才查封存终态（原件已封存删除的老请求）；在途请求不打开封存索引。
    sealed = read_json_snapshot(paths.terminal / f"{access.request_id}.json",
                                   context="gateway.http_result_request.sealed_read")
    if sealed.load_error is None and not sealed.payload:
        return _FinishedRequestAccess.NOT_FOUND
    if sealed.lock_busy:
        return _FinishedRequestAccess.BUSY
    if sealed.load_error or not _can_read_payload(sealed.payload, access.user_id, access.permission, access.channel):
        return _FinishedRequestAccess.DENIED
    return _FinishedRequestAccess.ALLOWED


# LLM: 原认证/HostActor/media/receipt-first不变；delivery_intent只选原auto/queue分派，坏值零准备，queue两Count禁活动追加且纳入digest。任务只由原goal/prompt解析，客户端system_task不授信。
# 函数用途: 接受一次原消息或命令，经宿主准备冻结owner后提交；明确新排队不误投已有回合，未指定仍沿原auto语义。
def _read_http_delegated_scope(handler, body: dict) -> bool | None:

    try:
        return is_delegated_read_only(gateway_delegated_read_only(body))
    except GatewayDelegatedScopeError as error:
        handler._send_json(400, {"ok": False, "error_code": error.error_code,
                                 "effect_outcome": "not_started", "message": str(error)})
        return None


def _deny_delegated_http_control(handler) -> None:
    handler._send_json(403, {"ok": False, "error_code": "DELEGATED_SCOPE_DENIED",
                             "effect_outcome": "not_started",
                             "message": "只读委托不能更改会话、任务或控制状态。请使用只读查询。"})


@contextmanager
def native_control_scope(handler, body: dict, permits_read: Callable[[], bool] | None = None):
    """原生控制先验证请求范围，再将只读约束传入原处理链，退出时还原 worker。"""
    read_only = _read_http_delegated_scope(handler, body)
    if read_only is None:
        yield False
        return
    if permits_read is not None and read_only and not permits_read():
        _deny_delegated_http_control(handler)
        yield False
        return
    with delegated_read_only_scope(read_only):
        yield True


def _deny_scoped_mutation(handler, body: dict) -> bool:
    read_only = _read_http_delegated_scope(handler, body)
    if read_only:
        _deny_delegated_http_control(handler)
    return read_only is not False


def _delegated_control_allowed(command) -> bool:
    return (command.kind in {"status", "help"} or command.kind == "model" and command.operation == "view"
            or command.kind == "effort" and command.operation in {"view", "help"})


def _registered_ask_user(handler, server, user_id, channel):
    if channel.casefold() != "local" or user_id.casefold() in {"local-agent", "main"}:
        return None
    host = getattr(server, "agent", None)
    root = getattr(host, "home_root", None) or getattr(getattr(host, "home_paths", None), "root", None)
    owner = managed_portal.managed_portal_owner(root, user_id, channel.casefold()) if root else None
    if owner is not None:
        return managed_portal.require_managed_portal_principal(handler, owner, root, user_id, channel)
    return None


def _send_personal_control_error(handler, exc):
    handler._send_json(exc.status, {"ok": False, "error_code": exc.code, "effect_outcome": exc.outcome,
                                    "error": exc.to_payload(), "message": exc.message})


@contextmanager
def _admit_portal_user(server, user):
    if user is None:
        yield
        return
    from ..user_space.local_user_store import LocalUserStore

    accounts = LocalUserStore(server.agent.home_paths.root)
    with accounts.locked(("local_users", f"{user.user_id}.json")):
        accounts.require_enabled(user.user_id, user.revision)
        yield


def _send_ask_scope_error(handler, error, request_id: str = "") -> None:
    handler._send_json(400, {"ok": False, "error_code": error.error_code,
                             "effect_outcome": "not_started", "request_id": request_id, "message": str(error)})


def _send_invalid_ask_arguments(handler, message: str) -> None:
    handler._send_json(400, {"ok": False, "error_code": "INVALID_ARGUMENTS",
                             "effect_outcome": "not_started", "message": message})


def _valid_turn_input_target(body: dict) -> bool:
    metadata = body.get("metadata")
    if not isinstance(metadata, dict):
        return False
    message_id = metadata.get("message_id")
    expected_turn_id = metadata.get("expected_turn_id")
    if not (isinstance(message_id, str) and message_id.strip()
            and is_opaque_id(expected_turn_id, kind="expected_turn_id")):
        return False
    if "expected_execution" not in metadata:
        return True
    target = GatewayExecutionTarget.from_dict(metadata["expected_execution"])
    return target is not None and target.turn_id == expected_turn_id


def handle_ask(handler, server, request_id_factory: Callable[[], str], *, turn_input: bool = False) -> None:
    if require_trusted_source(handler):
        return  # 不可信来源(远程无 token)拒绝派工:已发 403(回环本机/单机放行,渠道用户经适配器可提交)
    try:
        body = handler._read_json()
    except json.JSONDecodeError as exc:
        if turn_input:
            _send_invalid_ask_arguments(handler, "活动输入正文不是有效 JSON。请检查格式后重新提交。")
        else:
            handler._send_json(400, {"error": f"invalid JSON: {exc}"})
        return
    if not isinstance(body, dict):
        _send_invalid_ask_arguments(handler, "请求正文必须是 JSON 对象。请检查格式后重新提交。")
        return
    body = dict(body)
    read_only = _read_http_delegated_scope(handler, body)
    if read_only is None:
        return
    if read_only:
        if turn_input:
            _deny_delegated_http_control(handler)
            return
        # 普通消息可能稍后由另一 worker 领取，原只读上界随受理快照传递。
        body.setdefault("delegated_scope", {"mode": "read_only"})
    if "verbose_level" in body and (
        not isinstance(body["verbose_level"], str) or body["verbose_level"] not in {"off", "on", "full", "stream"}
    ):
        handler._send_json(400, {"error": "verbose_level必须是off/on/full/stream之一。", "error_code": "INVALID_VERBOSE_LEVEL"})
        return
    delivery_intent = body.get("delivery_intent", "auto")
    if turn_input and (body.get("kind", "ask") != "ask" or delivery_intent != "auto"
                       or not _valid_turn_input_target(body)):
        _send_invalid_ask_arguments(handler, "请提供普通输入及非空 metadata.message_id、metadata.expected_turn_id。"
                                    "附带执行快照时须指向同一回合。独立排队请使用 /ask。")
        return
    if not isinstance(delivery_intent, str) or delivery_intent not in {"auto", "queue"}:
        handler._send_json(400, {"error": "delivery_intent必须是auto或queue。"})
        return
    user_id, channel = _request_channel(handler)
    try:
        registered = _registered_ask_user(handler, server, user_id, channel)
    except HostAPIError as exc:
        _send_personal_control_error(handler, exc)
        return
    body.pop("system_task", None)
    kind = body.get("kind", "ask")
    if kind == "session_lifecycle":
        if read_only:
            _deny_delegated_http_control(handler)
            return
        try:
            with managed_portal.personal_control_server(server, registered) as service:
                _handle_session_lifecycle_signal(handler, service, body, user_id=user_id, channel=channel)
        except HostAPIError as exc:
            _send_personal_control_error(handler, exc)
        return
    if kind != "ask":
        handler._send_json(400, {"error": f"unsupported kind: {kind}"})
        return
    prompt = body.get("goal", body.get("prompt", ""))
    if turn_input and (not isinstance(prompt, str) or not prompt.strip()
                       or not isinstance(body.get("conversation_id"), str) or not body["conversation_id"].strip()):
        _send_invalid_ask_arguments(handler, "活动输入须提供非空字符串 goal（或 prompt）和 conversation_id。")
        return
    goal = str(prompt or "")
    if not goal:
        handler._send_json(400, {"error": "goal is required"})
        return
    if server is None:
        handler._send_json(500, {"error": "server not initialized"})
        return
    if registered is not None:
        metadata = body.get("metadata")
        metadata = dict(metadata) if isinstance(metadata, dict) else {}
        if not str(metadata.get("message_id") or "").strip():
            metadata["message_id"] = request_id_factory()
        if "thread_id" in body:
            metadata["thread_id"] = body["thread_id"]
        body["metadata"] = metadata
    command = parse_conversation_control(goal, reject_unknown_slash=True)
    if command is not None:
        if turn_input:
            _send_invalid_ask_arguments(handler, "活动输入只接受普通正文。请通过 /control 发送控制命令。")
            return
        if read_only and not _delegated_control_allowed(command):
            _deny_delegated_http_control(handler)
            return
        if not command.valid:
            if server.agent is None:
                handler._send_json(500, {"error": "server control service not initialized"})
                return
            payload = ConversationControlResult(
                command.kind,
                False,
                command.usage,
            ).to_dict()
            payload.update({"status": "control", "disposition": "system_command"})
            handler._send_json(200, payload)
            return
        # goal优先于prompt；body.command不得覆盖/ask词法结果，原正文对象与handler路径均保持。
        _dispatch_parsed_conversation_control(handler, server, {**body, 'command': goal},
                                              command, goal, user_id, channel, read_only=read_only, registered=registered)
        return
    request_id, client_input_digest = _http_idempotent_request_identity(
        body,
        goal=goal,
        user_id=user_id,
        channel=channel,
    )
    if request_id:
        _handle_idempotent_ordinary_ask(
            handler,
            server,
            body=body,
            goal=goal,
            user_id=user_id,
            channel=channel,
            request_id=request_id,
            client_input_digest=client_input_digest,
            registered=registered,
            allow_active_turn=(delivery_intent != "queue" and not read_only
                               and (turn_input or "workspace" not in body)),
        )
        return
    request_id = request_id_factory()
    bind_gateway_http_effect_reference(GatewayHTTPEffectReference("request", request_id))
    try:
        scope = _gateway_control_scope(handler, body, user_id=user_id, channel=channel)
        request_data = _build_ask_request(_AskRequestContext(body, goal, request_id, user_id, channel,
            preserve_host_paths=scope.metadata["host_path_display"] == "full"))
        pending_path = server.paths.inbox / f"{request_id}.json"

        request_data = _prepare_http_gateway_input(server, scope, request_data)
        with reserve_gateway_inbox(server.paths, request_data, source="request"):
            write_json_file_atomic(pending_path, request_data, sort_keys=False, durability="admission")
        bind_gateway_http_effect_reference(GatewayHTTPEffectReference("request", request_id, "gateway_dispatch"))
        gateway_request_enqueued()
    except GatewayInboxRefused as exc:
        _send_inbox_refused(handler, exc)
        return
    except GatewayLockDeadlineExpired:
        raise
    except GatewayWorkspaceScopeError as exc:
        _send_ask_scope_error(handler, exc, request_id)
        return
    except (DataCorruptionError, ValueError, OSError) as exc:
        handler._send_json(500, {"error": f"failed to write request: {exc}"})
        return
    prompt_queued(server, request_data)
    note_accepted_conversation_status_input(server, request_data)
    handler._send_json(202, {"request_id": request_id, "status": "queued",
                             **gateway_http_workspace_projection(request_data)})


def _send_input_submission_error(handler, progress: GatewayInputSubmissionProgress) -> None:
    request_id = progress.request_id
    outcome = progress.effect_outcome
    payload = {"ok": False, "request_id": request_id, "effect_outcome": outcome,
               "retryable": outcome == "not_started"}
    if outcome == "not_started":
        payload.update(error_code="INPUT_SUBMISSION_NOT_STARTED",
                       message="准备输入时发生存储错误，本次未受理。",
                       next_action="存储恢复后，保留原请求 ID 和原消息重新提交。")
    else:
        status_path = f"/input-status/{request_id}"
        if outcome == "action_committed":
            payload.update(error_code="INPUT_QUEUE_RECEIPT_FINALIZATION_FAILED",
                           message="原请求已入队，提交输入回执时发生存储错误。")
        else:
            payload.update(error_code="INPUT_SUBMISSION_UNCONFIRMED",
                           message="发生存储错误，原请求的受理状态待确认。")
        payload.update(status_path=status_path, next_action=f"通过 {status_path} 查询原请求的输入状态。")
    payload["error"] = payload["message"]
    handler._send_json(500, payload)


# LLM: 原client digest先核actor/metadata/media；原T内先读receipt，fresh才准备host owner/IM快照，重放不读新role/绑定/偏好。
#   原完整prepared摘要和活动回合锁序不变，route不得后补字段；既有回执只有原恢复/排队能推进。
def _handle_idempotent_ordinary_ask(
    handler,
    server,
    *,
    body: dict,
    goal: str,
    user_id: str,
    channel: str,
    request_id: str,
    client_input_digest: str,
    allow_active_turn: bool,
    registered=None,
) -> None:
    bind_gateway_http_effect_reference(GatewayHTTPEffectReference("input", request_id))
    routed_body = dict(body)
    metadata = routed_body.get("metadata")
    metadata = dict(metadata) if isinstance(metadata, dict) else {}
    client_message_id = str(metadata.get("message_id") or "").strip()
    metadata.update(
        {
            "client_input_digest": client_input_digest,
            "gateway_input_request_id": request_id,
        }
    )
    routed_body["metadata"] = metadata
    scope = _gateway_control_scope(
        handler,
        routed_body,
        user_id=user_id,
        channel=channel,
    )
    prepared_request = _build_ask_request(
        _AskRequestContext(routed_body, goal, request_id, user_id, channel,
            preserve_host_paths=scope.metadata["host_path_display"] == "full",
            allow_active_turn=allow_active_turn)
    )
    guidance_key = active_turn_guidance_dedupe_key(scope)

    def prepare(prepared):
        if registered is not None:
            return managed_portal.prepare_portal_input(
                server.agent, scope, prepared, requested_thread=body.get("thread_id"), user=registered,
            )
        return _prepare_http_gateway_input(server, scope, prepared)

    def is_delegated(prepared) -> bool:
        return (prepared.get(IM_DISPATCH_KEY) or {}).get("mode") == "delegated"

    def joins_no_turn(prepared) -> bool:
        if not allow_active_turn or active_server is None or is_delegated(prepared):
            return True
        try:
            return not _active_turn_can_take(active_server, body=routed_body, user_id=user_id, channel=channel,
                                             resolved_owner=frozen_request_owner(prepared))
        except (DataCorruptionError, OSError, ValueError, sqlite3.Error):  # keep: 看不清有没有进行中的回合，先存下回执，再按原路判断并报错
            return False

    try:
        with (
            track_gateway_input_submission(request_id) as submission,
            (managed_portal.personal_control_server(server, registered, resident_only=True)
             if registered is not None and allow_active_turn else nullcontext(server)) as active_server,
            gateway_input_transition(server.paths, request_id),
            _admit_portal_user(server, registered),
        ):
            receipt, created = load_or_prepare_gateway_input_locked(
                server.paths,
                request_id=request_id,
                client_input_digest=client_input_digest,
                client_message_id=client_message_id,
                guidance_dedupe_key=guidance_key,
                prepared_request=prepared_request,
                prepare_request=prepare,
                queue_now=joins_no_turn,
            )
            if registered is not None:
                owner = managed_portal.managed_ingress_owner(receipt.prepared_request)
                if owner is None or owner.owner_id != registered.user_id:
                    raise HostAPIError("IDEMPOTENCY_CONFLICT", 409, message="原消息归属不同，请更换消息编号。")
            delegated = is_delegated(receipt.prepared_request)
            if created and receipt.state == "queued":
                pass  # 首次受理时已经和请求一笔提交
            elif created and receipt.state == "pending" and allow_active_turn and not delegated and active_server is not None:
                active_turn = _route_ask_to_active_turn(
                    active_server,
                    body=routed_body,
                    prepared_request=receipt.prepared_request,
                    goal=goal,
                    user_id=user_id,
                    channel=channel,
                    resolved_owner=frozen_request_owner(receipt.prepared_request),
                )
                if active_turn is None or active_turn.delivery_status == "rejected":
                    receipt, _created = queue_gateway_input_locked(server.paths, receipt)
                else:
                    guidance_binding = None
                    binding_unreadable = False
                    try:
                        # 当前账号事务和输入锁仍在；复用已租用的同一代，不重入受管池。
                        owner_agent = (active_server.agent if registered is not None else
                                       request_worker._resolve_request_agent(server.agent, receipt.prepared_request))
                        guidance_binding = gateway_input_guidance_binding(
                            receipt,
                            owner_agent.conversation_store,
                        )
                    except GatewayLockDeadlineExpired:
                        raise
                    except Exception:
                        binding_unreadable = True
                    if guidance_binding is not None:
                        guidance, target_turn_id = guidance_binding
                        receipt = bind_gateway_input_active_locked(
                            server.paths,
                            receipt,
                            target_turn_id=target_turn_id,
                            guidance_dedupe_key=str(guidance.dedupe_key),
                        )
                    elif not binding_unreadable:
                        # A successful authoritative miss proves append never
                        # happened, so queueing cannot duplicate model input.
                        receipt, _created = queue_gateway_input_locked(
                            server.paths,
                            receipt,
                        )
            elif (created and receipt.state == "pending") or receipt.state == "queued":
                receipt, _created = queue_gateway_input_locked(server.paths, receipt)
    except GatewayInboxRefused as exc:
        _send_inbox_refused(handler, exc)
        return
    except GatewayWorkspaceScopeError as exc:
        _send_ask_scope_error(handler, exc, request_id)
        return
    except HostAPIError as exc:
        # 宿主结构化拒绝（如账号已停用）同为ValueError子类，须先于幂等冲突按原状态码返回。
        handler._send_json(exc.status, {"error_code": exc.code, "error": exc.to_payload(), "request_id": request_id,
                                        "effect_outcome": exc.outcome})
        return
    except ValueError as exc:
        handler._send_json(
            409,
            {
                "error": str(exc),
                "error_code": "IDEMPOTENCY_CONFLICT",
                "request_id": request_id,
            },
        )
        return
    except DataCorruptionError as exc:
        handler._send_json(
            503,
            {
                "error": "gateway input receipt is temporarily unavailable",
                "error_code": type(exc).__name__,
            },
        )
        return
    except GatewayLockDeadlineExpired:
        raise
    except OSError:
        _send_input_submission_error(handler, submission)
        return
    if receipt.state in {"pending", "active_pending", "terminal_unknown"}:
        try:
            with ExitStack() as leases:
                owner_agent = (request_worker._resolve_request_agent(
                    server.agent, receipt.prepared_request, leases, managed_paths=server.paths)
                    if registered is not None else request_worker._resolve_request_agent(server.agent, receipt.prepared_request))
                reconcile_gateway_input_request(
                    server.paths,
                    request_id=request_id,
                    conversation_store=owner_agent.conversation_store,
                    target_terminal=(receipt.state == "terminal_unknown"),
                )
            receipt = read_gateway_input_receipt(server.paths, request_id) or receipt
        except GatewayLockDeadlineExpired:
            raise
        except Exception:
            pass
    if created and receipt.state == 'queued':
        prompt_queued(server, receipt.prepared_request)
    if receipt.state == "queued":
        note_accepted_conversation_status_input(server, receipt.prepared_request)
    handler._send_json(202, gateway_http_input_status_payload(receipt))


def _freeze_http_ask_workspace(agent, prepared):
    if "workspace" not in prepared:
        return prepared
    owner = frozen_request_owner(prepared)
    host = agent
    home = getattr(host, "home_paths", None)
    if home is not None and owner is not None:
        resolved = resolve_owner_home(home.root, owner)
        if resolved.owner_id != home.owner_id:
            host = SimpleNamespace(
                home_paths=home_paths_with_owner(home, resolved),
                config=_config_with_owner(agent.config, owner),
                root=getattr(agent, "root", None),
            )
    receipt = prepare_gateway_workspace_receipt(host, prepared)
    return {**prepared, GATEWAY_WORKSPACE_RECEIPT_KEY: receipt}


def _prepare_http_gateway_input(server, scope, payload):

    if REQUEST_SPACE_KEY in payload:
        raise ValueError("客户端不能指定宿主受理空间快照")
    prepared = _bind_http_request_owner(server.agent, payload)
    prepared = _freeze_http_ask_workspace(server.agent, prepared)
    if server.agent is not None and admin_private_host_paths(
            server.agent.config, server.agent.home_paths.root, prepared):
        prepared = {**prepared, "metadata": {**prepared["metadata"], "host_path_display": "full"}}
    owned_scope = replace(scope, resolved_owner=frozen_request_owner(prepared))
    snapshot = kept_files.look(lambda: capture_gateway_input_context(server.agent, owned_scope))
    if snapshot is not None:
        prepared[IM_DISPATCH_KEY] = snapshot
    return prepared


# LLM: 适配层登记时冻结的 owner 断言（metadata.host_request_owner.v1）与本次认证解析不同，是确定的归属变化而非存储损坏；
#   回 409 结构化码让渠道按输入错误收口，不能落到 503 被无限重试堵住同会话队头。一致时与原 bind 结果逐字段相同。
# 函数用途: 绑定请求 owner，并把适配层断言不一致区分为可执行的确定拒绝。
def _bind_http_request_owner(agent, payload):
    metadata = payload.get("metadata")
    if agent is None or not isinstance(metadata, dict) or REQUEST_OWNER_KEY not in metadata:
        return bind_request_owner(agent, payload)
    asserted = metadata[REQUEST_OWNER_KEY]
    unasserted = {**payload, "metadata": {key: value for key, value in metadata.items() if key != REQUEST_OWNER_KEY}}
    prepared = bind_request_owner(agent, unasserted)
    if prepared.get(REQUEST_OWNER_KEY) != asserted:
        raise HostAPIError("GATEWAY_REQUEST_OWNER_CHANGED", 409,
                           message="消息登记后账号归属已变化，本条没有执行。请重新发送这条消息。")
    return {**prepared, "metadata": {**prepared["metadata"], REQUEST_OWNER_KEY: asserted}}


# LLM: Lifecycle 请求只接受 close/reset 枚举且不进入模型队列；owner 仍由已认证 scope 解析。
# 函数用途: 接收渠道会话关闭/重置信号并登记统一 Curator durable reason。
def _handle_session_lifecycle_signal(
    handler,
    server,
    body: dict,
    *,
    user_id: str,
    channel: str,
) -> None:
    if server is None or getattr(server, "agent", None) is None:
        handler._send_json(500, {"error": "server memory curator is not initialized"})
        return
    event = str(body.get("event") or "").strip().lower()
    if event not in {"close", "reset"}:
        handler._send_json(400, {"error": "session lifecycle event must be close or reset"})
        return
    try:
        result = request_gateway_memory_curator_lifecycle(
            server.agent,
            scope=_gateway_control_scope(
                handler,
                body,
                user_id=user_id,
                channel=channel,
            ),
            event=event,
        )
    except GatewayLockDeadlineExpired:
        raise
    except Exception as exc:  # noqa: BLE001 - request failure must not enqueue a fake lifecycle event.
        handler._send_json(
            503,
            {
                "error": "memory curator lifecycle request failed",
                "error_code": type(exc).__name__,
            },
        )
        return
    payload = result.to_dict()
    payload.update({"status": "accepted", "disposition": "memory_curator_request"})
    handler._send_json(202, payload)


# LLM: 活动判断只用认证scope与原prepared owner；不在首输入已冻结后重新查绑定，不读正文决定路由。
# LLM: 顶层附件随原输入进入 scope，metadata 同名字段无效；活动写入边界继续核验 owner、文件和总量。
# 函数用途：把同一 owner/thread 运行期间的新普通输入交给当前轮；无活跃轮时保持普通入队。
# LLM: 沿原认证 scope 转交原输入，媒体只取顶层 input_media；不允许 metadata 冒充附件授权。
# 函数用途: 把等价普通输入及完整附件路由到原活动回合。
def _route_ask_to_active_turn(
    server,
    *,
    body: dict,
    prepared_request: dict | None = None,
    goal: str,
    user_id: str,
    channel: str,
    resolved_owner=None,
):
    agent = getattr(server, "agent", None)
    if agent is None:
        return None
    if "workspace" in body and prepared_request is None:
        return None
    return steer_active_conversation_if_running(
        agent,
        server.paths,
        message=goal,
        prepared_request=prepared_request,
        scope=_active_turn_scope(body, user_id=user_id, channel=channel, resolved_owner=resolved_owner),
    )


def _active_turn_scope(body: dict, *, user_id: str, channel: str, resolved_owner) -> GatewayControlScope:
    metadata = body.get("metadata")
    return GatewayControlScope(
        user_id=user_id,
        channel=channel,
        conversation_id=_http_conversation_id(body),
        metadata=dict(metadata) if isinstance(metadata, dict) else {},
        resolved_owner=resolved_owner,
        input_media=tuple(body.get("input_media") or ()),
    )


# 函数用途: 只读查看这段会话现在有没有进行中的回合可以接新话。
def _active_turn_can_take(server, *, body: dict, user_id: str, channel: str, resolved_owner) -> bool:
    if getattr(server, "agent", None) is None:  # absent: 没有挂代理的网关接不了话，只能排队
        return False
    target, active = resolve_execution_control(
        server.agent, server.paths, _active_turn_scope(body, user_id=user_id, channel=channel, resolved_owner=resolved_owner))
    return target is not None and active is not None


def _authenticated_control_capacity(handler, *, enabled=True):
    """只在原鉴权后为明确的生命周期控制使用短时预留。"""
    if not enabled or getattr(handler, "_auth_middleware", None) is None:
        return nullcontext()
    return sqlite_capacity_class("control")


def handle_client_turn_stop(handler, server) -> None:
    if require_trusted_source(handler):
        return

    if server is None:
        handler._send_json(500, {"ok": False, "error_code": "CONTROL_SERVICE_UNAVAILABLE",
                                 "message": "停止服务未初始化，本次未执行。"})
        return
    try:
        body = handler._read_json()
        if _deny_scoped_mutation(handler, body):
            return
        user_id, channel = _request_channel(handler)
        registered = _registered_ask_user(handler, server, user_id, channel)
        with _authenticated_control_capacity(handler), managed_portal.personal_control_server(server, registered) as service:
            # 飞书保留原 /ask 信封和回执摘要；仅改执行车道。/interrupt 不得升级为整个线程停止。
            if channel == "feishu" and isinstance(body, dict) and body.get("kind") == "ask":
                prompt = body.get("prompt")
                command = parse_conversation_control(prompt, allow_scoped_stop=True)
                if not command or not command.valid or command.kind != "stop":
                    raise ValueError("此入口只接受有效的停止命令。")
                if command.operation not in {"session", "thread"}:
                    _dispatch_parsed_conversation_control(handler, service, body, command, prompt,
                                                          user_id, channel, read_only=False)
                    return
                scope = _gateway_control_scope(handler, body, user_id=user_id, channel=channel)
                scope = fast_replace(scope, metadata={**scope.metadata, "stop_scope": command.operation,
                                                      "target_thread_id": command.target_id})
                _handle_persistent_control_operation(handler, service, command=ConversationControlCommand("stop"),
                                                     command_text="/stop", scope=scope)
                return
            result = control_service.execute_client_turn_stop((handler, service), body)
    except HostAPIError as exc:
        _send_personal_control_error(handler, exc)
        return
    except GatewayLockDeadlineExpired as error:
        send_gateway_lock_busy(handler, error)
        return
    except GatewayControlOperationIdentityRequired as error:
        handler._send_json(400, {"error": str(error), "error_code": "CONTROL_OPERATION_ID_REQUIRED"})
        return
    except TurnStopTargetUnavailable as error:
        handler._send_json(403, {"error": str(error), "error_code": "EXECUTION_TARGET_CHANGED"})
        return
    except GatewayControlOperationConflict as error:
        handler._send_json(409, {"error": str(error), "error_code": "IDEMPOTENCY_CONFLICT"})
        return
    except (BoundedCallExitUnconfirmedError, ToolWriteContextUnavailable, DataCorruptionError, OSError) as error:
        # 预分配编号早于回执落盘。只有已进入执行且由网关负责对账的操作才能切到只读查询。
        reference = gateway_http_effect_reference()
        bound = reference if reference and reference.kind == "control" and reference.reconciliation_owner else None
        retryable_read = isinstance(error, ProjectionReadUnavailableError) and bool(error.retryable)
        status = 503 if retryable_read else 500
        payload = {
            "ok": False,
            "error_code": getattr(error, "error_code", type(error).__name__),  # absent: 内建异常没有自己的错误码，用类名代替
            "message": "停止回执暂时无法确认，客户端将自动核对原请求。",
            **_effect_status_details(bound),
        }
        if retryable_read:
            payload.update(retryable=True, effect_outcome=error.effect_outcome)
        handler._send_json(status, payload)
        return
    except ValueError as error:
        handler._send_json(400, {"error": str(error), "error_code": "INVALID_ARGUMENTS"})
        return
    payload = result.to_dict()
    payload.update({"status": "control", "disposition": "system_command", "receipt_id": result.operation_id})
    payload.update(result.details or {})
    handler._send_json(200 if result.control_state == "completed" else 202, payload)


def handle_control(handler, server) -> None:
    if require_trusted_source(handler):
        return
    # 带版本的控制信封不能作为普通会话命令执行。
    if "X-My-Agent-Control" in (getattr(handler, "headers", None) or {}):
        handler._send_json(400, {"error_code": "INVALID_ARGUMENTS", "effect_outcome": "not_started",
                                 "error": "不支持 X-My-Agent-Control 版本头，请按会话控制接口提交命令。"})
        return
    if server is None or server.agent is None:
        handler._send_json(500, {"error": "server control service not initialized"})
        return
    body = _read_gateway_json(handler)
    if body is _BODY_REJECTED:
        return
    read_only = _read_http_delegated_scope(handler, body)
    if read_only is None:
        return
    command_text = str(body.get("command", body.get("prompt", "")) or "")
    command = parse_conversation_control(
        command_text,
        reject_unknown_slash=True,
    )
    if command is None:
        handler._send_json(400, {"error": "unsupported conversation control"})
        return
    if read_only and not _delegated_control_allowed(command):
        _deny_delegated_http_control(handler)
        return
    if not command.valid:
        handler._send_json(
            200,
            ConversationControlResult(command.kind, False, command.usage).to_dict(),
        )
        return
    user_id, channel = _request_channel(handler)
    if getattr(handler, "_auth_middleware", None) is None:
        user_id = str(body.get("user_id") or user_id).strip()
        channel = str(body.get("channel") or channel).strip()
    if not _require_http_conversation_id(handler, body):
        return
    try:
        registered = _registered_ask_user(handler, server, user_id, channel)
    except HostAPIError as exc:
        if read_only and exc.code == "USER_DISABLED":
            # 已有 /control 只读客户端从命令结果读取停用状态；仍不执行命令、不写控制回执。
            result = ConversationControlResult(command.kind, False, "账号已停用，请联系管理员确认是否重新启用。",
                error_code=exc.code, details={"effect_outcome": exc.outcome})
            handler._send_json(200, {**result.to_dict(), "status": "control", "disposition": "system_command",
                                    "control_state": "completed", "delivery_status": "rejected"})
        else:
            _send_personal_control_error(handler, exc)
        return
    # 普通 /ask 虽共用下游分派，却不能获得明确 /control 的宿主配额预留。
    with _authenticated_control_capacity(handler, enabled=command.kind in {"stop", "new", "approve", "deny"}):
        _dispatch_parsed_conversation_control(handler, server, body, command, command_text, user_id, channel,
                                              read_only=read_only, registered=registered)


def _dispatch_parsed_conversation_control(handler, server, body, command, command_text, user_id, channel, *,
                                          read_only, registered=None):
    if server.agent is None:
        handler._send_json(500, {'error': 'server control service not initialized'})
        return
    scope = _gateway_control_scope(handler, body, user_id=user_id, channel=channel)
    if registered is not None:
        scope = fast_replace(scope, resolved_owner=registered.owner, all_user_access=False)
    with delegated_read_only_scope(read_only):
        if command.kind == "status":

            if is_snapshot_conversation_control(command):
                if not _http_conversation_id(body):
                    handler._send_json(400, {"error": "conversation_id is required"})
                    return
                result = read_snapshot_conversation_control(server, scope, handler=handler, body=body)
                if result is not None:
                    handler._send_json(200, result)
                return
        if read_only:
            # 只读视图仍走原权限与命令服务；没有写操作需要持久回执或重放。
            scope = bind_gateway_control_scope_owner(server.agent, scope)
            scope = fast_replace(scope, event_hub=getattr(server, "plugin_event_hub", None))
            owner_home = resolve_owner_home(server.agent.home_paths.root, scope.resolved_owner).home_dir
            base_home = server.agent.home_paths.owner_home_dir
            with ExitStack() as probe_stack:
                probe_stack.enter_context(kept_files.readonly_probe_scope(owner_home, scope="user"))
                if base_home != owner_home:
                    probe_stack.enter_context(kept_files.readonly_probe_scope(base_home, scope="user"))
                probe_stack.enter_context(kept_files.readonly_probe_scope(server.paths.root, scope="gateway"))
                result = execute_gateway_conversation_control(server.agent, server.paths, command, scope).to_dict()
            result.update(status="control", disposition="system_command", control_state="completed")
            result.setdefault("delivery_status", "accepted")
            handler._send_json(200, result)
            return
    try:
        with managed_portal.personal_control_server(server, registered) as service:
            _handle_persistent_control_operation(handler, service, command=command, command_text=command_text, scope=scope)
    except HostAPIError as exc:
        _send_personal_control_error(handler, exc)


# LLM: HTTP控制先准备原持久操作再执行；AGENTS及记忆候选只在当前认证栈封印实际命令，丢响应不重复副作用。
# command service. Response loss therefore replays the stored result instead of repeating effects.
#   事件中心（B6 观察计数）只有一个来源：本处从 server 取到后放进 scope.event_hub 沿控制链带下去；
#   绝不从 server.agent 取，也不为了展示新建 hub。
# 函数用途: 持久、幂等地执行一条 HTTP 控制命令，并返回独立 operation_id 供客户端对账。
def _handle_persistent_control_operation(
    handler,
    server,
    *,
    command: ConversationControlCommand,
    command_text: str,
    scope: GatewayControlScope,
) -> None:
    try:
        prepared = fast_replace(scope, event_hub=getattr(server, "plugin_event_hub", None))
        permission = _request_identity(handler)[1] if command.kind in {"agents", "memory"} else None
        if command.kind in {"agents", "memory"} and permission is None:
            failure = (agents_control_service._failure("AGENTS_WRITE_NOT_USER_REQUEST") if command.kind == "agents"
                       else memory_candidate_control.memory_control_failure("MEMORY_CONTROL_NOT_USER_REQUEST"))
            handler._send_json(403, {"status": "control", **failure.to_dict()})
            return
        factory = {"agents": agents_control_service.agents_http_ingress,
                   "memory": memory_candidate_control.memory_http_ingress}.get(command.kind)
        boundary = factory(prepared, command, permission) if factory else nullcontext(prepared)
        with boundary as issued_scope:
            receipt = execute_gateway_control_operation(
                server.agent, server.paths, command, issued_scope, command_text=command_text,
            )
    except GatewayControlOperationIdentityRequired as exc:
        handler._send_json(
            400,
            {
                "error": str(exc),
                "error_code": "CONTROL_OPERATION_ID_REQUIRED",
            },
        )
        return
    except GatewayControlOperationConflict as exc:
        handler._send_json(
            409,
            {
                "error": str(exc),
                "error_code": "IDEMPOTENCY_CONFLICT",
            },
        )
        return
    except DataCorruptionError as exc:
        handler._send_json(
            503,
            {
                "error": str(exc),
                "error_code": "CONTROL_OPERATION_RECEIPT_CORRUPT",
            },
        )
        return
    except GatewayLockDeadlineExpired as error:
        send_gateway_lock_busy(handler, error)
        return
    except OSError as exc:
        started = gateway_request_effect_started()
        reference = gateway_http_effect_reference()
        payload = {
            "error": "failed to persist control operation",
            "error_code": type(exc).__name__,
            "effect_outcome": "unknown" if started else "not_started",
            "next_action": ("请先核对原控制操作是否生效，再决定是否重试。" if started
                            else "请检查 Gateway 持久化日志，修复写入故障后使用同一消息身份重试。"),
        }
        if reference is not None and reference.kind == "control" and reference.reconciliation_owner:
            payload.update(operation_id=reference.identifier, status_path="/control-status/" + reference.identifier)
            payload["next_action"] = "请先用 GET 查询 status_path 中的原回执，再决定是否重试。"
        handler._send_json(503, payload)
        return
    payload = gateway_control_operation_status_payload(receipt)
    if receipt.submission_refusal is not None:
        # 副作用尚未开始；让原投递方按同一消息身份重试，避免进入只读回执轮询。
        # prepared 回执只供服务端幂等恢复；拒收响应不得把它作为可轮询操作交给客户端。
        payload.pop("operation_id", None)
        payload.pop("status_path", None)
        handler._send_json(503, payload)
        return
    status = 202 if (
        receipt.state != "completed"
        or str(payload.get("delivery_status") or "") == "unknown"
    ) else 200
    handler._send_json(status, payload)


# LLM: Polling authenticates against the receipt owner before read-only reconciliation. A GET can
# refresh an existing `/btw` receipt but cannot execute any control effect.
# 函数用途: 返回一条持久控制操作的结果或投递三态，供 TUI、IM 和 Web 断线后继续对账。
def handle_control_status(handler, server) -> None:
    if require_trusted_source(handler):
        return
    if server is None or server.agent is None:
        handler._send_json(500, {"error": "server control service not initialized"})
        return
    operation_id = handler.path.split("?", 1)[0].removeprefix("/control-status/").strip()
    try:
        receipt = read_gateway_control_operation(server.paths, operation_id)
    except (DataCorruptionError, ValueError) as exc:
        handler._send_json(
            503,
            {
                "error": str(exc),
                "error_code": "CONTROL_OPERATION_RECEIPT_CORRUPT",
            },
        )
        return
    if receipt is None:
        handler._send_json(404, {"error": "control operation not found"})
        return
    if not _can_read_control_operation(handler, receipt):
        handler._send_json(403, {"error": "forbidden"})
        return
    bind_gateway_http_effect_reference(GatewayHTTPEffectReference("control", receipt.operation_id))
    try:
        receipt = reconcile_gateway_control_operation(
            server.agent,
            server.paths,
            operation_id,
        ) or receipt
    except GatewayLockDeadlineExpired as error:
        send_gateway_lock_busy(handler, error)
        return
    except (DataCorruptionError, OSError, ValueError) as exc:
        handler._send_json(
            503,
            {
                "error": str(exc),
                "error_code": "CONTROL_OPERATION_RECONCILE_FAILED",
            },
        )
        return
    handler._send_json(200, gateway_control_operation_status_payload(receipt))


# LLM: 可信 owner/thread 选择分页；前台消息与实时过程独立声明去重能力，不授予执行权或隐式升级旧页。
# 函数用途: 读取显式显示能力并投影消息/检查点/活动；旧客户端保持旧类型，控制授权仍独立。
# 通知长轮询协议上限：单连接最多等25秒，不是可调业务策略。
NOTICES_MAX_WAIT_SECONDS = 25


def _notice_path_stamp(path: Path | None) -> tuple | None:
    """只做单次 os.stat（不打开 fd，不破坏 SQLite POSIX fcntl 锁）；未知错误返回 None 强制回退全读。"""
    if path is None:
        return None
    try:
        ref = kept_files.active_ref(path)
        if ref is not None:
            # 大绑定正文的尾页才有单行版本。覆盖索引确认存在，类变更号和库身份确认是否可复用。
            version = kept_files.lookup_version(path)
            database = kept_files.db_path_for_root(ref.root, ref.family.scope).lstat()
            return ("kept_file", database.st_dev, database.st_ino, version)
        tok = kept_files.change_token(path)
        if tok is not None:
            return ("kept_dir", int(tok))
        info = os.stat(path)
    except FileNotFoundError:
        return ("missing",)
    # absent: 取不到可信的通知版本时，放弃复用并走原有读取
    except (OSError, TypeError, ValueError, sqlite3.Error):
        return None
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_mode)


@dataclass(frozen=True, slots=True)
class _NoticeRowStamp:
    path: Path
    database: tuple[int, int]
    revision: int
    # 同类的别行变化只要求复核本行，不能直接使本页失效。
    family_version: int = field(compare=False)


# 函数用途: 对多行一类的记录先保留所选行的版本，后续仅在类变动时复核这一行。
def _capture_notice_path_stamps(
    paths: tuple[Path, ...], *, previous: tuple[tuple | _NoticeRowStamp, ...] = (),
) -> tuple[tuple | _NoticeRowStamp, ...] | None:
    stamps = []
    # 首读已有只读探针；复核和长询到期也在每个库内共用同一份类变更号。
    with ExitStack() as stack:
        opened = set()
        for position, path in enumerate(paths):
            ref = resolve_kept_path(path) or resolve_kept_dir_ref(path)
            if ref is not None and (ref.root, ref.family.scope) not in opened:
                stack.enter_context(kept_files.readonly_probe_scope(ref.root, scope=ref.family.scope))
                opened.add((ref.root, ref.family.scope))
            stamp = _notice_path_stamp(path)
            if stamp is None:
                return None
            # 固定文件名按整类变更号保守失效。工作区路径中的通配符不要求为此读取大正文末尾的版本。
            # 每条记录各有文件名时仍按行隔离，另一会话变化不重读当前页。
            if (ref is not None and stamp[0] == "kept_file" and stamp[-1] < 0
                    and ref.family.filename_suffix.startswith(".")):
                old = previous[position] if position < len(previous) else None
                if (isinstance(old, _NoticeRowStamp) and old.path == path
                        and old.database == stamp[1:3] and old.family_version == stamp[-1]):
                    stamp = old
                else:
                    try:
                        revision = kept_files.stat(path).revision
                    # absent: 复核时记录已消失或不可读，不能用等待前的旧快照。
                    except (OSError, TypeError, ValueError, sqlite3.Error):
                        return None
                    stamp = _NoticeRowStamp(path, stamp[1:3], revision, stamp[-1])
            stamps.append(stamp)
    return tuple(stamps)


def _notice_reuse_paths(store: object, thread_id: str, paths: GatewayPaths | None) -> tuple[Path, ...] | None:
    storage = getattr(store, "storage", None)
    if storage is None or not thread_id:
        return None
    try:
        candidates: list[Path] = [
            storage.bindings_path,
            storage.thread_path(thread_id),
            storage.tasks_dir,
            storage.session_tasks_dir,
            storage.goals_dir,
            storage.background_claims_dir,
        ]
    except (AttributeError, TypeError, ValueError):
        return None
    if paths is not None:
        candidates.extend((paths.inbox, paths.processing))
    return tuple(candidates)


def _notice_page_reusable_activity(page: dict[str, object], thread: object) -> bool:
    if (page.get("ok") is not True or page.get("snapshot_ok", True) is not True
            or page.get("binding_state") != "confirmed" or page.get("view_errors")
            or page.get("active_task_count", 0) != 0 or page.get("execution_target") is not None):
        return False
    # 存在残留 workspace_task_id 时可能关联外部任务/审批/子代理目录，保守回退完整读取。
    if str(getattr(thread, "workspace_task_id", "") or "").strip():
        return False
    activity = page.get("agent_activity")
    if not isinstance(activity, dict):
        return False
    if (activity.get("active_task_count", 0) != 0 or activity.get("main_activity")
            or activity.get("subagents") or activity.get("task_progress_items")):
        return False
    return not any(
        activity.get(field) is False
        for field in (
            "active_task_projection_ok",
            "goal_projection_ok",
            "subagent_projection_ok",
            "task_progress_projection_ok",
            "context_usage_projection_ok",
        )
    )


# LLM: Same authenticated notices and ownership projection; wait is optional and bounded, never a completion fact.
# 函数用途: 返回原用户通知，可选等待提示后重读，不改变原请求与游标。
@sqlite_connection_reuse()
def _build_notice_page(agent, paths, scope, read_options, owner, version, *, publication, watch_enabled, view=None):

    watch = None
    binding = None
    thread = None
    scope_owner_key, scope_view_key = ("", "")
    watermark_before = None
    if watch_enabled and view is not None:
        scope_owner_key, scope_view_key = _scope_key(scope, owner)
        watermark_before = view.scope_write_watermark(scope_view_key, owner=scope_owner_key)
    pre_reuse_paths = None
    pre_reuse_stamps = None

    def capture(store, thread_id, owner_agent):
        nonlocal binding, watch, pre_reuse_paths, pre_reuse_stamps
        binding = (store, thread_id)
        watch = capture_notice_watch(store, thread_id, owner_agent) if watch_enabled else None
        if watch is not None:
            candidate_paths = _notice_reuse_paths(store, thread_id, paths)
            if candidate_paths is not None:
                stamped = _capture_notice_path_stamps(candidate_paths)
                if stamped is not None:
                    pre_reuse_paths, pre_reuse_stamps = candidate_paths, stamped
        return watch

    try:
        if publication is not None and publication.supports_hot_reads:
            binding_fact = publication.current()
            if binding_fact is None or binding_fact.version != version:
                raise PermissionError("notice owner binding changed")
        page = kept_files.look(lambda: read_gateway_client_notices(
            agent, paths=paths, scope=fast_replace(scope, resolved_owner=owner), **read_options,
            notice_watch=capture,
        ))
        if binding is not None:
            store, thread_id = binding
            thread = _resolve_gateway_notice_thread(store, scope)
            if getattr(thread, 'thread_id', None) != thread_id:
                raise PermissionError('notice thread binding changed')
        owner_id = _owner_id(owner)
    except Exception as error:
        page = _empty_gateway_notice_response(
            read_options['after'], read_options['event_after'], error=f'notice source read failed: {type(error).__name__}',
            binding_state='invalid', failure_kind=_gateway_notice_failure_kind(error, 'binding_invalid'),
        )
        watch, owner_id = None, ""
    contains_scoped_data = (any(page.get(key) for key in
                                ("notices", "transcript_events", "agent_permission_requests", "execution_target"))
                            or page.get("agent_activity") not in (None, ConversationAgentActivity().to_dict()))
    reuse_check = None
    reuse_watermark_check = None
    if (watch is not None and binding is not None and owner_id
            and pre_reuse_paths is not None and pre_reuse_stamps is not None
            and _notice_page_reusable_activity(page, thread)):
        after_stamps = _capture_notice_path_stamps(pre_reuse_paths, previous=pre_reuse_stamps)
        watermark_unchanged = (
            view is None or view.scope_write_watermark(scope_view_key, owner=scope_owner_key) == watermark_before
        )
        if after_stamps == pre_reuse_stamps and watermark_unchanged:
            expected_paths = pre_reuse_paths
            expected_stamps = after_stamps
            expected_watermark = watermark_before

            def reuse_watermark_check() -> bool:
                return (
                    view is None
                    or view.scope_write_watermark(scope_view_key, owner=scope_owner_key) == expected_watermark
                )

            # 等待期间不持连接。到期后另借一次，前后数据版本仍分别重新读取。
            @sqlite_connection_reuse()
            def reuse_check() -> bool:
                if not reuse_watermark_check():
                    return False
                current_stamps = _capture_notice_path_stamps(expected_paths, previous=expected_stamps)
                return current_stamps is not None and current_stamps == expected_stamps

    return NoticePage.freeze(page, owner_id=owner_id, watch=watch, options=read_options,
                             binding=binding if owner_id and contains_scoped_data else None,
                             reuse_check=reuse_check,
                             reuse_binding=binding if owner_id and reuse_check is not None else None,
                             reuse_watermark_check=reuse_watermark_check)


def _send_notice_binding_denied(handler, reason: str | None = None) -> None:
    code, body = (
        NoticePageDelivery.binding_denied()
        if reason is None else NoticePageDelivery.binding_denied(reason)
    )
    handler._send_json(code, body)


def handle_client_notices(handler, server) -> None:
    """S-BG1: 返回当前会话的进行中任务数和后台主代理轮完成通知。

    body: {"conversation_id": ..., "after": canonical 消息字节位置,
           "event_after": 过程事件游标, "event_stream_id": 当前过程流身份}
    响应同时返回 notices/cursor 与 transcript_events/event_cursor 两条独立增量流。
    """
    body = _read_trusted_client_body(handler, server)
    if body is _BODY_REJECTED:
        return
    user_id, channel = _request_channel(handler)
    if not _require_http_conversation_id(handler, body):
        return
    after = _safe_request_int(body.get("after"))
    try:
        event_after = max(0, int(body.get("event_after") or 0))
    except (TypeError, ValueError):
        event_after = 0
    event_stream_id = body.get("event_stream_id", "")
    if not isinstance(event_stream_id, str):
        handler._send_json(400, {"error": "event_stream_id must be a string"})
        return
    cursor_thread_id = body.get("cursor_thread_id")
    if "cursor_thread_id" in body and (
        not isinstance(cursor_thread_id, str) or cursor_thread_id != cursor_thread_id.strip()
        or len(cursor_thread_id) > 256
    ):
        handler._send_json(400, {"error_code": "NOTICE_CURSOR_THREAD_INVALID",
            "message": "cursor_thread_id 须为不超过 256 字符的线程标识，首次读取传空字符串。",
            "effect": "not_started"})
        return
    try:
        wait = float(body.get("wait", 0))
        seconds = min(NOTICES_MAX_WAIT_SECONDS, wait) if wait > 0 else 0
    except (TypeError, ValueError, OverflowError):
        seconds = 0


    agent = server.agent
    scope = _gateway_control_scope(handler, body, user_id=user_id, channel=channel)
    config, payload = agent.config, _scope_request_payload(scope)
    dynamic = (getattr(config, "gateway_per_user_owner_scoping", False)
               and _admin_channel_identity_enabled_for_config(config) and private_channel_identity(payload) is not None)
    publication = getattr(server, "admin_binding_publication", None) if dynamic else None

    def resolve_binding(snapshot):
        owner = request_worker._resolve_request_owner_from_config(agent.config, payload, agent.home_paths.root, binding_snapshot=snapshot)
        return owner, _owner_id(owner)

    previous = bounded_http_server.current_deferred_watch()
    if dynamic and publication is None:
        _send_notice_binding_denied(handler, "身份来源尚未就绪")
        return
    if isinstance(previous, NoticePageDelivery):
        code, page = previous.response(scope)
        if not isinstance(page, NoticePage):
            handler._send_json(code, page)
            return

        def deliver(actual):
            if previous.binding_publication is not publication or (publication is not None and (
                    server.admin_binding_publication is not publication or actual is None
                    or actual.version != previous.binding_version)):
                _send_notice_binding_denied(handler)
                return
            if publication is not None:
                try:
                    resolved_owner = resolve_binding(actual)[0]
                except (OSError, TypeError, ValueError, RuntimeError, DataCorruptionError) as exc:
                    _send_notice_binding_denied(handler, type(exc).__name__)
                    return
                if resolved_owner != previous.owner_identity:
                    _send_notice_binding_denied(handler)
                    return
            if page.binding is not None:
                store, original_thread = page.binding
                try:
                    current = _resolve_gateway_notice_thread(store, scope)
                    if getattr(current, "thread_id", None) != original_thread:
                        raise PermissionError("notice thread binding changed")
                except LookupError as exc:
                    handler._send_json(403, {"ok": False, "error_code": "NOTICE_WAIT_OWNER_UNAVAILABLE",
                        "failure_kind": _gateway_notice_failure_kind(exc, "binding_invalid"),
                        "cause": getattr(exc, "source_error_type", type(exc).__name__),
                        "message": "发送前无法核实原线程索引或线程标识。请检查会话绑定后用原游标重读 /client/notices。",
                        "effect": "not_started"})
                    return
                except (OSError, TypeError, ValueError, RuntimeError, DataCorruptionError) as exc:
                    handler._send_json(403, {"ok": False, "error_code": "NOTICE_WAIT_OWNER_UNAVAILABLE",
                        "message": f"发送前会话绑定无法核验（{type(exc).__name__}），请保留游标重新连接。", "effect": "not_started"})
                    return
            if (page.binding is not None and publication is not None and publication.supports_hot_reads
                    and bounded_http_server.verified_delivery_binding(previous, publication, previous.binding_version) is None):
                _send_notice_binding_denied(handler)
                return
            handler._send_payload(code, "application/json; charset=utf-8", page.payload)

        if publication is not None and not publication.supports_hot_reads:
            if not bounded_http_server.schedule_deferred_binding_delivery(handler, previous, publication, previous.binding_version, deliver):
                _send_notice_binding_denied(handler, "当前连接未取得私聊通知的最终授权工位")
        else:
            actual = bounded_http_server.verified_delivery_binding(previous, publication, previous.binding_version) if publication else None
            deliver(actual)
        return
    options = dict(
        after=after, event_after=event_after, event_stream_id=event_stream_id,
        interactive_approvals=isinstance(body.get("client_capabilities"), dict)
            and body["client_capabilities"].get("tool_approval") is True,
        display=NoticeDisplayCapabilities.from_payload(body.get("client_capabilities")),
        cursor_thread_id=cursor_thread_id,
    )
    transport = getattr(handler, "server", None)
    defer = getattr(transport, "defer_http_response", None)
    if callable(defer):
        agent = server.agent
        hub = getattr(server, "request_event_hub", None)
        binding = publication.current() if publication is not None else None
        if publication is None or binding is not None:
            try:
                owner, owner_key = resolve_binding(binding)
            except (OSError, TypeError, ValueError, RuntimeError, DataCorruptionError) as exc:
                _send_notice_binding_denied(handler, type(exc).__name__)
                return
        else:
            owner, owner_key = None, hot_json.dumps(("private_identity", scope.channel, scope.user_id), ensure_ascii=False)
        source_timeout = transport.request_socket_timeout
        immediate = seconds <= 0
        status_view = _view(server)
        notice_view = notice_page_read_view(server, immediate=immediate)
        # wait=0 不订阅事件中心也不共享 status_view/长轮询工位，并按运行时配置与客户端时限预留回写余量。
        if immediate:
            server_cfg = getattr(server.agent, "config", None)
            socket_budget = float(getattr(server_cfg, "gateway_http_socket_timeout_seconds", source_timeout))
            default_queue_budget = float(
                getattr(transport, "request_queue_timeout", AgentConfig.gateway_http_queue_timeout_seconds)
            )
            queue_budget = float(getattr(server_cfg, "gateway_http_queue_timeout_seconds", default_queue_budget))
            effective_socket_budget = min(float(source_timeout), socket_budget)
            raw_client_timeout = body.get("client_timeout_seconds")
            if isinstance(raw_client_timeout, (int, float)) and not isinstance(raw_client_timeout, bool):
                candidate = float(raw_client_timeout)
                if math.isfinite(candidate) and candidate > 0.0:
                    effective_socket_budget = min(effective_socket_budget, candidate)
            enqueued_at = http_enqueued_at.get()
            now = time.monotonic()
            start_at = enqueued_at if isinstance(enqueued_at, (int, float)) else now
            max_read_budget = max(0.0, effective_socket_budget - _IMMEDIATE_NOTICE_RESPONSE_MARGIN_SECONDS)
            read_deadline = start_at + min(queue_budget, max_read_budget)
            defer_seconds = max(0.0, read_deadline - now)
            if defer_seconds <= 0.0:
                handler._send_json(503, {
                    "ok": False,
                    "error_code": "GATEWAY_HTTP_RESUME_UNAVAILABLE",
                    "message": "在本次来源读取期限内未取得通知页，请保留游标重读。",
                    "effect": "not_started",
                })
                return
            delivery_source_timeout = defer_seconds
        else:
            defer_seconds = seconds
            delivery_source_timeout = source_timeout
        watch = NoticePageDelivery(
            scope=scope, owner_key=owner_key, owner=owner, publication=publication,
            binding_version=binding.version if binding is not None else None,
            resolve_binding=resolve_binding, shared_refresh=partial(request_admin_binding_refresh, server),
            binding_view=admin_binding_read_view(server) if publication is not None else None, view=notice_view,
            build=partial(_build_notice_page, agent, server.paths, scope, options, publication=publication,
                          watch_enabled=not immediate, view=None if immediate else status_view),
            seconds=seconds, source_timeout=delivery_source_timeout, hub=None if immediate else hub,
        )
        if defer(handler, body, owner_id=owner_key, scope_key=(scope.conversation_id,), watch=watch,
                 seconds=defer_seconds, hub=None if immediate else hub):
            return
    if dynamic:
        _send_notice_binding_denied(handler, "当前连接无法取得有界的通知发送工位")
        return
    result = read_gateway_client_notices(server.agent, paths=server.paths, scope=scope, **options)
    handler._send_json(200, result)


# LLM: View requests reuse trusted-source middleware and one owner-resolved
# GatewayControlScope. The base Gateway agent must never read a scoped user's run.
# 函数用途: 从当前用户自己的 Agent 返回一个子代理详情或任务面板花名册。
def handle_client_agent_view(handler, server) -> None:
    body = _read_agent_control_body(handler, server)
    if body is None:
        return
    try:
        owner_agent, scope = _agent_control_context(handler, server, body, read_only=True)
        session_task_id = str(body.get("session_task_id") or "")
        bound_root_id = str(body.get("bound_root_id") or "")
        mode = str(body.get("mode") or "").strip().lower()
        if mode == "panel":
            result = list_authorized_task_panel(
                owner_agent,
                scope=scope,
                session_task_id=session_task_id,
                bound_root_id=bound_root_id,
                selected_run_id=str(body.get("selected_run_id") or body.get("run_id") or ""),
                event_after=max(0, _safe_request_int(body.get("event_after"))),
                task_limit=_safe_request_int(body.get("task_limit")) or 8,
                node_limit=_safe_request_int(body.get("node_limit")) or 32,
                projection_only=True,
            )
        else:
            result = read_agent_view(
                owner_agent,
                scope=scope,
                run_id=str(body.get("run_id") or ""),
                after=max(0, _safe_request_int(body.get("event_after"))),
                session_task_id=session_task_id,
                bound_root_id=bound_root_id,
            )
    except AgentControlError as exc:
        _send_agent_control_error(handler, exc)
        return
    handler._send_json(200, result)


# LLM: Guidance accepts ordinary user text only through the exact owner's
# idempotent mailbox service. It cannot fall back to the base Gateway owner.
# 函数用途: 将补充消息排进当前用户会话树内的指定子代理。
def handle_client_agent_guidance(handler, server) -> None:
    body = _read_agent_control_body(handler, server, allow_delegated=False)
    if body is None:
        return
    try:
        owner_agent, scope = _agent_control_context(handler, server, body)
        result = send_agent_guidance(
            owner_agent,
            scope=scope,
            run_id=str(body.get("run_id") or ""),
            message=str(body.get("message") or ""),
            message_id=str(body.get("message_id") or ""),
            session_task_id=str(body.get("session_task_id") or ""),
            bound_root_id=str(body.get("bound_root_id") or ""),
        )
    except AgentControlError as exc:
        _send_agent_control_error(handler, exc)
        return
    handler._send_json(202, result)


# LLM: Reuse authenticated client owner resolution, then the transport-neutral Goal controller; raw thread IDs are not accepted.
# 函数用途: 接收目标查看与明确保存操作，不在 HTTP 线程调用模型或改变权限。
def handle_client_goal(handler, server) -> None:
    body = _read_agent_control_body(
        handler, server, allow_delegated=lambda item: str(item.get("operation") or "view") == "view",
    )
    if body is None:
        return
    try:
        owner_agent, scope = _agent_control_context(handler, server, body)
        result = execute_agent_goal_control(owner_agent, scope=scope, payload=body)
    except AgentControlError as exc:
        _send_agent_control_error(handler, exc)
        return
    handler._send_json(200, result)


# LLM: 原owner解析之后先精确匹配当前前台pending DTO/run/会话/lease；未匹配才沿原后台服务，错误身份不释放waiter。
# 函数用途: 将认证私有TUI前台或原主/子后台审批写回各自原始等待调用。
def handle_client_agent_permission(handler, server) -> None:
    body = _read_agent_control_body(handler, server, allow_delegated=False)
    if body is None:
        return
    if body.get("action") == "renew_consumer":
        _renew_notice_approval_consumer(handler, server, body)
        return
    request = body.get("request")
    decision = body.get("decision")
    if not isinstance(request, dict) or not isinstance(decision, dict):
        handler._send_json(400, {"error": "request and decision are required"})
        return
    try:
        owner_agent, scope = _agent_control_context(handler, server, body)
        if body.get("background_view") is not None:
            raise AgentControlError(410, "BACKGROUND_APPROVAL_VIEW_REMOVED",
                "后台团队审批入口已移除，决定未写入。请在原会话查看已有结果。")
        result = _resolve_foreground_tool_permission(server, scope, body)
        if result is None:
            result = resolve_agent_permission(
                owner_agent,
                scope=scope,
                run_id=str(body.get("run_id") or ""),
                request=request,
                decision=decision,
            )
    except AgentControlError as exc:
        _send_agent_control_error(handler, exc)
        return
    handler._send_json(200, result)


def _renew_notice_approval_consumer(handler, server, body):
    """明确续租当前认证会话接收能力；不接受外来任务或线程标识。"""
    idle = {"ok": True, "state": "idle"}
    if any(key in body for key in ("root_task_id", "task_id", "thread_id", "run_id", "decision", "request")):
        handler._send_json(400, {
            "ok": False, "error_code": "APPROVAL_CONSUMER_SCOPE_INVALID", "effect_outcome": "not_started",
            "next_action": "只传 action=renew_consumer 和当前 conversation_id。",
        })
        return
    user_id, channel = _request_channel(handler)
    if channel != "chat":
        handler._send_json(403, {
            "ok": False, "error_code": "APPROVAL_CONSUMER_CHANNEL_DENIED", "effect_outcome": "not_started",
            "next_action": "在原 chat 会话的客户端续接审批。",
        })
        return
    scope = _gateway_control_scope(handler, body, user_id=user_id, channel=channel)
    stage = "not_started"
    state = "idle"
    try:
        owner = resolve_gateway_scope_owner(server.agent, scope)
        # 只为已驻留会话续租；写入阶段按原 owner writer 租约固定同一宿主。
        if request_worker._resolve_loaded_request_agent_for_owner(server.agent, owner) is None:
            handler._send_json(200, idle)
            return
        with ExitStack() as leases:
            owner_agent = request_worker._resolve_request_agent_for_owner(server.agent, owner, lease_stack=leases)
            store = owner_agent.conversation_store
            with _user_readonly_probe(store):
                thread = _resolve_gateway_notice_thread(store, scope)
                root_id = thread.workspace_task_id if thread is not None else ""
                link, error = store.tasks.load_report(root_id) if root_id else (None, None)
            if error:
                raise LookupError("approval consumer root link unavailable")
            if (link is not None and link.thread_id == thread.thread_id and link.status == "active"
                    and thread.owner_id == owner_agent.home_paths.owner_id and owner_agent.home_paths.owner_kind != "group"):
                stage = "unknown"
                lease = agent_tool_approval.renew_agent_tool_approval_consumer(owner_agent, root_task_id=root_id)
                seen_at = agent_tool_approval._consumer_seen_at(lease.parent, root_id)
                if not seen_at or not 0 <= time.time() - seen_at <= agent_tool_approval.AGENT_TOOL_APPROVAL_CONSUMER_LEASE_SECONDS:
                    raise LookupError("approval consumer lease was not published")
                state = "renewed"
    except GatewayLockDeadlineExpired:
        raise
    except (AgentControlError, OSError, LookupError, AttributeError, RuntimeError, ValueError, TypeError) as exc:
        reason = _gateway_notice_failure_kind(exc, type(exc).__name__)
        handler._send_json(403 if reason in {"permission_denied", "owner_mismatch"} else 503, {
            "ok": False, "error_code": "APPROVAL_CONSUMER_UNAVAILABLE", "reason": reason,
            "effect_outcome": stage, "next_action": "使用同一已认证会话重新续租审批接收能力。",
        })
        return
    handler._send_json(200, {"ok": True, "state": state})


def _resolve_foreground_tool_permission(server, scope, body):
    request_id = body["request"].get("request_id")
    if not is_opaque_id(request_id, kind="request_id"):
        return None
    paths = server.paths
    terminal_path = paths.terminal / f"{request_id}.json"
    processing_path = paths.processing / terminal_path.name
    with ExitStack() as stack:
        active_lock = gateway_record_exists(processing_path) and not gateway_record_exists(terminal_path)
        if active_lock:
            # 与原回合终态提交串行，避免发现活动审批后才归档造成空写。
            stack.enter_context(gateway_turn_transition(paths, request_id))
        processing = gateway_record_exists(processing_path)
        terminal = read_gateway_terminal_envelope_report(
            terminal_path, request_id=request_id, context="gateway.http_permission_terminal.read",
            include_sealed=not processing,
        )
        if terminal.load_error is not None or terminal.durability_pending:
            raise AgentControlError(503, "AGENT_APPROVAL_UNAVAILABLE", "原回合终态暂不可核验，决定未写入。请重试原审批。")
        try:
            request = ToolApprovalRequest.from_mapping(body["request"])
        except (TypeError, ValueError, OverflowError):
            if terminal.payload:
                _raise_foreground_permission_mismatch()
            return None
        if terminal.payload:
            stack.close()
            decision = _replay_archived_foreground_permission(server, scope, body, request, terminal.payload)
        elif (active_lock and processing and body["request"] == request.to_dict()
                and body.get("run_id") == request.binding["run_id"]):
            pending = pending_tool_approvals(server.agent, paths, scope, exact_request=request)
            if not pending:
                return None
            decision = _foreground_permission_choice(body, request)
            try:
                if time.time() >= approval_deadline(request):
                    _raise_foreground_permission_mismatch()
                write_gateway_permission_decision(pending[0].chunk_path, request, decision)
            except (TypeError, ValueError, OverflowError) as exc:
                _raise_foreground_permission_mismatch(exc)
            except GatewayLockDeadlineExpired:
                raise
            except OSError as exc:
                raise AgentControlError(503, "AGENT_APPROVAL_UNAVAILABLE", "工具审批暂时无法写回。请重试原审批。") from exc
        else:
            return None
    return {"ok": True, "run_id": request.binding["run_id"], "permission_id": request.permission_id,
            "decision": decision.decision}


def _raise_foreground_permission_mismatch(cause=None) -> NoReturn:
    raise AgentControlError(409, "AGENT_APPROVAL_MISMATCH", "工具审批身份或原状态无法匹配，决定未写入。请查看原审批。") from cause


def _foreground_permission_choice(body, request):
    try:
        decision = ToolApprovalDecision.from_mapping(body["decision"])
    except (TypeError, ValueError, OverflowError) as exc:
        _raise_foreground_permission_mismatch(exc)
    if (body["decision"].get("permission_id") != request.permission_id
            or decision.decision not in {option["decision"] for option in request.options} | {"cancelled", "unavailable"}):
        _raise_foreground_permission_mismatch()
    return decision


def _replay_archived_foreground_permission(server, scope, body, request, terminal):
    if (not _request_matches_scope(terminal, scope)
            or body["request"] != request.to_dict()
            or body.get("run_id") != request.binding["run_id"]):
        _raise_foreground_permission_mismatch()
    try:
        original_owner = request_worker._resolve_request_owner_identity(server.agent, terminal)
        scope_owner = resolve_gateway_scope_owner(server.agent, scope)
    except (request_worker.OwnerScopeUnavailableError, DataCorruptionError) as exc:
        _raise_foreground_permission_mismatch(exc)
    if original_owner != scope_owner:
        _raise_foreground_permission_mismatch()
    decision = _foreground_permission_choice(body, request)
    try:
        consumed = read_consumed_gateway_permission_decision(
            gateway_chunk_path(server.paths, request.request_id), request,
        )
        if consumed is None:
            _raise_foreground_permission_mismatch()
        previous, deadline = consumed
        if (time.time() >= deadline
                or not _archived_progress_contains_permission(server.paths, request, terminal)
                or time.time() >= deadline):
            _raise_foreground_permission_mismatch()
    except GatewayLockDeadlineExpired:
        raise
    except OSError as exc:
        raise AgentControlError(503, "AGENT_APPROVAL_UNAVAILABLE", "原审批回执暂不可核验，决定未写入。请重试原审批。") from exc
    if previous.decision != decision.decision:
        raise AgentControlError(409, "APPROVAL_DECISION_CONFLICT", "本次审批已有不同决定，本次选择未写入。请查看原审批结果。")
    return previous


def _archived_progress_contains_permission(paths, request, terminal):
    try:
        lease_started_at = float(terminal.get("lease_started_at") or 0)
    except (TypeError, ValueError, OverflowError):
        return False
    expected = request.to_dict()
    with (gateway_request_deadline_scope(HTTP_STATUS_LANE_DEADLINE_SECONDS, http=True),
          open_request_progress(paths, request.request_id, strict=True) as stream):
        if stream is None:
            return False
        oversized = False
        while line := stream.readline(STREAM_CHUNK_READ_MAX_BYTES):
            if gateway_request_remaining_seconds() == 0:
                raise GatewayLockDeadlineExpired()
            if not line.endswith(b"\n"):
                oversized = True
                continue
            if oversized:
                oversized = False
                continue
            try:
                event = json.loads(line)
                if (isinstance(event, dict) and event.get("kind") == "permission_requested"
                        and event.get("permission") == expected
                        and float(event.get("t") or 0) >= lease_started_at):
                    return True
            except (TypeError, ValueError, OverflowError, RecursionError):
                continue
    return False


# LLM: Stop accepts one exact run and opaque operation id after resolving the exact owner. The
# transport returns 202 once the owner-scoped worker is admitted; canonical cancellation remains
# asynchronous so slow projection flushes cannot turn a successful Esc into a false timeout.
# 函数用途: 快速接收当前用户对子代理的停止请求，终态由同一底层取消服务后台收口。
def handle_client_agent_stop(handler, server) -> None:
    body = _read_agent_control_body(handler, server, allow_delegated=False)
    if body is None:
        return
    try:
        owner_agent, scope = _agent_control_context(handler, server, body)
        result = enqueue_agent_stop(
            owner_agent,
            scope=scope,
            run_id=str(body.get("run_id") or ""),
            operation_id=str(body.get("operation_id") or ""),
            session_task_id=str(body.get("session_task_id") or ""),
            bound_root_id=str(body.get("bound_root_id") or ""),
        )
    except AgentControlError as exc:
        _send_agent_control_error(handler, exc)
        return
    handler._send_json(202 if result.get("status") == "accepted" else 200, result)


# LLM: All agent-control endpoints share identical transport validation;
# parsing failure or unavailable service ends the request before scope resolution.
# 函数用途: 读取并校验一条子代理控制 JSON 请求。
def _read_agent_control_body(handler, server, *, allow_delegated=True) -> dict[str, object] | None:
    if require_trusted_source(handler):
        return None
    body = _read_gateway_json(handler)
    if body is _BODY_REJECTED:
        return None
    read_only = _read_http_delegated_scope(handler, body)
    if read_only is None:
        return None
    if read_only and not (allow_delegated(body) if callable(allow_delegated) else allow_delegated):
        _deny_delegated_http_control(handler)
        return None
    if not _client_service_available(handler, server):
        return None
    if not _require_http_conversation_id(handler, body):
        return None
    return body


# LLM: All delegated-agent HTTP operations must resolve the authenticated owner
# once, then pass that exact Agent and the unchanged scope through view/mutation.
# Resolution failure is fail-closed and can never fall back to server.agent.
# 函数用途: 为查看、插话、审批和停止统一找到当前用户自己的 Agent 与会话作用域。
def _agent_control_context(
    handler,
    server,
    body: dict[str, object],
    *,
    read_only: bool = False,
) -> tuple[object, GatewayControlScope]:
    user_id, channel = _request_channel(handler)
    scope = _gateway_control_scope(
        handler,
        body,
        user_id=user_id,
        channel=channel,
    )
    try:
        selector = resolve_loaded_gateway_scope_agent if read_only else resolve_gateway_scope_agent
        owner_agent = selector(server.agent, scope)
    except GatewayLockDeadlineExpired:
        raise
    except Exception as exc:
        raise AgentControlError(
            503,
            "AGENT_OWNER_UNAVAILABLE",
            "当前用户的子代理状态暂时不可用。",
        ) from exc
    if owner_agent is None:
        raise AgentControlError(
            503,
            "AGENT_OWNER_UNAVAILABLE",
            "当前用户的子代理状态暂时不可用。",
        )
    return owner_agent, scope


# LLM: Integer coercion is used only for display pagination and cannot affect
# run identity, permission, or lifecycle transitions.
# 函数用途: 将过程事件游标安全转换成非负整数。
def _safe_request_int(value: object) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


# LLM: Public control errors expose stable status/code/message fields only;
# nested exceptions and filesystem details never cross HTTP.
# 函数用途: 将子代理控制服务拒绝转换成结构化响应。
def _send_agent_control_error(handler, error: AgentControlError) -> None:
    handler._send_json(
        max(400, int(error.status or 500)),
        {
            "ok": False,
            "error_code": str(error.error_code or "AGENT_CONTROL_FAILED"),
            "error": str(error.message or "agent control failed"),
        },
    )


# LLM: 热/冷共用原异常/结构化错误分类，不解析正文；只有明确权限或owner码可升级为安全拒绝。
# 函数用途: 为通知产生点保留机器可判定的失败种类，未知错误保持原调用阶段的保守分类。
def _gateway_notice_failure_kind(error, default="corrupt_or_unknown"):

    if isinstance(error, Mapping):
        values = [error.get("error_code"), error.get("reason_code")]
        number = error.get("errno")
        permission = error.get("error") == "PermissionError"
        if error.get("category") == "runtime_busy":
            return "projection_transient"
    else:
        values = [getattr(error, "error_code", None), getattr(error, "reason_code", None)]
        number = error.errno if isinstance(error, OSError) else None
        permission = isinstance(error, PermissionError)
        if isinstance(error, ProjectionReadUnavailableError) and error.retryable:
            return "projection_transient"
    if "OWNER_MISMATCH" in values:
        return "owner_mismatch"
    if permission or "PERMISSION_DENIED" in values or (type(number) is int and number in {errno.EACCES, errno.EPERM}):
        return "permission_denied"
    return getattr(error, "failure_kind", default)


# LLM: 热/冷通知投影共用只读绑定解析，错误不能和正常无线程混淆；异常附机器分类由调用方输出。
# 函数用途: 读取精确会话线程，遇索引损坏或非法线程明确失败，不创建线程或恢复存储。
def _user_readonly_probe(store: object):
    if not isinstance(store, ConversationStore):
        return nullcontext()
    ref = resolve_kept_path(store.storage.bindings_path)
    return nullcontext() if ref is None else kept_files.readonly_probe_scope(ref.root, scope="user")


def _resolve_gateway_notice_thread(store: object, scope: GatewayControlScope) -> object | None:
    def ask():
        with _user_readonly_probe(store):
            return store.threads.resolve_report(
                channel=str(scope.channel or "").strip(),
                channel_conversation_id=str(scope.conversation_id or "").strip(),
                channel_user_id=str(scope.user_id or "").strip(),
            )

    thread, load_error = kept_files.look(ask)
    if load_error is not None:
        error = LookupError("thread index unavailable")
        error.failure_kind = _gateway_notice_failure_kind(load_error, "binding_invalid")
        error.source_error_type = load_error.get("error_type") or load_error.get("error") or type(error).__name__
        raise error
    if thread is not None:
        value = getattr(thread, "thread_id", None)
        if not isinstance(value, str) or not value or value != value.strip():
            raise LookupError("thread identity invalid")
    return thread


def _notice_view_errors(messages_ok, activity=None):
    """按已知子视图覆盖报告错误，保留其它已核对结果及游标。"""
    views = [] if messages_ok else ["messages"]
    if activity is not None:
        for view, field in (
            ("active_tasks", "active_task_projection_ok"),
            ("goal", "goal_projection_ok"),
            ("subagents", "subagent_projection_ok"),
            ("task_progress", "task_progress_projection_ok"),
            ("context_usage", "context_usage_projection_ok"),
        ):
            if activity.get(field) is False:
                views.append(view)
    return [_notice_view_error(view, activity) for view in views]


# LLM: 只按 agent_activity 的结构化告警码区分；本地存储目录权限需属主修复时重读无效，须给出修复动作而非重试。
# 函数用途: 生成单个子视图的错误回执，权限待修复的子代理视图使用专属错误码。
def _notice_view_error(view, activity):
    warnings = activity.get("subagent_projection_warnings") if view == "subagents" and activity is not None else None
    if isinstance(warnings, list) and "projection_permission_repair_required" in warnings:
        return {
            "view": view,
            "error_code": "PROJECTION_PERMISSION_REPAIR_REQUIRED",
            "effect_outcome": "not_started",
            "next_action": "本地存储目录权限过宽。默认目录可重启 Gateway 修复；自定义路径请使用权限为 0700 的专用目录，然后刷新。修复前子代理列表保持未知。",
        }
    if isinstance(warnings, list) and PROJECTION_TRANSIENT_WARNING in warnings:
        # S1-6（V2-W5）：可重试的瞬态读失败单独分型，带结构化原因；下一步仍是用上次有效游标重读。
        reason = next((item.removeprefix(PROJECTION_REASON_PREFIX) for item in warnings
                       if isinstance(item, str) and item.startswith(PROJECTION_REASON_PREFIX)), "unspecified")
        return {
            "view": view,
            "error_code": "PROJECTION_READ_UNAVAILABLE",
            "effect_outcome": "not_started",
            "retryable": True,
            "failure_kind": "projection_transient",
            "reason": {"reason": reason, "retryable": True},
            "next_action": "使用同一会话和该视图上次有效的游标重读。",
        }
    return {
        "view": view,
        "error_code": "NOTICE_VIEW_UNAVAILABLE",
        "effect_outcome": "not_started",
        "next_action": "使用同一会话和该视图上次有效的游标重读。",
    }


# LLM: 规范线程持有任务候选，每个类型化任务链接负责自己的生命周期。响应从规范run添加有界直属子任务显示投影；
# 通知及投影都不能创建任务状态、授权工作、重试或决定完成。进程流身份和事件序列共同回显，与持久消息字节游标独立。
#   S4-5n：游标重置与等待水位在 notice_pre_read_stamps 内共用一次读前消息源观测；空页缓存的读后复核仍各自重新观测。
# 函数用途: 投影线程身份、正文与执行绑定及独立失败原因；消息页失败不伪报绑定失信，轮询不初始化owner。
def read_gateway_client_notices(
    agent: object,
    *,
    scope: GatewayControlScope,
    after: int,
    paths: GatewayPaths | None = None,
    event_after: int = 0,
    event_stream_id: str = "",
    interactive_approvals: bool = False,
    display: NoticeDisplayCapabilities | None = None,
    cursor_thread_id: str | None = None,
    notice_watch=None,
) -> dict[str, object]:
    """返回当前 thread 的活动投影、后台过程事件与 after 之后的通知。"""

    display = display if display is not None else NoticeDisplayCapabilities()
    conversation_id = str(getattr(scope, "conversation_id", "") or "").strip()
    if not conversation_id:
        return _empty_gateway_notice_response(
            after,
            event_after,
            error="conversation_id required",
            binding_state="invalid", failure_kind="binding_invalid",
        )
    try:
        owner_agent = resolve_loaded_gateway_scope_agent(agent, scope)
    except Exception as exc:
        return _empty_gateway_notice_response(
            after,
            event_after,
            error="owner scope unavailable",
            binding_state="invalid", failure_kind=_gateway_notice_failure_kind(exc, "binding_invalid"),
        )
    if owner_agent is None:
        return _read_cold_owner_notice_projection(
            agent,
            scope=scope,
            after=after,
            event_after=event_after,
            event_stream_id=event_stream_id,
            display=display,
            cursor_thread_id=cursor_thread_id,
            notice_watch=notice_watch,
        )
    store = getattr(owner_agent, "conversation_store", None)
    if not isinstance(store, ConversationStore):
        return _empty_gateway_notice_response(
            after,
            event_after,
            error="conversation store unavailable",
            failure_kind="corrupt_or_unknown",
        )
    try:
        thread = _resolve_gateway_notice_thread(store, scope)
    except Exception as exc:
        return _empty_gateway_notice_response(
            after,
            event_after,
            error=f"thread resolve failed: {exc}",
            binding_state="invalid", failure_kind=_gateway_notice_failure_kind(exc, "binding_invalid"),
        )
    if thread is None:
        return _empty_gateway_notice_response(
            after,
            event_after,
            ok=True,
            event_stream_id=event_stream_id,
            agent_activity=ConversationAgentActivity().to_dict(),
        )
    thread_id = str(getattr(thread, "thread_id", "") or "")

    gw_probe = nullcontext() if paths is None else kept_files.readonly_probe_scope(paths.root, scope="gateway")
    with _user_readonly_probe(store), gw_probe:
        # S4-5n：游标重置判定与等待水位共用同一次读前消息源观测（只在本次读取内有效）。
        with notice_pre_read_stamps():
            if reset := _gateway_notice_cursor_reset(store, thread_id, cursor_thread_id, after):
                return reset
            watch = notice_watch(store, thread_id, owner_agent) if notice_watch is not None else None
        permission_requests = _gateway_agent_permission_requests(
            owner_agent,
            thread,
            interactive_approvals=interactive_approvals,
        )
        transcript = read_background_transcript_events(
            owner_agent,
            thread_id=thread_id,
            after=event_after,
            stream_id=event_stream_id,
            observe_stamp=watch.anchor_transcript if watch is not None else None,
        )
        activity = conversation_agent_activity(owner_agent, store, thread_id, display_thread=thread)
        activity_payload = activity.to_dict()

        notices, cursor, notices_ok = read_idle_message_page(
            owner_agent, store, thread_id, scope=scope, after=after, display=display,
        )
        payload = {
            "ok": notices_ok,
            "snapshot_ok": notices_ok,
            "view_errors": _notice_view_errors(notices_ok, activity_payload),
            "binding_state": "confirmed",
            "failure_kind": "" if notices_ok else "corrupt_or_unknown",
            "thread_id": thread_id,
            "notices": notices,
            "cursor": cursor,
            "transcript_events": [row for row in transcript["events"] if display.foreground_transcript or not row.get("gateway_request_id")],
            "event_cursor": transcript["cursor"],
            "event_stream_id": transcript["stream_id"],
            "events_truncated": transcript["truncated"],
            "active_task_count": activity.active_task_count,
            "execution_target": execution_target_payload(paths, store, thread_id),
            "agent_activity": activity_payload,
            "agent_permission_requests": permission_requests,
        }
        if not notices_ok:
            payload["error"] = "notices read failed"
        return payload


# LLM: 冷owner保持未加载，但已提交通知不能因Gateway重启丢失。只解析已认证home，检查有限规范存储布局，
# 恢复最新精确通道绑定；不构造Agent/backend/tool。加载前易失活动和审批保持空，回显旧流游标直到新真实流存在。
#   S4-5n：游标重置与等待水位在 notice_pre_read_stamps 内共用一次读前消息源观测。
# 函数用途: 冷用户只读恢复精确线程；owner/索引错误独立拒绝，消息页失败保留可信线程，不拉起Agent。
def _read_cold_owner_notice_projection(
    base_agent: object,
    *,
    scope: GatewayControlScope,
    after: int,
    event_after: int,
    event_stream_id: str,
    display: NoticeDisplayCapabilities,
    cursor_thread_id: str | None = None,
    notice_watch=None,
) -> dict[str, object]:

    idle_activity = ConversationAgentActivity().to_dict()
    payload = _empty_gateway_notice_response(
        after,
        event_after,
        ok=True,
        event_stream_id=event_stream_id,
        agent_activity=idle_activity,
    )
    payload["owner_state"] = "cold"
    home_paths = getattr(base_agent, "home_paths", None)
    home_root = getattr(home_paths, "root", None)
    if home_root is None:
        payload["ok"] = False
        payload["snapshot_ok"] = False
        payload["binding_state"] = "unavailable"
        payload["failure_kind"] = "corrupt_or_unknown"
        return payload
    try:
        owner = resolve_gateway_scope_owner(base_agent, scope)
        owner_home = resolve_owner_home(home_root, owner).home_dir
    except Exception as exc:
        return _empty_gateway_notice_response(after, event_after, binding_state="invalid",
            failure_kind=_gateway_notice_failure_kind(exc, "binding_invalid"), error="owner scope unavailable")

    candidates: list[tuple[float, str, object, object]] = []
    resolve_failed = False
    resolve_failure_kind = "binding_invalid"
    for store_root in existing_conversation_store_roots(owner_home):
        try:
            store = ConversationStore(store_root, initialize=False)
            thread = _resolve_gateway_notice_thread(store, scope)
        except Exception as exc:
            resolve_failed = True
            kind = _gateway_notice_failure_kind(exc, "binding_invalid")
            if resolve_failure_kind not in {"permission_denied", "owner_mismatch"}:
                resolve_failure_kind = kind
            continue
        if thread is None:
            continue
        candidates.append(
            (
                float(getattr(thread, "updated_at", 0.0) or 0.0),
                str(store_root),
                store,
                thread,
            )
        )
    if resolve_failed:
        payload["ok"] = False
        payload["snapshot_ok"] = False
        payload["binding_state"] = _unproven_binding_state(resolve_failure_kind)
        payload["failure_kind"] = resolve_failure_kind
        payload["error"] = "thread resolve failed"
        return payload
    if not candidates:
        return payload

    _updated_at, _root_key, store, thread = max(candidates, key=lambda item: item[:2])
    thread_id = str(getattr(thread, "thread_id", "") or "").strip()

    with kept_files.readonly_probe_scope(owner_home, scope="user"):
        # S4-5n：与热 owner 路径相同，游标重置判定与等待水位共用一次读前消息源观测。
        with notice_pre_read_stamps():
            if reset := _gateway_notice_cursor_reset(store, thread_id, cursor_thread_id, after):
                return reset
            if notice_watch is not None:
                notice_watch(store, thread_id, None)
        payload["thread_id"] = thread_id
        payload["binding_state"] = "confirmed"

        notices, cursor, notices_ok = read_idle_message_page(
            base_agent, store, thread_id, scope=scope, after=after, display=display,
        )
        if not notices_ok:
            payload["ok"] = False
            payload["snapshot_ok"] = False
            payload["failure_kind"] = "corrupt_or_unknown"
            payload["error"] = "notices read failed"
            payload["view_errors"] = _notice_view_errors(False)
            return payload
        payload["notices"] = notices
        payload["cursor"] = cursor
        return payload


# LLM: 游标重置只在已鉴权线程与已核实消息源尺寸之上判定，返回稳定的重置响应形状。
# 函数用途: 需要重置游标时返回重置响应，否则返回 None。
def _gateway_notice_cursor_reset(store, thread_id, cursor_thread_id, after):

    reason = notice_cursor_reset(store, thread_id, cursor_thread_id, after)
    if not reason:
        return None
    return {
        **_empty_gateway_notice_response(0, 0, ok=True, binding_state="confirmed"),
        "thread_id": thread_id,
        "cursor_reset": True,
        "cursor_reset_reason": reason,
    }


# LLM: 正好撞上别人写库而没读成，说明不了绑定对不对；报成 invalid 的话，窗口会停掉后台进程的显示并弹出范围未确认的提示。
# 函数用途: 没能核对会话绑定时，回包里的绑定状态写哪一种。
def _unproven_binding_state(failure_kind: str | None) -> str:
    return "unavailable" if failure_kind == "projection_transient" else "invalid"


# LLM: 空或失败快照共享稳定传输形状，客户端无需猜测缺失审批及活动字段；空投影回显进程游标，不声明新流或创建任务状态。
# 函数用途: 构造无线程或失败快照，保留独立机器原因，未知旧错误不得假装是正常空绑定。
def _empty_gateway_notice_response(
    after: int,
    event_after: int,
    *,
    ok: bool = False,
    event_stream_id: str = "",
    error: str = "",
    agent_activity: Mapping[str, object] | None = None,
    binding_state: str | None = None,
    failure_kind: str | None = None,
) -> dict[str, object]:
    if binding_state == "invalid":
        binding_state = _unproven_binding_state(failure_kind)
    payload: dict[str, object] = {
        "ok": bool(ok),
        "snapshot_ok": bool(ok),
        "view_errors": [],
        "binding_state": binding_state if binding_state is not None else "empty" if ok else "unavailable",
        "failure_kind": failure_kind if failure_kind is not None else "" if ok else "corrupt_or_unknown",
        "thread_id": "",
        "notices": [],
        "cursor": after,
        "transcript_events": [],
        "event_cursor": max(0, int(event_after or 0)),
        "event_stream_id": event_stream_id,
        "events_truncated": False,
        "active_task_count": 0,
        "execution_target": None,
        "agent_permission_requests": [],
    }
    if error:
        payload["error"] = error
    if agent_activity is not None:
        payload["agent_activity"] = dict(agent_activity)
    return payload


# 显式声明工具审批能力只选择本页子视图；租约由原审批写路由单独续接。
def _gateway_agent_permission_requests(
    agent: object,
    thread: object,
    *,
    interactive_approvals: bool,
) -> list[dict[str, object]]:
    if not interactive_approvals:
        return []
    root_task_id = str(getattr(thread, "workspace_task_id", "") or "").strip()
    if not root_task_id:
        return []

    try:
        return agent_tool_approval.list_pending_agent_tool_approvals(
            agent,
            root_task_id=root_task_id,
        )
    except (FileNotFoundError, OSError, RuntimeError, TypeError, ValueError):
        return []




# 函数用途: 从实际C原scope搜索或显式保存当前owner记忆，其它操作保持原只读与业务合同。
def handle_client_memory(handler, server) -> None:
    body = _read_trusted_client_body(handler, server)
    if body is _BODY_REJECTED:
        return
    if not isinstance(body, dict):
        handler._send_json(400, {"ok": False, "message": "记忆请求的 JSON 根须为对象。"})
        return
    with native_control_scope(handler, body, lambda: str(body.get("operation") or "").strip().lower() in {"recent", "search"}) as allowed:
        if not allowed:
            return
        user_id, channel = _request_channel(handler)
        if not _require_http_conversation_id(handler, body):
            return
        result = execute_gateway_client_memory(
            server.agent,
            scope=_gateway_control_scope(
                handler,
                body,
                user_id=user_id,
                channel=channel,
            ),
            operation=str(body.get("operation") or ""),
            query=str(body.get("query") or ""),
            content=str(body.get("content") or ""),
            kind=str(body.get("kind") or "fact"),
            limit=_request_limit(body, default=5),
            include_status=body.get("include_status") is True,
        )
        handler._send_json(200, result.to_dict())


def handle_client_history(handler, server) -> None:
    body = _read_trusted_client_body(handler, server)
    if body is _BODY_REJECTED:
        return
    user_id, channel = _request_channel(handler)
    if body.get("operation") == "list":
        handle_client_session_list(handler, server, body, user_id=user_id, channel=channel)
        return
    if not _require_http_conversation_id(handler, body):
        return
    before = body.get("before_message_cursor")
    if before is not None and (isinstance(before, bool) or not isinstance(before, int) or before < 0):
        handler._send_json(400, {"error": "invalid history cursor"})
        return
    scope = _gateway_control_scope(handler, body, user_id=user_id, channel=channel)
    if "target_thread_id" in body:
        handle_client_history_by_thread(handler, server, body, scope, before=before)
        return
    result = read_gateway_client_history(
        server.agent, scope=scope, max_turns=_request_limit(body, default=20), before_message_cursor=before,
    )
    # 只有显式成功且带线程身份的结果才补充活动投影；精简结果仍按原合同序列化。
    if getattr(result, "ok", False) and getattr(result, "thread_id", ""):
        result = replace(result, **inflight_projection.client_inflight_projection(server, scope, result.thread_id))
    handler._send_json(200, result.to_dict())


# LLM: 前端数量只作为资源上限，非法值不能变成无限查询或改变 owner 路由。
# 函数用途: 从 HTTP JSON 中读取有界正整数条数。
def _request_limit(body: dict[str, Any], *, default: int) -> int:
    try:
        return max(1, min(200, int(body.get("limit") or default)))
    except (TypeError, ValueError):
        return default


# LLM: 身份由认证中间件决定；workspace 原样进入版本化控制回执，具体路径由命令服务共用权限门校验。
# 函数用途: 投影 HTTP 控制作用域，保留显式非法目录输入以返回错误，不静默改为默认目录。
def _gateway_control_scope(
    handler,
    body: dict,
    *,
    user_id: str,
    channel: str,
    turn_stop: bool = False,
) -> GatewayControlScope:
    permission_user_id, permission = _request_identity(handler)
    if getattr(handler, "_auth_middleware", None) is None:
        user_id = str(body.get("user_id") or user_id).strip()
        channel = str(body.get("channel") or channel).strip()
    metadata = body.get("metadata")
    metadata = metadata if isinstance(metadata, dict) else {}
    reserved_stop = {"stop_scope", "target_thread_id", "target_thread_ids", "selected_stop_thread_id",
                     "include_unbound_stop_turns", "unbound_stop_thread_id", "pending_stop_exact_requeue"}
    allowed_stop = {"stop_scope", "target_thread_id"} if turn_stop else set()
    metadata = {key: value for key, value in metadata.items() if key not in reserved_stop - allowed_stop}
    # 展示权限来自本次认证事实，覆盖外部同名字段；后续投影不再访问认证服务。
    metadata = {**metadata, "host_path_display": "full" if host_paths_visible_to_viewer(
        channel, can_access_all_users=permission is None or permission.can_access_all_users,
        chat_type=(getattr(handler, "headers", {}) or {}).get("X-Channel-Chat-Type", "")) else "basename"}
    return GatewayControlScope(
        user_id=user_id,
        channel=channel,
        conversation_id=_http_conversation_id(body),
        metadata=dict(metadata),
        workspace=(body.get("workspace") if body.get("workspace") is not None else {})
        if "workspace" in body else None,
        all_user_access=(
            permission is None
            or bool(getattr(permission, "can_access_all_users", False))
        )
        and permission_user_id == user_id,
    )


# LLM: HTTP ingress preserves typed conversation, workspace and execution options without
# validating host paths here; the shared worker gate is the one filesystem authority.
# 函数用途: 将 HTTP 请求整理成和文件队列客户端一致的 Gateway ask 载荷。
def _build_ask_request(context: _AskRequestContext) -> dict:
    raw_metadata = context.body.get("metadata")
    metadata = dict(raw_metadata) if isinstance(raw_metadata, dict) else {}
    metadata.pop(GATEWAY_DELEGATED_SCOPE_KEY, None)
    delegated = gateway_delegated_read_only(context.body)
    if delegated:
        metadata[GATEWAY_DELEGATED_SCOPE_KEY] = {"mode": "read_only"}
    if not context.allow_active_turn and (delegated or "workspace" in context.body):
        # 本次独立排队，旧回合终止时不能按待投插话使本请求过期。
        metadata.pop("expected_turn_id", None)
        metadata.pop("expected_execution", None)
    metadata["user_id"] = context.user_id
    metadata["channel"] = context.channel
    metadata["host_path_display"] = "full" if context.preserve_host_paths else "basename"
    payload = {
        "id": context.request_id,
        "request_id": context.request_id,
        "kind": "ask",
        "goal": context.goal,
        "metadata": metadata,
        "priority": "interactive",
        "source": f"http:{context.channel}",
        "submitted_at": time.time(),
        # 进队时刻(§6-A 排队等待直方图的起点):/ask 直写 inbox 不经 write_gateway_request,
        # 曾缺此字段致 queue_wait 探针在 HTTP 主路径恒 0 样本(压测实锤)。
        "created_at": time.time(),
        "user_id": context.user_id,
        "conversation": _http_conversation_payload(context),
    }
    if (queued_ms := lane_queue_ms.get()) is not None:
        payload["lane_queue_ms"] = queued_ms
    if "verbose_level" in context.body:
        payload["verbose_level"] = context.body["verbose_level"]
    if "workspace" in context.body:
        raw_workspace = context.body.get("workspace")
        payload["workspace"] = (
            dict(raw_workspace)
            if isinstance(raw_workspace, dict)
            else {"invalid_payload_type": type(raw_workspace).__name__}
        )
    if _ask_body_has_execution_options(context.body):
        payload.update(GatewayAskExecutionOptions.from_payload(context.body).to_payload())
    return payload


# LLM: Legacy HTTP/IM callers may omit all execution options, but once any option is supplied the
# complete normalized snapshot is persisted so active-to-queued fallback cannot depend on defaults
# from a later process.
# 函数用途: 判断 `/ask` 是否显式携带执行选项或媒体 refs；引用仍须经过 owner 校验。
def _ask_body_has_execution_options(body: dict[str, Any]) -> bool:
    return any(
        key in body
        for key in (
            "inject",
            "prompt_files",
            "input_media",
            "save",
            "include_prompt",
            "resume_context",
            "client_capabilities",
        )
    )


# LLM: 身份公式只调用唯一http_input_identity；queue进入内容摘要防同ID切意图，省略/auto保持原摘要字节和重放合同。
# LLM: Stable request identity uses authenticated scope plus the opaque client message id. The
# separate input digest includes canonical content, so reusing that id for other input fails closed.
# 函数用途: 为可重试普通消息生成固定 Gateway 请求 ID 和服务端计算的内容指纹。
def _http_idempotent_request_identity(
    body: dict,
    *,
    goal: str,
    user_id: str,
    channel: str,
) -> tuple[str, str]:
    metadata = body.get("metadata")
    metadata = dict(metadata) if isinstance(metadata, dict) else {}
    message_id = str(metadata.get("message_id") or "").strip()
    if not message_id:
        return "", ""
    conversation_id = _http_conversation_id(body)
    request_id, identity = http_input_identity(user_id=user_id, channel=channel,
        conversation_id=conversation_id, message_id=message_id)
    canonical_metadata = {
        key: value
        for key, value in metadata.items()
        if key != "client_input_digest"
    }
    canonical_input = {
        **identity,
        "goal": str(goal or ""),
        "metadata": canonical_metadata,
        # 保留普通请求的原摘要字节，旧版已受理的同 ID 请求可安全重放。
        "system_task": {},
        "workspace": body.get("workspace") if isinstance(body.get("workspace"), dict) else {},
        "execution_options": GatewayAskExecutionOptions.from_payload(body).to_payload(include_chunk_replay=False),
    }
    if "delegated_scope" in body:
        canonical_input["delegated_scope"] = body["delegated_scope"]
    # 省略/auto保原digest字节；显式queue绑定同ID语义，重放不能切换为活动插话。
    if body.get("delivery_intent", "auto") != "auto":
        canonical_input["delivery_intent"] = body["delivery_intent"]
    # 显式档位也是幂等输入的一部分；省略时保留旧摘要字节。
    if "verbose_level" in body:
        canonical_input["verbose_level"] = body["verbose_level"]
    input_json = json.dumps(
        canonical_input,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return request_id, hashlib.sha256(input_json.encode("utf-8")).hexdigest()


# LLM: 会话投影只来自原HTTP认证/请求上下文，不创建canonical线程或替代owner解析。
# 函数用途: 将一次提交的通道和显示会话字段交给原会话绑定链路。
def _http_conversation_payload(context: _AskRequestContext) -> dict:
    conversation_id = _http_conversation_id(context.body)
    return {
        "channel": str(context.channel or "http"),
        "channel_conversation_id": conversation_id,
        "channel_user_id": str(context.user_id or "anonymous"),
        "canonical_user_id": str(context.user_id or "anonymous"),
    }


def _require_http_conversation_id(handler, body: dict) -> bool:
    if _http_conversation_id(body):
        return True
    handler._send_json(400, {"error": "conversation_id is required"})
    return False


# LLM: 沿既有字段优先级获取显示会话标识，default仅为原协议默认名，不证明canonical线程身份。
# 函数用途: 统一读取请求正文或metadata中的显示会话编号。
def _http_conversation_id(body: dict) -> str:
    if value := _first_conversation_id(body):
        return value
    metadata = body.get("metadata")
    if isinstance(metadata, dict):
        return _first_conversation_id(metadata) or "default"
    return "default"


# LLM: 只实现现有HTTP字段适配，不从标识或正文推出owner和权限；修改同步会话兼容测试。
# 函数用途: 按固定协议顺序取首个非空显示会话字段。
def _first_conversation_id(payload: dict) -> str:
    for key in ("conversation_id", "session_id", "thread_id", "channel_conversation_id"):
        value = str(payload.get(key) or "").strip()
        if value:
            return value
    return ""


# LLM: HTTP shutdown is admin-only and must target the PID generation currently recorded by this
# Gateway. A presence-only file can poison the next service-manager restart and is forbidden.
# 函数用途: 接收本机管理员停止请求，并把它精确投递给当前 Gateway 进程。
def handle_stop(handler, server) -> None:
    if require_admin_handler(handler):
        return  # 停网关需管理员:已发 403(鉴权未接线时返回 False,回环本机请求放行)
    headers = getattr(handler, "headers", None) or {}
    if headers.get("Content-Length") not in (None, "", "0"):
        try:
            body = handler._read_json()
        except (ValueError, TypeError):
            handler._send_json(400, {"ok": False, "error_code": "INVALID_ARGUMENTS",
                                     "effect_outcome": "not_started", "message": "停止请求正文无法解析。"})
            return
        if not isinstance(body, dict):
            handler._send_json(400, {"ok": False, "error_code": "INVALID_ARGUMENTS",
                                     "effect_outcome": "not_started", "message": "停止请求正文须为空或为对象。"})
            return
        if _deny_scoped_mutation(handler, body):
            return
    if server is None:
        handler._send_json(500, {"error": "server not initialized"})
        return
    server.paths.root.mkdir(parents=True, exist_ok=True)
    pid = get_running_pid(server.paths.pid, cleanup_stale=False)
    payload = write_targeted_gateway_stop_request(
        server.paths.pid,
        server.paths.stop_request,
        reason="http stop request",
        target_pid=pid,
        source="gateway_http",
    )
    if payload is None:
        handler._send_json(409, {"error": "gateway process identity unavailable"})
        return
    server.status_publisher.note_stopping(payload)
    handler._send_json(200, {"status": "stopping"})
