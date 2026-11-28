# LLM: 原builder/codec唯一；cold/ready固定HTTP源只try原op T并准备原回执，既存全状态只读；v5/claimed/活封印及默认本地执行不变。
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
import threading
import time
from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from ..common import nofollow_fs
from ..common.nofollow_fs import open_directory_beneath, read_bytes_beneath, unlink_file_beneath
from ..common.strict_json import load_strict_json
from ..concurrency.lock_order import LockLevel
from ..conversation.control_commands import (
    ConversationControlCommand,
    parse_conversation_control,
    persisted_control_command_text,
)
from ..conversation.verbose import tui_streaming_client
from ..runtime_errors import DataCorruptionError, runtime_error_report
from ..user_space.owner_resolver import OwnerIdentity
from .control_service import (
    GatewayControlScope,
    bind_gateway_control_scope_owner,
    execute_gateway_conversation_control,
    reconcile_gateway_steer_delivery,
    resolve_turn_stop_targets,
)
from .event_points import command_completed
from .gateway_state_bounds import GATEWAY_STATE_MAX_BYTES
from .io import (
    GatewayHTTPEffectReference,
    GatewayLockDeadlineExpired,
    bind_gateway_http_effect_reference,
    gateway_turn_transition,
    read_json_file_report,
    try_gateway_turn_transition,
    try_locked_file_transition,
    write_json_file_atomic,
)
from .paths import GatewayPaths
from .queue_service import QueuedStopCleanupPending

_CONTROL_OPERATION_SCHEMA = "gateway_control_operation.v2"
_CONTROL_INPUT_DIGEST_LEGACY_VERSION = 1
_CONTROL_INPUT_DIGEST_TARGET_VERSION = 2
_CONTROL_INPUT_DIGEST_CURRENT_VERSION = 4
_CONTROL_INPUT_DIGEST_VERSIONS = {
    6,
    5,  # 仅原签名私卡决定action；正常slash仍选择原v1-v4。
    _CONTROL_INPUT_DIGEST_LEGACY_VERSION,
    _CONTROL_INPUT_DIGEST_TARGET_VERSION,
    3,
    _CONTROL_INPUT_DIGEST_CURRENT_VERSION,
}
_CONTROL_OPERATION_STATES = {
    "prepared",
    "claimed",
    "executing",
    "completed",
    "terminal_unknown",
    # S1-4（D-4）：只用于 stop。取消已送达、退出证明尚未全部成立，由后台车道继续收敛。
    "stop_convergence_pending",
    # S1-4（D-4）：只用于 stop。期限内未能证明全部退出，或旧回执没有冻结清单；客户端据此停止轮询，不自动重复停止。
    "physical_exit_unconfirmed",
}
# 不再推进的回执状态：保留期到后可退役，客户端据此停止轮询。
_CONTROL_SETTLED_STATES = frozenset({"completed", "terminal_unknown", "physical_exit_unconfirmed"})
# 带冻结清单的 stop 回执仍在收敛中的状态；只有这两种状态需要停止义务驱动。
_STOP_IN_PROGRESS_STATES = frozenset({"executing", "stop_convergence_pending"})
# stop 回执里同 ID 重试与后台车道可以继续推进的状态。
_STOP_CONTINUABLE_STATES = frozenset({"executing", "stop_convergence_pending", "physical_exit_unconfirmed"})
_CONTROL_OPERATION_ID = re.compile(r"^gwctl-msg-[0-9a-f]{32}$")
_CONTROL_GENERATION_FILENAME = re.compile(r"[0-9a-f]{64}\.json")
# 各根只保留一个续扫句柄，上限防止长期开启的维护进程累计句柄。
_CONTROL_RETENTION_MAX_CURSORS = 32
_CONTROL_RETENTION_SCANS = OrderedDict()
# 各根一份代次引用续扫视图，与回执续扫句柄共用上限与锁。
_CONTROL_REFERENCE_VIEWS = OrderedDict()
# S4-5g：各根一份退役整轮证明（目录戳、整轮所见最早的未到龄终态回执时刻），与续扫句柄共用上限与锁。
_CONTROL_RETENTION_PROOFS = OrderedDict()
# S4-5g：各根跨片累计的本轮证据（起始目录戳、最早未到龄终态时刻、是否有阻断条目），随续扫句柄一起续用。
_CONTROL_RETENTION_PASSES = {}
# S4-5g：目录 mtime 距本轮开始不足这么多秒时不发整轮证明（粗粒度时间戳下同一时钟格内的新增可能不改 mtime）。
_CONTROL_RETENTION_RACY_STAMP_SECONDS = 2.0
# S4-5g：「目录过新」判定读真实墙钟与文件 mtime 比较，导入时单独绑定，替换本模块 time 属性（只控单调时钟）的调用方不受影响。
_retention_wall_clock = time.time
_CONTROL_RETENTION_SCAN_LOCK = threading.Lock()
_CONTROL_RESULT_PROJECTION_FIELDS = {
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
}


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
# 类用途: 保存原控制身份、精确目标和分派阶段；私卡action不是执行许可，完整回执校验先于执行。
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
    # v2（tref2）：本回合的会话线程 id（执行时解析一次，与工具事件同源）；旧回执没有该字段时为空。
    conversation_thread_id: str = ""
    workspace: object = None
    expected_execution: object = None
    dispatch: object = None
    private_approval: object = None
    model_payload: object = None
    secret_command_sha256: str = ""
    client_tui_streaming: bool = False
    stop_scope: str = ""
    target_thread_id: str = ""
    target_thread_ids: tuple[str, ...] = ()
    # S1-4：stop 首次受理时冻结的候选目标与实际停止的目标；不参与输入摘要，旧回执没有该字段。
    stop_manifest: object = None

    # LLM: 只持久化脱敏正文及可选原命令哈希，绝不保存密码明文；旧无密码回执字节不变。
    # 函数用途: 保存规范控制回执及可选私卡action/分派事实，不序列化AGENTS、Memory封印、RunParams或writer。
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
        if self.dispatch is not None:
            payload["dispatch"] = self.dispatch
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
    # 函数用途: 恢复完整控制输入与可选原私卡动作、分派绑定及claimed执行者，拒绝缺来源的认领。
    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> GatewayControlOperationReceipt:
        if str(data.get("schema_version") or "").strip() != _CONTROL_OPERATION_SCHEMA:
            raise DataCorruptionError("gateway control operation schema is invalid")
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
            workspace=data.get("workspace"),
            expected_execution=data.get("expected_execution"),
            dispatch=data.get("dispatch"),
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


# LLM: 视图身份只取原来源权威：代次目录身份/大小/时间戳、当前登记规范摘要与本进程服务代；任一变化使完整引用证明失效。
# 函数用途: 读取当前引用来源身份及登记，登记不可读时抛原WorkerRegistryError。
def _control_reference_identity(root, lease):
    from .multiprocess_bootstrap_publish import read_worker_registry
    from .multiprocess_generation_metadata import require_generation_source
    from .multiprocess_records import serialize_record

    registry = read_worker_registry(root)
    serving = ""
    if registry is not None and lease is not None and registry["c_run_id"] == lease.c_run_id:
        # 当前登记即本进程服务代：只认原lease/PID/出生一致的原C，其未封口v2才是正常服务记录。
        require_generation_source(root, registry, lease)
        serving = registry["c_run_id"]
    try:
        descriptor = open_directory_beneath(root, ("workers", "generations"), require_dir_fd=True)
    except FileNotFoundError:
        stamp = None
    else:
        try:
            info = os.fstat(descriptor)
        finally:
            os.close(descriptor)
        stamp = info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns
    digest = None if registry is None else hashlib.sha256(serialize_record(registry)).hexdigest()
    return (stamp, digest, serving), registry


# LLM: 代次引用跨片续扫：同一来源身份下保存目录续点、未处理名和已收集引用，全部页覆盖后才发布完整视图；
#   身份变化即丢弃重扫；坏记录或非本服务代的未封口v2使引用不明，全部回执保留。
# 函数用途: 返回(完整引用集或None, 来源身份, 本片消耗条目, 是否预算耗尽)。
def _control_generation_refs(root, lease, *, deadline, max_entries):
    from ..user_space.directory_paging import directory_page
    from .multiprocess_generation_metadata import (
        _GENERATION_METADATA_MAX_BYTES,
        generation_metadata_parts,
        read_generation_metadata,
    )
    from .multiprocess_records import deserialize_record

    try:
        identity, registry = _control_reference_identity(root, lease)
    except ValueError:
        return None, None, 0, False
    with _CONTROL_RETENTION_SCAN_LOCK:
        view = _CONTROL_REFERENCE_VIEWS.pop(root, None)
    if view is None or view["identity"] != identity:
        view = dict(identity=identity, cursor={}, pending=[], refs=set(), complete=identity[0] is None,
                    registry_checked=registry is None or bool(identity[2]))
    used, directory = 0, ("workers", "generations")
    try:
        if not view["registry_checked"]:
            if used >= max_entries or time.monotonic() >= deadline:
                return None, identity, used, True
            # 当前登记的无路由回执也可能出现在原 drain 快照；非本服务代须已封口且闭包登记一致。
            used += 1
            try:
                metadata = read_generation_metadata(root, registry["c_run_id"])
            except OSError:
                return None, identity, used, False
            except ValueError:
                metadata = None
            closure = metadata[0].get("closure") if metadata is not None else None
            if closure is None or closure["registry"] != registry:
                view["refs"] = None
            view["registry_checked"] = True
        while view["refs"] is not None and (view["pending"] or not view["complete"]):
            if used >= max_entries or time.monotonic() >= deadline:
                return None, identity, used, True
            if not view["pending"]:
                view["pending"], view["cursor"], view["complete"] = directory_page(
                    root, directory, view["cursor"], max_entries - used, require_dir_fd=True)
                continue
            name = view["pending"][-1]
            used += 1
            if not _CONTROL_GENERATION_FILENAME.fullmatch(name):
                view["pending"].pop()
                continue
            try:
                value = deserialize_record(read_bytes_beneath(
                    root, (*directory, name), max_bytes=_GENERATION_METADATA_MAX_BYTES, require_dir_fd=True))
                closure = value.get("closure")
                if (value["schema_version"] not in {"multiprocess_c_generation.v1", "multiprocess_c_generation.v2"}
                        or generation_metadata_parts(value["c_run_id"])[-1] != name
                        or (value["schema_version"] == "multiprocess_c_generation.v2" and closure is None
                            and value["c_run_id"] != identity[2])):
                    view["refs"] = None
                elif closure is not None:
                    view["refs"].update(source.removeprefix("control_operations/") for source in closure["source_files"]
                                        if source.startswith("control_operations/"))
            except OSError:
                # Retain the failed entry and any proven references for the next budgeted pass.
                return None, identity, used, False
            except (ValueError, TypeError, KeyError):
                view["refs"] = None
            view["pending"].pop()
        return (None if view["refs"] is None else frozenset(view["refs"])), identity, used, False
    finally:
        with _CONTROL_RETENTION_SCAN_LOCK:
            _CONTROL_REFERENCE_VIEWS[root] = view
            while len(_CONTROL_REFERENCE_VIEWS) > _CONTROL_RETENTION_MAX_CURSORS:
                _CONTROL_REFERENCE_VIEWS.popitem(last=False)


# LLM: 多进程登记/代次记录只有dir_fd原读者；无该能力的宿主不能按原规范核验，存在即全部保留，不放宽多进程读取。
# 函数用途: 无dir_fd宿主仅在没有多进程引用来源时返回空引用集，否则None。
def _portable_generation_refs(root):
    for parts in (("workers", "registry.json"), ("workers", "generations")):
        try:
            nofollow_fs._portable_path(root, parts, create=False).lstat()
        except FileNotFoundError:
            continue
        return None
    return frozenset()


# LLM: 只认本进程已有生命周期权威：服务期原C lease（drain准入/登记发布/封存共用其原门）、Count0原生命周期锁，
#   或无人持有时本片非阻塞取得的coordinator.lock；最终删除前在同一权威内复核引用来源身份。
# 类用途: 保存本片退役权威与完整引用视图身份，不签发业务或多进程执行权。
class _ControlRetentionFence:
    # 函数用途: 记录根、目录能力分支与所用权威。
    def __init__(self, root, *, native, lease=None, lifecycle=None):
        self.root, self.native, self.lease, self.lifecycle = root, native, lease, lifecycle
        self.identity = None

    # 函数用途: 复核完整引用视图仍对应当前来源身份；无dir_fd宿主复核多进程来源仍不存在。
    def _references_current(self):
        try:
            if not self.native:
                return _portable_generation_refs(self.root) is not None
            return _control_reference_identity(self.root, self.lease)[0] == self.identity
        except (OSError, ValueError, TypeError, KeyError):
            return False

    # 函数用途: 在原权威内放行一次最终删除；服务期C用非阻塞原生命周期门，Count0复核原锁仍由本进程持有。
    @contextmanager
    def final(self):
        from .multiprocess_coordinator import coordinator_serving_window

        if self.lease is not None:
            with coordinator_serving_window(self.lease) as serving:
                yield serving and self._references_current()
            return
        if self.lifecycle is not None:
            try:
                self.lifecycle.require_held()
            except (RuntimeError, OSError):
                yield False
                return
        yield self._references_current()


# LLM: 进程内原C lease存在但未绑代（启动/接手取证）、closing或已drain准入时不退役；Count0原锁身份失效同样保留。
# 函数用途: 产出本片退役权威，None表示本片不得删除任何回执。
@contextmanager
def _control_retention_fence(root, *, native):
    from .multiprocess_coordinator import coordinator_role_present, serving_coordinator
    from .standalone_lifecycle import _HELD

    if coordinator_role_present(root):
        lease = serving_coordinator(root)
        yield None if lease is None else _ControlRetentionFence(root, native=native, lease=lease)
        return
    target = Path(os.path.abspath(root)) / "coordinator.lock"
    lifecycle = next((held for held in tuple(_HELD) if held.path == target), None)
    if lifecycle is not None:
        try:
            lifecycle.require_held()
        except (RuntimeError, OSError):
            yield None
            return
        yield _ControlRetentionFence(root, native=native, lifecycle=lifecycle)
        return
    # 复用原 C 生命周期的 coordinator.lock：无人持有时本片独占，避免与启动或 drain 取证交错。
    with try_locked_file_transition(root / "coordinator", category=LockLevel.CG) as stable:
        yield _ControlRetentionFence(root, native=native) if stable else None


def _control_retention_raw(root, name):
    return read_bytes_beneath(root, ('control_operations', name), max_bytes=GATEWAY_STATE_MAX_BYTES)


def _control_receipt_stat(directory, name):
    if type(directory) is int:
        return os.stat(name, dir_fd=directory, follow_symlinks=False)
    return os.lstat(directory / name)


# LLM: S4-5g：只有「终态且未到保留期」这一种保留返回该回执的 updated_at，供整轮证明取最早到期；非终态、被引用、
#   读不出、锁被拒、超预算、已删除一律返回 None，整轮证明因此失效（宁可多扫，不可漏退）。
# 函数用途: 核验并按原事务退役一条超龄终态回执，返回仅因未到龄而保留时的更新时刻。
def _retire_control_receipt(paths, directory, directory_info, entry, *, cutoff, refs, deadline, result, fence):
    name = entry.name
    operation_id = name.removesuffix('.json')
    result["examined"] += 1
    try:
        # 游标跨分片保留，元数据必须通过本片重新核验的目录句柄或路径链读取。
        info = _control_receipt_stat(directory, name)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            return
        raw = _control_retention_raw(paths.root, name)
        if raw is None:
            return
        receipt = GatewayControlOperationReceipt.from_dict(load_strict_json(raw))
        if receipt.operation_id != operation_id:
            return
        if (receipt.command_kind == "stop" and receipt.stop_manifest is not None and receipt.dispatch is None
                and _stop_needs_drive(receipt)):
            from .stop_convergence import restore_stop_obligation

            # 收敛或补交尚未结束时，原车道可从回执恢复；仍按原终态保留期退役。
            restore_stop_obligation(paths, operation_id, noted_at=_stop_deadline_origin(receipt.stop_manifest))
        if receipt.state not in _CONTROL_SETTLED_STATES:
            result["kept_nonterminal"] += 1
            return
        if receipt.updated_at >= cutoff:
            return float(receipt.updated_at)
        if refs is None or name in refs:
            result["kept_referenced"] += 1
            return
        if time.monotonic() >= deadline:
            return
        path = gateway_control_operation_path(paths, operation_id)
        # 原操作事务在外，回执文件锁在内。锁内重核原内容及目录身份，避免旧快照覆盖状态推进。
        with try_gateway_control_operation_transition(paths, operation_id) as admitted:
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
                # drain准入、登记发布、封存或新引用发布后，原权威内复核失败即保留原件。
                with fence.final() as allowed:
                    if not allowed:
                        return
                    if fence.native:
                        os.unlink(name, dir_fd=directory)
                    else:
                        unlink_file_beneath(paths.root, ("control_operations", name))
                result["removed"] += 1
    except (OSError, ValueError, DataCorruptionError, TypeError, KeyError):
        return


# LLM: S4-5g：目录戳取设备、inode、大小、mtime、ctime；回执写口都是同目录原子替换，新增、替换、删除都会改它。
# 函数用途: 把回执目录的 stat 结果压成可比较的目录戳。
def _control_directory_stamp(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


# LLM: S4-5g：整轮证明=一轮从头扫到尾、每条回执都是「终态且仅因未到龄保留」、且整轮起止目录戳相同；任何阻断条目、
#   中途目录变化或续扫中断都不发证明。证明只让后续片跳过（不删除任何东西），到最早到期时刻或目录一变即失效。
# 函数用途: 续读一片回执并累计本轮证据，干净扫完整轮时登记该根的退役证明。
def _scan_control_receipts(paths, directory, *, cutoff, refs, max_entries, deadline, result, fence):
    key = paths.root
    info = os.fstat(directory) if fence.native else directory.lstat()
    identity = info.st_dev, info.st_ino
    with _CONTROL_RETENTION_SCAN_LOCK:
        cached = _CONTROL_RETENTION_SCANS.pop(key, None)
        tally = _CONTROL_RETENTION_PASSES.pop(key, None)
        _CONTROL_RETENTION_PROOFS.pop(key, None)
    if cached is not None and cached[0] != identity:
        cached[1].close()
        cached = None
    if cached is None or tally is None:
        tally = {"stamp": _control_directory_stamp(info), "oldest": math.inf, "blocked": False,
                 "racy": info.st_mtime > _retention_wall_clock() - _CONTROL_RETENTION_RACY_STAMP_SECONDS}
    entries = cached[1] if cached is not None else os.scandir(directory)
    try:
        for _ in range(max_entries):
            if time.monotonic() >= deadline:
                break
            entry = next(entries, None)
            if entry is None:
                _publish_control_retention_proof(key, directory, tally, fence)
                return
            if entry.name.endswith(".json") and _CONTROL_OPERATION_ID.fullmatch(entry.name[:-5]):
                young = _retire_control_receipt(paths, directory, info, entry, cutoff=cutoff, refs=refs,
                                                deadline=deadline, result=result, fence=fence)
                if young is None:
                    tally["blocked"] = True
                else:
                    tally["oldest"] = min(tally["oldest"], young)
        result["budget_exhausted"] = True
        with _CONTROL_RETENTION_SCAN_LOCK:
            _CONTROL_RETENTION_SCANS[key] = (identity, entries)
            _CONTROL_RETENTION_PASSES[key] = tally
            while len(_CONTROL_RETENTION_SCANS) > _CONTROL_RETENTION_MAX_CURSORS:
                dropped, cursor = _CONTROL_RETENTION_SCANS.popitem(last=False)
                _CONTROL_RETENTION_PASSES.pop(dropped, None)
                cursor[1].close()
        entries = None
    finally:
        if entries is not None:
            entries.close()


# LLM: S4-5g：扫到目录尾后再取一次目录戳，与本轮起始戳相同才说明本轮没有漏看新条目；阻断、戳变，或本轮开始时
#   目录 mtime 还在「过新」窗口内（同一时钟格内的新增可能不改 mtime）时都不登记，等下一轮目录静下来再证明。
# 函数用途: 干净整轮结束时登记（目录戳，最早未到龄终态时刻）作为该根的退役证明。
def _publish_control_retention_proof(key, directory, tally, fence):
    if tally["blocked"] or tally["racy"]:
        return
    try:
        info = os.fstat(directory) if fence.native else directory.lstat()
    except OSError:
        return
    if _control_directory_stamp(info) != tally["stamp"]:
        return
    with _CONTROL_RETENTION_SCAN_LOCK:
        _CONTROL_RETENTION_PROOFS[key] = (tally["stamp"], tally["oldest"])
        while len(_CONTROL_RETENTION_PROOFS) > _CONTROL_RETENTION_MAX_CURSORS:
            _CONTROL_RETENTION_PROOFS.popitem(last=False)


# LLM: S4-5g：只在（目录戳不变）且（本次截止线仍不晚于证明里最早的未到龄终态时刻，即还没有任何回执到龄）时放行跳过；
#   一次 lstat，不开目录链、不取栅栏、不清点代次。读不到、戳变或已到期都撤销证明并走原整片扫描。
# 函数用途: 判断该根本片能否凭上一轮整轮证明跳过退役扫描。
def _control_retention_proven(paths, *, cutoff):
    key = paths.root
    with _CONTROL_RETENTION_SCAN_LOCK:
        proof = _CONTROL_RETENTION_PROOFS.get(key)
    if proof is None:
        return False
    stamp, oldest = proof
    try:
        info = os.lstat(Path(paths.root) / "control_operations")
        current = _control_directory_stamp(info) if stat.S_ISDIR(info.st_mode) else None
    except OSError:
        current = None
    if current == stamp and cutoff <= oldest:
        return True
    with _CONTROL_RETENTION_SCAN_LOCK:
        if _CONTROL_RETENTION_PROOFS.get(key) == proof:
            _CONTROL_RETENTION_PROOFS.pop(key, None)
    return False


# LLM: S4-5g：整轮证明成立时直接返回空结果（budget_exhausted=False），车道据此进入空载退避；证明不成立走原整片逻辑，
#   退役条件、栅栏、引用核验与续扫游标全部不变。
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
    # S4-5g：上一轮干净整轮证明仍成立（目录未变、还没有回执到龄）时本片无事可做，不重扫全部回执。
    if _control_retention_proven(paths, cutoff=now - retention_days * 86400):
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
            if native:
                refs, fence.identity, used, exhausted = _control_generation_refs(
                    paths.root, fence.lease, max_entries=max_entries, deadline=deadline)
            else:
                refs, used, exhausted = _portable_generation_refs(paths.root), 0, False
            if exhausted or used >= max_entries:
                result["budget_exhausted"] = True
                return result
            _scan_control_receipts(paths, directory, cutoff=now - retention_days * 86400, refs=refs,
                                   max_entries=max_entries - used, deadline=deadline, result=result, fence=fence)
    except (OSError, ValueError, TypeError, KeyError):
        pass  # 原代次来源无法核验时结束本片，保留未消费回执。
    finally:
        if native:
            os.close(directory)
    return result


# LLM: Identity is based only on authenticated scope plus the opaque provider/client message id;
# command content belongs to the separate digest so same-id/different-input conflicts deterministically.
# 目录沿对应摘要版本签名，不能因相同命令正文而忽略重试时的路径变化。
# 函数用途: 为一条可重试控制命令生成稳定操作 ID 和服务端内容指纹。
def gateway_control_operation_identity(
    scope: GatewayControlScope,
    command_text: str,
) -> tuple[str, str]:
    message_id = str(scope.metadata.get("message_id") or "").strip()
    if not message_id:
        raise GatewayControlOperationIdentityRequired(
            "control command requires metadata.message_id"
        )
    identity = _control_operation_identity_payload(scope, message_id)
    identity_json = _canonical_json(identity)
    operation_id = "gwctl-msg-" + hashlib.sha256(identity_json.encode("utf-8")).hexdigest()[:32]
    input_digest = _control_operation_input_digest(
        scope,
        command_text,
        version=_control_input_version(scope),
    )
    return operation_id, input_digest


# LLM: The prepare row is committed before the executing marker and before any command-specific
# mutation. Existing completed/unknown rows are replayed without touching the effect service.
# 密码明文仅随内存command交执行；持久化脱敏正文，以原命令SHA256绑定摘要，使不同密码不能重放旧成功。
# 事件中心（B6 观察计数）由调用方放进 scope.event_hub 带进来；它是只读展示依赖，不落盘、不参与身份判定。
# 函数用途: 幂等执行一条控制命令，并把崩溃边界保存为 completed 或 terminal_unknown。
# LLM: 可选model_transaction仅来自当前真实HTTP模型producer；沿原receipt身份/状态机，原Count0和其它kind参数缺省时完全走原调用。
def execute_gateway_control_operation(
    agent: object,
    paths: GatewayPaths,
    command: ConversationControlCommand,
    scope: GatewayControlScope,
    *,
    command_text: str,
    model_transaction=None,
) -> GatewayControlOperationReceipt:
    if model_transaction is not None:
        from .model_metadata_transaction import require_model_control_source
        require_model_control_source(model_transaction, command, scope, command_text)
    else:
        scope = bind_gateway_control_scope_owner(agent, scope)
    raw_command_text = command_text
    command_text = persisted_control_command_text(command, raw_command_text)
    secret_command_sha256 = (hashlib.sha256(raw_command_text.encode("utf-8")).hexdigest()
                             if raw_command_text != command_text else "")
    digest_text = _secret_bound_digest_text(command_text, secret_command_sha256)
    operation_id, input_digest = gateway_control_operation_identity(scope, digest_text)
    bind_gateway_http_effect_reference(GatewayHTTPEffectReference("control", operation_id))
    operation_input = _ControlOperationInput(command_text, input_digest, secret_command_sha256)
    with try_gateway_control_operation_transition(paths, operation_id) as acquired:
        if acquired:
            return _execute_gateway_control_operation_locked(
                agent,
                paths,
                operation_id=operation_id,
                operation_input=operation_input,
                command=command,
                scope=scope,
                **({} if model_transaction is None else {"model_transaction": model_transaction}),
            )
        observed = read_gateway_control_operation(paths, operation_id)
        if observed is not None:
            if not control_input_matches_receipt(observed, scope, digest_text, input_digest):
                raise GatewayControlOperationConflict(
                    "gateway control message id was reused with different input"
                )
            return observed
    # 只有首个进程刚取得 C、尚未写 prepared 时会看不到回执；该极短窗口才允许等待并复用同一状态机。
    with gateway_control_operation_transition(paths, operation_id):
        return _execute_gateway_control_operation_locked(
            agent,
            paths,
            operation_id=operation_id,
            operation_input=operation_input,
            command=command,
            scope=scope,
                **({} if model_transaction is None else {"model_transaction": model_transaction}),
        )


# LLM: 原op锁首次执行者冻结同一控制及可选密码哈希；local/model来源与原分派生命周期不变。
# 函数用途: 在原操作锁内准备同一控制；远端只分派，本机沿唯一副作用入口执行并记原回执。
def _execute_gateway_control_operation_locked(
    agent: object,
    paths: GatewayPaths,
    *,
    operation_id: str,
    operation_input: _ControlOperationInput,
    command: ConversationControlCommand,
    scope: GatewayControlScope,
    model_transaction=None,
) -> GatewayControlOperationReceipt:
    receipt = _load_or_prepare_control_operation_locked(
        agent, paths,
        operation_id=operation_id,
        operation_input=operation_input,
        command=command,
        scope=scope,
        **({} if model_transaction is None else {"model_transaction": model_transaction}),
    )
    if model_transaction is not None:
        return _execute_local_control_operation_locked(agent, paths, receipt, command, scope, model_transaction=model_transaction)
    from .multiprocess_control_forward import prepare_remote_control
    from .multiprocess_local_control import local_control_operation_scope

    forwarded = prepare_remote_control(agent, paths, receipt)
    if forwarded is not None:
        return forwarded
    with local_control_operation_scope(agent, paths, receipt) as source:
        return _execute_local_control_operation_locked(agent, paths, receipt, command, scope,
            **({} if source is None else {'owner_management_source': source}))


# LLM: 原op锁与同一C生命周期内执行；当次HTTP/model/local来源不落盘，每个回执状态沿固定写叶，重放不重复业务。
# 函数用途: 保留本机控制的唯一副作用与终态路径，以原来源完成准备、执行和末态写入。
def _execute_local_control_operation_locked(agent, paths, receipt, command, scope, *, model_transaction=None, owner_management_source=None):
    operation_id = receipt.operation_id
    if model_transaction is None and receipt.command_kind == "stop" and receipt.state in _STOP_CONTINUABLE_STATES:
        # S1-4：同 ID 的 stop 重试只推进首次受理时冻结的目标，不再把 executing 永久写成 terminal_unknown。
        return _continue_stop_operation_locked(agent, paths, receipt,
            **({} if owner_management_source is None else {"owner_management_source": owner_management_source}))
    if receipt.state in {"completed", "terminal_unknown"}:
        return _reconcile_control_operation_locked(agent, paths, receipt,
            **({} if owner_management_source is None else {"owner_management_source": owner_management_source}))
    if model_transaction is None and command.kind == "stop":
        return _execute_first_stop_locked(agent, paths, receipt, command, scope,
            **({} if owner_management_source is None else {"owner_management_source": owner_management_source}))
    if model_transaction is None:
        receipt = _with_control_conversation_thread(agent, receipt, scope)
    elif receipt.state != "executing":
        from .model_metadata_transaction import model_control_thread_id
        receipt = replace(receipt, conversation_thread_id=model_control_thread_id(model_transaction, _receipt_scope(receipt, scope.event_hub)))
    if receipt.state == "executing":
        uncertain = replace(
            receipt,
            state="terminal_unknown",
            error={
                "error_code": "CONTROL_OPERATION_INTERRUPTED",
                "message": "the prior control attempt crossed an unknown side-effect boundary",
            },
            updated_at=time.time(),
        )
        _write_control_operation_json(
            gateway_control_operation_path(paths, operation_id),
            uncertain.to_dict(),
            model_transaction=model_transaction,
            **({} if owner_management_source is None else {"owner_management_source": owner_management_source}),
        )
        return _reconcile_control_operation_locked(agent, paths, uncertain,
            **({} if owner_management_source is None else {"owner_management_source": owner_management_source}))
    executing = replace(receipt, state="executing", updated_at=time.time())
    _write_control_operation_json(
        gateway_control_operation_path(paths, operation_id),
        executing.to_dict(),
        model_transaction=model_transaction,
            **({} if owner_management_source is None else {"owner_management_source": owner_management_source}),
    )
    effect_scope = _receipt_scope(receipt, scope.event_hub)
    if command.kind == "agents":
        from .agents_control_service import bind_agents_effect_scope
        effect_scope = bind_agents_effect_scope(scope, effect_scope, command)
    if command.kind == "memory":
        from .memory_candidate_control import bind_memory_effect_scope
        effect_scope = bind_memory_effect_scope(scope, effect_scope, command)
    try:
        if model_transaction is None:
            result = execute_gateway_conversation_control(agent, paths, command, effect_scope)
        else:
            from .model_profile_service import execute_model_text_control
            result = execute_model_text_control(None, command, effect_scope, metadata_source=model_transaction)
    except GatewayLockDeadlineExpired:
        # 已提交 executing；原 status 对账将它结为 unknown，无需再次执行命令。
        raise
    except Exception as exc:  # noqa: BLE001 - any partial command effect must remain unknown.
        if model_transaction is not None:
            from .model_metadata_transaction import raise_model_transport_error
            raise_model_transport_error(exc)
        error = runtime_error_report(exc, context="gateway.control_operation.execute")
        if isinstance(exc, QueuedStopCleanupPending):
            error.update(error_code=exc.error_code, effect_outcome="committed")
        uncertain = replace(executing, state="terminal_unknown", error=error, updated_at=time.time())
        _write_control_operation_json(
            gateway_control_operation_path(paths, operation_id),
            uncertain.to_dict(),
            model_transaction=model_transaction,
            **({} if owner_management_source is None else {"owner_management_source": owner_management_source}),
        )
        return _reconcile_control_operation_locked(agent, paths, uncertain,
            **({} if owner_management_source is None else {"owner_management_source": owner_management_source}))
    if model_transaction is not None:
        from .model_metadata_transaction import model_control_thread_id
        executing = replace(executing, conversation_thread_id=model_control_thread_id(model_transaction, effect_scope))
    completed = replace(
        executing,
        state="completed",
        result=result.to_dict(),
        error={},
        updated_at=time.time(),
    )
    _write_control_operation_json(
        gateway_control_operation_path(paths, operation_id),
        completed.to_dict(),
        model_transaction=model_transaction,
            **({} if owner_management_source is None else {"owner_management_source": owner_management_source}),
    )
    command_completed(agent, completed)
    return completed


# LLM: Count0默认原写口；管理/model/local仅透传实际source给固定receipt叶，同op/owner/raw CAS/readback后登记原增量，不扫描收编。
# 函数用途: 使模型prepare/executing/完成写与原C关闭互斥，网络不在这里执行。
def _write_control_operation_json(path, payload, *, model_transaction=None, owner_management_source=None):
    if owner_management_source is not None:
        from .multiprocess_local_control import _LocalControlWriteSource
        if (type(owner_management_source) is not _LocalControlWriteSource or model_transaction is not None
                or path != gateway_control_operation_path(owner_management_source.paths, owner_management_source.receipt.operation_id)):
            raise ValueError("control receipt source binding is invalid")
        owner_management_source.commit_control_receipt(payload)
    elif model_transaction is None:
        from .durable_commit import control_receipt_durability
        from .io import gateway_durability_write_scope

        with gateway_durability_write_scope(path, control_receipt_durability(payload)):
            write_json_file_atomic(path, payload)
    else:
        from .multiprocess_local_control import _write_original_control_receipt

        model_transaction.perform(lambda: _write_original_control_receipt(model_transaction, path, payload))
    if payload.get("state") == "executing":
        bind_gateway_http_effect_reference(GatewayHTTPEffectReference(
            "control", payload["operation_id"], "gateway_control_status_reconcile"))


# S1-4：首次 POST 等待收敛时给回执落盘与 HTTP 应答留出的余量（秒）。
_STOP_RESPONSE_MARGIN_SECONDS = 1.0
# S1-4：后台收敛车道推进一条停止义务时，锁等待共用的期限（秒）。
_STOP_LANE_STEP_SECONDS = 10.0


def _stop_receipt_write(paths, receipt, owner_management_source):
    _write_control_operation_json(gateway_control_operation_path(paths, receipt.operation_id), receipt.to_dict(),
        **({} if owner_management_source is None else {"owner_management_source": owner_management_source}))


# LLM: 首次受理：先只读冻结候选目标，随 executing 一起落盘并登记停止义务，之后才执行停止副作用，全程装着冻结过滤器。
#   锁期限到原样上抛（回执保持 executing，由车道或同 ID 重试按冻结清单重跑）；其他异常同样保留 executing 交给车道，
#   不再永久写成 terminal_unknown；排队取消已提交但车道清理待确认，沿原 unknown 合同。
# 函数用途: 执行一次 stop 的首次受理，并在 HTTP 期限内等待收敛。
def _execute_first_stop_locked(agent, paths, receipt, command, scope, *, owner_management_source=None):
    from .stop_convergence import (
        STOP_FIRST_CONVERGENCE_WAIT_SECONDS,
        acted_lists,
        freeze_stop_manifest,
        note_stop_obligation,
        publish_stop_manifest,
        settle_stop_obligation,
        stop_targets_scope,
    )

    # 首次准备草案只附加目标；展示线程随 executing 发布，保留原 prepared 的逐字段见证。
    execution_receipt = _with_control_conversation_thread(agent, receipt, scope)
    effect_scope = _receipt_scope(receipt, scope.event_hub)
    wait_until = time.monotonic() + _first_stop_wait_seconds(STOP_FIRST_CONVERGENCE_WAIT_SECONDS)
    fence = command.operation != "interrupt" and not effect_scope.metadata.get("target_control_message_id")
    manifest = receipt.stop_manifest or freeze_stop_manifest(agent, paths, effect_scope, prepare_fence=fence)
    if fence:
        if (manifest.get("stop_attempts") or manifest.get("stop_requests")) and receipt.stop_manifest is None:
            _stop_receipt_write(paths, replace(receipt, stop_manifest=manifest), owner_management_source)
        manifest = publish_stop_manifest(agent, paths, effect_scope, manifest, receipt.operation_id, deadline=wait_until)
    executing = replace(execution_receipt, state="executing", stop_manifest=manifest, updated_at=time.time())
    _stop_receipt_write(paths, executing, owner_management_source)
    note_stop_obligation(paths, executing.operation_id)
    with stop_targets_scope(manifest) as targets:
        try:
            result = execute_gateway_conversation_control(agent, paths, command, effect_scope)
        except GatewayLockDeadlineExpired:
            raise
        except QueuedStopCleanupPending as exc:
            error = runtime_error_report(exc, context="gateway.control_operation.execute")
            error.update(error_code=exc.error_code, effect_outcome="committed")
            uncertain = replace(executing, state="terminal_unknown", error=error, updated_at=time.time())
            _stop_receipt_write(paths, uncertain, owner_management_source)
            settle_stop_obligation(paths, executing.operation_id)
            return uncertain
        except Exception as exc:  # noqa: BLE001 - 部分停止效果由车道按冻结清单重跑收敛
            from .logging import _report_gateway_side_effect_error

            _report_gateway_side_effect_error("execute_gateway_stop", executing.operation_id, exc)
            return executing
    # 有选中的目标没能计入 acted 时清单记 acted_partial：退出证明覆盖不到它们，回执不能收为 completed。
    acted = replace(executing, stop_manifest={**manifest, "acted": acted_lists(targets),
                                              **({"acted_partial": True} if targets.partial else {})})
    return _converge_stop_locked(agent, paths, acted, result.to_dict(),
                                 wait_seconds=max(0.0, wait_until - time.monotonic()),
                                 first=True, owner_management_source=owner_management_source)


def _first_stop_wait_seconds(limit: float) -> float:
    from .io import gateway_request_remaining_seconds

    remaining = gateway_request_remaining_seconds()
    return limit if remaining is None else max(0.0, min(limit, remaining - _STOP_RESPONSE_MARGIN_SECONDS))


# LLM: 同 ID 重试与后台车道共用：只推进冻结目标。acted 未知（首次执行中途结束）时在冻结过滤器下重跑原停止逻辑，
#   已停目标按耐久证据计入；期限已过则不再重跑，证据之外的部分如实留作未知。acted 已知时只补发进程内中断名。
#   physical_exit_unconfirmed 只复核证明，全部成立才升级；旧回执没有清单时只核验已知的精确回合并收为未确认。
# 函数用途: 推进一条进行中的 stop 回执，返回推进后的回执。
def _continue_stop_operation_locked(agent, paths, receipt, *, owner_management_source=None):
    from .stop_convergence import (
        STOP_CONVERGENCE_DEADLINE_SECONDS,
        acted_lists,
        count_stop_outcome,
        evaluate_stop_proofs,
        evidence_stop_targets,
        merge_acted,
        redeliver_stop_interrupts,
        refresh_stop_runner_freeze,
        settle_marked_queued_stops,
        stop_targets_scope,
    )

    manifest = receipt.stop_manifest
    if manifest is None:
        if receipt.state != "executing":
            return receipt
        unconfirmed = _legacy_stop_unconfirmed(paths, receipt)
        _stop_receipt_write(paths, unconfirmed, owner_management_source)
        count_stop_outcome("legacy_physical_exit_unconfirmed")
        return unconfirmed
    scope = _receipt_scope(receipt)
    advanced = manifest
    if manifest.get("pending_database_fence"):
        from .stop_convergence import publish_stop_manifest

        advanced = publish_stop_manifest(agent, paths, scope, manifest, receipt.operation_id)
    if advanced.get("pending_runner_freeze") and (advanced is manifest or not advanced["frozen_at"]):
        advanced = refresh_stop_runner_freeze(agent, scope, advanced)
    changed = advanced != manifest
    if changed:
        manifest = advanced
        receipt = replace(receipt, stop_manifest=manifest)
        if receipt.state != "physical_exit_unconfirmed":
            _stop_receipt_write(paths, receipt, owner_management_source)
    if receipt.state == "physical_exit_unconfirmed":
        settle_marked_queued_stops(agent, paths, scope, manifest)
        convergence = evaluate_stop_proofs(agent, paths, scope, manifest)
        if not (convergence["converged"] and _stop_manifest_exact(manifest)):
            if changed:
                # 库栅栏可能已提交而子代证据过期；同次写入新的清单和准确的未决事项。
                result = _stop_convergence_result(manifest, receipt.result, convergence, receipt.state)
                receipt = replace(receipt, result=result, updated_at=time.time())
                _stop_receipt_write(paths, receipt, owner_management_source)
            return receipt
        return _converge_stop_locked(agent, paths, receipt, receipt.result, wait_seconds=0.0, first=False,
                                     owner_management_source=owner_management_source)
    first = receipt.state == "executing"
    result = dict(receipt.result)
    if manifest["acted"] is None:
        acted = evidence_stop_targets(agent, paths, scope, manifest)
        redrive = time.time() < _stop_deadline_origin(manifest) + STOP_CONVERGENCE_DEADLINE_SECONDS
        outcome = None
        partial = not redrive
        if redrive:
            command = parse_conversation_control(receipt.command_text, reject_unknown_slash=True)
            try:
                with stop_targets_scope(manifest) as targets:
                    outcome = execute_gateway_conversation_control(agent, paths, command, scope).to_dict()
            except GatewayLockDeadlineExpired:
                raise
            except Exception as exc:  # noqa: BLE001 - 重跑失败保留 executing，下一次车道或重试再推进
                from .logging import _report_gateway_side_effect_error

                _report_gateway_side_effect_error("redrive_gateway_stop", receipt.operation_id, exc)
                return receipt
            acted = merge_acted(acted_lists(targets), acted)
            partial = targets.partial
            count_stop_outcome("redriven")
        result = _redriven_stop_result(receipt, outcome, acted)
        manifest = {**manifest, "acted": acted, **({"acted_partial": True} if partial else {})}
        receipt = replace(receipt, stop_manifest=manifest)
    else:
        redeliver_stop_interrupts(paths, manifest)
    return _converge_stop_locked(agent, paths, receipt, result, wait_seconds=0.0, first=first,
                                 owner_management_source=owner_management_source)


def _stop_deadline_origin(manifest) -> float:
    return float(manifest.get("stop_started_at", manifest["frozen_at"]))


def _stop_needs_drive(receipt) -> bool:
    if receipt.state == "physical_exit_unconfirmed":
        from .stop_convergence import stop_runner_freeze_expired

        manifest = receipt.stop_manifest or {}
        return bool(manifest.get("pending_database_fence") or
                    manifest.get("pending_runner_freeze") and not stop_runner_freeze_expired(manifest))
    return receipt.state in _STOP_IN_PROGRESS_STATES


def _stop_manifest_exact(manifest) -> bool:
    return manifest["complete"] and not manifest.get("pending_runner_freeze") and not manifest.get("acted_partial")


def _redriven_stop_result(receipt, outcome, acted):
    from .stop_convergence import STOP_TARGET_KINDS

    total = sum(len(acted[kind]) for kind in STOP_TARGET_KINDS)
    if outcome is not None and (outcome.get("ok") or not total):
        return outcome
    return {"kind": "stop", "ok": bool(total), "request_id": receipt.expected_turn_id,
            "message": f"已停止首次受理时冻结的 {total} 个目标。" if total else "首次受理时冻结的目标已不在运行。",
            "delivery_status": "accepted" if total else "", "details": {"redriven": outcome is not None}}


# LLM: 首次 POST 在 HTTP 期限内按固定间隔复查四项证明；车道与重试只查一次。收敛、期限到或清单不完整决定状态，
#   回执没有实质变化时不重写；离开 executing 的那一次写入才发命令完成事件，非进行中状态即结清停止义务。
#   这段等待只为省调用方一次 GET：本 HTTP 车道有其它请求排队时立即让出 worker，回执按进行中交后台车道收敛。
# 函数用途: 按退出证明把 stop 回执收为 completed、stop_convergence_pending 或 physical_exit_unconfirmed。
def _converge_stop_locked(agent, paths, receipt, result, *, wait_seconds, first, owner_management_source=None):
    from .http_lanes import http_lane_queued_requests
    from .stop_convergence import (
        STOP_CONVERGENCE_POLL_SECONDS,
        count_stop_outcome,
        evaluate_stop_proofs,
        settle_stop_obligation,
    )

    manifest = receipt.stop_manifest
    scope = _receipt_scope(receipt)
    # 原车道必须拿到本控制锁才能补采；在首个 POST 内反复核读同一待补快照没有进展。
    if manifest.get("pending_runner_freeze"):
        wait_seconds = 0.0
    until = time.monotonic() + max(0.0, wait_seconds)
    convergence = _settle_and_evaluate_stop(agent, paths, scope, manifest)
    yielded = False
    while not convergence["converged"] and time.monotonic() + STOP_CONVERGENCE_POLL_SECONDS <= until:
        if http_lane_queued_requests():
            yielded = True
            break
        time.sleep(STOP_CONVERGENCE_POLL_SECONDS)
        convergence = evaluate_stop_proofs(agent, paths, scope, manifest)
    if yielded:
        count_stop_outcome("first_wait_yielded")
    state = _stop_convergence_state(manifest, convergence)
    updated = replace(receipt, state=state, result=_stop_convergence_result(manifest, result, convergence, state),
                      error={}, updated_at=time.time())
    if not first and (updated.state, updated.result, updated.stop_manifest) == (
            receipt.state, receipt.result, receipt.stop_manifest):
        return receipt
    _stop_receipt_write(paths, updated, owner_management_source)
    if not _stop_needs_drive(updated):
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
    except GatewayLockDeadlineExpired:
        raise
    except Exception:
        if time.time() < _stop_deadline_origin(manifest) + STOP_CONVERGENCE_DEADLINE_SECONDS:
            raise
        count_stop_outcome("proofs_unavailable")
        return unproven_stop_convergence(manifest)


def _stop_convergence_state(manifest, convergence) -> str:
    from .stop_convergence import STOP_CONVERGENCE_DEADLINE_SECONDS

    if convergence["converged"]:
        return "completed" if _stop_manifest_exact(manifest) else "physical_exit_unconfirmed"
    if time.time() >= _stop_deadline_origin(manifest) + STOP_CONVERGENCE_DEADLINE_SECONDS:
        return "physical_exit_unconfirmed"
    return "stop_convergence_pending"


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
                             message="停止已完成：延后重做的子代理停止步骤已补齐，本次停止的目标均已确认退出。")
        elif (not redone and not projected.get("error_code") and details.get("pending_identity_checks")
              and any((manifest.get("acted") or {}).values())):
            projected.update(ok=True, delivery_status="accepted", message="本次停止的目标均已确认退出。")
        if projected.get("ok") and not projected.get("error_code") and (not redone or redo_proven):
            if "partial" in details:
                details["partial"] = False
            if "pending_identity_checks" in details:
                details["pending_identity_checks"] = 0
        return projected
    details["stop_message"] = base
    details["partial"] = True
    lead = f"{base}\n" if base else ""
    if state == "stop_convergence_pending":
        projected["message"] = f"{lead}停止已送达，正在确认目标全部退出；可用同一 operation_id 查询进度。"
        return projected
    count = convergence["pending_count"]
    reason = f"仍有 {count} 项退出未能在期限内确认" if count else "首次受理时的目标清单不完整，未知部分无法确认"
    projected["message"] = f"{lead}{reason}；系统不会自动重复停止，请用 /status 核实。"
    if projected.get("error_code"):
        details["stop_error_code"] = projected["error_code"]
    projected["error_code"] = "STOP_PHYSICAL_EXIT_UNCONFIRMED"
    if convergence["proofs"]["cancel_delivered"] and not projected.get("delivery_status"):
        projected["delivery_status"] = "accepted"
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
    return replace(receipt, state=state, stop_manifest=manifest, error={},
                   result=_stop_convergence_result(manifest, base, convergence, state))


# LLM: 旧回执没有冻结清单，不能补签目标；只核验它记下的精确回合，其余部分如实保持未确认。GET 只投影它，不写回。
# 函数用途: 为没有冻结清单的旧 executing stop 回执构造 physical_exit_unconfirmed 回执。
def _legacy_stop_unconfirmed(paths, receipt):
    from .stop_convergence import request_missing_proofs

    known = ([{"kind": "request", "id": receipt.expected_turn_id,
               "missing": request_missing_proofs(paths, receipt.expected_turn_id)}]
             if receipt.expected_turn_id else [])
    result = {
        "kind": "stop", "ok": False, "request_id": receipt.expected_turn_id, "delivery_status": "unknown",
        "message": "上一次停止尝试中途结束；这条旧回执没有冻结目标清单，无法证明全部目标已退出。"
                   "系统不会自动重复停止，请用 /status 核实。",
        "error_code": "STOP_PHYSICAL_EXIT_UNCONFIRMED",
        "details": {"convergence": {"state": "physical_exit_unconfirmed", "manifest_complete": False,
                                    "known_targets": known}},
    }
    return replace(receipt, state="physical_exit_unconfirmed", result=result, error={}, updated_at=time.time())


# LLM: 后台收敛车道：只取已到期的有界一页停止义务；回执锁正忙或未收敛就按退避推迟，回执已不再进行中（或不归本账
#   负责：没有清单、已分派、非 stop）就结清义务。锁等待共用一个步内期限，车道线程不会无界阻塞。
#   推进抛错（含读不出的回执：EMFILE 等瞬时错误同样表现为读失败，不能一次就判坏）按连续失败计数，每段连续失败只报
#   首次；收敛期限过后连续失败到上限即放弃该义务并报一次。回执仍进行中时 GET 与回执保留扫描会补登记，本进程放弃过的
#   义务除外（不会"放弃→补登记"无界循环）。
# 函数用途: 推进一页到期的停止义务，返回距下一条到期义务的秒数（账空时 None）。
def drain_stop_obligations(agent, paths) -> float | None:
    from .io import gateway_request_deadline_scope
    from .logging import _report_gateway_side_effect_error
    from .stop_convergence import (
        abandon_stop_obligation,
        count_stop_outcome,
        defer_stop_obligation,
        due_stop_obligations,
        next_stop_obligation_seconds,
        settle_stop_obligation,
    )

    page, _wait = due_stop_obligations(paths)
    for operation_id in page:
        error = None
        try:
            with gateway_request_deadline_scope(_STOP_LANE_STEP_SECONDS):
                settled = _advance_stop_obligation(agent, paths, operation_id)
        except GatewayLockDeadlineExpired:
            settled = False
        except Exception as exc:  # noqa: BLE001 - 单条失败只推迟，不影响其他义务
            error, settled = exc, False
        if settled:
            settle_stop_obligation(paths, operation_id)
            continue
        failures, abandon = defer_stop_obligation(paths, operation_id, failed=error is not None)
        if failures == 1:
            _report_gateway_side_effect_error("drain_stop_obligation", operation_id, error)
        if abandon:
            abandon_stop_obligation(paths, operation_id)
            count_stop_outcome("obligation_abandoned")
            _report_gateway_side_effect_error("abandon_stop_obligation", operation_id, error)
    return next_stop_obligation_seconds(paths)


def _advance_stop_obligation(agent, paths, operation_id) -> bool:
    from .multiprocess_local_control import local_control_operation_scope

    try:
        observed = read_gateway_control_operation(paths, operation_id)
    except ValueError:
        return True
    if (observed is None or observed.command_kind != "stop" or observed.dispatch is not None
            or observed.stop_manifest is None or not _stop_needs_drive(observed)):
        return True
    with try_gateway_control_operation_transition(paths, operation_id) as acquired:
        if not acquired:
            return False
        with local_control_operation_scope(agent, paths, observed) as source:
            receipt = read_gateway_control_operation(paths, operation_id)
            if receipt is None or receipt.stop_manifest is None or not _stop_needs_drive(receipt):
                return True
            updated = _continue_stop_operation_locked(agent, paths, receipt,
                **({} if source is None else {"owner_management_source": source}))
            if updated.state == "physical_exit_unconfirmed" and updated.stop_manifest.get("pending_database_fence"):
                # 超过收敛期限的持续写锁也沿原车道的有界失败退避，保留回执供准确重试。
                code = updated.stop_manifest["fence_errors"]["database_publish"]
                raise TimeoutError(f"database fence remains pending: {code}")
            return not _stop_needs_drive(updated)


# LLM: v2（tref2）：命令事件要用权威会话线程（与工具事件同源）。新执行的回执在写盘前按冻结的渠道
#   身份只读解析一次；解析不到（新绑定/多 owner 未挂载）留空，绝不影响控制命令本身。
#   已存在的回执（重放/对账路径）不经过这里，不回填旧行。
# 函数用途: 给新执行的回执补上本回合会话线程 id；已有值或解析失败时原样返回。
def _with_control_conversation_thread(
    agent: object, receipt: GatewayControlOperationReceipt, scope: GatewayControlScope
) -> GatewayControlOperationReceipt:
    if receipt.conversation_thread_id:
        return receipt
    if isinstance(receipt.dispatch, dict) and "execution" in receipt.dispatch:
        from .execution_target import GatewayExecutionTarget

        target = GatewayExecutionTarget.from_dict(receipt.dispatch["execution"])
        if target is not None:
            return replace(receipt, conversation_thread_id=target.thread_id)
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


# LLM: 查询不重放控制副作用；正count原local来源仅包住现有回执对账写，Count0仍原链，源失效返回原观察。
# 函数用途: 查询并对账一条控制操作，不重新执行停止、压缩或持续任务。
def reconcile_gateway_control_operation(
    agent: object,
    paths: GatewayPaths,
    operation_id: str,
) -> GatewayControlOperationReceipt | None:
    observed = read_gateway_control_operation(paths, operation_id)
    if observed is None:
        return None
    from .multiprocess_control_forward import read_remote_control_status
    from .multiprocess_local_control import (
        LocalControlCoordinatorUnavailable,
        local_control_operation_scope,
    )

    forwarded = read_remote_control_status(paths, observed, agent=agent)
    if forwarded is not None:
        return forwarded
    with try_gateway_control_operation_transition(paths, operation_id) as acquired:
        if not acquired:
            return observed
        try:
            with local_control_operation_scope(agent, paths, observed) as source:
                return _reconcile_local_control_operation_locked(agent, paths, operation_id,
                    **({} if source is None else {'owner_management_source': source}))
        except LocalControlCoordinatorUnavailable:
            return observed


# LLM: 原op锁私卡先读原permission实际callee；变化才将expected/actual updated送固定本机对账叶，Count0原写，GET不重投输入或业务。
# 函数用途: 结算本机旧executing及插话回执；每次原状态更新保持完整来源和原件检查。
def _reconcile_local_control_operation_locked(agent, paths, operation_id, *, owner_management_source=None):
    receipt = read_gateway_control_operation(paths, operation_id)
    if receipt is None:
        return None
    if receipt.private_approval is not None:
        from .private_approval_control import reconcile_private_approval_locked
        updated = reconcile_private_approval_locked(paths, receipt, agent=agent)
        if updated != receipt:
            if owner_management_source is None:
                _write_control_operation_json(gateway_control_operation_path(paths, operation_id), updated.to_dict())
            else:
                from .multiprocess_local_control import (
                    _commit_original_private_approval_reconciliation,
                )
                _commit_original_private_approval_reconciliation(owner_management_source, receipt, updated)
        return updated
    if receipt.command_kind == "stop":
        # S1-4：stop 的 GET 只读。没有冻结清单的旧 executing 回执只投影为 physical_exit_unconfirmed，不写回；
        #   带清单的进行中回执由后台收敛车道或同 ID 重试推进。
        if receipt.state == "executing" and receipt.stop_manifest is None:
            return _legacy_stop_unconfirmed(paths, receipt)
        if (receipt.stop_manifest is not None and receipt.dispatch is None
                and _stop_needs_drive(receipt)):
            from .stop_convergence import restore_stop_obligation, stop_runner_freeze_expired

            # 已过补采期限的单独 runner 缺口只能只读投影；库栅栏沿原义务继续补交。
            if receipt.stop_manifest.get("pending_database_fence") or not stop_runner_freeze_expired(receipt.stop_manifest):
                restore_stop_obligation(paths, operation_id, noted_at=_stop_deadline_origin(receipt.stop_manifest))
            return _past_deadline_stop_projection(agent, paths, receipt)
        return receipt
    if receipt.state == "executing":
        receipt = replace(
            receipt,
            state="terminal_unknown",
            error={
                "error_code": "CONTROL_OPERATION_INTERRUPTED",
                "message": "the prior control attempt crossed an unknown side-effect boundary",
            },
            updated_at=time.time(),
        )
        _write_control_operation_json(gateway_control_operation_path(paths, operation_id), receipt.to_dict(),
            **({} if owner_management_source is None else {'owner_management_source': owner_management_source}))
    return _reconcile_control_operation_locked(agent, paths, receipt,
        **({} if owner_management_source is None else {"owner_management_source": owner_management_source}))


# LLM: Reads distinguish an absent row from an empty/corrupt row and validate the filename anchor.
# 函数用途: 读取并校验一条控制操作回执，不存在时返回 None。
# LLM: C模型状态显式read_only=True只读原原子发布JSON，不创建.lock/修账；默认False保Count0原gateway reader，schema/ID校验仍共用。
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


# LLM: HTTP/TUI/adapter共用此投影；operation_id仍是独立轮询身份，request_id只标目标回合。
#   仅completed非steer完整结果未声明投递状态时补accepted（可回送，不等于业务ok或provider已sent）；显式值/未知不改。
# 函数用途: 投影原控制回执并闭合同步领域结果的运输语义，不改原账本、领域成功或发送门。
def gateway_control_operation_status_payload(
    receipt: GatewayControlOperationReceipt,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "operation_id": receipt.operation_id,
        "receipt_id": receipt.operation_id,
        "control_state": receipt.state,
        "status": "control",
        "disposition": "system_command",
    }
    if receipt.result:
        payload.update(
            {
                key: receipt.result[key]
                for key in _CONTROL_RESULT_PROJECTION_FIELDS
                if key in receipt.result
            }
        )
        if (receipt.state == "completed" and receipt.command_kind != "steer"
                and "delivery_status" not in receipt.result):
            payload["delivery_status"] = "accepted"
    elif receipt.state in {"prepared", "claimed", "executing"}:
        payload.update(
            {
                "kind": receipt.command_kind,
                "ok": True,
                "message": "控制操作正在处理；客户端可使用同一 operation_id 查询进度。",
                "request_id": receipt.expected_turn_id,
                "delivery_status": "unknown",
            }
        )
    elif receipt.error.get("error_code") == QueuedStopCleanupPending.error_code:
        payload.update({
            "ok": False,
            "message": str(receipt.error.get("message") or "排队取消已提交，原车道清理待确认。请刷新原回合状态。"),
            "request_id": receipt.expected_turn_id,
            "delivery_status": "unknown",
            "error_code": QueuedStopCleanupPending.error_code,
            "details": {"effect_outcome": "committed", "cleanup_pending": True},
        })
    else:
        payload.update(
            {
                "kind": receipt.command_kind,
                "ok": False,
                "message": "控制操作的最终结果无法确认；系统不会自动重复执行。",
                "request_id": receipt.expected_turn_id,
                "delivery_status": "unknown",
                "error_code": "CONTROL_OPERATION_DELIVERY_UNKNOWN",
            }
        )
    payload["operation_id"] = receipt.operation_id
    payload["receipt_id"] = receipt.operation_id
    payload["control_state"] = receipt.state
    payload["kind"] = receipt.command_kind
    payload["status"] = "control"
    payload["disposition"] = "system_command"
    if receipt.command_kind == "status" and isinstance(payload.get("task_status"), dict):
        payload["task_status"] = {"background_roots": [], **payload["task_status"]}
    return payload


# LLM: 原op锁内唯一callee非None结果与expected receipt送固定本机对账叶；三投递态保持，Count0原直接写，不创建guidance或发新权。
# 函数用途: 用已有插话回执刷新投递结果，其他命令保持原终态，不重做控制副作用。
def _reconcile_control_operation_locked(
    agent: object,
    paths: GatewayPaths,
    receipt: GatewayControlOperationReceipt,
    *, owner_management_source=None,
) -> GatewayControlOperationReceipt:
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
    if owner_management_source is not None:
        from .multiprocess_local_control import _commit_original_steer_reconciliation
        return _commit_original_steer_reconciliation(owner_management_source, receipt, result)
    updated = replace(
        receipt,
        state="completed",
        result=result.to_dict(),
        error={},
        updated_at=time.time(),
    )
    _write_control_operation_json(gateway_control_operation_path(paths, receipt.operation_id), updated.to_dict())
    return updated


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
    model_transaction=None,
) -> GatewayControlOperationReceipt:
    existing = read_gateway_control_operation(paths, operation_id)
    if existing is not None:
        if not control_input_matches_receipt(existing, scope,
                _secret_bound_digest_text(operation_input.command_text, operation_input.secret_command_sha256),
                operation_input.input_digest):
            raise GatewayControlOperationConflict(
                "gateway control message id was reused with different input"
            )
        return existing
    digest = operation_input.input_digest
    if _control_input_version(scope) == 6:
        from ..user_space.owner_resolver import home_paths_with_owner, resolve_owner_home
        from .owner_conversation_store import owner_conversation_store

        base = agent.home_paths
        home = home_paths_with_owner(base, resolve_owner_home(base.root, scope.resolved_owner))
        store = owner_conversation_store(agent, home, initialize=False)
        scope = freeze_turn_stop_scope(store, scope)
        digest = _control_operation_input_digest(scope, operation_input.command_text, version=6)
    receipt = _new_control_operation_receipt(scope, command.kind, operation_input.command_text,
        operation_id, digest, secret_command_sha256=operation_input.secret_command_sha256)
    _validate_control_operation_receipt(receipt)
    if model_transaction is not None:
        _write_control_operation_json(gateway_control_operation_path(paths, operation_id), receipt.to_dict(), model_transaction=model_transaction)
        return receipt
    from .multiprocess_control_forward import prepare_remote_control
    from .multiprocess_local_control import local_control_operation_scope

    # 目标和路由随首次prepared一起写入，重试不得补选未来任务。
    forwarded = prepare_remote_control(agent, paths, receipt, fresh=True)
    if forwarded is not None:
        return forwarded
    with local_control_operation_scope(agent, paths, receipt) as source:
        if source is None:
            _write_control_operation_json(gateway_control_operation_path(paths, operation_id), receipt.to_dict())
        else:
            _write_control_operation_json(gateway_control_operation_path(paths, operation_id), receipt.to_dict(),
                                          owner_management_source=source)
    return receipt


# LLM: 普通命令/私卡仍用原版本，密码命令只加原文哈希以重算输入；任何字段都不能从JSON恢复执行源。
# 函数用途: 创建唯一原控制回执的规范初值，旧slash调用不携新字段。
def _new_control_operation_receipt(scope, command_kind, command_text, operation_id, input_digest, *, private_approval=None, secret_command_sha256=""):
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
        updated_at=time.time(),
    )


def freeze_turn_stop_scope(store, scope):
    return replace(scope, metadata={**scope.metadata, "target_thread_ids": resolve_turn_stop_targets(store, scope)})


# LLM: 只有本次真实cold/ready HTTP固定producer可调用；op T在Root外只try，既存同ID全状态只读，不进本地reconcile/effect或重新挑目标。
# 函数用途: 复用原identity、builder和codec为C准备一次远端控制，忙时保原事实。
def prepare_coordinator_control_operation(source):
    from .coordinator_control_transport import _CoordinatorControlTransport
    from .multiprocess_control_forward import read_control_operation_raw
    from .multiprocess_global_write import GlobalWriteError

    if type(source) is not _CoordinatorControlTransport:
        raise GlobalWriteError('control_http_source_required', 'control_transport')
    source.require_current()
    bind_gateway_http_effect_reference(GatewayHTTPEffectReference('control', source.operation_id))
    with try_gateway_control_operation_transition(source.paths, source.operation_id) as acquired:
        raw = read_control_operation_raw(source.paths, source.operation_id, deadline=source.deadline)
        existing = _coordinator_control_receipt(source, raw)
        if existing is not None:
            return existing
        if not acquired:
            raise GlobalWriteError('control_operation_busy', 'control_transport')
        receipt = source.prepare_receipt()
        _validate_control_operation_receipt(receipt)
        committed = source.publish(receipt, raw)
        bind_gateway_http_effect_reference(GatewayHTTPEffectReference(
            "control", committed.operation_id, "gateway_control_dispatch"))
        return committed


# LLM: 原完整raw只由固定原路径读取；不可读/非法/身份不符必须拒绝，不能默认{}修复或丢未知字段后回写。
# 函数用途: 沿原严格codec读取固定HTTP运输看到的既存回执，同ID输入冲突仍报原冲突。
def _coordinator_control_receipt(source, raw):
    source.require_current()
    if raw is None:
        return None
    try:
        payload = json.loads(raw)
    except (ValueError, UnicodeError) as error:
        raise DataCorruptionError('gateway control operation receipt is unreadable') from error
    receipt = GatewayControlOperationReceipt.from_dict(payload)
    if receipt.operation_id != source.operation_id:
        raise DataCorruptionError('gateway control operation id does not match its path')
    if not control_input_matches_receipt(receipt, source.scope, source.command_text, source.input_digest):
        raise GatewayControlOperationConflict('gateway control message id was reused with different input')
    return receipt


# LLM: 从已校验回执恢复首次身份、目录和目标，供执行及只读对账；当前 HTTP 输入不能重定向旧操作。
#   event_hub 是只读展示依赖、不落盘，恢复时从本次调用传进来（缺省 None→展示“暂无记录”）。
# 函数用途: 投影原控制作用域或已验证分派目标，保留v4空目标存在性，不从JSON恢复封印。
def _receipt_scope(
    receipt: GatewayControlOperationReceipt, event_hub: object | None = None, *, dispatched_execution: bool = False
) -> GatewayControlScope:
    execution = receipt.expected_execution
    if dispatched_execution and isinstance(receipt.dispatch, dict) and "execution" in receipt.dispatch:
        execution = receipt.dispatch["execution"]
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
# 函数用途: 核对原身份摘要与分派/认领完整性；私卡v5完整签入点击输入，不恢复执行身份。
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
    if receipt.state in {"prepared", "claimed", "executing"} and (receipt.result or receipt.error):
        raise DataCorruptionError("unfinished gateway control operation has terminal fields")
    if receipt.dispatch is not None:
        from .multiprocess_control_forward import validate_control_dispatch

        validate_control_dispatch(receipt)
    elif receipt.state == "claimed":
        raise DataCorruptionError("claimed gateway control operation lacks dispatch")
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
        validate_stop_manifest(receipt.stop_manifest)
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
