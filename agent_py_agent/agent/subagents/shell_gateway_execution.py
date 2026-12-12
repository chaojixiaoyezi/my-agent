# LLM: 进程内取消查询直接依赖 common.cancellation；持久子树权限与资源回收仍沿本模块原合同。

# LLM: 受控 shell 仅执行结构化决策批准的批处理命令，不能继承控制宿主的输入；PTY/MCP 有独立输入通道。
# 模块用途: 执行受控命令并留存限额输出、超时回执和审计证据，不让多个代理共享终端输入。
from __future__ import annotations

"""Execution helpers for controlled subagent shell gateway.

审计 JSONL 落盘走 append_private_text（pw2）：0600 文件、0700 目录；命令产物仍按原路径写。
"""

import contextlib
import json
import os
import subprocess
import threading
import time
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING

from ..common.cancellation import cancellation_requested
from ..common.json_io import append_private_text
from ..common.process_spawn import SpawnPopen
from ..common.subprocess_admission import (
    SubprocessAdmissionTimeout,
    global_subprocess_admission,
    record_lease_process_exit,
)
from ..io.process_pipe_pump import ProcessPipePump
from ..tooling.process_registry import (
    capture_owned_process_birth,
    observe_owned_posix_root,
    process_registry,
    serialize_cleanup_receipt,
    settle_owned_posix_orphan_group,
    terminate_process_tree,
)
from .shell_gateway import (
    ShellGatewayDecision,
    ShellGatewayRequest,
    _is_relative_to,
    plan_shell_command,
)


@dataclass
class ShellGatewayExecutionResult:
    decision: ShellGatewayDecision
    executed: bool = False
    exit_code: int | None = None
    timed_out: bool = False
    cancelled: bool = False
    duration_seconds: float = 0.0
    stdout_preview: str = ""
    stderr_preview: str = ""
    stdout_ref: str = ""
    stderr_ref: str = ""
    audit_ref: str = ""
    stdout_bytes: int = 0
    stderr_bytes: int = 0
    stdout_truncated: bool = False
    stderr_truncated: bool = False
    streams_eof: tuple[str, ...] = ()
    cleanup_required: bool = False
    termination: dict[str, object] | None = None
    error_type: str = ""


@dataclass
class _ExecutionCapture:
    exit_code: int | None
    stdout: bytes = b""
    stderr: bytes = b""
    stdout_total: int = 0
    stderr_total: int = 0
    timed_out: bool = False
    cancelled: bool = False
    streams_eof: tuple[str, ...] = ()
    cleanup_required: bool = False
    termination: dict[str, object] | None = None
    error_type: str = ""
    started: bool = True


if TYPE_CHECKING:
    from ..attempt.sandbox import SandboxBackend


# LLM: 计划只认原 grant；凭据来源仅是宿主 keyword 输入，不进入请求正文、决策审计或模型可覆写字段。
# 函数用途: 运行获批的受控命令并存原输出产物，默认剥除宿主自管环境凭据。
def execute_shell_command(
    request: ShellGatewayRequest, *, host_credential_env_names: frozenset[str] = frozenset(),
    sandbox: SandboxBackend | None = None,
) -> ShellGatewayExecutionResult:
    decision = plan_shell_command(request)
    result = ShellGatewayExecutionResult(decision=decision)
    if not decision.allowed:
        return result
    start = time.monotonic()
    budget = decision.output_budget
    # 平台包装只用于实际启动，保留原始命令决策供审计，沙箱不可用时不能裸跑。
    launch = replace(decision, argv=sandbox.build_argv(decision.argv)) if sandbox is not None else decision
    try:
        capture = _run_subprocess_with_budget(
            launch,
            int(budget["stdout_bytes"]),
            int(budget["stderr_bytes"]),
            int(budget["timeout_seconds"]),
            host_credential_env_names=host_credential_env_names,
        )
    except OSError as exc:
        capture = _ExecutionCapture(exit_code=None, error_type=type(exc).__name__, started=False)
    output_dir = _resolve_artifact_dir(request, Path(decision.audit["workspace_root"]))
    return _execution_result_from_capture(result, capture, output_dir, start)


# 类用途: 受控命令排队等准入名额期间收到取消（命令尚未启动）。
class _AdmissionCancelled(Exception):
    pass


# 函数用途: 排队等准入名额时轮询取消；已请求取消就抛出，命令不再启动。
def _raise_if_admission_cancelled() -> None:
    if cancellation_requested():
        raise _AdmissionCancelled()


# 函数用途: 取受控命令准入的 owner 公平份额键：受管用户优先（与各前台入口共用键函数，Q-20），其次本次工作区根，再次工作目录。
def _admission_owner_key(decision: ShellGatewayDecision) -> str:
    from ..user_space.managed_owner_generation import foreground_admission_owner_key

    audit = getattr(decision, "audit", None)
    workspace = audit.get("workspace_root") if isinstance(audit, dict) else None
    return foreground_admission_owner_key(workspace or decision.cwd)


# LLM: stdin 显式关闭且环境走唯一凭据擦洗；宿主来源不能从 decision.audit 或模型 params 反推。
#   T7-03: spawn+采集+回收整段持有前台子进程准入名额（仅 Gateway 托管生效，CLI 立即放行且期限不变），
#   排队时间计入同一墙钟期限；准入超时原样抛 SubprocessAdmissionTimeout，由调用方按未启动的异常记录，
#   排队中取消交回未启动的 cancelled；回收后按 process.poll() 确认退出再归还名额。
# 函数用途: 启动一个非交互受控进程，收集限额输出并在取消或超时时回收，避免读取宿主键盘输入。
def _run_subprocess_with_budget(
    decision: ShellGatewayDecision,
    stdout_limit: int,
    stderr_limit: int,
    timeout_seconds: int,
    *, host_credential_env_names: frozenset[str] = frozenset(),
) -> _ExecutionCapture:
    from ..tooling._subprocess_env_scrub import scrub_subprocess_env

    deadline = time.monotonic() + max(0, timeout_seconds)
    try:
        with global_subprocess_admission().slot(
            owner_key=_admission_owner_key(decision),
            kind="controlled_exec",
            timeout_seconds=max(0, timeout_seconds),
            check_cancelled=_raise_if_admission_cancelled,
        ) as lease:
            process = None
            try:
                if lease.state == "active" and timeout_seconds > 0 and deadline <= time.monotonic():
                    raise SubprocessAdmissionTimeout("Subprocess admission deadline exhausted before launch")
                popen = subprocess.Popen
                if os.name == "posix" and popen is SpawnPopen.__base__:
                    popen = SpawnPopen
                process = popen(
                    decision.argv,
                    cwd=decision.cwd,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=False,
                    env=scrub_subprocess_env(dict(os.environ), host_credential_env_names=host_credential_env_names),
                    start_new_session=os.name != "nt",
                    creationflags=(
                        getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                        if os.name == "nt"
                        else 0
                    ),
                )
                return capture_process_until(process, stdout_limit, stderr_limit, deadline=deadline)
            finally:
                record_lease_process_exit(lease, process)
    except _AdmissionCancelled:
        return _ExecutionCapture(exit_code=None, cancelled=True, started=False)


def capture_process_until(
    process: subprocess.Popen, stdout_limit: int, stderr_limit: int, *, deadline: float
) -> _ExecutionCapture:
    """接管独立进程组的直接子进程和两条原始输出流，共用单一墙钟截止。"""
    capture = _ExecutionCapture(exit_code=None)
    output = _CaptureOutput(stdout_limit, stderr_limit)
    streams = {name: getattr(process, name) for name in ("stdout", "stderr")}
    pump = None
    birth = ""
    try:
        birth = capture_owned_process_birth(process.pid)
        if os.name == "posix":
            # 读权一次交给共享观察器，原 Popen 继续握住退出与进程组身份。
            pump = ProcessPipePump(output, streams)
            try:
                pump.start()
            except RuntimeError as exc:
                output.record_error("stdout", exc)
        else:
            for name, stream in streams.items():
                if stream is None:
                    output.record_eof(name)
        # 给确认退出及最后一次排空留出同一预算的一部分。
        cutoff = deadline - min(.25, max(0, deadline - time.monotonic()) / 4)
        while True:
            capture.cancelled = cancellation_requested()
            if capture.cancelled:
                break
            remaining = cutoff - time.monotonic()
            if remaining <= 0:
                capture.timed_out = True
                break
            if output.error_type:
                capture.error_type = output.error_type
                break
            if output.complete():
                exited = observe_owned_posix_root(process) if os.name == "posix" else process.poll() is not None
                if exited:
                    break
            interval = min(.025, remaining)
            if pump is not None:
                output.wait(interval)
            else:
                _drain_windows_once(process, streams, output, interval)
        _settle_capture(process, birth, capture, deadline)
        if pump is not None:
            # 终止后仍让唯一 reader 收真实 EOF 和最后一批字节。
            pump.wait(max(0, deadline - time.monotonic()))
        else:
            while not output.complete() and (remaining := deadline - time.monotonic()) > 0:
                _drain_windows_once(process, streams, output, min(.025, remaining))
            if not output.complete():
                _drain_windows_once(process, streams, output, 0)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        capture.error_type = type(exc).__name__
        if capture.termination is None:
            _settle_capture(process, birth, capture, deadline)
    finally:
        if pump is not None:
            # 停止观察不代表真实 EOF。由观察器注销并关闭其 dup，调用方不抢关。
            pump.close()
            pump.wait(max(0, deadline - time.monotonic()))
        for stream in streams.values():
            if stream is not None and not stream.closed:
                stream.close()
    output.apply(capture)
    if len(capture.streams_eof) != 2:
        capture.cleanup_required = True
        if capture.termination is not None:
            capture.termination["observed_exit_confirmed"] = capture.termination["confirmed"]
            capture.termination["confirmed"] = False
            capture.termination["coverage"] = "partial_pipe_eof"
    return capture


class _CaptureOutput:
    """只保留每条原始管道的有界预览、总字节量和真实 EOF。"""

    def __init__(self, stdout_limit: int, stderr_limit: int) -> None:
        self._condition = threading.Condition()
        self._limits = {"stdout": stdout_limit, "stderr": stderr_limit}
        self._buffers = {name: bytearray() for name in self._limits}
        self._totals = dict.fromkeys(self._limits, 0)
        self._eof = set()
        self._error_type = ""

    def record_data(self, name: str, data: bytes) -> None:
        with self._condition:
            self._totals[name] += len(data)
            buffer = self._buffers[name]
            buffer.extend(data[:max(0, self._limits[name] - len(buffer))])

    def record_eof(self, name: str) -> None:
        with self._condition:
            self._eof.add(name)
            self._condition.notify_all()

    def record_error(self, _name: str, error: Exception) -> None:
        with self._condition:
            self._error_type = self._error_type or type(error).__name__
            self._condition.notify_all()

    def record_ended(self, _name: str) -> None:
        # 只有 record_eof 能标记实际 read(2) 返回零字节。
        pass

    @property
    def error_type(self) -> str:
        with self._condition:
            return self._error_type

    def complete(self) -> bool:
        with self._condition:
            return len(self._eof) == len(self._limits)

    def at_eof(self, name: str) -> bool:
        with self._condition:
            return name in self._eof

    def wait(self, timeout: float) -> None:
        with self._condition:
            self._condition.wait(timeout)

    def apply(self, capture: _ExecutionCapture) -> None:
        with self._condition:
            capture.streams_eof = tuple(sorted(self._eof))
            capture.error_type = capture.error_type or self._error_type
            capture.stdout, capture.stderr = (bytes(self._buffers[name]) for name in ("stdout", "stderr"))
            capture.stdout_total, capture.stderr_total = (self._totals[name] for name in ("stdout", "stderr"))


def _settle_capture(process, birth: str, capture: _ExecutionCapture, deadline: float) -> None:
    if os.name != "nt" or capture.cancelled or capture.timed_out or capture.error_type:
        try:
            if os.name == "posix" and observe_owned_posix_root(process) is True:
                confirmed, descendants = settle_owned_posix_orphan_group(process, deadline)
                capture.termination = {
                    "method": "pinned_process_group",
                    "confirmed": confirmed,
                    "return_code": process.returncode,
                    "observed_live_descendants": descendants,
                }
            else:
                receipt = terminate_process_tree(process.pid, process, expected_birth_token=birth, deadline=deadline)
                capture.termination = serialize_cleanup_receipt(receipt)
            capture.cleanup_required = not capture.termination["confirmed"]
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            capture.cleanup_required = True
            capture.termination = {"confirmed": False, "error_type": type(exc).__name__}
        capture.termination["root_instance"] = {"pid": process.pid, "birth_token": birth}
    # 实际回收只归原句柄；观察到根退出不意味着已确认后代。
    try:
        capture.exit_code = process.wait(timeout=max(0, deadline - time.monotonic()))
    except subprocess.TimeoutExpired:
        capture.cleanup_required = True
        try:
            process_registry.retain_child_reap(process)
        except RuntimeError:
            capture.error_type = "ForegroundReapCapacityExhausted"


def _drain_windows_once(process, streams, output, wait_seconds) -> None:
    ready = [(name, stream, available) for name, stream in streams.items()
             if stream is not None and not output.at_eof(name)
             and (available := _windows_pipe_available(stream)) is not None]
    if not ready:
        # 仍使用原 Popen 进程句柄等待，不为 Windows 创建 POSIX 观察器。
        if process.returncode is None:
            with contextlib.suppress(subprocess.TimeoutExpired):
                process.wait(timeout=wait_seconds)
        else:
            time.sleep(wait_seconds)
    for name, stream, available in ready:
        try:
            data = os.read(stream.fileno(), min(65536, available)) if available else b""
        except BlockingIOError:
            continue
        if data:
            output.record_data(name, data)
        else:
            output.record_eof(name)


def _windows_pipe_available(stream) -> int | None:
    # PeekNamedPipe 同时兼容 3.11 和 3.12+，不需要启动阻塞 reader 或跨线程关闭文件。
    import ctypes
    import msvcrt
    from ctypes import wintypes

    available = wintypes.DWORD()
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    if kernel.PeekNamedPipe(wintypes.HANDLE(msvcrt.get_osfhandle(stream.fileno())),
                           None, 0, None, ctypes.byref(available), None):
        return available.value or None
    error = ctypes.get_last_error()
    if error in (109, 232):  # ERROR_BROKEN_PIPE / ERROR_NO_DATA
        return 0
    raise ctypes.WinError(error)


def _execution_result_from_capture(
    result: ShellGatewayExecutionResult,
    capture: _ExecutionCapture,
    output_dir: Path,
    start: float,
) -> ShellGatewayExecutionResult:
    output_dir.mkdir(parents=True, exist_ok=True)
    token = _artifact_token(result.decision)
    result.stdout_ref = _write_output(output_dir / f"{token}.stdout.txt", capture.stdout)
    result.stderr_ref = _write_output(output_dir / f"{token}.stderr.txt", capture.stderr)
    result.executed = capture.started
    result.exit_code = capture.exit_code
    result.timed_out = capture.timed_out
    result.cancelled = capture.cancelled
    result.streams_eof = capture.streams_eof
    result.cleanup_required = capture.cleanup_required
    result.termination = capture.termination
    result.error_type = capture.error_type
    result.duration_seconds = round(time.monotonic() - start, 4)
    result.stdout_preview = _decode_preview(capture.stdout)
    result.stderr_preview = _decode_preview(capture.stderr)
    result.stdout_bytes = capture.stdout_total
    result.stderr_bytes = capture.stderr_total
    result.stdout_truncated = capture.stdout_total > len(capture.stdout)
    result.stderr_truncated = capture.stderr_total > len(capture.stderr)
    result.audit_ref = _write_audit(output_dir, result)
    return result


def _resolve_artifact_dir(request: ShellGatewayRequest, workspace: Path) -> Path:
    if not str(request.artifact_dir or "").strip():
        return workspace / "shell_gateway_outputs"
    candidate = Path(request.artifact_dir).expanduser()
    path = candidate.resolve() if candidate.is_absolute() else (workspace / candidate).resolve()
    return path if _is_relative_to(path, workspace) else workspace / "shell_gateway_outputs"


def _write_output(path: Path, data: bytes) -> str:
    if not data:
        return ""
    path.write_bytes(data)
    return str(path)


# LLM: 审计 JSONL 是宿主运行数据：目录缺失按 0700 新建（pdp），文件走私有追加（0600）；argv 从记录里剔除，
#   格式与旧实现逐字节一致。
# 函数用途: 把一次 shell 网关执行的审计记录追加进 output_dir 下的审计账并返回路径。
def _write_audit(output_dir: Path, result: ShellGatewayExecutionResult) -> str:
    audit_path = output_dir / "shell_gateway_audit.jsonl"
    record = asdict(result)
    record["decision"].pop("argv", None)
    append_private_text(audit_path, json.dumps(record, ensure_ascii=False) + "\n")
    return str(audit_path)


def _artifact_token(decision: ShellGatewayDecision) -> str:
    run = str(decision.audit.get("run_id") or "run").replace("/", "_")[:40]
    req = str(decision.audit.get("request_id") or "request").replace("/", "_")[:40]
    return f"shell_{run}_{req}_{int(time.time() * 1000)}"


def _decode_preview(data: bytes) -> str:
    return data[:512].decode("utf-8", errors="replace")
