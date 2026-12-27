# 模块用途: 原私卡action仅扩同一回执v5，旧slash和v1-v4字节不变；保存唯一控制回执并处理安全重试，目录、目标或命令变化不能借用原消息编号执行。
# LLM: 模型菜单的条件与正文同属原收据输入；无新条件的历史输入摘要保持字节兼容。
# 模块用途: 管理控制命令原身份、内容摘要和唯一副作用收据。
from __future__ import annotations

"""LLM: Persist one authenticated slash-control operation before any side effect.

模块用途: 为 `/control` 与 `/ask` 中的系统命令保存唯一操作回执；网络重试只重放同一
结果，进程在副作用边界崩溃时保留明确 unknown，而不是再次执行 `/stop`、`/compact`
或 `/goal`。
"""

import hashlib
import json
import math
import os
import re
import stat
import struct
import threading
import time
from array import array
from bisect import bisect_left
from collections import OrderedDict
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from ..common import nofollow_fs
from ..common.cache_freshness import cache_entry_trustworthy
from ..common.cleanup_calendar import DAY_SECONDS, preserved_cleanup
from ..common.nofollow_fs import open_directory_beneath, read_bytes_beneath, unlink_file_beneath
from ..common.strict_json import load_strict_json
from ..concurrency.lock_order import LockLevel
from ..conversation.control_commands import (
    CONTROL_RETRY_WINDOW_SECONDS,
    ConversationControlCommand,
    ConversationControlResult,
    new_session_retry_ended_message,
    parse_conversation_control,
    persisted_control_command_text,
    unconfirmed_stop_message,
)
from ..conversation.verbose import tui_streaming_client
from ..owner_scoped_pool import PoolCapacityExceededError
from ..runtime_errors import DataCorruptionError, runtime_error_report
from ..settings.thread_setting_write import setting_write_scope
from ..user_space.owner_resolver import OwnerIdentity
from . import http_lanes
from .control_service import (
    GatewayControlScope,
    GatewayNewSessionBindingChanged,
    bind_gateway_control_scope_owner,
    control_resource_refusal,
    execute_gateway_conversation_control,
    note_control_status_change,
    reconcile_gateway_steer_delivery,
    resolve_turn_stop_targets,
)
from .event_points import command_completed
from .gateway_state_bounds import GATEWAY_STATE_MAX_BYTES
from .io import (
    GatewayHTTPEffectReference,
    GatewayInitialWriteConflict,
    GatewayLockDeadlineExpired,
    bind_gateway_http_effect_reference,
    gateway_initial_write_path,
    gateway_post_action_commit_scope,
    gateway_request_remaining_seconds,
    gateway_stop_lock_scope,
    gateway_terminal_cleanup_scope,
    gateway_turn_transition,
    read_json_file_report,
    try_gateway_turn_transition,
    try_locked_file_transition,
    write_json_file_atomic,
)
from .loop_health import segment_stage
from .paths import GatewayPaths
from .queue_service import QueuedStopCleanupPending

_CONTROL_OPERATION_SCHEMA = "gateway_control_operation.v2"
_CONTROL_INPUT_DIGEST_LEGACY_VERSION = 1
_CONTROL_INPUT_DIGEST_TARGET_VERSION = 2
_CONTROL_INPUT_DIGEST_CURRENT_VERSION = 4
_CONTROL_INPUT_DIGEST_VERSIONS = frozenset({
    6,
    5,  # 仅原签名私卡决定action；正常slash仍选择原v1-v4。
    _CONTROL_INPUT_DIGEST_LEGACY_VERSION,
    _CONTROL_INPUT_DIGEST_TARGET_VERSION,
    3,
    _CONTROL_INPUT_DIGEST_CURRENT_VERSION,
})
_CONTROL_OPERATION_STATES = frozenset({
    "prepared",
    "executing",
    "completed",
    "terminal_unknown",
    # S1-4（D-4）：只用于 stop。取消已送达、退出证明尚未全部成立，由后台车道继续收敛。
    "stop_convergence_pending",
    # S1-4（D-4）：只用于 stop。期限内未能证明全部退出，或旧回执没有冻结清单；客户端据此停止轮询，不自动重复停止。
    "physical_exit_unconfirmed",
})
# 不再推进的回执状态：保留期到后可退役，客户端据此停止轮询。
_CONTROL_SETTLED_STATES = frozenset({"completed", "terminal_unknown", "physical_exit_unconfirmed"})
_CONTROL_PREFLIGHT_KINDS = frozenset({"new", "compact", "steer"})
# 带冻结清单的 stop 回执仍在收敛中的状态；只有这两种状态需要停止义务驱动。
_STOP_IN_PROGRESS_STATES = frozenset({"executing", "stop_convergence_pending"})
# stop 回执里同 ID 重试与后台车道可以继续推进的状态。
_STOP_CONTINUABLE_STATES = frozenset({"executing", "stop_convergence_pending", "physical_exit_unconfirmed"})
_CONTROL_OPERATION_ID = re.compile(r"^gwctl-msg-[0-9a-f]{32}$")
# 各根只保留一个续扫句柄，上限防止长期开启的维护进程累计句柄。
_CONTROL_RETENTION_MAX_CURSORS = 32
_CONTROL_RETENTION_SCANS = OrderedDict()
# 证明只覆盖稳定历史。停止义务仍由停止车道推进，损坏文件只缓存身份，不保存正文。
_CONTROL_RETENTION_PROOFS = OrderedDict()
# 每根单独复核的回执数量上限，整点审计时换下一批。
_CONTROL_RECHECK_LIMIT = 128
# 即使目录一直静置也重新核验所有控制回执的间隔。
_CONTROL_FULL_AUDIT_SECONDS = 3600
# S4-5g：目录 mtime 距本轮开始不足这么多秒时不发整轮证明（粗粒度时间戳下同一时钟格内的新增可能不改 mtime）。
_CONTROL_RETENTION_RACY_STAMP_SECONDS = 2.0
# S4-5g：「目录过新」判定读真实墙钟与文件 mtime 比较，导入时单独绑定，替换本模块 time 属性（只控单调时钟）的调用方不受影响。
_retention_wall_clock = time.time
_CONTROL_RETENTION_SCAN_LOCK = threading.Lock()
_CONTROL_RESULT_PROJECTION_FIELDS = frozenset({
    "kind",
    "ok",
    "message",
    "request_id",
    "delivery_status",
    "guidance_dedupe_key",
    "error_code",
    "task_status",
    "details",
    # 目标请求冻结的完整路径展示事实（S12），只在 full 时出现，IM 适配层回送本条控制回复时沿用。
    "host_path_display",
})


# LLM: Missing stable client identity is a protocol error, not permission to invent a retry key.
# 类用途: 表示外部控制命令没有提供可跨网络重试复用的消息 ID。
class GatewayControlOperationIdentityRequired(ValueError):
    pass


# LLM: A stable client message id has exactly one canonical command digest for its lifetime.
# 类用途: 表示同一消息 ID 被另一条命令、另一回合或另一份权限事实重复使用。
class GatewayControlOperationConflict(ValueError):
    pass


# LLM: 只运输脱敏正文、最终摘要与原文SHA256，不携带密码，不改变原操作锁或签发权限。
# 类用途: 将同一次控制输入作为不可变整体传入原准备链，避免新增散落参数。
@dataclass(frozen=True)
class _ControlOperationInput:
    command_text: str
    input_digest: str
    secret_command_sha256: str = ""


# LLM: This file is the sole transport-level fact for one control operation. It freezes an exact
# turn or manual-Compact target when present; command-specific stores remain effect authority and
# ``terminal_unknown`` never claims that an effect failed.
# 显式 workspace 与命令一起冻结并签入 v3 摘要，不能由重试或当前 HTTP 请求替换。
# 类用途: 保存原控制身份、精确目标和执行阶段；私卡action不是执行许可，完整回执校验先于执行。
@dataclass(frozen=True)
class GatewayControlOperationReceipt:
    operation_id: str
    input_digest: str
    command_text: str
    command_kind: str
    user_id: str
    channel: str
    conversation_id: str
    channel_chat_type: str
    channel_chat_id: str
    owner_provider: str
    owner_kind: str
    owner_id: str
    owner_ref_digest: str
    client_message_id: str
    expected_turn_id: str
    target_control_message_id: str
    all_user_access: bool
    state: str
    input_digest_version: int = _CONTROL_INPUT_DIGEST_CURRENT_VERSION
    result: dict[str, Any] = field(default_factory=dict)
    error: dict[str, Any] = field(default_factory=dict)
    updated_at: float = 0.0
    created_at: float = 0.0
    # v2（tref2）：本回合的会话线程 id（执行时解析一次，与工具事件同源）；旧回执没有该字段时为空。
    conversation_thread_id: str = ""
    workspace: object = None
    expected_execution: object = None
    private_approval: object = None
    model_payload: object = None
    secret_command_sha256: str = ""
    client_tui_streaming: bool = False
    stop_scope: str = ""
    target_thread_id: str = ""
    target_thread_ids: tuple[str, ...] = ()
    # S1-4：stop 首次受理时冻结的候选目标与实际停止的目标；不参与输入摘要，旧回执没有该字段。
    stop_manifest: object = None
    # 仅返回本次提交未进入副作用边界的结果，磁盘上的 prepared 仍允许同 ID 重试。
    submission_refusal: ConversationControlResult | None = field(default=None, compare=False, repr=False)

    # LLM: 只持久化脱敏正文及可选原命令哈希，绝不保存密码明文；旧无密码回执字节不变。
    # 函数用途: 保存规范控制回执及可选私卡动作，不序列化AGENTS、Memory封印、RunParams或writer。
    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema_version": _CONTROL_OPERATION_SCHEMA,
            "operation_id": self.operation_id,
            "input_digest": self.input_digest,
            "command_text": self.command_text,
            "command_kind": self.command_kind,
            "user_id": self.user_id,
            "channel": self.channel,
            "conversation_id": self.conversation_id,
            "conversation_thread_id": self.conversation_thread_id,
            "channel_chat_type": self.channel_chat_type,
            "channel_chat_id": self.channel_chat_id,
            "owner_provider": self.owner_provider,
            "owner_kind": self.owner_kind,
            "owner_id": self.owner_id,
            "owner_ref_digest": self.owner_ref_digest,
            "client_message_id": self.client_message_id,
            "expected_turn_id": self.expected_turn_id,
            "target_control_message_id": self.target_control_message_id,
            "all_user_access": self.all_user_access,
            "state": self.state,
            "input_digest_version": self.input_digest_version,
            "updated_at": self.updated_at,
        }
        if self.created_at:
            payload["created_at"] = self.created_at
        if self.client_tui_streaming:
            payload["client_tui_streaming"] = True
        if self.stop_scope:
            payload.update(stop_scope=self.stop_scope, target_thread_id=self.target_thread_id,
                           target_thread_ids=list(self.target_thread_ids))
        if self.result:
            payload["result"] = dict(self.result)
        if self.error:
            payload["error"] = dict(self.error)
        if self.workspace is not None:
            payload["workspace"] = self.workspace
        if self.expected_execution is not None:
            payload["expected_execution"] = self.expected_execution
        if self.private_approval is not None:
            payload["private_approval"] = self.private_approval
        if self.model_payload is not None:
            payload["model_payload"] = self.model_payload
        if self.secret_command_sha256:
            payload["secret_command_sha256"] = self.secret_command_sha256
        if self.stop_manifest is not None:
            payload["stop_manifest"] = self.stop_manifest
        return payload

    # LLM: 读回时用脱敏正文与原命令哈希重算摘要，拒绝字段篡改；无哈希的旧账仍沿原校验。
    # 旧分派回执携带外部执行事实，保留原件，避免本机重复执行。
    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> GatewayControlOperationReceipt:
        if str(data.get("schema_version") or "").strip() != _CONTROL_OPERATION_SCHEMA:
            raise DataCorruptionError("gateway control operation schema is invalid")
        if data.get("dispatch") is not None:
            raise DataCorruptionError("dispatched control receipt cannot be resumed by this gateway")
        state = str(data.get("state") or "").strip()
        if state not in _CONTROL_OPERATION_STATES:
            raise DataCorruptionError("gateway control operation state is invalid")
        if not isinstance(data.get("all_user_access", False), bool):
            raise DataCorruptionError("gateway control operation access fact is invalid")
        if "result" in data and not isinstance(data.get("result"), dict):
            raise DataCorruptionError("gateway control operation result is invalid")
        if "error" in data and not isinstance(data.get("error"), dict):
            raise DataCorruptionError("gateway control operation error is invalid")
        if type(data.get("client_tui_streaming", False)) is not bool:
            raise DataCorruptionError("gateway control client display capability is invalid")
        raw_digest_version = data.get("input_digest_version")
        if raw_digest_version is None:
            digest_version = 0
        elif isinstance(raw_digest_version, bool) or not isinstance(
            raw_digest_version, int
        ):
            raise DataCorruptionError("gateway control operation digest version is invalid")
        elif raw_digest_version not in _CONTROL_INPUT_DIGEST_VERSIONS:
            raise DataCorruptionError("gateway control operation digest version is unsupported")
        else:
            digest_version = raw_digest_version
        stop_scope = data.get("stop_scope", "")
        target_thread_id = data.get("target_thread_id", "")
        target_thread_ids = data.get("target_thread_ids", [])
        if (type(stop_scope) is not str or type(target_thread_id) is not str or type(target_thread_ids) is not list
                or any(type(thread_id) is not str or not thread_id for thread_id in target_thread_ids)):
            raise DataCorruptionError("gateway turn stop receipt targets are invalid")
        receipt = cls(
            operation_id=str(data.get("operation_id") or "").strip(),
            input_digest=str(data.get("input_digest") or "").strip(),
            command_text=str(data.get("command_text") or "").strip(),
            command_kind=str(data.get("command_kind") or "").strip(),
            user_id=str(data.get("user_id") or "").strip(),
            channel=str(data.get("channel") or "").strip(),
            conversation_id=str(data.get("conversation_id") or "").strip(),
            conversation_thread_id=str(data.get("conversation_thread_id") or "").strip(),
            channel_chat_type=str(data.get("channel_chat_type") or "").strip().lower(),
            channel_chat_id=str(data.get("channel_chat_id") or "").strip(),
            owner_provider=str(data.get("owner_provider") or "").strip(),
            owner_kind=str(data.get("owner_kind") or "").strip(),
            owner_id=str(data.get("owner_id") or "").strip(),
            owner_ref_digest=str(data.get("owner_ref_digest") or "").strip(),
            client_message_id=str(data.get("client_message_id") or "").strip(),
            expected_turn_id=str(data.get("expected_turn_id") or "").strip(),
            target_control_message_id=str(
                data.get("target_control_message_id") or ""
            ).strip(),
            all_user_access=bool(data.get("all_user_access", False)),
            state=state,
            input_digest_version=digest_version,
            result=dict(data.get("result")) if isinstance(data.get("result"), dict) else {},
            error=dict(data.get("error")) if isinstance(data.get("error"), dict) else {},
            updated_at=_control_operation_timestamp(data.get("updated_at")),
            created_at=_control_operation_timestamp(data.get("created_at", 0.0)),
            workspace=data.get("workspace"),
            expected_execution=data.get("expected_execution"),
            private_approval=data.get("private_approval"),
            model_payload=data.get("model_payload"),
            secret_command_sha256=data.get("secret_command_sha256", ""),
            client_tui_streaming=data.get("client_tui_streaming", False),
            stop_scope=stop_scope,
            target_thread_id=target_thread_id,
            target_thread_ids=tuple(target_thread_ids),
            stop_manifest=data.get("stop_manifest"),
        )
        matched_digest_version = _validate_control_operation_receipt(receipt)
        return (
            replace(receipt, input_digest_version=matched_digest_version)
            if receipt.input_digest_version == 0
            else receipt
        )


# LLM: Receipt filenames expose neither provider message ids nor conversation names.
# 函数用途: 返回一条控制操作回执的唯一文件位置。
def gateway_control_operation_path(paths: GatewayPaths, operation_id: str) -> Path:
    normalized = str(operation_id or "").strip()
    if not _CONTROL_OPERATION_ID.fullmatch(normalized):
        raise ValueError("gateway control operation id is invalid")
    return paths.root / "control_operations" / f"{normalized}.json"


# LLM: The operation lock is ordered outside exact-turn and conversation-mailbox locks. The
# namespace prefix prevents an operation id from aliasing a real Gateway turn id.
# 函数用途: 取得单条控制操作跨进程共用的状态转换锁。
def gateway_control_operation_transition(paths: GatewayPaths, operation_id: str):
    normalized = str(operation_id or "").strip()
    if not _CONTROL_OPERATION_ID.fullmatch(normalized):
        raise ValueError("gateway control operation id is invalid")
    return gateway_turn_transition(paths, f"control-operation:{normalized}")


# LLM: Duplicate POST and GET status probes use the same C lock in non-blocking mode. Failure to
# acquire permits only atomic receipt replay; it never permits another effect execution.
# 函数用途: 非阻塞尝试领取一条控制操作锁，供活跃长命令立即返回 executing 状态。
def try_gateway_control_operation_transition(paths: GatewayPaths, operation_id: str):
    normalized = str(operation_id or "").strip()
    if not _CONTROL_OPERATION_ID.fullmatch(normalized):
        raise ValueError("gateway control operation id is invalid")
    return try_gateway_turn_transition(paths, f"control-operation:{normalized}")


@dataclass(frozen=True)
class _ControlRetentionFence:
    native: bool
    lifecycle: object | None = None

    def held(self):
        if self.lifecycle is not None:
            try:
                self.lifecycle.require_held()
            except (RuntimeError, OSError):
                return False
        return True


@contextmanager
def _control_retention_fence(root, *, native):
    from .standalone_lifecycle import _HELD

    target = Path(os.path.abspath(root)) / "coordinator.lock"
    lifecycle = next((held for held in tuple(_HELD) if held.path == target), None)
    if lifecycle is not None:
        try:
            lifecycle.require_held()
        except (RuntimeError, OSError):
            yield None
            return
        yield _ControlRetentionFence(native, lifecycle)
        return
    # 服务未启动时也要取得同一生命周期锁，避免和启动交错。
    with try_locked_file_transition(root / "coordinator", category=LockLevel.CG) as stable:
        yield _ControlRetentionFence(native) if stable else None


def _control_retention_raw(root, name):
    return read_bytes_beneath(root, ('control_operations', name), max_bytes=GATEWAY_STATE_MAX_BYTES)


def _control_receipt_stat(directory, name):
    if type(directory) is int:
        return os.stat(name, dir_fd=directory, follow_symlinks=False)
    return os.lstat(directory / name)


# 返回最早到龄依据。损坏时只记本版指纹，未核实或有恢复义务时返回 None，保留单项复核。
def _retire_control_receipt(paths, directory, directory_info, name, *, cutoff, deadline, result, fence,
                            calendar, damaged=None) -> float | tuple | None:
    operation_id = name.removesuffix('.json')
    result["examined"] += 1
    try:
        # 游标跨分片保留，元数据必须通过本片重新核验的目录句柄或路径链读取。
        info = _control_receipt_stat(directory, name)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            return
        version = _control_retention_stamp(info)
        if damaged == version:
            return damaged
        if time.monotonic() >= deadline:
            return
        with segment_stage("receipt_read"):
            raw = _control_retention_raw(paths.root, name)
        # 读完一条后收齐这一条的到龄依据。补登记与退役仍要在各自的写入前检查期限。
        if raw is None:
            return
        try:
            with segment_stage("receipt_validate"):
                payload = load_strict_json(raw)
                if not isinstance(payload, dict):
                    return version
                receipt = GatewayControlOperationReceipt.from_dict(payload)
        except (ValueError, DataCorruptionError, TypeError, KeyError, OverflowError, RecursionError):
            return version
        if receipt.operation_id != operation_id:
            return version
        needs_stop_recovery = (receipt.command_kind == "stop" and receipt.stop_manifest is not None
                               and (_stop_needs_drive(receipt) or _pending_process_proof(receipt)))
        if needs_stop_recovery:
            from .stop_convergence import restore_stop_obligation

            # 收敛或补交尚未结束时，原车道可从回执恢复。欠原代关闭的回执不能到龄退役。
            with segment_stage("restore_stop"):
                restore_stop_obligation(
                    paths, operation_id, deadline=deadline,
                    noted_at=_stop_deadline_origin(receipt.stop_manifest) or receipt.updated_at,
                )
        if receipt.state not in _CONTROL_SETTLED_STATES:
            result["kept_nonterminal"] += 1
            # 未决项不进耐久日历，旧写者即使连续换代也不会遮住恢复责任。
            return None if needs_stop_recovery else math.inf
        if receipt.state == "physical_exit_unconfirmed" and receipt.stop_manifest:
            from .stop_convergence import stop_ptys_await_proof

            manifest = receipt.stop_manifest
            if (manifest.get("pending_authority_close") or _pending_first_delivery_open(manifest) or stop_ptys_await_proof(manifest)
                    or _pending_process_proof(receipt) or time.time() < _late_stop_proof_deadline(manifest)):
                result["kept_referenced"] += 1
                return
        if receipt.updated_at >= cutoff:
            if needs_stop_recovery:
                return None
            if _control_retention_stamp(_control_receipt_stat(directory, name)) == version:
                calendar.note(_receipt_generation(name, info.st_ino), receipt.updated_at)
            return float(receipt.updated_at)
        if time.monotonic() >= deadline:
            return
        path = gateway_control_operation_path(paths, operation_id)
        # 原操作事务在外，回执文件锁在内。锁内重核原内容及目录身份，避免旧快照覆盖状态推进。
        with segment_stage("retire"), try_gateway_control_operation_transition(paths, operation_id) as admitted:
            if not admitted:
                return
            with try_locked_file_transition(path, category=LockLevel.JSON_PATH) as locked:
                if not locked or _control_retention_raw(paths.root, name) != raw:
                    return
                latest = _control_receipt_stat(directory, name)
                parent = (path.parent.lstat() if fence.native
                          else nofollow_fs._portable_directory(paths.root, ("control_operations",), create=False).lstat())
                if (not os.path.samestat(info, latest) or latest.st_nlink != 1
                        or not os.path.samestat(directory_info, parent)
                        or time.monotonic() >= deadline):
                    return
                if not fence.held():
                    return
                if fence.native:
                    os.unlink(name, dir_fd=directory)
                else:
                    unlink_file_beneath(paths.root, ("control_operations", name))
                result["removed"] += 1
    except (OSError, ValueError, DataCorruptionError, TypeError, KeyError):
        return


# LLM: S4-5g：目录戳取设备、inode、大小、mtime、ctime；回执写口都是同目录原子替换，新增、替换、删除都会改它。
# 函数用途: 把目录或单个回执的 stat 结果压成可比较的版本。
def _control_retention_stamp(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


_RECEIPT_INDEX = ("projection_state", "control_receipt_calendar.bin")
_RECEIPT_ROW = struct.Struct(">Qd")
_RECEIPT_BLOCK = struct.Struct(">I32s")


# 函数用途: 从目录项取得一次原子发布的标识。只用它跳过未到龄项，退役仍要锁内核原件。
def _receipt_generation(name, inode):
    return int.from_bytes(hashlib.blake2b(f"{name}/{inode}".encode("ascii"), digest_size=8).digest())


class _ReceiptCalendar:
    """按检查片追加已核实的到龄依据。每条两个数，目录换代、损坏或中断都不授予删除权。"""

    # 函数用途: 分桶保存紧凑有序数组，避免每条回执常驻文件名、字典和浮点对象。
    def __init__(self, stamp):
        self.header = f"receipt.v1/{stamp[0]}/{stamp[1]}\n".encode("ascii")
        self.buckets = {}
        self.pending = bytearray()
        self.size = 0
        self.rebuild = False

    # 函数用途: 只恢复校验通过的整片。尾片未写完时沿用之前的片，下一次发表时清掉断尾。
    def load(self, root, result):
        try:
            raw = read_bytes_beneath(root, _RECEIPT_INDEX, max_bytes=GATEWAY_STATE_MAX_BYTES)
        except (OSError, nofollow_fs.ManagedFileReadLimitExceeded) as exc:
            result["receipt_index_error"] = type(exc).__name__
            return
        if raw is None:
            return
        if not raw.startswith(self.header):
            result["receipt_index_error"] = "RECEIPT_INDEX_GENERATION_CHANGED"
            return
        offset = len(self.header)
        view = memoryview(raw)
        while offset + _RECEIPT_BLOCK.size <= len(raw):
            length, checksum = _RECEIPT_BLOCK.unpack_from(raw, offset)
            start = offset + _RECEIPT_BLOCK.size
            end = start + length
            if (end > len(raw) or length % _RECEIPT_ROW.size
                    or hashlib.sha256(view[start:end]).digest() != checksum):
                break
            for token, updated in _RECEIPT_ROW.iter_unpack(view[start:end]):
                self.insert(token, updated, seen=False)
            offset = end
        if offset == len(raw):
            self.size = offset
        else:
            result["receipt_index_error"] = "RECEIPT_INDEX_INCOMPLETE_BLOCK"
            self.rebuild = True

    # 函数用途: 对同一文件代次只留一条到龄记录。
    def insert(self, token, updated, *, seen):
        bucket = token & 31
        if bucket not in self.buckets:
            self.buckets[bucket] = array("Q"), array("d"), bytearray()
        keys, times, present = self.buckets[bucket]
        pos = bisect_left(keys, token)
        if pos < len(keys) and keys[pos] == token:
            times[pos] = updated
            present[pos] = seen
        else:
            keys.insert(pos, token)
            times.insert(pos, updated)
            present.insert(pos, seen)

    # 函数用途: 同名换代或到龄时交回原校验流程，过期记录不能直接驱动删除。
    def lookup(self, token, cutoff):
        bucket = self.buckets.get(token & 31)
        if bucket is not None:
            keys, times, present = bucket
            pos = bisect_left(keys, token)
            if pos < len(keys) and keys[pos] == token and times[pos] >= cutoff:
                present[pos] = 1
                return times[pos]
        return None

    # 函数用途: 只登记本片真正读过的稳定代次，不记损坏、锁忙和待恢复的回执。
    def note(self, token, updated):
        self.insert(token, updated, seen=True)
        self.pending.extend(_RECEIPT_ROW.pack(token, updated))

    # 函数用途: 仅完整列名后清掉已经消失的代次，失效记录多过有效记录时一起回收旧片。
    def finish(self):
        count = 0
        for keys, times, present in self.buckets.values():
            if 0 in present:
                for pos in range(len(present) - 1, -1, -1):
                    if not present[pos]:
                        del keys[pos], times[pos], present[pos]
            present[:] = bytes(len(keys))
            count += len(keys)
        if self.size > 2 * (len(self.header) + _RECEIPT_BLOCK.size + count * _RECEIPT_ROW.size):
            self.rebuild = True

    # 函数用途: 重建时逐桶输出，避免拼出第二份全量内存副本。
    def chunks(self):
        yield self.header
        for keys, times, _ in self.buckets.values():
            if keys:
                data = b"".join(_RECEIPT_ROW.pack(key, stamp) for key, stamp in zip(keys, times, strict=True))
                yield _RECEIPT_BLOCK.pack(len(data), hashlib.sha256(data).digest())
                yield data

    # 函数用途: 只追加本片新核实的代次，断尾或积累大量废片时原子换新。
    def save(self, root, result):
        if not self.pending and not self.rebuild:
            return
        new_size = self.size + _RECEIPT_BLOCK.size + len(self.pending)
        try:
            if not self.size or self.rebuild or new_size > GATEWAY_STATE_MAX_BYTES:
                size = len(self.header) + sum(_RECEIPT_BLOCK.size + len(keys) * _RECEIPT_ROW.size
                                             for keys, _, _ in self.buckets.values() if keys)
                if size > GATEWAY_STATE_MAX_BYTES:
                    result["receipt_index_error"] = "RECEIPT_INDEX_CAPACITY"
                    return
                nofollow_fs.write_chunks_atomic_beneath(root, _RECEIPT_INDEX, self.chunks())
                self.size = size
                self.rebuild = False
            else:
                block = _RECEIPT_BLOCK.pack(len(self.pending), hashlib.sha256(self.pending).digest())
                nofollow_fs.append_text_beneath(root, _RECEIPT_INDEX, block + self.pending)
                self.size = new_size
        except OSError as exc:
            result["receipt_index_error"] = type(exc).__name__
            self.rebuild = True
        finally:
            self.pending.clear()


@dataclass(frozen=True)
class _ControlRetentionProof:
    stamp: tuple
    oldest: float
    audit_after: float
    sampled_at: float
    held_until: float | None
    recheck: OrderedDict[str, tuple | None]
    calendar: _ReceiptCalendar
    registration_stamp: tuple | None
    rotate_after: str


@dataclass
class _ControlRetentionScan:
    # 复核与只读核对使用相同的原有单片上限。
    recheck_page_size = 8
    stamp: tuple
    audit_after: float
    calendar: _ReceiptCalendar
    entries: Any = None
    registered: dict[str, int] = field(default_factory=dict)
    registration_stamp: tuple | None = None
    oldest: float = math.inf
    remaining: int = 0
    recheck: OrderedDict[str, tuple | None] = field(default_factory=OrderedDict)
    rotate_after: str = ""
    candidates: list[tuple[bool, str, tuple | None]] = field(default_factory=list)
    interrupted: tuple[str, tuple | None, os.DirEntry | None] | None = None
    blocked: bool = False

    def close(self):
        if self.entries is not None:
            self.entries.close()

    def remember(self, name, damaged):
        if self.entries is None:
            # 普通复核只把本次取出的未决项放回队尾，不改变小时游标。
            self.recheck[name] = damaged
            return
        # 列名顺序不稳定。按上批末名之后、再从头的顺序，只保留下批最前面的 128 条。
        key = (name <= self.rotate_after, name)
        pos = bisect_left(self.candidates, key)
        if pos < _CONTROL_RECHECK_LIMIT:
            if len(self.candidates) == _CONTROL_RECHECK_LIMIT:
                self.candidates.pop()
            self.candidates.insert(pos, (*key, damaged))

    def take(self):
        if self.interrupted is not None:
            item, self.interrupted = self.interrupted, None
            return item
        if self.entries is None:
            if not self.remaining:
                return None
            self.remaining -= 1
            return (*self.recheck.popitem(last=False), None)
        entry = next(self.entries, None)
        return (entry.name, None, entry) if entry is not None else None


def _scan_control_receipts(paths, directory, *, now, cutoff, max_entries, deadline, result, fence, proof):
    key = paths.root
    info = os.fstat(directory) if fence.native else directory.lstat()
    stamp = _control_retention_stamp(info)
    preserved = preserved_cleanup(key, ('projection_state', 'control_receipt_calendar.json'), now,
                                  max_bytes=GATEWAY_STATE_MAX_BYTES)
    if preserved is not None:
        result['preserved_cleanup'] = {preserved.reason: 1}
        # 保全期里没有任何已过期的日期，继续扫描回执、恢复未结义务，不退役原件。
        cutoff = -math.inf
    with _CONTROL_RETENTION_SCAN_LOCK:
        scan = _CONTROL_RETENTION_SCANS.pop(key, None)
        # 仅取到同一份证明的扫描者能接管轮转表；并行片不能共享可变游标。
        previous = _CONTROL_RETENTION_PROOFS.pop(key, None)
        if previous is not proof:
            proof = None
    if scan is not None and scan.stamp[:2] != stamp[:2]:
        scan.close()
        scan = None
    if scan is None:
        if proof is not None and proof.stamp == stamp:
            scan = _ControlRetentionScan(stamp, proof.audit_after, proof.calendar, oldest=proof.oldest,
                                         registration_stamp=proof.registration_stamp,
                                         rotate_after=proof.rotate_after,
                                         remaining=min(_ControlRetentionScan.recheck_page_size, len(proof.recheck)),
                                         recheck=proof.recheck)
        else:
            from .stop_convergence import registered_stop_proofs

            if previous is not None and previous.stamp[:2] == stamp[:2]:
                calendar = previous.calendar
                rotate_after = previous.rotate_after
            else:
                calendar = _ReceiptCalendar(stamp)
                calendar.load(key, result)
                rotate_after = ""
            registered, registration_stamp = registered_stop_proofs(paths)
            scan = _ControlRetentionScan(
                stamp, time.monotonic() + _CONTROL_FULL_AUDIT_SECONDS, calendar, entries=os.scandir(directory),
                registered=registered, registration_stamp=registration_stamp, rotate_after=rotate_after,
                blocked=(info.st_mtime > _retention_wall_clock() - _CONTROL_RETENTION_RACY_STAMP_SECONDS
                         or registration_stamp is not None and not cache_entry_trustworthy(registration_stamp[3])),
            )
    try:
        # 目录项已给出文件代次。列名仍受本片时间约束，条数预算只消费需要核实的回执。
        while result["examined"] < max_entries and time.monotonic() < deadline:
            resumed = scan.interrupted is not None
            item = scan.take()
            if item is None:
                if scan.entries is not None:
                    scan.calendar.finish()
                scan.calendar.save(key, result)
                if preserved is None or preserved.resumes_at is not None:
                    _publish_control_retention_proof(key, directory, scan, fence, now,
                                                     preserved.resumes_at if preserved is not None else None)
                return
            name, damaged, entry = item
            if not name.endswith(".json") or not _CONTROL_OPERATION_ID.fullmatch(name[:-5]):
                continue
            if entry is not None:
                inode = entry.inode()
                if scan.registered.get(name) == inode:
                    result["kept_referenced"] += 1
                    continue
                updated = scan.calendar.lookup(_receipt_generation(name, inode), cutoff)
                if updated is not None:
                    scan.oldest = min(scan.oldest, updated)
                    continue
            outcome = _retire_control_receipt(paths, directory, info, name, cutoff=cutoff,
                                              deadline=deadline, result=result, fence=fence, damaged=damaged,
                                              calendar=scan.calendar)
            if outcome is None and not resumed and time.monotonic() >= deadline:
                # 已取出但来不及核实，下一片优先重试一次；持续超时的单项转入轮转，不能饿死后页。
                scan.interrupted = item
                break
            if outcome is None or isinstance(outcome, tuple):
                scan.remember(name, outcome)
            else:
                scan.oldest = min(scan.oldest, outcome)
        result["budget_exhausted"] = True
        scan.calendar.save(key, result)
        with _CONTROL_RETENTION_SCAN_LOCK:
            replaced = _CONTROL_RETENTION_SCANS.pop(key, None)
            _CONTROL_RETENTION_SCANS[key] = scan
            if len(_CONTROL_RETENTION_SCANS) > _CONTROL_RETENTION_MAX_CURSORS:
                _, replaced = _CONTROL_RETENTION_SCANS.popitem(last=False)
        scan = None
        if replaced is not None:
            replaced.close()
    finally:
        if scan is not None:
            scan.close()


def _publish_control_retention_proof(key, directory, scan, fence, now, held_until):
    if scan.blocked:
        return
    info = os.fstat(directory) if fence.native else directory.lstat()
    if _control_retention_stamp(info) != scan.stamp or not cache_entry_trustworthy(info.st_mtime_ns):
        return
    if scan.candidates:
        scan.rotate_after = scan.candidates[-1][1]
        scan.recheck.update((name, damaged) for _, name, damaged in scan.candidates)
    proof = _ControlRetentionProof(scan.stamp, scan.oldest, scan.audit_after, now, held_until, scan.recheck,
                                   scan.calendar, scan.registration_stamp, scan.rotate_after)
    with _CONTROL_RETENTION_SCAN_LOCK:
        _CONTROL_RETENTION_PROOFS[key] = proof
        while len(_CONTROL_RETENTION_PROOFS) > _CONTROL_RETENTION_MAX_CURSORS:
            _CONTROL_RETENTION_PROOFS.popitem(last=False)


# 目录变化、最早到龄或整轮复核到期均撤销证明。仅无复核项的静置目录可以完全跳过。
def _control_retention_proven(paths, *, cutoff, now):
    key = paths.root
    with _CONTROL_RETENTION_SCAN_LOCK:
        proof = _CONTROL_RETENTION_PROOFS.get(key)
    if proof is None:
        return None
    try:
        info = os.lstat(Path(paths.root) / "control_operations")
        current = _control_retention_stamp(info) if stat.S_ISDIR(info.st_mode) else None
    except OSError:
        current = None
    date_valid = (now < proof.held_until if proof.held_until is not None else cutoff <= proof.oldest)
    if (current == proof.stamp and cache_entry_trustworthy(current[3])
            and proof.sampled_at <= now <= proof.sampled_at + 2 * DAY_SECONDS
            and date_valid and time.monotonic() < proof.audit_after):
        if proof.registration_stamp is not None:
            from .stop_convergence import stop_proofs_still_registered

            if not stop_proofs_still_registered(paths, proof.registration_stamp):
                return None
        return proof
    # 失效的是整目录免扫证明，同目录其它代次的到龄依据仍可由下一片领取。
    return None


def control_retention_idle_seconds(paths, *, now, retention_days):
    """只给静置目录算下个硬期限；并发改写、未决停止、损坏或读失败仍沿原节奏。"""
    if retention_days <= 0 or not isinstance(getattr(paths, "root", None), Path):
        return None
    cutoff = now - retention_days * 86400
    proof = _control_retention_proven(paths, cutoff=cutoff, now=now)
    if proof is None or proof.recheck or proof.registration_stamp is not None:
        return None
    horizon = (proof.held_until - now if proof.held_until is not None else proof.oldest - cutoff)
    return max(0.0, min(horizon, proof.audit_after - time.monotonic()))


# LLM: S4-5g：整轮证明成立时直接返回空结果（budget_exhausted=False），车道据此进入空载退避；证明不成立走原整片逻辑，
#   退役条件、生命周期锁与续扫游标全部不变。
# 函数用途: 按原操作事务退役一片超龄终态回执，目录未变且无回执到龄时免扫。
def prune_terminal_control_operations(
    paths: GatewayPaths, *, now: float, retention_days: int, max_entries: int = 128, max_ms: int = 25,
) -> dict:
    """按原操作事务退役超龄终态回执，伴生锁交给既有孤儿清扫。"""
    result = dict(examined=0, removed=0, kept_nonterminal=0, kept_referenced=0, budget_exhausted=False)
    if retention_days <= 0:
        return result
    if max_entries <= 0 or max_ms <= 0:
        result["budget_exhausted"] = True
        return result
    if not os.path.lexists(paths.root / "control_operations"):
        return result  # 还没有人发过控制命令
    # S4-5g：上一轮干净整轮证明仍成立（目录未变、还没有回执到龄）时本片无事可做，不重扫全部回执。
    proof = _control_retention_proven(paths, cutoff=now - retention_days * 86400, now=now)
    if proof is not None and not proof.recheck:
        return result
    deadline = time.monotonic() + max_ms / 1000
    # 缺少 dir_fd/no-follow 目录能力的宿主（如 Windows）走已校验路径链的可移植分支，其余保持原描述符链。
    native = nofollow_fs._supports_dir_fd() and bool(getattr(os, "O_NOFOLLOW", 0) and getattr(os, "O_DIRECTORY", 0))
    try:
        directory = (open_directory_beneath(paths.root, ("control_operations",), require_dir_fd=True) if native
                     else nofollow_fs._portable_directory(paths.root, ("control_operations",), create=False))
    except OSError:
        return result
    try:
        with _control_retention_fence(paths.root, native=native) as fence:
            if fence is None:
                return result
            _scan_control_receipts(paths, directory, now=now, cutoff=now - retention_days * 86400,
                                   max_entries=max_entries, deadline=deadline, result=result, fence=fence, proof=proof)
    except (OSError, ValueError, TypeError, KeyError):
        pass  # 无法核验回执时结束本片，保留原件。
    finally:
        if native:
            os.close(directory)
    return result


def gateway_control_operation_id(scope: GatewayControlScope) -> str:
    """操作号仅绑定原消息与认证范围，停止补证必须核对同一操作号。"""
    message_id = str(scope.metadata.get("message_id") or "").strip()
    if not message_id:
        raise GatewayControlOperationIdentityRequired(
            "control command requires metadata.message_id"
        )
    identity = _control_operation_identity_payload(scope, message_id)
    identity_json = _canonical_json(identity)
    return "gwctl-msg-" + hashlib.sha256(identity_json.encode("utf-8")).hexdigest()[:32]


def gateway_control_operation_identity(
    scope: GatewayControlScope,
    command_text: str,
) -> tuple[str, str]:
    # 输入摘要独立绑定命令与路径，同一操作号不得借用不同输入。
    operation_id = gateway_control_operation_id(scope)
    input_digest = _control_operation_input_digest(
        scope,
        command_text,
        version=_control_input_version(scope),
    )
    return operation_id, input_digest


# 首次持久回执先于业务写入。停止回执持久化时已经冻结本次的目标。
# 已结回执重放沿原结果，不重复执行命令。
# 密码明文仅随内存command交执行；持久化脱敏正文，以原命令SHA256绑定摘要，使不同密码不能重放旧成功。
# 事件中心（B6 观察计数）由调用方放进 scope.event_hub 带进来；它是只读展示依赖，不落盘、不参与身份判定。
# 函数用途: 幂等执行一条控制命令，并把崩溃边界保存为 completed 或 terminal_unknown。
def execute_gateway_control_operation(
    agent: object,
    paths: GatewayPaths,
    command: ConversationControlCommand,
    scope: GatewayControlScope,
    *,
    command_text: str,
) -> GatewayControlOperationReceipt:
    if command.kind != "stop":
        return _submit_control_operation(agent, paths, command, scope, command_text)
    from .stop_convergence import STOP_FIRST_CONVERGENCE_WAIT_SECONDS

    deadline = time.monotonic() + STOP_FIRST_CONVERGENCE_WAIT_SECONDS + _STOP_RESPONSE_MARGIN_SECONDS
    with gateway_stop_lock_scope(deadline):
        return _submit_control_operation(agent, paths, command, scope, command_text)


def _submit_control_operation(agent, paths, command, scope, command_text):
    scope = bind_gateway_control_scope_owner(agent, scope)
    raw_command_text = command_text
    command_text = persisted_control_command_text(command, raw_command_text)
    secret_command_sha256 = (hashlib.sha256(raw_command_text.encode("utf-8")).hexdigest()
                             if raw_command_text != command_text else "")
    digest_text = _secret_bound_digest_text(command_text, secret_command_sha256)
    operation_id, input_digest = gateway_control_operation_identity(scope, digest_text)
    bind_gateway_http_effect_reference(GatewayHTTPEffectReference("control", operation_id))
    operation_input = _ControlOperationInput(command_text, input_digest, secret_command_sha256)
    try:
        return _admit_control_operation(agent, paths, command, scope, operation_id, operation_input)
    except (GatewayInitialWriteConflict, OSError) as error:
        if command.kind == "model" and not isinstance(error, GatewayInitialWriteConflict):
            refused = _unstarted_control_refusal(
                agent, paths, command, scope, operation_id, operation_input, digest_text, error,
            )
            if refused is not None:
                return refused
            raise
        if not isinstance(error, (GatewayInitialWriteConflict, BlockingIOError)):
            raise
        if command.kind != "stop" and not isinstance(error, GatewayInitialWriteConflict):
            raise
        saved = read_gateway_control_operation(paths, operation_id, read_only=True)
        if saved is None:
            if isinstance(error, GatewayLockDeadlineExpired) or not isinstance(error, BlockingIOError):
                raise
            # 本地 IO 预算或非阻塞锁忙时尚无回执：停止未开始，按原 message_id 有界重试，不报 500。
            raise GatewayLockDeadlineExpired() from error
        if not control_input_matches_receipt(saved, scope, digest_text, input_digest):
            raise GatewayControlOperationConflict("gateway control message id was reused with different input") from error
        if saved.command_kind == "stop" and saved.stop_manifest is not None:
            return _restore_stop_submission(paths, saved)
        return saved


def _unstarted_control_refusal(
    agent, paths, command, scope, operation_id, operation_input, digest_text, error,
):
    from .io import _transient_read_failure, gateway_http_effect_reference

    ref = gateway_http_effect_reference()
    if ref is not None and ref.reconciliation_owner:
        return None
    if not _transient_read_failure(error):
        return None
    report = read_json_file_report(
        gateway_control_operation_path(paths, operation_id),
        context="gateway.control_operation.read",
        blocking=False,
    )
    if report.payload and report.load_error is None:
        saved = GatewayControlOperationReceipt.from_dict(report.payload)
        if not control_input_matches_receipt(saved, scope, digest_text, operation_input.input_digest):
            raise GatewayControlOperationConflict(
                "gateway control message id was reused with different input"
            ) from error
        if saved.state == "completed":
            return saved
        if saved.state != "prepared":
            return None
        prepared = saved
    elif report.load_error is not None and not (report.lock_busy or report.transient):
        return None
    else:
        prepared = _prepare_control_receipt(agent, operation_id, operation_input, command, scope)
    cause = error
    if (isinstance(error, GatewayLockDeadlineExpired)
            and gateway_request_remaining_seconds()
            and isinstance(error.__cause__, BlockingIOError)
            and not isinstance(error.__cause__, GatewayLockDeadlineExpired)):
        cause = error.__cause__
    return replace(prepared, submission_refusal=control_resource_refusal(command.kind, cause))


def _admit_control_operation(agent, paths, command, scope, operation_id, operation_input):
    with try_gateway_control_operation_transition(paths, operation_id) as acquired:
        if acquired:
            return _execute_gateway_control_operation_locked(
                agent,
                paths,
                operation_id=operation_id,
                operation_input=operation_input,
                command=command,
                scope=scope,
            )
        observed = read_gateway_control_operation(paths, operation_id)
        if observed is not None:
            digest_text = _secret_bound_digest_text(operation_input.command_text, operation_input.secret_command_sha256)
            if not control_input_matches_receipt(observed, scope, digest_text, operation_input.input_digest):
                raise GatewayControlOperationConflict(
                    "gateway control message id was reused with different input"
                )
            if (observed.state != "prepared"
                    or observed.command_kind not in _CONTROL_PREFLIGHT_KINDS and not _is_thread_setting(command)):
                return _stop_handoff_receipt(paths, observed) or observed
    if command.kind == "stop" and observed is None:
        # 只以原回执文件锁做首次创建 CAS，不在操作锁外执行取消或推进任何已有回执。
        # 先冻结本次目标；即使原锁持有者一直不退出，watcher 也只会补送这一代。
        return _record_waiting_stop(agent, paths, operation_id, operation_input, command, scope)
    # 首次回执或准入预检尚未完成时等待原锁，避免把需要重投的提交交给只读对账。
    with gateway_control_operation_transition(paths, operation_id):
        return _execute_gateway_control_operation_locked(
            agent,
            paths,
            operation_id=operation_id,
            operation_input=operation_input,
            command=command,
            scope=scope,
        )


def _record_waiting_stop(agent, paths, operation_id, operation_input, command, scope):
    from .stop_convergence import (
        STOP_FIRST_CONVERGENCE_WAIT_SECONDS,
        freeze_stop_manifest,
        note_stop_obligation,
    )

    receipt = _prepare_control_receipt(agent, operation_id, operation_input, command, scope)
    effect_scope = _receipt_scope(receipt, scope.event_hub)
    fence = command.operation != "interrupt" and not receipt.target_control_message_id
    deadline = time.monotonic() + _first_stop_wait_seconds(STOP_FIRST_CONVERGENCE_WAIT_SECONDS)
    manifest = freeze_stop_manifest(agent, paths, effect_scope, prepare_fence=fence, queue_deadline=deadline)
    # 空目标及无围栏的中断沿原 executing 恢复协议，不能伪造一个可发布围栏的 prepared。
    prepare = fence and (_has_frozen_stop_targets(manifest) or _has_incomplete_stop_inventory(manifest))
    if fence and not prepare:
        manifest = {**manifest, "frozen_at": time.time()}
    pending = replace(receipt, stop_manifest=manifest, state="prepared" if prepare else "executing")
    _validate_control_operation_receipt(pending)
    with (gateway_initial_write_path.set(gateway_control_operation_path(paths, operation_id)),
          gateway_post_action_commit_scope(action_committed=True)):
        _write_control_receipt(paths, operation_id, pending)
    note_stop_obligation(paths, operation_id, noted_at=_stop_deadline_origin(manifest) or receipt.updated_at)
    return _stop_handoff_receipt(paths, pending) or pending


def _restore_stop_submission(paths, receipt):
    """并发首写或写后锁忙时，以已持久化的原回执恢复调度和对外状态。"""
    from .stop_convergence import restore_stop_obligation

    if not _stop_needs_drive(receipt):
        return receipt
    restore_stop_obligation(paths, receipt.operation_id,
                            noted_at=_stop_deadline_origin(receipt.stop_manifest) or receipt.updated_at)
    return _stop_handoff_receipt(paths, receipt) or receipt


def _stop_handoff_receipt(paths, receipt):
    """有后台车道接续时，仍按已持久化的阶段应答；登记本身不是首送。"""
    from .stop_convergence import stop_handoff_available

    if (receipt.stop_manifest is not None
            and (receipt.state == "prepared" or receipt.state in _STOP_IN_PROGRESS_STATES)
            and stop_handoff_available(paths, receipt)):
        return receipt
    return None


# 操作锁覆盖状态推进；重复请求沿已持久化的原回执恢复。
def _execute_gateway_control_operation_locked(
    agent: object,
    paths: GatewayPaths,
    *,
    operation_id: str,
    operation_input: _ControlOperationInput,
    command: ConversationControlCommand,
    scope: GatewayControlScope,
) -> GatewayControlOperationReceipt:
    receipt, existing = _load_or_prepare_control_operation_locked(
        agent, paths,
        operation_id=operation_id,
        operation_input=operation_input,
        command=command,
        scope=scope,
    )
    if receipt.command_kind == "stop" and (receipt.state in _STOP_CONTINUABLE_STATES or receipt.state == "prepared"):
        try:
            if not existing:
                return _execute_first_stop_locked(agent, paths, receipt, command, scope)
            # 同 ID 重放不与后台争抢首送。已过晚证期限的显式复核仍沿原合同。
            if handoff := _stop_handoff_receipt(paths, receipt):
                return handoff
            return _continue_stop_operation_locked(agent, paths, receipt)
        except BlockingIOError:
            # 子步骤仍可能有自己的期限。只有同一操作锁下已持久化的原清单才能交给 watcher，
            # 不能把尚未发表的草稿当作已受理，也不在这里按当前会话重选目标。
            saved = read_gateway_control_operation(paths, operation_id, read_only=True)
            if saved is None or saved.input_digest != receipt.input_digest or saved.stop_manifest is None:
                raise
            return _restore_stop_submission(paths, saved)
    if _new_session_needs_readback(receipt):
        return _reconcile_new_session_locked(agent, paths, receipt)
    if receipt.state in {"completed", "terminal_unknown"}:
        if receipt.command_kind == "stop":
            from .stop_convergence import acknowledge_stop_pty_proofs

            acknowledge_stop_pty_proofs(receipt)
        return _reconcile_control_operation_locked(agent, paths, receipt)
    if receipt.state == "executing":
        uncertain = _write_interrupted_control_receipt(paths, operation_id, receipt)
        return _reconcile_control_operation_locked(agent, paths, uncertain)
    return _run_control_locked(agent, paths, receipt, command, scope)


def _run_control_locked(agent, paths, receipt, command, scope):
    effect_scope = _receipt_scope(receipt, scope.event_hub)
    with ExitStack() as leases:
        execution_options = {}
        refusal = None
        try:
            if command.kind == "new":
                from .control_service import prepare_gateway_new_session

                new_session_owner, refusal = prepare_gateway_new_session(agent, paths, effect_scope, leases)
                if new_session_owner is not None:
                    execution_options["new_session_owner"] = new_session_owner
            elif command.kind in _CONTROL_PREFLIGHT_KINDS:
                from .control_service import prepare_gateway_control_activity

                activity, refusal = prepare_gateway_control_activity(agent, paths, command, effect_scope)
                if activity is not None:
                    execution_options["control_activity"] = activity
        except (BlockingIOError, PoolCapacityExceededError) as exc:
            return replace(receipt, submission_refusal=control_resource_refusal(command.kind, exc))
        if refusal is not None:
            return replace(receipt, submission_refusal=refusal)
        if command.kind != "new":
            receipt = _with_control_conversation_thread(agent, receipt, effect_scope)
        return _execute_prepared_control_locked(
            agent, paths, receipt, command, scope, effect_scope, execution_options,
        )


def _is_thread_setting(command):
    return command.valid and (
        command.kind == "verbose" and bool(command.value)
        or command.kind == "route" and command.value in {"true", "false"}
        or command.kind == "effort" and command.operation == "set"
        or command.kind == "model" and command.operation == "select"
        or command.kind == "compact" and command.operation == "threshold"
    )


def _execute_prepared_control_locked(agent, paths, receipt, command, scope, effect_scope, execution_options):
    from .io import _transient_read_failure

    operation_id = receipt.operation_id
    executing = receipt
    setting = _is_thread_setting(command)
    marker_error = None

    def begin(thread_id):
        from .durable_commit import flush_group_immediately

        nonlocal executing, marker_error
        if command.kind == "new" and not _new_session_retry_open(receipt):
            raise GatewayNewSessionBindingChanged()
        marker = replace(receipt, state="executing", conversation_thread_id=thread_id, updated_at=time.time())
        try:
            # 设置须在线程锁内通过 CAS 后才可发表执行标记；不持锁等下一批写者。
            with flush_group_immediately.set(True) if setting else nullcontext():
                executing = _write_control_receipt(paths, operation_id, marker)
        except Exception as exc:
            marker_error = exc
            raise

    if command.kind == "new":
        # 首次窗口可能尚未建档。仅在取得实际前任后，才允许补绑定或发表后继。
        prepared = execution_options["new_session_owner"]
        execution_options["new_session_owner"] = prepared._replace(
            before_switch=begin, expected_thread_id=receipt.conversation_thread_id,
        )
    elif not setting:
        begin(receipt.conversation_thread_id)
    if command.kind == "agents":
        from .agents_control_service import bind_agents_effect_scope
        effect_scope = bind_agents_effect_scope(scope, effect_scope, command)
    if command.kind == "memory":
        from .memory_candidate_control import bind_memory_effect_scope
        effect_scope = bind_memory_effect_scope(scope, effect_scope, command)
    try:
        with setting_write_scope(
            begin,
            (BlockingIOError, PoolCapacityExceededError),
            transient_read=_transient_read_failure if command.kind == "model" else None,
        ) if setting else nullcontext():
            result = execute_gateway_conversation_control(agent, paths, command, effect_scope, **execution_options)
        # 设置处理器可能把存储异常转换成业务答复，回执自身的写入失败必须保留原异常。
        if marker_error is not None:
            raise marker_error
    except Exception as exc:  # noqa: BLE001 未证明副作用状态时不重放
        if executing.state == "prepared" and (
            isinstance(exc, (BlockingIOError, PoolCapacityExceededError))
            or (command.kind == "model" and _transient_read_failure(exc))
        ):
            return replace(receipt, submission_refusal=control_resource_refusal(command.kind, exc))
        if marker_error is not None:
            raise
        if command.kind == "new":
            if executing.conversation_thread_id or isinstance(exc, GatewayNewSessionBindingChanged):
                # 请求本身的截止点可能已经过去；只用现有收尾预算读回和记账，不在其中重跑业务。
                with gateway_terminal_cleanup_scope():
                    return _reconcile_new_session_locked(
                        agent, paths, executing, failure=exc, redriven=bool(receipt.conversation_thread_id),
                    )
        if isinstance(exc, GatewayLockDeadlineExpired):
            raise
        error = runtime_error_report(exc, context="gateway.control_operation.execute")
        if isinstance(exc, QueuedStopCleanupPending):
            error.update(error_code=exc.error_code, effect_outcome="committed")
        uncertain = replace(executing, state="terminal_unknown", error=error, updated_at=time.time())
        _write_control_receipt(paths, operation_id, uncertain)
        return _reconcile_control_operation_locked(agent, paths, uncertain)
    if (not result.ok and result.delivery_status == "rejected"
            and (result.details or {}).get("effect_outcome") == "not_started"
            and result.details.get("retryable") is True):
        with gateway_terminal_cleanup_scope():
            _write_control_receipt(paths, operation_id, receipt)
        return replace(receipt, submission_refusal=result)
    if command.kind == "new" and result.error_code == "THREAD_SUCCESSOR_BINDING_UNCONFIRMED":
        with gateway_terminal_cleanup_scope():
            return _reconcile_new_session_locked(agent, paths, executing, failure=GatewayNewSessionBindingChanged())
    completed = _write_completed_control_receipt(paths, operation_id, executing, result)
    command_completed(agent, completed)
    return completed


def _write_control_receipt(
    paths: GatewayPaths, operation_id: str, receipt: GatewayControlOperationReceipt,
) -> GatewayControlOperationReceipt:
    _write_control_operation_json(gateway_control_operation_path(paths, operation_id), receipt.to_dict())
    return receipt


def _write_interrupted_control_receipt(paths, operation_id, receipt):
    return _write_control_receipt(paths, operation_id, replace(
        receipt,
        state="terminal_unknown",
        error={
            "error_code": "CONTROL_OPERATION_INTERRUPTED",
            "message": "the prior control attempt crossed an unknown side-effect boundary",
        },
        updated_at=time.time(),
    ))


def _write_completed_control_receipt(paths, operation_id, receipt, result):
    return _write_control_receipt(paths, operation_id, replace(
        receipt,
        state="completed",
        result=result.to_dict(),
        error={},
        updated_at=time.time(),
    ))


def _write_control_operation_json(path, payload):
    from .durable_commit import control_receipt_durability
    from .io import gateway_durability_write_scope

    with gateway_durability_write_scope(path, control_receipt_durability(payload)):
        write_json_file_atomic(path, payload)
    if payload.get("state") == "executing":
        bind_gateway_http_effect_reference(GatewayHTTPEffectReference(
            "control", payload["operation_id"], "gateway_control_status_reconcile"))


# S1-4：首次 POST 等待收敛时给回执落盘与 HTTP 应答留出的余量（秒）。
_STOP_RESPONSE_MARGIN_SECONDS = 1.0
# S1-4：后台收敛车道推进一页停止义务时，锁等待共用的期限（秒）。
_STOP_LANE_STEP_SECONDS = 10.0


def _stop_receipt_write(paths, receipt):
    from .stop_convergence import acknowledge_stop_pty_proofs

    _write_control_receipt(paths, receipt.operation_id, receipt)
    acknowledge_stop_pty_proofs(receipt)


def _has_frozen_stop_targets(manifest):
    from .stop_convergence import frozen_stop_delivery_targets

    return bool(manifest.get("stop_attempts") or manifest.get("pty_refs") or any(frozen_stop_delivery_targets(manifest).values()))


def _has_incomplete_stop_inventory(manifest):
    # 原范围可能有漏项，即使已知目标为空，也要持久保留首次受理的边界。
    return ((not manifest["complete"] or manifest.get("pending_queue_coverage")) and manifest.get("stop_started_at", 0) > 0
            and "stop_request_generations" in manifest)


@dataclass(frozen=True)
class _StopPtyProofConsumer:
    paths: GatewayPaths
    operation_id: str
    registry_id: str

    def __call__(self, proof):
        # 由 PTY 在退休/预留撤回后锁外调用。原操作锁串行合并本操作其他并发目标的新证明。
        with gateway_control_operation_transition(self.paths, self.operation_id):
            receipt = read_gateway_control_operation(self.paths, self.operation_id)
            manifest = receipt.stop_manifest if receipt is not None and receipt.command_kind == "stop" else None
            if manifest is None:
                return False
            sid = proof.get("session_id")
            ref = next((item for item in manifest.get("pty_refs", ()) if item["session_id"] == sid
                        and item["registry_id"] == self.registry_id), None)
            if not ref or not _stop_pty_proof_matches(ref, proof):
                return False
            if sid not in manifest.get("pty_exited", ()):
                manifest = {**manifest, "pty_acted": sorted({*manifest.get("pty_acted", ()), sid}),
                            "pty_exited": sorted({*manifest.get("pty_exited", ()), sid})}
                _stop_receipt_write(self.paths, replace(receipt, stop_manifest=manifest))
            else:
                from .stop_convergence import acknowledge_stop_pty_proofs

                acknowledge_stop_pty_proofs(receipt)
            return True


def _stop_pty_proof_matches(ref, proof):
    if proof.get("schema") != "pty_cleanup_proof.v1" or proof.get("scope") != ref["scope"]:
        return False
    identity = proof.get("identity")
    if proof.get("outcome") == "not_started":
        return ref["pid"] == 0 and identity is None and proof.get("termination") is None
    termination = proof.get("termination")
    return (proof.get("outcome") == "retired" and isinstance(identity, dict) and identity.get("scope") == ref["scope"]
            and type(identity.get("pid")) is int and identity["pid"] > 0 and identity.get("started_at", 0) > 0
            and (ref["pid"] == 0 or (ref["pid"], ref["started_at"]) == (identity["pid"], identity["started_at"]))
            and isinstance(termination, dict) and termination.get("confirmed") is True
            and termination.get("method") != "already_exited")


def _hold_stop_pty_refs(paths, operation_id, manifest):
    if refs := manifest.get("pty_refs"):
        from ..tooling.pty_sessions import pty_session_registry

        exited = set(manifest.get("pty_exited", ()))
        pending_by_registry = {}
        for ref in refs:
            if ref["session_id"] not in exited:
                pending_by_registry.setdefault(ref["registry_id"], []).append(ref)
        for registry_id, group in pending_by_registry.items():
            pty_session_registry.hold_stop_refs(
                group, operation_id=operation_id,
                consumer=_StopPtyProofConsumer(paths, operation_id, registry_id),
            )


def _begin_frozen_stop(agent, paths, receipt, scope, manifest, *, fence, deadline=None):
    from .stop_convergence import (
        StopRequestLockBusy,
        publish_stop_manifest,
        recover_stop_request_generations,
    )

    if fence:
        _hold_stop_pty_refs(paths, receipt.operation_id, manifest)
        if "stop_request_generations" not in manifest:
            manifest = dict(manifest)
            manifest["stop_request_generations"] = recover_stop_request_generations(
                paths, manifest, manifest.get("stop_started_at", receipt.updated_at))
        # 旧 prepared 清单只有回执记录了首次受理时刻，恢复不能重置停止期限。
        if "stop_started_at" not in manifest:
            manifest = {**manifest, "stop_started_at": receipt.updated_at}
        waiting = manifest.get("pending_first_delivery", False)
        if waiting:
            manifest = dict(manifest)
            manifest.pop("pending_first_delivery")
        try:
            if waiting and time.time() >= _stop_first_delivery_deadline(manifest):
                raise StopRequestLockBusy(receipt.operation_id)
            manifest = publish_stop_manifest(agent, paths, scope, manifest, receipt.operation_id, deadline=deadline)
        except StopRequestLockBusy:
            if time.time() >= _stop_first_delivery_deadline(manifest):
                from .stop_convergence import (
                    STOP_TARGET_KINDS,
                    settle_stop_obligation,
                    unproven_stop_convergence,
                )

                manifest = {**manifest, "complete": False, "acted_partial": True,
                            "acted": {kind: [] for kind in STOP_TARGET_KINDS},
                            "fence_errors": {**manifest.get("fence_errors", {}), "request_publish": "request_lock_busy_at_deadline"}}
                state = "physical_exit_unconfirmed"
                result = {"kind": "stop", "ok": False, "request_id": receipt.expected_turn_id,
                          "delivery_status": "unknown", "message": "原停止请求在限定窗口内未取得锁，未确认全部围栏已发布。"}
                receipt = replace(receipt, state=state, stop_manifest=manifest, updated_at=time.time(),
                                  result=_stop_convergence_result(manifest, result, unproven_stop_convergence(manifest), state))
                _stop_receipt_write(paths, receipt)
                settle_stop_obligation(paths, receipt.operation_id)
                return receipt
            pending = replace(receipt, stop_manifest={**manifest, "pending_first_delivery": True})
            if not waiting:
                _stop_receipt_write(paths, pending)
            return pending
    executing = replace(receipt, state="executing", stop_manifest=manifest, updated_at=time.time())
    with gateway_post_action_commit_scope(action_committed=True):
        _stop_receipt_write(paths, executing)
    return executing


# 先保存可恢复的原代清单。后台从 prepared 开始发布栅栏并首送，不随当前会话切换目标。
def _execute_first_stop_locked(agent, paths, receipt, command, scope):
    from .stop_convergence import (
        STOP_FIRST_CONVERGENCE_WAIT_SECONDS,
        StopRequestLockBusy,
        acted_lists,
        freeze_stop_manifest,
        merge_stop_input_cleanup,
        note_stop_obligation,
        observe_stop_ptys,
        settle_stop_obligation,
        stop_targets_scope,
    )

    effect_scope = _receipt_scope(receipt, scope.event_hub)
    now = time.monotonic()
    wait_until = now + _first_stop_wait_seconds(STOP_FIRST_CONVERGENCE_WAIT_SECONDS)
    fence = command.operation != "interrupt" and not effect_scope.metadata.get("target_control_message_id")
    # 原清单尚未冻结时，权威读取用实际 HTTP 余量，仍受原首次等待上限约束。
    queue_deadline = now + _first_stop_wait_seconds(
        STOP_FIRST_CONVERGENCE_WAIT_SECONDS, reserve_response_margin=False,
    ) if fence else None
    manifest = freeze_stop_manifest(
        agent, paths, effect_scope, prepare_fence=fence, queue_deadline=queue_deadline)
    keep_prepared = fence and (_has_frozen_stop_targets(manifest) or _has_incomplete_stop_inventory(manifest))
    if keep_prepared:
        prepared = replace(receipt, stop_manifest=manifest)
        with (gateway_initial_write_path.set(gateway_control_operation_path(paths, receipt.operation_id)),
              gateway_post_action_commit_scope(action_committed=True)):
            _stop_receipt_write(paths, prepared)
        note_stop_obligation(paths, receipt.operation_id, noted_at=manifest.get("stop_started_at", receipt.updated_at))
        if handoff := _stop_handoff_receipt(paths, prepared):
            return handoff
        if gateway_request_remaining_seconds() == 0.0:
            return prepared
    execution_receipt = _with_control_conversation_thread(agent, receipt, scope)
    with (nullcontext() if keep_prepared else
          gateway_initial_write_path.set(gateway_control_operation_path(paths, receipt.operation_id))):
        executing = _begin_frozen_stop(agent, paths, execution_receipt, effect_scope, manifest, fence=fence,
                                       deadline=wait_until)
    if executing.state != "executing":
        return executing
    if not keep_prepared:
        note_stop_obligation(paths, executing.operation_id)
    manifest = observe_stop_ptys(agent, effect_scope, executing.stop_manifest, operation_id=executing.operation_id)

    def checkpoint_close(targets):
        # 不把中途已经执行的部分当成完整首送；车道仍须用原证据补全 acted。
        _stop_receipt_write(paths, replace(executing, stop_manifest=merge_stop_input_cleanup(manifest, targets)))

    with stop_targets_scope(manifest, stop_id=executing.operation_id, checkpoint_close=checkpoint_close) as targets:
        try:
            result = execute_gateway_conversation_control(
                agent, paths, command, _frozen_stop_execution_scope(effect_scope, manifest),
            )
        except StopRequestLockBusy:
            result = ConversationControlResult("stop", False, "已登记原停止，原代次仍待送达。", delivery_status="unknown")
        except BlockingIOError:
            raise  # 锁期限或本地 IO 预算到期都是暂态：回执与义务已在，交原车道续送。
        except QueuedStopCleanupPending as exc:
            if targets.pending_authority_close:
                raise BlockingIOError("queued stop cleanup pending after authority deferral") from exc
            error = runtime_error_report(exc, context="gateway.control_operation.execute")
            error.update(error_code=exc.error_code, effect_outcome="committed")
            uncertain = replace(executing, state="terminal_unknown", error=error, updated_at=time.time())
            _stop_receipt_write(paths, uncertain)
            settle_stop_obligation(paths, executing.operation_id)
            return uncertain
        except Exception as exc:  # noqa: BLE001 - 部分停止效果由车道按冻结清单重跑收敛
            from .logging import _report_gateway_side_effect_error

            _report_gateway_side_effect_error("execute_gateway_stop", executing.operation_id, exc)
            return executing
    # 有选中的目标没能计入 acted 时清单记 acted_partial：退出证明覆盖不到它们，回执不能收为 completed。
    manifest = merge_stop_input_cleanup({**manifest, "acted": acted_lists(targets)}, targets)
    if "stop_requests" in manifest:
        manifest = _classify_stop_first_delivery(agent, paths, effect_scope, manifest, partial=targets.partial)
    elif targets.partial:
        manifest["acted_partial"] = True
    acted = replace(executing, stop_manifest=manifest)
    return _converge_stop_locked(agent, paths, acted, result.to_dict(),
                                 wait_seconds=max(0.0, wait_until - time.monotonic()),
                                 first=True)


def _first_stop_wait_seconds(limit: float, *, reserve_response_margin: bool = True) -> float:
    remaining = gateway_request_remaining_seconds()
    margin = _STOP_RESPONSE_MARGIN_SECONDS if reserve_response_margin else 0.0
    return limit if remaining is None else max(0.0, min(limit, remaining - margin))


# LLM: 同 ID 重试与后台车道共用：只推进冻结目标。acted 未知（首次执行中途结束）时在冻结过滤器下重跑原停止逻辑，
#   已停目标按耐久证据计入，过期仍须向能核实的原代补送首次取消。已送达的目标只核验退出。
#   physical_exit_unconfirmed 只复核证明，全部成立才升级；旧回执没有清单时只核验已知的精确回合并收为未确认。
# 函数用途: 推进一条进行中的 stop 回执，返回推进后的回执。
def _continue_stop_operation_locked(agent, paths, receipt, *, automatic=False, recorded_exit=False):
    from .stop_convergence import (
        STOP_CONVERGENCE_DEADLINE_SECONDS,
        StopRequestLockBusy,
        acknowledge_stop_pty_proofs,
        acted_lists,
        count_stop_outcome,
        deliver_late_first_claims,
        evaluate_stop_proofs,
        evidence_stop_targets,
        expire_first_delivery,
        merge_acted,
        merge_stop_input_cleanup,
        observe_stop_ptys,
        outstanding_stop_scope,
        redeliver_stop_interrupts,
        refresh_stop_authority_close,
        refresh_stop_input_cleanup,
        refresh_stop_queue_coverage,
        refresh_stop_runner_freeze,
        settle_marked_queued_stops,
        stop_targets_scope,
        unproven_stop_convergence,
    )

    manifest = receipt.stop_manifest
    acknowledge_stop_pty_proofs(receipt)
    if _legacy_stop_cannot_redrive(receipt):
        if receipt.state == "physical_exit_unconfirmed":
            return receipt
        unconfirmed = _legacy_stop_unconfirmed(paths, receipt)
        _stop_receipt_write(paths, unconfirmed)
        count_stop_outcome("legacy_physical_exit_unconfirmed")
        return unconfirmed
    scope = _receipt_scope(receipt)
    if receipt.state == "prepared":
        # GET/保留扫描仅补登记；车道拿到原操作锁后才按磁盘清单恢复，绝不重新选择活跃目标。
        from .stop_convergence import restore_stop_obligation, stop_handoff_available

        if not automatic:
            restore_stop_obligation(paths, receipt.operation_id, noted_at=_stop_deadline_origin(manifest) or receipt.updated_at)
        if len(manifest["thread_ids"]) == 1 and not receipt.conversation_thread_id:
            receipt = replace(receipt, conversation_thread_id=manifest["thread_ids"][0])
        receipt = _begin_frozen_stop(agent, paths, receipt, scope, manifest, fence=True)
        if receipt.state != "executing":
            return receipt
        if automatic and receipt.stop_manifest.get("stop_attempts") and stop_handoff_available(paths, receipt):
            # 只有在线调度器能接续第二段。独立恢复必须在本拍投递，不能把 executing 留给不存在的消费者。
            return receipt
        manifest = advanced = receipt.stop_manifest
    else:
        advanced = manifest
        if manifest.get("pending_database_fence"):
            from .stop_convergence import publish_stop_manifest

            advanced = publish_stop_manifest(agent, paths, scope, manifest, receipt.operation_id)
        if advanced.get("pending_runner_freeze") and (advanced is manifest or not advanced["frozen_at"]):
            advanced = refresh_stop_runner_freeze(agent, scope, advanced)
    if advanced.get("pending_queue_coverage"):
        advanced = refresh_stop_queue_coverage(
            paths, scope, advanced, expired=time.time() >= _stop_first_delivery_deadline(advanced),
        )
        if (automatic and receipt.state == "physical_exit_unconfirmed" and _stop_manifest_exact(advanced)
                and not _has_late_stop_witnesses(advanced)):
            # 无原目标物证的空集不能签晚证，落盘结清原待核义务以免被 GET 重挂。
            advanced = {**advanced, "complete": False, "fence_errors": {
                **advanced.get("fence_errors", {}), "queue_coverage": "original_targets_unproven",
            }}
    if advanced.get("pending_authority_close"):
        before_close = advanced
        advanced = refresh_stop_authority_close(
            agent, scope, advanced, expired=time.time() >= _stop_first_delivery_deadline(advanced),
        )
        if advanced is not before_close:
            # 已关权或已核实的冲突须先交账，不能因后面的核证耗尽预算而二次提交清理。
            if receipt.state == "physical_exit_unconfirmed" and not advanced.get("pending_authority_close"):
                # 晚证到期后不得自动晋升，也不能留下“仍会重试关闭”的旧结论。
                receipt = replace(receipt, result=_stop_convergence_result(
                    advanced, receipt.result, unproven_stop_convergence(advanced), receipt.state,
                ))
            _stop_receipt_write(paths, replace(receipt, stop_manifest=advanced))
    if advanced.get("pending_input_cleanup"):
        advanced = refresh_stop_input_cleanup(
            agent, scope, advanced, expired=time.time() >= _stop_first_delivery_deadline(advanced),
        )
    first_delivery_due = advanced["acted"] is None or _pending_first_delivery_open(advanced)
    if advanced.get("pending_first_delivery") and not first_delivery_due:
        advanced = expire_first_delivery(advanced)
    if first_delivery_due and advanced.get("activated_first_claims"):
        _hold_stop_pty_refs(paths, receipt.operation_id, advanced)
    advanced = observe_stop_ptys(agent, scope, advanced, operation_id=receipt.operation_id if first_delivery_due else None)
    changed = advanced != manifest
    if changed:
        manifest = advanced
        receipt = replace(receipt, stop_manifest=manifest)
        if receipt.state != "physical_exit_unconfirmed":
            _stop_receipt_write(paths, receipt)
    if receipt.state == "physical_exit_unconfirmed" and not first_delivery_due:
        # 此处只复核冻结的原代；届满仍保留原回执。同 ID 的显式重试可再核物证。
        settle_marked_queued_stops(agent, paths, scope, manifest)
        convergence = evaluate_stop_proofs(agent, paths, scope, manifest)
        if not (convergence["converged"] and _stop_manifest_exact(manifest)):
            result = _stop_convergence_result(manifest, receipt.result, convergence, receipt.state)
            if changed or not _same_stop_result(receipt, result):
                receipt = replace(receipt, result=result, updated_at=time.time())
                _stop_receipt_write(paths, receipt)
            return receipt
        return _converge_stop_locked(agent, paths, receipt, receipt.result, wait_seconds=0.0,
                                     first=False, observed=convergence, automatic=automatic, recorded_exit=recorded_exit)
    first = receipt.state == "executing"
    result = dict(receipt.result)
    if first_delivery_due:
        acted = merge_acted(manifest["acted"] or {}, evidence_stop_targets(agent, paths, scope, manifest))

        def persist_claim_witness(witness):
            _stop_receipt_write(paths, replace(receipt, stop_manifest=witness))

        manifest, acted, outcome, partial = deliver_late_first_claims(
            agent, paths, scope, manifest, receipt.operation_id, acted, persist=persist_claim_witness,
        )
        redrive = time.time() < _stop_deadline_origin(manifest) + STOP_CONVERGENCE_DEADLINE_SECONDS
        first_delivery = "stop_requests" in manifest or not redrive
        delivery_manifest = outstanding_stop_scope(agent, paths, scope, manifest, acted) if first_delivery else manifest
        if not first_delivery or any(delivery_manifest["candidates"].values()):
            command = parse_conversation_control(receipt.command_text, reject_unknown_slash=True)
            try:
                # delivery_manifest 仅供本次窄化投递。落盘必须合入完整的、第一次受理的目标和见证。
                with stop_targets_scope(
                    delivery_manifest, stop_id=receipt.operation_id,
                    checkpoint_close=lambda selected: persist_claim_witness(merge_stop_input_cleanup(manifest, selected)),
                ) as targets:
                    outcome = execute_gateway_conversation_control(
                        agent, paths, command, _frozen_stop_execution_scope(scope, manifest),
                    ).to_dict()
            except StopRequestLockBusy:
                pass  # 本拍已提交的目标仍经 acted/evidence 对账，未获准项由原清单补送。
            except BlockingIOError:
                raise
            except Exception as exc:  # 首送失败仍欠原代投递，原车道按既有失败退避重试。
                from .logging import _report_gateway_side_effect_error

                _report_gateway_side_effect_error("redrive_gateway_stop", receipt.operation_id, exc)
                if first_delivery:
                    raise
                return receipt
            acted = merge_acted(acted_lists(targets), acted)
            partial = partial or targets.partial
            manifest = merge_stop_input_cleanup(manifest, targets)
            count_stop_outcome("redriven")
        manifest = {**manifest, "acted": acted}
        manifest = _classify_stop_first_delivery(agent, paths, scope, manifest, partial=partial)
        # 投递调用可赶在原回合归档后读到空闲；用本拍复核纳入的原代证据组装结果。
        result = _redriven_stop_result(receipt, outcome, manifest["acted"], manifest)
        receipt = replace(receipt, stop_manifest=manifest)
    else:
        redeliver_stop_interrupts(paths, manifest, agent=agent, scope=scope)
    return _converge_stop_locked(agent, paths, receipt, result, wait_seconds=0.0, first=first,
                                 automatic=automatic)


def _stop_deadline_origin(manifest) -> float:
    frozen = manifest["frozen_at"]
    started = manifest.get("stop_started_at", frozen)
    return float(min(frozen, started) if frozen and started else frozen or started)


def _classify_stop_first_delivery(agent, paths, scope, manifest, *, partial):
    from .stop_convergence import classify_missing_stop_deliveries, expire_first_delivery

    manifest, deliverable, awaiting_original = classify_missing_stop_deliveries(agent, paths, scope, manifest, manifest["acted"])
    if deliverable or awaiting_original:
        manifest["pending_first_delivery"] = True
        if not _pending_first_delivery_open(manifest):
            return expire_first_delivery(manifest)
    else:
        manifest.pop("pending_first_delivery", None)
        if partial:
            manifest["acted_partial"] = True
    return manifest


def _stop_first_delivery_deadline(manifest) -> float:
    from ..settings.defaults import default_config_int
    from .stop_convergence import STOP_CONVERGENCE_DEADLINE_SECONDS

    window = manifest.get("late_proof_window_seconds")
    if window is None:
        window = default_config_int("gateway_stop_late_proof_window_seconds")
    return _stop_deadline_origin(manifest) + max(STOP_CONVERGENCE_DEADLINE_SECONDS, window)


def _pending_first_delivery_open(manifest) -> bool:
    return bool(manifest.get("pending_first_delivery") and time.time() < _stop_first_delivery_deadline(manifest))


def _has_late_stop_witnesses(manifest) -> bool:
    # 旧的非栅栏 stop 可显式重核，但其仅按 ID 对照的兼容路径不能给新晚窗签字。
    acted = manifest.get("acted") or {}
    generations = manifest.get("stop_request_generations")
    return (generations is not None and "stop_attempts" in manifest and _stop_manifest_exact(manifest)
            and bool(any(acted.values()) or manifest.get("pty_acted"))
            and all(generations.get(request) is not None for request in acted.get("requests", ())))


def _late_stop_proof_deadline(manifest) -> float:
    """只对本次接单时已冻结延期且准确记下投递对象的回执自动补证。"""
    from .stop_convergence import STOP_CONVERGENCE_DEADLINE_SECONDS, stop_runner_freeze_deadline

    if manifest.get("late_proof_window_seconds", 0) <= STOP_CONVERGENCE_DEADLINE_SECONDS:
        return 0.0
    if (_has_late_stop_witnesses(manifest) or manifest.get("pending_queue_coverage")
            or manifest.get("pending_input_cleanup") or manifest.get("pending_authority_close")):
        return _stop_first_delivery_deadline(manifest)
    if manifest.get("pending_runner_freeze"):
        deadline = stop_runner_freeze_deadline(manifest)
        if deadline > _stop_deadline_origin(manifest) + STOP_CONVERGENCE_DEADLINE_SECONDS:
            return deadline
    return 0.0


def _pending_process_proof(receipt):
    """仅有原代物证缺口的准确停止可另行核销，不延长普通回复或首送窗口。"""
    if receipt is None or receipt.state != "physical_exit_unconfirmed":
        return ()
    manifest = receipt.stop_manifest or {}
    if not manifest or not _has_late_stop_witnesses(manifest) or not _late_stop_proof_deadline(manifest):
        return ()
    from .stop_convergence import pending_identity_targets

    convergence = (receipt.result.get("details") or {}).get("convergence") or {}
    if convergence.get("identity_observation_closed"):
        return ()
    return pending_identity_targets(manifest, convergence)


def _stop_needs_drive(receipt) -> bool:
    if receipt.state == "physical_exit_unconfirmed" and _legacy_stop_cannot_redrive(receipt):
        return False
    if receipt.state == "prepared":
        return receipt.stop_manifest is not None
    if receipt.state == "physical_exit_unconfirmed":
        from .stop_convergence import stop_runner_freeze_expired

        manifest = receipt.stop_manifest or {}
        return bool(time.time() < _late_stop_proof_deadline(manifest) or
                    _pending_first_delivery_open(manifest) or manifest.get("pending_database_fence") or
                    manifest.get("pending_authority_close") or
                    (manifest.get("pending_queue_coverage") or manifest.get("pending_input_cleanup"))
                    and time.time() < _stop_first_delivery_deadline(manifest) or
                    manifest.get("pending_runner_freeze") and not stop_runner_freeze_expired(manifest))
    return receipt.state in _STOP_IN_PROGRESS_STATES


def _stop_manifest_exact(manifest) -> bool:
    return (manifest["complete"] and not manifest.get("pending_runner_freeze") and not manifest.get("acted_partial")
            and not manifest.get("pending_first_delivery") and not manifest.get("pending_queue_coverage")
            and not manifest.get("pending_input_cleanup") and not manifest.get("pending_authority_close"))


# LLM: 本拍没有可用的执行结果（目标已由耐久证据计入、无需重投）时合成结论。request_id 只标目标回合：普通 /stop
#   没有 expected_turn_id，仍须标冻结清单里已停下的那个在跑请求，与首个执行结果同一口径，渠道才能绑定被停的回合。
# 函数用途: 构造同 ID 重驱后的 stop 结果。
def _redriven_stop_result(receipt, outcome, acted, manifest):
    from .stop_convergence import STOP_TARGET_KINDS, acted_live_stop_request

    total = sum(len(acted[kind]) for kind in STOP_TARGET_KINDS)
    if outcome is not None and (outcome.get("ok") or not total):
        return outcome
    target = receipt.expected_turn_id or acted_live_stop_request(manifest, acted)
    return {"kind": "stop", "ok": bool(total), "request_id": target,
            "message": f"已停止首次受理时冻结的 {total} 个目标。" if total else "首次受理时冻结的目标已不在运行。",
            "delivery_status": "accepted" if total else "", "details": {"redriven": outcome is not None}}


# LLM: 首次 POST 在 HTTP 期限内按固定间隔复查四项证明；车道与重试只查一次。收敛、期限到或清单不完整决定状态，
#   回执没有实质变化时不重写；离开 executing 的那一次写入才发命令完成事件，非进行中状态即结清停止义务。
#   这段等待只为省调用方一次 GET：本 HTTP 车道有其它请求排队时立即让出 worker，回执按进行中交后台车道收敛。
# 函数用途: 按退出证明把 stop 回执收为 completed、stop_convergence_pending 或 physical_exit_unconfirmed。
def _converge_stop_locked(agent, paths, receipt, result, *, wait_seconds, first, observed=None,
                          automatic=False, recorded_exit=False):
    from .stop_convergence import (
        STOP_CONVERGENCE_DEADLINE_SECONDS,
        STOP_CONVERGENCE_POLL_SECONDS,
        count_stop_outcome,
        evaluate_stop_proofs,
        observe_stop_ptys,
        settle_stop_obligation,
    )

    manifest = receipt.stop_manifest
    scope = _receipt_scope(receipt)
    # 原车道必须拿到本控制锁才能补采；在首个 POST 内反复核读同一待补快照没有进展。
    if (manifest.get("pending_runner_freeze") or manifest.get("pending_queue_coverage")
            or manifest.get("pending_input_cleanup") or manifest.get("pending_authority_close")):
        wait_seconds = 0.0
    until = time.monotonic() + max(0.0, wait_seconds)
    convergence = observed if observed is not None else _settle_and_evaluate_stop(agent, paths, scope, manifest)
    yielded = False
    while not convergence["converged"] and time.monotonic() + STOP_CONVERGENCE_POLL_SECONDS <= until:
        if http_lanes.http_lane_queued_requests():
            yielded = True
            break
        time.sleep(STOP_CONVERGENCE_POLL_SECONDS)
        convergence = evaluate_stop_proofs(agent, paths, scope, manifest)
    if yielded:
        count_stop_outcome("first_wait_yielded")
    state = _stop_convergence_state(manifest, convergence)
    if state == "completed" and (unconfirmed := _unconfirmed_stop_redo(result)):
        convergence = _with_unconfirmed_redo(convergence, unconfirmed)
        state = _stop_convergence_state(manifest, convergence)
    manifest = observe_stop_ptys(agent, scope, manifest)
    now = time.time()
    promoted = (receipt.state == "physical_exit_unconfirmed" and state == "completed"
                and now >= _stop_deadline_origin(manifest) + STOP_CONVERGENCE_DEADLINE_SECONDS)
    if promoted and automatic and not recorded_exit and now >= _late_stop_proof_deadline(manifest):
        return receipt
    promoted = promoted and _has_late_stop_witnesses(manifest)
    result = _stop_convergence_result(manifest, result, convergence, state)
    if promoted:
        result["details"]["convergence"]["late_proof_at"] = now
    updated = replace(receipt, state=state, stop_manifest=manifest, result=result, error={}, updated_at=now)
    if (not first and state == receipt.state and manifest == receipt.stop_manifest
            and _same_stop_result(receipt, result)):
        return receipt
    _stop_receipt_write(paths, updated)
    if promoted:
        count_stop_outcome("late_promotions")
    if not automatic and not _stop_needs_drive(updated):
        settle_stop_obligation(paths, receipt.operation_id)
    count_stop_outcome(f"{'first' if first else 'continued'}_{state}")
    if first:
        command_completed(agent, updated)
    return updated


# LLM: 收敛期限内的异常照常上抛，由首次 POST、同 ID 重试或车道按原路径再推进；期限过后核证本身失败时按全部未证明
#   处理，回执仍能收为 physical_exit_unconfirmed 并结清义务，确定性错误不会让回执永远停在进行中。锁忙始终上抛。
# 函数用途: 结清已标记的排队 stop 并核对四项证明；期限过后核证失败时返回全部未证明的结果。
def _settle_and_evaluate_stop(agent, paths, scope, manifest) -> dict:
    from .stop_convergence import (
        STOP_CONVERGENCE_DEADLINE_SECONDS,
        count_stop_outcome,
        evaluate_stop_proofs,
        settle_marked_queued_stops,
        unproven_stop_convergence,
    )

    try:
        settle_marked_queued_stops(agent, paths, scope, manifest)
        return evaluate_stop_proofs(agent, paths, scope, manifest)
    except BlockingIOError:
        raise
    except Exception:
        if time.time() < _stop_deadline_origin(manifest) + STOP_CONVERGENCE_DEADLINE_SECONDS:
            raise
        count_stop_outcome("proofs_unavailable")
        return unproven_stop_convergence(manifest)


# LLM: 延后重做的清理只有本进程清理登记表确认才算数；登记未知（重启或被淘汰）与未确认同样处理，回执不能据此收为 completed。
# 函数用途: 列出回执结果里登记的、尚未由本进程确认的延后重做清理键。
def _unconfirmed_stop_redo(result) -> list[str]:
    from .stop_convergence import STOP_REDO_PENDING_DETAIL, cleanup_confirmed

    keys = (result.get("details") or {}).get(STOP_REDO_PENDING_DETAIL)
    if not keys:
        return []
    keys = [keys] if isinstance(keys, str) else keys
    if not isinstance(keys, list):
        return [str(keys)]
    return [str(key) for key in keys if not (isinstance(key, str) and key and cleanup_confirmed(key))]


# 函数用途: 把尚未确认的延后重做清理并入四证结果，使其按物理退出与容量释放未证明处理。
def _with_unconfirmed_redo(convergence, keys) -> dict:
    from .stop_convergence import _STOP_PENDING_DETAIL_RECORDS

    gaps = [{"kind": "cleanup", "id": key, "missing": ["physical_exit", "capacity_released"],
             "reasons": ["resource_cleanup_unconfirmed"]} for key in keys]
    return {**convergence, "converged": False,
            "proofs": {**convergence["proofs"], "physical_exit": False, "capacity_released": False},
            "pending_count": convergence["pending_count"] + len(gaps),
            "pending": [*convergence["pending"], *gaps][:_STOP_PENDING_DETAIL_RECORDS]}


def _stop_convergence_state(manifest, convergence) -> str:
    from .stop_convergence import STOP_CONVERGENCE_DEADLINE_SECONDS, STOP_PROOF_NAMES

    if convergence["converged"]:
        proven = all(convergence["proofs"].get(proof) is True for proof in STOP_PROOF_NAMES)
        return "completed" if proven and _stop_manifest_exact(manifest) else "physical_exit_unconfirmed"
    if time.time() >= _stop_deadline_origin(manifest) + STOP_CONVERGENCE_DEADLINE_SECONDS:
        return "physical_exit_unconfirmed"
    return "stop_convergence_pending"


def _stop_delivery_status(result, manifest, proofs) -> str:
    from .stop_convergence import STOP_REDO_PENDING_DETAIL

    if result.get("delivery_status") == "rejected":
        return "rejected"
    # 空集的 all() 以及根已收取消、子代仍待补送，都不是冻结范围已送达的证据。
    has_targets = any((manifest.get("acted") or {}).values()) or manifest.get("pty_acted") or manifest.get("pty_exited")
    if (not manifest["complete"] or not has_targets or manifest.get("acted_partial") or manifest.get("pending_first_delivery")
            or manifest.get("pending_queue_coverage") or manifest.get("pending_input_cleanup")
            or manifest.get("pending_authority_close")
            or (result.get("details") or {}).get(STOP_REDO_PENDING_DETAIL)):
        return "unknown"
    return "accepted" if isinstance(proofs, dict) and proofs.get("cancel_delivered") is True else "unknown"


def _project_stop_delivery(result, manifest, state):
    """新发表、同 ID 重放和旧件冷读共用冻结回执里的投递证据，不在查询时发起停止。"""
    from .stop_convergence import STOP_PROOF_NAMES, whole_stop_proofs

    details = result.get("details") or {}
    convergence = details.get("convergence")
    proofs = convergence.get("proofs") if isinstance(convergence, dict) else None
    status = _stop_delivery_status(result, manifest, proofs)
    result["delivery_status"] = status
    if not manifest["complete"] or manifest.get("pending_queue_coverage"):
        details = dict(details)
        if isinstance(convergence, dict):
            details["convergence"] = {**convergence, "manifest_complete": False, "proofs": whole_stop_proofs(manifest, proofs)}
        # 老回执可能带已知目标执行时的成功文案。单独保留具体拒绝与业务错误，查询不改原件。
        original_error = details.get("stop_error_code") or result.get("error_code")
        reason = details.get("stop_message") if (status == "rejected" or
                 original_error not in (None, "", "STOP_PHYSICAL_EXIT_UNCONFIRMED") or result.get("ok") is False) else None
        if not reason:
            details.pop("stop_message", None)
        result["details"] = details
        lead = f"已知目标的原处置说明：{reason}\n" if reason else ""
        refusal = "原停止请求已被拒绝。" if status == "rejected" else ""
        scope_status = "首次受理时的请求范围仍待核实" if manifest.get("pending_queue_coverage") else "首次受理时目标清单不完整"
        result["message"] = f"{lead}{refusal}{scope_status}，无法确认全部目标是否收到停止并退出。系统不会扩大停止范围。"
        return
    if (state == "physical_exit_unconfirmed" and manifest.get("acted_partial")
            and isinstance(proofs, dict) and all(proofs.get(key) is True for key in STOP_PROOF_NAMES)):
        # 旧回执只留下部分投递标记，不能用已知目标的四证补造遗漏的执行身份。
        result["details"] = {**details, "convergence": {
            **convergence, "manifest_complete": False, "manifest_missing": ["acted_target_coverage"],
        }}
        result["message"] = "原停止回执未记全实际处理的目标。已记录的目标均已退出，但无法确认是否覆盖全部选中目标。"
        return
    if state != "stop_convergence_pending":
        return
    if status == "accepted":
        message = "停止已送达本次冻结的目标，正在核实退出情况。"
    elif status == "rejected":
        message = "原停止请求已被拒绝。"
    else:
        message = "已登记停止请求，尚未确认全部原目标收到停止。"
    reason = details.get("stop_message") if result.get("error_code") or status == "rejected" else None
    result["message"] = (f"{reason}\n" if reason else "") + message + "系统按原 operation_id 自动核验。"


def _same_stop_result(receipt, result):
    if result == receipt.result:
        return True
    if receipt.stop_manifest["complete"] or receipt.state not in {"stop_convergence_pending", "physical_exit_unconfirmed"}:
        return False
    # 原件可能还保存旧版的全域四证。仅展示变更不能推进操作时间或延长留存。
    previous = dict(receipt.result)
    _project_stop_delivery(previous, receipt.stop_manifest, receipt.state)
    return result == previous


# 冻结目标全部退出后，首轮的等待字段不再描述当前事实；独立资源错误只有本进程的清理确认可以解除。
def _stop_convergence_result(manifest, result, convergence, state) -> dict:
    from .stop_convergence import (
        STOP_CONVERGENCE_DEADLINE_SECONDS,
        STOP_REDO_PENDING_DETAIL,
        cleanup_confirmed,
    )

    details = dict(result.get("details") or {})
    base = details.pop("stop_message", None)
    base = str(result.get("message") or "") if base is None else str(base)
    details["convergence"] = {
        "state": state, "proofs": convergence["proofs"], "pending_count": convergence["pending_count"],
        "pending": convergence["pending"], "manifest_complete": _stop_manifest_exact(manifest),
        "deadline_at": _stop_deadline_origin(manifest) + STOP_CONVERGENCE_DEADLINE_SECONDS,
    }
    projected = dict(result, details=details, message=base)
    if projected.get("error_code") == "STOP_PHYSICAL_EXIT_UNCONFIRMED":
        projected.pop("error_code")
        original_error = details.pop("stop_error_code", "")
        if original_error:
            projected["error_code"] = original_error
    if state == "completed":
        redone = details.pop(STOP_REDO_PENDING_DETAIL, None)
        redo_keys = [redone] if isinstance(redone, str) else redone
        redo_proven = isinstance(redo_keys, list) and bool(redo_keys) and all(
            isinstance(key, str) and key and cleanup_confirmed(key) for key in redo_keys
        )
        if redo_proven:
            projected.pop("error_code", None)
            projected.update(ok=True, delivery_status="accepted",
                             message="停止已完成：延后重做的停止步骤已补齐，本次停止的目标均已确认退出。")
        elif (not redone and not projected.get("error_code") and details.get("pending_identity_checks")
              and any((manifest.get("acted") or {}).values())):
            projected.update(ok=True, delivery_status="accepted", message="本次停止的目标均已确认退出。")
        if projected.get("ok") and not projected.get("error_code") and (not redone or redo_proven):
            if projected.get("delivery_status") == "unknown":
                projected["delivery_status"] = _stop_delivery_status(projected, manifest, convergence["proofs"])
            if "partial" in details:
                details["partial"] = False
            if "pending_identity_checks" in details:
                details["pending_identity_checks"] = 0
        return projected
    details["stop_message"] = base
    details["partial"] = True
    lead = f"{base}\n" if base else ""
    if state == "stop_convergence_pending":
        _project_stop_delivery(projected, manifest, state)
        return projected
    count = convergence["pending_count"]
    reason = f"期限内仍有 {count} 项退出无法确认" if count else "首次受理时的目标清单不完整，未知部分无法确认"
    if manifest.get("pending_authority_close"):
        next_step = "后台仍会按原执行身份重试关闭，不会改停其他回合。"
    elif _pending_first_delivery_open(manifest) or manifest["acted"] is None:
        next_step = "后台会在补送期限内自动核对原执行身份。"
    elif time.time() < _late_stop_proof_deadline(manifest):
        next_step = "后台会在原操作的补证期限内自动核验已停止目标。"
    else:
        next_step = "核验期限已到，系统不会再次发起停止。"
    projected["message"] = f"{lead}{reason}。{next_step}"
    if projected.get("error_code"):
        details["stop_error_code"] = projected["error_code"]
    projected["error_code"] = "STOP_PHYSICAL_EXIT_UNCONFIRMED"
    _project_stop_delivery(projected, manifest, state)
    return projected


# LLM: GET 只读：收敛期限未到原样返回；期限已过仍进行中（驱动缺失或一直失败）时按一次只读核证投影结论，不写回，
#   客户端的轮询在期限后必然结束。acted 未知（首次执行中途结束）时不核证，如实投影为未确认；核证失败按全部未证明。
#   executing 回执还没有结果，投影以与旧回执未确认相同的完整 stop 结果为底，不缺 kind/ok/request_id/投递状态。
# 函数用途: 为期限已过仍进行中的 stop 回执构造只读结论投影。
def _past_deadline_stop_projection(agent, paths, receipt):
    from .stop_convergence import (
        STOP_CONVERGENCE_DEADLINE_SECONDS,
        evaluate_stop_proofs,
        unproven_stop_convergence,
    )

    manifest = receipt.stop_manifest
    if receipt.state == "prepared" and "stop_started_at" not in manifest:
        manifest = {**manifest, "stop_started_at": receipt.updated_at}
    if time.time() < _stop_deadline_origin(manifest) + STOP_CONVERGENCE_DEADLINE_SECONDS:
        return receipt
    if manifest["acted"] is None:
        manifest = {**manifest, "acted_partial": True}
        convergence = unproven_stop_convergence(manifest)
    else:
        try:
            convergence = evaluate_stop_proofs(agent, paths, _receipt_scope(receipt), manifest)
        except Exception:  # noqa: BLE001 - 只读投影的核证失败按全部未证明
            convergence = unproven_stop_convergence(manifest)
    state = _stop_convergence_state(manifest, convergence)
    base = receipt.result or {"kind": "stop", "ok": False, "request_id": receipt.expected_turn_id,
                              "delivery_status": "unknown"}
    if state == "completed" and (unconfirmed := _unconfirmed_stop_redo(base)):
        convergence = _with_unconfirmed_redo(convergence, unconfirmed)
        state = _stop_convergence_state(manifest, convergence)
    return replace(receipt, state=state, stop_manifest=manifest, error={},
                   result=_stop_convergence_result(manifest, base, convergence, state))


def _legacy_stop_cannot_redrive(receipt):
    manifest = receipt.stop_manifest
    if manifest is None:
        return True
    if "stop_request_generations" in manifest or not any(manifest["candidates"].values()):
        return False
    command = parse_conversation_control(receipt.command_text, reject_unknown_slash=True)
    # 旧 /interrupt 的候选 ID 本身不能证明当前执行尝试仍是受理时的原代。
    return command is not None and command.operation == "interrupt"


# 旧回执缺少原始证据时，只核验它记下的精确回合。GET 只投影，不写回。
# 函数用途: 为缺少原目标代次证明的旧 stop 回执构造 physical_exit_unconfirmed 回执。
def _legacy_stop_unconfirmed(paths, receipt):
    from .stop_convergence import request_missing_proofs

    known = ([{"kind": "request", "id": receipt.expected_turn_id,
               "missing": request_missing_proofs(paths, receipt.expected_turn_id)}]
             if receipt.expected_turn_id else [])
    result = {
        "kind": "stop", "ok": False, "request_id": receipt.expected_turn_id, "delivery_status": "unknown",
        "message": "上一次停止尝试中途结束。旧回执缺少原目标及其代次的完整证据，无法确认全部目标已退出。"
                   "系统不会对后续回合重复停止。",
        "error_code": "STOP_PHYSICAL_EXIT_UNCONFIRMED",
        "details": {"convergence": {"state": "physical_exit_unconfirmed", "manifest_complete": False,
                                    "known_targets": known}},
    }
    return replace(receipt, state="physical_exit_unconfirmed", result=result, error={}, updated_at=time.time())


# LLM: 后台收敛车道：只取已到期的有界一页停止义务；回执锁正忙或未收敛就按退避推迟，回执已不再进行中（或不归本账
#   负责：没有清单、非 stop）就结清义务。锁等待共用一个步内期限，车道线程不会无界阻塞。
#   推进抛错（含读不出的回执：EMFILE 等瞬时错误同样表现为读失败，不能一次就判坏）按连续失败计数，每段连续失败只报
#   首次；收敛期限过后连续失败到上限即放弃该义务并报一次。回执仍进行中时 GET 与回执保留扫描会补登记，本进程放弃过的
#   义务除外（不会"放弃→补登记"无界循环）。
#   只等证明、本次复查没有改动回执的义务按兜底节拍退避（不晚于下一个期限），空载时每拍核证的条数随变化而不随未结义务数增长。
# 函数用途: 推进一页到期的停止义务，返回距下一条到期义务的秒数（账空时 None）。
def drain_stop_obligations(agent, paths, *, page=None) -> float | None:
    from ..owner_scoped_pool import discovery_record_scope
    from .io import gateway_request_deadline_scope, gateway_request_remaining_seconds
    from .logging import _report_gateway_side_effect_error
    from .stop_convergence import (
        abandon_stop_obligation,
        checkpoint_quiet_obligations,
        count_stop_outcome,
        defer_stop_obligation,
        due_stop_obligations,
        next_stop_obligation_seconds,
        settle_stop_obligation,
    )

    # 整拍共用收尾期限。已提交副作用仍有耐久回执，未处理的项保留原到期顺序。
    # 车道复核原 owner 只是维护，不是新入站：解析 owner 时不推进后台规划器看的 owner 活动时刻，不打断其空闲退避。
    select_page = page is None
    with gateway_request_deadline_scope(_STOP_LANE_STEP_SECONDS, cleanup=True), discovery_record_scope():
        if select_page:
            page, wait = due_stop_obligations(paths)
            if not page:
                return wait
        for operation_id in page:
            if not gateway_request_remaining_seconds():
                break
            error = None
            try:
                settled = _advance_stop_obligation(agent, paths, operation_id)
            except BlockingIOError:
                settled = False
            except Exception as exc:  # noqa: BLE001 - 单条失败只推迟，不影响其他义务
                error, settled = exc, False
            if settled is True:
                settle_stop_obligation(paths, operation_id)
                continue
            quiet_until = None if isinstance(settled, bool) else settled
            failures, abandon = defer_stop_obligation(paths, operation_id, failed=error is not None,
                                                      quiet_until=quiet_until)
            if error is not None:
                count_stop_outcome("drain_stop_obligation_error")
            if failures == 1:
                _report_gateway_side_effect_error("drain_stop_obligation", operation_id, error)
            if abandon:
                abandon_stop_obligation(paths, operation_id)
                count_stop_outcome("obligation_abandoned")
                _report_gateway_side_effect_error("abandon_stop_obligation", operation_id, error)
        checkpoint_quiet_obligations(paths)
    # 外层已取页的调度器由完成事件唤醒，不必为每条首送重扫全部到期时刻。
    return next_stop_obligation_seconds(paths) if select_page else None


# 函数用途: 推进一条停止义务：True 表示已结清；False 表示按原节拍重试；浮点数表示只等证明且回执未变，值为下一个期限时刻。
def _advance_stop_obligation(agent, paths, operation_id) -> bool | float:
    def due(receipt):
        if receipt is None or receipt.command_kind != "stop" or receipt.stop_manifest is None:
            return False
        # 已登记的义务到期后还要结清一次耐久的首送标志。GET 和保留扫描不会重新登记它。
        return (_stop_needs_drive(receipt) or _pending_process_proof(receipt) or receipt.state == "physical_exit_unconfirmed"
                and (receipt.stop_manifest.get("pending_first_delivery") or receipt.stop_manifest.get("pending_queue_coverage")
                     or receipt.stop_manifest.get("pending_input_cleanup")))

    try:
        observed = read_gateway_control_operation(paths, operation_id)
    except ValueError:
        return True
    if not due(observed):
        return True

    from .stop_convergence import checkpoint_frozen_runner_exits, checkpoint_stopped_identities

    scope = _receipt_scope(observed)
    checkpoint_frozen_runner_exits(agent, scope, observed.stop_manifest)
    targets = _pending_process_proof(observed)
    physical = checkpoint_stopped_identities(agent, paths, scope, observed, targets) if targets else None
    with try_gateway_control_operation_transition(paths, operation_id) as acquired:
        if not acquired:
            return False
        receipt = read_gateway_control_operation(paths, operation_id)
        if not due(receipt):
            return True
        from .stop_convergence import mark_stop_obligation_state

        mark_stop_obligation_state(paths, operation_id, _late_stop_proof_deadline(receipt.stop_manifest)
                                   if receipt.state == "physical_exit_unconfirmed" else 0.0, manifest=receipt.stop_manifest)
        if physical is not None and receipt != observed:
            return False
        expired = not _stop_needs_drive(receipt)
        if expired and physical == "original":
            # 普通执行者自行退场仍受原晚窗约束。标记已看过全部原代，防止保留扫描反复补挂。
            details = receipt.result["details"]
            proof = {**details["convergence"], "identity_observation_closed": True}
            result = {**receipt.result, "details": {**details, "convergence": proof}}
            _stop_receipt_write(paths, replace(receipt, result=result))
            return True
        if expired and physical == "unknown":
            return math.inf  # 仅等原进程的物证，沿用 quiet 车道封顶退避。
        # 只有核实过原代退出的回执才携带迟证；普通复查沿用原车道的调用合同。
        if physical == "observed":
            updated = _continue_stop_operation_locked(agent, paths, receipt, automatic=True, recorded_exit=True)
        else:
            updated = _continue_stop_operation_locked(agent, paths, receipt, automatic=True)
        if receipt.state == "prepared" and updated.state == "executing" and updated.stop_manifest["acted"] is None:
            # 首送的第二段立即就绪，排在已登记的同批停止之后。
            return time.time()
        if updated.state == "physical_exit_unconfirmed":
            mark_stop_obligation_state(paths, operation_id, _late_stop_proof_deadline(updated.stop_manifest),
                                       manifest=updated.stop_manifest)
        if updated.state == "physical_exit_unconfirmed" and updated.stop_manifest.get("pending_database_fence"):
            # 超过收敛期限的持续写锁也沿原车道的有界失败退避，保留回执供准确重试。
            code = updated.stop_manifest["fence_errors"]["database_publish"]
            raise TimeoutError(f"database fence remains pending: {code}")
        if not _stop_needs_drive(updated):
            return math.inf if _pending_process_proof(updated) else True
        if updated == receipt and _stop_awaits_proofs_only(updated.stop_manifest):
            return _stop_quiet_until(updated.stop_manifest)
        return False


# LLM: 首送已结、没有任何待补的栅栏/冻结/队列/清理/关权项时，回执只等目标退出的耐久事实；这些事实变化会经终态写入或
#   本进程清理结果唤醒车道，其余靠兜底复查。待补项涉及锁忙等不落盘的暂态，仍按原节拍重试。
# 函数用途: 判断停止清单是否只剩等待退出证明。
def _stop_awaits_proofs_only(manifest) -> bool:
    return manifest["acted"] is not None and not any(manifest.get(flag) for flag in (
        "pending_first_delivery", "pending_database_fence", "pending_runner_freeze", "pending_queue_coverage",
        "pending_input_cleanup", "pending_authority_close"))


# 函数用途: 返回停止回执下一个会改变结论的期限时刻（收敛期限、首送/晚证窗口），都已过去时返回 inf。
def _stop_quiet_until(manifest) -> float:
    from .stop_convergence import STOP_CONVERGENCE_DEADLINE_SECONDS

    now = time.time()
    moments = (_stop_deadline_origin(manifest) + STOP_CONVERGENCE_DEADLINE_SECONDS,
               _stop_first_delivery_deadline(manifest), _late_stop_proof_deadline(manifest))
    return min((moment for moment in moments if moment > now), default=math.inf)


# LLM: v2（tref2）：命令事件要用权威会话线程（与工具事件同源）。新执行的回执在写盘前按冻结的渠道
#   身份只读解析一次；解析不到（新绑定/多 owner 未挂载）留空，绝不影响控制命令本身。
#   已存在的回执（重放/对账路径）不经过这里，不回填旧行。
# 函数用途: 给新执行的回执补上本回合会话线程 id；已有值或解析失败时原样返回。
def _with_control_conversation_thread(
    agent: object, receipt: GatewayControlOperationReceipt, scope: GatewayControlScope
) -> GatewayControlOperationReceipt:
    if receipt.conversation_thread_id:
        return receipt
    thread_id = _control_operation_thread_id(agent, scope)
    return replace(receipt, conversation_thread_id=thread_id) if thread_id else receipt


# LLM: 只读解析：按回执冻结的 (channel, conversation_id, user_id) 查渠道绑定；多 owner 时先物化
#   scope 指向的 owner agent（与控制命令执行同一解析）。B5B：显式 owner 物化失败时留空，不退回传入的 base agent
#   （base 的旧渠道绑定会给出别人的线程 id）；任何异常都按解析不到处理。
# LLM: S5-7：冷 owner 先只读打开原 canonical 会话库取线程身份，不为回执构造 Agent；base/已驻留/受管仍走原物化。
# 函数用途: 解析一条控制命令对应的会话线程 id，失败返回空串。
def _control_operation_thread_id(agent: object, scope: GatewayControlScope) -> str:
    try:
        store = None
        if getattr(scope, "resolved_owner", None) is not None:
            from .owner_conversation_store import cold_owner_read_store

            # S5-7：回执只需线程身份；冷 owner 只读原会话库，不为此构造 Agent（命令本身需要时仍由其原解析构造）。
            store = cold_owner_read_store(agent, scope)
        if store is None:
            store = getattr(_control_operation_agent(agent, scope), "conversation_store", None)
        thread = store.threads.resolve(
            channel=str(scope.channel or "").strip(),
            channel_conversation_id=str(scope.conversation_id or "").strip(),
            channel_user_id=str(scope.user_id or "").strip(),
        )
        return str(getattr(thread, "thread_id", "") or "")
    except Exception:  # noqa: BLE001 事件身份解析失败不能阻断控制命令
        return ""


# 函数用途: 取 scope 指向 owner 的 agent；没有 owner 信息时用 base agent，显式 owner 物化失败时返回 None（B5B：不退回 base）。
def _control_operation_agent(agent: object, scope: GatewayControlScope):
    owner = getattr(scope, "resolved_owner", None)
    if owner is None:
        return agent
    try:
        from .request_worker import _resolve_request_agent_for_owner

        return _resolve_request_agent_for_owner(agent, owner)
    except Exception:  # noqa: BLE001 显式 owner 被拒或不可用：线程 id 留空，不借 base 的绑定
        return None


# 查询只在原前任仍绑定时接续已受理的切换，不重新执行停止、压缩或持续任务。
def reconcile_gateway_control_operation(
    agent: object,
    paths: GatewayPaths,
    operation_id: str,
) -> GatewayControlOperationReceipt | None:
    observed = read_gateway_control_operation(paths, operation_id)
    if observed is None:
        return None
    with try_gateway_control_operation_transition(paths, operation_id) as acquired:
        receipt = _reconcile_local_control_operation_locked(agent, paths, operation_id) if acquired else observed
        return receipt and (_stop_handoff_receipt(paths, receipt) or receipt)


# 函数用途: 结算本机旧executing及插话回执；每次原状态更新保持完整来源和原件检查。
def _reconcile_local_control_operation_locked(agent, paths, operation_id):
    receipt = read_gateway_control_operation(paths, operation_id)
    if receipt is None:
        return None
    if receipt.private_approval is not None:
        from .private_approval_control import reconcile_private_approval_locked
        updated = reconcile_private_approval_locked(paths, receipt, agent=agent)
        if updated != receipt:
            _write_control_receipt(paths, operation_id, updated)
        return updated
    if receipt.command_kind == "stop":
        # GET 只投影缺少原目标证据的旧停止；可核对原代的回执由后台车道或同 ID 重试推进。
        if receipt.state in {"prepared", "executing", "stop_convergence_pending"} and _legacy_stop_cannot_redrive(receipt):
            return _legacy_stop_unconfirmed(paths, receipt)
        if (receipt.stop_manifest is not None
                and _stop_needs_drive(receipt)):
            from .stop_convergence import restore_stop_obligation, stop_runner_freeze_expired

            # 单独的 runner 快照到期停止补采，已冻结的首送和库栅栏仍由原义务接续。
            manifest = receipt.stop_manifest
            first_delivery_due = _pending_first_delivery_open(manifest) or manifest["acted"] is None and _has_frozen_stop_targets(manifest)
            if (first_delivery_due or manifest.get("pending_database_fence") or manifest.get("pending_authority_close")
                    or not stop_runner_freeze_expired(manifest)):
                restore_stop_obligation(paths, operation_id, noted_at=_stop_deadline_origin(manifest) or receipt.updated_at)
            if receipt.state != "physical_exit_unconfirmed":
                return _past_deadline_stop_projection(agent, paths, receipt)
        return receipt
    if _new_session_needs_readback(receipt):
        return _reconcile_new_session_locked(agent, paths, receipt)
    if receipt.state == "executing":
        receipt = _write_interrupted_control_receipt(paths, operation_id, receipt)
    return _reconcile_control_operation_locked(agent, paths, receipt)


# LLM: Reads distinguish an absent row from an empty/corrupt row and validate the filename anchor.
# 函数用途: 读取并校验一条控制操作回执，不存在时返回 None。
# read_only 读取原子发布的快照；两种读法复用同一身份与内容校验。
def read_gateway_control_operation(
    paths: GatewayPaths,
    operation_id: str,
    *, read_only: bool = False,
) -> GatewayControlOperationReceipt | None:
    path = gateway_control_operation_path(paths, operation_id)
    if read_only:
        from ..common.json_io import read_json_object_report
        report = read_json_object_report(path, context="gateway.control_operation.read")
    else:
        report = read_json_file_report(path, context="gateway.control_operation.read")
        if report.lock_busy:
            raise GatewayLockDeadlineExpired(
                "控制回执暂时忙，本次查询未执行控制操作；请用同一 operation_id 重试查询。"
            )
    if report.load_error is not None:
        raise DataCorruptionError("gateway control operation receipt is unreadable")
    if not report.payload:
        if path.exists():
            raise DataCorruptionError("gateway control operation receipt is empty or invalid")
        return None
    receipt = GatewayControlOperationReceipt.from_dict(report.payload)
    if receipt.operation_id != str(operation_id or "").strip() or path.stem != receipt.operation_id:
        raise DataCorruptionError("gateway control operation id does not match its path")
    return receipt


def _stop_progress_message(receipt, lead):
    from .stop_convergence import STOP_CONVERGENCE_DEADLINE_SECONDS

    origin = _stop_deadline_origin(receipt.stop_manifest) if receipt.stop_manifest else receipt.updated_at
    remaining = math.ceil(origin + STOP_CONVERGENCE_DEADLINE_SECONDS - time.time())
    if remaining <= 0:
        return f"{lead}已超过预计时间，仍在核实原目标是否退出。"
    return f"{lead}预计在 {remaining} 秒内确认退出。届时若仍未确认，系统会说明原因。"


# LLM: HTTP/TUI/adapter共用此投影；operation_id仍是独立轮询身份，request_id只标目标回合。
#   仅completed非steer完整结果未声明投递状态时补accepted（可回送，不等于业务ok或provider已sent）；显式值/未知不改。
# 函数用途: 投影原控制回执并闭合同步领域结果的运输语义，不改原账本、领域成功或发送门。
def gateway_control_operation_status_payload(
    receipt: GatewayControlOperationReceipt,
) -> dict[str, Any]:
    payload: dict[str, Any] = {}
    if receipt.submission_refusal is not None:
        refusal = receipt.submission_refusal.to_dict()
        payload.update({key: refusal[key] for key in _CONTROL_RESULT_PROJECTION_FIELDS if key in refusal})
        payload.update(effect_outcome="not_started", retryable=True)
    elif receipt.result:
        payload.update(
            {
                key: receipt.result[key]
                for key in _CONTROL_RESULT_PROJECTION_FIELDS
                if key in receipt.result
            }
        )
        manifest = receipt.stop_manifest
        if (receipt.state == "stop_convergence_pending" or receipt.state == "physical_exit_unconfirmed"
                and manifest and (not manifest["complete"] or manifest.get("pending_queue_coverage")
                                  or manifest.get("acted_partial"))):
            _project_stop_delivery(payload, receipt.stop_manifest, receipt.state)
            if (receipt.state == "stop_convergence_pending" and manifest["acted"] is None
                    and payload.get("ok") and payload["delivery_status"] == "unknown"):
                payload["message"] = f'{_stop_progress_message(receipt, "正在停止，")}{payload["message"]}'
        if (receipt.state == "completed" and receipt.command_kind != "steer"
                and "delivery_status" not in receipt.result):
            payload["delivery_status"] = "accepted"
    elif receipt.state in {"prepared", "executing"}:
        if receipt.command_kind != "stop":
            message = "控制操作正在处理；客户端可使用同一 operation_id 查询进度。"
        elif receipt.state == "prepared":
            message = _stop_progress_message(receipt, "正在停止：已受理停止请求，等待送达原目标；")
        else:
            message = _stop_progress_message(receipt, "正在停止：停止操作正在处理，尚未确认送达；")
        payload.update(ok=True, message=message, request_id=receipt.expected_turn_id, delivery_status="unknown")
    elif receipt.error.get("error_code") == QueuedStopCleanupPending.error_code:
        payload.update({
            "ok": False,
            "message": str(receipt.error.get("message") or "排队取消已提交，原车道的清理结果尚未确认。"),
            "request_id": receipt.expected_turn_id,
            "delivery_status": "unknown",
            "error_code": QueuedStopCleanupPending.error_code,
            "details": {"effect_outcome": "committed", "cleanup_pending": True},
        })
    else:
        payload.update(
            {
                "ok": False,
                "message": "控制操作中断，缺少可核实的完成记录。为避免重复操作，已停止重试。请核实结果后再决定是否重新操作。",
                "request_id": receipt.expected_turn_id,
                "delivery_status": "unknown",
                "error_code": "CONTROL_OPERATION_DELIVERY_UNKNOWN",
            }
        )
    if receipt.command_kind == "stop" and receipt.stop_manifest is not None and receipt.submission_refusal is None:
        from .stop_convergence import frozen_live_stop_request

        # 已绑定的是首次受理的原代。车道离线或本拍尚无物证，都不撤销展示身份。
        if target := receipt.expected_turn_id or frozen_live_stop_request(receipt.stop_manifest):
            payload["request_id"] = target
    # 只在对外投影时补充选择，旧件、重放和新写使用同一说明，不把展示文案写回证明。
    if receipt.command_kind == "stop" and receipt.state in {"physical_exit_unconfirmed", "terminal_unknown"}:
        reason = payload.get("message")
        if receipt.state == "terminal_unknown" and not payload.get("details", {}).get("cleanup_pending"):
            reason = "停止操作中途结束，网关未能保存最终结果，无法确认目标是否已退出。"
        payload["message"] = unconfirmed_stop_message(reason)
    payload["operation_id"] = receipt.operation_id
    payload["receipt_id"] = receipt.operation_id
    payload["control_state"] = receipt.state
    payload["kind"] = receipt.command_kind
    payload["status"] = "control"
    payload["disposition"] = "system_command"
    if receipt.command_kind == "status" and isinstance(payload.get("task_status"), dict):
        payload["task_status"] = {"background_roots": [], **payload["task_status"]}
    return payload


def _new_session_retry_open(receipt):
    # 旧回执无创建时间，不从最近一次重试推算新的授权期限。
    return receipt.created_at > 0 and 0 <= time.time() - receipt.created_at < CONTROL_RETRY_WINDOW_SECONDS


def _new_session_needs_readback(receipt):
    return receipt.command_kind == "new" and (
        receipt.state in {"executing", "terminal_unknown"}
        or (receipt.state == "prepared" and (bool(receipt.conversation_thread_id) or not _new_session_retry_open(receipt)))
    )


def _read_control_binding(agent, scope):
    from ..user_space.owner_resolver import home_paths_with_owner, resolve_owner_home
    from .owner_conversation_store import owner_conversation_store

    base = agent.home_paths
    home = home_paths_with_owner(base, resolve_owner_home(base.root, scope.resolved_owner))
    store = owner_conversation_store(agent, home, initialize=False)
    current, error = store.threads.resolve_report(
        channel=scope.channel, channel_user_id=scope.user_id, channel_conversation_id=scope.conversation_id,
    )
    if error or current is None or (current.owner_id, current.owner_home) != (home.owner_id, str(home.owner_home_dir)):
        current = None
    return home, store, current


def _reconcile_new_session_locked(agent, paths, receipt, *, failure=None, redriven=False):
    """原操作锁内只认冻结的前任和本窗口；同 ID 的重投与仅轮询的客户端走同一条恢复链。"""
    from ..conversation.new_session import new_session_success

    scope = _receipt_scope(receipt)
    original = receipt.conversation_thread_id
    command = parse_conversation_control(receipt.command_text, reject_unknown_slash=True)
    expired_reason = (
        "切换请求已满两分钟，仍未确认完成"
        if receipt.created_at > 0 and time.time() - receipt.created_at >= CONTROL_RETRY_WINDOW_SECONDS
        else "无法核实原切换请求的发起时间"
    )
    reason = "原回执缺少切换前的会话编号" if _new_session_retry_open(receipt) else expired_reason
    if original and command is not None and command.valid and command.kind == "new":
        _, store, current = _read_control_binding(agent, scope)
        reason = "无法核实原窗口的会话归属或绑定"
        if current is not None and current.thread_id == original and not _new_session_retry_open(receipt):
            reason = expired_reason
        elif current is not None and current.thread_id == original:
            # 只有核实未发表后继才可撤回执行标记，且保留前任以防重投期间窗口再次切换。
            prepared = replace(receipt, state="prepared", error={}, updated_at=time.time())
            if receipt.state != "prepared":
                _write_control_receipt(paths, receipt.operation_id, prepared)
            if failure is None:
                return _run_control_locked(agent, paths, prepared, command, scope)
            if isinstance(failure, (BlockingIOError, PoolCapacityExceededError)):
                return replace(prepared, submission_refusal=control_resource_refusal(command.kind, failure))
            if not redriven and not isinstance(failure, GatewayNewSessionBindingChanged):
                # 首次中断交给后续轮询恢复。再次遇到非暂态故障时，给出一次明确答复。
                return prepared
            reason = "切换过程中断，当前窗口仍指向原会话"
        elif current is not None:
            previous, error = store.threads.load_published_predecessor_report(
                current, [scope.channel, scope.user_id, scope.conversation_id],
            )
            if not error and previous is not None and previous.thread_id == original:
                result = new_session_success(original, current)
                result = replace(result, details={**result.details, "binding_confirmed": True})
                completed = _write_completed_control_receipt(paths, receipt.operation_id, receipt, result)
                note_control_status_change(paths, scope, command, result)
                command_completed(agent, completed)
                return completed
            reason = "当前窗口已切换到其他会话，无法确认本次切换结果"
    # 飞书只投递有明确结论的回执。拒绝再切换不代表此前的副作用未发生。
    result = ConversationControlResult(
        "new", False, new_session_retry_ended_message(reason),
        error_code="THREAD_SUCCESSOR_BINDING_UNCONFIRMED", delivery_status="rejected",
        details={"effect_outcome": "unknown", "view_reset": False, "binding_confirmed": False},
    )
    return _write_completed_control_receipt(paths, receipt.operation_id, receipt, result)


def _read_setting_result(agent, receipt):
    """仅确认原线程上可直接验证的显式设置，不重写设置或覆盖更晚的选择。"""
    from ..conversation.control_commands import render_verbose_control
    from ..conversation.route_mode import parse_route_mode, route_setting_for_paths

    command = parse_conversation_control(receipt.command_text, reject_unknown_slash=True)
    if command is None or not command.valid or not receipt.conversation_thread_id:
        return None
    if command.kind == "compact" and command.operation != "threshold":
        return None
    if command.kind == "model" and (command.operation != "select" or not isinstance(receipt.model_payload, dict)):
        return None
    home, _, current = _read_control_binding(agent, _receipt_scope(receipt))
    if current is None or current.thread_id != receipt.conversation_thread_id:
        return None
    if command.kind == "verbose" and command.value:
        if current.verbose_level == command.value and current.metadata.get("verbose_level_source") == "user":
            return ConversationControlResult("verbose", True, render_verbose_control(current.verbose_level, command))
    if command.kind == "route":
        try:
            setting = route_setting_for_paths(home, current, actor_id=receipt.user_id)
        except (DataCorruptionError, ValueError, PermissionError):
            return None
        if setting["source"] == "thread" and setting["enabled"] is parse_route_mode(command.value):
            return ConversationControlResult("route", True, f"当前会话路由已{'开启' if setting['enabled'] else '关闭'}。",
                                             details=setting)
    if command.kind == "effort" and command.operation == "set":
        expected = "" if command.value == "default" else command.value
        if current.reasoning_effort == expected:
            return ConversationControlResult("effort", True, f"当前会话智能程度设置为 {expected or '全局默认'}。",
                details={"thread_id": current.thread_id, "reasoning_effort": expected, "adoption_status": "pending"})
    if command.kind == "compact":
        settings = current.metadata.get("settings")
        value = None if command.value in {"reset", "default"} else int(command.value)
        if isinstance(settings, dict) and settings.get("compact_trigger_percent") == value:
            return ConversationControlResult("compact", True,
                f"当前会话压缩比例设置为 {str(value) + '%' if value else '默认值'}。",
                details={"thread_id": current.thread_id, "compact_trigger_percent": value})
    if command.kind == "model":
        from ..settings.model_profiles import ModelProfileError
        from .session_setting_control import model_selection_payload

        try:
            selection = model_selection_payload(_receipt_scope(receipt), command, {"id": current.model_profile_id})
        except ModelProfileError:
            return None
        if (selection.get("expected_thread_id", current.thread_id) == current.thread_id
                and selection["expected_revision"] + 1 == current.model_selection_revision
                and current.model_selection_source == "explicit"
                and current.model_selection_last_explicit_revision == current.model_selection_revision):
            return ConversationControlResult("model", True, "已确认本会话的模型选择，下次请求将采用该设置。",
                details={"thread_id": current.thread_id, "selected": current.model_profile_id,
                         "selection_revision": current.model_selection_revision, "adoption_status": "pending"})
    return None


# 线程设置只查最终值，插话只查原投递回执，两者均不补写业务状态。
def _reconcile_control_operation_locked(
    agent: object,
    paths: GatewayPaths,
    receipt: GatewayControlOperationReceipt,
) -> GatewayControlOperationReceipt:
    if receipt.state == "terminal_unknown" and receipt.command_kind in {"verbose", "effort", "route", "compact", "model"}:
        result = _read_setting_result(agent, receipt)
        if result is not None:
            return _write_completed_control_receipt(paths, receipt.operation_id, receipt, result)
    if receipt.command_kind != "steer":
        return receipt
    delivery_status = str(receipt.result.get("delivery_status") or "").strip()
    if receipt.state == "completed" and delivery_status in {"accepted", "rejected"}:
        return receipt
    command = parse_conversation_control(receipt.command_text, reject_unknown_slash=True)
    if command is None or command.kind != "steer" or not command.valid:
        return receipt
    result = reconcile_gateway_steer_delivery(
        agent,
        paths,
        command,
        _receipt_scope(receipt),
    )
    if result is None:
        return receipt
    return _write_completed_control_receipt(paths, receipt.operation_id, receipt, result)


def control_input_matches_receipt(receipt, scope, command_text, input_digest):
    """旧回执缺展示位时仅允许同输入重放；不升级旧语义，不丢目标/目录/授权事实。"""
    if receipt.input_digest_version == 6:
        if _control_input_version(scope) != 6:
            return False
        # 只替换服务器上次确定的目标集合。此次客户端给出的范围及显式选择仍参与比较。
        bound = replace(scope, metadata={**scope.metadata, "target_thread_ids": receipt.target_thread_ids})
        return receipt.input_digest == _control_operation_input_digest(bound, command_text, version=6)
    if _control_input_version(scope) == 6:
        return False
    if receipt.input_digest == input_digest:
        return True
    if receipt.client_tui_streaming or not tui_streaming_client(scope.metadata):
        return False
    metadata = {**scope.metadata}
    capabilities = dict(metadata["client_capabilities"])
    capabilities.pop("tui_streaming")
    metadata["client_capabilities"] = capabilities
    legacy_scope = replace(scope, metadata=metadata)
    # 使用当前请求原版本选择规则；不能降级版本来忽略新目标或其它条件。
    _, legacy_digest = gateway_control_operation_identity(legacy_scope, command_text)
    return receipt.input_digest == legacy_digest


# LLM: 原op锁内验证同id完整输入，原factory保存可重算的密码哈希而非明文，目标/准备/来源生命周期不变。
# 函数用途: 原子准备唯一规范控制回执，原消息重试只读同输入，不新增来源或业务重投。
def _load_or_prepare_control_operation_locked(
    agent: object,
    paths: GatewayPaths,
    *,
    operation_id: str,
    operation_input: _ControlOperationInput,
    command: ConversationControlCommand,
    scope: GatewayControlScope,
) -> tuple[GatewayControlOperationReceipt, bool]:
    existing = read_gateway_control_operation(paths, operation_id)
    if existing is not None:
        if not control_input_matches_receipt(existing, scope,
                _secret_bound_digest_text(operation_input.command_text, operation_input.secret_command_sha256),
                operation_input.input_digest):
            raise GatewayControlOperationConflict(
                "gateway control message id was reused with different input"
            )
        return existing, True
    receipt = _prepare_control_receipt(agent, operation_id, operation_input, command, scope)
    # 停止首次上盘必须同时见证原目标，进程在冻结前退出时没有已确认受理的回执。
    if command.kind != "stop":
        with gateway_initial_write_path.set(gateway_control_operation_path(paths, operation_id)):
            _write_control_receipt(paths, operation_id, receipt)
    return receipt, False


def _prepare_control_receipt(agent, operation_id, operation_input, command, scope):
    digest = operation_input.input_digest
    if _control_input_version(scope) == 6:
        from ..user_space.owner_resolver import home_paths_with_owner, resolve_owner_home
        from .owner_conversation_store import owner_conversation_store

        base = agent.home_paths
        home = home_paths_with_owner(base, resolve_owner_home(base.root, scope.resolved_owner))
        store = owner_conversation_store(agent, home, initialize=False)
        scope = freeze_turn_stop_scope(
            store, scope, expected_owner=(home.owner_id, str(home.owner_home_dir)),
        )
        digest = _control_operation_input_digest(scope, operation_input.command_text, version=6)
    receipt = _new_control_operation_receipt(scope, command.kind, operation_input.command_text,
        operation_id, digest, secret_command_sha256=operation_input.secret_command_sha256)
    _validate_control_operation_receipt(receipt)
    return receipt


# LLM: 普通命令/私卡仍用原版本，密码命令只加原文哈希以重算输入；任何字段都不能从JSON恢复执行源。
# 函数用途: 创建唯一原控制回执的规范初值，旧slash调用不携新字段。
def _new_control_operation_receipt(scope, command_kind, command_text, operation_id, input_digest, *, private_approval=None, secret_command_sha256=""):
    now = time.time()
    return GatewayControlOperationReceipt(
        operation_id=operation_id,
        input_digest=input_digest,
        command_text=str(command_text or "").strip(),
        command_kind=str(command_kind or "").strip(),
        user_id=str(scope.user_id or "").strip(),
        channel=str(scope.channel or "").strip(),
        conversation_id=str(scope.conversation_id or "").strip(),
        channel_chat_type=str(
            scope.metadata.get("channel_chat_type") or ""
        ).strip().lower(),
        channel_chat_id=str(scope.metadata.get("channel_chat_id") or "").strip(),
        owner_provider=str(scope.resolved_owner.provider if scope.resolved_owner else ""),
        owner_kind=str(scope.resolved_owner.owner_kind if scope.resolved_owner else ""),
        owner_id=str(scope.resolved_owner.owner_id if scope.resolved_owner else ""),
        owner_ref_digest=_owner_ref_digest(scope.resolved_owner),
        client_message_id=str(scope.metadata.get("message_id") or "").strip(),
        expected_turn_id=str(scope.metadata.get("expected_turn_id") or "").strip(),
        target_control_message_id=str(
            scope.metadata.get("target_control_message_id") or ""
        ).strip(),
        all_user_access=bool(scope.all_user_access),
        workspace=scope.workspace,
        expected_execution=scope.metadata.get("expected_execution"),
        model_payload=scope.metadata.get("model_payload"),
        input_digest_version=5 if private_approval is not None else _control_input_version(scope),
        private_approval=private_approval,
        secret_command_sha256=secret_command_sha256,
        client_tui_streaming=tui_streaming_client(scope.metadata),
        stop_scope=scope.metadata.get("stop_scope", ""),
        target_thread_id=scope.metadata.get("target_thread_id", ""),
        target_thread_ids=tuple(scope.metadata.get("target_thread_ids", ())),
        state="prepared",
        created_at=now if command_kind == "new" else 0.0,
        updated_at=now,
    )


def freeze_turn_stop_scope(store, scope, *, expected_owner=None):
    targets = resolve_turn_stop_targets(store, scope, expected_owner=expected_owner)
    return replace(scope, metadata={**scope.metadata, "target_thread_ids": targets})


def _frozen_stop_execution_scope(scope, manifest):
    # 空元组也是首拍观测，只用于本次投递，不改原输入摘要或显式停止路由。
    return replace(scope, metadata={**scope.metadata, "frozen_stop_thread_ids": tuple(manifest["thread_ids"])})


# LLM: 从已校验回执恢复首次身份、目录和目标，供执行及只读对账；当前 HTTP 输入不能重定向旧操作。
#   event_hub 是只读展示依赖、不落盘，恢复时从本次调用传进来（缺省 None→展示“暂无记录”）。
# 函数用途: 投影原控制作用域及冻结的目标，保留v4空目标存在性，不从JSON恢复封印。
def _receipt_scope(
    receipt: GatewayControlOperationReceipt, event_hub: object | None = None
) -> GatewayControlScope:
    execution = receipt.expected_execution
    return GatewayControlScope(
        user_id=receipt.user_id,
        channel=receipt.channel,
        conversation_id=receipt.conversation_id,
        metadata={
            **({"client_capabilities": {"tui_streaming": True}} if receipt.client_tui_streaming else {}),
            "message_id": receipt.client_message_id,
            "expected_turn_id": receipt.expected_turn_id,
            "target_control_message_id": receipt.target_control_message_id,
            "channel_chat_type": receipt.channel_chat_type,
            "channel_chat_id": receipt.channel_chat_id,
            **({"expected_execution": execution} if 4 <= receipt.input_digest_version < 6 or execution is not None else {}),
            **({"model_payload": receipt.model_payload} if receipt.model_payload is not None else {}),
            **({"stop_scope": receipt.stop_scope, "target_thread_id": receipt.target_thread_id,
                "target_thread_ids": receipt.target_thread_ids} if receipt.input_digest_version == 6 else {}),
        },
        all_user_access=receipt.all_user_access,
        resolved_owner=_receipt_owner_identity(receipt),
        workspace=receipt.workspace,
        event_hub=event_hub,
    )


# LLM: Every read recomputes the secret-bound versioned id/digest used at prepare time and enforces state/result
# invariants. Rows written before exact Compact targets existed may use legacy digest v1 only when
# the target remains empty；v3 之前不能携带未签名的 workspace，字段扩展不能削弱旧账防篡改。
# 函数用途: 核对原身份摘要与回执完整性；私卡v5完整签入点击输入，不恢复执行身份。
def _validate_control_operation_receipt(receipt: GatewayControlOperationReceipt) -> int:
    if not all(
        (
            receipt.operation_id,
            receipt.input_digest,
            receipt.command_text,
            receipt.command_kind,
            receipt.user_id,
            receipt.channel,
            receipt.conversation_id,
            receipt.owner_provider,
            receipt.owner_kind,
            receipt.owner_id,
            receipt.owner_ref_digest,
            receipt.client_message_id,
        )
    ):
        raise DataCorruptionError("gateway control operation identity is incomplete")
    if receipt.private_approval is not None:
        from .private_approval_control import require_private_approval_action
        require_private_approval_action(receipt.private_approval)
        if (receipt.input_digest_version != 5 or receipt.command_kind != 'private_tool_approval'
                or receipt.command_text != 'private_tool_approval'):
            raise DataCorruptionError("private approval action identity is invalid")
    elif receipt.input_digest_version == 5 or receipt.command_kind == 'private_tool_approval':
        raise DataCorruptionError("private approval action is missing")
    if receipt.input_digest_version == 6:
        if (receipt.command_kind != "stop" or receipt.command_text != "/stop"
                or receipt.stop_scope not in {"thread", "session"}
                or receipt.target_thread_ids != tuple(sorted(set(receipt.target_thread_ids)))
                or (receipt.stop_scope == "thread" and len(receipt.target_thread_ids) > 1)
                or (receipt.target_thread_id and (receipt.stop_scope != "thread"
                    or receipt.target_thread_ids != (receipt.target_thread_id,)))):
            raise DataCorruptionError("gateway turn stop receipt scope is invalid")
    elif receipt.stop_scope or receipt.target_thread_id or receipt.target_thread_ids:
        raise DataCorruptionError("gateway turn stop receipt requires digest version 6")
    scope = _receipt_scope(receipt)
    digest_text = _secret_bound_digest_text(receipt.command_text, receipt.secret_command_sha256)
    identity = _control_operation_identity_payload(scope, receipt.client_message_id)
    expected_id = "gwctl-msg-" + hashlib.sha256(
        _canonical_json(identity).encode("utf-8")
    ).hexdigest()[:32]
    candidate_versions = (
        (receipt.input_digest_version,)
        if receipt.input_digest_version in _CONTROL_INPUT_DIGEST_VERSIONS
        else tuple(sorted(_CONTROL_INPUT_DIGEST_VERSIONS, reverse=True))
    )
    matched_digest_version = 0
    for version in candidate_versions:
        if version == 6 and receipt.input_digest_version != 6:
            continue
        if version < 4 and receipt.expected_execution is not None:
            continue
        if version < 3 and receipt.workspace is not None:
            continue
        if (
            version == _CONTROL_INPUT_DIGEST_LEGACY_VERSION
            and receipt.target_control_message_id
        ):
            continue
        if receipt.input_digest == _control_operation_input_digest(
            scope,
            digest_text,
            version=version,
            **({"private_approval": receipt.private_approval} if version == 5 else {}),
        ):
            matched_digest_version = version
            break
    if receipt.operation_id != expected_id or matched_digest_version == 0:
        raise DataCorruptionError("gateway control operation digest conflicts with its content")
    owner = _receipt_owner_identity(receipt)
    if receipt.owner_ref_digest != _owner_ref_digest(owner):
        raise DataCorruptionError("gateway control operation owner digest is invalid")
    if receipt.private_approval is None and not (receipt.channel == "plugin" and receipt.command_kind == "plugin_domain"):
        parsed = parse_conversation_control(receipt.command_text, reject_unknown_slash=True)
        if parsed is None or parsed.kind != receipt.command_kind:
            raise DataCorruptionError("gateway control operation command kind is invalid")
    if receipt.state in {"prepared", "executing"} and (receipt.result or receipt.error):
        raise DataCorruptionError("unfinished gateway control operation has terminal fields")
    if receipt.state == "completed":
        if not receipt.result or receipt.error:
            raise DataCorruptionError("completed gateway control operation is invalid")
        _validate_control_operation_result(receipt)
    if receipt.state == "terminal_unknown" and (receipt.result or not receipt.error):
        raise DataCorruptionError("unknown gateway control operation is invalid")
    if receipt.stop_manifest is not None:
        from .stop_convergence import validate_stop_manifest

        if receipt.command_kind != "stop":
            raise DataCorruptionError("gateway stop manifest belongs only to stop receipts")
        manifest = receipt.stop_manifest
        validate_stop_manifest(manifest)
        if receipt.state == "completed" and (manifest.get("pending_queue_coverage") or manifest.get("pending_input_cleanup")
                                             or manifest.get("pending_authority_close")):
            raise DataCorruptionError("completed gateway stop still has pending source proofs")
        if receipt.state == "prepared" and (
            receipt.target_control_message_id or parsed.operation == "interrupt" or manifest["frozen_at"]
            or not {"acted", "stop_requests", "stop_attempts"} <= manifest.keys() or manifest["acted"] is not None
            or not (_has_frozen_stop_targets(manifest) or _has_incomplete_stop_inventory(manifest))
            or set(manifest.get("pty_acted", ())) != set(manifest.get("pty_exited", ()))
            or {"runner_refs", "acted_partial", "pending_runner_freeze", "pending_database_fence", "pending_input_cleanup",
                "pending_authority_close"} & manifest.keys()
        ):
            raise DataCorruptionError("gateway prepared stop has no recoverable original fence targets")
    if receipt.state in {"stop_convergence_pending", "physical_exit_unconfirmed"}:
        # S1-4：收敛类状态只属于 stop，必须带已执行的结果；进行中的收敛还必须有冻结清单。
        if (receipt.command_kind != "stop" or not receipt.result or receipt.error
                or (receipt.state == "stop_convergence_pending" and receipt.stop_manifest is None)):
            raise DataCorruptionError("gateway stop convergence receipt is invalid")
        _validate_control_operation_result(receipt)
    if not math.isfinite(receipt.updated_at) or receipt.updated_at < 0:
        raise DataCorruptionError("gateway control operation timestamp is invalid")
    return matched_digest_version


# LLM: 控制回执是副作用服务的投影；身份、投递和详情必须在交给 HTTP/TUI/IM 前校验，详情中的领域状态不改变外层完成状态。
# 函数用途: 校验持久控制结果，保留预览确认所需的结构化详情而不把它解释成新授权。
def _validate_control_operation_result(receipt: GatewayControlOperationReceipt) -> None:
    result = receipt.result
    if str(result.get("kind") or "").strip() != receipt.command_kind:
        raise DataCorruptionError("gateway control operation result kind is invalid")
    if not isinstance(result.get("ok"), bool):
        raise DataCorruptionError("gateway control operation result ok is invalid")
    if not isinstance(result.get("message"), str):
        raise DataCorruptionError("gateway control operation result message is invalid")
    for key in ("request_id", "guidance_dedupe_key", "error_code"):
        if key in result and not isinstance(result.get(key), str):
            raise DataCorruptionError(f"gateway control operation result {key} is invalid")
    delivery_status = result.get("delivery_status", "")
    if not isinstance(delivery_status, str) or delivery_status not in {
        "",
        "accepted",
        "rejected",
        "unknown",
    }:
        raise DataCorruptionError("gateway control operation delivery status is invalid")
    for key in ("task_status", "details"):
        if key in result and not isinstance(result.get(key), dict):
            raise DataCorruptionError(f"gateway control operation result {key} is invalid")


# LLM: Stable operation identity contains only authenticated routing facts and the opaque message id.
# 函数用途: 构造不含命令正文的控制操作身份字典。
def _control_operation_identity_payload(
    scope: GatewayControlScope,
    message_id: str,
) -> dict[str, str]:
    return {
        "user_id": str(scope.user_id or "").strip(),
        "channel": str(scope.channel or "").strip(),
        "conversation_id": str(scope.conversation_id or "").strip(),
        "message_id": str(message_id or "").strip(),
    }


# LLM: 只绑定64位小写SHA256而非密码；空哈希保持旧摘要字节，坏类型/格式不能被读回校验忽略。
# 函数用途: 生成仅用于摘要的脱敏正文加原命令指纹，不把该组合当作持久化命令。
def _secret_bound_digest_text(command_text: str, secret_command_sha256: str) -> str:
    if type(secret_command_sha256) is not str or (
            secret_command_sha256 and re.fullmatch(r"[0-9a-f]{64}", secret_command_sha256) is None):
        raise DataCorruptionError("gateway control operation secret digest is invalid")
    return (f"{command_text}\x00secret_sha256:{secret_command_sha256}"
            if secret_command_sha256 else command_text)


# LLM: v1 不含 Compact 目标，v2 签入目标，v3 签入 workspace，v4 签入真实执行绑定；旧版本签名不可改变。
# 函数用途: v1-v4原字节保持，仅v5签入完整私卡action；摘要不产生执行权。
def _control_operation_input_digest(
    scope: GatewayControlScope,
    command_text: str,
    *,
    version: int,
    private_approval=None,
) -> str:
    if version not in _CONTROL_INPUT_DIGEST_VERSIONS:
        raise ValueError("gateway control operation digest version is unsupported")
    message_id = str(scope.metadata.get("message_id") or "").strip()
    operation_input: dict[str, object] = {
        **_control_operation_identity_payload(scope, message_id),
        "command_text": str(command_text or "").strip(),
        "expected_turn_id": str(scope.metadata.get("expected_turn_id") or "").strip(),
        "channel_chat_type": str(
            scope.metadata.get("channel_chat_type") or ""
        ).strip().lower(),
        "channel_chat_id": str(scope.metadata.get("channel_chat_id") or "").strip(),
        "all_user_access": bool(scope.all_user_access),
    }
    if version >= _CONTROL_INPUT_DIGEST_TARGET_VERSION:
        operation_input["target_control_message_id"] = str(
            scope.metadata.get("target_control_message_id") or ""
        ).strip()
    if version >= 3:
        operation_input["workspace"] = scope.workspace
    if version >= 4:
        operation_input["expected_execution"] = scope.metadata.get("expected_execution")
    if version >= 5:
        operation_input['private_approval'] = private_approval
    if version == 6:
        operation_input.update(stop_scope=scope.metadata["stop_scope"],
            target_thread_id=scope.metadata.get("target_thread_id", ""),
            target_thread_ids=sorted(scope.metadata.get("target_thread_ids", ())))
    if "model_payload" in scope.metadata:
        operation_input["model_payload"] = scope.metadata["model_payload"]
    # 仅显式TUI展示事实进入新摘要；旧缺省false保持原摘要字节，不授予owner/执行权限。
    if tui_streaming_client(scope.metadata):
        operation_input["client_tui_streaming"] = True
    return hashlib.sha256(_canonical_json(operation_input).encode("utf-8")).hexdigest()


# LLM: 原无目录/有目录输入分别保留 v2/v3 可重试；带执行绑定必须用 v4，重试不能切换目标。
# 函数用途: 按结构化输入选择摘要合同版本，避免新字段绕过回执完整性检查。
def _control_input_version(scope: GatewayControlScope) -> int:
    if "stop_scope" in scope.metadata:
        return 6
    if "expected_execution" in scope.metadata:
        return _CONTROL_INPUT_DIGEST_CURRENT_VERSION
    return 3 if scope.workspace is not None else _CONTROL_INPUT_DIGEST_TARGET_VERSION


# LLM: Owner refs use a separate integrity digest so authenticated client input can be replayed
# after routing configuration changes without treating that server-side change as new input.
# 函数用途: 计算控制回执中固定 owner 三元组的完整性摘要。
def _owner_ref_digest(owner: OwnerIdentity | None) -> str:
    if owner is None:
        return ""
    payload = {
        "provider": owner.provider,
        "owner_kind": owner.owner_kind,
        "owner_id": owner.owner_id,
    }
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


# LLM: Persisted owner fields are validated as an exact OwnerIdentity before any store lookup.
# 函数用途: 从控制回执恢复并校验唯一 owner 身份，拒绝非法路径片段和身份组合。
def _receipt_owner_identity(receipt: GatewayControlOperationReceipt) -> OwnerIdentity:
    if receipt.owner_kind == "main":
        owner = OwnerIdentity.local_main()
    elif receipt.owner_kind == "group":
        owner = OwnerIdentity.provider_group(receipt.owner_provider, receipt.owner_id)
    elif receipt.owner_kind == "user":
        owner = OwnerIdentity.provider_user(receipt.owner_provider, receipt.owner_id)
    else:
        raise DataCorruptionError("gateway control operation owner kind is invalid")
    if (
        owner.provider != receipt.owner_provider
        or owner.owner_kind != receipt.owner_kind
        or owner.owner_id != receipt.owner_id
    ):
        raise DataCorruptionError("gateway control operation owner identity is invalid")
    return owner


# LLM: Hash inputs use one deterministic JSON representation across processes and Python versions.
# 函数用途: 把控制身份字典编码为稳定 JSON 文本。
def _canonical_json(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


# LLM: Non-numeric or infinite timestamps are corruption, never a zero-value compatibility alias.
# 函数用途: 严格解析控制回执更新时间。
def _control_operation_timestamp(value: object) -> float:
    try:
        timestamp = float(value)
    except (TypeError, ValueError) as exc:
        raise DataCorruptionError("gateway control operation timestamp is invalid") from exc
    if not math.isfinite(timestamp) or timestamp < 0:
        raise DataCorruptionError("gateway control operation timestamp is invalid")
    return timestamp


__all__ = [
    "GatewayControlOperationConflict",
    "GatewayControlOperationIdentityRequired",
    "GatewayControlOperationReceipt",
    "execute_gateway_control_operation",
    "gateway_control_operation_identity",
    "gateway_control_operation_path",
    "gateway_control_operation_status_payload",
    "prune_terminal_control_operations",
    "read_gateway_control_operation",
    "reconcile_gateway_control_operation",
]
