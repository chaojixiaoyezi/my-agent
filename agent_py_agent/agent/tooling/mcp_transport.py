# LLM: transport 固定原进程/托管资源，发送复查原代与本次权限；普通树和托管 Store 清理各保留原回执，联测排队与撤销。
# 模块用途: 管理一条 MCP 连接，旧线程不能触及新实例，单次未发送的拒绝不关闭共享连接。
from __future__ import annotations

import json
import logging
import os
import subprocess
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable
from contextlib import contextmanager, nullcontext
from contextvars import Context
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from ..common.step_looks import after_external_change
from ..plugin_installation import PluginInstallationError
from .mcp_protocol import (
    MCPError,
    MCPInbox,
    bounded_mcp_lock,
    require_mcp_execution_authority,
    require_mcp_wait,
)
from .process_registry import (
    ProcessTerminationReceipt,
    _process_instance_terminated,
    _same_process,
    capture_process_birth_token,
    observe_owned_posix_root,
    settle_owned_posix_orphan_group,
    terminate_process_tree,
)
from .process_session_cleanup import ProcessSessionCleanup, ProcessSessionCleanupError

if TYPE_CHECKING:
    from .mcp_managed_process import ManagedMCPProcess

MCPCleanupReceipt = ProcessTerminationReceipt | ProcessSessionCleanup


def capture_unreaped_mcp_process_birth(process: subprocess.Popen) -> str:
    """仅在直系子进程仍由原 Popen 固定时补采出生身份。"""
    if os.name == "nt":
        return capture_process_birth_token(process.pid) if process.poll() is None else ""
    if observe_owned_posix_root(process) is None:
        return ""
    return capture_process_birth_token(process.pid)


def native_mcp_cleanup_has_retry_target(
    process: subprocess.Popen, receipt: ProcessTerminationReceipt | None,
) -> bool:
    if receipt is not None and receipt.confirmed:
        return False
    return process.returncode is None or bool(receipt and any(
        item["pid"] != process.pid for item in receipt.unresolved_instances
    ))


def is_temporary_managed_cleanup_error(exc: Exception) -> bool:
    return (
        isinstance(exc, ProcessSessionCleanupError)
        and exc.report["committed"] is False
        and isinstance(exc.__cause__, OSError)
    )


def _managed_mcp_cleanup_has_retry_target(receipt: ProcessSessionCleanup, process: subprocess.Popen) -> bool:
    if receipt.confirmed or receipt.authority_missing:
        return False
    termination = receipt.record.get("termination") or {}
    cleanup = termination.get("cleanup") or {}
    if cleanup.get("tree_observation_complete") is not False or process.returncode is None:
        return True
    # 已回收宿主的旧观察缺口留在 Store，只有尚未核销的准确实例能推进清理。
    child_pid = receipt.record.get("child_pid")
    child_birth = receipt.record.get("child_pid_birth_token")
    if child_pid and child_birth and not _process_instance_terminated(child_pid, child_birth):
        return True
    return any(
        not _process_instance_terminated(int(item["pid"]), str(item["birth_token"]))
        for item in cleanup.get("unresolved_instances", ())
    )


def terminate_native_mcp_process(
    process: subprocess.Popen, birth_token: str, previous: ProcessTerminationReceipt | None,
    *, grace_seconds: float,
) -> tuple[ProcessTerminationReceipt, str]:
    """未交付子进程和正常连接沿同一树回执重试。"""
    if previous is not None and process.returncode is not None:
        return _retry_known_descendants(process, previous, grace_seconds), birth_token
    birth = birth_token or capture_unreaped_mcp_process_birth(process)
    if os.name == "posix" and observe_owned_posix_root(process) is True:
        # 组长仍钉在原句柄上时先核销同组孤儿，回收后便无法再证明该进程组的归属。
        identity_verified = bool(birth) and _same_process(process.pid, birth)
        confirmed = False
        if identity_verified:
            confirmed, _ = settle_owned_posix_orphan_group(process, time.monotonic() + max(0, grace_seconds))
        if previous is not None and previous.method not in {
            "owned_orphan_group", "owned_orphan_group_identity_unavailable",
        }:
            if confirmed:
                return _retry_known_descendants(process, previous, grace_seconds), birth
            # 本轮组证明未完成时，保留上一轮的观察范围和确切后代身份。
            if process.returncode is None:
                return previous, birth
            return ProcessTerminationReceipt(
                previous.method, False, process.returncode, previous.observed_processes,
                previous.unresolved_pids, tree_observation_complete=False,
                unresolved_instances=previous.unresolved_instances,
            ), birth
        return ProcessTerminationReceipt(
            "owned_orphan_group" if identity_verified else "owned_orphan_group_identity_unavailable",
            confirmed, process.returncode, int(identity_verified),
            () if confirmed else (process.pid,), tree_observation_complete=confirmed,
        ), birth
    return terminate_process_tree(
        process.pid, process, grace_seconds=grace_seconds, expected_birth_token=birth,
    ), birth


def _retry_known_descendants(
    process: subprocess.Popen, previous: ProcessTerminationReceipt, grace_seconds: float,
) -> ProcessTerminationReceipt:
    """组长已收尸时保留旧观察缺口，继续处置有身份的原后代。"""
    instances = {int(item["pid"]): str(item["birth_token"]) for item in previous.unresolved_instances}
    unresolved = set(previous.unresolved_pids) - instances.keys() - {process.pid}
    next_instances: dict[int, str] = {}
    complete = previous.tree_observation_complete is True
    for pid, birth_token in instances.items():
        if pid == process.pid or _process_instance_terminated(pid, birth_token):
            continue
        result = terminate_process_tree(
            pid, None, grace_seconds=grace_seconds, expected_birth_token=birth_token,
        )
        if result.confirmed:
            continue
        if not _process_instance_terminated(pid, birth_token):
            next_instances[pid] = birth_token
        next_instances.update({int(item["pid"]): str(item["birth_token"]) for item in result.unresolved_instances})
        unresolved.update(set(result.unresolved_pids) - next_instances.keys() - {pid})
        complete = complete and result.tree_observation_complete is True
    return ProcessTerminationReceipt(
        "descendant_retry", complete and not unresolved and not next_instances,
        process.returncode, previous.observed_processes, tuple(sorted(unresolved | next_instances.keys())),
        tree_observation_complete=complete,
        unresolved_instances=tuple({"pid": pid, "birth_token": birth} for pid, birth in next_instances.items()),
    )

# LLM: 托管引用保留原资源账和激活，不据进程名猜归属；清理不能重新查询 client.current 或只杀托管 host。
# 类用途: 固定这条连接的进程出生身份及可选的原托管资源。
@dataclass(frozen=True)
class MCPProcessBinding:
    process: subprocess.Popen
    birth_token: str
    managed: ManagedMCPProcess | None = None


# LLM: 请求锁、写锁、响应箱均是连接私有；撤销先关闭准入，再在独立清理锁下回收固定进程。
# 类用途: 承载一次启动的 MCP 连接，保留真实清理回执并隔离旧请求与重连。
class MCPTransport:
    # LLM: 托管连接只能绑定该原句柄和已登记出生身份；非托管 MCP 保持原路径，不能据可选字段猜测资源归属。每次构造生成唯一的
    #   connection_id（uuid4），观察绑定的 MCP 代次只取它：出生身份在 macOS 只精确到秒、取不到时为空，不能当代次。
    # 函数用途: 为一次启动创建收发与清理句柄，插件清理保留完整原资源回执。
    def __init__(self, process: subprocess.Popen, name: str, *, max_line_chars: int, connect_timeout: float,
                 managed: ManagedMCPProcess | None = None,
                 terminal_cleanup_observer: Callable[[MCPTransport], None] | None = None):
        if managed is not None and managed.hosted.process is not process:
            raise ValueError("MCP 托管进程绑定冲突")
        birth = managed.hosted.record["pid_birth_token"] if managed is not None else capture_process_birth_token(process.pid)
        self.binding = MCPProcessBinding(process, birth, managed)
        # 宿主生成的连接随机串：观察绑定用它区分连接代次，不依赖进程出生身份，也不做取不到时的退回
        self.connection_id = uuid.uuid4().hex
        self.inbox = MCPInbox(name)
        self.max_line_chars = max_line_chars
        self.connect_timeout = connect_timeout
        self.ready = False
        self.server_info: dict[str, Any] = {}
        self.capabilities: dict[str, Any] = {}
        self.request_lock = threading.Lock()
        self.request_condition = threading.Condition()
        self._parallel_requests = 0
        self._serial_reserved = False
        self.write_lock = threading.Lock()
        self._control_condition = threading.Condition()
        # 包含正在发送的队首；满时关闭连接，不能静默丢弃任何协议回复。
        self._control_replies: deque[tuple[dict[str, Any], float]] = deque(maxlen=16)
        self.admission_lock = threading.Lock()
        self.cleanup_lock = threading.Lock()
        self._next_id = 1
        self._terminal_cleanup_observer = terminal_cleanup_observer
        self._receipt: MCPCleanupReceipt | None = None
        self._cleanup_error: ProcessSessionCleanupError | None = None
        self.reader = threading.Thread(target=read_messages, args=(self,), name=f"mcp-reader-{name}", daemon=True)
        self.stderr_reader = threading.Thread(target=self.inbox.stderr.drain, args=(process.stderr,),
                                              name=f"mcp-stderr-{name}", daemon=True)
        self.control_sender = threading.Thread(target=self._send_control_replies,
                                               name=f"mcp-control-{name}", daemon=True)

    # LLM: 不 poll/wait 提前回收组长；读线程通过 EOF 判别失联，原出生身份保留给进程树清理。
    # 函数用途: 判断握手完成的当前连接是否还能收发消息。
    def is_running(self) -> bool:
        return self.ready and not self.inbox.closed.is_set()

    def native_root_has_exited(self) -> bool:
        if self.binding.managed is not None:
            return False
        process = self.binding.process
        if os.name == "posix":
            return process.returncode is not None or observe_owned_posix_root(process) is True
        return process.poll() is not None

    def cleanup_unconfirmed(self) -> bool:
        receipt = self._receipt
        return receipt is not None and not receipt.confirmed

    def cleanup_has_retry_target(self) -> bool:
        """组长回收后只重试有精确出生身份的未决后代。"""
        with self.cleanup_lock:
            if self._cleanup_error is not None:
                return False
            receipt = self._receipt
            if isinstance(receipt, ProcessSessionCleanup):
                return _managed_mcp_cleanup_has_retry_target(receipt, self.binding.process)
            return native_mcp_cleanup_has_retry_target(self.binding.process, receipt)

    # LLM: 线程都绑定 self 的原进程和响应箱；不得从客户端读取后来替换的 transport。
    # 函数用途: 启动独立的收包、日志排空和协议回复线程。
    def start_readers(self) -> None:
        for worker in (self.control_sender, self.reader, self.stderr_reader):
            Context().run(worker.start)

    # LLM: 与发送线程启动共享短锁；先撤销保证后取得准入的排队调用不能写入，已准入的调用仍可能有副作用。
    # 函数用途: 立即拒绝后续收发并唤醒原连接等待者，不等待业务响应。
    def revoke(self) -> bool:
        with self.admission_lock:
            if self.inbox.closed.is_set():
                return False
            self.ready = False
            self.inbox.close()
            with self._control_condition:
                self._control_replies.clear()
                self._control_condition.notify_all()
            return True

    # LLM: 托管清理保留原 Store 回执/异常且不回退裸 Popen；普通 MCP 沿原树回执，未确认不能重连。
    # 函数用途: 清理固定连接，重复返回原结果或原提交异常，读线程只关闭自己拥有的流。
    def terminate(self, *, grace_seconds: float = 3.0) -> MCPCleanupReceipt:
        self.revoke()
        with self.cleanup_lock:
            if self._cleanup_error is not None:
                raise self._cleanup_error
            if self._receipt is None or not self._receipt.confirmed:
                try:
                    if self.binding.managed is not None:
                        self._receipt = self.binding.managed.terminate()
                    else:
                        self._receipt, birth = terminate_native_mcp_process(
                            self.binding.process, self.binding.birth_token, self._receipt, grace_seconds=grace_seconds,
                        )
                        if birth != self.binding.birth_token:
                            self.binding = replace(self.binding, birth_token=birth)
                except ProcessSessionCleanupError as exc:
                    if not is_temporary_managed_cleanup_error(exc):
                        self._cleanup_error = exc
                    close_finished_streams(self)
                    raise
                except Exception as exc:
                    if self.binding.managed is not None:
                        failure = ProcessSessionCleanupError(exc, self.binding.managed.hosted.record, (), False)
                        if not isinstance(exc, OSError):
                            self._cleanup_error = failure
                        close_finished_streams(self)
                        raise failure from exc
                    logging.getLogger(__name__).warning("MCP 进程清理异常：%s", type(exc).__name__)
                    self._receipt = ProcessTerminationReceipt("cleanup_error", False, None, 0,
                                                              (self.binding.process.pid,))
            receipt = self._receipt
            observer = None
            if receipt.confirmed:
                observer, self._terminal_cleanup_observer = self._terminal_cleanup_observer, None
        if observer is not None:
            observer(self)
        close_finished_streams(self)
        return receipt

    @contextmanager
    def _request_lane(self, deadline: float, *, parallel_safe: bool):
        """独立查询可并行，有状态请求保留独占响应顺序。"""
        lock = (nullcontext() if parallel_safe else
                bounded_mcp_lock(self.request_lock, deadline, closed=self.inbox.closed))
        with lock:
            with self.request_condition:
                if not parallel_safe:
                    self._serial_reserved = True
                try:
                    while (self._serial_reserved if parallel_safe else self._parallel_requests > 0):
                        require_mcp_wait(deadline, self.inbox.closed)
                        self.request_condition.wait(min(0.05, max(0, deadline - time.monotonic())))
                    require_mcp_wait(deadline, self.inbox.closed)
                except BaseException:
                    if not parallel_safe:
                        self._serial_reserved = False
                        self.request_condition.notify_all()
                    raise
                if parallel_safe:
                    self._parallel_requests += 1
            try:
                yield
            finally:
                with self.request_condition:
                    if parallel_safe:
                        self._parallel_requests -= 1
                        if not self._parallel_requests:
                            self.request_condition.notify_all()
                    else:
                        self._serial_reserved = False
                        self.request_condition.notify_all()

    def request(self, method: str, params: dict[str, Any], *, timeout: float,
                authority_check: Callable[[], None] | None = None, parallel_safe: bool = False) -> Any:
        deadline = time.monotonic() + max(0.01, timeout)
        sent = False
        try:
            with self._request_lane(deadline, parallel_safe=parallel_safe):
                with self.inbox.condition:
                    req_id = self._next_id
                    self._next_id += 1
                    pending = self.inbox.register(req_id, deadline)
                try:
                    self.send({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params},
                              deadline=deadline, authority_check=authority_check)
                    sent = True
                    return self.inbox.await_response(req_id, pending, method)
                except MCPError as exc:
                    if sent and method != "initialize" and exc.code in {"MCP_CANCELLED", "MCP_TIMEOUT"}:
                        self.inbox.discard(req_id)
                        self.cancel_request(req_id, exc.code)
                    raise
                finally:
                    after_external_change()
                    self.inbox.discard(req_id)
        except MCPError as exc:
            if not exc.effect_outcome:
                exc.effect_outcome = "unknown" if sent else "not_started"
            raise

    # LLM: 取消通知仅是协议请求，不证明远端执行已回滚；永远发到原请求连接。
    # 函数用途: 在短期限内尽力通知服务端取消已发送请求。
    def cancel_request(self, req_id: int, reason: str) -> None:
        try:
            self.send({"jsonrpc": "2.0", "method": "notifications/cancelled",
                       "params": {"requestId": req_id, "reason": reason}},
                      deadline=time.monotonic() + 0.2, allow_cancelled=True)
        except MCPError:
            pass

    # LLM: 通知沿同一连接队列，不清空在途表，不允许初始化通知跨重連。
    # 函数用途: 在连接期限内发出无需等待响应的协议通知。
    def notify(self, method: str, params: dict[str, Any]) -> None:
        deadline = time.monotonic() + self.connect_timeout
        with self._request_lane(deadline, parallel_safe=False):
            self.send({"jsonrpc": "2.0", "method": method, "params": params}, deadline=deadline)

    def enqueue_control_reply(self, message: dict[str, Any], deadline: float) -> None:
        with self._control_condition:
            if self.inbox.closed.is_set():
                return
            if len(self._control_replies) == self._control_replies.maxlen:
                raise MCPError("MCP 控制回复队列已满，请在连接清理后重新连接",
                               code="MCP_CONTROL_QUEUE_FULL", effect_outcome="not_started")
            was_empty = not self._control_replies
            self._control_replies.append((message, deadline))
            if was_empty:
                self._control_condition.notify_all()

    def _send_control_replies(self) -> None:
        while True:
            with self._control_condition:
                self._control_condition.wait_for(lambda: self._control_replies or self.inbox.closed.is_set())
                if self.inbox.closed.is_set():
                    return
                message, deadline = self._control_replies[0]
            try:
                self._send_frame(message, deadline, control_reply=True, allow_cancelled=True)
            except MCPError:
                return
            del message
            with self._control_condition:
                if self.inbox.closed.is_set():
                    return
                self._control_replies.popleft()
                if not self._control_replies:
                    self._control_condition.notify_all()

    @contextmanager
    def _write_turn(self, deadline: float, *, control_reply: bool, allow_cancelled: bool):
        while True:
            with bounded_mcp_lock(self.write_lock, deadline, closed=self.inbox.closed,
                                  allow_cancelled=allow_cancelled):
                with self._control_condition:
                    control_pending = not control_reply and bool(self._control_replies)
                if not control_pending:
                    yield
                    return
            # 不占写锁等待控制回复，已在写入的普通帧仍完整写完。
            with self._control_condition:
                while self._control_replies:
                    require_mcp_wait(deadline, self.inbox.closed, allow_cancelled=allow_cancelled)
                    self._control_condition.wait(min(0.05, max(0, deadline - time.monotonic())))

    def _finish_failed_io(self, *, grace_seconds: float, control_error: MCPError | None = None) -> None:
        if control_error is not None:
            logging.getLogger(__name__).warning("MCP 控制回复失败（%s，%s），清理原连接",
                                                control_error.code, control_error.effect_outcome)
        try:
            self.terminate(grace_seconds=grace_seconds)
        except ProcessSessionCleanupError as exc:
            # 清理状态在原连接读取，不能掩盖业务帧已经观察到的发送事实。
            logging.getLogger(__name__).warning("MCP 原连接清理未确认：%s", exc.report["error_type"])

    # LLM: 排队后在原资源/本连接短锁内检查同一代；尚未发送的拒绝只结束调用，已创建 writer 的失败须清理原连接。
    # 函数用途: 有界发送完整帧，插件停用阻止旧队列，单次排队取消不关闭共享连接。
    def send(self, message: dict[str, Any], *, deadline: float | None = None, allow_cancelled: bool = False,
             authority_check: Callable[[], None] | None = None) -> None:
        until = deadline if deadline is not None else time.monotonic() + self.connect_timeout
        self._send_frame(message, until, allow_cancelled=allow_cancelled, authority_check=authority_check)

    def _send_frame(self, message: dict[str, Any], deadline: float, *, control_reply: bool = False,
                    allow_cancelled: bool = False, authority_check: Callable[[], None] | None = None) -> None:
        payload = None
        writer = None
        writing = False
        started = False
        cleanup_needed = False
        try:
            payload = (json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8")
            if len(payload) > self.max_line_chars:
                raise MCPError("MCP 请求超过单帧大小上限", code="MCP_PROTOCOL_ERROR")
            with self._write_turn(deadline, control_reply=control_reply, allow_cancelled=allow_cancelled):
                try:
                    with self._send_admission(message, deadline, allow_cancelled=allow_cancelled):
                        require_mcp_execution_authority(authority_check)
                        require_mcp_wait(deadline, self.inbox.closed, allow_cancelled=allow_cancelled)
                        writing = True
                        stream = self.binding.process.stdin
                        if stream is None:
                            raise OSError("MCP stdin 不可用")
                        writer = MCPFrameWriter(os.dup(stream.fileno()), payload, self.inbox.name)
                        writer.start()
                        started = True
                    # 一旦开始发帧，先完成原帧；单调用取消不能截断共享流。
                    writer.wait(deadline, self.inbox.closed, allow_cancelled=True)
                except (MCPError, OSError, ValueError, RuntimeError):
                    if writing or control_reply:
                        # 可能存在部分帧，写锁交给下一位前必须关闭原连接准入。
                        cleanup_needed = self.revoke()
                    raise
        except (MCPError, OSError, ValueError, RuntimeError) as exc:
            if payload is None and not control_reply:
                raise
            outcome = ("unknown" if started and not writer.confirmed_no_bytes_written() else "not_started")
            error = exc
            if not isinstance(exc, MCPError):
                code = "MCP_PROTOCOL_ERROR" if payload is None else "MCP_CONNECTION_CLOSED"
                error = MCPError(f"MCP 写入失败：{exc}", code=code)
            error.effect_outcome = outcome
            if control_reply and not cleanup_needed:
                cleanup_needed = self.revoke()
            if cleanup_needed:
                self._finish_failed_io(grace_seconds=0, control_error=error if control_reply else None)
            if error is exc:
                raise
            raise error from exc


    # LLM: 原资源锁先于本地准入锁，排队不阻止 revoke；安装表只读，不能持锁等待服务端。只有协议初始化/发现可用 preparing。
    # 函数用途: 为发送线程启动建立可取消的临界区，检查原进程、激活和本次等待条件。
    @contextmanager
    def _send_admission(self, message: dict, deadline: float, *, allow_cancelled: bool):
        managed = self.binding.managed
        # LLM: 只检查本次期限、取消和原连接关闭；供原目录锁在等待阶段调用，不触发资源清理。
        # 函数用途: 让跨进程锁排队与 MCP 请求共享同一个取消和超时边界。
        def check() -> None:
            require_mcp_wait(deadline, self.inbox.closed, allow_cancelled=allow_cancelled)
        admitted = False
        try:
            with (managed.transaction(check) if managed is not None else nullcontext()) as transaction:
                with self.admission_lock:
                    check()
                    if managed is not None:
                        method = message.get("method")
                        preparation = method in {"initialize", "notifications/initialized", "tools/list"} or method is None
                        managed.require(transaction, allow_preparing=preparation)
                    check()
                    admitted = True
                    yield
        except PluginInstallationError as exc:
            if admitted:
                raise
            raise MCPError("插件原激活不可用，拒绝发送", code="PLUGIN_ACTIVATION_UNAVAILABLE") from exc
        except (OSError, ValueError, RuntimeError) as exc:
            if admitted:
                raise
            raise MCPError("MCP 原资源准入未确认", code="MCP_ADMISSION_UNAVAILABLE") from exc


# LLM: 写线程拥有单独 dup fd，直到自身 finally 关闭；不得在外线程关闭此 fd 引入复用竞态。
# 类用途: 在线程中排空一帧字节，让管道背压仍受到调用方的期限限制。
class MCPFrameWriter:
    # LLM: fd 所有权交给本实例；启动失败也须关闭它，不能泄露到下一次连接。
    # 函数用途: 保存一次发送的完整字节与完成事件。
    def __init__(self, fd: int, payload: bytes, name: str):
        self.fd, self.payload = fd, payload
        self.complete = threading.Event()
        self.error: OSError | None = None
        self._bytes_written = 0
        self.thread = threading.Thread(target=self.write, name=f"mcp-writer-{name}", daemon=True)

    # LLM: 线程成功启动后独占 fd；启动异常仍由此实例回收，不留旁路 writer。
    # 函数用途: 启动当前帧的有界等待写入任务。
    def start(self) -> None:
        try:
            Context().run(self.thread.start)
        except BaseException:
            os.close(self.fd)
            raise

    # LLM: 仅操作构造时冻结的 fd；所有字节包含在同一帧，错误留给等待方处理。
    # 函数用途: 写出完整字节并关闭本线程专属 fd。
    def write(self) -> None:
        try:
            remaining = memoryview(self.payload)
            while remaining:
                count = os.write(self.fd, remaining)
                if count <= 0:
                    raise OSError("MCP 管道写入无进展")
                self._bytes_written += count
                remaining = remaining[count:]
        except OSError as exc:
            self.error = exc
        finally:
            try:
                os.close(self.fd)
            except OSError as exc:
                if self.error is None:
                    self.error = exc
            finally:
                self.complete.set()

    def confirmed_no_bytes_written(self) -> bool:
        # 没有完成回执的 os.write 仍可能正在内核中写入，不能据零计数推断未写入。
        return self.complete.is_set() and self._bytes_written == 0

    # LLM: 只等固定writer，事件等待至多50ms并夹到正剩余期限；取消/关闭分类沿原检查，部分帧失败仍由调用方废弃连接。
    # 函数用途: 检查发送完成、失败、关闭和取消，不无限等管道恢复。
    def wait(self, deadline: float, closed: threading.Event, *, allow_cancelled: bool) -> None:
        while True:
            remaining = deadline - time.monotonic()
            if self.complete.wait(timeout=min(0.05, max(0.0, remaining))):
                break
            require_mcp_wait(deadline, closed, allow_cancelled=allow_cancelled)
        if self.error is not None:
            raise self.error


# LLM: reader 仅持本 transport；老进程 EOF 和服务端请求都不能写新连接的响应箱或 stdin。
# 函数用途: 有界按行读取 JSON-RPC，将消息交给当前响应箱。
def read_messages(transport: MCPTransport) -> None:
    stream = transport.binding.process.stdout
    control_error = None
    try:
        if stream is None:
            return
        while not transport.inbox.closed.is_set():
            raw = stream.readline(transport.max_line_chars + 1)
            if not raw:
                break
            received_at = time.monotonic()
            if discard_oversized_line(raw, stream, transport.max_line_chars):
                continue
            try:
                response = transport.inbox.dispatch(json.loads(raw))
            except (ValueError, TypeError):
                continue
            if response is not None:
                transport.enqueue_control_reply(response, received_at + transport.connect_timeout)
    except MCPError as exc:
        control_error = exc
    except (OSError, ValueError):
        pass
    finally:
        try:
            # 主动断开和写失败已在原清理路径；自然 EOF 或读取失败由本 reader 接手。
            if transport.revoke():
                transport._finish_failed_io(grace_seconds=3, control_error=control_error)
        finally:
            if stream is not None:
                stream.close()


# LLM: 长行必须持续排空且有界分段，不能一次读入剩余全部输出。
# 函数用途: 丢弃超过单帧上限的整行，后续合法帧仍能解析。
def discard_oversized_line(raw: str, stream: Any, cap: int) -> bool:
    if raw.endswith("\n") or len(raw) <= cap:
        return False
    while True:
        extra = stream.readline(cap + 1)
        if not extra or extra.endswith("\n"):
            break
    logging.getLogger(__name__).warning("MCP 超长行已丢弃，上限 %d 字符", cap)
    return True


# LLM: stdout 正在 readline 时 close 可阻塞，未确认退出不能强关其他线程持有的缓冲流。
# 函数用途: 关闭当前输入流；读线程已结束时才回收输出流。
def close_finished_streams(transport: MCPTransport) -> None:
    process = transport.binding.process
    streams = [process.stdin]
    for thread, stream in ((transport.reader, process.stdout), (transport.stderr_reader, process.stderr)):
        if thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=0.1)
        if not thread.is_alive():
            streams.append(stream)
    for stream in streams:
        if stream is not None:
            try:
                stream.close()
            except OSError:
                pass
