
from __future__ import annotations

"""Gateway lease management for request processing.

This module provides lease lifecycle management for gateway requests
including heartbeat threads and lease state updates.
"""

# LLM: This module owns Gateway execution leases. Every refresh must compare the immutable
# execution attempt and monotonic lease epoch so a stale worker cannot keep a replacement alive.
# 模块用途: 管理 Gateway 请求心跳，并用执行代次阻止旧 worker 覆盖新接管者。

import sys
import threading
import time
from contextvars import copy_context
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from ..concurrency.daemon_executor import DeferredCall
from ..concurrency.lease_scheduler import LEASE_RENEWS, LEASE_TICKS
from ..runtime_errors import runtime_error_report
from ..settings.defaults import default_config_float
from .audit_service import audit_heartbeat_abandoned
from .io import (
    gateway_turn_transition,
    read_json_file_report,
    try_gateway_turn_transition,
    update_json_file_atomic,
)
from .logging import _report_gateway_side_effect_error
from .paths import gateway_paths_from_root

if TYPE_CHECKING:
    from ...core import SimpleAgent

# 参数减量第 3 批 B 组（2026-09-27）：Gateway 心跳节奏不再是配置项 gateway_heartbeat_interval，这里是唯一定义；
# 请求租约按它刷新（processing 超时更短时按超时的 1/3），cli/gateway_loops 的心跳文件循环与后台主循环节奏从这里 import。
GATEWAY_HEARTBEAT_INTERVAL_SECONDS = 5.0


# Tracks active heartbeat threads per request ID
_active_heartbeat_request_ids: set[str] = set()
_active_heartbeat_attempts: set[tuple[str, str, int]] = set()
_active_heartbeat_lock = threading.RLock()


@dataclass(frozen=True)
class _HeartbeatLoopContext:

    agent: SimpleAgent
    request_path: Path
    request_id: str
    worker_id: str
    execution_attempt_id: str
    lease_epoch: int
    stop_event: threading.Event
    interval: float


@dataclass(frozen=True)
class LeaseRefreshReport:
    ok: bool
    load_error: dict | None = None
    # LLM: 回合锁或请求文件锁暂时忙只是本拍让路，不是租约丢失；心跳线程据此继续下一拍且不计失败。
    busy: bool = False


def get_active_heartbeat_request_ids() -> set[str]:
    with _active_heartbeat_lock:
        return _active_heartbeat_request_ids.copy()


# LLM: Recovery may ask about a specific execution fence; the legacy request-only projection is
# retained only for status/tests and never proves that another attempt is still the owner.
# 函数用途: 判断整条请求或某个精确执行代次的本机心跳线程是否仍存活。
def is_heartbeat_alive_for_request(
    request_id: str,
    *,
    execution_attempt_id: str = "",
    lease_epoch: int = 0,
) -> bool:
    attempt_id = str(execution_attempt_id or "").strip()
    epoch = _normalized_lease_epoch(lease_epoch)
    with _active_heartbeat_lock:
        if attempt_id or epoch:
            return (str(request_id), attempt_id, epoch) in _active_heartbeat_attempts
        return request_id in _active_heartbeat_request_ids


def refresh_processing_lease(
    request_path: Path,
    *,
    request_id: str,
    worker_id: str = "",
    execution_attempt_id: str = "",
    lease_epoch: int = 0,
) -> bool:
    return refresh_processing_lease_report(
        request_path,
        request_id=request_id,
        worker_id=worker_id,
        execution_attempt_id=execution_attempt_id,
        lease_epoch=lease_epoch,
    ).ok


def refresh_request_lease(
    request_path: Path,
    *,
    request_id: str,
    worker_id: str = "",
    execution_attempt_id: str = "",
    lease_epoch: int = 0,
) -> bool:
    return refresh_processing_lease(
        request_path,
        request_id=request_id,
        worker_id=worker_id,
        execution_attempt_id=execution_attempt_id,
        lease_epoch=lease_epoch,
    )


def refresh_processing_lease_report(
    request_path: Path,
    *,
    request_id: str,
    worker_id: str = "",
    execution_attempt_id: str = "",
    lease_epoch: int = 0,
) -> LeaseRefreshReport:
    paths = gateway_paths_from_root(_gateway_root_for_processing_path(request_path))
    acquired_context = None
    for attempt in range(3):
        ctx = try_gateway_turn_transition(paths, request_id)
        acquired = ctx.__enter__()
        if acquired:
            acquired_context = ctx
            break
        ctx.__exit__(None, None, None)
        if attempt < 2:
            time.sleep(0.03)

    if acquired_context is None:
        # 回合转换锁当前由其他操作持有；非阻塞跳过本拍心跳，避免线程拥塞
        return LeaseRefreshReport(False, busy=True)

    try:
        read_report = read_json_file_report(request_path, context="gateway.lease.request.read")
        if read_report.load_error is not None:
            return LeaseRefreshReport(False, read_report.load_error, busy=read_report.lock_busy)
        if not _lease_payload_matches_request(
            read_report.payload,
            request_path,
            request_id,
            worker_id=worker_id,
            execution_attempt_id=execution_attempt_id,
            lease_epoch=lease_epoch,
        ):
            return LeaseRefreshReport(False)
        matched_ref = [False]

        def refresh(payload: dict) -> dict:
            if not _lease_payload_matches_request(
                payload,
                request_path,
                request_id,
                worker_id=worker_id,
                execution_attempt_id=execution_attempt_id,
                lease_epoch=lease_epoch,
            ):
                return payload
            matched_ref[0] = True
            _update_lease_payload(payload, request_path, worker_id)
            return payload

        try:
            update_json_file_atomic(request_path, refresh, require_existing=True)
        except FileNotFoundError:
            return LeaseRefreshReport(False)
        except (BlockingIOError, InterruptedError):
            return LeaseRefreshReport(False, busy=True)
        except OSError as exc:
            _report_gateway_side_effect_error("gateway_lease_heartbeat", request_id, exc)
            error = runtime_error_report(exc, context="gateway.lease.request.update")
            return LeaseRefreshReport(False, {**error, "path": str(request_path)})
        return LeaseRefreshReport(matched_ref[0])
    finally:
        acquired_context.__exit__(None, None, None)


# LLM: Production requests live under root/requests/processing; focused tests may use a direct
# root/processing fixture. Both must resolve the same T-lock root as terminal and recovery code.
# 函数用途: 从 processing 文件位置解析 Gateway 根目录，供心跳取得精确回合锁。
def _gateway_root_for_processing_path(request_path: Path) -> Path:
    processing_dir = request_path.parent
    parent = processing_dir.parent
    return parent.parent if parent.name == "requests" else parent


# LLM: The request id alone is not a lease fence because requeue reuses it. Optional legacy
# callers may omit the new fields, while production heartbeat always supplies both.
# 函数用途: 校验请求文件仍由当前 worker 的精确执行代次持有。
def _lease_payload_matches_request(
    payload: dict,
    request_path: Path,
    request_id: str,
    *,
    worker_id: str = "",
    execution_attempt_id: str = "",
    lease_epoch: int = 0,
) -> bool:
    if not payload:
        return False
    if str(payload.get("id") or request_path.stem) != request_id:
        return False
    expected_attempt = str(execution_attempt_id or "").strip()
    if expected_attempt and str(payload.get("execution_attempt_id") or "") != expected_attempt:
        return False
    expected_epoch = _normalized_lease_epoch(lease_epoch)
    if expected_epoch and _normalized_lease_epoch(payload.get("lease_epoch")) != expected_epoch:
        return False
    current_owner = str(payload.get("lease_owner") or "").strip()
    return not (worker_id and current_owner and current_owner != worker_id)


# LLM: Lease epochs are persisted data and malformed values fail closed to zero rather than
# comparing Python truthiness or natural-language status.
# 函数用途: 把租约代次安全转换成非负整数，坏值视为未设置。
def _normalized_lease_epoch(value: object) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def _update_lease_payload(payload: dict, request_path: Path, worker_id: str) -> None:
    payload_id = str(payload.get("id") or request_path.stem)
    now = time.time()
    payload["id"] = payload_id
    payload["status"] = "processing"
    if worker_id:
        payload["lease_owner"] = worker_id
    else:
        payload.setdefault("lease_owner", "")
    payload.setdefault("lease_started_at", now)
    payload["lease_heartbeat_at"] = now
    payload["updated_at"] = now


# LLM: 租约刷新节奏只由心跳常量与 gateway_processing_timeout_seconds 推导；改公式要同步看 test_lease 与 request_worker 的 stale 判定。
# 函数用途: 算租约刷新间隔：默认按心跳常量，processing 超时更短时压到超时的 1/3，最小 0.2 秒。
def _lease_interval(agent: SimpleAgent) -> float:
    gateway_interval = GATEWAY_HEARTBEAT_INTERVAL_SECONDS
    processing_timeout = _config_float(agent, "gateway_processing_timeout_seconds")
    if processing_timeout > 0:
        gateway_interval = min(gateway_interval, max(0.2, processing_timeout / 3.0))
    return max(0.2, gateway_interval)


def _config_float(agent: SimpleAgent, key: str) -> float:
    try:
        value = float(getattr(agent.config, key))
        if value > 0:
            return value
    except (TypeError, ValueError):
        pass
    return default_config_float(key)


# LLM: 1.6：不再每请求起一条 gateway-lease-* 线程；心跳挂在进程唯一的租约到期堆上，每拍把续租投到共享有界续约池。
#   返回的句柄保留原 (stop_event, thread) 用法：is_alive/join/name；stop_event 置位后 join 立即撤掉待触发的一拍，
#   只等正在执行的那次续租写完（有界），停止后绝不再续租。
# 函数用途: 为一个在途请求登记周期续租。
def start_lease_heartbeat(
    agent: SimpleAgent,
    request_path: Path,
    *,
    request_id: str,
    worker_id: str = "",
    execution_attempt_id: str = "",
    lease_epoch: int = 0,
) -> tuple[threading.Event, _LeaseHeartbeat]:
    stop_event = threading.Event()
    interval = _lease_interval(agent)
    attempt_id = str(execution_attempt_id or "").strip()
    epoch = _normalized_lease_epoch(lease_epoch)
    with _active_heartbeat_lock:
        _active_heartbeat_request_ids.add(request_id)
        _active_heartbeat_attempts.add((request_id, attempt_id, epoch))
    heartbeat = _LeaseHeartbeat(_HeartbeatLoopContext(
        agent, request_path, request_id, worker_id, attempt_id, epoch, stop_event, interval))
    heartbeat.start()
    return stop_event, heartbeat


# 类用途: 一个请求租约心跳在共享调度上的句柄；同一心跳的续租串行，停止后不再续租。
class _LeaseHeartbeat:
    daemon = True

    def __init__(self, context: _HeartbeatLoopContext) -> None:
        self.context = context
        self.name = f"gateway-lease-{context.request_id}"
        self._gate = threading.Lock()
        self._done = threading.Event()
        self._pending: DeferredCall | None = None
        self._running = False
        self._failures = 0

    # 函数用途: 登记下一拍（停止后直接收尾）。
    def start(self) -> None:
        with self._gate:
            if self.context.stop_event.is_set():
                self._finish_locked()
                return
            pending = DeferredCall(self._submit)
            self._pending = pending
        LEASE_TICKS.start(pending, self.context.interval)

    # 函数用途: 到期时把续租投到共享续约池（到期堆线程不做 I/O）。
    def _submit(self) -> None:
        try:
            LEASE_RENEWS.submit(copy_context().run, self._tick)
        except RuntimeError:
            self._finish()

    # 函数用途: 在续约池里执行一拍续租，并按原失败阈值决定继续或停止。
    def _tick(self) -> None:
        with self._gate:
            self._pending = None
            if self.context.stop_event.is_set() or self._done.is_set():
                self._finish_locked()
                return
            self._running = True
        keep = False
        try:
            ok, self._failures = _refresh_or_count_failure(
                self.context.request_path, self.context.request_id, self.context.worker_id,
                self.context.execution_attempt_id, self.context.lease_epoch, self._failures)
            keep = ok or not _should_stop_heartbeat(
                self.context.agent, self.context.request_path, self.context.request_id, self._failures)
        finally:
            with self._gate:
                self._running = False
                if not keep:
                    self._finish_locked()
        if keep:
            self.start()

    # 函数用途: 加锁收尾。
    def _finish(self) -> None:
        with self._gate:
            self._finish_locked()

    # 函数用途: 撤掉待触发的一拍，标记结束并注销活动登记（幂等）。
    def _finish_locked(self) -> None:
        if self._pending is not None:
            self._pending.cancel()
            self._pending = None
        if not self._done.is_set():
            self._done.set()
            _unregister_heartbeat(self.context)

    def is_alive(self) -> bool:
        return not self._done.is_set()

    # 函数用途: 等心跳结束；stop_event 已置位且没有正在执行的续租时立即收尾。
    def join(self, timeout: float | None = None) -> None:
        if self.context.stop_event.is_set():
            with self._gate:
                if not self._running:
                    self._finish_locked()
        self._done.wait(timeout)


# 函数用途: 心跳结束时注销该请求尝试的活动登记。
def _unregister_heartbeat(context: _HeartbeatLoopContext) -> None:
    with _active_heartbeat_lock:
        _active_heartbeat_attempts.discard((context.request_id, context.execution_attempt_id, context.lease_epoch))
        if not any(item[0] == context.request_id for item in _active_heartbeat_attempts):
            _active_heartbeat_request_ids.discard(context.request_id)


def _heartbeat_loop(context: _HeartbeatLoopContext) -> None:
    try:
        _run_heartbeat_loop_body(context)
    finally:
        _unregister_heartbeat(context)


def _run_heartbeat_loop_body(context: _HeartbeatLoopContext) -> None:
    consecutive_failures = 0
    while not context.stop_event.wait(context.interval):
        ok, consecutive_failures = _refresh_or_count_failure(
            context.request_path,
            context.request_id,
            context.worker_id,
            context.execution_attempt_id,
            context.lease_epoch,
            consecutive_failures,
        )
        if ok or not _should_stop_heartbeat(
            context.agent,
            context.request_path,
            context.request_id,
            consecutive_failures,
        ):
            continue
        return


def _should_stop_heartbeat(
    agent: SimpleAgent,
    request_path: Path,
    request_id: str,
    consecutive_failures: int,
) -> bool:
    if consecutive_failures <= 0:
        return True
    if consecutive_failures < 3:
        return False
    audit_heartbeat_abandoned(agent, request_id, consecutive_failures, request_path)
    return True


def _refresh_or_count_failure(
    request_path: Path,
    request_id: str,
    worker_id: str,
    execution_attempt_id: str,
    lease_epoch: int,
    consecutive_failures: int,
) -> tuple[bool, int]:
    try:
        report = refresh_processing_lease_report(
            request_path,
            request_id=request_id,
            worker_id=worker_id,
            execution_attempt_id=execution_attempt_id,
            lease_epoch=lease_epoch,
        )
        # LLM: 锁忙只跳过本拍，保留失败计数继续心跳；读写错误累计到原三次阈值，租约不匹配仍立即退出。
        if report.busy:
            return True, consecutive_failures
        if not report.ok:
            _report_lease_load_error(request_id, report.load_error)
            return False, 0 if report.load_error is None else consecutive_failures + 1
        return True, 0
    except Exception as exc:
        _report_gateway_side_effect_error("heartbeat", request_id, exc)
        return False, consecutive_failures + 1


def _report_lease_load_error(request_id: str, load_error: dict | None) -> None:
    if load_error is None:
        return
    print(
        "[gateway-lease-load-error] "
        f"request_id={request_id} "
        f"context={load_error.get('context', '')} "
        f"path={load_error.get('path', '')} "
        f"error={load_error.get('message', '')}",
        file=sys.stderr,
    )
