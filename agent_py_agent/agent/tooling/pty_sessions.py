# LLM: PTY 使用 process_scope 的执行身份合同；注册表独占容量、启动预留与终止回执，身份不授予访问权限。
#   回收三层网：回合/任务收口（reclaim_pty_sessions，按 owner/thread/task 与 run）、显式停止
#   （request_stop）、空闲兜底（set_idle_timeout_minutes + sweep_idle）。分页器等按键会让命令永不退出，
#   所以每层都必须真的杀进程树，不能只关 fd。
# 模块用途: 提供有界交互终端并按任务归属收回进程；Windows 暂无 ConPTY，不虚报支持。
from __future__ import annotations

"""Bounded interactive PTY sessions using the same shell policy and sandbox gate."""

import json
import logging
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import Future
from concurrent.futures import TimeoutError as FutureTimeout
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Protocol

from ..attempt.sandbox import SandboxHostPolicy
from ..capability._agents_contract_fields import AgentsContractError
from ..capability.agents_source_processes import (
    process_source_change_affects,
    process_source_configurations,
    process_source_configurations_current,
    register_source_registry,
    source_process_boundary,
)
from ..common.cancellation import ToolCancelled, cancellation_requested, raise_if_cancelled
from ..common.fd_wait import fd_ready
from ..common.process_spawn import SpawnPopen
from ..concurrency.daemon_executor import DurableDaemonThreadPoolExecutor
from ..contracts.gates.command_policy import evaluate_command_policy
from ..io.process_pipe_pump import watch_native_reads
from .models import (
    BaseTool,
    CommandInputPolicy,
    EffectResolverPolicy,
    IdempotencyPolicy,
    OutputPolicy,
    ResourceScopePolicy,
    SandboxPolicy,
    ToolAvailability,
    ToolHandlerOutcome,
    ToolInputPolicy,
    ToolModelHints,
    ToolModelSpec,
    ToolRuntimePolicy,
    TrustedParameterBinding,
)
from .process_registry import (
    ProcessTerminationReceipt,
    terminate_process_tree,
)
from .process_scope import ProcessExecutionScope, process_access_scope
from .pty_process_lifecycle import PtyOwnedProcess
from .sandbox import SandboxUnavailable
from .shell import (
    ShellTool,
    _sandbox_exec,
    _sandbox_network_plan,
    _sandbox_protected_write_paths,
    _sandbox_read_roots,
    _sandbox_write_roots,
    _subprocess_text_env,
    parse_shell_command,
)
from .write_boundary import SandboxWriteProtection

# PTY 会话最多 32 个：防失控并发把资源占满。
_MAX_SESSION_COUNT = 32


class PtySessionLimitError(OSError):
    """当活跃 PTY 会话数达到单 owner 或进程全局上限时抛出的结构化异常。"""

    def __init__(
        self,
        message: str,
        *,
        scope: str,
        limit: int,
        active_count: int,
        owner_id: str = "",
    ) -> None:
        super().__init__(message)
        self.scope = scope
        self.limit = limit
        self.active_count = active_count
        self.owner_id = owner_id


def _session_owner_key(session: PtySession) -> str:
    owner_id = str(getattr(session, "owner_id", "") or "").strip()
    if owner_id:
        return owner_id
    exec_scope = getattr(session, "execution_scope", None)
    exec_home = str(getattr(exec_scope, "owner_home", "") or "").strip()
    if exec_home:
        return exec_home
    access_scope = getattr(session, "access_scope", None)
    return str(getattr(access_scope, "owner_home", "") or "").strip()
# PTY 输出缓冲上限 1 MiB：防输出积压撑爆内存。
_MAX_BUFFER_BYTES = 1_000_000
# PTY 单次写入最多 64 KiB：控制单次写入体积。
_MAX_WRITE_BYTES = 64_000
# PTY 写入超时 5 秒：慢终端不无限等，防写操作卡死。
_WRITE_TIMEOUT_SECONDS = 5.0
# PTY 会话单次读取默认 32000 字节：平衡吞吐与响应延迟。
_DEFAULT_READ_BYTES = 32_000
# PTY 终端列数上限 1000：防畸形尺寸请求。
_MAX_TERMINAL_COLUMN_COUNT = 1000
# PTY 终端行数上限 1000：防畸形尺寸请求。
_MAX_TERMINAL_ROW_COUNT = 1000
# 空闲兜底巡检间隔上限 30 秒：默认 30 分钟的空闲阈值不需要更密的检查。
_IDLE_SWEEP_INTERVAL_SECONDS = 30.0
# 空闲巡检间隔下限 0.5 秒：测试/极小阈值时也要有界，不把巡检打成忙循环。
_MIN_IDLE_SWEEP_INTERVAL_SECONDS = 0.5


# LLM: 访问快照/执行归属/可选空闲超时分别冻结；None才继承注册表默认，close_lock串行终止，回执确认后才宣称已停止。
# 类用途: 保存终端进程、增量输出、权限与所属执行，允许模型回合结束后仍按任务收口。
@dataclass
class PtySession:
    session_id: str
    command: str
    process: subprocess.Popen
    master_fd: int
    started_at: float
    last_active_at: float
    access_scope: PtyAccessScope
    execution_scope: ProcessExecutionScope = field(default_factory=ProcessExecutionScope)
    output: bytearray = field(default_factory=bytearray)
    base_cursor: int = 0
    next_cursor: int = 0
    lock: threading.Lock = field(default_factory=threading.Lock)
    write_lock: threading.Lock = field(default_factory=threading.Lock)
    read_lock: threading.Lock = field(default_factory=threading.Lock)
    io_condition: threading.Condition = field(default_factory=threading.Condition)
    io_users: int = 0
    fd_closing: bool = False
    retiring: bool = field(default=False, init=False, repr=False)
    activity_generation: int = field(default=0, init=False, repr=False)
    close_lock: threading.Lock = field(default_factory=threading.Lock)
    closed: bool = False
    termination: ProcessTerminationReceipt | None = None
    source_configurations: tuple = ()
    retirement_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    retirement_future: Future | None = field(default=None, repr=False)
    # macOS 上父进程保留的一份 slave FD（-1 表示未保留），与 master 一起在尾部排空后关闭。
    tail_hold_fd: int = -1
    idle_timeout_seconds: float | None = None
    # 保持 resize 返回原会话的契约；额外携带同一次 FD 借用内的内核读回值。
    resize_readback: tuple[int, int] | None = None
    owner_id: str = ""
    gateway_stop_requested: bool = field(default=False, init=False, repr=False, compare=False)
    output_sanitizer: object | None = field(default=None, kw_only=True, repr=False, compare=False)
    egress_plan: object | None = field(default=None, kw_only=True, repr=False, compare=False)

    def _record_activity(self) -> None:
        # 调用方持 io_condition。退役后仍保留可读历史及退出尾部。
        if not self.retiring:
            self.last_active_at = time.time()
            self.activity_generation += 1

    def append(self, chunk: bytes) -> None:
        with self.io_condition:
            self._record_activity()
        with self.lock:
            if self.output_sanitizer is not None:
                chunk = self.output_sanitizer.feed(chunk)
            self.output.extend(chunk)
            self.next_cursor += len(chunk)
            overflow = len(self.output) - _MAX_BUFFER_BYTES
            if overflow > 0:
                del self.output[:overflow]
                self.base_cursor += overflow

    def read(self, cursor: int, max_bytes: int) -> tuple[bytes, int, bool]:
        with self.io_condition:
            self._record_activity()
        with self.lock:
            requested = max(0, int(cursor))
            truncated = requested < self.base_cursor
            start = max(requested, self.base_cursor) - self.base_cursor
            chunk = bytes(self.output[start : start + max_bytes])
            next_cursor = max(requested, self.base_cursor) + len(chunk)
            return chunk, next_cursor, truncated


# LLM: 此不可变值是PTY归属和文件系统边界的唯一比较键；人格根、拒写根和网络上界必须一起保留。
# 类用途: 冻结 PTY 启动时的 owner、可读、可写和受保护路径。
@dataclass(frozen=True)
class PtyAccessScope:
    owner_home: str
    conversation_id: str
    write_roots: tuple[str, ...] | None
    read_roots: tuple[str, ...] | None
    protected_write_paths: tuple[str, ...] | None
    write_scope_denied_roots: tuple[str, ...] = ()
    network_access: bool = True
    protected_persona_root: str = ""
    foreground_admin_full_access: bool = field(default=False, kw_only=True)
    host_exclusive_paths: tuple[str, ...] = field(default=(), kw_only=True)


class _PtyReadableProcess(Protocol):
    # LLM: 读取处理器独立调用两次，不能以缓存结果合并状态与退出码观察。
    # 函数用途: 观察进程退出状态。
    def poll(self) -> int | None: ...


class PtyReadableSession(Protocol):
    """只暴露读取和退出观察，不把注册表、FD 或写入能力交给读取侧。"""

    # LLM: 只提供 poll 观察，不授予终止、写入或底层 FD 访问权。
    # 函数用途: 返回可读会话的进程观察面。
    @property
    def process(self) -> _PtyReadableProcess: ...
    # LLM: 处理器已完成整数转换和字节预算裁剪；实现保留增量游标语义。
    # 函数用途: 返回有界输出、下一游标和截断标记。
    def read(self, cursor: int, max_bytes: int) -> tuple[bytes, int, bool]: ...


class PtyReadableSessionResolver(Protocol):
    """可信宿主按完整访问范围解析；默认注册表继续核对范围和来源版本。"""

    # LLM: 可信实现须按完整 scope 和来源有效性拒绝不可读会话；模型参数不能选实现。
    # 函数用途: 解析当前权限下的只读终端句柄。
    def __call__(self, session_id: str, access_scope: PtyAccessScope) -> PtyReadableSession | None: ...


# LLM: 一次 PTY 启动的沙箱输入原样收拢，不做任何推断；字段与 tooling/shell._sandbox_exec 的同名参数一一对应，
#   private_roots 是拒读的宿主根；凭据来源仅由 Shell 的宿主选项传入，不能读模型参数或削弱擦洗上界。
# 类用途: 把 owner、读写根、受保护路径和私有根作为一个整体交给 _spawn。
@dataclass(frozen=True)
class _PtySandboxInputs:
    owner_home: object = None
    write_roots: tuple[Path, ...] | None = None
    read_roots: tuple[Path, ...] | None = None
    protected_write_paths: tuple[Path, ...] | None = None
    private_roots: tuple[object, ...] = ()
    write_scope_denied_roots: tuple[Path, ...] = ()
    network_access: bool = True
    host_credential_env_names: frozenset[str] = field(default_factory=frozenset, repr=False)
    protected_persona_root: object = None
    full_access_other_owner_homes: str = "read_only"
    foreground_admin_full_access: bool = field(default=False, kw_only=True)
    host_exclusive_paths: tuple[Path, ...] = field(default=(), kw_only=True)
    host_output_redaction: object | None = field(default=None, kw_only=True, repr=False, compare=False)
    # Layer 3：本次启动的出站规划（shell._sandbox_network_plan）；None 时沿 network_access，argv 逐字节不变。
    #   network_access 仍是会话访问范围的一部分（后续读写按同一值重建范围），出站规划只影响沙箱本身。
    egress_plan: object | None = field(default=None, kw_only=True, repr=False, compare=False)


# LLM: 继承原宿主环境/网络上界，只增加独立人格根与会话空闲超时；由Shell宿主装配，不能从模型参数构造许可。
# 类用途: 在原host_policy参数内同时携带PTY所需的来源保护根与会话空闲超时，避免继续增长启动参数。
@dataclass(frozen=True)
class PtyHostPolicy(SandboxHostPolicy):
    host_output_redaction: object | None = field(default=None, kw_only=True, repr=False, compare=False)
    # Layer 3：本次启动的出站规划；None 时沿 network_access。
    egress_plan: object | None = field(default=None, kw_only=True, repr=False, compare=False)
    protected_persona_root: object = None
    idle_timeout_seconds: float | None = None
    max_sessions: int | None = None
    max_sessions_per_owner: int | None = None


# LLM: 预留和取消标记共用 registry 锁；取消只命中当时的启动，不阻止用户后续显式恢复。
#   spawned 只在 Popen 返回进程后置位：从未置位的预留才能被正面证明"未启动"，不靠缺行推断。
# 类用途: 在 Popen 尚未返回时保留执行归属，让明确的资源停止请求覆盖尚未完成的启动。
@dataclass
class _PtyStart:
    execution_scope: ProcessExecutionScope
    cancelled: bool = False
    spawned: bool = False
    owner_id: str = ""


# LLM: 宿主停止事务选中的一代PTY清理义务；只存选中时冻结的执行范围/出生身份与宿主消费者（只含存储定位和不可变身份）。
#   预留出生时在登记同锁内交接出生身份，正面未启动时置not_started；全部消费者确认持久化前原证明对象不被历史上限淘汰。
# 类用途: 保留一个已选PTY的原退出/未启动证明，直到原取消账确认收到。
@dataclass
class _PtyCleanupProof:
    session_id: str
    execution_scope: ProcessExecutionScope
    identity: dict | None = None
    consumers: list = field(default_factory=list)
    delivering: list = field(default_factory=list, init=False)
    not_started: bool = False
    stop_operations: dict[str, Any] = field(default_factory=dict)


@dataclass
class _PtyStopCheckpoint:
    close_requested: bool
    checkpoint_requested: bool = False


# 宿主停止事务在冻结前绑定的清理证明消费者；仅本线程本次request_stop的准确选择可见，不进入模型参数。
_cleanup_proof_binding = threading.local()


# LLM: 仅宿主取消事务在冻结资源时使用；词法范围内本线程的request_stop在注册表锁内、异步停止前把消费者绑到准确选择。
# 函数用途: 为本次资源冻结绑定PTY清理证明消费者，退出范围后恢复原绑定。
@contextmanager
def bind_cleanup_proof_consumer(consumer):
    previous = getattr(_cleanup_proof_binding, "consumer", None)
    _cleanup_proof_binding.consumer = consumer
    try:
        yield
    finally:
        _cleanup_proof_binding.consumer = previous


# LLM: 先规范全部宿主路径再比会话权限；缺失列表保持未声明语义，不能误变成空拒绝列表或从模型参数补根。
# their distinct "not constrained by this field" meaning instead of becoming empty deny lists.
# 函数用途: 把工具边界规范成可稳定比较的 PTY 权限快照。
def _pty_access_scope(
    owner_home: object,
    write_roots: tuple[Any, ...] | None,
    read_roots: tuple[Any, ...] | None = None,
    protected_write_paths: tuple[Any, ...] | None = None,
    run_scope: object = None,
    *, write_scope_denied_roots: tuple[Path, ...] = (), network_access: bool = True,
    protected_persona_root: object = None,
    foreground_admin_full_access: bool = False,
    host_exclusive_paths: tuple[Path, ...] = (),
) -> PtyAccessScope:
    owner = ""
    if owner_home:
        owner = str(Path(owner_home).expanduser().resolve(strict=False))
    normalized_roots = None
    if write_roots is not None:
        normalized_roots = tuple(
            sorted({str(Path(root).expanduser().resolve(strict=False)) for root in write_roots})
        )
    normalized_read_roots = None
    if read_roots is not None:
        normalized_read_roots = tuple(
            sorted({str(Path(root).expanduser().resolve(strict=False)) for root in read_roots})
        )
    normalized_protected = ()
    if protected_write_paths is not None:
        normalized_protected = tuple(
            sorted(
                {
                    str(Path(root).expanduser().resolve(strict=False))
                    for root in protected_write_paths
                }
            )
        )
    return PtyAccessScope(
        owner_home=owner,
        foreground_admin_full_access=foreground_admin_full_access is True,
        host_exclusive_paths=tuple(sorted(str(Path(path).resolve(strict=False)) for path in host_exclusive_paths)) if foreground_admin_full_access is True else (),
        conversation_id=process_access_scope(run_scope, owner).conversation_id,
        write_roots=normalized_roots,
        read_roots=normalized_read_roots,
        protected_write_paths=normalized_protected,
        write_scope_denied_roots=tuple(sorted({str(Path(root).resolve(strict=False)) for root in write_scope_denied_roots})),
        network_access=network_access,
        protected_persona_root=str(Path(protected_persona_root).expanduser().resolve(strict=False)) if protected_persona_root else "",
    )


# LLM: 模型访问核对 PtyAccessScope；宿主停止按独立执行身份冻结当前句柄和预留，不扫目录猜归属。
# 类用途: 管理有界终端及其启动、停止竞态，防止跨用户、会话或任务误停。
class PtySessionRegistry:
    # LLM: 创建中也占容量；历史最多保留最近一批终态，计数 ID 不在 clear 后复用。
    # 函数用途: 初始化唯一会话表和并发创建预留。
    def __init__(
        self,
        *,
        max_sessions: int | None = None,
        max_sessions_per_owner: int | None = None,
    ) -> None:
        self._sessions: dict[str, PtySession] = {}
        self._counter = 0
        self._lock = threading.Lock()
        self._pending_starts: dict[str, _PtyStart] = {}
        # 宿主取消选中、尚未确认持久化的清理证明；退役后不占活跃容量，也不计入无关会话的历史上限。
        self._stop_pid = os.getpid()
        self._stop_registry_id = os.urandom(16).hex()
        self._cleanup_proofs: dict[str, _PtyCleanupProof] = {}
        self._stop_checkpoints: dict[str, _PtyStopCheckpoint] = {}
        # 仅供未指定会话超时的直接调用继承；工具装配不再改它，巡检在正超时会话登记后惰性启动。
        self.idle_timeout_seconds = 0.0
        self._idle_thread: threading.Thread | None = None
        self.max_sessions = (
            None if max_sessions is None or isinstance(max_sessions, bool) else max(0, int(max_sessions))
        )
        self.max_sessions_per_owner = (
            None
            if max_sessions_per_owner is None or isinstance(max_sessions_per_owner, bool)
            else max(0, int(max_sessions_per_owner))
        )
        register_source_registry(self)

    # LLM: 容量和执行身份一起预留；宿主来源及会话超时随spawn冻结，不入模型参数，不修改进程默认超时。
    # 函数用途: 有界创建终端，让明确的资源停止请求可以命中尚未完成的启动。
    def start(
        self,
        command: str,
        target,
        owner_home: object = None,
        write_roots: tuple[Path, ...] | None = None,
        read_roots: tuple[Path, ...] | None = None,
        write_protection: SandboxWriteProtection | None = None,
        run_scope: object = None,
        *,
        host_policy: SandboxHostPolicy | None = None,
    ) -> PtySession:
        host_policy = host_policy or SandboxHostPolicy()
        idle_timeout_seconds = getattr(host_policy, "idle_timeout_seconds", None)
        if os.name == "nt":
            raise OSError("PTY_UNAVAILABLE: Windows requires a ConPTY backend")
        raise_if_cancelled()
        execution_scope = ProcessExecutionScope.from_run_scope(run_scope, owner_home)
        default_per_owner_limit = 8
        raw_global = self.max_sessions if self.max_sessions is not None else getattr(host_policy, "max_sessions", None)
        if raw_global is None or isinstance(raw_global, bool):
            global_limit = max(0, int(_MAX_SESSION_COUNT))
        else:
            global_limit = max(0, int(raw_global))
        raw_owner = (
            self.max_sessions_per_owner
            if self.max_sessions_per_owner is not None
            else getattr(host_policy, "max_sessions_per_owner", None)
        )
        if raw_owner is None or isinstance(raw_owner, bool):
            per_owner_limit = default_per_owner_limit
        else:
            per_owner_limit = max(0, int(raw_owner))
        owner_scope = process_access_scope(run_scope, owner_home)
        owner_key = str(owner_scope.owner_id or owner_scope.owner_home or "").strip()
        with self._lock:
            _prune_finished_sessions(
                self,
                keep_count=global_limit if global_limit > 0 else max(1, int(_MAX_SESSION_COUNT)),
            )
            active_sessions = [
                session for session in self._sessions.values() if not _source_resource_retired(session)
            ]
            if owner_key and per_owner_limit > 0:
                owner_active = (
                    sum(1 for session in active_sessions if _session_owner_key(session) == owner_key)
                    + sum(1 for pending in self._pending_starts.values() if pending.owner_id == owner_key)
                )
                if owner_active >= per_owner_limit:
                    raise PtySessionLimitError(
                        f"PTY_SESSION_LIMIT: active per-owner session limit is {per_owner_limit}",
                        scope="owner",
                        limit=per_owner_limit,
                        active_count=owner_active,
                        owner_id=owner_key,
                    )
            if global_limit > 0:
                global_active = len(active_sessions) + len(self._pending_starts)
                if global_active >= global_limit:
                    raise PtySessionLimitError(
                        f"PTY_SESSION_LIMIT: active session limit is {global_limit}",
                        scope="global",
                        limit=global_limit,
                        active_count=global_active,
                        owner_id=owner_key,
                    )
            self._counter += 1
            session_id = f"pty-{self._counter}-{int(time.time())}"
            self._pending_starts[session_id] = _PtyStart(execution_scope, owner_id=owner_key)
        try:
            protection = write_protection or SandboxWriteProtection()
            sandbox = _PtySandboxInputs(owner_home, write_roots, read_roots, protection.absolute_paths,
                                        host_policy.private_roots, protection.denied_roots, host_policy.network_access,
                                        host_policy.host_credential_env_names, getattr(host_policy, "protected_persona_root", None),
                                        host_policy.full_access_other_owner_homes,
                                        foreground_admin_full_access=host_policy.foreground_admin_full_access is True and not owner_home and not host_policy.exact_read_scope,
                                        host_exclusive_paths=host_policy.host_exclusive_paths if host_policy.foreground_admin_full_access is True else (),
                                        host_output_redaction=getattr(host_policy, "host_output_redaction", None),
                                        egress_plan=getattr(host_policy, "egress_plan", None))
            return self._spawn(session_id, command, target, sandbox, run_scope, idle_timeout_seconds)
        finally:
            with self._lock:
                launch = self._pending_starts.pop(session_id, None)
                proof = self._cleanup_proofs.get(session_id)
                if (proof is not None and launch is not None and not launch.spawned
                        and session_id not in self._sessions):
                    # Popen从未返回进程：被选中的这次预留正面证明未启动，交接给原清理证明。
                    proof.not_started = True
            if proof is not None:
                # 出生即取消或从未启动的选择没有排空线程；检查点在独立线程，不持调用方的来源/工具锁。
                _start_cleanup_proof_checkpoint(self, session_id)

    # LLM: Popen前后核对同一预留；环境仍经Shell擦洗，超时随会话登记，取消的迟到进程仍终止，仅正超时会话启巡检。
    # 函数用途: 启动 PTY 并排空输出，封住启动期间收到停止后留下孤儿进程的窗口。
    def _spawn(self, session_id, command, target, sandbox: _PtySandboxInputs, run_scope,
               idle_timeout_seconds: float | None = None) -> PtySession:
        import pty

        owner_home = sandbox.owner_home
        egress_plan = sandbox.egress_plan
        registered = False
        try:
            with ExitStack() as startup:
                release_egress = getattr(egress_plan, "release", None)
                if release_egress is not None:
                    startup.callback(release_egress)
                source_owner = sandbox.protected_persona_root or owner_home
                full_access = not bool(owner_home)
                source_configurations = process_source_configurations(source_owner, full_access=full_access)
                access_scope = _pty_access_scope(
                    owner_home,
                    sandbox.write_roots,
                    sandbox.read_roots,
                    sandbox.protected_write_paths,
                    run_scope,
                    write_scope_denied_roots=sandbox.write_scope_denied_roots,
                    network_access=sandbox.network_access,
                    protected_persona_root=sandbox.protected_persona_root,
                    foreground_admin_full_access=sandbox.foreground_admin_full_access,
                    host_exclusive_paths=sandbox.host_exclusive_paths,
                )
                provision_netns = getattr(egress_plan, "provision_netns", None)
                if provision_netns is not None and sandbox.network_access:
                    try:
                        provision_netns()
                    except Exception as exc:
                        from ..attempt.netns_egress import NetnsEgressError

                        if isinstance(exc, NetnsEgressError):
                            raise SandboxUnavailable(f"SANDBOX_UNAVAILABLE: {exc.code}") from exc
                        raise
                effective_netns = getattr(egress_plan, "effective_netns_plan", None)
                netns_egress_plan = (
                    None
                    if egress_plan is None or not sandbox.network_access
                    else (effective_netns() if effective_netns is not None else getattr(egress_plan, "netns_plan", None))
                )
                exec_arg, use_shell = _sandbox_exec(
                    command,
                    target,
                    owner_home,
                    sandbox.protected_persona_root,
                    write_roots=sandbox.write_roots,
                    read_roots=sandbox.read_roots,
                    write_protection=SandboxWriteProtection(tuple(sandbox.protected_write_paths or ()), sandbox.write_scope_denied_roots),
                    host_policy=SandboxHostPolicy(sandbox.private_roots,
                                                  sandbox.network_access if sandbox.egress_plan is None
                                                  else sandbox.network_access and sandbox.egress_plan.network_access,
                                                  host_credential_env_names=sandbox.host_credential_env_names if sandbox.foreground_admin_full_access else frozenset(),
                                                  full_access_other_owner_homes=sandbox.full_access_other_owner_homes,
                                                  foreground_admin_full_access=sandbox.foreground_admin_full_access,
                                                  host_exclusive_paths=sandbox.host_exclusive_paths,
                                                  egress_route=None if sandbox.egress_plan is None else sandbox.egress_plan.route,
                                                  netns_egress_plan=netns_egress_plan),
                )
                env = _subprocess_text_env(
                    owner_home, hidden_roots=tuple(str(root) for root in sandbox.private_roots),
                    sandboxed=True, host_credential_env_names=sandbox.host_credential_env_names,
                    foreground_admin_full_access=sandbox.foreground_admin_full_access,
                )
                from .host_output_redaction import HostOutputStreamRedactor
                redaction = sandbox.host_output_redaction
                sanitizer = HostOutputStreamRedactor(secret_values=redaction.snapshot.secret_values) if redaction is not None else None

                master_fd, slave_fd = pty.openpty()
                startup.callback(os.close, master_fd)
                startup.callback(os.close, slave_fd)
                os.set_blocking(master_fd, False)
                # CAS 可能在沙箱准备期间变化。复核到原子进程登记之间只借用来源读侧，
                # 既挡住相关换代，也让别的终端在 Popen 的平台调用期间继续核验和写入。
                with source_process_boundary(admission="launch", owner_home=source_owner, full_access=full_access):
                    if process_source_configurations(source_owner, full_access=full_access) != source_configurations:
                        raise AgentsContractError("AGENTS_SOURCE_IDENTITY_CHANGED", "configuration")
                    with self._lock:
                        launch = self._pending_starts[session_id]
                        if launch.cancelled:
                            raise ToolCancelled("PTY 启动已被取消")
                    raise_if_cancelled()
                    popen = subprocess.Popen
                    if os.name == "posix" and popen is SpawnPopen.__base__:
                        popen = SpawnPopen
                    process = popen(
                        exec_arg, shell=use_shell, cwd=str(target),
                        stdin=slave_fd, stdout=slave_fd, stderr=slave_fd,
                        start_new_session=True, close_fds=True, env=env,
                    )
                    launch.spawned = True
                    session = PtySession(
                        output_sanitizer=sanitizer,
                        egress_plan=egress_plan,
                        session_id=session_id,
                        command=command,
                        process=PtyOwnedProcess(process),
                        tail_hold_fd=slave_fd,
                        master_fd=master_fd,
                        started_at=time.time(),
                        last_active_at=time.time(),
                        access_scope=access_scope,
                        execution_scope=launch.execution_scope,
                        source_configurations=source_configurations,
                        idle_timeout_seconds=idle_timeout_seconds,
                        owner_id=launch.owner_id,
                    )
                    with self._lock:
                        self._sessions[session_id] = session
                        cancelled = launch.cancelled
                        proof = self._cleanup_proofs.get(session_id)
                        if proof is not None and proof.identity is None:
                            proof.identity = _pty_identity(session)
                    registered = True
                    startup.pop_all()
                    if not cancelled and not cancellation_requested():
                        _release_parent_slave(session)
                        bind_egress = getattr(egress_plan, "bind_process", None)
                        if bind_egress is not None:
                            bind_egress(process)
                        self._drain(session)
            # H17D-05：空闲巡检的启动属于本会话登记的收口范围：线程起不来（如 RuntimeError: can't start new thread）时，
            #   已登记、已在排空的会话随下方兜底一起关闭再上抛，不留下调用方不知道、也没有空闲兜底的终端。
            if not cancelled and not cancellation_requested():
                _ensure_sweeper_started(self)
        except BaseException:
            if registered:
                try:
                    self.close(session_id)
                except Exception:
                    logging.getLogger(__name__).exception("PTY_READER_START_CLEANUP_FAILED")
            raise
        if cancelled or cancellation_requested():
            self.close(session_id)
            raise ToolCancelled("PTY 启动已被取消")
        return session

    # LLM: Listing is an exact-scope projection over the bounded in-memory registry; never expose
    # sessions from another owner/conversation or use session-id knowledge as authorization.
    # 函数用途: 列出当前可信用户会话能访问的交互终端，包括已结束终端的真实状态。
    def list(self, access_scope: PtyAccessScope) -> list[PtySession]:
        with self._lock:
            sessions = [
                session
                for session in self._sessions.values()
                if session.access_scope == access_scope
            ]
        return sorted(sessions, key=lambda item: (item.started_at, item.session_id))

    # LLM: 先核原权限键和完整CAS；有写期限时内层锁与清退等待均不得重置预算，退役继续由原session负责。
    # 函数用途: 取得仍有效的会话；失效句柄拒绝复用，并在调用预算内请求原资源退出。
    def get(self, session_id: str, access_scope: PtyAccessScope | None = None, *, deadline=None) -> PtySession | None:
        session = _session_in_scope(self, session_id, access_scope, deadline=deadline)
        if session is None:
            return None
        owner_home = session.access_scope.protected_persona_root or session.access_scope.owner_home
        full_access = not bool(session.access_scope.owner_home)
        with source_process_boundary(deadline=deadline, admission="lookup", owner_home=owner_home,
                                     full_access=full_access):
            if process_source_configurations_current(session.source_configurations, owner_home=owner_home,
                                                     full_access=full_access):
                return session
        if deadline is None:
            self.close(session_id, access_scope)
        else:
            _retire_stale_for_write(self, session, deadline)
        return None

    # LLM: 通知仅进入原注册表；相关依赖完整CAS不同才处理，跨owner不擅自停止，未确认抛错阻止提交。
    # 函数用途: 切源前清退本注册表持有的旧版本PTY。
    def retire_agents_source(self, owner_home, proposed_cas):
        _retire_source_sessions(self, owner_home, proposed_cas)

    # LLM: 来源准入、write_lock和实际输入共用原deadline；FD借用允许输出排空，累计字节不被事后poll抹掉。
    # 函数用途: 分段写完一份输入，锁等待/背压共用五秒期限；未写或部分写入均带明确字节数。
    def write(
        self,
        session_id: str,
        data: bytes,
        access_scope: PtyAccessScope | None = None,
    ) -> PtySession | None:
        deadline, written = time.monotonic() + _WRITE_TIMEOUT_SECONDS, 0
        session = _get_session_for_write(self, session_id, access_scope, deadline)
        if session is None:
            return None
        while not session.write_lock.acquire(timeout=0.02):
            _check_write_deadline(deadline, written)
        try:
            if session.closed or session.process.poll() is not None:
                raise PtyWriteError("COMMAND_FAILED", 0)
            with _borrow_session_fd(session, deadline=deadline, activity=True):
                _write_session_bytes(session, data, deadline)
        except PtyWriteError:
            raise
        except OSError as exc:
            raise PtyWriteError("COMMAND_FAILED", 0) from exc
        finally:
            session.write_lock.release()
        return session

    # LLM: TIOCSWINSZ/TIOCGWINSZ 共用 FD 借用；保留原 PtySession 返回值和旧调用方属性访问。
    # 函数用途: 调整终端并在返回会话的 resize_readback 中附加实际行列，不用输入参数冒充读回值。
    def resize(
        self,
        session_id: str,
        columns: int,
        rows: int,
        access_scope: PtyAccessScope | None = None,
    ) -> PtySession | None:
        session = self.get(session_id, access_scope)
        if session is None or session.closed or session.process.poll() is not None:
            return session
        import fcntl
        import struct
        import termios

        packed = struct.pack("HHHH", rows, columns, 0, 0)
        with _borrow_session_fd(session, activity=True):
            if session.closed or session.process.poll() is not None:
                return session
            fcntl.ioctl(session.master_fd, termios.TIOCSWINSZ, packed)
            actual = fcntl.ioctl(session.master_fd, termios.TIOCGWINSZ, struct.pack("HHHH", 0, 0, 0, 0))
            actual_rows, actual_columns, _, _ = struct.unpack("HHHH", actual)
            session.resize_readback = (actual_columns, actual_rows)
        return session

    # LLM: 终止复用进程树和 PID 实例核对；重复 close 串行，未确认退出保留句柄和真实状态。
    # 函数用途: 关闭当前权限允许的终端及其后代，保存退出核对回执。
    def close(
        self,
        session_id: str,
        access_scope: PtyAccessScope | None = None,
    ) -> PtySession | None:
        session = _session_in_scope(self, session_id, access_scope)
        if session is None:
            return None
        was_retired = _source_resource_retired(session)
        _close_known_session(session)
        if not was_retired and _source_resource_retired(session):
            with self._lock:
                proof = self._cleanup_proofs.get(session_id)
                notify = proof is not None and bool(proof.consumers)
            if notify:
                _start_cleanup_proof_checkpoint(self, session_id)
        return session

    # LLM: 使用process_scope精确选择；父进程退出不免除后代责任，全部未退役原资源均可被停止。
    #   宿主绑定了清理证明消费者时，同一注册表锁内、异步停止前把它与选中时的不可变出生身份绑到准确选择（含预留）。
    # 函数用途: 冻结任务的终端与启动预留，登记异步清退，不扫描后来恢复的新资源。
    def request_stop(self, *, owner_home: object, thread_id: str = "", task_id: str = "",
                     run_id: str = "", attempt_id: str = "") -> tuple[str, ...]:
        if not owner_home or not ((thread_id and task_id) or run_id):
            return ()
        target = ProcessExecutionScope(
            owner_home=str(Path(str(owner_home)).expanduser().resolve(strict=False)),
            thread_id=thread_id, root_task_id=task_id, run_id=run_id, attempt_id=attempt_id,
        )
        consumer = getattr(_cleanup_proof_binding, "consumer", None)

        with self._lock:
            pending = [key for key, launch in self._pending_starts.items()
                       if launch.execution_scope.matches(target)]
            for key in pending:
                self._pending_starts[key].cancelled = True
            sessions = [session for session in self._sessions.values()
                        if session.execution_scope.matches(target) and not _source_resource_retired(session)]
            if consumer is not None:
                for key in pending:
                    _bind_cleanup_proof(self, key, self._pending_starts[key].execution_scope, None, consumer)
                for session in sessions:
                    _bind_cleanup_proof(self, session.session_id, session.execution_scope,
                                        _pty_identity(session), consumer)
            for session in sessions:
                state = self._stop_checkpoints.get(session.session_id)
                if state is None:
                    _start_stop_checkpoint_thread_locked(self, session.session_id, close_session=True)
                else:
                    # 上轮关闭还未确认时，原工位负责接住本次重试。
                    state.close_requested = True
        return tuple(dict.fromkeys([*pending, *(session.session_id for session in sessions)]))

    def freeze_stop_refs(self, scopes) -> list[dict]:
        """受理时冻结原终端和已取得编号的启动预留，不触发关闭。"""
        if os.getpid() != self._stop_pid:
            raise RuntimeError("不能使用由其他进程创建的 PTY 注册表")
        targets = {(s.owner_home, s.thread_id, s.run_id, s.root_task_id, s.attempt_id) for s in scopes
                   if s.owner_home and s.thread_id and s.run_id}
        with self._lock:
            refs = []
            for sid, item in (*self._pending_starts.items(), *self._sessions.items()):
                scope = item.execution_scope
                if not any((scope.owner_home, scope.thread_id, scope.run_id, root, attempt) in targets
                           for root in ("", scope.root_task_id) for attempt in ("", scope.attempt_id)):
                    continue
                session = self._sessions.get(sid)
                if session is not None and (item is not session or _source_resource_retired(session)):
                    continue
                refs.append({"registry_id": self._stop_registry_id, "session_id": sid, "scope": asdict(scope),
                             "pid": session.process.pid if session else 0, "started_at": session.started_at if session else 0})
        return refs

    def _stop_ref_state_locked(self, ref):
        sid = ref["session_id"]
        session = self._sessions.get(sid)
        pending = self._pending_starts.get(sid)
        if session is not None:
            if not _frozen_pty_matches(ref, _pty_identity(session)):
                return "unknown"
            if _source_resource_retired(session):
                return "retired"
            return "requested" if session.gateway_stop_requested or (pending and pending.cancelled) else "selected"
        if pending is not None and not ref["pid"] and ref["scope"] == asdict(pending.execution_scope):
            return "requested" if pending.cancelled else "selected"
        proof = self._cleanup_proofs.get(sid)
        if (proof and proof.not_started and proof.identity is None and not ref["pid"]
                and ref["scope"] == asdict(proof.execution_scope)):
            return "not_started"
        return "unknown"

    def owns_stop_ref(self, ref):
        return (os.getpid() == self._stop_pid and valid_stop_ref(ref)
                and ref["registry_id"] == self._stop_registry_id)

    def stop_ref_state(self, ref: dict) -> str:
        if not self.owns_stop_ref(ref):
            return "unknown"
        with self._lock:
            return self._stop_ref_state_locked(ref)

    def hold_stop_refs(self, refs, *, operation_id: str, consumer=None) -> None:
        """已持久受理的操作保留其原证明，直到该操作已落盘的退出回执确认接收。"""
        if not operation_id or os.getpid() != self._stop_pid:
            return
        ready = []
        with self._lock:
            for ref in refs:
                if not self.owns_stop_ref(ref):
                    continue
                state = self._stop_ref_state_locked(ref)
                if state == "unknown":
                    continue
                sid = ref["session_id"]
                proof = self._cleanup_proofs.get(sid)
                if proof is None:
                    session = self._sessions.get(sid)
                    item = session or self._pending_starts[sid]
                    proof = _PtyCleanupProof(sid, item.execution_scope, _pty_identity(session) if session else None)
                    self._cleanup_proofs[sid] = proof
                proof.stop_operations.setdefault(operation_id, None)
                if consumer is not None and consumer not in proof.consumers:
                    proof.stop_operations[operation_id] = consumer
                    proof.consumers.append(consumer)
                    if state in {"retired", "not_started"}:
                        ready.append(sid)
        # 调用者可能正持有该操作的回执锁；已结证明也由锁外独立检查点交付。
        for sid in ready:
            _start_cleanup_proof_checkpoint(self, sid)

    def ack_stop_refs(self, refs, *, operation_id: str) -> None:
        if not operation_id or os.getpid() != self._stop_pid:
            return
        with self._lock:
            for ref in refs:
                if not self.owns_stop_ref(ref) or self._stop_ref_state_locked(ref) not in {"retired", "not_started"}:
                    continue
                sid = ref["session_id"]
                proof = self._cleanup_proofs.get(sid)
                if proof is not None:
                    acknowledged = proof.stop_operations.pop(operation_id, None)
                    if acknowledged is not None and acknowledged not in proof.stop_operations.values():
                        proof.consumers = [item for item in proof.consumers if item != acknowledged]
                    if not proof.consumers and not proof.stop_operations:
                        del self._cleanup_proofs[sid]

    def request_stop_refs(self, refs, *, operation_id="") -> tuple[str, ...]:
        """只消费同一注册表实例的精确选择，原预留可交接到随后出生的同一会话。"""
        refs = tuple(refs)
        self.hold_stop_refs(refs, operation_id=operation_id)
        delivered = []
        for ref in refs:
            if not self.owns_stop_ref(ref):
                continue
            sid = ref["session_id"]
            with self._lock:
                state = self._stop_ref_state_locked(ref)
                if state == "unknown":
                    continue
                session = self._sessions.get(sid)
                pending = self._pending_starts.get(sid)
                if state == "selected" and pending is not None:
                    pending.cancelled = True
            if state == "selected" and session is not None:
                with session.retirement_lock:
                    if session.retirement_future is None or session.retirement_future.done() and not _source_resource_retired(session):
                        _submit_pty_retirement(self, session)
                # 执行池确实受理后才发表；某条提交失败时尚未投递的同批次会话仍为 selected。
                with self._lock:
                    session.gateway_stop_requested = True
            delivered.append(sid)
        return tuple(delivered)

    # LLM: 正常取消对账在宿主线程调用（不持注册表/关闭/进程锁）；只重试已保留原证明的检查点，不发停止、不等待。
    # 函数用途: 重新把已就绪的原PTY清理证明交给消费者持久化，返回本次就绪的证明快照。
    def checkpoint_cleanup_proofs(self, session_ids) -> dict[str, dict]:
        return _checkpoint_cleanup_proofs(self, session_ids)

    # LLM: 空闲兜底是回合/任务收口之外的第三道网：没等到收口的会话（崩溃回合、宿主停摆）按 last_active_at
    #   自动回收。默认0仅影响未声明覆盖的会话；无会话时只配置，不起线程。
    # 函数用途: 设置直接调用的默认空闲分钟数，有正超时会话时惰性确保唯一巡检线程。
    def set_idle_timeout_minutes(self, minutes: object) -> None:
        _configure_idle_timeout(self, minutes)

    # LLM: 同步关闭空闲会话：进程树终止有界，巡检线程可以承受；回执就是各会话自己的 termination。
    # 函数用途: 收掉空闲超时的活跃会话，返回被收回的 session_id 元组。
    def sweep_idle(self, now: float | None = None) -> tuple[str, ...]:
        return _sweep_idle_sessions(self, now)

    # LLM: clear是关闭请求而非退出证据；未知后代必须保留在唯一注册表，不能靠清表绕过切源。
    #   被宿主取消选中、清理证明尚未确认持久化的退役会话也保留，原证明对象不因清表丢失。
    # 函数用途: 尝试关闭全部会话，只删除完整树已确认退役且无未确认证明的记录。
    def clear(self) -> None:
        with self._lock:
            ids = list(self._sessions)
        for session_id in ids:
            self.close(session_id)
        with self._lock:
            self._sessions = {key: value for key, value in self._sessions.items()
                              if not _source_resource_retired(value) or key in self._cleanup_proofs}

    # LLM: 委派同一原会话的排空；FD读写/resize/关闭共用生命周期锁，不将无输出当退出。
    # 函数用途: 连续排空 PTY 输出，在终态清理有界历史。
    def _drain(self, session: PtySession) -> None:
        _drain_session_io(self, session)


pty_session_registry = PtySessionRegistry()


# LLM: 只改未声明会话超时的默认值，显式会话值不变；无正超时会话不建线程，直接setter API保持兼容。
# 函数用途: 归一化默认空闲分钟数，并按现有会话惰性启动巡检。
def _configure_idle_timeout(registry: PtySessionRegistry, minutes: object) -> None:
    try:
        value = float(minutes)
    except (TypeError, ValueError):
        value = 0.0
    with registry._lock:
        registry.idle_timeout_seconds = max(0.0, value) * 60.0
    _ensure_sweeper_started(registry)


# LLM: 调用方在注册表锁内采样默认值与会话；显式0只关闭该会话，不得被全局默认覆盖。
# 函数用途: 返回一个PTY会话此刻的有效空闲超时秒数。
def _session_idle_timeout(registry: PtySessionRegistry, session: PtySession) -> float:
    return float(session.idle_timeout_seconds if session.idle_timeout_seconds is not None else registry.idle_timeout_seconds)


# LLM: 只有已登记的正超时未退役会话才启动线程；登记和start同持原锁，封住已登记未启动的并发重复窗口。
#   H17D-05：start成功后才记入注册表（自由线程下其它线程只会看到已在运行的巡检线程）；start抛错时不留下从未运行的
#   线程对象，异常交给调用方的登记收口，下次登记照常重试。
# 函数用途: 按需启动唯一PTY空闲巡检线程，导入和空注册表构造零线程。
def _ensure_sweeper_started(registry: PtySessionRegistry) -> None:
    with registry._lock:
        if not any(_session_idle_timeout(registry, session) > 0 and not _source_resource_retired(session)
                   for session in registry._sessions.values()):
            return
        if registry._idle_thread is not None and registry._idle_thread.is_alive():
            return
        thread = threading.Thread(target=_idle_sweeper_loop, args=(registry,),
                                  name="pty-idle-sweeper", daemon=True)
        thread.start()
        registry._idle_thread = thread


# LLM: 每个会话独立计算有效超时，跳过自身0值而非整表早退；父进程poll不解除后代责任，回执仍沿原close。
# 函数用途: 请求收回超时终端，未确认者仍保留原注册表责任。
def _sweep_idle_sessions(registry: PtySessionRegistry, now: float | None = None) -> tuple[str, ...]:
    moment = time.time() if now is None else float(now)
    with registry._lock:
        sessions = tuple((session, _session_idle_timeout(registry, session)) for session in registry._sessions.values())
    expired = []
    for session, timeout in sessions:
        with session.io_condition:
            if _session_due_for_retirement(session, timeout, moment):
                expired.append((session, session.activity_generation))
    reclaimed = []
    for session, generation in expired:
        with registry._lock, session.io_condition:
            timeout = _session_idle_timeout(registry, session)
            current = time.time() if now is None else moment
            if (registry._sessions.get(session.session_id) is not session
                    or session.activity_generation != generation
                    or not _session_due_for_retirement(session, timeout, current)):
                continue
            session.retiring = True
        registry.close(session.session_id)
        reclaimed.append(session.session_id)
    with registry._lock:
        _prune_finished_sessions(registry)
    return tuple(reclaimed)


def _session_due_for_retirement(session, timeout, moment):
    return (timeout > 0 and not session.io_users and not _source_resource_retired(session)
            and moment - session.last_active_at > timeout)


# LLM: 调用方持registry锁；只有完整树退役记录可裁剪，poll/closed/历史上限均不免除未知资源责任。
#   宿主取消选中、清理证明尚未确认持久化的原对象既不裁剪也不计入无关会话的历史上限。
# 函数用途: 保留最近32个已确认退役的无关历史，同时保留全部未确认资源与未确认证明。
def _prune_finished_sessions(registry: PtySessionRegistry, *, keep_count: int | None = None) -> None:
    keep = max(0, int(_MAX_SESSION_COUNT if keep_count is None else keep_count))
    finished = [
        key for key, item in registry._sessions.items()
        if key not in registry._cleanup_proofs and _source_resource_retired(item) and item.process.poll() is not None
    ]
    victims = finished[:-keep] if keep > 0 else finished
    for key in victims:
        del registry._sessions[key]


# LLM: 关闭挡住新写准入并等待全部FD借用；既有写等待输出时仍允许排空，避免双向背压互等。
# 函数用途: 等实际IO结束后幂等关闭master fd；不以FD关闭冒充进程树退出。
def _close_session_fd(session: PtySession) -> None:
    with session.lock:
        sanitizer = getattr(session, "output_sanitizer", None)
        if sanitizer is not None:
            tail = sanitizer.finish()
            session.output_sanitizer = None
            session.output.extend(tail)
            session.next_cursor += len(tail)
            overflow = len(session.output) - _MAX_BUFFER_BYTES
            if overflow > 0:
                del session.output[:overflow]
                session.base_cursor += overflow
    with session.io_condition:
        if session.closed:
            return
        session.fd_closing = True
        while session.io_users:
            session.io_condition.wait()
        if session.closed:
            return
        session.closed = True
        for descriptor in (session.master_fd, session.tail_hold_fd):
            if descriptor < 0:
                continue
            try:
                os.close(descriptor)
            except OSError:
                pass


# LLM: 周期取未退役会话的最短正超时/4并夹在0.5~30秒；不能因全局默认0对已有正覆盖忙循环，daemon不阻塞退出。
# 函数用途: 后台循环按间隔调用注册表的 sweep_idle，自动回收空闲 PTY 会话。
def _idle_sweeper_loop(registry: PtySessionRegistry) -> None:
    while True:
        with registry._lock:
            timeouts = [_session_idle_timeout(registry, session) for session in registry._sessions.values()
                        if not _source_resource_retired(session) and _session_idle_timeout(registry, session) > 0]
        interval = min(_IDLE_SWEEP_INTERVAL_SECONDS,
                       max(_MIN_IDLE_SWEEP_INTERVAL_SECONDS, min(timeouts, default=_IDLE_SWEEP_INTERVAL_SECONDS * 4) / 4.0))
        time.sleep(interval)
        try:
            registry.sweep_idle()
        except Exception:
            logging.getLogger(__name__).warning("PTY 空闲巡检失败，保留原会话；下轮重试", exc_info=False)


# LLM: 回合/任务收口的统一入口：按 (owner, thread, root task) 收整个任务的会话，再叠一次按 run 精确收，
#   覆盖任务键对不上的边角（子代理树根差异），两次命中同一会话时去重。只消费宿主已校验的结构化身份，
#   不扫全表、不按访问范围代替执行归属。请求异步发出（request_stop 内部线程终止进程树），
#   回执里的 status=requested 不代表已确认退出，确认以各会话的 termination 为准。
# 函数用途: 回合或任务结束时收回该归属的 PTY 会话，返回结构化回执供调用方记账/展示。
def reclaim_pty_sessions(owner_home: object, *, thread_id: str = "", root_task_id: str = "",
                         run_id: str = "") -> dict:
    if not str(owner_home or "").strip():
        return {"scope": "", "status": "not_selected", "session_ids": [], "error_type": ""}
    calls: list[tuple[str, dict]] = []
    if str(thread_id or "").strip() and str(root_task_id or "").strip():
        calls.append(("task", {"thread_id": thread_id, "task_id": root_task_id}))
    if str(run_id or "").strip():
        calls.append(("run", {"run_id": run_id}))
    if not calls:
        return {"scope": "", "status": "not_selected", "session_ids": [], "error_type": ""}
    found_ids: list[str] = []
    scopes: list[str] = []
    error = ""
    for scope, kwargs in calls:
        try:
            found_ids.extend(pty_session_registry.request_stop(owner_home=owner_home, **kwargs))
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            error = error or type(exc).__name__
            continue
        scopes.append(scope)
    session_ids = list(dict.fromkeys(found_ids))
    status = "requested" if session_ids else ("error" if error else "not_selected")
    return {"scope": "+".join(scopes), "status": status, "session_ids": session_ids, "error_type": error}


# LLM: 写错误携带已接受字节数；既有会话不因输入失败被销毁或假装没有执行。
# 类用途: 表达 PTY 超时、取消和部分写入。
class PtyWriteError(OSError):
    # LLM: code 与 written 为结构化事实，不能从展示文本解析。
    # 函数用途: 保存写入中止原因和已写数量。
    def __init__(self, code: str, written: int) -> None:
        super().__init__(f"{code}: 已写入 {written} 字节，剩余输入未确认；不要整段盲重放")
        self.code, self.written = code, written


# LLM: 锁等待和系统写入调用同一取消/时间判断。
# 函数用途: 在输入写入安全点停止等待并保留部分进度。
def _check_write_deadline(deadline: float, written: int) -> None:
    if cancellation_requested():
        raise PtyWriteError("CANCELLED", written)
    if time.monotonic() >= deadline:
        raise PtyWriteError("TOOL_TIMEOUT", written)


# LLM: terminal_session 必须将 start 视为一次新的可持久命令授权；list/write/read/resize/close
# 只操作当前可信会话里已批准的 PTY，不暴露系统 PID。
# 类用途: 启动并操作真实 PTY，供必须有 TTY/stdin 的交互命令使用。
class TerminalSessionTool(BaseTool):
    """Start and interact with a real pseudoterminal session."""

    model_spec = ToolModelSpec(
        name="terminal_session",
        description=(
            "启动并操作真实 PTY 交互终端会话，支持 list/start/write/read/resize/close。"
            "start 立即返回 session_id，进程可继续运行；用 read 读取后续输出，用 write 输入。"
            "不接受 run_in_background；非交互后台命令使用 run_command 的该参数。"
            "resize 必须使用结构化 columns/rows；发送终端 ESC 文本不能代替真实尺寸调整。"
        ),
        input_schema={
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["list", "start", "write", "read", "resize", "close"],
                    "description": "要执行的终端会话动作。",
                },
                "session_id": {
                    "type": "string",
                    "description": "本工具 start/list 返回的 PTY 句柄；不能填 run_command 的后台进程编号。",
                },
                "command": {"type": "string", "description": "start 所需命令。"},
                "working_dir": {
                    "type": "string",
                    "description": "start 的工作目录；省略时使用本轮可信有效目录。",
                },
                "data": {"type": "string", "description": "write 写入的文本。"},
                "append_newline": {"type": "boolean", "description": "write 后是否追加换行。"},
                "cursor": {"type": "integer", "minimum": 0, "description": "read 的增量游标。"},
                "max_bytes": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": _MAX_BUFFER_BYTES,
                    "description": "read 最多返回的字节数。",
                },
                "columns": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": _MAX_TERMINAL_COLUMN_COUNT,
                    "description": "resize 后的终端列数。",
                },
                "rows": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": _MAX_TERMINAL_ROW_COUNT,
                    "description": "resize 后的终端行数。",
                },
            },
            "required": ["action"],
            "additionalProperties": False,
        },
        hints=ToolModelHints(
            category="shell",
            use_cases=(
                "CLI 必须检测 TTY、显示交互提示或接收 stdin 时",
                "需要向长驻 REPL、调试器或交互安装器持续写入输入并读取输出时",
            ),
            avoid_when=(
                "一次性非交互命令继续使用 run_command",
                "纯后台批处理使用 run_command(run_in_background=true)",
            ),
            keywords=("pty", "terminal", "interactive", "stdin", "repl", "交互终端"),
            examples=(
                '{"tool":"terminal_session","action":"start","command":"python -q"}',
                '{"tool":"terminal_session","action":"write","session_id":"pty-1-...","data":"print(42)","append_newline":true}',
                '{"tool":"terminal_session","action":"read","session_id":"pty-1-...","cursor":0}',
                '{"tool":"terminal_session","action":"resize","session_id":"pty-1-...","columns":100,"rows":30}',
            ),
        ),
    )
    runtime_policy = ToolRuntimePolicy(
        effect_resolver=EffectResolverPolicy(
            "dangerous",
            by_parameter=(("action", (("list", "read_only"), ("read", "read_only"))),),
        ),
        sandbox_policy=SandboxPolicy(
            "required",
            contained_by_parameter=(("action", ("resize", "close")),),
        ),
        idempotency_policy=IdempotencyPolicy("operation"),
        resource_scopes=ResourceScopePolicy(
            parameter_names=("session_id", "working_dir"),
            parameter_kinds={"session_id": "logical"},
        ),
        output_policy=OutputPolicy(trust="external_data"),
        input_policy=ToolInputPolicy(
            internal_parameters=(
                "__sandbox_write_roots",
                "__sandbox_read_roots",
                "__sandbox_protected_write_paths",
                "__sandbox_task_records",
                "__access_mode",
                "__run_scope",
            ),
            trusted_parameter_bindings=(
                (
                    "working_dir",
                    TrustedParameterBinding(
                        source_refs=("registry.effective_cwd",),
                        when=(("action", "start"),),
                    ),
                ),
            ),
        ),
        promotes_task=True,
        mutates_workspace=True,
        command_input=CommandInputPolicy("command", "working_dir"),
    )

    def __init__(self, shell_tool: ShellTool):
        self.shell_tool = shell_tool

    # LLM: 能力发现与最终执行都按平台事实，不把 PowerShell 可用当成 ConPTY 可用。
    # 函数用途: 未实现 Windows PTY 时从模型可用工具快照中移除，POSIX 复用 Shell 沙箱检查。
    def availability(self) -> ToolAvailability:
        if os.name == "nt":
            return ToolAvailability.unavailable("当前节点未提供 Windows ConPTY 后端", error_code="PTY_UNAVAILABLE")
        return self.shell_tool.availability()

    # seq 253 #5：与 ShellTool 同沙箱语义——bwrap 可写全部 allowed_write_roots，
    # 执行写根经协议结构化声明，operation lock 全量覆盖（不按 internal 参数名特判）。
    def effective_write_roots(
        self,
        arguments: dict[str, Any],
        write_boundary: dict[str, Any] | None,
        workspace_root: Path,
    ) -> tuple[str, ...]:
        return self.shell_tool.effective_write_roots(arguments, write_boundary, workspace_root)

    @property
    def workspace_roots(self) -> list[Path]:
        return self.shell_tool.workspace_roots

    @workspace_roots.setter
    def workspace_roots(self, roots: list[Path]) -> None:
        self.shell_tool.workspace_roots = roots

    # LLM: 后续PTY操作重建相同宿主范围；人格根只取Shell装配，模型知道session_id也不能越owner选择会话。
    # model-visible arguments alone can never select a session.
    # 函数用途: 为列出、启动、读、写、调尺寸和关闭生成同一份 PTY 边界键。
    def _access_scope(self, params: dict[str, Any]) -> PtyAccessScope:
        return _pty_access_scope(
            self.shell_tool.path_access_policy.owner_scope_root,
            _sandbox_write_roots(params),
            _sandbox_read_roots(params),
            _sandbox_protected_write_paths(params),
            params.get("__run_scope"),
            write_scope_denied_roots=getattr(self.shell_tool, "_sandbox_forbidden_write_roots", ()),
            network_access=getattr(self.shell_tool, "_sandbox_network_access", True),
            protected_persona_root=self.shell_tool.protected_persona_root,
            foreground_admin_full_access=self.shell_tool.path_access_policy.foreground_admin_full_access,
            host_exclusive_paths=getattr(self.shell_tool, "host_exclusive_paths", ()) if self.shell_tool.path_access_policy.foreground_admin_full_access is True else (),
        )

    # LLM: Action dispatch is the sole model-facing PTY control switch. Keep schema, effect
    # mapping and this dispatch synchronized so invalid actions fail before any host mutation.
    # 函数用途: 按结构化 action 分发交互终端的列出、启动、读写、调尺寸和关闭操作。
    def execute(self, params: dict[str, Any]) -> ToolHandlerOutcome:
        action = str(params.get("action") or "").strip().lower()
        if action == "list":
            return self._list(params)
        if action == "start":
            return self._start(params)
        if action == "write":
            return self._write(params)
        if action == "read":
            return self._read(params)
        if action == "resize":
            return self._resize(params)
        if action == "close":
            return self._close(params)
        return self._error(
            "TOOL_INVALID_ARGUMENTS",
            "action 必须是 list/start/write/read/resize/close",
        )

    # LLM: List output is bounded by the registry session cap and contains stable logical handles,
    # not OS PIDs. Status is sampled from each exact-scope process at projection time.
    # 函数用途: 显示当前用户会话创建过的交互终端及其运行状态和真实终端尺寸。
    def _list(self, params: dict[str, Any]) -> ToolHandlerOutcome:
        sessions = pty_session_registry.list(self._access_scope(params))
        return self._ok(
            {
                "sessions": [_pty_session_summary(session) for session in sessions],
                "count": len(sessions),
            }
        )

    # LLM: PTY 启动与普通 shell 复用唯一命令解析入口；命令策略、cwd、沙箱与保护路径必须
    # 先于启动裁决；凭据来源仅由 shell_tool 的宿主 options 传入，params 不能覆盖环境上界。
    # 函数用途: 校验命令和目录后启动受沙箱保护的交互进程，返回可按会话管理的句柄。
    def _start(self, params: dict[str, Any]) -> ToolHandlerOutcome:
        command_result = parse_shell_command(self.model_spec.name, params.get("command", ""))
        if isinstance(command_result, ToolHandlerOutcome):
            return self._error(command_result.error_code, command_result.output, effect_outcome="not_started")
        command = command_result
        command_policy = evaluate_command_policy(command, allow_shell_operators=True)
        if not command_policy.allowed:
            return self._error(
                "COMMAND_POLICY_BLOCKED",
                "危险命令被系统拒绝: " + ",".join(command_policy.finding_codes),
                effect_outcome="not_started",
            )
        write_roots = _sandbox_write_roots(params)
        read_roots = _sandbox_read_roots(params)
        protected_write_paths = _sandbox_protected_write_paths(params)
        target = self.shell_tool._execution_target(params, command)
        if isinstance(target, ToolHandlerOutcome):
            return self._error(target.error_code, target.output, effect_outcome="not_started")
        timeout = self.shell_tool.pty_session_idle_timeout_seconds
        try:
            session = pty_session_registry.start(
                command,
                target,
                self.shell_tool.path_access_policy.owner_scope_root,
                write_roots,
                read_roots,
                SandboxWriteProtection(tuple(protected_write_paths or ()), getattr(self.shell_tool, "_sandbox_forbidden_write_roots", ())),
                params.get("__run_scope"),
                host_policy=PtyHostPolicy(
                    self.shell_tool.host_private_roots,
                    getattr(self.shell_tool, "_sandbox_network_access", True),
                    self.shell_tool.host_credential_env_names,
                    self.shell_tool.protected_persona_root,
                    full_access_other_owner_homes=getattr(self.shell_tool, "full_access_other_owner_homes", "read_only"),
                    foreground_admin_full_access=self.shell_tool.path_access_policy.foreground_admin_full_access,
                    host_exclusive_paths=getattr(self.shell_tool, "host_exclusive_paths", ()) if self.shell_tool.path_access_policy.foreground_admin_full_access is True else (),
                    host_output_redaction=getattr(self.shell_tool, "_host_output_redaction", None),
                    egress_plan=_sandbox_network_plan(self.shell_tool),
                    idle_timeout_seconds=timeout,
                    max_sessions=getattr(self.shell_tool, "pty_max_sessions", None),
                    max_sessions_per_owner=getattr(self.shell_tool, "pty_max_sessions_per_owner", None),
                ),
            )
        except AgentsContractError as exc:
            from ..contracts.error_taxonomy import error_contract

            contract = error_contract(exc.code)
            msg = f"{contract.recovery_hint}（{exc.code}）" if contract.code != "UNKNOWN_ERROR" else f"终端受控环境合同拒绝（{exc.code}）"
            return self._error(
                "SANDBOX_UNAVAILABLE",
                msg,
                effect_outcome="not_started",
                reported_error_code=exc.code,
                next_action=contract.recovery_hint if contract.code != "UNKNOWN_ERROR" else "请核对当前工作区或受控环境约束后再重试。",
                error_details={"exception_type": type(exc).__name__, "reported_cause": exc.code, "stage": "start"},
            )
        except SandboxUnavailable as exc:
            from ..runtime_errors import compact_error_message, structured_exception_summary

            return self._error(
                "SANDBOX_UNAVAILABLE",
                compact_error_message(exc),
                effect_outcome="not_started",
                next_action="请检查进程沙箱配置及可用性后再启动终端会话。",
                error_details=structured_exception_summary(exc, stage="start"),
            )
        except PtySessionLimitError as exc:
            reported_code = (
                "PTY_OWNER_SESSION_LIMIT_REACHED"
                if exc.scope == "owner"
                else "PTY_GLOBAL_SESSION_LIMIT_REACHED"
            )
            next_action = (
                "请先调用 terminal_session(action='list') 查看当前终端会话，"
                "并使用 terminal_session(action='close', session_id=...) 关闭不再需要的空闲或已结束会话后重试；"
                "若无需交互终端，也可改用非交互式 run_command。"
            )
            return ToolHandlerOutcome(
                self.model_spec.name,
                False,
                f"{exc}。{next_action}",
                error_code="TOOL_RUNTIME_ERROR",
                reported_error_code=reported_code,
                effect_outcome="not_started",
                next_action=next_action,
                result_envelope={
                    "error_code": reported_code,
                    "effect_outcome": "not_started",
                    "scope": exc.scope,
                    "limit": exc.limit,
                    "active_count": exc.active_count,
                    "next_action": next_action,
                },
            )
        except OSError as exc:
            from ..runtime_errors import compact_error_message, structured_exception_summary

            return self._error(
                "COMMAND_FAILED",
                f"启动终端会话失败: {compact_error_message(exc)}",
                effect_outcome="not_started",
                next_action="请检查命令可执行文件、工作目录与当前权限后再启动终端会话。",
                error_details=structured_exception_summary(exc, stage="start"),
            )
        return self._ok(
            {
                "status": "running",
                "session_id": session.session_id,
                "cursor": 0,
            }
        )

    # LLM: 不存在的精确权限句柄为 not_started；写入成功仅证明字节提交，不宣称终端中的业务已完成。
    # 函数用途: 校验输入后写入终端，区分零写入、取消和部分提交，让模型纠正工具而非误停整轮。
    def _write(self, params: dict[str, Any]) -> ToolHandlerOutcome:
        session_id = str(params.get("session_id") or "").strip()
        data = str(params.get("data") or "")
        if bool(params.get("append_newline")):
            data += "\n"
        encoded = data.encode("utf-8")
        if not session_id or not encoded:
            return self._error("TOOL_INVALID_ARGUMENTS", "write 需要 session_id 和非空 data",
                               effect_outcome="not_started")
        if len(encoded) > _MAX_WRITE_BYTES:
            return self._error("TOOL_INVALID_ARGUMENTS", f"PTY write 超过 {_MAX_WRITE_BYTES} 字节",
                               effect_outcome="not_started")
        try:
            session = pty_session_registry.write(session_id, encoded, self._access_scope(params))
        except PtyWriteError as exc:
            return ToolHandlerOutcome("terminal_session", False, str(exc), error_code=exc.code,
                                      effect_outcome="unknown" if exc.written else "not_started",
                                      result_envelope={"bytes_written": exc.written, "bytes_requested": len(encoded)})
        except OSError as exc:
            from ..runtime_errors import compact_error_message, structured_exception_summary

            return self._error(
                "COMMAND_FAILED",
                f"写入终端会话失败: {compact_error_message(exc)}",
                effect_outcome="not_started",
                next_action="请检查终端会话状态与写入权限后重新写入。",
                error_details=structured_exception_summary(exc, stage="write"),
            )
        if session is None:
            return self._error("PROCESS_NOT_FOUND", f"PTY session 不存在: {session_id}；请用本工具 list 核对句柄",
                               effect_outcome="not_started")
        return self._ok({"status": "written", "session_id": session_id, "bytes": len(encoded)})

    # LLM: 宿主解析器接收原完整权限键；查找、缺失、参数、read、两次独立poll的顺序不得改变。
    # 函数用途: 读取当前权限下的终端输出，允许可信宿主替换只读会话查找。
    def _read(self, params: dict[str, Any], *,
              session_resolver: PtyReadableSessionResolver | None = None) -> ToolHandlerOutcome:
        session_id = str(params.get("session_id") or "").strip()
        resolver = pty_session_registry.get if session_resolver is None else session_resolver
        session = resolver(session_id, self._access_scope(params))
        if session is None:
            return self._error("PROCESS_NOT_FOUND", f"PTY session 不存在: {session_id}")
        try:
            cursor = int(params.get("cursor") or 0)
            max_bytes = min(
                _MAX_BUFFER_BYTES, max(1, int(params.get("max_bytes") or _DEFAULT_READ_BYTES))
            )
        except (TypeError, ValueError):
            return self._error("TOOL_INVALID_ARGUMENTS", "cursor/max_bytes 必须是整数")
        chunk, next_cursor, truncated = session.read(cursor, max_bytes)
        return self._ok(
            {
                "status": "running" if session.process.poll() is None else "exited",
                "session_id": session_id,
                "exit_code": session.process.poll(),
                "output": chunk.decode("utf-8", errors="replace"),
                "cursor": next_cursor,
                "truncated_before_cursor": truncated,
            }
        )

    # LLM: 参数和句柄拒绝发生在 ioctl 前，明确未执行；真实 ioctl 异常仍不猜测最终效果。
    # 函数用途: 按结构化行列数调整终端并回报内核尺寸，避免无效句柄误触发未知副作用停机。
    def _resize(self, params: dict[str, Any]) -> ToolHandlerOutcome:
        session_id = str(params.get("session_id") or "").strip()
        try:
            columns = int(params.get("columns"))
            rows = int(params.get("rows"))
        except (TypeError, ValueError):
            return self._error(
                "TOOL_INVALID_ARGUMENTS",
                "resize 需要 session_id、columns 和 rows",
                effect_outcome="not_started",
            )
        if (
            not session_id
            or not 1 <= columns <= _MAX_TERMINAL_COLUMN_COUNT
            or not 1 <= rows <= _MAX_TERMINAL_ROW_COUNT
        ):
            return self._error(
                "TOOL_INVALID_ARGUMENTS",
                "resize 的 columns/rows 必须在 1-1000 之间",
                effect_outcome="not_started",
            )
        try:
            session = pty_session_registry.resize(
                session_id,
                columns,
                rows,
                self._access_scope(params),
            )
        except OSError as exc:
            from ..runtime_errors import compact_error_message, structured_exception_summary

            return self._error(
                "TOOL_OPERATION_OUTCOME_UNKNOWN",
                f"调整终端尺寸失败: {compact_error_message(exc)}",
                effect_outcome="unknown",
                reported_error_code="COMMAND_FAILED",
                next_action="调整终端尺寸时发生系统异常，终端当前尺寸状态未知；请先调用 terminal_session(action='list') 或 read 核对后再决定是否重试。",
                error_details=structured_exception_summary(exc, stage="resize"),
            )
        return _resize_response(self, session_id, session)

    # LLM: close 只访问当前权限，确认进程树退出才返回 closed；无法确认沿用工具未知副作用合同，
    #   reported_error_code=PTY_CLOSE_UNCONFIRMED 说明是关闭后进程树退出未确认，终止回执结构化放进 process.termination。
    # 函数用途: 关闭终端并返回真实核对结果，缺失句柄与未确认终止分别处理。
    def _close(self, params: dict[str, Any]) -> ToolHandlerOutcome:
        session_id = str(params.get("session_id") or "").strip()
        session = pty_session_registry.close(session_id, self._access_scope(params))
        if session is None:
            return self._error("PROCESS_NOT_FOUND", f"PTY session 不存在: {session_id}",
                               effect_outcome="not_started")
        if session.termination is None or not session.termination.confirmed:
            facts: dict[str, object] = {"session_id": session_id}
            if session.termination is not None:
                facts["termination"] = asdict(session.termination)
            return ToolHandlerOutcome(self.model_spec.name, False, "已请求关闭终端，但尚未确认进程树退出。",
                                      error_code="TOOL_OPERATION_OUTCOME_UNKNOWN", effect_outcome="unknown",
                                      reported_error_code="PTY_CLOSE_UNCONFIRMED", result_envelope={"process": facts})
        return self._ok(
            {
                "status": "closed",
                "session_id": session_id,
                "exit_code": session.process.poll(),
            }
        )

    def _ok(self, payload: dict[str, Any]) -> ToolHandlerOutcome:
        return ToolHandlerOutcome(
            self.model_spec.name, True, json.dumps(payload, ensure_ascii=False)
        )

    # LLM: effect_outcome 只接受调用点掌握的执行事实，不能按错误文案猜测或统一放宽所有失败。
    # 函数用途: 构造工具失败结果，让执行器正确区分未执行与可能已发生的副作用。
    def _error(
        self,
        code: str,
        message: str,
        *,
        effect_outcome: str = "",
        next_action: str = "",
        reported_error_code: str = "",
        error_details: dict[str, Any] | None = None,
    ) -> ToolHandlerOutcome:
        envelope = {"error_details": dict(error_details)} if error_details else {}
        return ToolHandlerOutcome(
            self.model_spec.name,
            False,
            message,
            error_code=code,
            reported_error_code=reported_error_code,
            effect_outcome=effect_outcome,
            result_envelope=envelope,
            next_action=next_action,
        )


# LLM: fd 关闭不等于进程退出；以 poll 优先，PID 保持私有，不能把失去终端输出当作停止成功。
# 函数用途: 投影终端真实状态和尺寸，供精确权限下的列表展示。
def _pty_session_summary(session: PtySession) -> dict[str, object]:
    status = (
        "running" if session.process.poll() is None else ("closed" if session.closed else "exited")
    )
    try:
        size = os.get_terminal_size(session.master_fd)
        columns, rows = size.columns, size.lines
    except OSError:
        columns, rows = None, None
    return {
        "session_id": session.session_id,
        "status": status,
        "command": session.command,
        "columns": columns,
        "rows": rows,
        "started_at": session.started_at,
        "last_active_at": session.last_active_at,
    }


__all__ = ["PtyReadableSession", "PtyReadableSessionResolver", "PtySessionLimitError", "PtySessionRegistry",
           "TerminalSessionTool", "pty_session_registry", "reclaim_pty_sessions"]


# LLM: 原session串行清退；新PTY先保留组长身份再拍树快照，旧已回收PID不得补发信号或冒充后代已退役。
# 函数用途: 安全关闭原进程树并保留真实回执，只有确认后才关闭FD。
def _close_known_session(session):
    with session.io_condition:
        session.retiring = True
    with session.close_lock:
        if session.termination is None or not session.termination.confirmed:
            session.termination = _retire_session_process(session.process)
        if session.termination.confirmed:
            _finish_session_output(session)
            release_egress = getattr(getattr(session, "egress_plan", None), "release", None)
            if release_egress is not None:
                release_egress()


# LLM: 只使用session持有的原句柄；WNOWAIT包装器负责后代清退，旧句柄沿用原终止协议。
# 函数用途: 为一种PTY进程句柄取得真实清退回执。
def _retire_session_process(process):
    if isinstance(process, PtyOwnedProcess):
        return process.retire(terminate_process_tree)
    code = process.poll()
    if code is not None:
        return ProcessTerminationReceipt("already_exited", True, code, 1)
    return terminate_process_tree(process.pid, process)


# LLM: 只在完整树清退后调用；读取与append共用read_lock，关FD前有界排空内核尾字节。
# 函数用途: 串行保存退出前最后输出，不能拿之前select超时当作输出已排空。
def _finish_session_output(session):
    with session.read_lock:
        _drain_terminal_tail(session)
        _close_session_fd(session)


def _drain_terminal_tail(session):
    # 脱离进程树的进程仍可能写入 slave，尾读最多消耗一份环缓冲的字节预算。
    remaining = _MAX_BUFFER_BYTES
    while remaining > 0 and not session.closed:
        chunk = _read_terminal_tail(session, min(4096, remaining))
        if not chunk:
            break
        session.append(chunk)
        remaining -= len(chunk)


# LLM: 只在read_lock内且进程树已退役后借用master；EAGAIN/EOF维持原尾部结束语义。
# 函数用途: 读取退出后当前已缓冲的一块尾字节，不等待未来输出。
def _read_terminal_tail(session, max_bytes):
    try:
        with _borrow_session_fd(session, draining=True):
            return os.read(session.master_fd, max_bytes)
    except OSError as exc:
        logging.getLogger(__name__).debug(
            "PTY tail read ended (%s, errno=%s)", type(exc).__name__, exc.errno
        )
        return b""


# LLM: deadline来自原write；无期限路径维持原锁语义，超时不能在未获得锁时访问注册表。
# 函数用途: 在输入的剩余预算内取得一个内部锁。
@contextmanager
def _session_lock(lock, deadline=None):
    if deadline is None:
        lock.acquire()
    else:
        _check_write_deadline(deadline, 0)
        if not lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
            raise PtyWriteError("TOOL_TIMEOUT", 0)
    try:
        if deadline is not None:
            _check_write_deadline(deadline, 0)
        yield
    finally:
        lock.release()


# 写入遇到失效来源时，与自然退出观察共享同一个清退工位和原回执。
def _retire_stale_for_write(registry, session, deadline):
    with _session_lock(session.retirement_lock, deadline):
        future = session.retirement_future
        if future is None or future.done():
            future = _submit_pty_retirement(registry, session)
    try:
        future.result(timeout=max(0.0, deadline - time.monotonic()))
    except FutureTimeout as exc:
        raise PtyWriteError("TOOL_TIMEOUT", 0) from exc
    _check_write_deadline(deadline, 0)


# LLM: 只按原注册表权限键查找，不核来源；close须可清理失效版本，不能通过get递归进入自身。
# 函数用途: 在原锁下找权限允许的会话，写路径锁等待不能超出调用预算。
def _session_in_scope(registry, session_id, access_scope, *, deadline=None):
    with _session_lock(registry._lock, deadline):
        session = registry._sessions.get(session_id)
    if session is not None and access_scope is not None and session.access_scope != access_scope:
        return None
    return session


# LLM: 不复制资源账；只处理结构化来源CAS命中的会话，树回执或自然退出后代未知不能冒充确认。
# 函数用途: 逐个要求旧PTY停止；外owner相关资源或未确认停止使切源失败关闭。
def _retire_source_sessions(registry, owner_home, proposed_cas):
    with registry._lock:
        sessions = tuple(registry._sessions.values())
    for session in sessions:
        if _source_resource_retired(session):
            continue
        own_home = session.access_scope.protected_persona_root or session.access_scope.owner_home
        if not process_source_change_affects(session.source_configurations, owner_home, proposed_cas,
                                             bound_scope=(own_home, not bool(session.access_scope.owner_home))):
            continue
        if own_home != owner_home:
            raise AgentsContractError("AGENTS_SOURCE_RESOURCE_UNCONFIRMED", "cross_owner_resource")
        registry.close(session.session_id)
        receipt = session.termination
        if receipt is None or not receipt.confirmed or receipt.method == "already_exited":
            raise AgentsContractError("AGENTS_SOURCE_RESOURCE_UNCONFIRMED", "pty_resource")


# LLM: 仅已有确认的完整树退役回执可略过历史资源；closed、poll或already_exited都不能证明后代清理。
# 函数用途: 避免已确认退役历史会话阻断新owner，同时保留未知资源失败关闭。
def _source_resource_retired(session):
    receipt = session.termination
    return bool(session.closed and receipt is not None and receipt.confirmed and receipt.method != "already_exited")


def valid_stop_ref(ref) -> bool:
    if (type(ref) is not dict or set(ref) != {"registry_id", "session_id", "scope", "pid", "started_at"}
            or type(ref["registry_id"]) is not str or not ref["registry_id"]
            or type(ref["session_id"]) is not str or not ref["session_id"]):
        return False
    scope = ref["scope"]
    if (type(scope) is not dict or set(scope) != {"owner_home", "thread_id", "root_task_id", "run_id", "attempt_id"}
            or not all(type(value) is str for value in scope.values())
            or not scope["owner_home"] or not scope["thread_id"] or not scope["run_id"]):
        return False
    pid, started = ref["pid"], ref["started_at"]
    return (type(pid) is int and type(started) in (float, int) and 0 <= started <= sys.float_info.max
            and (pid == 0 and started == 0 or pid > 0 and started > 0))


def _frozen_pty_matches(ref, identity):
    return (ref["scope"] == identity["scope"]
            and (ref["pid"] == 0 or (ref["pid"], ref["started_at"]) == (identity["pid"], identity["started_at"])))


# LLM: 与 _business_resource_references 的选择快照同口径：原PID、启动时间与执行范围，不含可变状态。
# 函数用途: 返回一个已登记PTY会话的不可变出生身份。
def _pty_identity(session):
    return {"pid": session.process.pid, "started_at": session.started_at, "scope": asdict(session.execution_scope)}


# LLM: 调用方持registry锁；同一代可被多个取消各自绑定消费者，已冻结的出生身份不被后来者覆盖。
# 函数用途: 把宿主消费者及选中时的执行范围/出生身份绑到一代PTY的清理证明上。
def _bind_cleanup_proof(registry, session_id, execution_scope, identity, consumer):
    proof = registry._cleanup_proofs.setdefault(session_id, _PtyCleanupProof(session_id, execution_scope))
    if proof.identity is None and identity is not None:
        proof.identity = dict(identity)
    if consumer not in proof.consumers:
        proof.consumers.append(consumer)


def _run_stop_checkpoint(registry, session_id):
    try:
        while True:
            with registry._lock:
                state = registry._stop_checkpoints[session_id]
                close_requested = state.close_requested
                state.close_requested = False
                session = registry._sessions.get(session_id)
            try:
                if close_requested and session is not None and not _source_resource_retired(session):
                    registry.close(session_id)
                with registry._lock:
                    state.checkpoint_requested = False
                _checkpoint_cleanup_proofs(registry, (session_id,))
            except Exception:
                # 本轮异常仍须交接已受理的重试，避免再次创建裸线程。
                logging.getLogger(__name__).exception("PTY_STOP_CHECKPOINT_FAILED")
            with registry._lock:
                # 关闭或证明处理中收到的新工作，继续由原工位接手。
                if not (state.close_requested or state.checkpoint_requested):
                    del registry._stop_checkpoints[session_id]
                    return
    except BaseException:
        with registry._lock:
            del registry._stop_checkpoints[session_id]
        raise


def _start_stop_checkpoint_thread_locked(registry, session_id, *, close_session):
    # 持注册表锁登记线程，关闭和消费者 I/O 都由独立线程执行。
    prefix = "stop" if close_session else "proof"
    thread = threading.Thread(target=_run_stop_checkpoint, args=(registry, session_id),
                              name=f"{prefix}-{session_id}", daemon=True)
    registry._stop_checkpoints[session_id] = _PtyStopCheckpoint(close_requested=close_session)
    try:
        thread.start()
    except BaseException:
        del registry._stop_checkpoints[session_id]
        raise


def _start_cleanup_proof_checkpoint(registry, session_id):
    with registry._lock:
        state = registry._stop_checkpoints.get(session_id)
        if state is not None:
            state.checkpoint_requested = True
            return
        # 只有终态证明可单独占用句柄，活跃会话须保留提交停止的能力。
        proof = registry._cleanup_proofs.get(session_id)
        if proof is not None and _ready_cleanup_proof(proof, registry._sessions.get(session_id)) is not None:
            _start_stop_checkpoint_thread_locked(registry, session_id, close_session=False)


# LLM: 调用方持registry锁；只有完整树已确认退役（closed+确认+非already_exited）或预留正面未启动才就绪，
#   出生身份须与选中时一致；poll、closed或缺行都不是证明。
# 函数用途: 从保留的原证明对象生成一份交给消费者的不可变证明快照。
def _ready_cleanup_proof(proof, session):
    base = {"schema": "pty_cleanup_proof.v1", "session_id": proof.session_id, "scope": asdict(proof.execution_scope)}
    if session is not None:
        identity = _pty_identity(session)
        if not _source_resource_retired(session) or proof.identity not in (None, identity):
            return None
        return {**base, "outcome": "retired", "identity": identity, "termination": asdict(session.termination)}
    if proof.not_started and proof.identity is None:
        return {**base, "outcome": "not_started", "identity": None, "termination": None}
    return None


# LLM: 注册表锁内只取快照，消费者回调（存储IO）全部在注册表/关闭/进程锁外执行；只有返回True才算确认，
#   异常或False保留原证明对象，供排空、停止线程或正常取消对账重试；全部确认后才允许常规历史淘汰。
# 函数用途: 把已就绪的PTY清理证明交给各宿主消费者持久化，并在确认后释放保留。
def _checkpoint_cleanup_proofs(registry, session_ids):
    ready = []
    with registry._lock:
        for session_id in dict.fromkeys(session_ids):
            proof = registry._cleanup_proofs.get(session_id)
            snapshot = _ready_cleanup_proof(proof, registry._sessions.get(session_id)) if proof is not None else None
            if snapshot is not None:
                due = tuple(item for item in proof.consumers if item not in proof.delivering)
                proof.delivering.extend(due)
                ready.append((session_id, snapshot, due))
    for session_id, snapshot, consumers in ready:
        acknowledged = []
        for consumer in consumers:
            try:
                if consumer(json.loads(json.dumps(snapshot))) is True:
                    acknowledged.append(consumer)
            except Exception:  # noqa: BLE001 - 检查点失败只保留原证明，不能冒充已持久化或中断其它消费者
                logging.getLogger(__name__).warning("PTY 清理证明暂未持久化，保留原证明待对账重试", exc_info=False)
        with registry._lock:
            proof = registry._cleanup_proofs.get(session_id)
            if proof is not None:
                proof.delivering = [item for item in proof.delivering if item not in consumers]
                proof.consumers = [item for item in proof.consumers if item not in acknowledged]
                if not proof.consumers and not proof.stop_operations:
                    del registry._cleanup_proofs[session_id]
    return {session_id: snapshot for session_id, snapshot, _ in ready}


# 等来源准入超时保留零写入回执，且不重置输入的原始期限。
def _get_session_for_write(registry, session_id, access_scope, deadline):
    _check_write_deadline(deadline, 0)
    try:
        session = registry.get(session_id, access_scope, deadline=deadline)
    except TimeoutError as exc:
        raise PtyWriteError("TOOL_TIMEOUT", 0) from exc
    _check_write_deadline(deadline, 0)
    return session


def _release_parent_slave(session):
    # macOS 最后一个 slave 关闭时会丢弃未读输出，保留至完整尾部排空。
    if sys.platform == "darwin":
        return
    with session.io_condition:
        if session.closed:
            return
        descriptor = session.tail_hold_fd
        session.tail_hold_fd = -1
    os.close(descriptor)


# 进程退出观察不能等待进程组清退或持久回执；后两者留给独立有界工位。
_PTY_RETIRE_EXECUTOR = DurableDaemonThreadPoolExecutor(max_workers=4, thread_name_prefix="pty-retire")


def _retire_observed_session(registry, session):
    try:
        _close_known_session(session)
        _checkpoint_cleanup_proofs(registry, (session.session_id,))
        with registry._lock:
            _prune_finished_sessions(registry)
    except Exception:
        logging.getLogger(__name__).exception("PTY_OBSERVED_RETIREMENT_FAILED")


def _submit_pty_retirement(registry, session):
    session.retirement_future = _PTY_RETIRE_EXECUTOR.submit(_retire_observed_session, registry, session)
    return session.retirement_future


def _drain_session_io(registry, session):
    # 注册使用原 master 的副本，避免外部 close 后 selector 误读已经复用的文件号。
    try:
        with _borrow_session_fd(session, draining=True):
            fd = os.dup(session.master_fd)
    except OSError:
        # 来源换代可能在子进程登记后、建立读监听前完成清退。
        with session.io_condition:
            if session.closed or session.fd_closing:
                return
        raise

    def read_ready():
        if not session.read_lock.acquire(blocking=False):
            return not (session.retiring or session.fd_closing)
        try:
            if session.closed:
                return False
            try:
                chunk = os.read(fd, 4096)
            except BlockingIOError:
                return True
            except OSError:
                return False
            if chunk:
                session.append(chunk)
            return bool(chunk)
        finally:
            session.read_lock.release()

    def observe():
        if session.closed:
            return True
        if session.process.poll() is not None and session.retirement_lock.acquire(blocking=False):
            try:
                if session.retirement_future is None:
                    _submit_pty_retirement(registry, session)
            finally:
                session.retirement_lock.release()
        return False

    def finish(error):
        os.close(fd)
        if error is not None:
            errno_info = f" errno={error.errno}" if isinstance(error, OSError) and error.errno is not None else ""
            logging.getLogger(__name__).warning("PTY_SHARED_READ_FAILED error=%s%s", type(error).__name__, errno_info)

    try:
        watch_native_reads({fd: read_ready}, finish, observe=observe)
    except BaseException:
        os.close(fd)
        raise


# LLM: 借用入口锁等待遵守原write期限；最终计数释放必须完成，不能因超时丢失尚在使用的FD责任。
# 函数用途: 让双向读写共享活FD，closing时只排空既有IO，最后释放唤醒close。
@contextmanager
def _borrow_session_fd(session, *, draining=False, deadline=None, activity=False):
    with _session_lock(session.io_condition, deadline):
        if (session.closed or (session.retiring and not draining)
                or (session.fd_closing and (not draining or not session.io_users))):
            raise OSError("PTY_FD_CLOSED")
        session.io_users += 1
        if activity:
            session._record_activity()
    try:
        yield
    finally:
        with session.io_condition:
            if activity:
                session._record_activity()
            session.io_users -= 1
            session.io_condition.notify_all()


# LLM: 调用方持整份写串行锁及FD借用；累计真实字节和原deadline，部分错误不能改报零字节。
# 函数用途: 在有界期限内完成输入，同时允许排空线程持续消费输出。
def _write_session_bytes(session, data, deadline):
    written = 0
    while written < len(data):
        _check_write_deadline(deadline, written)
        written += _write_session_chunk(session, data[written:], written)


# LLM: 仅格式化已按原权限解析的resize会话；size读回须借用原FD，保留原错误码/副作用分类。
# 函数用途: 返回内核实际尺寸，不读取已经关闭或复用的终端FD。
def _resize_response(tool, session_id, session):
    if session is None:
        return tool._error("PROCESS_NOT_FOUND", f"PTY session 不存在: {session_id}", effect_outcome="not_started")
    if session.process.poll() is not None or session.closed:
        return tool._error("COMMAND_FAILED", f"PTY session 已结束: {session_id}")
    try:
        with _borrow_session_fd(session):
            actual = os.get_terminal_size(session.master_fd)
    except OSError as exc:
        from ..runtime_errors import compact_error_message, structured_exception_summary

        return tool._error(
            "COMMAND_FAILED",
            f"调整终端窗口大小失败: {compact_error_message(exc)}",
            next_action="请先用 terminal_session(action='list') 确认终端会话仍存活后再重试。",
            error_details=structured_exception_summary(exc, stage="resize"),
        )
    return tool._ok({"status": "resized", "session_id": session_id, "columns": actual.columns, "rows": actual.lines})


# LLM: 不重新借用FD、不改计时；EAGAIN仅本轮无进展，真实错误保留此前累计字节。
# 函数用途: 单次等待可写并提交剩余输入，精确保留部分写状态。
def _write_session_chunk(session, data, written):
    try:
        return os.write(session.master_fd, data) if fd_ready(session.master_fd, write=True, timeout=.02) else 0
    except BlockingIOError:
        return 0
    except OSError as exc:
        raise PtyWriteError("PTY_WRITE_FAILED", written) from exc
