# LLM: Gateway 审批桥保持原文件与精确 binding；原请求有绝对截止，取消优先；插件禁自主批准，无人交互在发布前明确拒绝。
# 模块用途: 接收有界精确确认，到期拒绝和原决定回收，防止 consumer 续租使任务永久等待。

from __future__ import annotations

import hashlib
import json
import math
import os
import random
import re
import stat
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from pathlib import Path

from ..common.bounded_walk import directory_page
from ..common.json_io import (
    decode_json_document,
    read_json_object_report,
    write_private_json_file_atomic_no_newline_unlocked,
)
from ..common.nofollow_fs import (
    NoFollowPathError,
    _read_snapshot_leaf,
    _supports_dir_fd,
    open_directory_beneath,
    read_bytes_beneath,
    read_tail_snapshot_beneath,
)
from ..common.opaque_id import is_opaque_id
from ..contracts.tool_approval import (
    ToolApprovalDecision,
    ToolApprovalRequest,
    ToolApprovalWaitOptions,
    approval_deadline,
    plugin_gate_required,
)
from .io import (
    _mark_gateway_request_started,
    locked_file_transition,
    try_existing_file_transition_at,
    try_locked_file_transition,
)
from .paths import gateway_chunk_path_candidates
from .request_event_hub import publish_request_wake, subscribe_request_wake

# 每次触达各审批根目录允许推进的目录项数。
_APPROVAL_SWEEP_MAX_ENTRIES = 16
# 进程内同时保留的审批根目录续点数。
_APPROVAL_SWEEP_MAX_CURSOR_COUNT = 8
# 从旧审批事件日志末尾核对原请求截止点时的读取上限。
_APPROVAL_LEGACY_CHUNK_TAIL_BYTES = 65536
# 回收扫描读取单份审批回执时的字节上限。
_APPROVAL_RECEIPT_BYTES = 4 * 1024 * 1024
_APPROVAL_BUCKET = re.compile(r"[0-9a-f]{24}")
_COMMAND_OWNER_BUCKET = re.compile(r"[0-9a-f]{64}")
_APPROVAL_LEAF = re.compile(r"[0-9a-f]{24}\.json(?:\.lock)?")
_SWEEP_LOCK = threading.Lock()
_SWEEP_CURSORS: OrderedDict[Path, list[tuple[tuple[str, ...], dict]]] = OrderedDict()


def _remove_empty_approval_directory(bucket: Path) -> None:
    try:
        bucket.rmdir()
    except OSError:
        # 同桶的新审批可以已创建其原转换锁；rmdir 只删除真正的空目录。
        pass


def _retire_windows_approval_lock(target: Path) -> None:
    # CRT 的原锁句柄不共享删除，Windows 会拒绝删除任何持锁方或排队方打开的文件。
    lock_path = target.with_suffix(".json.lock")
    try:
        info = lock_path.lstat()
        if stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and not os.path.lexists(target):
            lock_path.unlink()
    except OSError:
        # 共享冲突留待后续维护片重试。
        pass


@contextmanager
def _approval_transition(target: Path):
    # 清理与创建撞在父目录 FD 打开之后时，只重试取锁，绝不重试临界区正文。
    retire = False

    def request_retirement() -> None:
        nonlocal retire
        retire = True

    try:
        with ExitStack() as locks:
            try:
                locks.enter_context(locked_file_transition(target))
            except FileNotFoundError:
                locks.enter_context(locked_file_transition(target))
            try:
                yield request_retirement
            finally:
                if retire and os.name != "nt":
                    # 原锁仍在手里。删除锁后不能再访问本叶的业务数据。
                    try:
                        target.with_suffix(".json.lock").unlink(missing_ok=True)
                    except OSError:
                        pass
    finally:
        if retire:
            if os.name == "nt":
                _retire_windows_approval_lock(target)
            _remove_empty_approval_directory(target.parent)


def _approval_sweep_descend(name: str, depth: int, *, command_root: bool) -> bool:
    if not command_root:
        return depth == 0 and _APPROVAL_BUCKET.fullmatch(name) is not None
    if depth == 0:
        return _COMMAND_OWNER_BUCKET.fullmatch(name) is not None
    if depth == 1:
        return is_opaque_id(name, kind="host_command_request")
    if depth == 2:
        return name == ".approvals"
    return depth == 3 and _APPROVAL_BUCKET.fullmatch(name) is not None


def _approval_sweep_page(root: Path, *, command_root: bool = False) -> list[Path]:
    if not _SWEEP_LOCK.acquire(blocking=False):
        return []
    try:
        stack = _SWEEP_CURSORS.pop(root, None) or [((), {})]
        targets = []
        for _ in range(_APPROVAL_SWEEP_MAX_ENTRIES):
            if not stack:
                break
            parts, cursor = stack[-1]
            try:
                names, cursor, complete = directory_page(root, parts, cursor, 1, require_dir_fd=False)
            except OSError:
                stack.pop()
                continue
            if complete:
                stack.pop()
                if parts:
                    _remove_empty_approval_directory(root.joinpath(*parts))
                continue
            stack[-1] = parts, cursor
            for name in names:
                if _approval_sweep_descend(name, len(parts), command_root=command_root):
                    stack.append(((*parts, name), {}))
                elif len(parts) == (4 if command_root else 1) and _APPROVAL_LEAF.fullmatch(name):
                    targets.append(root.joinpath(*parts, name.removesuffix(".lock")))
        if stack:
            _SWEEP_CURSORS[root] = stack
            if len(_SWEEP_CURSORS) > _APPROVAL_SWEEP_MAX_CURSOR_COUNT:
                _SWEEP_CURSORS.popitem(last=False)
        return list(dict.fromkeys(targets))
    finally:
        _SWEEP_LOCK.release()


def _legacy_approval_deadline(target: Path, receipt: Mapping[str, object]) -> float | None:
    from .progress_reader import snapshot_inmem_chunk_for_path

    request_id = receipt.get("request_id")
    if not isinstance(request_id, str) or Path(request_id).name != request_id or "\\" in request_id:
        return None
    chunk = target.parent.parent.parent / f"{request_id}.chunks.jsonl"
    inmem = snapshot_inmem_chunk_for_path(chunk)
    if inmem is not None:
        body = inmem[0]
        tail = body[max(0, len(body) - _APPROVAL_LEGACY_CHUNK_TAIL_BYTES):]
        inmem_lines = tail.splitlines()
        if len(body) > len(tail):
            inmem_lines = inmem_lines[1:]
        for line in reversed(inmem_lines):
            try:
                event = json.loads(line)
                if not isinstance(event, dict) or event.get("kind") != "permission_requested":
                    continue
                value = event.get("permission")
                if not isinstance(value, dict) or "requested_at" not in value:
                    continue
                request = ToolApprovalRequest.from_mapping(value)
                if (_verified_gateway_decision(request, receipt) is not None
                        and gateway_permission_decision_path(chunk, request) == target):
                    return approval_deadline(request)
            except (TypeError, ValueError, OverflowError, RecursionError):  # keep: malformed chunk event ignored
                continue
    for candidate in gateway_chunk_path_candidates(chunk):
        try:
            snapshot = read_tail_snapshot_beneath(
                candidate.parent, (candidate.name,), max_bytes=_APPROVAL_LEGACY_CHUNK_TAIL_BYTES,
            )
        except OSError:
            continue
        if snapshot is None:
            continue
        lines = snapshot.content.splitlines()
        if snapshot.stat.st_size > len(snapshot.content):
            lines = lines[1:]
        for line in reversed(lines):
            try:
                event = json.loads(line)
                if not isinstance(event, dict) or event.get("kind") != "permission_requested":
                    continue
                value = event.get("permission")
                if not isinstance(value, dict) or "requested_at" not in value:
                    continue
                request = ToolApprovalRequest.from_mapping(value)
                if (_verified_gateway_decision(request, receipt) is not None
                        and gateway_permission_decision_path(chunk, request) == target):
                    return approval_deadline(request)
            except (TypeError, ValueError, OverflowError, RecursionError):
                continue
    return None


def _approval_receipt_can_retire(target: Path, raw: bytes | None, now: float) -> bool:
    if raw is None:
        return True
    receipt = decode_json_document(raw)
    if not isinstance(receipt, dict) or receipt.get("state") != "consumed":
        return False
    expires = receipt.get("expires_at")
    if expires is None:
        expires = _legacy_approval_deadline(target, receipt)
    return type(expires) in (int, float) and math.isfinite(expires) and 0 < expires <= now


def _sweep_portable_approval_receipt(target: Path, now: float) -> None:
    bucket = target.parent
    windows = os.name == "nt"
    # Windows 上写者有可能在孤儿复查和删除之间完整写入并退出，留下无锁回执。
    # 再次触达这种回执时在原路径创建转换锁，仍须在锁内重验记录。
    with try_locked_file_transition(target, create=windows and os.path.lexists(target)) as acquired:
        if not acquired:
            return
        raw = read_bytes_beneath(bucket.parent, (bucket.name, target.name), max_bytes=_APPROVAL_RECEIPT_BYTES)
        if not _approval_receipt_can_retire(target, raw, now):
            return
        if raw is not None:
            target.unlink()
        if not windows:
            target.with_suffix(".json.lock").unlink()
    if windows:
        _retire_windows_approval_lock(target)
    _remove_empty_approval_directory(bucket)


def _sweep_approval_receipt(target: Path, now: float) -> None:
    if not _supports_dir_fd():
        _sweep_portable_approval_receipt(target, now)
        return
    bucket = target.parent
    descriptor = open_directory_beneath(bucket.parent, (bucket.name,), require_dir_fd=True)
    try:
        with try_existing_file_transition_at(descriptor, target) as acquired:
            if not acquired:
                return
            raw = _read_snapshot_leaf(descriptor, target.name, _APPROVAL_RECEIPT_BYTES, allow_missing=True)
            if not _approval_receipt_can_retire(target, raw, now):
                return
            if raw is not None:
                os.unlink(target.name, dir_fd=descriptor)
            # 原取锁方在 flock 后校验 inode。已排队的旧 FD 不会获得执行权。
            os.unlink(target.name + ".lock", dir_fd=descriptor)
    finally:
        os.close(descriptor)
    _remove_empty_approval_directory(bucket)


def _sweep_gateway_approvals(target: Path) -> None:
    now = time.time()
    root = target.parent.parent
    if root.parent.parent.parent.name == ".commands":
        root = root.parent.parent.parent.parent / ".approvals"
    candidates = _approval_sweep_page(root)
    if root.parent.name == "processing":
        candidates.extend(_approval_sweep_page(root.parent / ".commands", command_root=True))
    for candidate in candidates:
        try:
            _sweep_approval_receipt(candidate, now)
        except (OSError, ValueError, OverflowError, RecursionError):
            # 单一坏文件不阻断其它回执，也不影响正常审批。
            continue


def wake_approval_path(path: Path) -> None:
    publish_request_wake(path.parent, path.name, "approval")


@contextmanager
def approval_wait_wake(
    cancellation_token: object | None, paths: Sequence[Path], *, request_scope: tuple[Path, str] | None = None,
):
    """通知只用于唤醒，原决定、消费者租约和取消仍各自复核。"""
    wake = threading.Event()
    with ExitStack() as stack:
        register = getattr(cancellation_token, "register_callback", None)
        if callable(register):
            stack.enter_context(register(wake.set))
        for path in paths:
            stack.callback(subscribe_request_wake(path.parent, path.name, wake.set, kinds=("approval",)))
        if request_scope is not None:
            path, request_id = request_scope
            stack.callback(subscribe_request_wake(path, request_id, wake.set, kinds=("cancel",)))
        yield wake


def approval_recheck_delay(poll_seconds: float | None) -> float:
    # 跨进程文件写入、丢失提示及没有回调的状态变化按低频复核。
    return max(0.01, float(poll_seconds)) if poll_seconds else random.uniform(1.0, 1.25)


def approval_interruption(
    permission_id: str, deadline: float, cancellation_token: object | None,
    consumer_closed: Callable[[], bool] | None,
) -> ToolApprovalDecision | None:
    if _cancelled(cancellation_token):
        return ToolApprovalDecision(permission_id, "cancelled")
    if time.time() >= deadline:
        return ToolApprovalDecision(permission_id, "denied", reason_code="APPROVAL_TIMEOUT")
    if consumer_closed is not None and consumer_closed():
        return ToolApprovalDecision(permission_id, "unavailable", reason_code="APPROVAL_UNAVAILABLE")
    return None


def _approval_bucket(parent: Path, request_id: str) -> Path:
    return parent / ".approvals" / hashlib.sha256(request_id.encode("utf-8")).hexdigest()[:24]


def progress_tail_has_dependent_receipt(paths, request_id, loose):
    """按消费方的确切请求桶查依赖，不遍历别户/别的请求，不改决定或截止时间。"""
    if not _supports_dir_fd():
        return True
    remaining = _APPROVAL_LEGACY_CHUNK_TAIL_BYTES
    entries = 0
    for parent in dict.fromkeys((paths.processing, loose.parent)):
        bucket = _approval_bucket(parent, request_id).relative_to(paths.root).parts
        try:
            fd = open_directory_beneath(paths.root, bucket, require_dir_fd=True)
        except FileNotFoundError:  # absent: no approval bucket for this request here, so no receipt in it depends on the tail
            continue
        try:
            with os.scandir(fd) as contents:
                for item in contents:
                    entries += 1
                    if entries > _APPROVAL_SWEEP_MAX_ENTRIES:
                        return True
                    if not _APPROVAL_LEAF.fullmatch(item.name):
                        return True
                    if item.name.endswith(".lock"):
                        # 旧写者留下的单独锁不是消除依赖的证据；正常清扫仍负责原锁。
                        try:
                            os.stat(item.name[:-5], dir_fd=fd, follow_symlinks=False)
                        except FileNotFoundError:  # absent: this lock has no receipt beside it; a lone old lock is not proof the tail is free
                            return True
                        continue
                    try:
                        raw = read_bytes_beneath(paths.root, (*bucket, item.name), max_bytes=remaining,
                                                 require_dir_fd=True, snapshot_retries=1)
                        if raw is None:
                            raise BlockingIOError("approval_receipt_changed_during_progress_check")
                        remaining -= len(raw)
                        row = decode_json_document(raw)
                    except FileNotFoundError as exc:
                        raise BlockingIOError("approval_receipt_changed_during_progress_check") from exc
                    except (NoFollowPathError, ValueError, RecursionError):  # keep: cohort_streams_retained_for_receipt is counted by both callers; an unreadable receipt keeps the loose stream
                        return True
                    if not isinstance(row, dict) or row.get("request_id") != request_id:
                        return True
                    expires = row.get("expires_at")
                    if (row.get("state") != "consumed" or type(expires) not in (int, float)
                            or not 0 < expires < float("inf")):
                        return True
            # 读取内容和目录枚举来自同一个请求桶；换代/消失只延至下次，不认作空桶。
            try:
                again = open_directory_beneath(paths.root, bucket, require_dir_fd=True)
            except FileNotFoundError as exc:
                raise BlockingIOError("approval_bucket_changed_during_progress_check") from exc
            try:
                if not os.path.samestat(os.fstat(fd), os.fstat(again)):
                    raise BlockingIOError("approval_bucket_changed_during_progress_check")
            finally:
                os.close(again)
        finally:
            os.close(fd)
    return False


# LLM: 决定文件必须放在 processing 的隐藏子目录，不能混入顶层 *.json 请求扫描或接受 permission_id 路径穿越。
# 函数用途: 从 live chunk 路径和审批身份推导唯一决定文件路径。
def gateway_permission_decision_path(
    chunk_path: Path,
    request: ToolApprovalRequest,
) -> Path:
    permission_hash = hashlib.sha256(request.permission_id.encode("utf-8")).hexdigest()[:24]
    return _approval_bucket(Path(chunk_path).parent, request.request_id) / f"{permission_hash}.json"


def read_consumed_gateway_permission_decision(
    chunk_path: Path, request: ToolApprovalRequest,
) -> tuple[ToolApprovalDecision, float] | None:
    """只核验已消费的原回执，供终态审批重放读取。"""
    target = gateway_permission_decision_path(chunk_path, request)
    try:
        raw = read_bytes_beneath(chunk_path.parent, target.relative_to(chunk_path.parent).parts, max_bytes=_APPROVAL_RECEIPT_BYTES)
        receipt = None if raw is None else decode_json_document(raw)
    except (ValueError, RecursionError) as exc:
        raise OSError("gateway permission decision receipt unreadable") from exc
    if raw is None:
        return None
    if not isinstance(receipt, dict):
        raise OSError("gateway permission decision receipt unreadable")
    try:
        decision = _verified_gateway_decision(request, receipt)
        if decision is None:
            raise ValueError("gateway permission decision receipt identity mismatch")
        recorded = receipt.get("expires_at")
        if "expires_at" in receipt and type(recorded) not in (int, float):
            raise ValueError("gateway permission decision receipt deadline is invalid")
        deadline = min(approval_deadline(request), approval_deadline(request, recorded))
    except (TypeError, ValueError, OverflowError) as exc:
        raise OSError("gateway permission decision receipt identity or deadline is invalid") from exc
    return (decision, deadline) if receipt.get("state") == "consumed" else None


# LLM: 写回复制精确 binding 并重核原截止；过期不可写决定，UI label/feedback 不能替换调用身份或复活原操作。
# 函数用途: 原子提交一条 Gateway 审批决定并返回落盘路径。
def write_gateway_permission_decision(
    chunk_path: Path,
    request_value: ToolApprovalRequest | Mapping[str, object],
    decision_value: ToolApprovalDecision | Mapping[str, object],
) -> Path:
    request = _approval_request(request_value)
    decision = _approval_decision(decision_value)
    target = gateway_permission_decision_path(chunk_path, request)
    deadline = approval_deadline(request)
    _sweep_gateway_approvals(target)
    if time.time() >= deadline and not target.exists():
        raise ValueError("gateway permission request expired")
    with _approval_transition(target) as retire:
        if decision.permission_id != request.permission_id:
            raise ValueError("gateway permission decision id mismatch")
        report = read_json_object_report(target, context="gateway.permission.decision.read")
        if time.time() >= deadline:
            if report.payload and _verified_gateway_decision(request, report.payload) is not None:
                target.unlink(missing_ok=True)
            if not target.exists():
                retire()
            raise ValueError("gateway permission request expired")
        if report.load_error is not None:
            raise OSError("gateway permission decision receipt unreadable")
        if report.payload or target.exists():
            previous = _verified_gateway_decision(request, report.payload)
            if previous is None:
                raise OSError("gateway permission decision receipt identity mismatch")
            if previous.decision != decision.decision:
                from ..conversation.agent_control import AgentControlError

                raise AgentControlError(
                    409, "APPROVAL_DECISION_CONFLICT",
                    "本次审批已有不同决定，本次选择未写入。请查看原审批结果。",
                )
            if report.payload.get("state") == "consumed" and "expires_at" not in report.payload:
                write_private_json_file_atomic_no_newline_unlocked(
                    target, {**report.payload, "expires_at": deadline}, durable=True,
                )
            return target
        _mark_gateway_request_started()
        write_private_json_file_atomic_no_newline_unlocked(
            target,
            _gateway_decision_receipt(request, decision),
            durable=True,
        )
    wake_approval_path(target)
    return target


# LLM: 插件先禁自主 provider；取消与原绝对截止先于决定消费，超时删精确决定文件，正常消费保留首决回执，不能靠续租延长。
# 函数用途: 等待原请求的决定、取消或到期，明确返回拒绝原因。
def wait_for_gateway_permission_decision(
    chunk_path: Path,
    request_value: ToolApprovalRequest | Mapping[str, object],
    *,
    cancellation_token: object | None = None,
    options: ToolApprovalWaitOptions | None = None,
    consumer_closed=None,
) -> ToolApprovalDecision:
    request = _approval_request(request_value)
    forced = plugin_gate_required(request)
    options = options or ToolApprovalWaitOptions()
    mode_decision_provider = options.mode_decision_provider
    target = gateway_permission_decision_path(chunk_path, request)
    deadline = approval_deadline(request)
    _sweep_gateway_approvals(target)
    with approval_wait_wake(cancellation_token, (target, chunk_path), request_scope=(chunk_path, request.request_id)) as wake:
        while True:
            wake.clear()
            stopped = approval_interruption(request.permission_id, deadline, cancellation_token, consumer_closed)
            if stopped is not None:
                if stopped.reason_code == "APPROVAL_TIMEOUT" and target.exists():
                    with _approval_transition(target) as retire:
                        target.unlink(missing_ok=True)
                        retire()
                return stopped
            if target.exists():
                decision = _consume_gateway_decision(target, request, deadline, cancellation_token, consumer_closed)
                if decision is not None:
                    return decision
            if not forced and mode_decision_provider is not None:
                automatic = mode_decision_provider(request)
                if automatic is not None:
                    decision = _consume_gateway_decision(
                        target, request, deadline, cancellation_token, consumer_closed, automatic=automatic,
                    )
                    if decision is not None:
                        return decision
            wake.wait(max(0.0, min(approval_recheck_delay(options.poll_seconds), deadline - time.time())))


def _consume_gateway_decision(
    target: Path, request: ToolApprovalRequest, deadline: float, cancellation_token: object | None,
    consumer_closed: Callable[[], bool] | None, *, automatic: ToolApprovalDecision | None = None,
) -> ToolApprovalDecision | None:
    with _approval_transition(target) as retire:
        report = read_json_object_report(target, context="gateway.permission.decision.read")
        stopped = approval_interruption(request.permission_id, deadline, cancellation_token, consumer_closed)
        if stopped is not None:
            if stopped.reason_code == "APPROVAL_TIMEOUT":
                target.unlink(missing_ok=True)
                retire()
            return stopped
        if report.load_error is not None:
            return ToolApprovalDecision(request.permission_id, "unavailable")
        if report.payload or target.exists():
            receipt = report.payload
            decision = _verified_gateway_decision(request, receipt)
            if decision is None or receipt.get("state") == "consumed":
                return ToolApprovalDecision(request.permission_id, "unavailable")
        else:
            if automatic is None:
                retire()
                return None
            decision = automatic
            receipt = _gateway_decision_receipt(request, decision)
        # 等待者只消费一次。自主决定也在原锁下与人工首决竞争。
        write_private_json_file_atomic_no_newline_unlocked(
            target, {**receipt, "state": "consumed", "expires_at": deadline}, durable=True,
        )
        return decision


def _gateway_decision_receipt(request: ToolApprovalRequest, decision: ToolApprovalDecision) -> dict:
    return {**decision.to_dict(), "request_id": request.request_id, "binding": dict(request.binding)}


# LLM: disabled/noninteractive clients fail closed immediately，不能因为 writer 恰好有同名方法而无限等待无人消费的审批。
# 函数用途: 创建一条明确表示当前客户端不支持交互审批的决定。
def unavailable_gateway_permission_decision(
    request_value: ToolApprovalRequest | Mapping[str, object],
) -> ToolApprovalDecision:
    request = _approval_request(request_value)
    return ToolApprovalDecision(request.permission_id, "denied", reason_code="APPROVAL_NONINTERACTIVE")


# LLM: 文件内容核验逐字段比较 canonical binding；任何缺失、额外类型或错配都 fail-closed 为 unavailable。
# 函数用途: 校验并恢复 Gateway 决定文件。
def _verified_gateway_decision(
    request: ToolApprovalRequest,
    payload: Mapping[str, object],
) -> ToolApprovalDecision | None:
    if "decision" not in payload or payload.get("state") not in (None, "consumed"):
        return None
    try:
        decision = ToolApprovalDecision.from_mapping(payload)
    except (TypeError, ValueError):
        return None
    raw_binding = payload.get("binding")
    binding = (
        {str(key): str(value or "").strip() for key, value in raw_binding.items()}
        if isinstance(raw_binding, Mapping)
        else {}
    )
    if (
        decision.permission_id != request.permission_id
        or str(payload.get("request_id") or "").strip() != request.request_id
        or binding != request.binding
    ):
        return None
    return decision


# LLM: cancellation_token 只读显式 cancelled 字段或结构化 is_cancelled 方法，不解析异常/文本原因。
# 函数用途: 判断等待中的工具回合是否已被取消。
def _cancelled(cancellation_token: object | None) -> bool:
    if cancellation_token is None:
        return False
    checker = getattr(cancellation_token, "is_cancelled", None)
    if callable(checker):
        return bool(checker())
    return bool(getattr(cancellation_token, "cancelled", False))


# LLM: request 转换统一走 ToolApprovalRequest 校验，禁止桥接层直接信任 dict。
# 函数用途: 规范请求对象。
def _approval_request(
    value: ToolApprovalRequest | Mapping[str, object],
) -> ToolApprovalRequest:
    return value if isinstance(value, ToolApprovalRequest) else ToolApprovalRequest.from_mapping(value)


# LLM: decision 转换统一走有限枚举校验，未知 payload 不得默认批准。
# 函数用途: 规范决定对象。
def _approval_decision(
    value: ToolApprovalDecision | Mapping[str, object],
) -> ToolApprovalDecision:
    return value if isinstance(value, ToolApprovalDecision) else ToolApprovalDecision.from_mapping(value)


__all__ = [
    "gateway_permission_decision_path",
    "unavailable_gateway_permission_decision",
    "wait_for_gateway_permission_decision",
    "write_gateway_permission_decision",
]
