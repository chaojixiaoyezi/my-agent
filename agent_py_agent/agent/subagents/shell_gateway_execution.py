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
import selectors
import subprocess
import time
from dataclasses import asdict, dataclass
from pathlib import Path

from ..common.cancellation import cancellation_requested
from ..common.json_io import append_private_text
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


# LLM: 计划只认原 grant；凭据来源仅是宿主 keyword 输入，不进入请求正文、决策审计或模型可覆写字段。
# 函数用途: 运行获批的受控命令并存原输出产物，默认剥除宿主自管环境凭据。
def execute_shell_command(
    request: ShellGatewayRequest, *, host_credential_env_names: frozenset[str] = frozenset(),
) -> ShellGatewayExecutionResult:
    decision = plan_shell_command(request)
    result = ShellGatewayExecutionResult(decision=decision)
    if not decision.allowed:
        return result
    start = time.monotonic()
    budget = decision.output_budget
    try:
        capture = _run_subprocess_with_budget(
            decision,
            int(budget["stdout_bytes"]),
            int(budget["stderr_bytes"]),
            int(budget["timeout_seconds"]),
            host_credential_env_names=host_credential_env_names,
        )
    except OSError as exc:
        capture = _ExecutionCapture(exit_code=None, error_type=type(exc).__name__, started=False)
    output_dir = _resolve_artifact_dir(request, Path(decision.audit["workspace_root"]))
    return _execution_result_from_capture(result, capture, output_dir, start)


# LLM: stdin 显式关闭且环境走唯一凭据擦洗；宿主来源不能从 decision.audit 或模型 params 反推。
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
    process = subprocess.Popen(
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


def capture_process_until(
    process: subprocess.Popen, stdout_limit: int, stderr_limit: int, *, deadline: float
) -> _ExecutionCapture:
    """接管独立进程组的直接子进程和两条原始输出流，共用单一墙钟截止。"""
    capture = _ExecutionCapture(exit_code=None)
    buffers = {"stdout": bytearray(), "stderr": bytearray()}
    totals = {"stdout": 0, "stderr": 0}
    limits = {"stdout": stdout_limit, "stderr": stderr_limit}
    eof = set()
    birth = ""
    try:
        birth = capture_owned_process_birth(process.pid)
        with contextlib.ExitStack() as resources:
            streams = {
                name: resources.enter_context(stream)
                for name in buffers if (stream := getattr(process, name)) is not None
            }
            eof.update(buffers.keys() - streams.keys())
            selector = resources.enter_context(selectors.DefaultSelector()) if os.name == "posix" else None
            for name, stream in streams.items():
                if selector is not None:
                    os.set_blocking(stream.fileno(), False)
                    selector.register(stream, selectors.EVENT_READ, name)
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
                if len(eof) == 2:
                    exited = observe_owned_posix_root(process) if os.name == "posix" else process.poll() is not None
                    if exited:
                        break
                _drain_once(selector, streams, buffers, totals, limits, eof,
                            min(.025, remaining), process if os.name == "nt" else None)
            _settle_capture(process, birth, capture, deadline)
            while len(eof) < 2 and (remaining := deadline - time.monotonic()) > 0:
                _drain_once(selector, streams, buffers, totals, limits, eof,
                            min(.025, remaining), process if os.name == "nt" else None)
            if len(eof) < 2:
                _drain_once(selector, streams, buffers, totals, limits, eof, 0,
                            process if os.name == "nt" else None)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        capture.error_type = type(exc).__name__
        if capture.termination is None:
            _settle_capture(process, birth, capture, deadline)
    finally:
        for stream in (process.stdout, process.stderr):
            if stream is not None and not stream.closed:
                stream.close()
    capture.streams_eof = tuple(sorted(eof))
    if len(eof) != 2:
        capture.cleanup_required = True
        if capture.termination is not None:
            capture.termination["observed_exit_confirmed"] = capture.termination["confirmed"]
            capture.termination["confirmed"] = False
            capture.termination["coverage"] = "partial_pipe_eof"
    capture.stdout, capture.stderr = bytes(buffers["stdout"]), bytes(buffers["stderr"])
    capture.stdout_total, capture.stderr_total = totals["stdout"], totals["stderr"]
    return capture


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


def _drain_once(selector, streams, buffers, totals, limits, eof, wait_seconds, windows_process) -> None:
    if selector is not None and selector.get_map():
        ready = [(key.data, key.fileobj, 65536) for key, _ in selector.select(wait_seconds)]
    elif windows_process is not None:
        ready = [(name, stream, available) for name, stream in streams.items() if name not in eof
                 if (available := _windows_pipe_available(stream)) is not None]
        if not ready:
            # Popen.wait uses the actual process handle on Windows, even when the PID is reused.
            if windows_process.returncode is None:
                with contextlib.suppress(subprocess.TimeoutExpired):
                    windows_process.wait(timeout=wait_seconds)
            else:
                time.sleep(wait_seconds)
    else:
        time.sleep(wait_seconds)
        ready = []
    for name, stream, available in ready:
        try:
            data = os.read(stream.fileno(), min(65536, available)) if available else b""
        except BlockingIOError:
            continue
        if not data:
            eof.add(name)
            if selector is not None:
                selector.unregister(stream)
            continue
        totals[name] += len(data)
        buffers[name].extend(data[:max(0, limits[name] - len(buffers[name]))])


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
