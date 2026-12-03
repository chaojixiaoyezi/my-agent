# LLM: Gateway 审批桥保持原文件与精确 binding；原请求有绝对截止，取消优先；插件禁自主批准，无人交互在发布前明确拒绝。
# 模块用途: 接收有界精确确认，到期拒绝和回收原决定文件，防止 consumer 续租使任务永久等待。

from __future__ import annotations

import hashlib
import random
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from pathlib import Path

from ..contracts.tool_approval import (
    ToolApprovalDecision,
    ToolApprovalRequest,
    ToolApprovalWaitOptions,
    approval_deadline,
    plugin_gate_required,
)
from .io import read_json_file_report, write_json_file_atomic
from .request_event_hub import publish_request_wake, subscribe_request_wake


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


# LLM: 决定文件必须放在 processing 的隐藏子目录，不能混入顶层 *.json 请求扫描或接受 permission_id 路径穿越。
# 函数用途: 从 live chunk 路径和审批身份推导唯一决定文件路径。
def gateway_permission_decision_path(
    chunk_path: Path,
    request: ToolApprovalRequest,
) -> Path:
    request_hash = hashlib.sha256(request.request_id.encode("utf-8")).hexdigest()[:24]
    permission_hash = hashlib.sha256(request.permission_id.encode("utf-8")).hexdigest()[:24]
    return Path(chunk_path).parent / ".approvals" / request_hash / f"{permission_hash}.json"


# LLM: 写回复制精确 binding 并重核原截止；过期不可写决定，UI label/feedback 不能替换调用身份或复活原操作。
# 函数用途: 原子提交一条 Gateway 审批决定并返回落盘路径。
def write_gateway_permission_decision(
    chunk_path: Path,
    request_value: ToolApprovalRequest | Mapping[str, object],
    decision_value: ToolApprovalDecision | Mapping[str, object],
) -> Path:
    request = _approval_request(request_value)
    decision = _approval_decision(decision_value)
    if decision.permission_id != request.permission_id:
        raise ValueError("gateway permission decision id mismatch")
    if time.time() >= approval_deadline(request):
        raise ValueError("gateway permission request expired")
    target = gateway_permission_decision_path(chunk_path, request)
    write_json_file_atomic(
        target,
        {
            **decision.to_dict(),
            "request_id": request.request_id,
            "binding": dict(request.binding),
        },
    )
    wake_approval_path(target)
    return target


# LLM: 插件先禁自主 provider；取消与原绝对截止先于决定消费，超时删精确决定文件，不能靠续租延长。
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
    with approval_wait_wake(cancellation_token, (target, chunk_path), request_scope=(chunk_path, request.request_id)) as wake:
        while True:
            wake.clear()
            stopped = approval_interruption(request.permission_id, deadline, cancellation_token, consumer_closed)
            if stopped is not None:
                if stopped.reason_code == "APPROVAL_TIMEOUT":
                    _remove_consumed_decision(target)
                return stopped
            report = read_json_file_report(target, context="gateway.permission.decision.read")
            if report.load_error is not None:
                return ToolApprovalDecision(request.permission_id, "unavailable")
            if report.payload:
                decision = _verified_gateway_decision(request, report.payload)
                if approval_interruption(request.permission_id, deadline, cancellation_token, consumer_closed):
                    continue
                _remove_consumed_decision(target)
                return decision
            if not forced and mode_decision_provider is not None:
                decision = mode_decision_provider(request)
                if decision is not None:
                    if approval_interruption(request.permission_id, deadline, cancellation_token, consumer_closed):
                        continue
                    return decision
            wake.wait(max(0.0, min(approval_recheck_delay(options.poll_seconds), deadline - time.time())))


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
) -> ToolApprovalDecision:
    try:
        decision = ToolApprovalDecision.from_mapping(payload)
    except (TypeError, ValueError):
        return ToolApprovalDecision(request.permission_id, "unavailable")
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
        return ToolApprovalDecision(request.permission_id, "unavailable")
    return decision


# LLM: 消费后仅删除这一条精确临时决定和空父目录；不得扫描或清理其它请求的审批文件。
# 函数用途: 移除已消费的决定文件并尽力回收两个空隐藏目录。
def _remove_consumed_decision(target: Path) -> None:
    try:
        target.unlink()
    except OSError:
        return
    for parent in (target.parent, target.parent.parent):
        try:
            parent.rmdir()
        except OSError:
            break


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
