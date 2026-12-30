
# LLM: 归属仍读process_scope；只读探针合并ps与微秒birth投影，终止选取强制新鲜关系，未知不冒充死亡或授权。
# 前台自然退出按启动身份清理原组；旧locale仅缓存同PID/原token/当前token的原生复核成功等价，不缓存存活或改写原账。
#   只reap本Registry持有的外层host Popen；终态先写后退的窗口保留待回收句柄，不发信号也不替代整树终止证明。
# 模块用途: 查询或精确停止受管进程，观测有界日志和读取故障；进程身份、退出与清理事实仍由原生命周期入口决定。
from __future__ import annotations

import contextlib
import contextvars
import errno
import logging
import os
import random
import re
import signal
import subprocess
import sys
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from copy import deepcopy
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar
from weakref import WeakSet, WeakValueDictionary

from ..common.cancellation import current_cancellation_token, raise_if_cancelled
from ..common.config_paths import DEFAULT_CONFIG, default_config_path
from ..common.process_spawn import spawn_run
from ..common.step_looks import after_external_change, once, step_real_directory
from ..common.subprocess_admission import SUBPROCESS_LATE_EXIT_POLL_SECONDS
from ..common.subprocess_supervision import pidfd_signal_verified, pidfd_supported
from .active_service_guard import registered_gateways
from .process_scope import ProcessAccessScope
from .process_session_records import (
    MANAGED_PROCESS_SESSION_SCHEMAS,
    PROCESS_TERMINAL_STATUSES,
)
from .process_session_store import (
    ProcessPruneSweep,
    ProcessSessionStore,
    process_session_error_report,
)

if TYPE_CHECKING:
    from ..attempt.egress_broker import SandboxEgressPlan
    from ..common.darwin_process_types import KinfoProc

_IS_WINDOWS = os.name == "nt"
_PROC_MOUNTED = Path("/proc/self/stat").exists()
_DEFAULT_SUBPROCESS_RUN = subprocess.run
_LOGGER = logging.getLogger(__name__)

# LLM: 只存原生复核成功的精确三元组；锁只护查找与发布，ps在锁外执行，FIFO最多256项，不写磁盘也不代表实例仍存活。
# 缓存用途: 让升级前旧locale指纹与新观察复用已验证的等价关系，未知/不匹配不入缓存。
_LEGACY_BIRTH_CACHE_MAX_COUNT = 256
_LEGACY_BIRTH_EQUIVALENTS: dict[tuple[int, str, str], None] = {}
_LEGACY_BIRTH_CACHE_LOCK = threading.Lock()

# 只缓存内核微秒出生身份到旧host文本的投影，不缓存存活；与旧locale等价证明共用锁，只护查找与发布（ps在锁外，发布前复核内核出生身份）。
_PID_BIRTH_TOKEN_CACHE: OrderedDict[tuple[int, str], str] = OrderedDict()
# 出生身份投影缓存最多保留2048项，不代表实例仍存活。
_PID_BIRTH_TOKEN_CACHE_MAX_COUNT = 2048
# 出生身份投影的同键在途采集（键同缓存）；只在全局锁下登记/移除，跟随者锁外等待领头者完成。
_PID_BIRTH_TOKEN_FLIGHTS: dict[tuple[int, str] | tuple[int, str, str], threading.Event] = {}
_PS_RELATION_CACHE: dict[str, tuple[float, dict[int, int], bool]] = {}
_PS_RELATION_CACHE_LOCK = threading.Lock()
# 只读ps关系表最多复用0.25秒；终止选取仍强制新鲜观察。
_PS_RELATION_CACHE_SECONDS = 0.25
_FRESH_RELATION_MAPS = threading.local()

# 杀进程时 SIGTERM 到 SIGKILL 的宽限秒数。先礼(SIGTERM 让进程自己清理)后兵
# (还活着就 SIGKILL 硬杀整组),避免留下孤儿子进程。
_KILL_GRACE_SECONDS = 3.0
# 没有 Popen 句柄的停止方（如从别的进程停插件宿主）拿不到 wait()；SIGKILL 后只留 0.5 秒核对在慢主机上会漏掉刚死的实例，
# 把它记成未确认（2026-09-25 CI 3.10 复现）。有句柄时 proc.wait(2) 已经等过，这里只需短核对。
_FINAL_CONFIRM_WITH_HANDLE_SECONDS = 0.5
# 无 Popen 句柄的停止方 SIGKILL 后核对 2 秒：慢主机上防漏判刚死的实例（2026-09-25 CI 3.10 复现）。
_FINAL_CONFIRM_WITHOUT_HANDLE_SECONDS = 2.0


# LLM: 该回执只证明本次观察到的进程树是否已终止，不证明命令成功或外部系统已回滚。
# 类用途: 把终止方式、退出码和无法确认的进程带回 shell 与后台进程控制调用方。
@dataclass(frozen=True, init=False)
class ProcessTerminationReceipt:
    method: str
    confirmed: bool
    return_code: int | None
    observed_processes: int
    unresolved_pids: tuple[int, ...] = ()
    tree_observation_complete: ClassVar[bool | None] = None
    unresolved_instances: ClassVar[tuple[dict[str, object], ...]] = ()

    def __new__(
        cls,
        method: str,
        confirmed: bool,
        return_code: int | None,
        observed_processes: int,
        unresolved_pids: tuple[int, ...] = (),
        tree_observation_complete: bool | None = None,
        unresolved_instances: tuple[dict[str, object], ...] = (),
    ) -> ProcessTerminationReceipt:
        if cls is ProcessTerminationReceipt and (
            tree_observation_complete is not None or unresolved_instances
        ):
            return object.__new__(_ExtendedProcessTerminationReceipt)
        return object.__new__(cls)

    def __init__(
        self,
        method: str,
        confirmed: bool,
        return_code: int | None,
        observed_processes: int,
        unresolved_pids: tuple[int, ...] = (),
        tree_observation_complete: bool | None = None,
        unresolved_instances: tuple[dict[str, object], ...] = (),
    ) -> None:
        del tree_observation_complete, unresolved_instances
        object.__setattr__(self, "method", method)
        object.__setattr__(self, "confirmed", confirmed)
        object.__setattr__(self, "return_code", return_code)
        object.__setattr__(self, "observed_processes", observed_processes)
        object.__setattr__(self, "unresolved_pids", unresolved_pids)


@dataclass(frozen=True)
class _ExtendedProcessTerminationReceipt(ProcessTerminationReceipt):
    tree_observation_complete: bool | None = None
    unresolved_instances: tuple[dict[str, object], ...] = ()


def serialize_cleanup_receipt(receipt: ProcessTerminationReceipt) -> dict[str, object]:
    """序列化清理回执为可持久化字典，兼容旧版 5 字段格式并保留可选实例证明。"""
    serialized: dict[str, object] = {
        "method": receipt.method,
        "confirmed": receipt.confirmed,
        "return_code": receipt.return_code,
        "observed_processes": receipt.observed_processes,
        "unresolved_pids": list(receipt.unresolved_pids),
    }
    if receipt.tree_observation_complete is not None:
        serialized["tree_observation_complete"] = receipt.tree_observation_complete
    if receipt.unresolved_instances:
        serialized["unresolved_instances"] = [
            {"pid": int(item["pid"]), "birth_token": str(item["birth_token"])}
            for item in receipt.unresolved_instances
        ]
    return serialized
# 滚动输出缓冲:查询时从日志文件尾部最多读这么多字符,够看进度/结论又不撑爆 prompt。
_OUTPUT_TAIL_CHARS = 4000
# 最多保留多少条已结束的进程记录,超了按启动时间淘汰最老的(防内存无界增长)。
_MAX_FINISHED_COUNT = 128


# LLM: 仅观察当前显式wait的单调时长；调用方仍受剩余deadline和原取消令牌约束，不缓存终态。
# 函数用途: 前半秒50ms、三秒内100ms、之后250ms核对一次原会话。
def _process_wait_interval(elapsed_s: float) -> float:
    return 0.05 if elapsed_s < 0.5 else 0.1 if elapsed_s < 3.0 else 0.25


# LLM: 只投影原受管记录是否绑定宿主收件目标，不暴露目标地址，也不声称完成事件已经送达。
# 函数用途: 给启动、状态与等待入口同一份完成唤醒能力事实。
def completion_wake_facts(record: object) -> dict[str, object]:
    enabled = bool(getattr(record, "completion_target", None))
    return {"enabled": enabled, "reason": "managed_process_exited" if enabled else "", "yield_supported": enabled}


# LLM: 结构化错误区别权威损坏和记录不存在，不展开其它会话的记录内容。
# 类用途: 阻止查询或停止在存储故障后继续使用旧缓存。
class ProcessSessionAuthorityError(RuntimeError):
    # LLM: 保留 Store 的脱敏分类供工具返回，异常消息不包含命令或身份正文。
    # 函数用途: 向调用方报告原权威不可读取。
    def __init__(self, report: dict[str, object]) -> None:
        super().__init__("managed process authority unavailable")
        self.report = report


# LLM: 记录既保存进程生命周期事实，也保存启动时的不可变访问范围；后续查询不得
# 用当前工作目录猜归属。新增生命周期字段时同步 summary 投影和进程工具测试。
# 类用途: 保存一条后台命令的进程、日志、状态和所属用户会话。
@dataclass
class BackgroundProcess:
    """一个被登记的后台进程。对标 长期助手 ProcessSession,裁剪到 my-agent 够用的字段。"""

    session_id: str
    command: str
    pid: int
    started_at: float
    access_scope: ProcessAccessScope = field(default_factory=ProcessAccessScope)
    cwd: str = ""
    output_file: str = ""
    process: subprocess.Popen | None = None  # 父进程 Popen 句柄(同进程内才有)
    child_pid: int = 0
    pid_birth_token: str = ""
    host_state_file: str = ""
    store_root: str = ""
    status: str = "running"
    exit_code: int | None = None
    finished_at: float | None = None
    completion_target: dict[str, str] = field(default_factory=dict)
    completion_notice_id: str = ""
    persisted_snapshot: dict[str, object] = field(default_factory=dict, repr=False)

    # LLM: Terminal is a typed host fact; model text and host-state prose never
    # participate in this transition.
    # 函数用途: 判断业务是否已退出、被终止或确定未启动；此标志不替代 host 资源清理回执。
    def is_terminal(self) -> bool:
        return self.status in PROCESS_TERMINAL_STATUSES

    # LLM: 摘要保留原控制标记；运行态只公开唤醒能力而非收件身份，日志错误不改进程终态。
    # 函数用途: 生成后台进程的状态和日志观测，耗时与输出增长分开，宿主 PID 保持内部使用。
    def to_summary(self, *, include_output: bool = False, output_tail_chars: int = _OUTPUT_TAIL_CHARS) -> dict[str, Any]:
        summary: dict[str, Any] = {
            "session_id": self.session_id,
            "command": self.command[:200],
            "status": self.status,
            "started_at": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(self.started_at)) if self.started_at else None,
            "uptime_seconds": max(0, int((self.finished_at or time.time()) - self.started_at)) if self.started_at else 0,
            "output_file": self.output_file,
        }
        if self.persisted_snapshot.get("schema") in MANAGED_PROCESS_SESSION_SCHEMAS:
            summary.update(stop_requested=self.persisted_snapshot["stop_requested"],
                           handoff_confirmed=self.persisted_snapshot["handoff_confirmed"])
        if self.exit_code is not None:
            summary["exit_code"] = self.exit_code
        if self.status == "running":
            summary["completion_wake"] = completion_wake_facts(self)
        # 监听范围声明、host 停止原因与越界证据都是记录里的结构化事实，原样投影给 status/list。
        for key in ("reason", "listen_scope", "listener_violation", "listener_warning"):
            if self.persisted_snapshot.get(key):
                summary[key] = self.persisted_snapshot[key]
        if include_output:
            tail = _read_log_tail(self.output_file, output_tail_chars)
            summary["output_tail"] = tail.text
            summary["output_bytes"] = tail.output_bytes
            summary["output_tail_capture"] = tail.to_fact()
        return summary

    # LLM: 保留已验证记录的全部版本字段；旧版本不升级，新版本不丢执行身份、revision 或控制事实。
    # 函数用途: 返回当前缓存快照的持久字段，Popen 永不序列化。
    def to_record(self) -> dict[str, object]:
        return {
            **self.persisted_snapshot,
            "schema": self.persisted_snapshot["schema"],
            "session_id": self.session_id,
            "command": self.command,
            "pid": self.pid,
            "child_pid": self.child_pid,
            "pid_birth_token": self.pid_birth_token,
            "started_at": self.started_at,
            "access_scope": {
                "owner_id": self.access_scope.owner_id,
                "conversation_id": self.access_scope.conversation_id,
                "owner_home": self.access_scope.owner_home,
            },
            "cwd": self.cwd,
            "output_file": self.output_file,
            "host_state_file": self.host_state_file,
            "status": self.status,
            "exit_code": self.exit_code,
            "finished_at": self.finished_at,
            "completion_target": self.completion_target,
            "completion_notice_id": self.completion_notice_id,
        }

    # LLM: 只接受 Store 验证的记录，完整保留 v1/v2/v3 字段；本地句柄只在同目录同出生实例核对后附加。
    # 函数用途: 恢复另一进程写下的当前状态、执行归属和控制事实，不从访问范围猜任务身份。
    @classmethod
    def from_record(
        cls,
        payload: dict[str, object],
        *,
        store_root: Path,
    ) -> BackgroundProcess:
        scope = dict(payload.get("access_scope") or {})
        exit_code = payload.get("exit_code")
        finished_at = payload.get("finished_at")
        return cls(
            session_id=str(payload["session_id"]),
            command=str(payload.get("command") or ""),
            pid=int(payload["pid"]),
            started_at=float(payload["started_at"]),
            access_scope=ProcessAccessScope(
                owner_id=str(scope.get("owner_id") or ""),
                conversation_id=str(scope.get("conversation_id") or ""),
                owner_home=str(scope.get("owner_home") or ""),
            ),
            cwd=str(payload.get("cwd") or ""),
            output_file=str(payload.get("output_file") or ""),
            child_pid=int(payload.get("child_pid") or 0),
            pid_birth_token=str(payload.get("pid_birth_token") or ""),
            host_state_file=str(payload.get("host_state_file") or ""),
            store_root=str(store_root),
            status=str(payload.get("status") or "running"),
            exit_code=int(exit_code) if exit_code is not None else None,
            finished_at=float(finished_at) if finished_at is not None else None,
            completion_target=dict(payload.get("completion_target") or {}),
            completion_notice_id=str(payload.get("completion_notice_id") or ""),
            persisted_snapshot=dict(payload),
        )


_TEST_PROCESS_SPAWN_HOOK: Callable[[BackgroundProcess], None] | None = None


# LLM: 仅供 pytest 注入创建观察者；默认关闭，不改变生产启动与出生探针。
# 函数用途: 安装或撤销测试派生进程登记回调。
def set_test_process_spawn_hook(hook: Callable[[BackgroundProcess], None] | None) -> None:
    global _TEST_PROCESS_SPAWN_HOOK
    _TEST_PROCESS_SPAWN_HOOK = hook


# LLM: 只在显式接管创建的进程后通知，不在探针、读取或缓存恢复时触发。
# 函数用途: 向当前测试发送新受管进程的独立快照。
def _notify_test_process_spawn(proc: BackgroundProcess) -> None:
    hook = _TEST_PROCESS_SPAWN_HOOK
    if hook is not None:
        hook(replace(proc, completion_target=dict(proc.completion_target),
                     persisted_snapshot=deepcopy(proc.persisted_snapshot)))


# LLM: host/child 各自校验创建出生身份；Store 丢失或 host 退出不丢 child，返回未确认事实供 pytest 诊断。
# 函数用途: 先尝试原受管停止，再依次精确回收创建时冻结的 host 与 child，绝不盲发旧 PGID 信号。
def reap_test_registered_process(entry: dict[str, Any]) -> dict[str, Any]:
    try:
        pid = int(entry.get("pid") or 0)
    except (TypeError, ValueError, OverflowError):
        return {"confirmed": False, "reason": "invalid_pid"}
    birth = str(entry.get("pid_birth_token") or "")
    if pid <= 1 or pid == os.getpid():
        return {"confirmed": False, "reason": "protected_pid"}
    managed, errors, instances = False, [], []
    try:
        if birth and _test_process_target_allowed(pid):
            managed = _stop_test_registered_session(entry, pid, birth)
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        errors.append({"stage": "managed_stop", "error_type": type(exc).__name__})
    targets = [(pid, birth, entry.get("popen"))]
    child = int(entry.get("child_pid") or 0)
    if child > 0 and child != pid:
        targets.append((child, str(entry.get("child_pid_birth_token") or ""), None))
    for target, token, handle in targets:
        try:
            instances.append(_reap_test_process_instance(target, token, handle))
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            instances.append({"pid": target, "confirmed": False, "error_type": type(exc).__name__})
    return {"confirmed": bool(managed or instances and all(row["confirmed"] for row in instances)),
            "managed_confirmed": bool(managed), "instances": instances, "errors": errors}


# LLM: 独立拒绝保护 PID/原组/缺失出生；匹配 birth 的僵尸组长须先走树快照，不能先 poll 丢失同组后代身份。
# 函数用途: 先精确清理仍有原身份的进程树，再确认已消失或复用的旧实例，真实回执原样返回。
def _reap_test_process_instance(pid: int, birth: str, proc) -> dict[str, Any]:
    if not birth or not _test_process_target_allowed(pid):
        return {"pid": pid, "confirmed": False, "reason": "protected_or_unidentified"}
    if proc is not None and getattr(proc, "pid", None) != pid:
        proc = None
    if _same_process(pid, birth):
        return {"pid": pid, **asdict(terminate_process_tree(pid, proc, expected_birth_token=birth))}
    if _process_instance_terminated(pid, birth):
        if proc is not None:
            proc.poll()
        return {"pid": pid, "confirmed": True, "method": "already_gone"}
    return {"pid": pid, "confirmed": False, "reason": "identity_unavailable"}


# LLM: 只核对明确 PID 的进程组；不存在允许后续受管入口清理原 child，未知组拒绝，不做 PID 差集。
# 函数用途: 排除 init、pytest 自身和 pytest 进程组，跨平台保留保守边界。
def _test_process_target_allowed(pid: int) -> bool:
    if pid <= 1 or pid == os.getpid():
        return False
    if _IS_WINDOWS:
        return True
    try:
        return os.getpgid(pid) != os.getpgrp()
    except ProcessLookupError:
        return True
    except OSError:
        return False


# LLM: Store 必须匹配登记的 host/child、owner/task 身份；原停止事务 CAS 拒绝同名替换，不重选新资源。
# 函数用途: 优先清理原受管绑定并返回真实确认，失败后仍可沿原创建快照精确回收。
def _stop_test_registered_session(entry: dict[str, Any], pid: int, birth: str) -> bool:
    from .process_session_cleanup import stop_process_session

    session, root = entry.get("session_id"), entry.get("store_root")
    if not session or not root:
        return False
    store = ProcessSessionStore(root)
    report = store.load(str(session))
    payload = report.record
    if (report.load_error or payload.get("schema") not in MANAGED_PROCESS_SESSION_SCHEMAS
            or payload.get("pid") != pid or payload.get("pid_birth_token") != birth
            or not _test_session_identity_matches(entry, payload)):
        return False
    for key in ("pid", "child_pid"):
        target = int(payload.get(key) or 0)
        if target and not _test_process_target_allowed(target):
            return False
    proc = entry.get("popen")
    if proc is not None and getattr(proc, "pid", None) != pid:
        proc = None
    return stop_process_session(store, payload, host_process=proc).confirmed


# LLM: 创建期完整 child 对必须与 Store 相同（含空值），未知不能充当当前 child 的通配符；执行身份不猜补。
# 函数用途: 阻止同名 Store 或后续补写 child 将测试的停止权限转移到另一出生实例。
def _test_session_identity_matches(entry, payload) -> bool:
    expected_child = (int(entry.get("child_pid") or 0), str(entry.get("child_pid_birth_token") or ""))
    stored_child = (int(payload.get("child_pid") or 0), str(payload.get("child_pid_birth_token") or ""))
    if expected_child != stored_child:
        return False
    return (not entry.get("owner_id") or entry["owner_id"] == (payload.get("access_scope") or {}).get("owner_id")) and (
        not entry.get("task_id") or entry["task_id"] == (payload.get("execution_scope") or {}).get("root_task_id"))


# LLM: 只移除指定规范目录和 session 缓存；无目录时只接受唯一匹配，保留原 host 句柄回收责任，不写 Store 或发信号。
# 函数用途: 让测试仅清掉已到期会话，不破坏其它 owner 或仍有效的共享 fixture 查找索引。
def _forget_cached_process_session(registry, session_id: str, store_root) -> None:
    root = registry._resolve_root(session_id, store_root)
    if root is not None:
        with registry._root_lock(root):
            registry._discard_cached((root, session_id))


# LLM: 日志观测只携读取事实，不能决定进程状态或扩大路径权限；正文与元数据分开，避免再造输出归档。
# 类用途: 保存一次限量日志尾读的文本、同fd文件长度、截断、编码和读取失败事实。
@dataclass(frozen=True)
class ProcessLogTail:
    text: str = ""
    output_bytes: int | None = None
    bytes_read: int = 0
    limit_bytes: int = 0
    truncated: bool = False
    invalid_utf8: bool = False
    error_type: str = ""
    expired: bool = False

    # LLM: 字段来自本次读取；只为过期的规范 job 日志追加标记，其余事实字典逐字段保持原样。
    # 函数用途: 为现有进程工具投影日志读取事实，不修改原进程状态。
    def to_fact(self) -> dict[str, object]:
        fact = {"bytes_read": self.bytes_read, "limit_bytes": self.limit_bytes,
                "truncated": self.truncated, "invalid_utf8": self.invalid_utf8,
                "error_type": self.error_type}
        if self.expired:
            fact["expired"] = True
        return fact


# LLM: 先打开再fstat同一fd，read最多取观察长度与预算的小者；并发追加不纳入本次观察，短读/坏UTF8均结构化。
#   原max_chars接口实际一直按字节预算；读失败只影响观测，不能改变进程状态、权限或停止目标。
# 函数用途: 有界读取已授权日志文件尾部，返回文本及同一次读取的截断/失败事实，不吞成假空成功。
def _read_log_tail(output_file: str, max_chars: int) -> ProcessLogTail:
    limit = max(0, int(max_chars))
    if not output_file or not limit:
        return ProcessLogTail(limit_bytes=limit)
    size = None
    try:
        with Path(output_file).open("rb") as handle:
            size = os.fstat(handle.fileno()).st_size
            handle.seek(max(0, size - limit))
            raw = handle.read(min(size, limit))
    except FileNotFoundError as exc:
        path = Path(output_file)
        if path.parent.name == ".background_jobs" and re.fullmatch(r"job-\d+\.log", path.name):
            return ProcessLogTail(limit_bytes=limit, error_type="FileNotFoundError", expired=True)
        return ProcessLogTail(output_bytes=size, limit_bytes=limit, error_type=type(exc).__name__)
    except OSError as exc:
        return ProcessLogTail(output_bytes=size, limit_bytes=limit, error_type=type(exc).__name__)
    return _log_tail_result(raw, size=size, limit=limit)


# LLM: 严格解码失败时保留原replacement展示但单列坏编码；读取预算不足和观察后截断都不能声称完整。
# 函数用途: 将有限日志字节转成原尾部展示与采集事实，日志截断提示只供阅读。
def _log_tail_result(raw: bytes, *, size: int, limit: int) -> ProcessLogTail:
    try:
        text, invalid = raw.decode("utf-8"), False
    except UnicodeDecodeError:
        text, invalid = raw.decode("utf-8", errors="replace"), True
    short_read = len(raw) < min(size, limit)
    if size > limit:
        newline = text.find("\n")
        if newline != -1:
            text = text[newline + 1:]
        text = f"...[日志已截断,只显示尾部 {len(text)} 字符]...\n{text}"
    return ProcessLogTail(text, size, len(raw), limit, size > limit or short_read, invalid,
                          "short_read" if short_read else "")


# 本进程建过的 registry（弱引用，不延长无人再用的实例寿命）；fork 子侧回调逐个重置它们的进程私有状态。
_LIVE_REGISTRIES: WeakSet[ProcessRegistry] = WeakSet()


# LLM: after_in_child 在 fork 返回子进程之前、子进程任何代码取用继承锁之前运行；只换新锁和清本地句柄，不读写磁盘、不发信号。
#   模块级出生身份/ps 关系缓存锁同理（ps 采集期间一直持锁），在途采集的领头线程不在子进程里，跟随者会无限等待；
#   已缓存的内核出生身份描述的是别的进程，fork 后仍有效，保留。
# 函数用途: fork 子侧重置全部存活 registry 的互斥、根锁表、回收标记与父进程 Popen 句柄缓存，以及模块级缓存锁与在途表。
def _reset_registries_after_fork() -> None:
    global _LEGACY_BIRTH_CACHE_LOCK, _PID_BIRTH_TOKEN_FLIGHTS, _PS_RELATION_CACHE_LOCK
    _LEGACY_BIRTH_CACHE_LOCK, _PS_RELATION_CACHE_LOCK = threading.Lock(), threading.Lock()
    _PID_BIRTH_TOKEN_FLIGHTS = {}
    for registry in tuple(_LIVE_REGISTRIES):
        registry._reset_after_fork_in_child()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_registries_after_fork)


# LLM: 只缓存原Store记录和本进程句柄；指纹比较共用旧locale复核门，观察未知不复用句柄，锁仍registry到Store。
#   移除缓存不放弃host回收责任；最多64个未退出Popen等后续操作非阻塞poll，不改变业务终态或发送信号。
# 类用途: 按精确范围查询、等待和停止后台会话，兼容旧出生指纹但不新建权威或改写持久记录。
@dataclass(frozen=True)
class _ManagedEgressExit:
    process: subprocess.Popen | None
    instances: tuple[tuple[int, str], ...]
    plan: SandboxEgressPlan

    def physically_exited(self) -> bool:
        if self.process is not None and self.process.poll() is None:
            return False
        return all(_process_instance_terminated(pid, birth) for pid, birth in self.instances)


class ProcessRegistry:
    # LLM: key 同时包含规范目录和 session ID；不同 owner 的同名句柄不会复用进程对象。
    # 函数用途: 初始化本进程缓存、互斥和仅保存外层host句柄的待回收列表。
    def __init__(self) -> None:
        self._processes: dict[tuple[str, str], BackgroundProcess] = {}
        self._lock = threading.Lock()
        self._root_locks: WeakValueDictionary[str, Any] = WeakValueDictionary()
        self._active_hosts: dict[int, subprocess.Popen] = {}
        self._pending_reap: list[subprocess.Popen[str]] = []
        self._pending_egress: dict[int, _ManagedEgressExit] = {}
        # 后台回收线程所属进程号；0 表示未运行。fork 后子进程里号不相等，按未运行重新拉起。
        self._reaper_pid = 0
        _LIVE_REGISTRIES.add(self)

    # LLM: fork 子进程只剩执行 fork 的线程；父进程其它线程持有的 _lock / 根锁在子进程里永远没人释放，第一次登记、
    #   查询或拉起回收线程就会永久等待（daemonize 等 fork 不 exec 的路径）。父进程的 Popen 句柄不是子进程的子进程：
    #   在子进程里 poll 会因 ECHILD 被误记成已退出，发信号则打到不属于自己的进程。
    # 函数用途: 在 fork 子侧、任何继承锁被获取之前，重建进程私有互斥/根锁表/回收标记，并丢掉父进程的 Popen 句柄；
    #   磁盘会话记录仍是权威，子进程按出生标识核对，不认领父进程句柄。
    def _reset_after_fork_in_child(self) -> None:
        self._lock = threading.Lock()
        self._root_locks = WeakValueDictionary()
        self._active_hosts = {}
        self._pending_reap = []
        self._pending_egress = {}
        self._reaper_pid = 0
        for record in self._processes.values():
            record.process = None

    def _resolve_root(self, session_id: str, store_root: str | Path | None) -> str | None:
        if store_root:
            return str(Path(store_root).expanduser().resolve(strict=False))
        with self._lock:
            matches = [root for root, sid in self._processes if sid == session_id]
        return matches[0] if len(matches) == 1 else None

    def _root_lock(self, root: str):
        # 返回值在整个 with 块持强引用，空闲目录的锁随最后一个调用释放。
        with self._lock:
            lock = self._root_locks.get(root)
            if lock is None:
                lock = threading.RLock()
                self._root_locks[root] = lock
            return lock

    def _drain_pending_reap(self) -> None:
        with self._lock:
            candidates = tuple(self._pending_reap)
        done = {id(proc) for proc in candidates if proc.poll() is not None}
        if done:
            with self._lock:
                self._pending_reap[:] = [proc for proc in self._pending_reap if id(proc) not in done]

    def _reap_popen_or_retain_locked(self, proc: subprocess.Popen[str] | None, *, wait_seconds: float = 0.05) -> None:
        if proc is None:
            return
        if proc.poll() is None and wait_seconds > 0:
            with contextlib.suppress(subprocess.TimeoutExpired, OSError, ValueError):
                proc.wait(timeout=wait_seconds)
        if proc.poll() is not None:
            self._drain_pending_reap()
            return
        self._drain_pending_reap()
        with self._lock:
            if all(pending is not proc for pending in self._pending_reap):
                if len(self._pending_reap) >= 64:
                    raise RuntimeError("managed host reap capacity exhausted")
                self._pending_reap.append(proc)
        self._ensure_child_reaper()

    # LLM: 已交接的后台 host 是本进程有意不前台等待的直接子进程；原先只在有人查询该会话或登记新会话时才 poll，
    #   无人再问的已退出 host 会在网关整个寿命里停成 <defunct>（60-TUI 2026-11-27：两只僵尸存活 1 小时以上）。
    #   后台回收线程只对本进程持有的 Popen 句柄做非阻塞 poll（WNOHANG，经 Popen 自带 waitpid 锁与其它 wait 串行），
    #   不发信号、不读写持久记录、不改业务终态；同代进程退出后仅移交 L2 清理，不在回收线程做内核或审计写入。
    #   没有活跃句柄和待交接资源时线程在锁内撤销运行标记后退出，下一次登记再拉起。
    # 函数用途: 确保持有未回收子进程句柄时后台回收线程在运行。
    def _ensure_child_reaper(self) -> None:
        with self._lock:
            if self._reaper_pid == os.getpid():
                return
            self._reaper_pid = os.getpid()
        thread = threading.Thread(target=self._child_reaper_loop, name="process-registry-reaper", daemon=True)
        try:
            # 空白 contextvars 上下文启动，不继承调用方的凭据/脱敏绑定。
            contextvars.Context().run(thread.start)
        except Exception as error:  # noqa: BLE001 起不来只影响及时回收；下次登记或查询仍会重试与 poll
            with self._lock:
                self._reaper_pid = 0
            _LOGGER.warning("process registry reaper did not start: %s", type(error).__name__)

    # LLM: 每轮锁内复制句柄清单、锁外逐个 poll；轮询间隔沿用子进程晚退出确证的同一间隔并叠加随机错峰。
    # 函数用途: 回收本进程持有但无人查询的已退出 host 句柄，清单里全部已回收时退出。
    def _child_reaper_loop(self) -> None:
        while True:
            with self._lock:
                hosts = tuple(self._active_hosts.items())
                pending = tuple(self._pending_egress.items())
                if not hosts and not self._pending_reap and not pending:
                    self._reaper_pid = 0
                    return
            ended = []
            for key, proc in hosts:
                with contextlib.suppress(Exception):  # 探不到不等于已退出；下一轮再试
                    if proc.poll() is not None:
                        ended.append(key)
            if ended:
                with self._lock:
                    for key in ended:
                        self._active_hosts.pop(key, None)
            self._drain_pending_reap()
            for key, operation in pending:
                try:
                    if operation.physically_exited() and operation.plan.handoff_netns_cleanup():
                        with self._lock:
                            self._pending_egress.pop(key, None)
                except (OSError, RuntimeError, ValueError) as exc:
                    _LOGGER.warning("MANAGED_PROCESS_EGRESS_CLEANUP_DEFERRED: %s", type(exc).__name__)
            time.sleep(SUBPROCESS_LATE_EXIT_POLL_SECONDS * random.uniform(0.5, 1.5))

    def retain_managed_egress(self, record: dict[str, object], process: subprocess.Popen | None,
                              plan: SandboxEgressPlan) -> None:
        """以原宿主和子进程出生身份确认退出，再将 L2 资源交给清理服务。"""
        if plan.netns_handle is None:
            return
        host = record.get("pid")
        child = record.get("child_pid")
        if (process is not None and host and process.pid != host) or (
            process is None and not (type(host) is int and host > 0 and record.get("pid_birth_token"))
        ):
            return  # 无法证明身份，保留持久化资源交冷恢复。
        instances = []
        if process is None:
            instances.append((host, str(record["pid_birth_token"])))
        if type(child) is int and child > 0 and child != host:
            birth = record.get("child_pid_birth_token")
            if not birth:
                return
            instances.append((child, str(birth)))
        with self._lock:
            self._pending_egress.setdefault(id(plan), _ManagedEgressExit(process, tuple(instances), plan))
        self._ensure_child_reaper()

    def retain_child_reap(self, process: subprocess.Popen) -> None:
        """保留本进程的直接子进程句柄；后台核验只回收该句柄，不重发信号。"""
        self._reap_popen_or_retain_locked(process, wait_seconds=0)

    def _discard_cached(self, key: tuple[str, str]) -> BackgroundProcess | None:
        with self._lock:
            old = self._processes.get(key)
        if old is not None:
            self._reap_popen_or_retain_locked(old.process, wait_seconds=0.0)
            with self._lock:
                self._processes.pop(key, None)
        return old

    # LLM: 原记录必须已经提交；附加 Popen 不新建 ID 或重写生命周期，实例不符明确拒绝。
    # 函数用途: 接管已交接的同一会话并通知可选测试观察者，保留可回收的本地 host 句柄。
    def attach(self, payload: dict[str, object], process: subprocess.Popen, store_root: Path) -> BackgroundProcess:
        from .process_session_records import merge_process_record

        store_root = Path(store_root).expanduser().resolve(strict=False)
        with self._root_lock(str(store_root)):
            record = self._visible_record_locked(str(payload["session_id"]), None, store_root)
            if record is None:
                raise ProcessSessionAuthorityError({"error_type": "authority_missing"})
            merge_process_record(payload, record.to_record())
            if process.pid != record.pid:
                raise ValueError("managed process handle conflict")
            record.process = process
            with self._lock:
                self._active_hosts[id(process)] = process
            self._ensure_child_reaper()
            try:
                self._prune_finished_locked(store_root)
            except (OSError, RuntimeError, ValueError) as exc:
                # 交接已提交且句柄已挂上；历史裁剪失败只延后到下一次启动或完成协调的周期裁剪，不能把已启动命令报成结果未知。
                _LOGGER.warning("PROCESS_ATTACH_PRUNE_DEFERRED %s",
                                process_session_error_report(exc, "process_registry.attach_prune"))
            _notify_test_process_spawn(record)
            return record

    # LLM: 越界和缺失统一为空，损坏权威必须报错而不是拿缓存补成功；日志只能在范围校验后读取。
    # 函数用途: 获取当前有效会话，并检查托管进程是否失去控制。
    def get(self, session_id: str, access_scope: ProcessAccessScope | None = None,
            store_root: str | Path | None = None) -> BackgroundProcess | None:
        store_root = self._resolve_root(session_id, store_root)
        if store_root is None:
            return None
        with self._root_lock(store_root):
            record = self._visible_record_locked(session_id, access_scope, store_root)
            if record is not None:
                self._refresh_locked(record)
            return record

    # LLM: v2/v3 只信原 Store 终态，host 丢失不是 child 退出；v1 保留原终态读取，旧 v2 不得误走该分支。
    #   业务终态只对持有的外层host做有界reap；未退出则保留待回收，不改WNOWAIT或业务树清理顺序。
    # 函数用途: 更新失去托管的未知状态，或读取旧版本已经退出的命令结果。
    def _refresh_locked(self, record: BackgroundProcess) -> None:
        self._drain_pending_reap()
        if record.is_terminal():
            self._reap_popen_or_retain_locked(record.process, wait_seconds=0.05)
            return
        pid = record.pid or record.persisted_snapshot["launcher_pid"]
        birth = record.pid_birth_token or record.persisted_snapshot["launcher_birth_token"]
        if not _process_instance_terminated(pid, birth) or record.status == "unknown":
            return
        try:
            with ProcessSessionStore(record.store_root).transaction() as transaction:
                current = transaction.load(record.session_id)
                if current is None:
                    raise ProcessSessionAuthorityError({"error_type": "authority_missing"})
                # 刚读取的较新终态或实例绑定优先，不能把旧观察写给不同的启动阶段。
                if current == record.persisted_snapshot:
                    current = transaction.write({**current, "status": "unknown"})
                self._cache_payload(current, Path(record.store_root))
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            self._discard_cached((record.store_root, record.session_id))
            raise ProcessSessionAuthorityError(process_session_error_report(exc, "process_registry.refresh")) from exc
        return

    # LLM: 状态与日志来自同一个范围内的当前记录；PID 不进入模型摘要。
    # 函数用途: 查询后台进度和最近输出。
    def status(self, session_id: str, access_scope: ProcessAccessScope | None = None,
               store_root: str | Path | None = None) -> dict[str, Any] | None:
        record = self.get(session_id, access_scope, store_root)
        return record.to_summary(include_output=True) if record is not None else None

    def exact_state(self, session_id, access_scope, execution_scope, read_context, store_root, *, refresh=True):
        """只观察已证明的同一执行，既不打开日志，也不调用含命令/路径的旧summary。"""
        from dataclasses import asdict

        store_root = self._resolve_root(session_id, store_root)
        if store_root is None:
            return None
        with self._root_lock(store_root):
            record = self._visible_record_locked(session_id, access_scope, store_root)
            if record is None or not all(asdict(execution_scope).values()):
                return None
            snapshot = record.persisted_snapshot
            proof = snapshot.get('exact_read_scope')
            if (not isinstance(proof, dict) or read_context is None
                    or snapshot.get('execution_scope') != asdict(execution_scope)
                    or proof.get('read_context') != read_context.to_payload()):
                return None
            if refresh:
                self._refresh_locked(record)
                record = self._visible_record_locked(session_id, access_scope, store_root)
                if (record is None or record.persisted_snapshot.get('execution_scope') != asdict(execution_scope)
                        or record.persisted_snapshot.get('exact_read_scope') != proof):
                    return None
            result = {'session_id': record.session_id, 'status': record.status,
                      'content_withheld_reason': 'EXACT_PROCESS_STATE_ONLY'}
            if record.exit_code is not None:
                result['exit_code'] = record.exit_code
            return result

    def wait_exact_state(self, session_id, access_scope, execution_scope, read_context, store_root,
                         timeout_seconds, *, pending_input_probe=None):
        """每轮重核原身份；等待沿原取消/插话探针有界，不读取输出文件。"""
        started = time.monotonic()
        deadline = started + max(0.0, timeout_seconds)
        token = current_cancellation_token()
        while True:
            raise_if_cancelled()
            result = self.exact_state(session_id, access_scope, execution_scope, read_context, store_root)
            if result is None:
                return None
            terminal = result['status'] in PROCESS_TERMINAL_STATUSES
            remaining = deadline - time.monotonic()
            if terminal or remaining <= 0:
                return {**result, 'wait_timed_out': not terminal}
            if pending_input_probe is not None and pending_input_probe():
                return {**result, 'wait_timed_out': False, 'wait_yielded': True}
            interval = min(_process_wait_interval(time.monotonic() - started), remaining)
            token.wait(interval) if token is not None else time.sleep(interval)

    # LLM: 简单内部调用沿结构化报告入口，模型工具需直接消费 list_report 中的错误。
    # 函数用途: 返回当前可见的进程摘要列表。
    def list(self, access_scope: ProcessAccessScope | None = None, store_root: str | Path | None = None) -> list[dict[str, Any]]:
        rows, _errors = self.list_report(access_scope, store_root)
        return rows

    # LLM: 枚举先刷新权威；业务范围显式排除共享激活，redo 故障不能回退到旧成功视图。
    #   每次枚举顺带非阻塞reap待退出host，即使原会话已经被移除或已发完成通知。
    # 函数用途: 列出当前范围的后台会话，并单列损坏或恢复错误。
    def list_report(self, access_scope: ProcessAccessScope | None = None, store_root: str | Path | None = None,
                    *, active_task_id: str | None = None) -> tuple[list[dict[str, Any]], list[dict[str, object]]]:
        self._drain_pending_reap()
        if store_root:
            roots = (str(Path(store_root).expanduser().resolve(strict=False)),)
        else:
            with self._lock:
                roots = tuple({root for root, _sid in self._processes})
        errors = []
        records = []
        for root in roots:
            store = ProcessSessionStore(root)
            if active_task_id is None:
                payloads, read_errors = store.list_records()
            else:
                active = store.active_task_records(active_task_id)
                payloads, read_errors = active.records, active.load_errors
            errors.extend(read_errors)
            for payload in payloads:
                record = BackgroundProcess.from_record(payload, store_root=Path(root))
                if access_scope is None or (
                    payload.get("activation_scope") is None and record.access_scope == access_scope
                ):
                    records.append(record)
        records.sort(key=lambda item: (item.is_terminal(), -item.started_at))
        return [record.to_summary() for record in records], errors

    def list_page(
        self, scope: ProcessAccessScope, store_root: str | Path, *, limit: int, cursor: str = ""
    ) -> tuple[list[dict[str, Any]], list[dict[str, object]], str]:
        self._drain_pending_reap()
        store = ProcessSessionStore(store_root)
        page = store.list_page(scope, limit=limit, cursor=cursor)
        rows = [BackgroundProcess.from_record(record, store_root=store.root).to_summary() for record in page.records]
        return rows, page.load_errors, page.next_cursor

    # LLM: v2/v3 精确冻结一个 ID 再锁外清理；业务范围不得访问共享激活，launcher 绝不参与终止。
    # 函数用途: 停止显式指定的会话；只有可信树退出回执才报告已停止。
    def kill(self, session_id: str, access_scope: ProcessAccessScope | None = None,
             store_root: str | Path | None = None) -> dict[str, Any] | None:
        store_root = self._resolve_root(session_id, store_root)
        if store_root is None:
            return None
        with self._root_lock(store_root):
            record = self._visible_record_locked(session_id, access_scope, store_root)
            if record is None:
                return None
            payload, process = record.to_record(), record.process
            root = Path(record.store_root)
            from .process_session_cleanup import stop_process_session

            cleanup = stop_process_session(ProcessSessionStore(root), payload, host_process=process)
            if cleanup.authority_missing:
                # 与旧版路径同一口径：权威记录不见了就是权威读不出，不是“停止未确认”（这时一个信号都没发）。
                raise ProcessSessionAuthorityError({"error_type": "authority_missing"})
            summary = BackgroundProcess.from_record(cleanup.record, store_root=root).to_summary()
            stored_cleanup = (cleanup.record.get("termination") or {}).get("cleanup")
            if isinstance(stored_cleanup, dict):
                summary["termination"] = deepcopy(stored_cleanup)
            else:
                summary["termination"] = {
                    "confirmed": cleanup.confirmed,
                    "instances": [serialize_cleanup_receipt(r) for r in cleanup.terminations],
                }
            return summary

    # LLM: 每轮观察原 Store 的阶段变化，单调时长退避且截断到剩余预算；取消仅释放等待，不能推断child已结束。
    # 函数用途: 在宿主取消和超时范围内等待同一个 session 的可信终态。
    def wait(self, session_id: str, timeout_seconds: float, access_scope: ProcessAccessScope | None = None,
             store_root: str | Path | None = None, *,
             pending_input_probe: Callable[[], bool] | None = None) -> dict[str, Any] | None:
        started_monotonic = time.monotonic()
        deadline = started_monotonic + max(0.0, float(timeout_seconds or 0.0))
        token = current_cancellation_token()
        while True:
            raise_if_cancelled()
            record = self.get(session_id, access_scope, store_root)
            if record is None:
                return None
            remaining = deadline - time.monotonic()
            if record.is_terminal() or remaining <= 0:
                summary = record.to_summary(include_output=True)
                summary["wait_timed_out"] = not record.is_terminal()
                return summary
            if pending_input_probe is not None and pending_input_probe():
                # 让出的是当前工具等待，不是后台执行体；保留原句柄、出生身份和退出责任。
                summary = record.to_summary(include_output=True)
                summary.update(wait_timed_out=False, wait_yielded=True, wait_yield_reason="turn_input_pending")
                return summary
            interval = min(_process_wait_interval(time.monotonic() - started_monotonic), remaining)
            token.wait(interval) if token is not None else time.sleep(interval)

    # LLM: 无 root 内部查询只允许缓存唯一匹配；业务 scope 显式拒绝共享激活，不能凭已知句柄越过归属。
    #   正常容量下权威损坏/缺失沿原错误；移交host回收责任满额时先报容量异常并保留缓存，不授权发信号。
    # 函数用途: 从权威目录读当前记录，再做访问身份比较。
    def _visible_record_locked(self, session_id: str, access_scope: ProcessAccessScope | None,
                               store_root: str | Path | None) -> BackgroundProcess | None:
        root = Path(store_root)
        report = ProcessSessionStore(root).load(session_id)
        if report.load_error:
            self._discard_cached((str(root), session_id))
            raise ProcessSessionAuthorityError(report.load_error)
        if not report.record:
            cached = self._discard_cached((str(root), session_id))
            if cached is not None and not cached.is_terminal():
                raise ProcessSessionAuthorityError({"error_type": "active_authority_missing"})
            return None
        record = self._cache_payload(report.record, root)
        return record if access_scope is None or (
            record.persisted_snapshot.get("activation_scope") is None and record.access_scope == access_scope
        ) else None

    # LLM: 同地址/PID的不同文本须将缓存和存储指纹同时绑定新内核观察；不能拿缓存token冒充当前活体，未知不复用句柄。
    #   旧句柄无法复用时仅poll并留待回收，绝不将它附给不同实例或以退出码推断业务终态。
    # 函数用途: 刷新可信快照并兼容旧locale，阻止把旧Popen附给复用PID的新实例，不改写存储token。
    def _cache_payload(self, payload: dict[str, object], root: Path) -> BackgroundProcess:
        key = (str(root), str(payload["session_id"]))
        with self._lock:
            cached = self._processes.get(key)
        fresh = BackgroundProcess.from_record(payload, store_root=root)
        if cached is not None:
            try:
                current = fresh.pid_birth_token
                if cached.pid == fresh.pid and cached.pid_birth_token != current:
                    current = capture_process_birth_token(fresh.pid)
                same = (cached.pid == fresh.pid
                        and _birth_token_matches(fresh.pid, cached.pid_birth_token, current)
                        and _birth_token_matches(fresh.pid, fresh.pid_birth_token, current))
            except (OSError, subprocess.TimeoutExpired, ValueError):
                same = False
            if same:
                fresh.process = cached.process
            else:
                self._reap_popen_or_retain_locked(cached.process, wait_seconds=0.0)
            cached.__dict__.update(fresh.__dict__)
            return cached
        with self._lock:
            self._processes[key] = fresh
        return fresh

    # LLM: 只裁剪确认终态；磁盘仅操作当前调用目录，不能因其它 owner 的损坏影响本次交接。
    #   先poll原待回收句柄，裁剪记录前将未退出host留待回收；不能改变业务终态或发信号。
    # 函数用途: 限制已完成缓存数量，并在本次启动所属的原目录裁剪历史。
    def _prune_finished_locked(self, store_root: Path) -> None:
        self._drain_pending_reap()
        with self._lock:
            finished = [(key, rec) for key, rec in self._processes.items()
                        if key[0] == str(store_root) and rec.is_terminal()]
        finished.sort(key=lambda item: item[1].finished_at or item[1].started_at)
        for key, _record in finished[:max(0, len(finished) - _MAX_FINISHED_COUNT)]:
            self._discard_cached(key)
        ProcessSessionStore(store_root).prune_finished(_MAX_FINISHED_COUNT, due=ProcessPruneSweep())

    # LLM: 精确 session/目录或唯一同名缓存才可撤下；沿原有界句柄回收，不写权威或发信号。
    # 函数用途: 忘记已到期测试会话，保留其它共享资源的无 root 查询能力。
    def forget(self, session_id: str, store_root: str | Path | None = None) -> None:
        _forget_cached_process_session(self, session_id, store_root)

    # LLM: 只丢本进程记录缓存；持有的host句柄只非阻塞poll并留待回收，不改持久记录或发信号。
    # 函数用途: 清除会话缓存，仍保留host的有界回收责任；测试负责显式结束自己创建的活资源。
    def clear(self) -> None:
        self._drain_pending_reap()
        with self._lock:
            keys = tuple(self._processes)
        for key in keys:
            with self._root_lock(key[0]):
                self._discard_cached(key)


def _pid_alive(pid: int) -> bool:
    """跨平台进程存活探测。pid<=0 视为无效。"""
    if not pid or pid <= 0:
        return False
    if _IS_WINDOWS:
        from ..common.heartbeat import windows_process_alive

        return windows_process_alive(pid) is not False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # 存在但无权限发信号,仍算存活
    except OSError:
        return False
    return True


# LLM: 仅前台采集完成后调用；有启动身份先清树后poll；缺启动身份先由原写门拒绝清树，再仅取原句柄父退出码。
# Windows 保留原 Popen 退出路径；本入口不选择后台/PTY，不持久化另一套资源账，联测 shell foreground cleanup。
# 函数用途: 分开返回真实父退出码与进程树回执；身份不可核验始终不发信号、不确认整树退出。
def finish_foreground_process(
    proc: subprocess.Popen,
    *,
    expected_birth_token: str | None,
) -> tuple[int | None, ProcessTerminationReceipt | None]:
    if _IS_WINDOWS:
        return proc.poll(), None
    if not expected_birth_token:
        termination = terminate_process_tree(proc.pid, proc, expected_birth_token="")
        return proc.poll(), termination
    if proc.returncode is None and not _process_instance_terminated(proc.pid, expected_birth_token or ""):
        return None, None
    termination = terminate_process_tree(proc.pid, proc, expected_birth_token=expected_birth_token or "")
    return proc.poll(), termination


def _configured_gateway_root(path: Path) -> Path:
    from ..settings import load_config
    from ..settings.defaults import default_agent_config
    from ..user_space.runtime_paths import runtime_paths_for_config

    config = default_agent_config() if path == DEFAULT_CONFIG else load_config(path)
    return step_real_directory(runtime_paths_for_config(config)["gateway_workspace"])


def gateway_signal_exclusions() -> tuple[dict[int, bool], set[int]]:
    """只共享本步的目录解析，每次发信号前重读两份登记。"""
    # measured: 12-29 实跑独立会话的网关仍被父进程清理命中两次，守护进程日志与登记同目录。
    log = os.environ.get("MY_AGENT_DAEMON_LOG_PATH")
    if log:
        root = step_real_directory(Path(log).parent)
    else:
        path = default_config_path()
        root = once((_configured_gateway_root, path), lambda: _configured_gateway_root(path))
    return registered_gateways(root)


# LLM: 原唯一终止入口强制本次新鲜关系再核启动指纹；不消费只读TTL缓存选信号目标，未知/不匹配均不能发信号。
# 函数用途: 确认同一实例后有界发送TERM/KILL并回收，出生观察失败返回identity_unavailable而非假冒换PID。
def terminate_process_tree(
    pid: int,
    proc: subprocess.Popen | None,
    *,
    grace_seconds: float | None = None,
    expected_birth_token: str | None = None,
    deadline: float | None = None,
) -> ProcessTerminationReceipt:
    """终止观察到的后代进程树，并返回退出核对结果。

    POSIX:先快照 root 的全部后代,对每个进程组和 pid 发 SIGTERM,宽限后再对
      仍为同一进程实例的存活者发 SIGKILL。不能只 killpg(root):bwrap
      ``--new-session`` 会在里面再建 session/process-group,否则 npm/test 等后代
      能逃逸并继续持有 stdout/stderr pipe。
    核对回执只认“进程实例”:某个 PID 一旦被证明消失(不存在/僵尸/出生标识已变),
      后续同号 PID 被别的进程复用也不能把它记回 unresolved(2026-09-25 CI 复现)。
    Windows:taskkill /T /F 杀整棵进程树(/T 含子进程,/F 强制)。
    """
    def unresolved_root(method: str, count: int, token: str | None = None, *, complete: bool = False):
        instances = ({"pid": pid, "birth_token": token},) if token else ()
        return ProcessTerminationReceipt(method, False, None, count, (pid,),
                                         tree_observation_complete=complete, unresolved_instances=instances)

    if pid <= 0:
        return ProcessTerminationReceipt("noop", False, None, 0, tree_observation_complete=False)
    if expected_birth_token == "":
        return unresolved_root("identity_unavailable", 0)
    if _IS_WINDOWS or pid == os.getpid():
        if expected_birth_token is not None and not _same_process(pid, expected_birth_token):
            return unresolved_root("identity_changed", 0)
        if pid == os.getpid():
            return unresolved_root("protected_self", 0)
        def protected(verified):
            token = expected_birth_token or capture_process_birth_token(pid)
            return unresolved_root("protected_gateway" if verified else "identity_unavailable",
                                   1, token, complete=bool(token and verified))

        gateways, _ = gateway_signal_exclusions()
        if pid in gateways:
            return protected(gateways[pid])
        if gateways:
            # taskkill /T 不能跳过子树。沿本次父表上溯，弹出已查边也能终止复用 PID 形成的环。
            parents, observed = _read_ps_relation_map("ppid")
            if not observed or not gateways.keys() <= parents.keys():
                return unresolved_root("identity_unavailable", 1, expected_birth_token)
            for member in gateways:
                while member in parents:
                    member = parents.pop(member)
                    if member == pid:
                        return unresolved_root("protected_gateway", 1, expected_birth_token)
        try:
            return _terminate_windows_tree(pid, proc, deadline=deadline)
        # keep: TASKKILL_FAILED 整树终止未获确认，记录原错，复核后只允许使用原有的子进程句柄。
        except (OSError, subprocess.SubprocessError) as exc:
            _LOGGER.warning("TASKKILL_FAILED pid=%s error=%s", pid, exc)
        if proc is not None:
            gateways, _ = gateway_signal_exclusions()
            if pid in gateways:
                return protected(gateways[pid])
            try:
                proc.kill()
                return unresolved_root("popen.kill", 1, expected_birth_token)
            # keep: PROCESS_KILL_FAILED 补杀失败仍保留原代未决回执，不能据异常推断进程已退出。
            except OSError as exc:
                _LOGGER.warning("PROCESS_KILL_FAILED pid=%s error=%s", pid, exc)
        return unresolved_root("taskkill/T/F", 1, expected_birth_token)
    snapshot, complete = _fresh_process_tree_snapshot(pid)
    if expected_birth_token is not None:
        if not snapshot.get(pid):
            return unresolved_root("identity_unavailable", len(snapshot), expected_birth_token)
        try:
            same = _birth_token_matches(pid, expected_birth_token, snapshot[pid])
        except (OSError, subprocess.TimeoutExpired, ValueError):
            return unresolved_root("identity_unavailable", len(snapshot), expected_birth_token)
        if not same:
            return unresolved_root("identity_changed", len(snapshot))
    if deadline is None and not complete and snapshot.get(pid) and _same_process(pid, snapshot[pid]):
        for _ in range(2):
            time.sleep(0.01)
            retry_snapshot, retry_complete = _fresh_process_tree_snapshot(pid)
            if not retry_snapshot.get(pid) or not _birth_tokens_match(snapshot[pid], retry_snapshot[pid]):
                break
            _merge_tree_snapshot(snapshot, retry_snapshot, set())
            if retry_complete:
                complete = True
                break
    method = "already_gone"
    # 已证明消失的进程实例不再重查：PID 在宽限期后被新进程复用时，os.kill 探测会重新成功，
    # 但那已经是另一个实例；只有快照里同 PID 换了出生标识（根的新后代）才重新纳入核对。
    terminated: set[int] = set()
    signalled = _signal_process_snapshot(snapshot, signal.SIGTERM)
    if isinstance(signalled, str):
        return unresolved_root(signalled, 1, snapshot[pid], complete=signalled == "protected_gateway")
    grace = _KILL_GRACE_SECONDS if grace_seconds is None else max(0.0, grace_seconds)
    if deadline is not None:
        grace = min(grace, max(0.0, (deadline - time.monotonic()) / 2))
    if signalled:
        method = "SIGTERM"
        if not _wait_process_snapshot_gone(snapshot, proc, grace, terminated):
            # 根进程已回收时 PID 可能复用；只能对仍是原实例的根补充后代，不能杀到另一棵新树。
            if snapshot.get(pid) and _same_process(pid, snapshot[pid]):
                current, current_complete = _fresh_process_tree_snapshot(pid)
                _merge_tree_snapshot(snapshot, current, terminated)
                complete = complete and current_complete
            escalated = _signal_process_snapshot(snapshot, signal.SIGKILL)
            if isinstance(escalated, str):
                return unresolved_root(method, 1, snapshot[pid], complete=escalated == "protected_gateway")
            if escalated:
                method = "SIGTERM->SIGKILL"
    if proc is not None:
        try:
            proc.wait(timeout=2 if deadline is None else min(2, max(0, deadline - time.monotonic())))
        except (subprocess.TimeoutExpired, OSError, ValueError):
            pass
    final_grace = _FINAL_CONFIRM_WITH_HANDLE_SECONDS if proc is not None else _FINAL_CONFIRM_WITHOUT_HANDLE_SECONDS
    if deadline is not None:
        final_grace = min(final_grace, max(0, deadline - time.monotonic()))
    _wait_process_snapshot_gone(snapshot, proc, final_grace, terminated)
    unresolved = {member: token for member, token in snapshot.items()
                  if member not in terminated and not _process_instance_terminated(member, token)}
    instances = tuple({"pid": member, "birth_token": token} for member, token in unresolved.items() if token)
    # 有存活成员缺出生标识时，后续不能按裸 PID 核销。
    complete = bool(complete) and len(instances) == len(unresolved)
    code = proc.poll() if proc is not None else None
    confirmed = complete and not unresolved and (proc is None or code is not None)
    return ProcessTerminationReceipt(method, confirmed, code, len(snapshot), tuple(unresolved),
                                     tree_observation_complete=complete, unresolved_instances=instances)


def _terminate_windows_tree(pid: int, proc: subprocess.Popen | None, *, deadline: float | None) -> ProcessTerminationReceipt:
    """仅在 taskkill 成功且直接子进程已回收时确认。"""
    result = spawn_run(
        ["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, text=True,
        timeout=10 if deadline is None else min(10, max(0, deadline - time.monotonic())),
    )
    timeout = 2 if deadline is None else min(2, max(0, deadline - time.monotonic()))
    code = proc.wait(timeout=timeout) if proc is not None else None
    confirmed = result.returncode == 0 and code is not None
    return ProcessTerminationReceipt("taskkill/T/F", confirmed, code, 1, () if confirmed else (pid,),
                                     tree_observation_complete=confirmed)


class _ProcessTree(dict[int, str]):
    """保留本轮采集到的父子关系，同组成员不一定是组长的后代。"""

    def __init__(self, root: int):
        super().__init__()
        self.root = root
        self.parents: dict[int, int] = {}


# LLM: Darwin默认限定原生父/组枚举，Linux单遍proc；其它POSIX共享观察缓存，终止仍须fresh，map替身合同不变。
# 函数用途: 只读采集原进程树及已换父进程的同组后代出生标识，供本次终止和退出核对共用。
def _process_tree_snapshot(root_pid: int) -> tuple[dict[int, str], bool]:
    if root_pid <= 0:
        return {}, False
    if (_native_posix_probe_enabled() and _process_parent_map is _DEFAULT_PROCESS_PARENT_MAP
            and _process_group_map is _DEFAULT_PROCESS_GROUP_MAP):
        from ..common import process_identity as native

        if native.sys.platform == "darwin":
            return _darwin_process_tree_snapshot(root_pid)
    children: dict[int, list[int]] = {}
    if (Path("/proc").is_dir() and _process_parent_map is _DEFAULT_PROCESS_PARENT_MAP
            and _process_group_map is _DEFAULT_PROCESS_GROUP_MAP):
        birth = capture_process_birth_token(root_pid)
        parents, groups = _linux_proc_parent_and_group_maps()
        complete = bool(parents) and getattr(parents, "complete", True)
        group_members, group_complete = _exclusive_group_members(root_pid, groups=groups)
        # 预取表也必须被扫描前的同一组长身份约束，不能把旧组成员套给复用后的PID。
        if group_members and (not birth or not _same_process(root_pid, birth)):
            group_members, group_complete = [], False
    else:
        parents, complete = _process_parent_map()
        group_members, group_complete = _exclusive_group_members(root_pid)
    for child, parent in parents.items():
        children.setdefault(parent, []).append(child)
    complete = complete and group_complete
    snapshot = _ProcessTree(root_pid)
    pending = [root_pid, *group_members]
    while pending:
        current = pending.pop()
        if current <= 0 or current in snapshot:
            continue
        snapshot[current] = capture_process_birth_token(current)
        snapshot.parents[current] = parents.get(current, 0)
        pending.extend(children.get(current, ()))
    complete = complete and all(token or _process_instance_terminated(pid, "") for pid, token in snapshot.items())
    return snapshot, complete


def _darwin_kernel_process_record(pid: int) -> tuple[KinfoProc, str] | None:
    """定点读取并验证同一 PID 的完整内核记录与微秒出生身份。"""
    if sys.platform != "darwin":
        return None
    import ctypes

    from ..common.darwin_process_types import KinfoProc
    from ..common.heartbeat import _darwin_sysctl

    try:
        if type(pid) is not int or pid <= 0 or ctypes.c_int(pid).value != pid:
            return None
        if ctypes.sizeof(ctypes.c_void_p) != 8 or ctypes.sizeof(KinfoProc) != 648:
            return None
        query = _darwin_sysctl()
        if query is None:
            return None
        mib, value = (ctypes.c_int * 4)(1, 14, 1, pid), KinfoProc()
        size = ctypes.c_size_t(ctypes.sizeof(value))
        if query(mib, 4, ctypes.byref(value), ctypes.byref(size), None, 0) != 0:
            return None
        stamp = value.kp_proc.p_un.p_starttime
        if (size.value != ctypes.sizeof(value) or value.kp_proc.p_pid != pid
                or stamp.tv_sec <= 0 or not 0 <= stamp.tv_usec < 1000000):
            return None
        return value, f"{stamp.tv_sec}:{stamp.tv_usec:06d}"
    except (ImportError, OSError, TypeError, ValueError, AttributeError):
        return None


def _darwin_zombie_kernel_identity(pid: int, *, allow_exiting: bool = False) -> tuple[int, str] | None:
    """核对同一内核记录的出生和组；P_WEXIT 仅供识别身份，不能证明进程已终止。"""
    observation = _darwin_kernel_process_record(pid)
    if observation is None:
        return None
    value, birth = observation
    # Darwin sys/proc.h 的 P_WEXIT 在 SZOMB 之前置位，这段期间 libproc 会返回 ESRCH。
    exiting = allow_exiting and bool(value.kp_proc.p_flag & 0x00002000)
    if value.kp_eproc.e_pgid <= 0 or (value.kp_proc.p_stat != b'\x05' and not exiting):
        return None
    return value.kp_eproc.e_pgid, birth


def _darwin_zombie_root_info(pid: int) -> tuple[int, str] | None:
    """核对退出中或未回收组长的组和微秒出生时刻，观察不到时保持未知。"""
    if sys.platform == "darwin":
        identity = _darwin_zombie_kernel_identity(pid, allow_exiting=True)
        if identity is None:
            return None
        group, birth = identity
        token = _cached_host_birth_token(pid, birth, observe_birth=lambda member: _observed_zombie_birth(
            member, allow_exiting=True))
        return (group, token) if token else None
    try:
        result = spawn_run(
            ["ps", "-p", str(pid), "-o", "pid=,pgid=,stat=,lstart="],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=1, check=False,
            env={**os.environ, "LC_ALL": "C"},
        )
        if result.returncode != 0 or len(result.stdout.strip().splitlines()) != 1:
            return None
        observed_pid, group, state, started = result.stdout.strip().split(maxsplit=3)
        if int(observed_pid) != pid or int(group) <= 0 or not state.startswith("Z") or not started:
            return None
        return int(group), "host:" + started
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return None


def _darwin_process_tree_snapshot(root_pid: int, *, deadline: float | None = None) -> tuple[dict[int, str], bool]:
    """仅查选定父/独立组；关系与微秒身份同拍复核，失败不回退全机ps或借TTL授信。"""
    from ..common import process_identity as native

    def info(pid):
        row, error = native._darwin_info(pid)
        if error or row is None or row.prefix[3] != pid or row.start_sec <= 0:
            return None
        return row

    def birth(row):
        return row.start_sec, row.start_usec

    # 与原生固定枚举缓冲同界；总节点/排队项饱和时不能签完整。
    max_count = 8192
    root_row, root_error = native._darwin_info(root_pid)
    root = root_row if (root_row is not None and not root_error
                        and root_row.prefix[3] == root_pid and root_row.start_sec > 0) else None
    root_token = ""
    if root is None:
        # Darwin的TBSDINFO拒读未回收zombie；只保留原精确PID的身份/状态接口，ESRCH本身不证明退出。
        zombie = _darwin_zombie_root_info(root_pid) if root_error == errno.ESRCH else None
        if zombie is None:
            return {root_pid: ""}, False
        root_group, root_token = zombie
        if not _same_process(root_pid, root_token):
            return {root_pid: ""}, False
        root_birth = None
    else:
        root_group, root_birth = root.scope[1], birth(root)
        root_token = capture_process_birth_token(root_pid)
        if not root_token or not root_token.endswith(f"#kb={root.start_sec}:{root.start_usec:06d}"):
            return {root_pid: ""}, False

    def root_unchanged():
        if root is not None:
            current, error = native._darwin_info(root_pid)
            if current is not None and not error:
                return (current.prefix[3] == root_pid and birth(current) == root_birth
                        and current.scope[1] == root_group)
            if error != errno.ESRCH:
                return False
        current = _darwin_zombie_root_info(root_pid)
        try:
            return (current is not None and current[0] == root_group
                    and _birth_token_matches(root_pid, root_token, current[1]))
        except (OSError, subprocess.SubprocessError, ValueError):
            return False

    snapshot = _ProcessTree(root_pid)
    pending = [(root_pid, 0, root_birth)]
    queued = {root_pid}
    seen: set[int] = set()
    complete = True
    if root_group == root_pid and root_pid != os.getpgrp():
        members, observed = native._darwin_members(2, root_pid)
        complete = complete and observed
        for pid in members:
            if pid not in queued:
                if len(pending) >= max_count:
                    complete = False
                    break
                queued.add(pid)
                pending.append((pid, -root_pid, root_birth))
    if deadline is not None:
        # 有界实时快照先处理组长，预算耗尽时仍可认证已读取的原成员。
        pending.append(pending.pop(0))
    while pending:
        if deadline is not None and time.monotonic() >= deadline:
            complete = False
            break
        pid, parent, parent_birth = pending.pop()
        if pid in seen:
            continue
        seen.add(pid)
        if pid == root_pid:
            # 根只由已核实的出生与组授权。枚举前后用同一身份核对，允许 libproc 在中途转为 ESRCH。
            if not root_unchanged():
                return {}, False
            children, observed = native._darwin_members(6, pid)
            if not root_unchanged():
                return {}, False
            snapshot[pid] = root_token
            complete = complete and observed
            if root is None and children:
                complete = False
                continue
            member_birth = root_birth
        else:
            row = info(pid)
            if abs(parent) == root_pid:
                authority_matches = root_unchanged()
            else:
                authority = info(parent)
                authority_matches = authority is not None and birth(authority) == parent_birth
            if (row is None or not authority_matches
                    or parent > 0 and row.prefix[4] != parent
                    or parent < 0 and row.scope[1] != root_pid):
                complete = False
                continue
            token = capture_process_birth_token(pid)
            kernel_suffix = f"#kb={row.start_sec}:{row.start_usec:06d}"
            if not token or not token.endswith(kernel_suffix):
                complete = False
                continue
            # 旧指纹投影仍走原入口；若这期间PID已复用，不得把新出生配给旧关系。
            current = info(pid)
            if (current is None or birth(current) != birth(row)
                    or current.prefix[4] != row.prefix[4] or current.scope[1] != row.scope[1]):
                complete = False
                continue
            snapshot[pid] = token
            snapshot.parents[pid] = row.prefix[4]
            children, observed = native._darwin_members(6, pid)
            complete = complete and observed
            after = info(pid)
            if after is None or birth(after) != birth(row):
                complete = False
                continue
            member_birth = birth(row)
        for child in children:
            if child in queued:
                continue
            if len(queued) >= max_count:
                complete = False
                break
            queued.add(child)
            pending.append((child, pid, member_birth))
    if not root_unchanged():
        # 组长换代时撤销这拍全部关系资格，不将错误树交给原信号出口。
        return {}, False
    return snapshot, complete and bool(snapshot.get(root_pid))


# LLM: 前台等待仅在T/2T调用；使用新鲜树关系并复核根与每个成员出生身份，只增nice，不发送信号或修改隔离边界。
# 函数用途: 尽力降低原命令树的CPU优先级，退出、权限或观察失败不改变命令结果；返回成功降权的进程数。
def renice_process_tree(root_pid: int, birth_token: str | None, nice_level: int) -> int:
    if (root_pid <= 1 or root_pid == os.getpid() or not birth_token
            or type(nice_level) is not int or not 0 <= nice_level <= 19
            or not all(hasattr(os, name) for name in ("getpriority", "setpriority", "PRIO_PROCESS"))
            or not _same_process(root_pid, birth_token)):
        return 0
    try:
        snapshot, _complete = _fresh_process_tree_snapshot(root_pid)
        if (not snapshot.get(root_pid)
                or not _birth_token_matches(root_pid, birth_token, snapshot[root_pid])
                or not _same_process(root_pid, birth_token)):
            return 0
    except (OSError, subprocess.SubprocessError):
        return 0
    changed = 0
    for pid, token in snapshot.items():
        if pid <= 1 or pid == os.getpid() or not token:
            continue
        try:
            current_nice = os.getpriority(os.PRIO_PROCESS, pid)
            # nice读取不是身份授权；在写入前复核，不能把旧PID或未知成员套给新进程。
            if (nice_level > current_nice and _same_process(root_pid, birth_token)
                    and _same_process(pid, token)):
                os.setpriority(os.PRIO_PROCESS, pid, nice_level)
                changed += 1
        except OSError:
            continue
    return changed


# LLM: 仅此线程临时禁用关系TTL缓存，finally恢复；仍调用原snapshot以保替身/身份守卫，不改外部观察者的默认缓存。
# 函数用途: 终止及升级KILL前重新采集关系，避免旧关系配上复用PID的新出生身份。
def _fresh_process_tree_snapshot(root_pid: int) -> tuple[dict[int, str], bool]:
    previous = getattr(_FRESH_RELATION_MAPS, "required", False)
    _FRESH_RELATION_MAPS.required = True
    try:
        return _process_tree_snapshot(root_pid)
    finally:
        _FRESH_RELATION_MAPS.required = previous


# LLM: 可共享同次扫描的groups，但仍须核对组长出生身份、独立组与宿主组；不得用不完整映射证明清理完成。
# 函数用途: Linux用procfs、其它平台用关闭stdin的ps找原组成员，仍核对组长出生身份与宿主组边界。
def _exclusive_group_members(root_pid: int, *, groups: dict[int, int] | None = None) -> tuple[list[int], bool]:
    birth = capture_process_birth_token(root_pid)
    if not birth:
        return [], _process_instance_terminated(root_pid, "")
    if groups is None:
        groups, complete = _process_group_map()
    else:
        complete = bool(groups) and getattr(groups, "complete", True)
    root_group = groups.get(root_pid)
    if not _same_process(root_pid, birth):
        return [], False
    if root_group is None:
        return [], False
    if root_group != root_pid or root_group == os.getpgrp():
        return [], complete
    return [pid for pid, pgid in groups.items() if pgid == root_pid], complete


# LLM: Linux仍读proc；无proc原生POSIX共享250ms的ps观察，替换run时不缓存；完整性不得被命中升级。
# 函数用途: 从proc或有界ps缓存获取进程组表副本，供精确组长身份核对后使用。
def _process_group_map() -> tuple[dict[int, int], bool]:
    proc_root = Path('/proc')
    groups: dict[int, int] = {}
    complete = True
    if proc_root.is_dir():
        try:
            entries = tuple(proc_root.iterdir())
        except OSError:
            return {}, False
        for entry in entries:
            if not entry.name.isdigit():
                continue
            try:
                stat = (entry / 'stat').read_text(encoding='utf-8', errors='replace')
                groups[int(entry.name)] = int(stat.rsplit(')', 1)[1].split()[2])
            except (FileNotFoundError, ProcessLookupError):
                continue
            except (OSError, IndexError, TypeError, ValueError):
                complete = False
        return groups, complete and bool(groups)
    return _ps_relation_map("pgid")


# LLM: 仅默认run、无proc、非Windows启用新缓存，测试替换run时保留原ps可见调用。
# 函数用途: 统一限定原生POSIX优化范围，不改变Linux与Windows的探测入口。
def _native_posix_probe_enabled() -> bool:
    return subprocess.run is _DEFAULT_SUBPROCESS_RUN and not _IS_WINDOWS and not Path("/proc").is_dir()


# LLM: 锁覆盖检查和ps采集以合并并发miss；终止线程强制原采集，普通观察保留False缺口、完成起算TTL和副本。
# 函数用途: 在原生无proc平台为父/组表分别共享250ms只读观察，其它入口不使用新缓存。
def _ps_relation_map(relation: str) -> tuple[dict[int, int], bool]:
    if getattr(_FRESH_RELATION_MAPS, "required", False) or not _native_posix_probe_enabled():
        return _read_ps_relation_map(relation)
    with _PS_RELATION_CACHE_LOCK:
        now = time.monotonic()
        cached = _PS_RELATION_CACHE.get(relation)
        if cached is not None and 0 <= now - cached[0] < _PS_RELATION_CACHE_SECONDS:
            return dict(cached[1]), cached[2]
        result, complete = _read_ps_relation_map(relation)
        _PS_RELATION_CACHE[relation] = (time.monotonic(), dict(result), complete)
        return dict(result), complete


# LLM: 采集失败与坏行保留不完整，不把旧缓存补成成功；关闭stdin并仅为子进程固定C环境。
# 函数用途: 保留原ps父/组表命令和各自空表完整性合同，集中解析一次观察。
def _read_ps_relation_map(relation: str) -> tuple[dict[int, int], bool]:
    argv = ["ps", "-axo", f"pid=,{relation}="]
    if os.name == "nt":
        argv = ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                'Get-CimInstance Win32_Process | ForEach-Object { "$($_.ProcessId) $($_.ParentProcessId)" }']
    try:
        completed = spawn_run(
            argv, stdin=subprocess.DEVNULL,
            capture_output=True, text=True, timeout=1, check=False,
            env={**os.environ, "LC_ALL": "C"},
        )
    except (OSError, subprocess.TimeoutExpired):
        return {}, False
    result: dict[int, int] = {}
    complete = completed.returncode == 0
    for line in completed.stdout.splitlines():
        try:
            pid, related = map(int, line.split())
            result[pid] = related
        except (TypeError, ValueError):
            complete = False
    return result, complete and (bool(result) if relation == "ppid" else True)


# LLM: dict内容仍是PID到父/组号；complete只承载原枚举缺口，不是另一份进程权威或跨调用缓存。
# 类用途: 在保持双dict返回合同的同时携带父表与组表各自的完整性事实。
class _ProcRelationMap(dict[int, int]):
    complete: bool = True


# LLM: 只枚举Linux procfs一次，stat失败回退status只恢复父表；读不到组号不得冒充完整组表。
# 函数用途: 一次枚举收集父进程与组号，供进程树快照共享。
def _linux_proc_parent_and_group_maps(proc_root: Path | None = None) -> tuple[dict[int, int], dict[int, int]]:
    root = proc_root if proc_root is not None else Path("/proc")
    parents, groups = _ProcRelationMap(), _ProcRelationMap()
    try:
        entries = tuple(root.iterdir())
    except OSError:
        parents.complete = groups.complete = False
        return parents, groups
    for entry in entries:
        if not entry.name.isdigit():
            continue
        try:
            pid = int(entry.name)
        except ValueError:
            parents.complete = groups.complete = False
            continue
        try:
            stat = (entry / "stat").read_text(encoding="utf-8", errors="replace")
            fields = stat.rsplit(")", 1)[1].split()
            parent, group = int(fields[1]), int(fields[2])
        except (FileNotFoundError, ProcessLookupError):
            pass
        except (OSError, IndexError, TypeError, ValueError):
            groups.complete = False
        else:
            parents[pid], groups[pid] = parent, group
            continue
        parent, parent_complete = _linux_proc_status_parent(entry)
        parents.complete = parents.complete and parent_complete
        if parent is not None:
            parents[pid] = parent
        if parent is not None or not parent_complete:
            groups.complete = False
    return parents, groups


# LLM: 消失项不算拒读，status坏文本/权限错误保留父表缺口；不得从父表推断进程组。
# 函数用途: 为仅有status的旧测试或竞态中的进程读取PPid回退字段。
def _linux_proc_status_parent(entry: Path) -> tuple[int | None, bool]:
    try:
        status = (entry / "status").read_text(encoding="utf-8", errors="replace")
        line = next(line for line in status.splitlines() if line.startswith("PPid:"))
        return int(line.split(":", 1)[1].strip()), True
    except (FileNotFoundError, ProcessLookupError):
        return None, True
    except (OSError, StopIteration, TypeError, ValueError):
        return None, False


# LLM: Linux仍单遍proc扫描；无proc默认POSIX共享250ms观察，monkeypatch绕过缓存且不丢完整性缺口。
# 函数用途: 读取父子关系独立副本，保持关闭stdin的ps回退与原完整性合同。
def _process_parent_map() -> tuple[dict[int, int], bool]:
    proc_root = Path("/proc")
    if proc_root.is_dir():
        result, _groups = _linux_proc_parent_and_group_maps(proc_root)
        return result, bool(result) and getattr(result, "complete", True)
    return _ps_relation_map("ppid")


# 函数身份引用仅用于保留既有monkeypatch边界，不缓存任何进程或出生信息。
_DEFAULT_PROCESS_PARENT_MAP = _process_parent_map
_DEFAULT_PROCESS_GROUP_MAP = _process_group_map


def observed_process_identity_gone(pid: int, birth_token: str) -> bool:
    """停止迟证只认本平台确切的出生身份。未知格式不能因与当前文本不同而误报退出。"""
    if type(pid) is not int or pid <= 0 or not isinstance(birth_token, str):
        return False
    if sys.platform == "darwin":
        if birth_token.startswith("host:") and "#kb=" in birth_token:
            birth_token = "kernel:" + birth_token.rpartition("#kb=")[2]
        if not birth_token.startswith("kernel:"):
            return False
        seconds, _, micros = birth_token[7:].partition(":")
        if not seconds.isdecimal() or not micros.isdecimal() or len(micros) != 6:
            return False
    elif sys.platform == "linux":
        if not birth_token.startswith("proc:") or not birth_token[5:].isdecimal():
            return False
    elif not (_IS_WINDOWS and birth_token.startswith("host:") and birth_token[5:].isdecimal()):
        return False
    return _process_instance_terminated(pid, birth_token)


# LLM: 只认消失/僵尸/明确复用；旧本地化指纹须同PID原生locale复核，任何观察错误均不等于死亡，不调用waitpid。
# 函数用途: 只读核对原进程实例确已终止，避免升级后的日期语言差异或拒读伪造完成回执。
def _process_instance_terminated(pid: int, birth_token: str) -> bool:
    if _IS_WINDOWS:
        from ..common.heartbeat import windows_process_alive

        observed = windows_process_alive(pid)
        if observed is not True:
            return observed is False
    else:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        except PermissionError as exc:
            return exc.errno == errno.EPERM and _kernel_birth_replaced(pid, birth_token)
        except OSError:
            return False
    if _process_is_zombie(pid):
        return True
    if birth_token.startswith("kernel:"):
        current = capture_owned_process_birth(pid)
    else:
        current = capture_process_birth_token(pid) if birth_token else ""
    try:
        return bool(birth_token and current and not _birth_token_matches(pid, birth_token, current))
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return False


def _kernel_birth_replaced(pid: int, birth_token: str) -> bool:
    """无信号权限时仅接受同格式的精确内核出生标识确认换代。"""
    if sys.platform == "darwin":
        expected = (birth_token.removeprefix("kernel:") if birth_token.startswith("kernel:")
                    else birth_token.rpartition("#kb=")[2])
        seconds, _, micros = expected.partition(":")
        if not seconds.isdecimal() or len(micros) != 6 or not micros.isdecimal():
            return False
        observation = _darwin_kernel_process_record(pid)
        return observation is not None and observation[1] != expected
    if sys.platform == "linux" and birth_token.startswith("proc:"):
        expected = birth_token.removeprefix("proc:")
        if expected.isdecimal():
            current = _observed_kernel_birth(pid)
            return current is not None and current != expected
    return False


# LLM: Linux仍读proc；原生Darwin先核内核观察，False须确认非错误折叠；未知/异常/不支持回退ps，替身绕过。
# 函数用途: 不回收进程地观察终止状态，保留LC_ALL=C、关闭stdin和未知不等于死亡的安全门。
def _process_is_zombie(pid: int) -> bool:
    if _IS_WINDOWS:
        return False
    if Path("/proc").is_dir():
        try:
            stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
            return stat.rsplit(")", 1)[1].split()[0] in {"Z", "X"}
        except (OSError, IndexError):
            return False
    if sys.platform == "darwin" or _native_posix_probe_enabled():
        try:
            terminated = _native_kernel_terminated(int(pid))
            if isinstance(terminated, bool):
                return terminated
        except (ImportError, OSError, TypeError, ValueError, AttributeError):
            pass
    if sys.platform == "darwin":
        return _darwin_zombie_kernel_identity(pid) is not None
    try:
        result = spawn_run(
            ["ps", "-o", "stat=", "-p", str(pid)],
            stdin=subprocess.DEVNULL,
            capture_output=True, text=True, timeout=1, check=False,
            env={**os.environ, "LC_ALL": "C"},
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0 and result.stdout.strip().startswith(("Z", "X"))


# LLM: 此处只回答僵尸状态，不把kernel_terminated的ESRCH当作Z；消失由调用方kill(0)单独确认，未知仍走ps。
# 函数用途: 用一次Darwin内核状态读取判断僵尸，不回收进程，也不把身份缺失冒充终止。
def _native_kernel_terminated(pid: int) -> bool | None:
    from ..common import process_identity as native

    if native.sys.platform != "darwin":
        return None
    terminated = native.kernel_terminated(pid)
    if terminated is False or (
        terminated is True and getattr(native.kernel_terminated, "__name__", "") == "kernel_terminated"
    ):
        info, error = native._darwin_info(pid)
        if info is None or error:
            return True if _darwin_zombie_kernel_identity(pid) is not None else None
        return info.prefix[1] == 5
    return terminated if isinstance(terminated, bool) else None


# LLM: Linux/Windows保留原入口；默认无proc路径将完整内核birth贯穿缓存键和host后缀，替换run绕过。
# 函数用途: 读取出生指纹，同秒复用也返回不同身份；ps不可用时仅权威内核观察可补全身份。
def capture_process_birth_token(pid: int) -> str:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
        return f"proc:{stat.rsplit(')', 1)[1].split()[19]}"
    except (FileNotFoundError, ProcessLookupError):
        # Linux 的 ps 也只读同一个 /proc：已挂载 /proc 而本 PID 没有条目时，ps 同样查不到出生时刻；
        #   每条命令退出后的身份复核不再为已退出进程各起一次 ps（12-19 实测每条命令 2-4 次）。
        if _PROC_MOUNTED:
            return ""
    except (IndexError, OSError):
        pass
    if sys.platform == "darwin" or _native_posix_probe_enabled():
        # store_birth在Darwin只投影到秒；必须保留原pbi_start_tvsec:pbi_start_tvusec作为键。
        kernel_birth = _observed_kernel_birth(pid)
        if kernel_birth:
            return _cached_host_birth_token(pid, kernel_birth, observe_birth=_observed_kernel_birth)
        if sys.platform == "darwin":
            from ..common.process_identity import _darwin_info

            # 仅 ESRCH 可转用退出中实例的完整内核身份，其它查询结果仍走原有核验。
            _row, error = _darwin_info(pid)
            if error == errno.ESRCH:
                observed = _darwin_zombie_root_info(pid)
                return observed[1] if observed is not None else ""
        identity = _darwin_zombie_kernel_identity(pid)
        if identity is not None:
            return _cached_host_birth_token(pid, identity[1], observe_birth=_observed_zombie_birth)
    return _read_host_birth_token(pid)


def observe_owned_posix_root(process: subprocess.Popen) -> bool | None:
    """直接子进程仍钉住时返回是否退出；无法核验时返回 None。"""
    exited = _observe_unreaped_root(process)
    if exited or process.returncode is not None:
        after_external_change()
    return exited


def _observe_unreaped_root(process: subprocess.Popen) -> bool | None:
    if process.returncode is not None or signal.getsignal(signal.SIGCHLD) is signal.SIG_IGN:
        return None
    try:
        if hasattr(os, "waitid") and hasattr(os, "WNOWAIT"):
            event = os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
            return False if event is None else True if event.si_pid == process.pid else None
        if sys.platform == "darwin":
            from ..common import process_identity as native

            children, complete = native._darwin_members(6, os.getpid())
            if process.pid not in children or not complete:
                return None
            if _darwin_zombie_kernel_identity(process.pid) is not None:
                return True
            info, error = native._darwin_info(process.pid)
            if info is not None and not error:
                return False if info.prefix[4] == os.getpid() else None
    except OSError:
        return None
    return None


def _owned_group_has_live_members(group: int, deadline: float) -> bool | None:
    if sys.platform == "darwin":
        from ..common import process_identity as native

        members, complete = native._darwin_members(2, group)
        if not complete:
            return None
        for pid in members:
            if pid == group:
                continue
            if time.monotonic() >= deadline:
                return None
            info, error = native._darwin_info(pid)
            if info is not None and not error and info.scope[1] == group:
                return True
            if info is None and error != errno.ESRCH and _darwin_zombie_kernel_identity(pid) is None:
                return None
        return False if time.monotonic() < deadline else None
    try:
        with os.scandir("/proc") as entries:
            for count, entry in enumerate(entries, 1):
                if count > 8192 or time.monotonic() >= deadline:
                    return None
                if not entry.name.isdigit() or int(entry.name) == group:
                    continue
                try:
                    with open(os.path.join(entry.path, "stat"), "rb") as status:
                        raw = status.read(8192)
                except (FileNotFoundError, ProcessLookupError):
                    continue
                fields = raw.rpartition(b")")[2].split()
                if len(fields) < 3 or len(raw) >= 8192:
                    return None
                if int(fields[2]) == group and fields[0] != b"Z":
                    return True
    except (OSError, ValueError):
        return None
    return False if time.monotonic() < deadline else None


def observe_owned_process_tree(root_pid: int, root_birth: str, previous: dict, *, deadline: float,
                               max_descendants: int) -> tuple[dict | None, bool]:
    """用独立组长的已核身份记录后代，或核对原组和冻结成员是否均已退出。"""
    if root_pid <= 1 or not root_birth:
        return None, False
    try:
        if _process_instance_terminated(root_pid, root_birth):
            if previous.get("complete") is not True:
                return None, False
            groups = {root_pid}
            descendants = previous["descendants"]
            if not isinstance(descendants, list) or len(descendants) > max_descendants:
                return None, False
            for pid, birth, group in descendants:
                if (time.monotonic() >= deadline or type(pid) is not int or pid <= 1
                        or type(group) is not int or group <= 1 or not isinstance(birth, str) or not birth
                        or not _process_instance_terminated(pid, birth)):
                    return None, False
                groups.add(group)
            return None, all(_owned_group_has_live_members(group, deadline) is False for group in groups)
        if (time.monotonic() >= deadline or not _same_process(root_pid, root_birth)
                or os.getpgid(root_pid) != root_pid or root_pid == os.getpgrp()):
            return None, False
        # 记录可能另建进程组的前台命令，避免父 PID 被回收后只看到空宿主组。
        snapshot, complete = _fresh_process_tree_snapshot(root_pid)
        complete = complete and _birth_token_matches(root_pid, root_birth, snapshot.get(root_pid, ""))
        descendants = []
        for pid, birth in snapshot.items():
            if pid == root_pid:
                continue
            if (len(descendants) >= max_descendants or time.monotonic() >= deadline
                    or not birth or not _same_process(pid, birth)):
                complete = False
                break
            group = os.getpgid(pid)
            if group != root_pid and group not in snapshot:
                complete = False
            descendants.append([pid, birth, group])
        complete = complete and _same_process(root_pid, root_birth)
        return {"complete": complete, "descendants": descendants}, False
    except (KeyError, OSError, TypeError, ValueError, subprocess.TimeoutExpired):
        return None, False


def settle_owned_posix_orphan_group(process: subprocess.Popen, deadline: float) -> tuple[bool, bool]:
    """在组长尚未回收时处置同组孤儿，返回 (完整证明, 观察到活后代)。"""
    group = process.pid
    if observe_owned_posix_root(process) is not True:
        return False, False
    live = _owned_group_has_live_members(group, deadline)
    descendants = live is not False
    if descendants:
        if observe_owned_posix_root(process) is not True:
            return False, True
        try:
            if sys.platform == "darwin":
                zombie_identity = _darwin_zombie_kernel_identity(group)
                pinned_group = zombie_identity[0] if zombie_identity is not None else None
            else:
                pinned_group = os.getpgid(group)
            if pinned_group != group or group == os.getpgrp():
                return False, True
            if group in gateway_signal_exclusions()[1]:
                members, complete = _fresh_process_tree_snapshot(group)
                if not complete:
                    return False, True
                for pid in tuple(members):
                    if pid == group or os.getpgid(pid) != group:
                        del members[pid]
                _signal_process_snapshot(members, signal.SIGKILL)
                live = not _wait_process_snapshot_gone(members, None, max(0, deadline - time.monotonic()))
            else:
                os.killpg(group, signal.SIGKILL)
        except PermissionError:
            # 没有可发信号的成员与权限不足均由后续活成员观察区分。
            pass
        except OSError:
            return False, True
    while live is not False and time.monotonic() < deadline:
        live = _owned_group_has_live_members(group, deadline)
        if live is not False:
            time.sleep(min(.01, max(0, deadline - time.monotonic())))
    if live is not False or observe_owned_posix_root(process) is not True:
        return False, descendants
    try:
        process.wait(timeout=max(0, deadline - time.monotonic()))
    except subprocess.TimeoutExpired:
        return False, descendants
    return time.monotonic() <= deadline, descendants


def capture_owned_process_birth(pid: int) -> str:
    """直接受控进程优先记录内核出生时刻，不派生 ps 子进程。"""
    if sys.platform == "darwin":
        value = _observed_kernel_birth(pid) or _observed_zombie_birth(pid, allow_exiting=True)
        return f"kernel:{value}" if value else ""
    return capture_process_birth_token(pid)


# LLM: 与取缓存键时同一条libproc读取；未知/读失败返回None。发布前复核时None只表示观察不到（返回本次结果但不入缓存），
#   只有观察到不同出生身份才视为身份已变。
# 函数用途: 读取PID当前实例的完整内核微秒出生身份。
def _observed_kernel_birth(pid: int) -> str | None:
    try:
        from ..common.process_identity import process_birth

        birth = process_birth(int(pid))
    except (ImportError, OSError, TypeError, ValueError, AttributeError):
        return None
    return str(birth) if birth is not None and str(birth) else None


# LLM: zombie的出生身份只来自同一KERN_PROC_PID完整观察；拿不到即None，不借缓存。
# 函数用途: 重新读取僵尸PID当前的内核微秒出生身份。
def _observed_zombie_birth(pid: int, *, allow_exiting: bool = False) -> str | None:
    identity = _darwin_zombie_kernel_identity(pid, allow_exiting=allow_exiting)
    return identity[1] if identity is not None else None


def _native_host_birth_text(kernel_birth: str) -> str:
    """复用 Darwin 的旧 Store 文本投影，保留精确内核身份。"""
    try:
        from ..common.process_identity import store_birth

        text = store_birth(kernel_birth)
    except Exception:
        return ""
    return f"{text}#kb={kernel_birth}" if text else ""


# 投影和 ps 均在锁外执行，同键只由领头者采集。复核读到不同身份时拒绝发布；
# 无法复核时返回本次结果但不入缓存，兼容原实例在采集期间退出的情况。
def _cached_host_birth_token(
    pid: int, kernel_birth: str, *, observe_birth: Callable[[int], str | None] | None = None,
) -> str:
    key = (int(pid), kernel_birth)
    while True:
        with _LEGACY_BIRTH_CACHE_LOCK:
            cached = _PID_BIRTH_TOKEN_CACHE.get(key)
            if cached is not None:
                return cached
            flight = _PID_BIRTH_TOKEN_FLIGHTS.get(key)
            if flight is None:
                flight = _PID_BIRTH_TOKEN_FLIGHTS[key] = threading.Event()
                break
        flight.wait()
    try:
        value = _native_host_birth_text(kernel_birth) if sys.platform == "darwin" else ""
        if not value:
            value = _read_host_birth_token(pid, kernel_birth=kernel_birth)
        if not value:
            return ""
        observed = observe_birth(int(pid)) if observe_birth is not None else kernel_birth
        if observed is None:
            return value
        if observed != kernel_birth:
            return ""
        with _LEGACY_BIRTH_CACHE_LOCK:
            _PID_BIRTH_TOKEN_CACHE[key] = value
            if len(_PID_BIRTH_TOKEN_CACHE) > _PID_BIRTH_TOKEN_CACHE_MAX_COUNT:
                _PID_BIRTH_TOKEN_CACHE.popitem(last=False)
        return value
    finally:
        with _LEGACY_BIRTH_CACHE_LOCK:
            _PID_BIRTH_TOKEN_FLIGHTS.pop(key, None)
        flight.set()


# LLM: ps抛OSError或超时/空响应/失败退出时一律保守返回空串，不污染缓存，不制造第二种token格式。
# 函数用途: 保留原Windows及ps命令和子进程环境；已知内核身份附加微秒后缀，不改父环境。
def _read_host_birth_token(pid: int, *, kernel_birth: str | None = None) -> str:
    if sys.platform == "darwin":
        from ..common.heartbeat import _read_darwin_starttime, darwin_lstart

        observed = _read_darwin_starttime(pid)
        birth = observed.replace(".", ":") if observed else None
        if not birth or (kernel_birth and kernel_birth != birth):
            return ""
        # sysctl 与 libproc 读取同一内核出生时刻，须投影为旧 Store 在当前 LC_TIME 下的完整指纹。
        # 仅原投影本身不可用时，沿用历史 LC_ALL=C 的 ps 表示。
        if kernel_birth is None and (projected := _native_host_birth_text(birth)):
            return projected
        text = darwin_lstart(birth)
        return f"host:{text}#kb={birth}" if text else ""
    if _IS_WINDOWS:
        command = (
            f"(Get-Process -Id {int(pid)} -ErrorAction Stop)."
            "StartTime.ToUniversalTime().Ticks"
        )
        argv = ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command]
    else:
        argv = ["ps", "-o", "lstart=", "-p", str(int(pid))]
    try:
        completed = spawn_run(
            argv,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=1,
            check=False,
            env=None if _IS_WINDOWS else {**os.environ, "LC_ALL": "C"},
        )
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return ""
    value = completed.stdout.strip()
    if completed.returncode != 0 or not value:
        return ""
    return f"host:{value}" + (f"#kb={kernel_birth}" if kernel_birth else "")


# LLM: 纯比较不探测进程；双内核后缀必须整串相等，只有一方无后缀时兼容原基础token，空身份拒绝。
# 函数用途: 区分同秒内不同微秒的进程，同时让既有落盘身份可平滑升级。
def _birth_tokens_match(expected: str | None, current: str | None) -> bool:
    if not expected or not current or not expected.strip() or not current.strip():
        return False
    if "#kb=" in expected and "#kb=" in current:
        return expected.strip() == current.strip()
    return expected.split("#kb=", 1)[0].strip() == current.split("#kb=", 1)[0].strip()


# LLM: 双新格式不等不得落入旧locale；旧投影须重采完整身份，丢失微秒时抛观察错误，不能以False伪造死亡。
# 函数用途: 为实例/信号资格和旧投影调用方共用身份匹配；未知由原调用方保守处理，旧locale复核保持。
def _birth_token_matches(pid: int, expected_birth_token: str, current_token: str | None = None) -> bool:
    if expected_birth_token and expected_birth_token.startswith("kernel:"):
        if current_token is None:
            current_token = capture_owned_process_birth(pid)
        if current_token and "#kb=" in current_token:
            current_token = "kernel:" + current_token.rsplit("#kb=", 1)[1]
        return current_token == expected_birth_token
    current = current_token if current_token is not None else capture_process_birth_token(pid)
    if not expected_birth_token or not current:
        return False
    if "#kb=" in expected_birth_token and "#kb=" not in current and _native_posix_probe_enabled():
        # Store投影可能丢微秒或使用不同基础文本；不能让它掩盖同秒PID复用。
        observed = capture_process_birth_token(pid)
        if not observed or "#kb=" not in observed:
            if observed and _process_is_zombie(pid):
                return _birth_tokens_match(expected_birth_token, observed)
            raise OSError("native process birth observation unavailable")
        return _birth_tokens_match(expected_birth_token, observed)
    if _birth_tokens_match(expected_birth_token, current):
        return True
    if "#kb=" in expected_birth_token and "#kb=" in current:
        return False
    if not _IS_WINDOWS and expected_birth_token.startswith("host:") and current.startswith("host:"):
        try:
            fields = expected_birth_token[5:].split()
            if len(fields) != 5 or fields[0].lower() not in ("mon", "tue", "wed", "thu", "fri", "sat", "sun"):
                raise ValueError("not C locale weekday/date fields")
            months = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
            month = months.index(fields[1].lower()) + 1
            time.strptime(f"{month} {fields[2]} {fields[3]} {fields[4]}", "%m %d %H:%M:%S %Y")
        except ValueError:
            if sys.platform == "darwin":
                from ..common.heartbeat import darwin_lstart

                observed = capture_process_birth_token(pid)
                if not observed or "#kb=" not in observed or not _birth_tokens_match(current, observed):
                    raise OSError("native process birth observation unavailable") from None
                value = darwin_lstart(observed.rsplit("#kb=", 1)[1], localized=True)
                if not value:
                    raise OSError("native process birth observation unavailable") from None
                return value.split() == expected_birth_token[5:].split()
            return _legacy_locale_birth_matches(pid, expected_birth_token, current)
    return False


def _legacy_locale_birth_matches(pid: int, expected: str, current: str) -> bool:
    """其它 POSIX 平台同一指纹只发起一次在途 ps；异常和不匹配都不会存成成功凭据。"""
    key = (pid, expected, current)
    while True:
        with _LEGACY_BIRTH_CACHE_LOCK:
            if key in _LEGACY_BIRTH_EQUIVALENTS:
                return True
            flight = _PID_BIRTH_TOKEN_FLIGHTS.get(key)
            if flight is None:
                flight = _PID_BIRTH_TOKEN_FLIGHTS[key] = threading.Event()
                break
        flight.wait()
    try:
        observed = spawn_run(["ps", "-p", str(pid), "-o", "lstart="], stdin=subprocess.DEVNULL,
                             capture_output=True, text=True, timeout=2, check=False)
        if observed.returncode or not observed.stdout.strip():
            raise OSError("native process birth observation unavailable")
        if observed.stdout.split() != expected[5:].split():
            return False
        with _LEGACY_BIRTH_CACHE_LOCK:
            _LEGACY_BIRTH_EQUIVALENTS[key] = None
            if len(_LEGACY_BIRTH_EQUIVALENTS) > _LEGACY_BIRTH_CACHE_MAX_COUNT:
                _LEGACY_BIRTH_EQUIVALENTS.pop(next(iter(_LEGACY_BIRTH_EQUIVALENTS)))
        return True
    finally:
        with _LEGACY_BIRTH_CACHE_LOCK:
            _PID_BIRTH_TOKEN_FLIGHTS.pop(key, None)
        flight.set()


# LLM: 指纹仍决定发送信号资格；只允许精确或经原生locale复核匹配，未知不能借PID存活升级为同一实例。
# 函数用途: 判断是否仍为原进程；只有未记录出生身份的旧入口继续沿原PID存活检查。
def _same_process(pid: int, birth_token: str) -> bool:
    if pid <= 0:
        return False
    if birth_token:
        try:
            return _birth_token_matches(pid, birth_token)
        except (OSError, subprocess.TimeoutExpired, ValueError):
            return False
    return _pid_alive(pid)


# LLM: 专供 Linux pidfd 校验发信号使用：在 pidfd 已打开钉住实例后复核当前出生令牌，
#   明确匹配返回 True，明确不匹配返回 False，采集不到或观察错误返回 None（拒绝发信号）。
# 函数用途: 核验目标 PID 当前出生令牌是否仍与预期令牌属于同一进程实例。
def _verify_birth_token_for_signal(pid: int, expected_birth_token: str) -> bool | None:
    if pid <= 0 or not expected_birth_token:
        return None
    current = capture_process_birth_token(pid)
    if not current:
        return None
    try:
        return _birth_token_matches(pid, expected_birth_token, current)
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return None


# LLM: 仅同出生活进程可授组信号范围，跳过僵尸避免虚报sent及空等宽限；调用者自身及原组边界不变。
#   Linux 支持 pidfd 时对带出生令牌的成员优先走 pidfd_open -> 出生核验 -> pidfd_send_signal -> close，
#   身份不匹配或不可核验绝不发信号也不回退 os.kill；macOS/Windows 与旧核保持既有已核验路径。
# 函数用途: 向仍存活的快照后代发送组和单PID信号，不给已退出的僵尸进程发信号。
def _signal_process_snapshot(snapshot: dict[int, str], signum: int) -> bool | str:
    """根被排除时返回原因，其余返回是否发出信号。每轮都先排除新登记的网关及其后代。"""
    own_pid = os.getpid()
    try:
        own_pgid = os.getpgrp()
    except OSError:
        own_pgid = -1
    live = [(pid, token) for pid, token in snapshot.items()
            if pid != own_pid and _same_process(pid, token) and not _process_is_zombie(pid)]
    if not live:
        return False
    # 命令超时时启动者可能还在，已 setsid 的网关仍是后代。同组的其他成员也不能授权整组信号。
    gateways, gateway_groups = gateway_signal_exclusions()
    protected = list(gateways.keys() & snapshot.keys())
    if protected:
        children: dict[int, list[int]] = {}
        if isinstance(snapshot, _ProcessTree):
            if snapshot.root in gateways:
                return "protected_gateway" if gateways[snapshot.root] else "identity_unavailable"
            for child, parent in snapshot.parents.items():
                children.setdefault(parent, []).append(child)
        while protected:
            member = protected.pop()
            if snapshot.pop(member, None) is not None:
                protected.extend(children.get(member, ()))
    groups: set[int] = set()
    for pid, _token in live:
        try:
            pgid = os.getpgid(pid)
        except (ProcessLookupError, PermissionError, OSError):
            continue
        if pid not in snapshot:
            gateway_groups.add(pgid)
        elif pgid > 0 and pgid != own_pgid:
            groups.add(pgid)
    sent = False
    for pgid in groups - gateway_groups:
        try:
            os.killpg(pgid, signum)
            sent = True
        except (ProcessLookupError, PermissionError, OSError):
            continue
    use_pidfd = pidfd_supported()
    for pid, token in reversed(live):
        if pid not in snapshot:
            continue
        if use_pidfd and token:
            outcome = pidfd_signal_verified(
                pid,
                signum,
                expected_birth_token=token,
                birth_token_verifier=_verify_birth_token_for_signal,
            )
            if outcome == "signalled":
                sent = True
                continue
            if outcome != "unsupported":
                continue
        if not _same_process(pid, token):
            continue
        try:
            os.kill(pid, signum)
            sent = True
        except (ProcessLookupError, PermissionError, OSError):
            continue
    return sent


# LLM: 合并先按共同匹配入口排除单纯locale变化；明确变代或观察未知都重新核对，不能保留不适用的旧退出证明。
# 函数用途: 合并补充后代快照，兼容旧语言指纹而不把未知实例误记成已经终止。
def _merge_tree_snapshot(snapshot: dict[int, str], current: dict[int, str], terminated: set[int]) -> None:
    if isinstance(snapshot, _ProcessTree) and isinstance(current, _ProcessTree):
        snapshot.parents.update(current.parents)
    for member, token in current.items():
        try:
            same = _birth_token_matches(member, snapshot.get(member, ""), token)
        except (OSError, subprocess.TimeoutExpired, ValueError):
            same = False
        if not same:
            terminated.discard(member)
        snapshot[member] = token


# LLM: terminated 集合跨多次等待累积“已证明消失”的 PID，避免宽限后 PID 复用把死进程记回未解决；
#   调用方在快照里同 PID 换出生标识时负责把它移出集合。
# 函数用途: 在宽限期内轮询快照成员是否都已消失，并把证明过的 PID 记进 terminated。
def _wait_process_snapshot_gone(
    snapshot: dict[int, str],
    proc: subprocess.Popen | None,
    grace_seconds: float,
    terminated: set[int] | None = None,
) -> bool:
    proven = set() if terminated is None else terminated
    deadline = time.monotonic() + grace_seconds
    while True:
        if proc is not None:
            proc.poll()
        for member, token in snapshot.items():
            if member not in proven and _process_instance_terminated(member, token):
                proven.add(member)
        if len(proven) >= len(snapshot):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(min(0.05, max(0, deadline - time.monotonic())))


# 当前进程的共享缓存；跨主/子代理的权威事实由 ProcessSessionStore 提供。
process_registry = ProcessRegistry()


__all__ = [
    "BackgroundProcess",
    "ProcessRegistry",
    "ProcessTerminationReceipt",
    "capture_process_birth_token",
    "completion_wake_facts",
    "finish_foreground_process",
    "process_registry",
    "reap_test_registered_process",
    "set_test_process_spawn_hook",
    "terminate_process_tree",
]
