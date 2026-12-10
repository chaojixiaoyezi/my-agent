# LLM: 预留、host 绑定和交接共用原 Store；观察退出后复读原终态，stdio 绑定 launcher 寿命，联测两种通道。
# 模块用途: 冻结归属与寿命，托管启动并交出管道；短命令保留真实退出结果，失败清理尚未交接的资源。
from __future__ import annotations

import json
import math
import os
import subprocess
import sys
import time
import uuid
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from ..common.cancellation import raise_if_cancelled
from ..common.json_io import write_private_json_file_atomic_unlocked
from ..common.process_spawn import SpawnPopen
from ..common.subprocess_supervision import (
    SubprocessBirthIdentity,
    new_spawn_nonce,
    verify_birth_handshake,
)
from .listen_scope import DEFAULT_LISTEN_SCOPE, normalize_listen_scope
from .process_registry import (
    _process_instance_terminated,
    capture_process_birth_token,
    terminate_process_tree,
)
from .process_scope import ProcessAccessScope, ProcessExecutionScope
from .process_session_cleanup import ProcessSessionCleanupError, stop_process_session
from .process_session_records import PROCESS_SESSION_SCHEMA
from .process_session_store import ProcessSessionStore, process_completion_deadline

if TYPE_CHECKING:
    from ..plugin_activation_ref import PluginActivationRef

# 后台进程启动后等 0.5 秒再判定存活/收集输出：给进程留出启动时间，避免误报启动失败。
BACKGROUND_START_SETTLE_SECONDS = 0.5
# 负载高时宿主冷启动（解释器启动加模块导入）会超过 3 秒；死宿主不靠这个上限快速失败，_observe_startup 每轮按出生身份核对。
# 调用方既没给启动等待、请求也没带宿主期限时，等宿主交接的上限。
BACKGROUND_START_DEFAULT_WAIT_SECONDS = 30.0
# 启动等待到期放弃后，写停止意图并结清原记录时排队等 Store 锁的上限；锁仍被占就保留未确认，不抢写。
BACKGROUND_START_ABANDON_SETTLE_SECONDS = 0.5
LAUNCH_SPEC_SCHEMA = "background_process_launch.v6"


# LLM: 启动等待在入口只算一次单调时钟绝对截止时间，贯穿准入、预留、派生、观察与最终交接，不再分阶段重启倒计时。
# 函数用途: 返回本次启动等待宿主交接的绝对单调时钟截止时间。
def _startup_deadline(request: BackgroundLaunchRequest, explicit: float | None) -> float:
    if explicit is not None:
        deadline = time.monotonic() + explicit
        if request.deadline_monotonic > 0:
            return min(deadline, request.deadline_monotonic)
        return deadline
    if request.deadline_monotonic > 0:
        return request.deadline_monotonic
    return time.monotonic() + BACKGROUND_START_DEFAULT_WAIT_SECONDS


# LLM: 仅新启动准入调用；不收紧历史validator，可信home不得从cwd补造，共享MCP的业务空字段不参与此门。
# 函数用途: 在日志、预留和进程副作用前拒绝缺失、非规范或互相冲突的owner路径。
def validate_launch_owner_scopes(access: ProcessAccessScope, execution: ProcessExecutionScope) -> None:
    homes = (access.owner_home, execution.owner_home)
    if any(type(value) is not str or not value or value.strip() != value for value in homes):
        raise ValueError("managed background owner home required")
    if any(not Path(value).is_absolute() or str(Path(value).resolve()) != value for value in homes):
        raise ValueError("managed background owner home must be canonical")
    if homes[0] != homes[1]:
        raise ValueError("managed background owner home conflict")


# LLM: 参数来自已授权宿主，env 不写磁盘；stdio 绑定 launcher，显式保留只控制记录裁剪，不改变执行归属或进程寿命。
# 类用途: 汇总一次托管启动的命令、归属、字节通道和权限，启动前拒绝相互矛盾的寿命或输出设置。
@dataclass(frozen=True)
class BackgroundLaunchRequest:
    argv: list[str]
    command: str
    cwd: Path
    log_path: Path | None
    env: dict[str, str]
    max_log_bytes: int
    store_root: Path
    access_scope: ProcessAccessScope
    execution_scope: ProcessExecutionScope
    completion_target: dict[str, str] = field(default_factory=dict)
    authority_check: Callable[[], None] | None = field(default=None, repr=False, compare=False)
    deadline_monotonic: float = 0.0
    stop_on_launcher_exit: bool = False
    io_mode: str = "log"
    activation: PluginActivationRef | None = None
    retain_until_consumed: bool = False
    exact_read_scope: dict[str, object] | None = None
    # LLM: 监听范围是结构化声明：loopback（默认）只允许本机回环监听，lan 由用户经审批/长期授权放开；enforce=False 时 host 只记
    #   listener_warning 不回收。值在 __post_init__ 规范化，进入 launch spec 与会话记录，host 按真实 socket 表核对。
    listen_scope: str = DEFAULT_LISTEN_SCOPE
    listen_scope_enforce: bool = True
    host_output_redaction: object | None = field(default=None, kw_only=True, repr=False, compare=False)

    # LLM: 先纯校验owner路径再验寿命/通道；历史读取不受影响，共享资源仍附原激活引用，不以展示字段跳过复查。
    # 函数用途: 在创建记录前验证寿命、管道、保留策略、监听范围与可信激活引用；任务启动不加载插件存储。
    def __post_init__(self) -> None:
        validate_launch_owner_scopes(self.access_scope, self.execution_scope)
        if self.exact_read_scope is not None:
            from .process_scope import validate_exact_process_read_scope
            object.__setattr__(self, 'exact_read_scope', validate_exact_process_read_scope(self.exact_read_scope))
        object.__setattr__(self, "listen_scope", normalize_listen_scope(self.listen_scope))
        if type(self.listen_scope_enforce) is not bool:
            raise ValueError("managed background listen scope enforcement flag invalid")
        if (type(self.deadline_monotonic) not in {int, float}
                or not math.isfinite(self.deadline_monotonic) or self.deadline_monotonic < 0
                or type(self.stop_on_launcher_exit) is not bool
                or type(self.retain_until_consumed) is not bool):
            raise ValueError("managed background lifetime invalid")
        if not isinstance(self.io_mode, str) or self.io_mode not in {"log", "stdio"}:
            raise ValueError("managed background I/O mode invalid")
        if self.io_mode == "stdio":
            if (not self.stop_on_launcher_exit or self.log_path is not None
                    or type(self.max_log_bytes) is not int or self.max_log_bytes != 0):
                raise ValueError("managed stdio requires attached lifetime without log output")
        elif self.log_path is None:
            raise ValueError("managed background log path required")
        if self.activation is not None:
            from ..plugin_activation_ref import PluginActivationRef
            from .process_session_store import process_session_store_root

            if not isinstance(self.activation, PluginActivationRef):
                raise ValueError("managed background activation reference invalid")
            owner = self.activation.owner()
            if self.store_root != process_session_store_root(owner.home_dir, owner.home_dir):
                raise ValueError("managed background activation store conflict")


# LLM: session 已在 Store 交接；process 的 stdio 管道交给调用方关闭，句柄不充当另一份生命周期权威。
# 类用途: 把同一个持久会话、本地托管句柄和可选字节管道交给调用方，不重新登记 ID。
@dataclass(frozen=True)
class HostedBackgroundProcess:
    process: subprocess.Popen
    record: dict[str, object]
    store_root: Path


class BackgroundProcessLauncher(Protocol):
    """可信宿主实现须沿请求的唯一 Store 做锁内准入/启动/交接和出生核验。

    不接收模型实现；不得裸启动、另建账或把启动后错误说成未启动。
    启动后错误须携原 session/清理事实的 BackgroundLaunchError。
    """

    def __call__(self, request: BackgroundLaunchRequest, *,
                 startup_timeout_seconds: float = 3.0) -> HostedBackgroundProcess: ...


# LLM: 启动错误保留已有会话和清理事实；child 创建已准入后不可宣称未发生，更不能据异常自动重放。
# 类用途: 向 Shell 返回明确失败类型、原 session 和清理是否确认，不包含环境变量或密钥。
class BackgroundLaunchError(RuntimeError):
    # LLM: 原异常仅用于分类，消息不展开私有启动参数；记录只交宿主投影。
    # 函数用途: 建立带精确启动事实的失败回执。
    def __init__(
        self,
        cause: Exception,
        record: dict[str, object],
        confirmed: bool,
        cleanup_error: dict[str, object] | None = None,
        *,
        process: subprocess.Popen | None = None,
    ) -> None:
        super().__init__(f"managed background launch failed: {type(cause).__name__}")
        self.cause = cause
        self.record = record
        self.cleanup_confirmed = confirmed
        self.cleanup_error = cleanup_error
        self.process = process


class _StartupAuthorityTimeout(TimeoutError):
    """本代启动观察在取得进程记录锁前用完预算。"""


class _StartupHostExited(RuntimeError):
    """本代宿主在等待进程记录锁期间已按出生身份确认退出。"""


# LLM: 准入与交接在原 Store 锁内；Popen 只执行一次，提交后异常恢复原 session；未交出的 stdio 由本入口关闭。
# 函数用途: 预留资源并启动独立 host，交接成功后返回原句柄及管道，失败精确清理。
def start_background_process(
    request: BackgroundLaunchRequest, *, startup_timeout_seconds: float | None = None,
    launcher: BackgroundProcessLauncher | None = None,
) -> HostedBackgroundProcess:
    if not request.argv or not all(isinstance(item, str) and item for item in request.argv):
        raise ValueError("managed background argv is invalid")
    startup_deadline = _startup_deadline(request, startup_timeout_seconds)
    if launcher is not None:
        _require_admission(request)
        remaining = startup_deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("managed background startup timeout")
        try:
            hosted = launcher(request, startup_timeout_seconds=remaining)
        except BackgroundLaunchError:
            raise
        except Exception as exc:
            raise BackgroundLaunchError(exc, {}, False) from exc
        try:
            _require_admission(request)
            if hosted.store_root != request.store_root:
                raise ValueError("managed background launcher store conflict")
        except Exception as exc:
            try:
                cleanup = stop_process_session(ProcessSessionStore(request.store_root), hosted.record,
                                               host_process=hosted.process)
            except ProcessSessionCleanupError as cleanup_exc:
                raise BackgroundLaunchError(exc, cleanup_exc.record, False, cleanup_exc.report,
                                            process=hosted.process) from exc
            except Exception:
                raise BackgroundLaunchError(exc, hosted.record, False, process=hosted.process) from exc
            finally:
                if request.io_mode == "stdio":
                    _close_unhanded_pipes(hosted.process)
            raise BackgroundLaunchError(exc, cleanup.record, cleanup.confirmed) from exc
        return hosted
    store = ProcessSessionStore(request.store_root)
    session_id = f"bg-{int(time.time())}-{uuid.uuid4().hex[:16]}"
    record = _reservation(request, session_id)
    spawn_nonce = str(record.get("spawn_nonce") or "")
    process, birth = None, ""
    redaction_read = redaction_write = None
    if request.host_output_redaction is not None and request.io_mode == "log" and os.name == "posix":
        redaction_read, redaction_write = os.pipe()
    handed_off = False
    spec_path = store.root / ".launches" / f"{session_id}.json"
    def check_launch_wait() -> None:
        raise_if_cancelled()
        if time.monotonic() >= startup_deadline:
            raise _StartupAuthorityTimeout("managed background startup authority lock deadline")

    try:
        with store.transaction(wait_check=check_launch_wait) as transaction:
            _require_admission(request)
            if time.monotonic() >= startup_deadline:
                raise TimeoutError("managed background startup timeout")
            record = transaction.write(record)
            # 启动 spec 含命令参数，写走私有原语：目录缺失按 0700 建、文件出生 0600、原子替换；
            # 已存在的目录一律不动（不再显式 chmod 收紧）。
            write_private_json_file_atomic_unlocked(
                spec_path,
                {
                    "schema": LAUNCH_SPEC_SCHEMA,
                    "session_id": session_id,
                    "command_argv": request.argv,
                    "max_log_bytes": request.max_log_bytes,
                    "deadline_monotonic": request.deadline_monotonic,
                    "stop_on_launcher_exit": request.stop_on_launcher_exit,
                    "io_mode": request.io_mode,
                    "listen_scope": request.listen_scope,
                    "listen_scope_enforce": request.listen_scope_enforce,
                    "activation": request.activation.to_payload() if request.activation is not None else None,
                    "spawn_nonce": spawn_nonce,
                },
            )
        with store.transaction(wait_check=check_launch_wait) as transaction:
            _require_admission(request)
            if time.monotonic() >= startup_deadline:
                raise TimeoutError("managed background startup timeout")
            current = transaction.load(session_id)
            if current is None or current["stop_requested"] or current["status"] != "starting":
                raise RuntimeError("managed background reservation revoked")
            popen = subprocess.Popen
            if os.name == "posix" and popen is SpawnPopen.__base__:
                popen = SpawnPopen
            process = popen(
                [
                    sys.executable,
                    "-u",
                    "-m",
                    "agent_py_agent.agent.tooling.background_process_host",
                    "--store",
                    str(store.root),
                    "--session",
                    session_id,
                    "--spec",
                    str(spec_path),
                    *(["--redaction-fd", str(redaction_read)] if redaction_read is not None else []),
                ],
                stdin=subprocess.PIPE if request.io_mode == "stdio" else subprocess.DEVNULL,
                stdout=subprocess.PIPE if request.io_mode == "stdio" else subprocess.DEVNULL,
                stderr=subprocess.PIPE if request.io_mode == "stdio" else subprocess.DEVNULL,
                env=dict(request.env),
                **({"pass_fds": (redaction_read,)} if redaction_read is not None else {}),
                start_new_session=os.name != "nt",
                creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                if os.name == "nt"
                else 0,
            )
            birth = capture_process_birth_token(process.pid)
            if not birth:
                raise OSError("managed background host identity unavailable")
        if redaction_read is not None:
            os.close(redaction_read)
            redaction_read = None
            values = request.host_output_redaction.snapshot.secret_values
            with os.fdopen(redaction_write, "wb") as transport:
                redaction_write = None
                transport.write(json.dumps(values, ensure_ascii=False).encode("utf-8"))
        _observe_startup(store, session_id, process.pid, birth, max(0.0, startup_deadline - time.monotonic()))
        with store.transaction(wait_check=check_launch_wait) as transaction:
            _require_admission(request)
            if time.monotonic() >= startup_deadline:
                raise TimeoutError("managed background startup timeout")
            current = transaction.load(session_id)
            if (
                current is None
                or current["stop_requested"]
                or (current["status"] not in {"running", "exited"} and not _host_settled_terminal(current))
            ):
                raise RuntimeError("managed background handoff unavailable")
            expected_identity = SubprocessBirthIdentity(
                pid=process.pid,
                birth_token=birth,
                spawn_nonce=spawn_nonce,
            )
            if not verify_birth_handshake(expected_identity, current, require_nonce=False):
                raise RuntimeError("managed background host identity conflict")
            if current["status"] == "running" and _process_instance_terminated(process.pid, birth):
                raise RuntimeError("managed background host disappeared before handoff")
            raise_if_cancelled()
            record = transaction.write({**current, "handoff_confirmed": True})
        handed_off = True
        return HostedBackgroundProcess(process, record, store.root)
    except (_StartupAuthorityTimeout, _StartupHostExited) as exc:
        if process is None and not record.get("revision"):
            raise BackgroundLaunchError(exc, record, True) from exc
        # 原记录锁仍可能被占用：先只按出生身份终止本次尚未交接的已知实例，不以 OS 回执代签持久退出。
        #   再在有界的锁等待内沿其它启动失败同一 _abort_launch 写停止意图并结清原记录（未开 child 记 not_started）：
        #   宿主未登记时死宿主回收按启动方仍活而不接手，启动方不结清这条预留就会永远停在 starting。锁仍被占就保留未确认。
        receipts = ()
        try:
            receipts = (terminate_process_tree(
                process.pid, process, expected_birth_token=birth, grace_seconds=0.5,
            ),) if process is not None else ()
            cleanup = ProcessSessionCleanupError(exc, record, receipts, False)
        except (OSError, RuntimeError, TypeError, ValueError) as cleanup_error:
            cleanup = ProcessSessionCleanupError(cleanup_error, record, (), False)
        # 已按出生身份证实终止的实例不再交给 _abort_launch 二次终止：已回收的 Popen 拿不到确认回执，会把结清误记成未确认。
        survivor = None if receipts and all(receipt.confirmed for receipt in receipts) else process
        try:
            settled, confirmed = _abort_launch(
                store, record, survivor, birth,
                lock_wait_seconds=BACKGROUND_START_ABANDON_SETTLE_SECONDS,
            )
        except ProcessSessionCleanupError:
            raise BackgroundLaunchError(exc, record, False, cleanup.report, process=process) from exc
        raise BackgroundLaunchError(exc, settled, confirmed, process=process) from exc
    except Exception as exc:
        report = store.load(session_id)
        if report.record.get("handoff_confirmed") and process is not None:
            handed_off = True
            return HostedBackgroundProcess(process, report.record, store.root)
        try:
            record, confirmed = _abort_launch(store, report.record or record, process, birth)
        except ProcessSessionCleanupError as cleanup_exc:
            raise BackgroundLaunchError(exc, cleanup_exc.record, False, cleanup_exc.report, process=process) from exc
        raise BackgroundLaunchError(exc, record, confirmed, process=process) from exc
    finally:
        for descriptor in (redaction_read, redaction_write):
            if descriptor is not None:
                os.close(descriptor)
        if process is not None and not handed_off and request.io_mode == "stdio":
            _close_unhanded_pipes(process)
        try:
            spec_path.unlink(missing_ok=True)
        except OSError:
            pass


# LLM: 启动失败时尚无外部 reader/writer，只有本入口拥有管道；关闭不代表未知进程已清理。
# 函数用途: 回收没有交给调用方的三路字节管道，避免失败重试留下文件描述符。
def _close_unhanded_pipes(process: subprocess.Popen) -> None:
    for stream in (process.stdin, process.stdout, process.stderr):
        if stream is not None:
            try:
                stream.close()
            except OSError:
                pass


# LLM: 任务/激活及记录保留策略由可信宿主冻结；不从访问、通知或目录推导身份，保留不扩大执行权限。
# 函数用途: 创建尚无 host/child 的 v4 预留；共享连接不借用任务身份，stdio 不登记虚假日志。
def _reservation(request: BackgroundLaunchRequest, session_id: str) -> dict[str, object]:
    launcher_pid = os.getpid()
    birth = capture_process_birth_token(launcher_pid)
    if not birth:
        raise OSError("managed background launcher identity unavailable")
    return {
        "schema": PROCESS_SESSION_SCHEMA,
        "session_id": session_id,
        "revision": 0,
        "access_scope": asdict(request.access_scope),
        "execution_scope": asdict(request.execution_scope),
        "activation_scope": asdict(request.activation.scope) if request.activation is not None else None,
        "retain_until_consumed": request.retain_until_consumed,
        "exact_read_scope": request.exact_read_scope,
        "launcher_pid": launcher_pid,
        "launcher_birth_token": birth,
        "spawn_nonce": new_spawn_nonce(),
        "pid": 0,
        "pid_birth_token": "",
        "child_pid": 0,
        "child_pid_birth_token": "",
        "reserved_at": time.time(),
        "started_at": 0,
        "finished_at": None,
        "exit_code": None,
        "status": "starting",
        "stop_requested": False,
        "handoff_confirmed": False,
        "child_launch_started": False,
        "command": request.command,
        "cwd": str(request.cwd),
        "listen_scope": request.listen_scope,
        "output_file": str(request.log_path) if request.log_path is not None else "",
        "host_state_file": "",
        "completion_target": dict(request.completion_target),
        "completion_notice_id": "",
    }


# LLM: 在原资源锁内复读同一激活，不取插件写锁；撤销先提交安装表再冻结资源，不能反向嵌套两把写锁。
# 函数用途: 核对取消、原执行权、激活和期限，拒绝撤销后的预留、启动及交接。
def _require_admission(request: BackgroundLaunchRequest) -> None:
    raise_if_cancelled()
    if request.deadline_monotonic and time.monotonic() >= request.deadline_monotonic:
        raise TimeoutError("managed background deadline")
    if request.authority_check is not None:
        request.authority_check()
    if request.activation is not None:
        request.activation.require(allow_preparing=True)
    raise_if_cancelled()


# LLM: host 在启动窗口内按自己的结构化原因（listen_scope_violation、deadline_exceeded、log_limit_exceeded）回收 child 并确认
#   终态时，记录带 reason 与 finished_at；这不是"启动被撤销"，而是要交给调用方如实投影的终态。stop_requested 的 killed 仍按撤销处理。
# 函数用途: 判断一条 killed 记录是不是 host 自己结清的终态。
def _host_settled_terminal(record: dict[str, object]) -> bool:
    return (
        record.get("status") == "killed"
        and not record.get("stop_requested")
        and bool(record.get("reason"))
        and record.get("finished_at") is not None
    )


# LLM: host 退出后须复读原 Store，缺失/未终态/撤销仍失败；取消由未交接清理处理，退出码留给调用方裁决。
#   host 自己结清的 killed 终态（_host_settled_terminal）视同 exited 交接。
# 函数用途: 等待 host 绑定并观察真实业务状态，消除读旧状态后进程退出的窗口，不重启命令或延长等待。
def _observe_startup(
    store: ProcessSessionStore, session_id: str, host_pid: int, birth: str, timeout: float
) -> None:
    deadline = time.monotonic() + max(0.0, timeout)
    settled_at = None
    host_exited = False
    lock_wait_started: float | None = None
    next_liveness_probe = 0.0

    def check_authority_wait() -> None:
        nonlocal lock_wait_started, next_liveness_probe
        now = time.monotonic()
        if now >= deadline:
            raise _StartupAuthorityTimeout("managed background startup authority lock deadline")
        # 仅在确实发生锁竞争等待时按 0.1s 节流探测宿主出生身份（不取锁）：无竞争路径零额外开销，
        # 短命令写完 exited 后退出的正常读盘不会被提前打断；锁被长占时死宿主快速失败而不空等默认 30s。
        if lock_wait_started is None:
            lock_wait_started = now
            next_liveness_probe = now + 0.1
        elif now >= next_liveness_probe:
            next_liveness_probe = now + 0.1
            if _process_instance_terminated(host_pid, birth):
                raise _StartupHostExited("managed background host exited while waiting for authority lock")

    while True:
        raise_if_cancelled()
        lock_wait_started = None
        try:
            with store.transaction(wait_check=check_authority_wait) as transaction:
                record = transaction.load(session_id)
        except (_StartupAuthorityTimeout, _StartupHostExited):
            raise
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            raise OSError("managed background authority unreadable") from exc
        if not record:
            raise OSError("managed background authority unreadable")
        if _host_settled_terminal(record):
            # host 已按结构化原因（如监听范围越界）回收并写下终态：交接给调用方投影，不当成启动被撤销。
            return
        if record["stop_requested"] or record["status"] in {"unknown", "not_started", "killed"}:
            raise RuntimeError("managed background startup revoked or unresolved")
        if record["status"] == "exited":
            return
        if host_exited:
            raise RuntimeError("managed background host exited without terminal authority")
        now = time.monotonic()
        if now >= deadline:
            raise TimeoutError("managed background startup timeout")
        if record["status"] == "running":
            settled_at = settled_at or now + BACKGROUND_START_SETTLE_SECONDS
            if now >= settled_at:
                return
        if _process_instance_terminated(host_pid, birth):
            host_exited = True
            continue
        time.sleep(min(0.02, max(0.0, deadline - now)))


def _lock_wait_budget(seconds: float | None):
    return process_completion_deadline(time.monotonic() + seconds) if seconds is not None else nullcontext()


# LLM: 只重读并停止原 ID，不重新按任务选择；写回失败不抹去可能的启动副作用，launcher 永不进入终止列表。
#   lock_wait_seconds 只约束每次等 Store 锁的耗时，在锁外终止进程之后重新起算，不让终止耗时挤掉无竞争的最终写回。
# 函数用途: 撤销尚未交接的启动，清理已知实例，保留未知或确认未启动的原记录。
def _abort_launch(
    store: ProcessSessionStore,
    record: dict[str, object],
    process: subprocess.Popen | None,
    birth: str,
    *,
    lock_wait_seconds: float | None = None,
) -> tuple[dict[str, object], bool]:
    confirmed = False
    try:
        with _lock_wait_budget(lock_wait_seconds), store.transaction() as transaction:
            current = transaction.load(record["session_id"])
            if current is None:
                return record, process is None
            record = transaction.write({**current, "stop_requested": True})
        if record["pid"]:
            stop_options = {"lock_wait_seconds": lock_wait_seconds} if lock_wait_seconds is not None else {}
            cleanup = stop_process_session(store, record, host_process=process, **stop_options)
            return cleanup.record, cleanup.confirmed
        confirmed = process is None
        if process is not None:
            receipt = terminate_process_tree(
                process.pid, process, expected_birth_token=birth, grace_seconds=0.5
            )
            confirmed = receipt.confirmed
        with _lock_wait_budget(lock_wait_seconds), store.transaction() as transaction:
            current = transaction.load(record["session_id"])
            if current is not None and not current["child_launch_started"]:
                record = transaction.write(
                    {
                        **current,
                        "status": "not_started",
                        "finished_at": time.time(),
                        "termination": {"confirmed": confirmed, "method": "launch_aborted"},
                    }
                )
        return record, confirmed
    except ProcessSessionCleanupError:
        raise
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        raise ProcessSessionCleanupError(
            exc, record, (), bool(record.get("stop_requested"))
        ) from exc
