# LLM: 原load与轻摘要共用canonical reader及指纹；正负缓存每次核locator指纹和目标存在性。
# 模块用途: 维护原子子代理任务读写与派生视图，隔离坏摘要并在保持实时逐文件核验时减少历史巡检解析和复制。
"""Persistence service for SubAgentManager task records.

Saves are split into two phases. The canonical task-local state is written first
and remains the source of truth; owner indexes, tree projections, status reports
and LocalStore mirrors are derived projections. Projection failures are recorded
as warnings instead of corrupting or blocking the canonical save.
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import math
import os
import sqlite3
import stat
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterable
from contextlib import ExitStack, contextmanager
from contextvars import Context
from dataclasses import asdict, dataclass, field, fields, replace
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import Any
from weakref import WeakValueDictionary

from ....common.cache_freshness import CACHE_TRUST_AGE_SECONDS, cache_stat_signature
from ....common.cancellation import ToolCancelled, bind_cancellation_token
from ....common.json_io import (
    _sync_parent_directory,
    locked_json_path,
    read_json_object_report,
    write_private_json_file_atomic,
    write_private_json_file_atomic_unlocked,
    write_private_text_file_atomic,
    write_private_text_file_atomic_unlocked,
)
from ....common.nofollow_fs import _supports_dir_fd, ensure_private_dir, read_bytes_beneath
from ....common.opaque_id import validate_opaque_id
from ....common.value_parsing import sequence_strings
from ....concurrency.daemon_executor import DurableDaemonThreadPoolExecutor
from ....concurrency.exceptions import ConcurrencyConflictError
from ....concurrency.interrupt import wait_interruptibly
from ....concurrency.wake_event import WakeableEvent
from ....io.sqlite_pool import nonblocking_sqlite_checkout
from ....memory_store.retention_scan_budget import RETENTION_SCAN_SLICE_ENTRIES
from ....owner_activity_index import note_orphan_change
from ....runtime_db.operations import directory_id_for_opaque
from ....runtime_db.run_creation import RunCreationIdentity
from ....runtime_errors import runtime_error_report
from ...coordination import (
    creation_guard_held,
    defer_until_creation_guards_exit,
    holds_any_creation_guard,
)
from ...model_capabilities import capability_request_requires_parent_resolution
from ...models import (
    CAPABILITY_GRANTED_BLOCKER_FAILURE_TYPES,
    PROVIDER_SUPPLY_FAILURE_TYPES,
    RETRYABLE_RUNNER_FAILURE_TYPES,
    SUBAGENT_FAILED_RESULT_STATUSES,
    SUBAGENT_RECOVERY_CLOSED_STATUSES,
    SUBAGENT_RETRYABLE_FAILURE_STATUSES,
    CapabilityGap,
    CapabilityGrant,
    CapabilityRequest,
    ChannelProbeCheck,
    FailureHandoff,
    FailureType,
    InheritanceManifest,
    RuntimeIdentity,
    SecuritySignal,
    StatusReport,
    SubAgentTask,
    TakeoverRecord,
    TaskStatus,
    VerificationEvidence,
    failure_type_from_task_status,
    task_has_failure_status,
    task_has_status,
    task_status_in,
)
from ...result_registered_artifacts import registry_records as _registry_records
from ...task_control import TASK_CONTROL_ATTR, task_control_generation
from ...utils import _apply_missing_paths
from ..agent_run_state import (
    build_agent_run_state,
    build_agent_state_locator,
    build_owner_agent_projection,
    canonical_state_path_from_payload,
    is_agent_state_locator,
    read_agent_state_payload,
    write_agent_run_state,
)
from ..checkpoint_artifacts import build_checkpoint_artifact_payloads
from ..output_alignment import (
    record_locked_files_change,
    sanitize_self_locked_delivery_targets,
)
from ..recovery.strategy import RECOVERY_COUNTER_NAMES, recovery_counters
from ..takeover.readiness import write_takeover_readiness_files
from ..task_workspace_adapter import (
    prepare_workspace_fields,
    staged_work_order_paths,
    sync_task_workspace_fields,
)
from .model_normalizers import (
    _field_names,
    _normalize_context_manifest,
    _normalize_context_packs,
    _normalize_evidence_packet,
    _normalize_finding,
    _normalize_nested_model,
    _normalize_quality_contract,
    _normalize_status_report,
)
from .projections import (
    ProjectionFenceUnavailable,
    failed_projection_steps,
    note_projection_pending,
    pending_projection_names,
    projection_locks_held,
    projection_pending_noted,
    publish_derived_projections,
    replay_pending_projections,
    try_publish_pending_projection,
)
from .run_index import (
    WORKSPACE_STORE_FILES,
    SubagentRunIndex,
    SubagentRunIndexUnavailable,
    current_run_matches,
    directory_state,
    holds_no_runs,
)

# 仅保活正在维护的工作区。不同服务包装同一工作区时仍只运行一位维护者。
_RUN_INDEX_MAINTENANCE_LOCK = threading.Lock()
_RUN_INDEX_MAINTENANCE_ACTIVE = {}
# 正在重放派生投影登记的工作区；与索引维护共用同一把登记锁，同一工作区同时只跑一个重放作业。
_PROJECTION_REPLAY_ACTIVE = {}
# 冷路径只持有 workspace，让已存在的写服务接手重放。内外两层弱引用随最后一个服务退出释放。
_PROJECTION_REPLAY_SERVICES = WeakValueDictionary()
# 重启后首次核实无子代理的工作区 -> (工作区目录指纹, 运行索引文件身份, membership代次)；建子代理时即时清除。
_EMPTY_SUBAGENT_WORKSPACES: OrderedDict[str, tuple[str, str, str]] = OrderedDict()


def _empty_ws_dir_tag(path: Path) -> str:
    try:
        info = os.lstat(path)
    except OSError:
        return "missing"
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        return "non_dir"
    return f"{info.st_dev}:{info.st_ino}:{info.st_mtime_ns}:{info.st_ctime_ns}:{info.st_mode}"


def _empty_idx_file_tag(path: Path) -> str:
    try:
        info = os.lstat(path)
    except OSError:
        return "missing"
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        return "irregular"
    return f"{info.st_dev}:{info.st_ino}:{info.st_mode}"


def _manager_owner_home_text(manager: Any) -> str:
    try:
        value = manager.owner_home_dir
    except AttributeError:
        return "absent"
    text = str(value or "").strip()
    return text if text else "absent"


def _manager_runtime_repo(manager: Any) -> Any:
    try:
        repo = manager.runtime_db
    except AttributeError:
        return "absent"
    return "absent" if repo is None else repo


# LLM: 额度库管这个人的全部项目，别的项目里有旧子代理也要照旧在构造时建库盘点；项目多到一页看不完就当用过。
# 函数用途: 这个人的索引和额度库都没建过、哪个项目里都没有子代理：两个库等第一次用到时再建。
def _never_used_subagents(workspace: Path, capacity_directory: Path | None) -> bool:
    if (capacity_directory is None or os.path.lexists(capacity_directory)
            or _empty_idx_file_tag(workspace / SubagentRunIndex.filename) != "missing"
            or not holds_no_runs(workspace)):
        return False
    try:
        with os.scandir(capacity_directory.parent.parent / "workspaces") as entries:
            for seen, entry in enumerate(entries):
                if seen >= RETENTION_SCAN_SLICE_ENTRIES or entry.is_symlink():
                    return False
                if entry.is_dir(follow_symlinks=False) and not holds_no_runs(Path(entry.path) / "subagents"):
                    return False
    except FileNotFoundError:  # absent: 这个人只有主工作区，还没有别的项目。
        return True
    return True


def invalidate_empty_subagent_workspace(workspace: str | Path) -> None:
    ws_path = Path(workspace).absolute()
    with _RUN_INDEX_MAINTENANCE_LOCK:
        _EMPTY_SUBAGENT_WORKSPACES.pop(str(ws_path), None)


def note_subagent_created(workspace: str | Path) -> None:
    ws_path = Path(workspace).absolute()
    ws_key = str(ws_path)
    with _RUN_INDEX_MAINTENANCE_LOCK:
        _EMPTY_SUBAGENT_WORKSPACES.pop(ws_key, None)
        services = _PROJECTION_REPLAY_SERVICES.get(ws_path)
        live_services = tuple(services.values()) if services is not None else ()
    for svc in live_services:
        svc._has_subagents_observed = True


# 运行索引后台维护的常驻工位上限：不同工作区可并行维护，同一工作区仍单飞；池满时排队，不另建线程。
_RUN_INDEX_MAINTENANCE_WORKERS_COUNT = 16
# S4-1f：维护改由常驻池执行，工位空闲超时才退役；原先每次维护新建一个线程（60 会话负载下约 52 次/min）。
_RUN_INDEX_MAINTENANCE_POOL = DurableDaemonThreadPoolExecutor(
    max_workers=_RUN_INDEX_MAINTENANCE_WORKERS_COUNT, thread_name_prefix="subagent-run-index")


# LLM: 派生投影重放的可重试存储/依赖失败沿用子代理既有的暂时写入故障退避（runtime_closeout，不另设常量）：连续失败
#   不超过起点次数时下一入口立即重试（原先“再试一次”的节奏不变），之后等待 基数 × 连续失败次数，且不超过上限，
#   故障解除后最迟一个上限间隔内由维护入口重放。延迟导入避免与 runtime_closeout 的包初始化形成环。
# 函数用途: 返回连续 attempts 个重放作业出现可重试失败后，下一次重放前须等待的秒数。
def _projection_replay_retry_delay(attempts: int) -> float:
    from ..runtime_closeout import (
        CLOSEOUT_RETRY_BACKOFF_AFTER_ATTEMPTS_COUNT,
        CLOSEOUT_RETRY_BACKOFF_BASE_SECONDS,
        CLOSEOUT_RETRY_BACKOFF_MAX_SECONDS,
    )

    if attempts <= CLOSEOUT_RETRY_BACKOFF_AFTER_ATTEMPTS_COUNT:
        return 0.0
    return float(min(CLOSEOUT_RETRY_BACKOFF_MAX_SECONDS, CLOSEOUT_RETRY_BACKOFF_BASE_SECONDS * attempts))


# LLM: 句柄只表示一次维护作业是否已从作业函数返回（完成信号是作业收尾的最后一步）；池线程常驻复用，句柄不代表线程退出。
#   join/is_alive 与原 Thread 用法一致，供宿主和测试有界等待。
# 类用途: 一次工作区运行索引维护的完成句柄。
class _RunIndexMaintenanceRun:
    __slots__ = ("_done",)

    def __init__(self) -> None:
        self._done = WakeableEvent()

    # 函数用途: 等待本次维护结束；超时直接返回（同 Thread.join，不抛超时）。
    def join(self, timeout: float | None = None) -> None:
        # 813：2,000 条旧记录的首派停止后仍等了 992 ms；只唤醒本次等待，不置共享完成信号。
        try:
            wait_interruptibly(timeout, wake_on_cancel=True, completed=self._done)
        except InterruptedError as error:
            raise ToolCancelled(str(error)) from error

    # 函数用途: 本次维护是否仍未结束。
    def is_alive(self) -> bool:
        return not self._done.is_set()


_HIGH_RISK_FAILURE_TYPES = frozenset({"tool_output_context_overflow", "context_overflow", "blackbox_output_overflow"})


# LLM: 缓存时效比较统一经过此局部时钟入口；不得替代持久化生命周期时间，测试只应打桩这里而非全局 time 模块。
# 函数用途: 返回解析缓存新鲜度判断所用的当前秒数，隔离测试时钟对其它时间调用的影响。
def _now() -> float:
    return time.time()


@dataclass(frozen=True)
class SubAgentListRunsReport:
    """Result of scanning persisted subagent runs.

    The run list stays best-effort, but load failures are kept as structured
    facts so tree/board callers do not confuse broken bookkeeping with "no
    subagent work exists".
    """

    runs: list[SubAgentTask] = field(default_factory=list)
    load_errors: list[dict[str, Any]] = field(default_factory=list)
    pending_ids: list[str] = field(default_factory=list)
    coverage: str = "unknown"
    generation: str = "unknown"
    complete: bool = False


# LLM: 摘要仅包含持久任务原有标量，frozen不借用任何可变字段，身份不能由路径或文案推断。
# 类用途: 给后台谱系与状态查询返回无需深拷贝的运行摘要。
@dataclass(frozen=True)
class SubAgentRunSummary:
    id: str
    root_id: str
    status: str
    updated_at: float
    created_at: float


# LLM: 独立列表与错误容器只属于本次查询；每个摘要不可变，坏记录仍有结构化报告。
# 类用途: 将轻摘要和读取失败一起返回，避免把坏账当无任务。
@dataclass(frozen=True)
class SubAgentRunSummariesReport:
    runs: list[SubAgentRunSummary] = field(default_factory=list)
    load_errors: list[dict[str, Any]] = field(default_factory=list)


# LLM: 仅摘要投影调用此纯校验；严格内置类型排除容器、bool及可变子类，不转换坏值，不修改缓存或完整读取器。
# 函数用途: 验证身份、非空状态和有限数值时间后构造轻摘要，让坏字段沿扫描器原逐条 load_errors 返回。
def _validated_run_summary(task: SubAgentTask) -> SubAgentRunSummary:
    run_id, root_id, status = task.id, task.root_id, task.status
    updated_at, created_at = task.updated_at, task.created_at
    for name, value in (("id", run_id), ("root_id", root_id), ("status", status)):
        if type(value) is not str:
            raise ValueError(f"子代理摘要字段 {name} 必须是字符串")
    validate_opaque_id(run_id, kind="summary.id")
    # 旧任务允许没有显式根关系；非空根仍沿原拒绝式身份规则，不从路径补造。
    if root_id:
        validate_opaque_id(root_id, kind="summary.root_id")
    if not status.strip():
        raise ValueError("子代理摘要字段 status 必须是非空字符串")
    for name, value in (("updated_at", updated_at), ("created_at", created_at)):
        if type(value) not in (int, float):
            raise ValueError(f"子代理摘要字段 {name} 必须是有限数值")
        if type(value) is float and not math.isfinite(value):
            raise ValueError(f"子代理摘要字段 {name} 必须是有限数值")
    return SubAgentRunSummary(run_id, root_id, status, updated_at, created_at)


# LLM: Canonical root verification accepts either the explicit root relation or the root run
# itself. It never derives lineage from names, descriptions, paths, or status prose.
# 函数用途: 复核索引选出的 run 确实属于指定根任务，防止陈旧查询行串树。
def _canonical_runs_for_root(
    runs: Iterable[SubAgentTask],
    root_task_id: str,
) -> list[SubAgentTask]:
    return [
        task
        for task in runs
        if str(getattr(task, "id", "") or "").strip() == root_task_id
        or str(getattr(task, "root_id", "") or "").strip() == root_task_id
    ]


def _run_index_error_report(exc: Exception, *, context: str) -> dict[str, Any]:
    report = runtime_error_report(exc, context=context)
    if isinstance(exc, SubagentRunIndexUnavailable):
        report.update(error_code=exc.error_code, effect_outcome="not_started",
                      next_action="retry_after_run_index_maintenance")
    return report


# LLM: 唯一 run_index 只挑候选，canonical 核根；索引不可用不回退历史扫描。
# 函数用途: 实现按根任务的“索引选 ID、文件复核”读取，并返回结构化错误。
def _list_runs_for_root_report(
    service: SubAgentPersistenceService,
    root_task_id: str,
) -> SubAgentListRunsReport:
    try:
        root_id = validate_opaque_id(root_task_id, kind="root_task_id")
    except Exception as exc:
        report = runtime_error_report(exc, context="subagents.load_root")
        report["root_task_id"] = str(root_task_id or "")
        return SubAgentListRunsReport(load_errors=[report])
    if service.workspace_has_no_subagents(verify_disk=True):
        return SubAgentListRunsReport(coverage="complete", complete=True)

    # 2.1：热读只读已提交索引，绝不新取创建锁、不在请求线程里轮询等待；本作用域的未结行按 pending 报告。
    try:
        identity = service._run_index_identity()
        service.prepare_run_index_for_read()
        selected_ids, pending_ids = service.run_index.request_ids_with_pending((root_id,), "", None)
        service._require_run_index_identity(identity)
    except Exception as exc:
        report = _run_index_error_report(exc, context="subagents.load_root_index")
        report["root_task_id"] = root_id
        return SubAgentListRunsReport(load_errors=[report])

    selected = service.list_runs_by_ids_report(selected_ids)
    canonical = _canonical_runs_for_root(selected.runs, root_id)
    canonical_ids = {
        str(getattr(task, "id", "") or "").strip() for task in canonical
    }
    mismatched_ids = {
        str(getattr(task, "id", "") or "").strip()
        for task in selected.runs
        if str(getattr(task, "id", "") or "").strip() not in canonical_ids
    }
    load_errors = list(selected.load_errors)
    if mismatched_ids:
        report = runtime_error_report(
            ValueError("子代理根索引与 canonical task 不一致"),
            context="subagents.load_root_index",
        )
        report["root_task_id"] = root_id
        report["run_ids"] = sorted(mismatched_ids)
        load_errors.append(report)
    if pending_ids:
        report = _run_index_error_report(
            SubagentRunIndexUnavailable("subagent run index has pending canonical commits"),
            context="subagents.load_root_index",
        )
        report["root_task_id"] = root_id
        report["run_ids"] = list(pending_ids)
        report["pending"] = True
        load_errors.append(report)
    return SubAgentListRunsReport(runs=canonical, load_errors=load_errors, pending_ids=list(pending_ids),
                                  coverage="partial" if load_errors else "complete", complete=not load_errors)


# LLM: canonical文件仍是权威；完整列表保深副本，轻摘要先严格校验标量，私有引用仅供只读筛选，原指纹/负缓存/粗mtime门保持。
# 类用途: 管理子代理持久化与实时列表筛选，隔离坏摘要且不跨轮冻结任务集合。
class SubAgentPersistenceService:
    """Read and write SubAgentTask records for SubAgentManager."""

    # LLM: 粗 mtime 保护窗口与指纹判定的唯一实现在 common/cache_freshness；本类不再自带第二套阈值。
    # 类用途: 管理子代理任务的持久化与列表读取；缓存规则改变时同步检查 list_runs 和 create_subagents 的状态复用测试。
    _RUN_CACHE_COARSE_MTIME_GUARD_SECONDS = CACHE_TRUST_AGE_SECONDS
    # 保留有界容量，同时覆盖常见历史扫描规模，避免超过512条就发生FIFO循环抖动。
    _MAX_RUN_CACHE_ENTRIES = 4096
    _MAX_RUN_CACHE_ITEM_BYTES = 256 * 1024
    _MAX_NEGATIVE_RUN_CACHE_ENTRIES = 4096

    # LLM: 解析、目标stat和复制在锁外；锁只保护有界缓存，canonical与locator共同决定失效。
    # projection may share it, but callers always receive deep copies and canonical files remain
    # authoritative across processes.
    # 缺失canonical仅缓存稳定locator的指纹与既有reader解析路径，不保存正文或新的状态权威。
    # 函数用途: 初始化缓存与索引维护接线；只在后台建立旧目录库存，不在构造或热 miss 同步全扫。
    def __init__(self, manager: Any, *, read_only: bool | None = None, capacity_directory=None,
                 start_maintenance: bool = True):
        self.manager = manager
        # 冷投影原本只提供 workspace，不能由构造读口顺带获得安装/后台维护写权。
        self.read_only = not callable(getattr(manager, "creation_guard", None)) if read_only is None else read_only
        from .owner_capacity import owner_capacity_dir

        capacity_directory = capacity_directory or owner_capacity_dir(manager)
        self._stores_opening = False
        self._stores_unopened = (not self.read_only and start_maintenance
                                 and _never_used_subagents(Path(manager.workspace), capacity_directory))
        self.run_index = SubagentRunIndex(manager.workspace, read_only=self.read_only,
                                          capacity_directory=capacity_directory, create=not self._stores_unopened)
        if self._stores_unopened:
            self.run_index.before_write = self.open_subagent_stores
        # task.json 文件指纹未变时复用解析对象，避免每轮 dispatch 全量重读+重解析。
        # 近期 mtime 仍强制重读，以防多代替换后 inode 重用且时间戳同片；旧文件继续享有缓存收益。
        # 其余情况同时核对 inode、大小和 ctime，避免只看 mtime 漏掉原子替换。
        # 命中后仍只 stat；返回 deepcopy 副本，调用方修改不会污染缓存对象。
        self._run_cache: dict[str, tuple[tuple[int, int, int, int, int], SubAgentTask]] = {}
        self._run_cache_canonical: dict[str, tuple[Path, tuple]] = {}
        self._missing_canonical_cache: dict[str, tuple[tuple[int, int, int, int, int], Path]] = {}
        self._run_cache_lock = threading.RLock()
        self._creation_projections = threading.local()
        # 本服务最近一次提交的 (state_revision, runner_active_attempt_id, runner_attempts)，只用于在 guard 外
        #   预判执行轮起止边沿以预取产物指纹；锁内仍按 previous 重判，条目数与解析缓存同一上限。
        self._commit_attempt_memo: dict[str, tuple[int, str, int]] = {}
        # 待发表登记检查纪元：本服务提交写入阶段或 guard 外发表失败、pending 提交恢复出仍待发表的版本、或闩住后复核出
        #   锁忙登记仍在而该 run 已无存活锁持有者时加一（重新武装）；一次干净的列举/重放、或没有可重试失败且永久失败只
        #   重复上一作业永久失败集合（没有失败也算）的重放，记下开始时的纪元（闩住）。
        self._projection_replay_epoch = 0
        self._projection_replay_clean_epoch = -1
        # 上一作业的永久失败 run（canonical 无法加载等坏记录），用于判断“重复的坏登记”而闩住。
        self._projection_replay_failed: frozenset[str] = frozenset()
        # 连续出现可重试存储/依赖失败的重放作业数，以及下一次重放到期的单调时刻（0 表示无退避）；与闩住判定同在
        #   _RUN_INDEX_MAINTENANCE_LOCK 下写入，未闩住的入口在到期前直接返回，不列举、不起作业。
        self._projection_replay_retry_attempts = 0
        self._projection_replay_retry_due = 0.0
        # 最近一次重放作业因 canonical guard 或发表锁被占用而跳过的登记 (run_id, 版本)，与闩住判定同在
        #   _RUN_INDEX_MAINTENANCE_LOCK 下写入；闩住后入口只在它非空时点查复核，为空时热路径不做任何系统调用。
        self._projection_replay_busy: frozenset[tuple[str, int]] = frozenset()
        self._projection_replay_followup = False
        self._projection_replay = None
        self._has_subagents_observed = False
        self._stale_eligibility_cursor = None
        self._run_index_maintenance_thread: _RunIndexMaintenanceRun | None = None
        self._run_index_maintenance_report: dict[str, object] = {}
        if not self.read_only and start_maintenance:
            if not self._stores_unopened:
                self._prepare_subagent_stores()
            with _RUN_INDEX_MAINTENANCE_LOCK:
                key = self.workspace.absolute()
                services = _PROJECTION_REPLAY_SERVICES.get(key)
                if services is None:
                    services = _PROJECTION_REPLAY_SERVICES[key] = WeakValueDictionary()
                services[id(self)] = self
                self._workspace_replay_services = services
            if not self._stores_unopened:
                self._start_run_index_maintenance()

    @property
    def workspace(self) -> Path:
        return self.manager.workspace

    def _prepare_subagent_stores(self) -> None:
        from .owner_capacity import initialize_owner_capacity

        initialize_owner_capacity(self)

    # LLM: 从没用过子代理的人构造时不建库；准备创建和第一次写索引都先走到这里，建法和以前构造时一样。只读的按空索引回答，不建。
    #   额度库登记好之前别的线程不能先写索引，所以整段在本服务原有的可重入锁里做；登记自己也要写索引，同线程直接放行。
    # 函数用途: 第一次用到子代理时建运行索引和额度库；建过的直接返回。
    def open_subagent_stores(self) -> None:
        if not self._stores_unopened:
            return
        with self._run_cache_lock:
            if not self._stores_unopened or self._stores_opening:
                return
            self._stores_opening = True
            try:
                self.run_index.open()
                self._prepare_subagent_stores()
                self.run_index.before_write = None
                self._stores_unopened = False
            finally:
                self._stores_opening = False
        self._start_run_index_maintenance()

    def _empty_workspace_generation(self) -> str:
        ws_key = str(self.workspace.absolute())
        with _RUN_INDEX_MAINTENANCE_LOCK:
            cached = _EMPTY_SUBAGENT_WORKSPACES.get(ws_key)
        return cached[2] if cached is not None else "1"

    def _inspect_run_index_empty(self) -> str:
        try:
            with self.run_index.committed() as db:
                db.execute("BEGIN")
                if db.execute("SELECT value FROM meta WHERE key='complete'").fetchone() != (1,):
                    return "incomplete"
                if not self.run_index._is_stop_index_ready(db):
                    return "incomplete"
                if (
                    db.execute("SELECT 1 FROM runs LIMIT 1").fetchone() is not None
                    or db.execute("SELECT 1 FROM inventory LIMIT 1").fetchone() is not None
                    or db.execute("SELECT 1 FROM pending_commits LIMIT 1").fetchone() is not None
                ):
                    return "non_empty"
                return f"empty:{self.run_index._membership_revision(db)}"
        except (OSError, sqlite3.Error, SubagentRunIndexUnavailable):
            return "unavailable"

    def _inspect_runtime_children_empty(self) -> str:
        repo = _manager_runtime_repo(self.manager)
        if repo == "absent":
            return "empty"
        try:
            ids, _ = repo.unfinished_child_page(after="", limit=1)
        except (OSError, sqlite3.Error):
            return "unavailable"
        return "non_empty" if ids else "empty"

    def workspace_has_no_subagents(self, *, verify_disk: bool = True) -> bool:
        if self.read_only or self._has_subagents_observed:
            return False
        ws_key = str(self.workspace.absolute())
        if not verify_disk:
            with _RUN_INDEX_MAINTENANCE_LOCK:
                if ws_key in _EMPTY_SUBAGENT_WORKSPACES:
                    _EMPTY_SUBAGENT_WORKSPACES.move_to_end(ws_key)
                    return True
        ws_tag = _empty_ws_dir_tag(self.workspace)
        idx_tag = _empty_idx_file_tag(self.run_index.path)
        unopened = self._stores_unopened and idx_tag == "missing"
        if ws_tag == "non_dir" or idx_tag == "irregular" or (not unopened and "missing" in (ws_tag, idx_tag)):
            with _RUN_INDEX_MAINTENANCE_LOCK:
                _EMPTY_SUBAGENT_WORKSPACES.pop(ws_key, None)
            return False
        with _RUN_INDEX_MAINTENANCE_LOCK:
            cached = _EMPTY_SUBAGENT_WORKSPACES.get(ws_key)
            if cached is not None and cached[0] == ws_tag and cached[1] == idx_tag:
                _EMPTY_SUBAGENT_WORKSPACES.move_to_end(ws_key)
                return True
        ws_scan = directory_state(self.workspace, WORKSPACE_STORE_FILES)
        if ws_scan != "empty" and not (unopened and ws_scan == "absent"):
            if ws_scan == "non_empty":
                self._has_subagents_observed = True
            with _RUN_INDEX_MAINTENANCE_LOCK:
                _EMPTY_SUBAGENT_WORKSPACES.pop(ws_key, None)
            return False
        home_text = _manager_owner_home_text(self.manager)
        if home_text != "absent":
            agents_dir = Path(home_text) / "agents"
            try:
                agents_info = os.lstat(agents_dir)
                agents_present = "symlink" if stat.S_ISLNK(agents_info.st_mode) else "dir"
            except FileNotFoundError:
                agents_present = "absent"
            except OSError:
                agents_present = "unavailable"
            if agents_present in ("symlink", "unavailable"):
                return False
            if agents_present == "dir":
                agents_scan = directory_state(agents_dir, frozenset({".DS_Store"}))
                if agents_scan not in ("empty", "absent"):
                    if agents_scan == "non_empty":
                        self._has_subagents_observed = True
                    with _RUN_INDEX_MAINTENANCE_LOCK:
                        _EMPTY_SUBAGENT_WORKSPACES.pop(ws_key, None)
                    return False
        idx_state = "empty:1" if unopened else self._inspect_run_index_empty()
        if not idx_state.startswith("empty:"):
            if idx_state == "non_empty":
                self._has_subagents_observed = True
            with _RUN_INDEX_MAINTENANCE_LOCK:
                _EMPTY_SUBAGENT_WORKSPACES.pop(ws_key, None)
            return False
        rt_state = self._inspect_runtime_children_empty()
        if rt_state != "empty":
            if rt_state == "non_empty":
                self._has_subagents_observed = True
            with _RUN_INDEX_MAINTENANCE_LOCK:
                _EMPTY_SUBAGENT_WORKSPACES.pop(ws_key, None)
            return False
        if _empty_ws_dir_tag(self.workspace) != ws_tag or _empty_idx_file_tag(self.run_index.path) != idx_tag:
            return False
        gen_str = idx_state.partition(":")[2] or "1"
        with _RUN_INDEX_MAINTENANCE_LOCK:
            if self._has_subagents_observed:
                return False
            _EMPTY_SUBAGENT_WORKSPACES[ws_key] = (ws_tag, idx_tag, gen_str)
            _EMPTY_SUBAGENT_WORKSPACES.move_to_end(ws_key)
            while len(_EMPTY_SUBAGENT_WORKSPACES) > self._MAX_RUN_CACHE_ENTRIES:
                _EMPTY_SUBAGENT_WORKSPACES.popitem(last=False)
        return True

    # LLM: 原manager与冷C只读同一canonical reader，不初始化manager或生成投影；坏记录不能回退主任务。
    # 函数用途: 读取精确run并沿原规范化恢复任务。
    def load(self, run_id: str) -> SubAgentTask:
        return load_subagent_task(self.workspace, run_id)

    # LLM: 数据规范化唯一实现位于同模块纯函数；保全部nested模型/当前schema，不把展示投影当权威。
    # 函数用途: 为原manager恢复canonical任务。
    def task_from_payload(self, data: dict[str, Any]) -> SubAgentTask:
        return task_from_payload(data)

    def list_runs(self) -> list[SubAgentTask]:
        """Scan the workspace for subagent task records."""

        return self.list_runs_report().runs

    def _read_index_or_schedule_repair(self, read):
        try:
            return read()
        except SubagentRunIndexUnavailable as error:
            if not self.read_only and self.run_index.reinstallable_after_read(error):
                self._start_run_index_maintenance()
            raise

    # LLM: 热入口只点修一批 pending 并异步请求库存维护；当前仍 partial 时索引读继续 fail closed。
    # 函数用途: 为正常容量/请求/派工读准备索引，限定同步恢复为固定一批且绝不全扫。
    def prepare_run_index(self, *, tolerate_pending: bool = False):
        state = self._read_index_or_schedule_repair(self.run_index.readiness)
        if self.read_only:
            if not state["complete"] or (state["pending"] and not tolerate_pending):
                raise SubagentRunIndexUnavailable("subagent run index coverage unavailable")
            return state
        recovery = self.recover_pending_run_index(batch_size=64) if state["pending"] else {"errors": [], "recovered": 0, "discarded": 0}
        # 先恢复 pending 提交（补齐首存 locator 与索引）再检查待发表登记，重放才能读到并发表这些版本。
        self._ensure_projection_replay()
        state = self.run_index.readiness()
        if not state["complete"] or state["pending"]:
            self._start_run_index_maintenance()
        return {**state, **recovery}

    # LLM: 2.1 热读入口（根列表、引导/组提示、逐轮能力清扫）绝不新取创建锁：当前线程已持该锁（收口短事务）时照旧
    #   锁内点修一批；否则只调度单飞后台维护，未结行由调用方按 pending 报告。覆盖不全仍由选择调用 fail closed。
    # 函数用途: 为容忍 pending 的只读选择准备索引，不在读路径上等待创建锁。
    def prepare_run_index_for_read(self, *, repair_under_creation_guard: bool = True):
        state = self._read_index_or_schedule_repair(self.run_index.stop_readiness)
        if self.read_only:
            return state
        if state["pending"] and repair_under_creation_guard and creation_guard_held(self.workspace):
            return self.prepare_run_index(tolerate_pending=True)
        self._ensure_projection_replay()
        if not state["complete"] or state["pending"] or not state["stop_ready"]:
            self._start_run_index_maintenance(state=state)
        return state

    def prepare_run_index_for_creation(self):
        self.open_subagent_stores()
        state = self.prepare_run_index_for_read()
        if state["complete"] or self.read_only or holds_any_creation_guard():
            return
        from ....concurrency.retry import retry_remaining_seconds

        # 首派常撞上同一索引还没建完：等正在跑的那个作业，之后仍由原 SQL 核定占用。请求自己带期限时以它为限；
        # 停止、执行轮到期都会打断这次等待。
        worker = self._run_index_maintenance_thread
        if worker is not None:
            worker.join(retry_remaining_seconds())

    def _run_index_identity(self):
        try:
            info = self.run_index.path.lstat()
        except OSError as exc:
            if isinstance(exc, FileNotFoundError) and holds_no_runs(self.workspace):
                return None  # 还没有过子代理；中途建了索引，前后两次就不一样
            raise SubagentRunIndexUnavailable(
                f"subagent run index identity unavailable: {type(exc).__name__}; "
                "effect_outcome=not_started; next_action=retry after run index maintenance"
            ) from exc
        return info.st_dev, info.st_ino

    def _require_run_index_identity(self, identity):
        if self._run_index_identity() != identity:
            raise SubagentRunIndexUnavailable("subagent run index identity changed")

    # LLM: 只有显式维护和后台线程可建立库存；与创建共用原锁，每批 canonical 复核和 pending 点查均有上界。
    # 函数用途: 执行一批旧运行迁移与中断提交恢复并报告实际覆盖。
    def backfill_run_index(self, *, batch_size=64, commit=None):
        if self.read_only:
            raise PermissionError("read-only subagent persistence")
        if commit is not None:
            return self.run_index.backfill_prepared(self, batch_size=batch_size, commit=commit)
        if not creation_guard_held(self.workspace):
            self.run_index.prepare_inventory()
        with self.manager.creation_guard():
            recovery = self.recover_pending_run_index(batch_size=batch_size)
            if recovery["errors"]:
                return {**self.run_index.coverage(), **recovery, "loaded": 0, "stop_ready": False, "stop_remaining": 0}
            report = self.run_index.backfill(self.load, batch_size=batch_size)
        stop_ready = self.run_index.stop_readiness()["stop_ready"]
        stop_remaining = 0
        errors = list(report["errors"])
        if report["complete"] and not errors and not stop_ready:
            stop_backfill = self.run_index.backfill_stop_obligations(self.load, batch_size=batch_size)
            stop_ready = bool(stop_backfill["stop_ready"])
            stop_remaining = int(stop_backfill["remaining"])
            errors.extend(stop_backfill["errors"])
        return {
            **report,
            "errors": errors,
            "recovered": recovery["recovered"],
            "discarded": recovery["discarded"],
            "stop_ready": stop_ready,
            "stop_remaining": stop_remaining,
        }

    # LLM: 提交与准备索引两个入口（都在管理器装配完成之后）检查待发表登记。列举成功且为空、或重放没有可重试失败且永久
    #   失败 run 全是上一作业已永久失败过的（没有失败也算），才记下开始时的纪元视为已检查（闩住）：同一个坏登记最多再
    #   重试一次就闩住，不让每个入口都重跑整轮重放。可重试的存储/依赖失败（投影步骤失败、存储 I/O、SQLite、索引暂不
    #   可用）从不闩住：作业记下连续失败次数与按既有暂时写入故障退避算出的下一到期时刻，到期前的入口不列举、不起作业，
    #   到期后的第一个入口照常列举重放，不依赖之后无关的失败或重启。重放因 canonical guard 或发表锁被占用而跳过的 run（锁忙）不算失败，作业把它们的登记
    #   (run_id, 版本) 与闩住判定一起记下；闩住后入口只在该记录非空时复核：逐条点查这些登记（不列目录），都已撤销就
    #   清空记录（仍是同一份时）并返回；仍在的登记中只要有一个 run 此刻两把锁都能非阻塞取得（持有者没发表就退出或
    #   进程已死；试锁遇到忙以外的 OSError 也算）才重新武装并列举；都仍有存活持有者时保留记录、不武装、不列举，由持有者
    #   发表自己的版本或失败时重新武装。让给 pending 索引恢复的 run 不记入，由恢复重新武装。除此之外只有本服务新的
    #   提交/发表失败或 pending 提交恢复出仍待发表的版本（纪元前进）才重新检查。列举异常、别的重放在途、或出现新的失败
    #   run 都不算检查过，由下一次提交/准备入口重试，不另起定时器。登记非空时交给既有维护线程池重放，同一工作区同时只跑
    #   一个重放作业，调用方线程不做重建；安排作业失败只记日志、保持武装，不让已完成的提交报错。
    # 函数用途: 安排崩溃或中断遗留的派生投影重放，使 canonical 已提交而未发表的版本最终发表。
    def _ensure_projection_replay(self, *, known_pending: bool = False) -> None:
        if self.read_only:
            return
        # 仅有在途同步发表时才合并重放。独立索引恢复可在当前锁内安排后台重放。
        creation_batch = getattr(self._creation_projections, "batch", None)
        if creation_batch is not None:
            creation_batch.replay_requested = True
            creation_batch.known_pending |= known_pending
            return
        epoch = self._projection_replay_epoch
        if not known_pending and self._projection_replay_clean_epoch == epoch:
            busy = self._projection_replay_busy
            if not busy or not self._lock_busy_markers_unheld(busy):
                return
            self._rearm_projection_replay()
            epoch = self._projection_replay_epoch
        else:
            due = self._projection_replay_retry_due
            if not known_pending and due and time.monotonic() < due:
                return
        try:
            if not known_pending and not pending_projection_names(self.workspace):
                self._projection_replay_clean_epoch = epoch
                return
        except (OSError, ValueError):
            return
        key = self.workspace.absolute()
        with _RUN_INDEX_MAINTENANCE_LOCK:
            active = _PROJECTION_REPLAY_ACTIVE.get(key)
            if active is not None:
                if known_pending:
                    active._projection_replay_followup = True
                    if active is not self:
                        active._projection_replay_epoch += 1
                return
            _PROJECTION_REPLAY_ACTIVE[key] = self
            self._projection_replay_followup = False

        def execute():
            report = None
            failed: set[str] = set()
            retryable: set[str] = set()
            lock_busy: set[tuple[str, int]] = set()
            try:
                from ....io.sqlite_scope import sqlite_connection_reuse

                with sqlite_connection_reuse():
                    report = replay_pending_projections(self.manager, failed=failed, lock_busy=lock_busy,
                                                        retryable=retryable)
                # 闩住判定、退避到期与锁忙记录一起写：入口清空记录时按同一份对象比较，不会抹掉本作业新写入的记录。
                permanent = frozenset(failed - retryable)
                with _RUN_INDEX_MAINTENANCE_LOCK:
                    if retryable:
                        self._projection_replay_retry_attempts += 1
                        self._projection_replay_retry_due = time.monotonic() + _projection_replay_retry_delay(
                            self._projection_replay_retry_attempts)
                    else:
                        self._projection_replay_retry_attempts = 0
                        self._projection_replay_retry_due = 0.0
                        if permanent <= self._projection_replay_failed:
                            self._projection_replay_clean_epoch = epoch
                    self._projection_replay_failed = permanent
                    self._projection_replay_busy = frozenset(lock_busy)
            except Exception:  # noqa: BLE001 - 重放失败保留登记，由下一次提交/准备入口重试。
                logging.getLogger(__name__).warning("subagent projection replay failed", exc_info=True)
            finally:
                with _RUN_INDEX_MAINTENANCE_LOCK:
                    _PROJECTION_REPLAY_ACTIVE.pop(key, None)
                    followup = self._projection_replay_followup
            if followup:
                self._ensure_projection_replay(known_pending=True)
            elif self._projection_replay_epoch != epoch:
                # 本作业在途时本服务又被重新武装（如让路的 pending 提交恰被恢复）：结束后再检查一次，不等下一个入口。
                self._ensure_projection_replay()
            elif lock_busy and self._lock_busy_markers_unheld(self._projection_replay_busy):
                # 发表者可能先释放锁并检查重放，本作业随后才登记「锁忙」。
                self._ensure_projection_replay()
            return report

        try:
            self._projection_replay = _RUN_INDEX_MAINTENANCE_POOL.submit(Context().run, execute)
        except Exception:  # noqa: BLE001 - 安排重放尽力而为：池无法起作业时保持武装，由下一入口重试。
            with _RUN_INDEX_MAINTENANCE_LOCK:
                _PROJECTION_REPLAY_ACTIVE.pop(key, None)
            logging.getLogger(__name__).warning("subagent projection replay not scheduled", exc_info=True)
        except BaseException:
            with _RUN_INDEX_MAINTENANCE_LOCK:
                _PROJECTION_REPLAY_ACTIVE.pop(key, None)
            raise

    # 函数用途: canonical 已提交而发表未完成（提交写入阶段或 guard 外发表失败、pending 提交恢复出仍待发表的版本）时重新武装
    #   登记检查，留下的登记由下一次提交/准备入口重放。
    def _rearm_projection_replay(self) -> None:
        with _RUN_INDEX_MAINTENANCE_LOCK:
            self._projection_replay_epoch += 1

    # LLM: 闩住后复核上一作业锁忙跳过的登记：逐条点查（projection_pending_noted，不列目录）；都已撤销就在登记锁下清空
    #   记录（仍是同一份对象时才清，不覆盖作业新写入的记录）并返回 False。仍在的登记按 run 非阻塞试取 canonical guard
    #   与发表锁并立即释放（projection_locks_held）：有一个 run 已无存活持有者就返回 True，由调用方重新武装；都仍有
    #   存活持有者时保留记录并返回 False，不武装也不列举。
    # 函数用途: 判断锁忙跳过的待发表登记是否已失去存活持有者、需要重新武装重放。
    def _lock_busy_markers_unheld(self, busy: frozenset[tuple[str, int]]) -> bool:
        remaining = {key for key, revision in busy if projection_pending_noted(self.workspace, key, revision)}
        if not remaining:
            with _RUN_INDEX_MAINTENANCE_LOCK:
                if self._projection_replay_busy is busy:
                    self._projection_replay_busy = frozenset()
            return False
        return any(not projection_locks_held(self.workspace, key) for key in remaining)

    # LLM: 重放对 run_index 仍有未结提交的 run 让路；pending 提交被恢复（locator 与索引补齐）后其 canonical 版本才可
    #   发表。只在恢复出的版本仍留有待发表登记时（逐条点查，不列目录）重新武装并安排一次登记重放；恢复的版本已发表
    #   时不触发任何列举，pending 点修复仍不枚举目录。
    # 函数用途: pending 提交恢复出仍待发表的版本时重新检查待发表登记，原样返回恢复报告。
    def _after_pending_recovery(self, report, recovered_revisions):
        if any(projection_pending_noted(self.workspace, run_id, revision) for run_id, revision in recovered_revisions):
            self._rearm_projection_replay()
            self._ensure_projection_replay()
        return report

    # 同项目共用一个后台维护线程；持久错误结束本轮。
    # 函数用途: 自动调度旧目录及 pending 的生产维护，不在当前请求中执行目录库存。
    def _start_run_index_maintenance(self, *, state=None):
        if self.read_only:
            return
        if state is None:
            try:
                state = self.run_index.stop_readiness()
            except SubagentRunIndexUnavailable as error:
                if not self.run_index.reinstallable_after_read(error):
                    raise
        if state is not None and state["complete"] and not state["pending"] and state.get("stop_ready", True):
            return
        key = self.workspace.absolute()
        with _RUN_INDEX_MAINTENANCE_LOCK:
            worker = _RUN_INDEX_MAINTENANCE_ACTIVE.get(key)
            if worker is not None:
                self._run_index_maintenance_thread = worker
                return

            run = _RunIndexMaintenanceRun()

            def execute():
                try:
                    self._maintain_run_index()
                finally:
                    with _RUN_INDEX_MAINTENANCE_LOCK:
                        if _RUN_INDEX_MAINTENANCE_ACTIVE.get(key) is run:
                            del _RUN_INDEX_MAINTENANCE_ACTIVE[key]
                    run._done.set()

            _RUN_INDEX_MAINTENANCE_ACTIVE[key] = self._run_index_maintenance_thread = run
            try:
                # 维护是进程级单飞的后台作业，不属于哪个调用方：在空 Context 里运行，不继承调用方的取消、SQLite
                #   容量类别或连接作用域（原新建线程在 3.12 上同样从空上下文开始；3.14t 上曾继承调用方副本）。
                _RUN_INDEX_MAINTENANCE_POOL.submit(Context().run, execute)
            except BaseException:
                del _RUN_INDEX_MAINTENANCE_ACTIVE[key]
                self._run_index_maintenance_thread = None
                raise

    # LLM: 首批建立耐久库存后，后续轮数按真实 remaining/pending 计算固定上界；坏记录不自动清除。
    # 函数用途: 在后台逐批收敛存量覆盖，留下可复核的末次结构化维护结果。
    def _maintain_run_index(self):
        transient_errors = frozenset({
            "PendingCanonicalCommit", "ConcurrentRunInsert", "BlockingIOError", "SubagentCreationGuardBusy",
        })
        try:
            report = self._maintain_run_index_page()
            stop_phase_budget_added = bool(report.get("stop_remaining"))
            rounds = (
                int(report["remaining"])
                + int(report["pending"])
                + int(report.get("stop_remaining") or 0)
                + 63
            ) // 64 + 2
            step = 0
            transient_retries = 0
            while step < rounds:
                self._run_index_maintenance_report = report
                errors = report["errors"]
                if errors:
                    is_transient = all(item.get("error_type") in transient_errors for item in errors)
                    if not is_transient or transient_retries >= 4:
                        break
                    transient_retries += 1
                    time.sleep(0.02)
                elif report["complete"] and not report["pending"] and report.get("stop_ready", True):
                    break
                else:
                    transient_retries = 0
                report = self._maintain_run_index_page()
                step += 1
                if not stop_phase_budget_added and report.get("stop_remaining"):
                    stop_phase_budget_added = True
                    rounds = step + (int(report["stop_remaining"]) + 63) // 64 + 2
            self._run_index_maintenance_report = report
        except Exception as exc:  # noqa: BLE001 维护失败保留索引拒绝，不影响 canonical 权威状态
            self._run_index_maintenance_report = {"complete": False, "errors": [{"error_type": type(exc).__name__}]}

    def _maintain_run_index_page(self):
        try:
            state = self.run_index.stop_readiness()
        except SubagentRunIndexUnavailable as error:
            if not self.run_index.reinstallable_after_read(error):
                raise
            return self.backfill_run_index(batch_size=64)
        if not state["complete"] or not state["pending"]:
            return self.backfill_run_index(batch_size=64)
        # 正常写者刚发 pending 时不在创建门内等待它的文件锁。
        # 已稳定的兄弟行仍可恢复，真正未结行继续由原持久责任保护。
        recovery = self._recover_prepared_pending(64, lambda publish: publish(), report_contention=True)
        return {**self.run_index.coverage(), **recovery, "loaded": 0,
                "stop_ready": self.run_index.stop_readiness()["stop_ready"]}

    # LLM: 同创建锁和原 canonical guard 内按精确 ID 重读 pending；首写未发表须由定位证据和缺失事实共同证明。
    # 函数用途: 固定一批恢复中断提交，不枚举历史、不重放 canonical 写入或推进业务版本。
    def recover_pending_run_index(self, *, batch_size=64, commit=None):
        if self.read_only:
            raise PermissionError("read-only subagent persistence")
        if commit is not None:
            return self._recover_prepared_pending(batch_size, commit)
        recovered, discarded, errors, revisions = 0, 0, [], []
        with self.manager.creation_guard():
            for run_id, _, _ in self.run_index.pending_rows(batch_size=batch_size):
                try:
                    with locked_json_path(_canonical_state_guard_path(self.workspace, SimpleNamespace(id=run_id))):
                        record = self.run_index.pending_record(run_id)
                        if record is None:
                            continue
                        task = _pending_canonical_task(self, record)
                        if task is None:
                            self.run_index.discard_unpublished(run_id)
                            discarded += 1
                            continue
                        _repair_index_locators(self, task)
                        self.run_index.upsert(task)
                        recovered += 1
                        revisions.append((run_id, task.state_revision))
                except Exception as exc:  # noqa: BLE001 未知身份/坏 canonical 保持 pending，不能当成未发表
                    errors.append({"run_id": run_id, "error_type": type(exc).__name__})
        return self._after_pending_recovery({"recovered": recovered, "discarded": discarded, "errors": errors}, revisions)

    def _recover_prepared_pending(self, batch_size, commit, *, report_contention=False):
        identity = self._run_index_identity()
        report = {"recovered": 0, "discarded": 0, "errors": []}
        revisions = []
        try:
            for record in self.run_index.pending_rows(batch_size=batch_size):
                try:
                    prepared = self._prepare_pending(record)
                except Exception as exc:  # noqa: BLE001 坏行仍保留，其他准确 ID 可继续
                    report["errors"].append({"run_id": record[0], "error_type": type(exc).__name__})
                    continue
                try:
                    with nonblocking_sqlite_checkout():
                        result = commit(lambda: self._commit_pending(identity, record, prepared))
                except BlockingIOError as exc:
                    if not report_contention:
                        raise
                    report["errors"].append({"run_id": record[0], "error_type": type(exc).__name__})
                    continue
                if result is not None:
                    report[result] += 1
                    if result == "recovered":
                        revisions.append((record[0], prepared[3]))
        finally:
            # 批次中途抛出时，已恢复的提交也要重新检查待发表登记。
            self._after_pending_recovery(report, revisions)
        return report

    def _prepare_pending(self, record):
        validate_opaque_id(record[0], kind="run_id")
        sources = {}

        def observe(path):
            if path not in sources:
                sources[path] = self.run_index._inventory_source_signature(path)

        task = _pending_canonical_task(self, record, observe=observe)
        if task is None:
            return sources, (), None, None
        repairs = list(_pending_locator_updates(self, task, observe=observe))
        # 末项是恢复出的 canonical 版本，恢复成功后据此点查该版本是否仍待发表。
        return sources, repairs, self.run_index._prepare_projection(task), task.state_revision

    def _commit_pending(self, identity, record, prepared):
        sources, repairs, projection, _ = prepared
        run_id = record[0]
        guard = _canonical_state_guard_path(self.workspace, SimpleNamespace(id=run_id))
        def sources_changed():
            return any(self.run_index._inventory_source_signature(path) != stamp for path, stamp in sources.items())

        self._require_run_index_identity(identity)
        if sources_changed():
            return None
        with self.manager.creation_guard(blocking=False), locked_json_path(guard, blocking=False):
            self._require_run_index_identity(identity)
            if self.run_index.pending_record(run_id) != record:
                return None
            with ExitStack() as locators:
                for path, _ in repairs:
                    locators.enter_context(locked_json_path(path, blocking=False))
                if sources_changed():
                    return None
                if projection is None:
                    self.run_index.discard_unpublished(run_id)
                    return "discarded"
                # locator 先在原 guard 内恢复。若随后的索引事务未能提交，
                # 已存在的 pending 行仍负责重放，不必持有 SQLite 写锁等待文件落盘。
                for path, locator in repairs:
                    write_private_json_file_atomic_unlocked(path, locator)
                self._require_run_index_identity(identity)
                with self.run_index.connect(write=True) as db:
                    self.run_index._write_projection(db, projection, watch=True)
                return "recovered"

    # LLM: 轻查询仍逐文件复核原指纹/负缓存，不返回私有任务引用或递归副本，也不缓存跨轮结果。
    # 函数用途: 返回标量运行摘要，供后台仅收集身份时避免复印全部任务内容。
    def list_run_summaries(self) -> list[SubAgentRunSummary]:
        return self.list_run_summaries_report().runs

    # LLM: 使用原locator、错误报告、缓存淘汰和排序；冷/热私有引用均须严格验证五字段后才投影，不转换或复制整任务。
    # 函数用途: 扫描实时轻摘要并将坏字段隔离到该条错误，保留跨进程更新和删除的即时可见性。
    def list_run_summaries_report(self) -> SubAgentRunSummariesReport:
        runs, errors, seen = [], [], set()
        for task_file in sorted(self.workspace.glob("*/task.json")):
            run_id = task_file.parent.name
            seen.add(run_id)
            try:
                task = self._cached_run_ref(run_id, task_file)
                runs.append(_validated_run_summary(task))
            except Exception as exc:
                report = runtime_error_report(exc, context="subagents.load")
                report.update(run_id=run_id, path=str(task_file))
                errors.append(report)
        self._evict_run_cache(seen)
        runs.sort(key=lambda item: item.updated_at or item.created_at, reverse=True)
        return SubAgentRunSummariesReport(runs, errors)

    # LLM: 默认列表复用同一逐文件扫描器且不筛选，保持每条返回深副本和原load_errors合同。
    # 函数用途: 读取全部任务及逐文件错误，不引入跨阶段快照或TTL。
    def list_runs_report(self) -> SubAgentListRunsReport:
        return self.list_runs_selected_report()

    # LLM: predicate限可信只读调用方，不得修改task或嵌套字段；返回锁外副本，筛选自身错误须原样传播。
    # 函数用途: 仅复制命中任务的列表，未命中项仍核新鲜度，筛选失败不伪装为空结果。
    def list_runs_selected(self, predicate: Callable[[SubAgentTask], bool] | None = None) -> list[SubAgentTask]:
        return self.list_runs_selected_report(predicate).runs

    # LLM: 仅接受可信无副作用predicate；逐文件核验和复制错误仍报load_errors，筛选错误在扫描淘汰后原样抛出。
    # 函数用途: 按条件返回独立副本和坏行报告，保留实时性、复制替身与筛选异常合同。
    def list_runs_selected_report(self, predicate: Callable[[SubAgentTask], bool] | None = None) -> SubAgentListRunsReport:
        copy_before_filter = (
            predicate is None or "_cached_run_copy" in self.__dict__
            or getattr(self._cached_run_copy, "__func__", None) is not SubAgentPersistenceService._DEFAULT_CACHED_RUN_COPY
        )

        runs: list[SubAgentTask] = []
        load_errors: list[dict[str, Any]] = []
        seen: set[str] = set()
        predicate_error: Exception | None = None
        for task_file in sorted(self.workspace.glob("*/task.json")):
            run_id = task_file.parent.name
            seen.add(run_id)
            try:
                task = self._cached_run_copy(run_id, task_file) if copy_before_filter else self._cached_run_ref(run_id, task_file)
                # 筛选故障不属于文件坏账；停用后续回调，但仍完成其余locator核验和缓存淘汰。
                if predicate_error is not None:
                    continue
                try:
                    matched = predicate is None or bool(predicate(task))
                except Exception as exc:
                    predicate_error = exc
                    continue
                if matched:
                    runs.append(task if copy_before_filter else copy.deepcopy(task))
            except Exception as exc:
                report = runtime_error_report(exc, context="subagents.load")
                report["run_id"] = run_id
                report["path"] = str(task_file)
                load_errors.append(report)
        self._evict_run_cache(seen)
        if predicate_error is not None:
            raise predicate_error
        runs.sort(key=lambda item: item.updated_at or item.created_at, reverse=True)
        return SubAgentListRunsReport(runs=runs, load_errors=load_errors)

    # LLM: Exact-id reads are the canonical-data half of an indexed lookup. The caller may use a
    # read projection to select ids, but every returned task is reloaded from its exact canonical
    # locator and malformed/missing rows remain structured errors rather than guessed absence.
    # 函数用途: 只读取给定的子代理记录，避免活动面板为几名直属子代理扫描并复制全部历史任务。
    def list_runs_by_ids_report(
        self,
        run_ids: Iterable[str],
    ) -> SubAgentListRunsReport:
        runs: list[SubAgentTask] = []
        load_errors: list[dict[str, Any]] = []
        selected = list(
            dict.fromkeys(
                str(run_id or "").strip()
                for run_id in run_ids
                if str(run_id or "").strip()
            )
        )
        for raw_run_id in selected:
            task_file: Path | None = None
            try:
                run_id = validate_opaque_id(raw_run_id, kind="run_id")
                task_file = self.workspace / run_id / "task.json"
                if not task_file.exists():
                    raise FileNotFoundError(f"子代理记录不存在: {run_id}")
                runs.append(self._cached_run_copy(run_id, task_file))
            except Exception as exc:
                report = runtime_error_report(exc, context="subagents.load_selected")
                report["run_id"] = raw_run_id
                report["path"] = str(task_file) if task_file is not None else ""
                load_errors.append(report)
        runs.sort(key=lambda item: item.updated_at or item.created_at, reverse=True)
        return SubAgentListRunsReport(runs=runs, load_errors=load_errors)

    def list_recovery_runs_report(
        self,
        *,
        root_id: str = "",
        tolerate_pending: bool = False,
    ) -> SubAgentListRunsReport:
        """索引仅选当前身份；逐ID重读规范状态，覆盖未知保持结构化错误。"""
        if self.workspace_has_no_subagents(verify_disk=False):
            if not tolerate_pending:
                return SubAgentListRunsReport()
            return SubAgentListRunsReport(
                coverage="complete",
                generation=self._empty_workspace_generation(),
                complete=True,
            )
        pending_ids: list[str] = []
        generation, complete = "unknown", False
        try:
            identity = self._run_index_identity()
            self.prepare_run_index_for_read()
            if root_id:
                if tolerate_pending:
                    run_ids, pending_ids = self.run_index.request_ids_with_pending((root_id,), "", None)
                    complete = True
                else:
                    run_ids = self.run_index.request_ids((root_id,), "", None)
                    complete = True
            else:
                run_ids, after = [], ""
                while True:
                    if tolerate_pending:
                        page = self.run_index.recovery_page(
                            after=after,
                            limit=RETENTION_SCAN_SLICE_ENTRIES,
                            tolerate_pending=True,
                        )
                        run_ids.extend(page.run_ids)
                        pending_ids.extend(page.pending_ids)
                        after, generation, complete = page.after, str(page.generation), page.complete
                    else:
                        page_ids, after = self.run_index.recovery_ids(after=after, limit=RETENTION_SCAN_SLICE_ENTRIES)
                        run_ids.extend(page_ids)
                        complete = True
                    if not after:
                        break
            self._require_run_index_identity(identity)
        except Exception as exc:
            return SubAgentListRunsReport(load_errors=[_run_index_error_report(exc, context="subagents.recovery_index")])
        # 当前集合只是缓存的子集；删除淘汰由全量 seen 完成，容量仍沿既有有界 FIFO。
        report = self.list_runs_by_ids_report(run_ids)
        if not tolerate_pending:
            return report
        return SubAgentListRunsReport(
            report.runs,
            report.load_errors,
            pending_ids=list(dict.fromkeys(pending_ids)),
            coverage="complete" if complete else "partial",
            generation=generation,
            complete=complete,
        )

    def list_current_runs_report(self, *, statuses: tuple[str, ...] = (), thread_id: str = "",
                                 include_unbound_thread: bool = False,
                                 include_open_capabilities: bool = False,
                                 tolerate_pending: bool = False) -> SubAgentListRunsReport:
        """按现有索引分页选当前义务，精确重读 canonical 并保留变化/缺失的错误事实。"""
        clean_statuses = tuple(dict.fromkeys(str(item or "").strip() for item in statuses))
        clean_thread = str(thread_id or "").strip()
        if (
            not any(not item for item in clean_statuses)
            and (clean_statuses or include_open_capabilities or clean_thread)
            and self.workspace_has_no_subagents(verify_disk=False)
        ):
            return SubAgentListRunsReport(
                coverage="complete",
                generation=self._empty_workspace_generation() if tolerate_pending else "unknown",
                complete=True,
            )
        selection = dict(statuses=statuses, thread_id=clean_thread,
                         include_unbound_thread=include_unbound_thread,
                         include_open_capabilities=include_open_capabilities)
        try:
            identity = self._run_index_identity()
            self.prepare_run_index_for_read()
            run_ids, pending_ids, after = [], [], ""
            generation, complete = "unknown", False
            while True:
                if tolerate_pending:
                    page = self.run_index.candidate_page(**selection, after=after, limit=RETENTION_SCAN_SLICE_ENTRIES,
                                                         tolerate_pending=True)
                    run_ids.extend(page.run_ids)
                    pending_ids.extend(page.pending_ids)
                    # 每页独立取快照，汇总代次表示最后观察到的页。
                    after, generation, complete = page.after, str(page.generation), page.complete
                else:
                    ids, after = self.run_index.candidate_ids(**selection, after=after, limit=RETENTION_SCAN_SLICE_ENTRIES)
                    run_ids.extend(ids)
                    complete = True
                if not after:
                    break
            self._require_run_index_identity(identity)
        except Exception as exc:
            error = _run_index_error_report(exc, context="subagents.current_index")
            return SubAgentListRunsReport(load_errors=[error])
        report = self.list_runs_by_ids_report(run_ids)
        runs, errors = [], list(report.load_errors)
        for task in report.runs:
            try:
                if not current_run_matches(task, **selection):
                    raise ValueError("子代理当前索引与 canonical 不一致")
                runs.append(task)
            except Exception as exc:
                error = runtime_error_report(exc, context="subagents.current_index")
                error["run_id"] = task.id
                errors.append(error)
        return SubAgentListRunsReport(runs, errors, pending_ids=pending_ids,
                                      coverage="complete" if complete else "partial", generation=generation,
                                      complete=complete)

    def root_run_statuses(self, root_task_ids: Iterable[str], *, limit: int) -> list[tuple[str, str]]:
        """点读规范任务的身份和状态，避免为状态计数复制正文。"""
        roots = tuple(sorted({validate_opaque_id(root, kind="root_task_id") for root in root_task_ids}))
        if not roots or self.workspace_has_no_subagents(verify_disk=False):
            return []
        index_identity = self._run_index_identity()
        candidates = self.run_index.root_status_candidates(roots, limit=limit)
        statuses = []
        canonical: dict[str, tuple[str, str]] = {}
        for root_id, run_id in candidates:
            if run_id not in canonical:
                run_id = validate_opaque_id(run_id, kind="run_id")
                task = self._cached_run_ref(run_id, self.workspace / run_id / "task.json")
                if task.id != run_id or not isinstance(task.status, str):
                    raise ValueError("后台子代理规范身份或状态不可读")
                canonical[run_id] = (str(task.root_id or "").strip(), task.status)
            canonical_root, status = canonical[run_id]
            if root_id not in (run_id, canonical_root):
                raise ValueError("后台子代理根索引和规范任务归属冲突")
            statuses.append((run_id, status))
        self._require_run_index_identity(index_identity)
        return statuses

    # LLM: 托管与本地 manager 共用 run_index 的根候选，再逐 ID 复核 canonical；不回退全历史。
    # 函数用途: 按一个根任务读取其子代理树，避免后台调度每秒复制全部历史 run。
    def list_runs_for_root_report(
        self,
        root_task_id: str,
    ) -> SubAgentListRunsReport:
        return _list_runs_for_root_report(self, root_task_id)

    # LLM: 兼容原复制接缝；私有引用在锁内取出且不原地修改，deepcopy严格发生在缓存锁外。
    # 函数用途: 返回独立任务副本，保留既有测试与精确ID读取的复制合同。
    def _cached_run_copy(self, run_id: str, task_file: Path) -> SubAgentTask:
        return copy.deepcopy(self._cached_run_ref(run_id, task_file))

    _DEFAULT_CACHED_RUN_COPY = _cached_run_copy

    # LLM: stat/解析在锁外，命中/发布同时核locator与canonical年龄和指纹；引用不可改，年轻canonical绝不复用。
    # 函数用途: 核对locator和canonical后复用快照，不让慢磁盘占住其它run的缓存锁。
    def _cached_run_ref(self, run_id: str, task_file: Path) -> SubAgentTask:
        stat = task_file.stat()
        signature = cache_stat_signature(stat)
        with self._run_cache_lock:
            cached = self._run_cache.get(run_id)
            target = self._run_cache_canonical.get(run_id)
            missing = self._missing_canonical_cache.get(run_id)
        age = _now() - stat.st_mtime_ns / 1e9
        if missing is not None and missing[0] == signature and not missing[1].exists():
            raise FileNotFoundError(f"子代理记录不存在: {run_id}")
        if cached is not None and cached[0] == signature and target is not None:
            try:
                canonical_stat = target[0].stat()
                unchanged = (cache_stat_signature(canonical_stat) == target[1]
                             and _now() - canonical_stat.st_mtime_ns / 1e9 >= self._RUN_CACHE_COARSE_MTIME_GUARD_SECONDS)
            except OSError:
                unchanged = False
            if unchanged and age >= self._RUN_CACHE_COARSE_MTIME_GUARD_SECONDS:
                return cached[1]
        canonical = None
        before = None
        if stat.st_size <= self._MAX_RUN_CACHE_ITEM_BYTES:
            payload = json.loads(task_file.read_text(encoding="utf-8"))
            if isinstance(payload, dict):
                canonical = canonical_state_path_from_payload(payload) or task_file
                try:
                    before = canonical.stat()
                except FileNotFoundError:
                    if is_agent_state_locator(payload):
                        # 与无路径入口同一守卫：声明目录经符号链接解析到别处时不建负缓存，链接改指后须重新可见。
                        declared = str(payload.get("agent_run_workspace_dir") or "").strip()
                        if (age >= self._RUN_CACHE_COARSE_MTIME_GUARD_SECONDS
                                and declared and Path(declared) == canonical.parent):
                            self._cache_missing_canonical(run_id, task_file, signature, canonical_path=canonical)
                        raise FileNotFoundError(f"canonical subagent state missing for locator: {canonical}") from None
        try:
            task = self.load(run_id)
        except FileNotFoundError as exc:
            with self._run_cache_lock:
                self._run_cache.pop(run_id, None)
                self._run_cache_canonical.pop(run_id, None)
            if age >= self._RUN_CACHE_COARSE_MTIME_GUARD_SECONDS:
                self._cache_missing_canonical(
                    run_id, task_file, signature,
                    canonical_path=getattr(exc, "canonical_path", None),
                )
            raise
        cacheable = False
        if canonical is not None and before is not None:
            try:
                cacheable = (before.st_size <= self._MAX_RUN_CACHE_ITEM_BYTES
                             and cache_stat_signature(canonical.stat()) == cache_stat_signature(before)
                             and cache_stat_signature(task_file.stat()) == signature
                             and age >= self._RUN_CACHE_COARSE_MTIME_GUARD_SECONDS
                             and _now() - before.st_mtime_ns / 1e9 >= self._RUN_CACHE_COARSE_MTIME_GUARD_SECONDS)
            except OSError:
                pass
        with self._run_cache_lock:
            self._missing_canonical_cache.pop(run_id, None)
            if cacheable:
                if run_id not in self._run_cache and len(self._run_cache) >= self._MAX_RUN_CACHE_ENTRIES:
                    evicted = next(iter(self._run_cache))
                    self._run_cache.pop(evicted, None)
                    self._run_cache_canonical.pop(evicted, None)
                self._run_cache[run_id] = (signature, task)
                self._run_cache_canonical[run_id] = (canonical, cache_stat_signature(before))
            else:
                self._run_cache.pop(run_id, None)
                self._run_cache_canonical.pop(run_id, None)
        return task

    # LLM: 路径解析和存在性检查在锁外；只复用原reader核验的Path，锁内仅发布有界负缓存。
    # 函数用途: 为稳定直达的缺失canonical建有界负缓存；传入已解析路径时不重读locator，探测失败不掩盖原错误。
    def _cache_missing_canonical(
        self, run_id: str, task_file: Path, signature: tuple[int, int, int, int, int],
        *,
        canonical_path: Path | None = None,
    ) -> None:
        try:
            if isinstance(canonical_path, Path):
                canonical = canonical_path
            else:
                payload = json.loads(task_file.read_text(encoding="utf-8"))
                if not isinstance(payload, dict):
                    return
                canonical = canonical_state_path_from_payload(payload)
                if canonical is None:
                    return
                declared = Path(str(payload.get("agent_run_workspace_dir") or "").strip())
                if declared != canonical.parent:
                    return
            if canonical.exists():
                return
            with self._run_cache_lock:
                if (
                    run_id not in self._missing_canonical_cache
                    and len(self._missing_canonical_cache) >= self._MAX_NEGATIVE_RUN_CACHE_ENTRIES
                ):
                    self._missing_canonical_cache.pop(next(iter(self._missing_canonical_cache)), None)
                self._missing_canonical_cache[run_id] = (signature, canonical)
        except (OSError, TypeError, ValueError):
            return

    # LLM: 正负缓存及canonical指纹同锁同淘汰；锁外复制持有快照引用，移除不破坏本次返回。
    # 函数用途: 同步清理已删除locator的正负缓存；其它run仍存在时也不能留下陈旧缺失项。
    def _evict_run_cache(self, seen: set[str]) -> None:
        with self._run_cache_lock:
            for cache in (self._run_cache, self._missing_canonical_cache, self._run_cache_canonical):
                for stale in [rid for rid in cache if rid not in seen]:
                    cache.pop(stale, None)

    # LLM: This is the canonical full-state write boundary. Closed lifecycle facts are monotonic;
    # only a structured same-run continuation or lifecycle-repair caller may explicitly reopen one.
    # 文件启动凭据只可由窄 mutation 预留/消费，full save 只允许同身份单调回收。
    # 函数用途: 原子保存子代理权威状态及派生投影，并阻止旧线程把终态写回运行态。
    def save(
        self,
        task: SubAgentTask,
        *,
        preserve_child_links: bool = True,
        allow_terminal_reactivation: bool = False,
        initial: InitialRunFiles | None = None,
    ) -> None:
        """Persist a task as JSON plus human-readable Markdown."""

        if self.read_only:
            raise PermissionError("read-only subagent persistence")
        note_subagent_created(self.workspace)

        if initial is not None:
            _finish_initial_publication(self, task, initial)
            return
        _apply_missing_paths(task, self.manager._build_work_order_paths(task.id, task.task_dir or None))
        prefetched = _prefetched_progress_fingerprint(self, task)
        # canonical state 有两类写者:业务状态保存与 runner-session 窄心跳。
        # 用独立 guard 串行化；不能直接锁 canonical_state.json，因为原子写入
        # 自己还会取该路径的非可重入锁。
        with _rearm_replay_on_commit_failure(self) as attempt, \
                locked_json_path(_canonical_state_guard_path(self.workspace, task)):
            # 锁内只有一个提交前版本，终态、权限、父子链接和版本递增共用这一次读取。
            previous = _previous_state(self, task)
            if _restore_newer_closed_state(
                previous,
                task,
                allow_terminal_reactivation=allow_terminal_reactivation,
            ):
                if not self.run_index.has_published_projection(self.run_index._prepare_projection(task)):
                    self.run_index.upsert(task)
                return
            if previous is not None:
                _merge_concurrent_capability_and_runner_state(self, task, previous)
            attempt.committing = True
            publication = _persist_task_inside_guard(
                self,
                task,
                previous=previous,
                preserve_child_links=preserve_child_links,
                defer_projection=False,
                prefetched=prefetched,
            )
        _publish_or_defer_task_projections(self, publication, propagate_failure=True)

    # LLM: Reducers run against the latest canonical task while holding the same cross-process
    # guard used by save and runner-session heartbeats. Keep reducers deterministic and bounded;
    # network/model calls and unrelated filesystem work must remain outside this critical section.
    # 函数用途: 在同一把文件锁内完成“读取最新状态、结构化修改、递增版本、写回”，避免旧快照覆盖。
    def mutate(
        self,
        run_id: str,
        reducer: Callable[[SubAgentTask], None],
        *,
        expected_revision: int | None = None,
        preserve_child_links: bool = True,
        defer_projection: bool | None = None,
    ) -> SubAgentTask:
        if self.read_only:
            raise PermissionError("read-only subagent persistence")
        note_subagent_created(self.workspace)
        normalized_run_id = validate_opaque_id(run_id, kind="run_id")
        initial = self.load(normalized_run_id)
        # 默认在返回前发表派生投影。停止和取消调用方可明确交给后台重放。
        publish_via_replay = bool(defer_projection)
        with _rearm_replay_on_commit_failure(self) as attempt, \
                locked_json_path(_canonical_state_guard_path(self.workspace, initial)):
            previous = self.load(normalized_run_id)
            actual_revision = max(0, int(previous.state_revision or 0))
            if expected_revision is not None and actual_revision != int(expected_revision):
                raise ConcurrencyConflictError(
                    task_id=normalized_run_id,
                    expected_version=int(expected_revision),
                    actual_version=actual_revision,
                )
            task = copy.deepcopy(previous)
            reducer(task)
            _advance_granted_capability_resume_state(task)
            attempt.committing = True
            publication = _persist_task_inside_guard(
                self,
                task,
                previous=previous,
                preserve_child_links=preserve_child_links,
                defer_projection=publish_via_replay,
            )
            result = copy.deepcopy(task)
        if publish_via_replay:
            _request_projection_replay(self)
        else:
            _publish_or_defer_task_projections(self, publication, propagate_failure=False)
        return result

    def checkpoint_runner_exits(self, refs) -> bool:
        """只把原执行器持久化的退出时刻按身份补记到原执行会话。"""
        if self.read_only or (repo := getattr(self.manager, "runtime_db", None)) is None:
            return False
        try:
            records = repo.runner_session_exits(refs)
        except Exception:  # 原证明读失败不拦住其它停止投递，既有车道会重验。
            logging.getLogger(__name__).warning("runner exit checkpoint read failed", exc_info=True)
            return False
        saved = False
        for session in records:
            try:
                if self.save_runner_session(session["run_id"], session, now=session["ended_at"], verify_exit_identity=True):
                    saved = True
            except BlockingIOError:
                continue  # 冻结物证已在库；停止车道在原节拍再试，不等待子任务写锁。
            except Exception:
                logging.getLogger(__name__).warning("runner exit checkpoint pending (run_id=%s)", session["run_id"], exc_info=True)
        return saved

    # LLM: Narrow runner-session persistence may update only the newest canonical payload and
    # returns False when lifecycle or the exact active attempt fences the old lease.
    # 函数用途: 轻量保存 runner 心跳；终态后拒绝旧会话继续冒充运行中。
    def save_runner_session(
        self,
        run_id: str,
        session: dict[str, object],
        *,
        now: float,
        verify_exit_identity: bool = False,
    ) -> bool:
        """Persist runner liveness without rebuilding task projections."""

        if self.read_only:
            raise PermissionError("read-only subagent persistence")
        note_subagent_created(self.workspace)

        run_id = validate_opaque_id(run_id, kind="run_id")
        locator_path = self.workspace / run_id / "task.json"
        if not locator_path.exists():
            raise FileNotFoundError(f"子代理记录不存在: {run_id}")
        initial_task = self.task_from_payload(_read_state_payload(locator_path))
        with locked_json_path(_canonical_state_guard_path(self.workspace, initial_task), blocking=not verify_exit_identity):
            payload = _read_state_payload(locator_path)
            if verify_exit_identity:
                previous = (payload.get("attributes") or {}).get("runner_session") or {}
                keys = ("schema_version", "run_id", "attempt_id", "launch_id", "session_id", "worker_pid",
                        "worker_birth_token", "process_epoch", "started_at", "in_process")
                started = session.get("started_at")
                if (session.get("status") not in {"completed", "failed"} or not session.get("attempt_id")
                        or not session.get("session_id") or session.get("run_id") != run_id
                        or session.get("schema_version") != "runner_session_pool.v1"
                        or not (type(now) in (int, float) and math.isfinite(now)
                                and type(started) in (int, float) and 0 < started <= now)
                        or any(key not in session or key not in previous or type(session[key]) is not type(previous[key])
                               or session[key] != previous[key] for key in keys)):
                    return False
                if previous.get("status") in {"completed", "failed"} and previous.get("ended_at", 0) > 0:
                    return (previous["status"], previous["ended_at"]) == (session["status"], now)
            if _runner_session_write_is_stale(payload, session):
                return False
            prev_session = (payload.get("attributes") or {}).get("runner_session") or {}
            prev_session_id = prev_session.get("session_id") if isinstance(prev_session, dict) else None
            prev_session_status = prev_session.get("status") if isinstance(prev_session, dict) else None
            before_proj = self.run_index._prepare_projection(self.task_from_payload(payload))
            if verify_exit_identity:
                # 物理退场发生在过去；补记原会话不得把任务最近心跳或业务状态更新时间拨回去。
                payload["attributes"]["runner_session"] = dict(session)
                payload["heartbeat_at"] = max(payload.get("heartbeat_at") or 0, now)
                now = payload["updated_at"] = max(payload.get("updated_at") or 0, now)
            else:
                _merge_runner_session_payload(payload, session, now=now)
            canonical_ref = _canonical_state_ref_from_payload(payload)
            if not canonical_ref:
                raise FileNotFoundError(f"canonical subagent state missing for runner session: {run_id}")
            after_task = self.task_from_payload(payload)
            after_proj = self.run_index._prepare_projection(after_task)
            same_runner_session = (
                not verify_exit_identity
                and bool(session.get("session_id"))
                and prev_session_id == session.get("session_id")
                and prev_session_status == session.get("status")
            )
            needs_run_index = not (
                same_runner_session
                and self.run_index.projection_relevant_matches(before_proj, after_proj)
                and self.run_index.has_published_projection(after_proj)
            )
            if needs_run_index:
                self.run_index.mark_pending(run_id, task=initial_task)
            write_private_json_file_atomic(Path(canonical_ref), payload)
            # locator 内容稳定（不含逐拍时间戳），心跳不再改写它；list_runs 缓存同时核 canonical 指纹，照样看到新心跳。
            if needs_run_index:
                self.run_index.upsert(after_task)
        if not same_runner_session:
            note_orphan_change(getattr(self.manager, "owner_home_dir", None))
        return True


# LLM: pending 恢复只读取已钉住的框架定位字段；无 locator 的首存不能退回目录发现或靠缺文件猜已经提交。
# 函数用途: 在原 canonical guard 内读取一个精确中断提交，或证明该首存从未发表。
def _pending_canonical_task(service, record, *, observe=None):
    run_id, encoded, was_published = record
    if encoded is None:
        # 旧版本 pending 没有首存定位字段，只允许通过已有 locator 读回；缺失时保持未知。
        if observe is not None:
            locator = service.workspace / validate_opaque_id(run_id, kind="run_id") / "task.json"
            observe(locator)
            content = read_bytes_beneath(locator.parent, (locator.name,), require_dir_fd=_supports_dir_fd())
            if content is None:
                raise FileNotFoundError("pending locator unavailable")
            payload = json.loads(content)
            canonical = canonical_state_path_from_payload(payload)
            if canonical is not None:
                observe(canonical)
        task = service.load(run_id)
        if task.id != run_id:
            raise ValueError("pending canonical identity mismatch")
        return task
    binding = json.loads(encoded)
    if not isinstance(binding, dict) or binding.get("id") != run_id:
        raise ValueError("pending recovery identity unavailable")
    # scope 用于筛选未结候选。恢复仍用原物理定位和创建身份逐字段核对规范记录。
    binding.pop("scope", None)
    canonical = canonical_state_path_from_payload(binding)
    if canonical is None:
        raise ValueError("pending canonical path unavailable")
    if observe is not None:
        observe(canonical)
    retries = 2 if _supports_dir_fd() else 0
    try:
        content = read_bytes_beneath(
            canonical.parent,
            (canonical.name,),
            require_dir_fd=True,
            snapshot_retries=retries,
        )
    except FileNotFoundError:
        content = None
    if content is None:
        if was_published != 0:
            raise FileNotFoundError("published pending canonical state unavailable")
        paths = [service.workspace / run_id / name for name in ("task.json", "run.json")]
        if binding.get("task_dir"):
            paths.extend(Path(binding["task_dir"]) / name for name in ("task.json", "run.json"))
        for path in paths:
            if observe is not None:
                observe(path)
            try:
                path.lstat()
            except FileNotFoundError:
                continue
            raise ValueError("unpublished pending has an existing locator")
        return None
    payload = json.loads(content)
    if not isinstance(payload, dict) or is_agent_state_locator(payload):
        raise ValueError("pending canonical state must be a full task")
    task = service.task_from_payload(payload)
    actual = {"id": task.id, "created_at": task.created_at, "task_dir": task.task_dir,
              "task_workspace_dir": task.task_workspace_dir,
              "agent_run_workspace_dir": task.agent_run_workspace_dir}
    if actual != binding or canonical_state_path_from_payload(actual) != canonical:
        raise ValueError("pending canonical identity changed")
    return task


# LLM: 只补原保存入口的四个 locator，不重写 canonical、业务版本、工作单或其它派生账本。
# 函数用途: 用已验证的 canonical 状态修复失败的定位发表，保持首次提交可按精确 ID 加载。
def _repair_index_locators(service, task):
    for path, locator in _pending_locator_updates(service, task):
        write_private_json_file_atomic(path, locator)


def _pending_locator_updates(service, task, *, observe=None):
    state = build_agent_run_state(task)
    if state.canonical_path is None:
        return  # 可读旧格式 task.json 本身就是 canonical，不强行迁移其物理格式。
    if not state.canonical_path.is_file():
        raise FileNotFoundError("pending canonical state unavailable")
    locator = build_agent_state_locator(task, state)
    directory_id = (_directory_id_for_task(service, task) if observe is None else
                    directory_id_for_opaque(task.id, kind="run_id"))
    paths = [service.workspace / directory_id / name for name in ("task.json", "run.json")]
    if task.task_dir:
        paths.extend(Path(task.task_dir) / name for name in ("task.json", "run.json"))
    for path in dict.fromkeys(paths):
        if observe is not None:
            observe(path)
        if read_json_object_report(path).payload != locator:
            yield path, locator


@contextmanager
def _bounded_canonical_guard(guard_path: Path, *, blocking: bool = True):
    from ....concurrency.retry import retry_remaining_seconds

    remaining = retry_remaining_seconds()
    if not blocking or remaining is None:
        with locked_json_path(guard_path, blocking=blocking):
            yield
    else:
        if remaining <= 0:
            raise BlockingIOError("canonical guard deadline expired")
        with locked_json_path(guard_path, deadline_s=time.monotonic() + remaining):
            yield


# LLM: 只改已存在孩子的生命周期元数据；可选selection在同canonical锁内末核，复用原reader，不构造manager、目录或工作单。
# 函数用途: 在子代理状态锁内更新选定字段，并保留未知字段。
def mutate_existing_subagent_metadata(workspace: Path, run_id: str, reducer: Callable[[SubAgentTask], None], *,
                                      selection=None, blocking: bool = True) -> SubAgentTask:
    note_subagent_created(workspace)
    run_id = validate_opaque_id(run_id, kind="run_id")
    locator_path = Path(workspace) / run_id / "task.json"
    initial = load_subagent_task(workspace, run_id)
    with _bounded_canonical_guard(_canonical_state_guard_path(Path(workspace), initial), blocking=blocking):
        payload = _read_state_payload(locator_path)
        task = task_from_payload(copy.deepcopy(payload))
        if task.id != run_id:
            raise ValueError("existing child identity changed")
        if selection is not None and not existing_subagent_selection_matches(task, selection):
            raise ValueError("existing child selection identity changed")
        before_task = copy.deepcopy(task)
        before = asdict(task)
        reducer(task)
        after = asdict(task)
        allowed = {"capability_requests", "attributes", "status", "failure_type", "blockers",
                   "current_tool", "current_step", "updated_at", "ended_at"}
        changed = {key for key in before if before[key] != after[key]}
        if changed - allowed:
            raise ValueError("existing child metadata reducer changed unrelated fields")
        index = SubagentRunIndex(Path(workspace))
        before_proj = index._prepare_projection(before_task)
        after_proj = index._prepare_projection(task)
        needs_run_index = not (
            index.projection_relevant_matches(before_proj, after_proj)
            and index.has_published_projection(after_proj)
        )
        if changed:
            for key in changed - {"capability_requests"}:
                payload[key] = copy.deepcopy(after[key])
            if "capability_requests" in changed:
                old_requests = {item["id"]: item for item in before["capability_requests"]}
                new_requests = {item["id"]: item for item in after["capability_requests"]}
                if old_requests.keys() != new_requests.keys():
                    raise ValueError("existing child request identity changed")
                for raw in payload["capability_requests"]:
                    old, new = old_requests[raw["id"]], new_requests[raw["id"]]
                    raw.update({key: copy.deepcopy(value) for key, value in new.items() if value != old[key]})
            payload["state_revision"] = max(0, int(payload.get("state_revision") or 0)) + 1
            canonical = _canonical_state_ref_from_payload(payload)
            if not canonical or not Path(canonical).is_file():
                raise FileNotFoundError("existing child canonical state unavailable")
            report = payload.get("latest_status_report")
            payload["latest_status_report"] = {
                **(report if isinstance(report, dict) else {}),
                **asdict(build_status_report(task)),
            }
            note_projection_pending(Path(workspace), run_id, payload["state_revision"], required=True)
            if needs_run_index:
                index.mark_pending(run_id, task=task)
            write_private_json_file_atomic(Path(canonical), payload)
        # 即使上次canonical已经发表而locator写失败，重试仍只补原locator、不重复递增版本。
        for path in dict.fromkeys((locator_path, locator_path.with_name("run.json"),
                                   Path(task.task_dir) / "task.json", Path(task.task_dir) / "run.json")):
            report = read_json_object_report(path)
            if report.load_error is not None or not report.payload:
                raise OSError("existing child locator unavailable")
            locator = report.payload
            if is_agent_state_locator(locator):
                updated = dict(locator, status_mirror=task.status)
                updated.pop("updated_at", None)
                if updated != locator:
                    write_private_json_file_atomic(path, updated)
        final_task = task_from_payload(payload)
        if needs_run_index:
            index.upsert(final_task)
    # 处理 canonical 已提交、上次止于 locator 或索引的重试。本次 reducer 即使无改动，原版本仍须交给重放。
    if changed or projection_pending_noted(Path(workspace), run_id, final_task.state_revision):
        key = Path(workspace).absolute()
        with _RUN_INDEX_MAINTENANCE_LOCK:
            services = _PROJECTION_REPLAY_SERVICES.get(key)
            service = _PROJECTION_REPLAY_ACTIVE.get(key)
            if service is None and services is not None:
                service = next(iter(services.values()), None)
        if service is not None:
            _request_projection_replay(service)
    return final_task


# LLM: 只投影canonical中不随grant/终态变化的原前缀身份；不从时间截止或现在的OPEN集合猜过去，不写盘或签权限。
# 函数用途: 用前缀长度和摘要固定原申请库存，追加申请不会改变这份边界。
def existing_subagent_selection_metadata(task, *, request_count=None):
    count = len(task.capability_requests) if request_count is None else request_count
    if type(count) is not int or not 0 <= count <= len(task.capability_requests):
        raise ValueError("existing child request prefix unavailable")
    prefix = [(r.id, r.from_run_id, r.created_at) for r in task.capability_requests[:count]]
    if len({r[0] for r in prefix}) != count or any(not r[0] or r[1] != task.id for r in prefix):
        raise ValueError("existing child request prefix identity unavailable")
    return {"run_id": task.id, "owner_id": task.owner, "parent_task_id": task.parent_id,
            "created_at": task.created_at,
            "runtime_authority": copy.deepcopy(task.attributes.get("runtime_authority")),
            "request_count": count,
            "request_prefix_sha256": hashlib.sha256(json.dumps(prefix, ensure_ascii=False,
                sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()}


# LLM: 版本可单调前进，身份和原前缀不可换；同检查供选择、锁内写和canonical读回复用，坏值不当空集合。
# 函数用途: 确认现在读到的还是边界内的同一个孩子和原来的申请。
def existing_subagent_selection_matches(task, selection):
    expected = {key: value for key, value in selection.items() if key not in {"state_revision", "open_indices"}}
    return (type(selection.get("state_revision")) is int
            and task.state_revision >= selection["state_revision"]
            and existing_subagent_selection_metadata(task, request_count=selection["request_count"]) == expected)


def _canonical_state_guard_path(workspace: Path, task: SubAgentTask) -> Path:
    # Lock metadata belongs to the system locator plane, not the model-visible
    # task workspace where artifact scans or the runner could mistake it for work.
    # task.id 是 run_id，拼进路径前必须过拒绝式校验（fail-closed：数据损坏
    # 时拒绝写盘而不是把锁文件写到任意目录）。
    run_id = str(getattr(task, "id", "") or "").strip()
    if run_id:
        run_id = validate_opaque_id(run_id, kind="run_id")
        return workspace / run_id / ".canonical_state.guard"
    task_dir = str(getattr(task, "task_dir", "") or "").strip()
    return workspace / (Path(task_dir).name if task_dir else "unknown-run") / ".canonical_state.guard"


# 一次 canonical 提交留给 guard 外发表的派生投影输入；task 为本次提交后的内存对象，发表前无人再改。
@dataclass(frozen=True)
class _ProjectionPublication:
    task: SubAgentTask
    task_dir: Path
    owner_projection: dict[str, Any]
    key: str
    workspace_sync: Callable[[Any, SubAgentTask], None] | None = None


@dataclass(frozen=True)
class InitialRunFiles:
    pending: Path
    locator_stage: Path
    locator_dir: Path
    publication: _ProjectionPublication
    identity: RunCreationIdentity | None

    @contextmanager
    def publish(self):
        # 两个旧读口各有一个目录。先放完整运行目录，最后一次 rename 才让按 ID 的读者看到它。
        # 项目代次的目录同步同样覆盖 locator_dir。这里仅需同步运行目录的父级。
        with ExitStack() as undo:
            directory = self.publication.task_dir
            (self.pending / "run").rename(directory)
            undo.callback(directory.rename, self.pending / "run")
            _sync_parent_directory(directory)
            self.locator_stage.rename(self.locator_dir)
            undo.callback(self.locator_dir.rename, self.locator_stage)
            yield
            undo.pop_all()


def stage_initial_run(service: SubAgentPersistenceService, task: SubAgentTask, stack: ExitStack,
                      identity: RunCreationIdentity | None) -> InitialRunFiles:
    from ....memory_archive.task_workspace import stage_agent_run_workspace
    from ...manager_work_orders import ensure_work_order_documents, ensure_work_order_inputs

    if service.read_only:
        raise PermissionError("read-only subagent persistence")
    note_subagent_created(service.workspace)
    _advance_task_revision(service, task, None, True, None)
    pending, manifest = stage_agent_run_workspace(service.workspace, task, stack)
    directory = pending / "run"
    prepare_workspace_fields(service.workspace, task)
    _prepare_task_metadata(task)
    target = staged_work_order_paths(service.workspace, task, directory)
    ensure_work_order_inputs(target)
    ensure_work_order_documents(target, published=task)
    _write_work_order_state(task, target)
    state = _full_task_state(task)
    write_agent_run_state(replace(state, canonical_path=directory / state.canonical_path.name))
    locator = build_agent_state_locator(task, state)
    # locator 与 run 不一定同卷；独占外层目录中不放正式 locator，旧索引枚举也不会当作发布。
    ensure_private_dir(service.workspace)
    locator_stage = Path(stack.enter_context(TemporaryDirectory(dir=service.workspace, prefix=".pending-"))) / "locator"
    for folder in (directory, locator_stage):
        for name in ("task.json", "run.json"):
            write_private_json_file_atomic(folder / name, locator)
    key = directory_id_for_opaque(task.id, kind="run_id")
    publication = _ProjectionPublication(task, Path(task.task_dir), build_owner_agent_projection(task, state),
                                         key, partial(_merge_prepared_workspace, manifest))
    return InitialRunFiles(pending, locator_stage, service.workspace / key, publication, identity)


def _merge_prepared_workspace(manifest, manager, task):
    from ....memory_archive.task_workspace import ensure_subagent_task_workspace

    ensure_subagent_task_workspace(manager.workspace, task, prepared_manifest=manifest)


def _finish_initial_publication(service, task, initial):
    from ...capability_updates import observe_capability_updates

    publication = initial.publication
    # pending 已在目录可见前登记。若提交后进程退出，原 recover_pending_run_index 可从规范记录补全索引。
    with _rearm_replay_on_commit_failure(service) as attempt, locked_json_path(
        _canonical_state_guard_path(service.workspace, task)
    ):
        attempt.committing = True
        if service.run_index.pending_record(task.id) is None:
            # 目录出现后已有更新者完成后继版本，不得以首版覆盖。
            return
        note_projection_pending(service.workspace, publication.key, task.state_revision)
        service.run_index.upsert(task)
        _remember_commit_attempt(service, task)
        observe_capability_updates(service.manager, task)

    _publish_or_defer_task_projections(service, publication, propagate_failure=True)


@dataclass
class _CreationProjectionBatch:
    pending: list[_ProjectionPublication | str] = field(default_factory=list)
    replay_requested: bool = False
    known_pending: bool = False


def _creation_projection_batch(service: SubAgentPersistenceService) -> _CreationProjectionBatch | None:
    batch = getattr(service._creation_projections, "batch", None)
    if batch is not None:
        return batch
    if not holds_any_creation_guard():
        return None

    batch = _CreationProjectionBatch()

    def flush(primary_failure: BaseException | None) -> None:
        del service._creation_projections.batch
        # 已提交版本的投影是收尾义务；恢复原取消信号后再决定是否启动。
        with bind_cancellation_token(None):
            _flush_creation_projections(service, batch, primary_failure)

    if not defer_until_creation_guards_exit(flush):
        return None
    service._creation_projections.batch = batch
    return batch


def _publish_or_defer_task_projections(
    service: SubAgentPersistenceService, publication: _ProjectionPublication, *, propagate_failure: bool,
) -> None:
    batch = _creation_projection_batch(service)
    if batch is None:
        _publish_task_projections(service, publication)
        return
    if not propagate_failure:
        # 冻结后的变更只按已提交的 run_id 重建，不复制可能继续变化的任务正文。
        batch.pending.append(publication.key)
        return
    # 同批后续写入可能修改 task；发表必须对应当时已经提交的版本。
    snapshot = _ProjectionPublication(
        copy.deepcopy(publication.task), publication.task_dir, publication.owner_projection, publication.key,
        publication.workspace_sync,
    )
    batch.pending.append(snapshot)


def _request_projection_replay(service: SubAgentPersistenceService) -> None:
    service._rearm_projection_replay()
    batch = _creation_projection_batch(service)
    if batch is not None:
        batch.replay_requested = True
        batch.known_pending = True
    else:
        service._ensure_projection_replay(known_pending=True)


def _flush_creation_projections(
    service: SubAgentPersistenceService,
    batch: _CreationProjectionBatch,
    primary_failure: BaseException | None,
) -> None:
    projection_failure = None
    retry_replay = batch.replay_requested
    for publication in batch.pending:
        propagate_failure = isinstance(publication, _ProjectionPublication)
        try:
            if propagate_failure:
                _publish_task_projections(service, publication)
            elif not try_publish_pending_projection(service.manager, publication):
                # 旧版仍在发表时保留原登记，冻结清单不能等它释放才交给进程清理。
                service._rearm_projection_replay()
                batch.known_pending = True
                retry_replay = True
        except Exception as exc:
            # 取消已交还冻结清单，派生视图故障不能阻断清单驱动的进程清理。
            if propagate_failure and projection_failure is None:
                projection_failure = exc
            logging.getLogger(__name__).warning("subagent projection publication deferred to replay", exc_info=True)
            service._rearm_projection_replay()
            retry_replay = True
    if retry_replay:
        try:
            if batch.known_pending:
                service._ensure_projection_replay(known_pending=True)
            else:
                service._ensure_projection_replay()
        except Exception:  # noqa: BLE001 - 保留已提交版本的登记，由下一次入口重放。
            service._rearm_projection_replay()
            logging.getLogger(__name__).warning("subagent projection replay not scheduled", exc_info=True)
    if projection_failure is not None:
        if primary_failure is None:
            raise projection_failure
        primary_failure.add_note(f"子代理派生投影延后重放（{type(projection_failure).__name__}）")


# LLM: 原canonical guard内的唯一提交尾部，同时按精确启动/结算边沿更新恢复计数；重复保存不重复计数。
# full-state save and typed mutate: it increments the host revision once, preserves hierarchy and
# takeover projections, sanitizes locks and writes canonical state plus run_index inside the guard;
# the caller publishes the returned derived projections after releasing the guard.
# 函数用途: 在已持有权威锁时完成一次子代理状态提交并统一递增版本，返回待 guard 外发表的派生投影。
def _persist_task_inside_guard(
    service: SubAgentPersistenceService,
    task: SubAgentTask,
    *,
    previous: SubAgentTask | None,
    preserve_child_links: bool,
    defer_projection: bool,
    prefetched: tuple | None = None,
) -> _ProjectionPublication:
    from ....io.sqlite_scope import sqlite_connection_reuse

    # S3-10f：子代理派工线程没有连接作用域，一次提交里本库的索引日志、控制面投影与任务注册每次读写各开一条连接；
    #   提交在权威锁内、不等模型或工具，整次提交共用连接（已有自有作用域时并入），返回前作用域关闭。
    with sqlite_connection_reuse():
        return _commit_task_inside_guard(service, task, previous=previous, preserve_child_links=preserve_child_links,
                                         prefetched=prefetched, defer_projection=defer_projection)


# LLM: 进入 guard 内写入阶段后（canonical 与待发表登记可能已写入），到发表之前逃出的任何异常（含 guard 释放）都
#   重新武装本服务的登记检查，由下一次提交/准备入口重放；写入阶段之前的冲突与归约异常不写登记，不触发。
#   guard 由调用方在同一 with 语句内直接取放，持锁归因仍记在 save/mutate 调用点。
# 函数用途: 包住一次提交的 guard 区段，写入阶段失败时重新武装派生投影重放检查。
@contextmanager
def _rearm_replay_on_commit_failure(service: SubAgentPersistenceService):
    attempt = SimpleNamespace(committing=False)
    try:
        yield attempt
    except BaseException:
        if attempt.committing:
            service._rearm_projection_replay()
        raise


# LLM: 派生投影（人读文件、owner 投影、跨 owner 共享全局索引追加、LocalStore 与台账）可由 canonical 重建，
#   在释放 canonical guard 后发表：跨 owner 的 global_index 锁与 SQLite 投影不再拉长 guard 持有。
#   发表按 state_revision 栅栏并撤销本次待发表登记；与原先一样在本调用返回前完成。派生投影同步自身的异常照旧抛给
#   调用方（登记保留并重新武装）；栅栏簿记的 I/O 失败与安排重放失败不抛：canonical 已提交，只记日志并重新武装，
#   由重放补发表，避免调用方重试把非幂等归约再提交一次。必需步骤失败（水位未前进、登记保留）同样只记日志并重新武装，
#   由随后安排的重放重试该版本。
# 函数用途: 在 canonical guard 之外发表一次提交的派生投影，并安排一次遗留登记的重放检查。
def _publish_task_projections(service: SubAgentPersistenceService, publication: _ProjectionPublication) -> None:
    from ....io.sqlite_scope import sqlite_connection_reuse

    try:
        with sqlite_connection_reuse():
            records = publish_derived_projections(
                service.manager, publication.task, publication.task_dir, publication.owner_projection,
                workspace=service.workspace, key=publication.key, workspace_sync=publication.workspace_sync,
            )
    except ProjectionFenceUnavailable as exc:
        logging.getLogger(__name__).warning("subagent projection publication deferred to replay: %s", exc)
        service._rearm_projection_replay()
        return
    except BaseException:
        service._rearm_projection_replay()
        raise
    failed = failed_projection_steps(records)
    if failed:
        logging.getLogger(__name__).warning(
            "subagent projection steps failed, publication deferred to replay: %s", ", ".join(failed))
        service._rearm_projection_replay()
    service._ensure_projection_replay()


# 函数用途: _persist_task_inside_guard 的本体：读旧版本、递增版本、写入 canonical 与 run_index。
def _commit_task_inside_guard(
    service: SubAgentPersistenceService,
    task: SubAgentTask,
    *,
    previous: SubAgentTask | None,
    preserve_child_links: bool,
    defer_projection: bool,
    prefetched: tuple | None = None,
) -> _ProjectionPublication:
    _advance_task_revision(service, task, previous, preserve_child_links, prefetched)
    publication = _prepare_and_write_state(service, task, previous=previous, defer_projection=defer_projection)
    _remember_commit_attempt(service, task)
    return publication


def _advance_task_revision(service, task, previous, preserve_child_links, prefetched):
    previous_locked = list(previous.locked_files or []) if previous is not None else None
    if preserve_child_links and previous is not None:
        task.child_ids = _unique_strings([*previous.child_ids, *task.child_ids])
        _merge_existing_takeover_state(previous, task)
    now = time.time()
    sanitize_self_locked_delivery_targets(task, now)
    record_locked_files_change(task, previous_locked, now)
    existing_revision = int(previous.state_revision or 0) if previous is not None else 0
    _update_recovery_counters(task, previous, service.manager, prefetched)
    from ...capability_updates import capability_authority_fields
    prior_capability_revision = previous.capability_revision if previous is not None else 0
    authority_changed = previous is None or capability_authority_fields(previous) != capability_authority_fields(task)
    task.capability_revision = prior_capability_revision + int(authority_changed)
    task.state_revision = max(existing_revision, int(task.state_revision or 0)) + 1


# 函数用途: 记下本服务最近一次提交的执行轮字段，供下一次 save 在 guard 外预判起止边沿；超上限按先进先出淘汰。
def _remember_commit_attempt(service: SubAgentPersistenceService, task: SubAgentTask) -> None:
    entry = (int(task.state_revision or 0), str(task.runner_active_attempt_id or ""),
             max(0, int(task.runner_attempts or 0)))
    with service._run_cache_lock:
        memo = service._commit_attempt_memo
        if task.id not in memo and len(memo) >= service._MAX_RUN_CACHE_ENTRIES:
            memo.pop(next(iter(memo)), None)
        memo[task.id] = entry


# 函数用途: 产物进展指纹的输入身份：任务工作区与去重排序后的产物引用。
def _progress_fingerprint_key(task: SubAgentTask) -> tuple[str, tuple]:
    return str(task.task_workspace_dir or ""), tuple(sorted(set(task.artifact_refs or [])))


# LLM: 只有本服务上次提交的版本正是调用方任务所基于的版本时，guard 外才能判定本次是否跨越执行轮起止边沿；
#   判定命中才预先读取产物（最多 16 件/1 MiB），其余保存不做任何额外读取。guard 内仍按锁内 previous 重判，
#   产物引用集合或工作区若在锁内合并时变化则在锁内重算，结果与原先锁内计算同口径。
# 函数用途: 在取 canonical guard 之前为执行轮起止提交预取产物进展指纹，无法预判时返回 None。
def _prefetched_progress_fingerprint(service: SubAgentPersistenceService, task: SubAgentTask) -> tuple | None:
    with service._run_cache_lock:
        memo = service._commit_attempt_memo.get(task.id)
    if memo is None or memo[0] != int(task.state_revision or 0):
        return None
    _revision, attempt_id, attempts = memo
    starting = bool(task.runner_active_attempt_id) and task.runner_active_attempt_id != attempt_id
    settling = max(0, int(task.runner_attempts or 0)) - attempts == 1
    if not (starting or settling):
        return None
    return _progress_fingerprint_key(task), _recovery_progress_fingerprint(task)


# 函数用途: 预取指纹的输入身份与锁内任务一致时复用，否则在锁内按原方式重算。
def _progress_fingerprint(task: SubAgentTask, prefetched: tuple | None) -> dict[str, str | None] | None:
    if prefetched is not None and prefetched[0] == _progress_fingerprint_key(task):
        return prefetched[1]
    return _recovery_progress_fingerprint(task)


# LLM: 最多16件/1MiB，nofollow限定任务域；返回逐路径内容指纹/缺失null，异常或超预算返回None，不把部分集合当进展。
# 函数用途: 用真实产物字节版本生成宿主进展证据，防止仅改进度文字解除熔断。
def _recovery_progress_fingerprint(task: SubAgentTask) -> dict[str, str | None] | None:
    root_text = str(task.task_workspace_dir or "")
    if not root_text:
        return None
    root = Path(root_text)
    rows = {}
    remaining = 1024 * 1024
    refs = sorted(set(task.artifact_refs or []))
    if len(refs) > 16:
        return None
    for raw in refs:
        if remaining <= 0:
            return None
        try:
            path = Path(raw)
            relative = path.relative_to(root) if path.is_absolute() else path
            content = read_bytes_beneath(root, relative.parts, max_bytes=min(256 * 1024, remaining), require_dir_fd=True)
            if content is None:
                rows[str(relative)] = None
                continue
            rows[str(relative)] = hashlib.sha256(content).hexdigest()
            remaining -= len(content)
        except (OSError, ValueError, TypeError):
            return None
    return rows


# LLM: 原提交门消费统一校验快照；BLOCKED同样扣失败预算；未知观察单独可见，不制造进展或无进展证据。
# 函数用途: 从真实attempt开始/收口边沿维护失败重试与无进展次数，保留原审计attempt和CAS。
def _update_recovery_counters(task: SubAgentTask, previous: SubAgentTask | None, manager: Any,
                              prefetched: tuple | None = None) -> None:
    source = previous if previous is not None else task
    old_attempts = max(0, int(previous.runner_attempts or 0)) if previous is not None else 0
    current_attempts = max(0, int(task.runner_attempts or 0))
    counters = recovery_counters(source)
    previous_extra = getattr(previous, "_extra_fields", {}) if previous is not None else {}
    extra = dict(getattr(task, "_extra_fields", {}))
    safe_resume = previous_extra.get("recovery_safe_resume") is True
    if previous is not None:
        failure = str(previous.failure_type or "")
        if task.runner_active_attempt_id and task.runner_active_attempt_id != previous.runner_active_attempt_id:
            extra["recovery_progress_baseline"] = _progress_fingerprint(task, prefetched)
            extra["recovery_progress_baseline_attempt_id"] = task.runner_active_attempt_id
        starting = (bool(task.runner_active_attempt_id) and not previous.runner_active_attempt_id
                    and task_status_in(previous.status, SUBAGENT_RETRYABLE_FAILURE_STATUSES))
        if starting and failure in RETRYABLE_RUNNER_FAILURE_TYPES:
            key = "provider_retry_count" if failure in PROVIDER_SUPPLY_FAILURE_TYPES else "failure_retry_count"
            counters[key] += 1
        settled = current_attempts - old_attempts
        if settled == 1:
            fingerprint = _progress_fingerprint(task, prefetched)
            baseline = previous_extra.get("recovery_progress_baseline")
            # 引用集合变化只能标未知；同一集合内产物消失也不是正向内容推进。
            observed = (isinstance(fingerprint, dict) and isinstance(baseline, dict)
                        and fingerprint.keys() == baseline.keys()
                        and all(value is None or (isinstance(value, str) and len(value) == 64
                                and all(char in "0123456789abcdef" for char in value)) for value in baseline.values())
                        and previous_extra.get("recovery_progress_baseline_attempt_id") == previous.runner_active_attempt_id)
            advanced = observed and any(value is not None and value != baseline[path]
                                        for path, value in fingerprint.items())
            if advanced:
                counters["no_progress_count"] = 0
            elif (observed and task.failure_type in RETRYABLE_RUNNER_FAILURE_TYPES
                  and task.failure_type not in PROVIDER_SUPPLY_FAILURE_TYPES
                  and task_status_in(task.status, SUBAGENT_RETRYABLE_FAILURE_STATUSES)):
                counters["no_progress_count"] += 1
            if not observed:
                counters["no_progress_unknown_count"] += 1
            safe_resume = False
            if task.failure_type == FailureType.HOST_SHUTDOWN_INTERRUPTED.value and previous.runner_active_attempt_id:
                from ....runtime_db.executor_liveness import exited_attempt_facts

                facts = exited_attempt_facts(getattr(manager, "runtime_db", None), task.id, previous.runner_active_attempt_id)
                safe_resume = bool(facts and facts.get("host_shutdown") is True and facts.get("uncertain_effects") is False)
        elif settled > 1:
            counters["recovery_history_unknown_count"] += settled
            safe_resume = False
        if starting:
            safe_resume = False
    extra.update(counters)
    extra["recovery_safe_resume"] = safe_resume
    task._extra_fields = extra


def _canonical_state_ref_from_payload(payload: dict[str, Any]) -> str:
    # 3.txt B.6：canonical_ref 由框架重算（agent_run_workspace_dir + 域内检查，
    # 锚 = 同 payload 的 task_workspace_dir），不信任 payload 自报的
    # canonical_state_ref 字符串。
    canonical = canonical_state_path_from_payload(payload)
    return str(canonical) if canonical else ""


def _merge_runner_session_payload(
    payload: dict[str, Any],
    session: dict[str, object],
    *,
    now: float,
) -> None:
    attrs_value = payload.get("attributes")
    attrs = dict(attrs_value) if isinstance(attrs_value, dict) else {}
    history_value = attrs.get("runner_session_history")
    history = list(history_value) if isinstance(history_value, list) else []
    previous = attrs.get("runner_session")
    if (
        isinstance(previous, dict)
        and previous.get("session_id") != session.get("session_id")
        and not any(
            isinstance(item, dict) and item.get("session_id") == previous.get("session_id")
            for item in history
        )
    ):
        history.append(previous)
    attrs["runner_session"] = dict(session)
    attrs["runner_session_history"] = history[-10:]
    payload["attributes"] = attrs
    payload["heartbeat_at"] = now
    payload["updated_at"] = now


# LLM: 精确 attempt 和 canonical 终态共同约束心跳；正常结束只允许原 session 收尾，旧轮不能覆盖新轮。
#   B5B：同一 session 已终态后再来的非终态写入一律作废（终态单调）。
# 函数用途: 拒绝停止或换代后的旧会话更新，同时保留正常完成回执。
def _runner_session_write_is_stale(
    payload: dict[str, Any],
    session: dict[str, object],
) -> bool:
    expected = str(session.get("attempt_id") or "")
    current = str(payload.get("runner_active_attempt_id") or "")
    previous = (payload.get("attributes") or {}).get("runner_session") or {}
    if expected and expected != current:
        if (current or session.get("status") not in {"completed", "failed"}
                or previous.get("session_id") != session.get("session_id")):
            return True
    # B5B：同一会话（session_id 相同）已落 completed/failed 后，迟到的非终态写入（stop 超时后才提交的在途心跳）
    #   不能把它改回 running、抹掉结束时刻；会话不会重启，同一 session_id 的终态就是它的最终态。
    if (isinstance(previous, dict) and session.get("session_id")
            and previous.get("session_id") == session.get("session_id")
            and str(previous.get("status") or "").strip().lower() in {"completed", "failed"}
            and str(session.get("status") or "").strip().lower() not in {"completed", "failed"}):
        return True
    task_status = str(payload.get("status") or "").strip().upper()
    if task_status not in SUBAGENT_RECOVERY_CLOSED_STATUSES:
        return False
    session_status = str(session.get("status") or "").strip().lower()
    if task_status == TaskStatus.CANCELLED.value and session_status in {'completed', 'failed'}:
        from ...runner_session_liveness import cancelled_runner_accepts_exit

        if cancelled_runner_accepts_exit(payload, session):
            return False
    return not (
        task_status == TaskStatus.DONE.value
        and session_status == "completed"
    )


def _directory_id_for_task(service: SubAgentPersistenceService, task: SubAgentTask) -> str:
    """G1（3.txt B.3）：task.id（opaque）→ 框架目录 ID。

    有权威库（manager.runtime_db）→ 走 id_path_mapping 映射（查表→无则
    登记，首次登记即固定、重复幂等）；无库（纯投影环境）→ 退化本地校验，
    结果与 DB 登记值一致（directory_id 即 validate 后的安全路径段）。
    """
    db = getattr(getattr(service, "manager", None), "runtime_db", None)
    if db is not None:
        return db.directory_id_for(task.id, kind="run_id")
    return directory_id_for_opaque(task.id, kind="run_id")


def _write_private_locator_if_changed(path: Path, locator_payload: dict[str, Any]) -> None:
    # 心跳与进度保存时 locator 内容几乎不变，先无随访安全核对同字节等价再决定是否重落盘 fsync。
    try:
        raw = read_bytes_beneath(path.parent, (path.name,), max_bytes=65536)
        if raw is not None and json.loads(raw) == locator_payload:
            return
    except (OSError, ValueError, TypeError):
        pass
    write_private_json_file_atomic(path, locator_payload)


def _run_index_write_needed(
    run_index: SubagentRunIndex,
    previous: SubAgentTask | None,
    task: SubAgentTask,
) -> bool:
    if previous is None:
        return True
    after_proj = run_index._prepare_projection(task)
    before_proj = run_index._prepare_projection(previous)
    if not run_index.projection_relevant_matches(before_proj, after_proj):
        return True
    return not run_index.has_published_projection(after_proj)


# LLM: 详细状态只写原canonical；未来字段仅补充已知schema之外的键，不允许覆盖权限或身份字段。
# 函数用途: 沿原事务准备并保存完整状态、未知字段及派生定位记录。
def _prepare_and_write_state(
    service: SubAgentPersistenceService,
    task: SubAgentTask,
    *,
    previous: SubAgentTask | None,
    defer_projection: bool,
) -> _ProjectionPublication:
    from ...manager_work_orders import ensure_work_order_inputs

    # 已有规范位置的提交先保全控制事实。工作区及镜像随原投影水位，不能由迟到的旧版覆盖新版。
    workspace_sync = None
    if previous is not None and previous.agent_run_workspace_dir and (
        holds_any_creation_guard() or projection_pending_noted(service.workspace, task.id, previous.state_revision)
    ):
        prepare_workspace_fields(service.workspace, task)
        if task.agent_run_workspace_dir == previous.agent_run_workspace_dir:
            workspace_sync = sync_committed_workspace
    if workspace_sync is None:
        sync_task_workspace_fields(service.workspace, task)
        ensure_work_order_inputs(task)
    _prepare_task_metadata(task)
    if workspace_sync is None:
        _write_work_order_state(task, task)
    state = _full_task_state(task)
    needs_run_index = _run_index_write_needed(service.run_index, previous, task)
    require_marker = defer_projection or workspace_sync is not None
    if state.canonical_path is not None and require_marker:
        note_projection_pending(service.workspace, task.id, task.state_revision, required=True)
    if needs_run_index:
        service.run_index.mark_pending(task.id, task=task)
    write_agent_run_state(state)
    # canonical 已落盘；即使后续 locator 或读投影发表失败，监督也会看到 pending。
    if (needs_run_index or previous is None or previous.failure_type != task.failure_type
            or previous.runner_active_attempt_id != task.runner_active_attempt_id):
        note_orphan_change(service.manager.owner_home_dir)
    if state.canonical_path is not None and not require_marker:
        note_projection_pending(service.workspace, _canonical_state_guard_path(service.workspace, task).parent.name,
                                task.state_revision)
    if workspace_sync is None:
        _write_task_locators(service, task, state)
    if needs_run_index:
        service.run_index.upsert(task)
    from ...capability_updates import observe_capability_updates
    observe_capability_updates(service.manager, task)
    key = _canonical_state_guard_path(service.workspace, task).parent.name
    return _ProjectionPublication(task, Path(task.task_dir), build_owner_agent_projection(task, state),
                                  key, workspace_sync)


def sync_committed_workspace(manager, task):
    from ...manager_work_orders import ensure_work_order_inputs

    sync_task_workspace_fields(manager.workspace, task)
    ensure_work_order_inputs(task)
    _write_work_order_state(task, task)
    _write_task_locators(manager.persistence, task, build_agent_run_state(task))


def _prepare_task_metadata(task):
    task.updated_at = task.updated_at or time.time()
    if task.checkpoint_json:
        task.checkpoint_ref = task.checkpoint_json
    _refresh_system_tree_snapshot(task)
    task.latest_status_report = build_status_report(task)
    refresh_failure_handoff(task)
    _set_canonical_state_ref(task)


def _write_work_order_state(task, target):
    output_report = (
        read_json_object_report(
            Path(target.output_json),
            parse_nested_string=True,
            context="subagent.persistence.output_json",
        )
        if target.output_json
        else None
    )
    output_payload = output_report.payload if output_report else {}
    checkpoint_artifacts = build_checkpoint_artifact_payloads(task, output_payload)
    if output_report and output_report.load_error:
        append_checkpoint_load_error(checkpoint_artifacts, output_report.load_error)
    if output_report and output_report.load_error:
        append_agent_run_checkpoint_load_error(task, output_report.load_error)
    write_inheritance_manifest(target)
    write_failure_handoff(target)
    write_checkpoint_output_files(task, checkpoint_artifacts, target=target)


def _full_task_state(task):
    state = build_agent_run_state(task)
    # 未识别的未来字段只允许补空位，绝不能覆盖当前模型身份、权限及生命周期字段。
    extra = getattr(task, "_extra_fields", {})
    if extra:
        state.payload.update(copy.deepcopy({key: value for key, value in extra.items() if key not in state.payload}))
    return state


def _write_task_locators(service, task, state):
    task_dir = Path(task.task_dir)
    locator_payload = build_agent_state_locator(task, state)
    locator_dir = service.workspace / _directory_id_for_task(service, task)
    # locator 目录缺失时由首次私有写按 0700 建；已存在的目录一律不动；同目录路径去重且未变更时跳过冗余 fsync。
    for target_path in dict.fromkeys((
        locator_dir / "task.json",
        locator_dir / "run.json",
        task_dir / "task.json",
        task_dir / "run.json",
    )):
        _write_private_locator_if_changed(target_path, locator_payload)


def _set_canonical_state_ref(task: SubAgentTask) -> None:
    task.attributes = dict(getattr(task, "attributes", {}) or {})
    if task.agent_run_workspace_dir:
        task.attributes["canonical_state_ref"] = str(
            Path(task.agent_run_workspace_dir) / "canonical_state.json"
        )


def _read_state_payload(path: Path, workspace: Path | None = None) -> dict[str, Any]:
    # workspace 提供时 canonical ref 跳转强制域内（本 service 读写路径）；缺省
    # 宽松模式留给只读投影调用方。
    return read_agent_state_payload(path, workspace=workspace)


def build_status_report(task: SubAgentTask) -> StatusReport:
    previous = task.latest_status_report if isinstance(task.latest_status_report, StatusReport) else StatusReport()
    progress = max(0.0, min(1.0, _safe_float(task.progress)))
    return StatusReport(
        run_id=task.id,
        version=max(0, int(previous.version or 0)) + 1,
        state=task.status,
        progress=progress,
        current_step=task.current_step or task.status,
        summary_delta=_summary_delta(task),
        budget_used=dict(task.budget_used or {}),
        artifact_refs=list(dict.fromkeys(task.artifact_refs)),
        evidence_refs=list(dict.fromkeys(task.evidence_refs)),
        blockers=list(dict.fromkeys(task.blockers)),
        checkpoint_ref=task.checkpoint_ref,
        next_recommended_action=(task.blockers[0] if task.blockers else ""),
        updated_at=task.updated_at or task.heartbeat_at or task.created_at,
    )


def normalize_runtime_identity(value: object) -> RuntimeIdentity:
    if isinstance(value, RuntimeIdentity):
        return value
    if not isinstance(value, dict):
        return RuntimeIdentity()
    payload = {key: value[key] for key in _field_names(RuntimeIdentity) if key in value}
    return RuntimeIdentity(**payload)


def normalize_security_signal(value: object) -> SecuritySignal:
    if isinstance(value, SecuritySignal):
        return value
    if not isinstance(value, dict):
        return SecuritySignal()
    payload = {key: value[key] for key in _field_names(SecuritySignal) if key in value}
    for key in ("evidence_refs", "artifact_refs"):
        payload[key] = sequence_strings(payload.get(key))
    payload["created_at"] = _safe_float(payload.get("created_at"))
    return SecuritySignal(**payload)


def normalize_inheritance_manifest(value: object) -> InheritanceManifest:
    if isinstance(value, InheritanceManifest):
        return value
    if not isinstance(value, dict):
        return InheritanceManifest()
    payload = {key: value[key] for key in _field_names(InheritanceManifest) if key in value}
    for key in ("inherited", "overridden", "dropped", "policy"):
        payload[key] = _dict_value(payload.get(key))
    payload["created_at"] = _safe_float(payload.get("created_at"))
    return InheritanceManifest(**payload)


def write_inheritance_manifest(task: SubAgentTask) -> None:
    if not task.inheritance_manifest_json:
        return
    write_private_text_file_atomic_unlocked(
        Path(task.inheritance_manifest_json), json.dumps(asdict(task.inheritance_manifest), ensure_ascii=False, indent=2),
    )


def normalize_failure_handoff(value: object) -> FailureHandoff:
    if isinstance(value, FailureHandoff):
        return value
    if not isinstance(value, dict):
        return FailureHandoff()
    payload = {key: value[key] for key in _field_names(FailureHandoff) if key in value}
    for key in ("artifact_refs", "evidence_refs", "avoid_next_time"):
        payload[key] = sequence_strings(payload.get(key), allow_scalar=True)
    payload["error_details"] = _dict_value(payload.get("error_details"))
    payload["created_at"] = _safe_float(payload.get("created_at"))
    return FailureHandoff(**payload)


def refresh_failure_handoff(task: SubAgentTask) -> FailureHandoff:
    if not should_write_failure_handoff(task):
        task.error_code = ""
        task.error_details = {}
        task.failure_handoff = FailureHandoff()
        return task.failure_handoff
    task.failure_handoff = FailureHandoff(
        run_id=task.id,
        status=task.status,
        failure_type=task.failure_type or failure_type_from_task_status(task.status),
        risk_level=_failure_handoff_risk_level(task),
        warning=(task.runner_last_error if task.error_code else task.latest_summary) or _default_failure_warning(task),
        last_safe_checkpoint_ref=task.checkpoint_json or task.checkpoint_ref,
        artifact_refs=list(dict.fromkeys(task.artifact_refs)),
        evidence_refs=list(dict.fromkeys(task.evidence_refs)),
        avoid_next_time=_avoid_next_time(task),
        recommended_next_action=_recommended_next_action(task),
        auto_rescue=False,
        created_at=task.updated_at or task.heartbeat_at or task.created_at or time.time(),
        error_code=task.error_code,
        error_details=dict(task.error_details),
    )
    return task.failure_handoff


def should_write_failure_handoff(task: SubAgentTask) -> bool:
    return task_has_failure_status(task) or bool(task.failure_type)


def _failure_handoff_risk_level(task: SubAgentTask) -> str:
    if task.failure_type in _HIGH_RISK_FAILURE_TYPES:
        return "high"
    if task_status_in(task.status, SUBAGENT_FAILED_RESULT_STATUSES):
        return "high"
    if task_has_status(task, TaskStatus.BLOCKED):
        return "medium"
    return "low"


def _default_failure_warning(task: SubAgentTask) -> str:
    if task.failure_type in _HIGH_RISK_FAILURE_TYPES:
        return "黑盒或工具输出存在撑爆上下文风险，已停止继续展开。"
    return "子代理未能正常完成，后续接管前请先读取 checkpoint 和 evidence refs。"


def _avoid_next_time(task: SubAgentTask) -> list[str]:
    avoid = ["不要机械重试同一工具调用；先读取 checkpoint、artifact manifest 和失败交接记录。"]
    if task.failure_type in _HIGH_RISK_FAILURE_TYPES:
        avoid.append("不要把黑盒大输出直接塞回 prompt；先外置文件，再读取摘要或切片。")
    avoid.extend(f"先处理 blocker: {item}" for item in task.blockers)
    return list(dict.fromkeys(avoid))


def _recommended_next_action(task: SubAgentTask) -> str:
    if task.failure_type in _HIGH_RISK_FAILURE_TYPES:
        return "先外置黑盒输出，再让接管代理读取摘要和 checkpoint。"
    next_action = task.error_details.get("next_action")
    if task_has_status(task, TaskStatus.FAILED) and isinstance(next_action, str) and next_action:
        return next_action
    if task.blockers:
        return f"先解决阻塞项：{task.blockers[0]}"
    return "读取 checkpoint、failure_handoff 和 evidence refs 后再决定是否接管。"


def write_failure_handoff(task: SubAgentTask) -> None:
    if not task.failure_handoff_json:
        return
    path = Path(task.failure_handoff_json)
    if not task.failure_handoff.run_id:
        path.unlink(missing_ok=True)
        return
    path.write_text(
        json.dumps(asdict(task.failure_handoff), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def append_checkpoint_load_error(
    checkpoint_artifacts: dict[str, object],
    error: dict[str, object],
) -> None:
    checkpoint = checkpoint_artifacts.get("checkpoint_json")
    if isinstance(checkpoint, dict):
        _append_load_error(checkpoint, error)


def append_agent_run_checkpoint_load_error(task: SubAgentTask, error: dict[str, object]) -> None:
    path_text = str(getattr(task, "agent_run_checkpoint_json", "") or "").strip()
    if not path_text:
        return
    path = Path(path_text)
    report = read_json_object_report(
        path,
        context="subagent.persistence.agent_run_checkpoint",
    )
    checkpoint = dict(report.payload)
    if report.load_error:
        _append_load_error(checkpoint, report.load_error)
    _append_load_error(checkpoint, error)
    path.write_text(json.dumps(checkpoint, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def write_checkpoint_output_files(task: SubAgentTask, checkpoint_artifacts: dict[str, object],
                                  *, target: SubAgentTask | None = None) -> None:
    target = target or task
    for field_name, artifact_payload in checkpoint_artifacts.items():
        _write_checkpoint_artifact(getattr(target, field_name), artifact_payload)
    write_takeover_readiness_files(task, target=target)


def _summary_delta(task: SubAgentTask) -> dict[str, list[str]]:
    return {
        "facts_added": [task.latest_summary] if task.latest_summary else [],
        "facts_invalidated": [],
        "decisions_changed": [],
        "open_questions": list(task.blockers),
    }


def _dict_value(value: object) -> dict[str, object]:
    return value if isinstance(value, dict) else {}


def _append_load_error(checkpoint: dict[str, Any], error: dict[str, object]) -> None:
    load_errors = checkpoint.get("load_errors")
    items = list(load_errors) if isinstance(load_errors, list) else []
    items.append(error)
    checkpoint["load_errors"] = items


def _write_checkpoint_artifact(path_text: str, artifact_payload: object) -> None:
    if not path_text:
        return
    path = Path(path_text)
    content = (artifact_payload if isinstance(artifact_payload, str)
               else json.dumps(artifact_payload, ensure_ascii=False, indent=2))
    if path.exists():
        path.write_text(content, encoding="utf-8")
    else:
        # 首写仍须私有权限，直接写本版内容，省去先落空模板再覆盖。
        write_private_text_file_atomic(path, content)


# LLM: Capability records form an independent append-only domain and are merged on every full save.
# runner_attempts is the monotonic generation fence: an older writer may add a capability delta,
# but cannot replace lifecycle/result/attempt facts settled by a newer runner generation.
#   活动诊断只允许专属窄 mutation 更新，full save 始终保留 canonical 版本。
#   显式文件模式还按预留/消费身份保留生命周期，防止结果计数尚未增长时旧快照清掉新启动。
# 函数用途: 保留并发授权、活动提醒与文件启动事实，阻止旧副本回滚执行状态。
# LLM: CAS合并沿用canonical版本优先规则，未知扩展与runner快照同步保真，不让旧写入洗掉新字段。
# 函数用途: 合并并发授权、执行状态及未知任务字段。
def _merge_concurrent_capability_and_runner_state(
    service: SubAgentPersistenceService,
    task: SubAgentTask,
    existing: SubAgentTask,
) -> bool:
    incoming_requests = copy.deepcopy(task.capability_requests)
    incoming_grants = copy.deepcopy(task.capability_grants)
    incoming_gaps = copy.deepcopy(task.capability_gaps)
    incoming_allowed_skills = list(task.allowed_skills)
    incoming_allowed_tools = list(task.allowed_tools)
    incoming_required_paths = list(task.context_manifest.required_read_paths)
    incoming_hint_paths = list(task.context_manifest.hint_read_paths)
    incoming_updated_at = float(task.updated_at or 0.0)
    incoming_extra = getattr(task, "_extra_fields", {})
    existing_extra = getattr(existing, "_extra_fields", {})
    task._extra_fields = (
        {**copy.deepcopy(existing_extra), **copy.deepcopy(incoming_extra)}
        if int(task.state_revision or 0) >= int(existing.state_revision or 0)
        else copy.deepcopy(existing_extra)
    )

    existing_runner_is_newer = int(existing.runner_attempts or 0) > int(
        task.runner_attempts or 0
    )
    incoming_is_control_terminal = (
        str(task.status or "").strip().upper() in SUBAGENT_RECOVERY_CLOSED_STATUSES
    )
    stale_file_start = False
    if service.manager.runtime_db is None:
        from ...file_runner_start import file_runner_start_is_newer, preserve_background_start

        stale_file_start = file_runner_start_is_newer(task, existing)
    replaced = stale_file_start or (existing_runner_is_newer and not incoming_is_control_terminal)
    if replaced:
        for item in fields(task):
            setattr(task, item.name, copy.deepcopy(getattr(existing, item.name)))
        task._extra_fields = copy.deepcopy(existing_extra)
    if service.manager.runtime_db is None:
        preserve_background_start(task, existing)
        task.runner_abandoned_attempt_ids = _unique_strings([
            *existing.runner_abandoned_attempt_ids, *task.runner_abandoned_attempt_ids,
        ])
    _preserve_canonical_task_control(existing, task)
    # 活动诊断由心跳的窄 mutation 独占写入。旧工具/进度快照保存时不能覆盖或删除它，
    # 否则正常流式进展会抹掉提醒回执，造成重复通知；旧 attempt 的展示仍按 exact ID 隔离。
    diagnostic = (existing.attributes or {}).get("runtime_activity_diagnostic")
    if isinstance(diagnostic, dict):
        task.attributes = {**dict(task.attributes or {}), "runtime_activity_diagnostic": copy.deepcopy(diagnostic)}
    # capability 是独立的 append-only 域。canonical 永远是冲突裁决基线，旧 writer
    # 只能补新 request/grant/gap 或把 OPEN 推进到终态，不能翻转已落盘的终态。
    task.capability_requests = _merge_capability_requests(
        existing.capability_requests,
        incoming_requests,
    )
    task.capability_grants = _merge_capability_grants(
        existing.capability_grants,
        incoming_grants,
    )
    task.capability_gaps = _merge_records_by_id(
        existing.capability_gaps,
        incoming_gaps,
    )
    if existing.base_allowed_tools is not None:
        task.base_allowed_tools = copy.deepcopy(existing.base_allowed_tools)
    task.allowed_skills = _unique_strings(
        [*existing.allowed_skills, *incoming_allowed_skills]
    )
    task.allowed_tools = _unique_strings(
        [*existing.allowed_tools, *incoming_allowed_tools]
    )
    task.context_manifest.required_read_paths = _unique_strings(
        [
            *existing.context_manifest.required_read_paths,
            *incoming_required_paths,
        ]
    )
    task.context_manifest.hint_read_paths = _unique_strings(
        [*existing.context_manifest.hint_read_paths, *incoming_hint_paths]
    )
    task.updated_at = max(
        float(task.updated_at or 0.0),
        incoming_updated_at,
        float(existing.updated_at or 0.0),
    )
    _advance_granted_capability_resume_state(task)
    return replaced


# LLM: 任务控制回执只由控制与原宿主收尾的窄 mutation 写，full save 始终保留 canonical 回执；
#   旧代次快照（控制之前读取）也不能回滚控制投影的状态、失败类型、结束时间与执行轮字段，废弃轮只并集。
# 函数用途: 让暂停/放弃/恢复的精确代次经得起并发旧快照的整份保存。
def _preserve_canonical_task_control(existing: SubAgentTask, task: SubAgentTask) -> None:
    control = (existing.attributes or {}).get(TASK_CONTROL_ATTR)
    if not isinstance(control, dict):
        return
    stale = task_control_generation(task) < task_control_generation(existing)
    task.attributes = {**dict(task.attributes or {}), TASK_CONTROL_ATTR: copy.deepcopy(control)}
    if not stale:
        return
    task.status, task.failure_type, task.ended_at = existing.status, existing.failure_type, existing.ended_at
    task.error_code, task.error_details = existing.error_code, existing.error_details
    task.runner_active_attempt_id = existing.runner_active_attempt_id
    task.runner_abandoned_attempt_ids = _unique_strings([
        *existing.runner_abandoned_attempt_ids, *task.runner_abandoned_attempt_ids,
    ])


# LLM: A settled attempt with fully resolved capability requests is dispatch-ready, not blocked.
# This reducer uses only typed status, attempt, request, gap, and grant facts; legacy BLOCKED plus
# grant remains readable but every new canonical write advances it to the single PENDING state.
# 函数用途: 授权已齐且旧执行轮已安全收口时，把子代理原子推进到待续跑状态。
def _advance_granted_capability_resume_state(task: SubAgentTask) -> bool:
    if str(task.status or "").strip().upper() != TaskStatus.BLOCKED.value:
        return False
    if str(task.failure_type or "").strip() not in CAPABILITY_GRANTED_BLOCKER_FAILURE_TYPES:
        return False
    if str(task.runner_active_attempt_id or "").strip():
        return False
    if int(task.runner_attempts or 0) <= 0 or not task.capability_grants:
        return False
    if any(
        capability_request_requires_parent_resolution(item.status)
        for item in task.capability_requests
    ):
        return False
    if any(str(item.status or "").strip() == "OPEN" for item in task.capability_gaps):
        return False
    task.status = TaskStatus.PENDING.value
    task.failure_type = ""
    task.ended_at = 0.0
    task.progress = min(float(task.progress or 0.0), 0.99)
    return True


# LLM: Capability records are append-only identities. Existing canonical order remains stable and
# an incoming record replaces only the same id so a concurrent grant/gap is retained exactly once.
# 函数用途: 按结构化 id 合并能力授权和缺口记录，避免并发写丢账或重复。
def _merge_records_by_id(existing: list[Any], incoming: list[Any]) -> list[Any]:
    merged = [copy.deepcopy(item) for item in existing]
    positions = {
        str(getattr(item, "id", "") or "").strip(): index
        for index, item in enumerate(merged)
        if str(getattr(item, "id", "") or "").strip()
    }
    for item in incoming:
        record_id = str(getattr(item, "id", "") or "").strip()
        if record_id and record_id in positions:
            merged[positions[record_id]] = copy.deepcopy(item)
            continue
        if record_id:
            positions[record_id] = len(merged)
        merged.append(copy.deepcopy(item))
    return merged


# LLM: One capability request may have only one durable grant identity. Canonical records win;
# a stale or retried writer carrying a different generated grant id for the same request is
# ignored, while grants for distinct requests remain append-only.
# 函数用途: 按 request_id 幂等合并授权，避免并发或重试给同一申请生成两份权限账。
def _merge_capability_grants(
    existing: list[CapabilityGrant],
    incoming: list[CapabilityGrant],
) -> list[CapabilityGrant]:
    merged = [copy.deepcopy(item) for item in existing]
    seen = {
        str(item.request_id or "").strip() or str(item.id or "").strip()
        for item in merged
    }
    for item in incoming:
        identity = str(item.request_id or "").strip() or str(item.id or "").strip()
        if identity and identity in seen:
            continue
        if identity:
            seen.add(identity)
        merged.append(copy.deepcopy(item))
    return merged


# LLM: Request lifecycle is monotonic within the capability domain. Canonical terminal decisions
# win conflicts; an incoming writer may only advance canonical OPEN to one current terminal state.
# 函数用途: 合并同一能力申请的状态，确保已授权/缺口/关闭不会被旧 OPEN 状态覆盖。
def _merge_capability_requests(
    existing: list[CapabilityRequest],
    incoming: list[CapabilityRequest],
) -> list[CapabilityRequest]:
    merged = [copy.deepcopy(item) for item in existing]
    positions = {
        str(item.id or "").strip(): index
        for index, item in enumerate(merged)
        if str(item.id or "").strip()
    }
    terminal = {"GRANTED", "GAP", "CLOSED"}
    for item in incoming:
        request_id = str(item.id or "").strip()
        if not request_id or request_id not in positions:
            if request_id:
                positions[request_id] = len(merged)
            merged.append(copy.deepcopy(item))
            continue
        current = merged[positions[request_id]]
        current_status = str(current.status or "").strip()
        incoming_status = str(item.status or "").strip()
        if current_status in terminal:
            continue
        if incoming_status in terminal:
            merged[positions[request_id]] = copy.deepcopy(item)
    return merged


# LLM: Canonical recovery-closed status is monotonic at the final shared persistence boundary.
# A caller may explicitly reactivate only an exact structured same-run continuation or lifecycle
# repair; ordinary stale progress/heartbeat/result snapshots must be replaced by canonical state.
# 已关闭记录整份拷回时，只有 _closed_record_appends 白名单里的接替关系（新的 superseded_by 及随它按 id 新增的
# TakeoverRecord）可以单调追加并继续落盘；其余字段一律以磁盘上的已关闭状态为准。
# 函数用途: 防止已完成、已取消、已放弃或已接管的子代理被旧线程写回运行中，同时让调用者立刻看到真实终态；返回 True 表示本次不写盘。
# LLM: 较新的终态恢复时同时复制未知扩展，不允许旧执行器覆盖已关闭的canonical事实。
# 函数用途: 恢复较新关闭快照并保留扩展字段。
def _restore_newer_closed_state(
    existing: SubAgentTask | None,
    task: SubAgentTask,
    *,
    allow_terminal_reactivation: bool,
) -> bool:
    if allow_terminal_reactivation or existing is None:
        return False
    existing_status = str(existing.status or "").strip().upper()
    incoming_status = str(task.status or "").strip().upper()
    if (
        existing_status not in SUBAGENT_RECOVERY_CLOSED_STATUSES
        or incoming_status == existing_status
    ):
        return False
    appends = _closed_record_appends(existing, task)
    for item in fields(task):
        setattr(task, item.name, copy.deepcopy(getattr(existing, item.name)))
    task._extra_fields = copy.deepcopy(getattr(existing, "_extra_fields", {}))
    for name, value in appends.items():
        setattr(task, name, value)
    return not appends


# LLM: 已关闭记录上允许单调追加的白名单：superseded_by 只能从空写成非空，TakeoverRecord 只随这条新关系按 id 追加，
#   不能单独追加（输掉竞态的 TAKEN_OVER 写入不留悬空记录）；不改终态和其它字段。纯计算，返回需要叠加到拷回状态上的
#   字段。改白名单须同步 test_subagent_done_supersede。
# 函数用途: 从一次被拒写回的快照里挑出可以保留的新接替关系。
def _closed_record_appends(existing: SubAgentTask, incoming: SubAgentTask) -> dict[str, object]:
    if not incoming.superseded_by or existing.superseded_by:
        return {}
    return {
        "superseded_by": incoming.superseded_by,
        "takeover_records": _union_takeover_records(existing.takeover_records, incoming.takeover_records),
    }


# LLM: TakeoverRecord 按 id 去重合并，first 的顺序在前、second 里的新记录追加在后；返回深拷贝，不改入参。纯计算。
# 函数用途: 合并两份接管记录列表，不丢记录也不重复。
def _union_takeover_records(first: list[TakeoverRecord], second: list[TakeoverRecord]) -> list[TakeoverRecord]:
    known = {record.id for record in first}
    fresh = [record for record in second if record.id not in known]
    return copy.deepcopy([*first, *fresh])


def _previous_state(service: SubAgentPersistenceService, task: SubAgentTask) -> SubAgentTask | None:
    try:
        existing = service.load(task.id)
    except (FileNotFoundError, json.JSONDecodeError, TypeError):
        return None
    return existing


# LLM: 只在保留层级链接的保存路径上调用。同状态的旧快照（例如接替前读到的 DONE）不能冲掉已落盘的接替关系：
#   superseded_by 与 TakeoverRecord 只增不减；已 TAKEN_OVER 的记录不被未接管快照写回。只改内存中的 task。
# 函数用途: 保存前把磁盘上已有的接管/接替关系合并回本次要写的快照。
def _merge_existing_takeover_state(existing: SubAgentTask, task: SubAgentTask) -> None:
    if existing.superseded_by and not task.superseded_by:
        task.superseded_by = existing.superseded_by
    task.takeover_records = _union_takeover_records(existing.takeover_records, task.takeover_records)
    existing_taken = str(existing.status or "").upper() == "TAKEN_OVER" or bool(existing.takeover_by)
    incoming_taken = str(task.status or "").upper() == "TAKEN_OVER" or bool(task.takeover_by)
    if not existing_taken or incoming_taken:
        return
    task.status = existing.status
    task.takeover_by = existing.takeover_by
    task.takeover_reason = existing.takeover_reason
    task.takeover_records = list(existing.takeover_records)
    task.final_owner = existing.final_owner
    task.locked_files = _unique_strings([*existing.locked_files, *task.locked_files])


def _refresh_system_tree_snapshot(task: SubAgentTask) -> None:
    attrs = dict(getattr(task, "attributes", {}) or {})
    attrs["system_tree"] = {
        "schema_version": "subagent_system_tree.v1",
        "updated_by": "system",
        "source": "persistence.save",
        "run_id": task.id,
        "owner_id": task.owner,
        "root_id": task.root_id or task.id,
        "parent_id": task.parent_id,
        "depth": _safe_int(task.depth),
        "status": task.status,
        "verification_status": task.verification_status,
        "failure_type": task.failure_type,
        "progress": _safe_float(task.progress),
        "current_step": task.current_step,
        "latest_summary": task.latest_summary,
        "child_ids": _unique_strings(list(task.child_ids)),
        "artifact_refs": _unique_strings(list(task.artifact_refs)),
        "artifact_registry_refs": _registry_records(attrs.get("artifact_registry_refs")),
        "evidence_refs": _unique_strings(list(task.evidence_refs)),
        "blockers": _unique_strings(list(task.blockers)),
        "updated_at": _safe_float(task.updated_at or task.heartbeat_at or task.created_at),
    }
    task.attributes = attrs


def _safe_int(value: object, default: int = 0) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return default


def _safe_float(value: object, default: float = 0.0) -> float:
    try:
        return float(value or 0.0)
    except (TypeError, ValueError):
        return default


def _unique_strings(values: list[str]) -> list[str]:
    return list(dict.fromkeys(item for item in values if item))


# LLM: 精确workspace由原runtime路径解析给出；原opaque ID/canonical reader/normalizer共用，不新建路径、Store或manager。
# 函数用途: 给原manager和已认证冷C只读一个已存在子任务。
def load_subagent_task(workspace: Path, run_id: str) -> SubAgentTask:
    run_id = validate_opaque_id(run_id, kind="run_id")
    path = Path(workspace) / run_id / "task.json"
    if not path.exists():
        raise FileNotFoundError(f"子代理记录不存在: {run_id}")
    return task_from_payload(_read_state_payload(path))

# LLM: 原始counter组在首次load即校验；缺失总次数不能被dataclass默认0遮住；纯读不写盘，旧记录迁移留结构化依据。
# 函数用途: 恢复正式SubAgentTask并保留未来代际数据，不让旧schema读写抹字段。
def task_from_payload(data: dict[str, Any]) -> SubAgentTask:
    """Build a normalized task from a canonical state payload."""

    missing_attempts = "runner_attempts" not in data and any(name in data for name in RECOVERY_COUNTER_NAMES)
    legacy_counters = not any(name in data for name in (*RECOVERY_COUNTER_NAMES, "no_progress_unknown_count"))
    # S1-7：字段名集合每次调用只取一次；推导式条件里的调用会按键重复求值（151 个字段 × 2 遍）。
    names = _field_names(SubAgentTask)
    extra = {key: value for key, value in data.items() if key not in names}
    extra = copy.deepcopy(extra) if extra else {}
    data = {key: value for key, value in data.items() if key in names}
    data["capability_requests"] = [
        _normalize_nested_model(CapabilityRequest, item)
        for item in data.get("capability_requests", [])
        if isinstance(item, dict)
    ]
    data["capability_grants"] = [
        _normalize_nested_model(CapabilityGrant, item)
        for item in data.get("capability_grants", [])
        if isinstance(item, dict)
    ]
    data["capability_gaps"] = [
        _normalize_nested_model(CapabilityGap, item)
        for item in data.get("capability_gaps", [])
        if isinstance(item, dict)
    ]
    data["evidence"] = [VerificationEvidence(**item) for item in data.get("evidence", []) if isinstance(item, dict)]
    data["evidence_packets"] = [
        _normalize_evidence_packet(item) for item in data.get("evidence_packets", []) if isinstance(item, dict)
    ]
    data["findings"] = [
        _normalize_finding(item) for item in data.get("findings", []) if isinstance(item, dict)
    ]
    data["takeover_records"] = [
        TakeoverRecord(**item) for item in data.get("takeover_records", []) if isinstance(item, dict)
    ]
    data["channel_checks"] = [
        ChannelProbeCheck(**item) for item in data.get("channel_checks", []) if isinstance(item, dict)
    ]
    data["quality_contract"] = _normalize_quality_contract(data.get("quality_contract"))
    data["context_manifest"] = _normalize_context_manifest(data.get("context_manifest"))
    data["context_packs"] = _normalize_context_packs(data.get("context_packs"))
    data["latest_status_report"] = _normalize_status_report(data.get("latest_status_report"))
    data["inheritance_manifest"] = normalize_inheritance_manifest(data.get("inheritance_manifest"))
    data["failure_handoff"] = normalize_failure_handoff(data.get("failure_handoff"))
    data["error_details"] = _dict_value(data.get("error_details"))
    data["security_signals"] = [
        normalize_security_signal(item) for item in data.get("security_signals", []) if isinstance(item, dict)
    ]
    data["runtime_identity"] = normalize_runtime_identity(data.get("runtime_identity"))
    task = SubAgentTask(**data)
    task._extra_fields = extra
    counters = recovery_counters(task)
    if missing_attempts:
        counters["recovery_history_unknown_count"] = max(1, counters["recovery_history_unknown_count"])
    if legacy_counters and not counters["recovery_history_unknown_count"] and task.runner_attempts:
        extra["recovery_counter_migration"] = {"source": "legacy_total_attempts", "runner_attempts": task.runner_attempts}
    extra.update(counters)
    return task
