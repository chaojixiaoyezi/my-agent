# LLM: 空闲实例回收不写终态；旧回执只在原T核结算后复制到不可变段，默认维护保留原件，不替代业务权威。
# 模块用途: 回收空闲IM实例，并按预算安全封存同一Gateway的已结算旧回执。
from __future__ import annotations

import errno
import gc
import hashlib
import json
import logging
import math
import os
import re
import sqlite3
import stat
import sys
import tempfile
import threading
import time
import uuid
from bisect import bisect_right
from collections import OrderedDict, deque
from concurrent.futures import Future
from contextlib import ExitStack, closing
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path

from ..backends.bounded_call import BoundedCallExitUnconfirmedError
from ..common.json_io import check_io_deadline, locked_json_path
from ..common.memory_headroom import memory_admission_gate
from ..common.nofollow_fs import (
    ManagedFileReadLimitExceeded,
    open_directory_beneath,
    read_bytes_beneath,
    read_bytes_snapshot_beneath,
    write_bytes_atomic_beneath,
)
from ..common.owner_write_errors import ToolWriteContextUnavailable
from ..concurrency import DurableDaemonThreadPoolExecutor
from ..concurrency.daemon_executor import job_result
from ..contracts.optimization_contracts import StoreSchemaNewerError, require_schema_generation
from ..io.bounded_directory import directory_generation, directory_page
from ..io.sqlite_pool import sqlite_fd_sampling_slice
from ..owner_scoped_pool import DetachedSettlement, OwnerScopedAgentPool
from ..runtime_errors import DataCorruptionError
from ..settings.config import AgentConfig
from ..user_space import owner_day_volume as receipt_frames
from ..user_space.runtime_paths import RuntimePathResolution
from ..user_space.storage_lanes import (
    STORAGE_LANE_SLICE_BYTES,
    STORAGE_LANE_SLICE_ENTRIES,
    STORAGE_LANE_SLICE_MS,
)
from .request_client import supports_sealed_chunk_replay

# S5-7 内存软闸：余量低于放行水位时，空闲至少这么久的非 pinned owner 可以提前按 LRU 逐出（秒）。
OWNER_MEMORY_PRESSURE_IDLE_SECONDS = 15.0
# S5-7 内存软闸：每个保留拍（约 5 秒）最多复核这么多个最冷的空闲 owner（复核含一次持久事实读）。
OWNER_MEMORY_PRESSURE_SCAN_COUNT = 8
# S5-7 内存软闸（B5B）：提前复核后仍须保留的 owner（在途、有持久事实等）这么久之内不再占提前复核名额（秒），
#   否则同一批最冷的保留者每拍都占满名额，后面可逐出的 owner 永远轮不到。
OWNER_MEMORY_PRESSURE_RECHECK_SECONDS = 60.0
# S5-7 内存软闸（B5B）：本拍有提前逐出时，距上次堆归还至少这么久就再归还一次（秒）；平时仍按 owner_agent_idle_seconds 限频。
OWNER_MEMORY_PRESSURE_TRIM_SECONDS = 15.0
_RECEIPT_MAX_FILE_BYTES = receipt_frames._RECEIPT_MAX_FILE_BYTES
_RECEIPT_MAX_SEGMENT_BYTES = receipt_frames._RECEIPT_MAX_SEGMENT_BYTES
_RECEIPT_RETIREMENT_DB = 'receipts-retirement.sqlite3'
_RECEIPT_SCANS: OrderedDict = OrderedDict()
_RECEIPT_SCANS_LOCK = threading.Lock()


class _ReceiptScan:
    def __init__(self, entries, seeking):
        self.entries = entries
        self.seeking = seeking
        self.pending = None
        self.source = None
        self.cleanup = deque()
        self.staged = []
        self.finished = False
        self.anchor = seeking
        self.reopened = None
        self.checkpoint_generation = None
        self.confirm_directory_end = False
        self.retired_in_pass = False
        self.publication_recheck = False

    def __next__(self):
        if self.pending is not None:
            entry, self.pending = self.pending, None
            return entry
        return next(self.entries)

    def close(self):
        self.entries.close()


def _receipt_scan_entries(directory):
    """沿既有原生目录页保存有界位置，页在返回名字之前关闭目录 FD。"""
    generation = directory_generation(directory)
    if generation is None:
        return
    cookie = ''
    block_generation = generation
    confirm_end = False
    while True:
        # 缓冲尾部持有原目录项。只有用旧内核位置打开下一块时，目录项删改才可能让游标越过未见条目。
        opens_block = not cookie or not json.loads(cookie)['tail']
        names, cookie, complete = directory_page(directory, cookie)
        current = directory_generation(directory)
        if current is None or generation[:2] != current[:2]:
            raise BlockingIOError('gateway_archive_terminal_directory_generation_changed')
        if opens_block:
            confirm_end |= block_generation != current
            block_generation = current
        for name in names:
            yield directory / name
        if complete:
            return confirm_end


def _trim_heap_after_release(supervisor, seconds: float) -> tuple[float, float]:
    """按上次归还结束和实际耗时节流，缺少 glibc 时跳过堆归还。"""
    now = time.monotonic()
    config = getattr(getattr(supervisor, "_base_agent", None), "config", None)
    ratio = float(getattr(config, "owner_heap_trim_max_duty_ratio", AgentConfig.owner_heap_trim_max_duty_ratio))
    last = getattr(supervisor, "_last_heap_trim_at", None)
    previous_duration = getattr(supervisor, "_last_heap_trim_duration", 0.0)
    if ratio <= 0 or (last is not None and now - last < max(seconds, previous_duration / ratio)):
        return 0.0, 0.0
    trim = _glibc_malloc_trim()
    if trim is None:
        return 0.0, 0.0
    gc_end = now
    try:
        if getattr(config, "owner_heap_trim_full_gc", AgentConfig.owner_heap_trim_full_gc):
            gc.collect()
            gc_end = time.monotonic()
        trim(0)
    except Exception as exc:
        _LOG.warning("GATEWAY_OWNER_HEAP_TRIM_FAILED error_type=%s", type(exc).__name__)
    finally:
        ended = time.monotonic()
        supervisor._last_heap_trim_at = ended
        supervisor._last_heap_trim_duration = ended - now
    return (gc_end - now) * 1000, (ended - gc_end) * 1000


# 函数用途: 返回 glibc 的 malloc_trim；非 Linux、musl（无此符号）或动态库加载失败时返回 None。
def _glibc_malloc_trim():
    if not sys.platform.startswith("linux"):
        return None
    try:
        import ctypes

        return getattr(ctypes.CDLL(None), "malloc_trim", None)
    except OSError:
        return None


# 全池轮转之间至少五秒。单户写回提示不改变轮转时刻。
_OWNER_RETIRE_PERIOD_SECONDS = 5.0
_LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class _OwnerIdleObservation:
    pool: object
    key: tuple
    owner: tuple
    agent: object
    version: object
    used_at: float
    observed_at: float
    early: bool
    settling: bool = False
    recheck: object = None
    targeted: bool = False


@dataclass
class _OwnerRetireMaintenance:
    executor: DurableDaemonThreadPoolExecutor
    future: Future | None = None
    checking: bool = False
    next_pool: int = 0
    targeted: bool = False
    kept_until: OrderedDict = field(default_factory=OrderedDict)
    deferred: list[_OwnerIdleObservation] = field(default_factory=list)
    # 单飞工位续办一批已核验的连接；只留路径，不跨批积压或持有 Agent。
    pending_databases: list[tuple[str, Path]] = field(default_factory=list)


# LLM: 只剩孤儿残留的 owner 没有唤醒硬事实，退役取证会判它可退；调度器的孤儿回收还有在途分片（含已完成未收割的）或
#   未走完的续扫时一律算忙，否则逐出会随实例丢掉调度器与多片续扫，残留继续占名额。扫描和摘除前都要复核。
# 函数用途: 判断 owner 实例的调度器是否还有在途或待续的孤儿回收。
def _owner_has_active_orphan_reclaim(supervisor: object, agent_id: int) -> bool:
    scheduler = (getattr(supervisor, "_owner_schedulers", None) or {}).get(agent_id)
    return getattr(scheduler, "_orphan_reclaim_future", None) is not None \
        or getattr(scheduler, "_orphan_reclaim_sweep", None) is not None


# 函数用途: 退役扫描与摘除前复核 owner 是否忙：策展在途、在册线程或调度器孤儿回收未完都不退役。
def _owner_retirement_busy(supervisor, agent_id):
    future = supervisor._curator_inflight.get(agent_id)
    busy = getattr(supervisor, "_owner_retirement_busy", None) or supervisor._active_threads_for_owner
    scheduler = (getattr(supervisor, "_owner_schedulers", None) or {}).get(agent_id)
    service = getattr(scheduler, "scheduler_service", None)
    round_job = getattr(service, "round_supervision", None)
    for task in (round_job, getattr(scheduler, "_wake_reconcile_job", None)):
        pending = getattr(task, "future", None)
        if pending is not None and not pending.done():
            return True
    return (future is not None and not future.done()) or busy(agent_id) \
        or _owner_has_active_orphan_reclaim(supervisor, agent_id)


def _scan_owner_retirement(supervisor, maintenance, seconds, started):
    pools = (getattr(supervisor, "_owner_pool", None), getattr(supervisor, "_managed_owner_pool", None))
    remaining = [pool.idle_scan_count() if pool is not None else 0 for pool in pools]
    cutoff = started - min(seconds, OWNER_MEMORY_PRESSURE_IDLE_SECONDS)
    deadline = started + STORAGE_LANE_SLICE_MS / 1000
    observations = []
    settling = getattr(getattr(supervisor, "_registry", None), "settlement_only", None)
    scanned_bytes = 0
    for _ in range(min(sum(remaining), STORAGE_LANE_SLICE_ENTRIES, 16)):
        if time.monotonic() >= deadline or scanned_bytes >= STORAGE_LANE_SLICE_BYTES:
            break
        index = maintenance.next_pool
        if not remaining[index]:
            index = 1 - index
        maintenance.next_pool = 1 - index
        remaining[index] -= 1
        pool = pools[index]
        # 同一轮转、同一 16 户上限。先取未租用版本，再按身份决定年龄下限，避免另扫一次池。
        row = pool.scan_idle(started)
        if row is None:
            remaining[index] = 0
            if not any(remaining):
                break
            continue
        key, candidate = row
        scanned_bytes += sum(len(str(part).encode("utf-8", errors="surrogatepass")) for part in key)
        if candidate is None or scanned_bytes > STORAGE_LANE_SLICE_BYTES:
            continue
        _, version, used_at = candidate
        owner = ("local", "user", key[0]) if index else key
        cold = settling is not None and settling(owner)
        if not cold and used_at > (started - seconds if index else cutoff):
            continue
        agent = version.agent if index else version
        if _owner_retirement_busy(supervisor, id(agent)):
            continue
        if maintenance.kept_until.get((owner, used_at), 0) > started:
            continue
        # 纯收尾户无用户闲置期：仍要核完原持久事实、忙状态、租用与身份版本。
        observed = _OwnerIdleObservation(
            pool, key, owner, agent, version, used_at, started, not cold and used_at > started - seconds, cold,
        )
        # 只在主拍确认无在途阶段时看调度续点；异步车道只拿不可变提示和持久快照。
        hint = _cold_recheck(observed)
        observations.append(replace(observed, recheck=hint) if hint else observed)
    return observations


def _changed_settlements(supervisor, started):
    """只取首证或签收发生变化的席位，不为一个回执提前遍历其它空闲户。"""
    pool = getattr(supervisor, "_owner_pool", None)
    if type(pool) is not OwnerScopedAgentPool:
        return []
    rows = []
    scanned_bytes = 0
    for key, agent, used_at in pool.take_settlement_checks(min(STORAGE_LANE_SLICE_ENTRIES, 16)):
        scanned_bytes += sum(len(str(part).encode("utf-8", errors="surrogatepass")) for part in key)
        if scanned_bytes > STORAGE_LANE_SLICE_BYTES or time.monotonic() - started >= STORAGE_LANE_SLICE_MS / 1000:
            break
        if (used_at > started or not supervisor._registry.settlement_only(key)
                or _owner_retirement_busy(supervisor, id(agent))):
            continue
        observation = _OwnerIdleObservation(pool, key, key, agent, agent, used_at, started, False, True, targeted=True)
        rows.append(replace(observation, recheck=_cold_recheck(observation)))
    return rows


def _cold_recheck(candidate):
    if not candidate.settling or type(candidate.pool) is not OwnerScopedAgentPool:
        return None
    service = getattr(candidate.agent, "scheduler_service", None)
    if getattr(getattr(service, "round_supervision", None), "future", None) is not None:
        return None
    progress = getattr(service, "_tick_progress", None)
    check = getattr(progress, "cold_recheck", None)
    return check() if check else None


def _matching_recheck(candidate, hint):
    repo = candidate.agent.scheduler_repository
    try:
        return (repo._claim_store_generation() == hint.generation
                and candidate.agent.conversation_store.tasks.load(hint.run_id) is None
                and hint.current())
    except (OSError, ValueError, RuntimeError):
        return False


def _verify_owner_retirement(observations, kept_until):
    from ..owner_wake_discovery import OwnerRetirementState, owner_retirement_readiness

    started = time.monotonic()
    deadline = started + STORAGE_LANE_SLICE_MS / 1000
    regular = [candidate for candidate in observations if not candidate.early]
    early = [candidate for candidate in observations if candidate.early]
    gate = memory_admission_gate() if early else None
    if gate is not None:
        gate.refresh()
    if gate is not None and gate.under_memory_pressure():
        early = sorted(early, key=lambda item: item.used_at)
        regular.extend(early[:OWNER_MEMORY_PRESSURE_SCAN_COUNT])

    # 过期项命中时由原时间判定放行；批量过期不能拖住本片取证。
    for _ in range(min(16, len(kept_until))):
        if next(iter(kept_until.values())) > started:
            break
        kept_until.popitem(last=False)
    releasable = []
    observations.clear()
    for index, candidate in enumerate(regular):
        if time.monotonic() >= deadline:
            # 先续上没有取证的候选，游标已经前进，直接丢弃会让固定位置长期饥饿。
            observations.extend(regular[index:])
            break
        home = getattr(getattr(candidate.agent, "home_paths", None), "owner_home_dir", None)
        store = getattr(candidate.agent, "conversation_store", None)
        current_store = getattr(getattr(store, "storage", None), "root", None)
        hint = candidate.recheck
        options = {"recheck": hint} if hint else {}
        with sqlite_fd_sampling_slice(deadline):
            state = owner_retirement_readiness(
                Path(home), current_store=current_store, deadline=deadline, **options,
            ) if home else None
        if state is OwnerRetirementState.RECHECK:
            if hint and _matching_recheck(candidate, hint) and time.monotonic() < deadline:
                releasable.append(candidate)
            continue
        if state is OwnerRetirementState.SETTLED:
            if hint:
                candidate = replace(candidate, recheck=None)
            releasable.append(candidate)
            continue
        if state is OwnerRetirementState.UNKNOWN:
            if index and candidate.settling:
                # 本户只拿到上一户用剩的尾片。下一拍首位给足一片；首位仍未知就回常规轮转。
                observations.extend(regular[index:])
                break
            # 取证没下结论（本拍预算用尽、证据分片未完或读错）不等于仍有工作：不进保留冷却，下一轮扫描到时接着取证。
            continue
        # 有工作的 owner 进保留冷却，常规空闲与压力逐出共用。新活动更新 used_at 后重新复核。
        if candidate.settling:
            # 下次仍按原五秒节拍、每批 75ms 的上限取证，不能让一次看到“尚未收完”白占席位整分钟。
            continue
        key = (candidate.owner, candidate.used_at)
        kept_until.pop(key, None)
        kept_until[key] = time.monotonic() + OWNER_MEMORY_PRESSURE_RECHECK_SECONDS
        if len(kept_until) > 4096:
            kept_until.popitem(last=False)
    return releasable, gate, (time.monotonic() - started) * 1000


# LLM: 退役摘除与调度器同步共用同一收尾：调度器离表时，它排着的学习/历史维护项、就绪规划游标和规划连接一并释放，
#   否则这些进程内队列继续强引用调度器及其 owner 实例。只在后台主拍线程（规划连接的创建线程）调用，不新增锁。
# 函数用途: 卸下一个 owner 实例的会话调度器及其进程内维护状态。
def release_owner_scheduler(supervisor, agent_id) -> None:
    retire = getattr(supervisor, "_retire_scheduler_batch", None)
    if retire is not None:
        # 主拍退场收尾：成员表、活动位、在途末车道、失败车道、维护队列、规划游标与连接一并释放。
        retire((agent_id,))
    else:
        # 旧适配器只有登记映射，不持有主拍的就绪规划资源。
        supervisor._owner_schedulers.pop(agent_id, None)


def _detach_owner_retirement(supervisor, candidates, detached):
    early = 0
    for candidate in candidates:
        if _owner_retirement_busy(supervisor, id(candidate.agent)):
            continue
        if candidate.recheck is not None and _cold_recheck(candidate) is not candidate.recheck:
            continue
        retired = None

        def detach():
            nonlocal retired
            private = candidate.settling and type(candidate.pool) is OwnerScopedAgentPool
            options = {"settlement": True} if private else {}
            if candidate.targeted or candidate.recheck is not None:
                options["require_private"] = True
            retired = candidate.pool.detach_idle(
                candidate.key, candidate.version, candidate.used_at, blocking=False, **options,
            )
            return retired is not None

        options = {"closing": candidate.version} if candidate.settling else {}
        if candidate.recheck is not None:
            options["recheck_at"] = candidate.recheck.due
        if supervisor._registry.discard_idle(candidate.owner, candidate.observed_at, detach=detach, blocking=False,
                                             **options):
            if isinstance(retired, DetachedSettlement):
                scheduler = supervisor._owner_schedulers.get(id(candidate.agent))
                retired = replace(retired, runtime=getattr(scheduler, "runtime", None))
            detached.setdefault(candidate.pool, []).append(retired)
            early += candidate.early
            # 摘除即走主拍原退场收尾；随后的退场通知对同一实例只是空操作。
            release_owner_scheduler(supervisor, id(candidate.agent))
    candidates.clear()
    return early


def _retire_detached_owner_index(agent, observed_at):
    """只扫已摘除实例的私有索引栈。借用和重新归还由原池在条目锁内按摘除前的时刻复核。"""
    paths = getattr(agent, "home_paths", None)
    home = getattr(paths, "owner_home_dir", None)
    resolution = getattr(agent, "runtime_path_resolution", None)
    if not isinstance(home, Path) or not home.is_absolute() or not isinstance(resolution, RuntimePathResolution):
        return
    # 使用本实例构造时按实际工作区解析的原快照，不从 owner 的固定服务目录另猜索引根。
    if resolution.reason != "owner_home_runtime" or "subagent_workspace" in resolution.explicit_overrides:
        return
    workspace = resolution.paths.get("subagent_workspace")
    manager = getattr(agent, "subagents", None)
    if not isinstance(workspace, Path) or not workspace.is_relative_to(home) or ".." in workspace.parts:
        return
    if getattr(manager, "home_paths", None) is not paths or workspace != getattr(manager, "workspace", None):
        return
    index = getattr(getattr(manager, "persistence", None), "run_index", None)
    if index is None or index._owner_root is not None:
        return
    path = index.path
    if index.workspace == workspace:
        from ..io.sqlite_pool import retire_idle_connections

        retire_idle_connections(path=path, now=observed_at)


def _retire_detached_owner_capacity(agent, deferred=None):
    """容量库走共享的 SQLite 池，按该户路径换代；借用者仍可用到本次归还。"""
    from ..contracts.owner_capacity_residual import (
        OWNER_CAPACITY_DATABASE_NAME,
        OWNER_CAPACITY_V2_DATABASE_NAME,
        owner_capacity_directory,
    )
    from ..io.sqlite_pool import invalidate
    from ..user_space.kept_file_families import extract_user_owner_root

    paths = getattr(agent, "home_paths", None)
    manager = getattr(agent, "subagents", None)
    home = getattr(paths, "owner_home_dir", None)
    workspace = getattr(paths, "owner_workspace_dir", None)
    if (not isinstance(home, Path) or not home.is_absolute() or ".." in home.parts
            or workspace != home / "workspace" or getattr(manager, "home_paths", None) is not paths):
        return
    directory = owner_capacity_directory(workspace)
    index = getattr(getattr(manager, "persistence", None), "run_index", None)
    if getattr(index, "capacity_directory", directory) == directory:
        is_owner = extract_user_owner_root(Path(os.path.abspath(directory)).parts) is not None
        for name in (OWNER_CAPACITY_V2_DATABASE_NAME, OWNER_CAPACITY_DATABASE_NAME):
            path = directory / name
            if (is_owner or name == OWNER_CAPACITY_DATABASE_NAME) and not path.exists():
                continue
            if deferred is None:
                invalidate(path)
            else:
                deferred.append(("capacity", path))


def _retire_detached_owner_runtime_db(agent, deferred=None):
    """已判定可退场、已摘除实例的权威 runtime.db：关闭跨线程停放栈里该库的连接。

    停放连接不属于任何线程，也不随实例关闭；owner 不再常驻后只占缓存名额、FD 和连接内存。
    退役只换该库停放代次：仍借出的连接归还时直接关闭，下次需要时按原路径重开。不等待、不加锁。
    """
    paths = getattr(agent, "home_paths", None)
    home = getattr(paths, "owner_home_dir", None)
    manager = getattr(agent, "subagents", None)
    if not isinstance(home, Path) or not home.is_absolute() or getattr(manager, "home_paths", None) is not paths:
        return
    from ..runtime_db.recovery_guard import retire_parked_runtime_connections
    from ..runtime_db.schema import runtime_db_path

    # 只认本实例按自己 owner home 挂载的权威库，不从其它目录另猜。
    path = runtime_db_path(home)
    if getattr(getattr(manager, "runtime_db", None), "db_path", None) == path:
        absolute = Path(os.path.abspath(path))
        if deferred is None:
            retire_parked_runtime_connections(absolute)
        else:
            deferred.append(("runtime", absolute))


def _finish_parked_databases(pending):
    """续办上批未进入预算的连接换代。每个路径只尝试一次，失败留给原存储清退。"""
    from ..io.sqlite_pool import invalidate
    from ..runtime_db.recovery_guard import retire_parked_runtime_connections

    deadline = time.monotonic() + STORAGE_LANE_SLICE_MS / 1000
    while pending and time.monotonic() < deadline:
        kind, path = pending.pop()
        try:
            if kind == "capacity":
                invalidate(path)
            else:
                retire_parked_runtime_connections(path)
        except Exception as exc:
            _LOG.warning("GATEWAY_OWNER_DB_RETIRE_FAILED kind=%s error_type=%s", kind, type(exc).__name__)
    return time.monotonic()


def _finish_owner_retirement(supervisor, ready, detached, detach_stats, gate, facts_ms, seconds, slow_seconds,
                             observed_at):
    ready.wait()
    early, evict_ms = detach_stats
    started = time.monotonic()
    released = 0
    maintenance = getattr(supervisor, "_owner_retire_maintenance", None)
    pending = getattr(maintenance, "pending_databases", None)
    finish = getattr(getattr(supervisor, "_registry", None), "finish_settlement_close", None)
    deadline = started + STORAGE_LANE_SLICE_MS / 1000
    for pool, entries in detached.items():
        entries.reverse()
        while entries:
            entry = entries.pop()
            private = isinstance(entry, DetachedSettlement)
            runtime = entry.runtime if private else None
            if private:
                entry = entry.agent
            released += 1
            try:
                try:
                    pool.close_idle([entry])
                except Exception as exc:
                    _LOG.warning("GATEWAY_OWNER_RETIRE_CLOSE_FAILED error_type=%s detached=true", type(exc).__name__)
                    continue
                managed = pool is getattr(supervisor, "_managed_owner_pool", None)
                agent = entry.agent if managed else entry
                if time.monotonic() < deadline:
                    try:
                        _retire_detached_owner_index(agent, observed_at)
                    except Exception as exc:
                        _LOG.warning("GATEWAY_OWNER_INDEX_RETIRE_FAILED error_type=%s", type(exc).__name__)
                for clean in (_retire_detached_owner_runtime_db, _retire_detached_owner_capacity):
                    try:
                        if time.monotonic() < deadline:
                            clean(agent)
                        elif pending is not None:
                            clean(agent, pending)
                    except Exception as exc:
                        _LOG.warning("GATEWAY_OWNER_DB_RETIRE_FAILED lane=%s error_type=%s",
                                     clean.__name__, type(exc).__name__)
                if private:
                    # 仅独占冷代可走临时 worker 的拆环路径。先交接 DB 路径，且不得在池锁内关闭。
                    try:
                        agent.dispose_closed_settlement_references(runtime)
                    except Exception as exc:
                        _LOG.warning("GATEWAY_OWNER_RETIRE_DISPOSE_FAILED error_type=%s", type(exc).__name__)
            finally:
                if finish is not None:
                    finish(entry)
                agent = entry = runtime = None
    evict_close_ms = evict_ms + (time.monotonic() - started) * 1000
    gc_ms = trim_ms = 0.0
    if early and gate is not None:
        gate.note_owner_pressure_evictions(early)
    if released:
        interval = min(seconds, OWNER_MEMORY_PRESSURE_TRIM_SECONDS) if early else seconds
        gc_ms, trim_ms = _trim_heap_after_release(supervisor, interval)
    if facts_ms + evict_close_ms + gc_ms + trim_ms >= slow_seconds * 1000:
        _LOG.warning(
            "GATEWAY_OWNER_RETIRE_SLOW facts_ms=%.1f evict_close_ms=%.1f gc_ms=%.1f trim_ms=%.1f released=%d",
            facts_ms, evict_close_ms, gc_ms, trim_ms, released,
        )
    return time.monotonic()


def tick_owner_retirement(supervisor, *, slow_seconds: float) -> None:
    """主拍只轮转分页与 CAS，深查、关闭和堆归还共享同一条单飞车道。"""
    maintenance = getattr(supervisor, "_owner_retire_maintenance", None)
    future = maintenance.future if maintenance is not None else None
    now = time.monotonic()
    config = getattr(supervisor._base_agent, "config", None)
    seconds = float(getattr(config, "owner_agent_idle_seconds", 60.0))
    if future is not None:
        if not future.done():
            return
        maintenance.future = None
        try:
            result = job_result(future)
        except Exception as exc:
            _LOG.warning("GATEWAY_OWNER_RETIRE_FAILED phase=%s error_type=%s",
                         "check" if maintenance.checking else "finish", type(exc).__name__)
            supervisor._next_owner_retire_at = time.monotonic() + _OWNER_RETIRE_PERIOD_SECONDS
            return
        if maintenance.checking:
            candidates, gate, facts_ms = result
            # 先取得清理工位。提交失败时仍未摘除任何条目。
            ready, detached, detach_stats = threading.Event(), {}, [0, 0.0]
            maintenance.future = maintenance.executor.submit(
                _finish_owner_retirement, supervisor, ready, detached, detach_stats, gate, facts_ms, seconds,
                slow_seconds, now,
            )
            maintenance.checking = False
            started = time.monotonic()
            try:
                if seconds > 0:
                    detach_stats[0] = _detach_owner_retirement(supervisor, candidates, detached)
            finally:
                detach_stats[1] = (time.monotonic() - started) * 1000
                ready.set()
            return
        if maintenance.pending_databases:
            maintenance.future = maintenance.executor.submit(_finish_parked_databases, maintenance.pending_databases)
            return
        # 前一片尚未核查的冷候选已占席；下一拍仍按 75ms 单飞续做，不等下一次全池轮转。
        if not maintenance.targeted:
            resume = any(item.settling for item in maintenance.deferred)
            supervisor._next_owner_retire_at = result if resume else result + _OWNER_RETIRE_PERIOD_SECONDS
    if seconds <= 0:
        if maintenance is not None:
            maintenance.deferred.clear()
        return
    targeted = now < supervisor._next_owner_retire_at
    changed = []
    if targeted and not (maintenance and maintenance.targeted and maintenance.deferred):
        if maintenance and maintenance.deferred:
            return
        changed = _changed_settlements(supervisor, now)
        if not changed:
            return
    if maintenance is None:
        maintenance = supervisor._owner_retire_maintenance = _OwnerRetireMaintenance(
            DurableDaemonThreadPoolExecutor(max_workers=1, thread_name_prefix="bg-owner-retire"),
        )
    candidates = maintenance.deferred
    if not candidates:
        # 点查不改常规扫描周期；连续写回也不能让普通 owner 饥饿。
        maintenance.targeted = targeted
        candidates = changed if targeted else _scan_owner_retirement(supervisor, maintenance, seconds, now)
        maintenance.deferred = candidates
    if candidates:
        maintenance.checking = True
        maintenance.future = maintenance.executor.submit(_verify_owner_retirement, candidates, maintenance.kept_until)
    else:
        supervisor._next_owner_retire_at = time.monotonic() + _OWNER_RETIRE_PERIOD_SECONDS


def shutdown_owner_retirement(supervisor) -> None:
    maintenance = getattr(supervisor, "_owner_retire_maintenance", None)
    if maintenance is not None:
        # 已摘除的受管实例持有共享容量租约，已提交的关闭必须收尾。
        maintenance.executor.shutdown(wait=False, cancel_futures=maintenance.checking)
        supervisor._owner_retire_maintenance = None


_RECEIPT_MONTH_DIRECTORY = 'receipts-by-month'
_RECEIPT_SEGMENT_NAME = receipt_frames.RECEIPT_SEGMENT_NAME
_RECEIPT_PARTITION_MONTH = re.compile(r'[0-9]{4}(?:0[1-9]|1[0-2])')


_RECEIPT_STAGING_DIRECTORY = 'receipt-locator-staging'
_RECEIPT_STAGING_FILE = 'unpublished.sqlite3'
_RECEIPT_STAGING_NAMES = (_RECEIPT_STAGING_FILE + '-journal', _RECEIPT_STAGING_FILE)
# Gateway 服务目录不计入 owner 配额。未完成的捕获放在计费的 owner 数据边界。
_RECEIPT_CAPTURE_DIRECTORY = ('data', 'gateway-receipt-staging')
_RECEIPT_CAPTURE_PLAN = 'progress.json'
_RECEIPT_CAPTURE_TEMP = 'writing'
_RECEIPT_PUBLICATION_INTENT = ('archive', 'receipts-publication.json')
# 规范终态、三份投影、结算标记及三份流记录。
_RECEIPT_CAPTURE_MEMBERS = tuple(f'member-{index}' for index in range(8))
_RECEIPT_PENDING_TERMINAL_FIELDS = ('execution_unknown', 'replay_pending', 'outbox_pending', 'delivery_pending',
                                    'unconsumed')
# 所有者暂存目录逐月清理所用的最早月份序号。
_FIRST_STAGING_MONTH = 1970 * 12


@dataclass(frozen=True)
class GatewayReceiptStagingRetention:
    days: int = 0
    max_entries: int = 0
    max_bytes: int = 0

    def __post_init__(self):
        if any(type(value) is not int or value < 0 for value in (self.days, self.max_entries, self.max_bytes)):
            raise ValueError('invalid_gateway_receipt_staging_retention')

    @property
    def enabled(self):
        return bool(self.days or self.max_entries or self.max_bytes)


def _staging_family(directory):
    family = {}
    for suffix in ('-wal', '-shm'):
        try:
            os.stat(_RECEIPT_STAGING_FILE + suffix, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            continue
        raise DataCorruptionError('gateway_receipt_staging_unexpected_wal')
    for name in _RECEIPT_STAGING_NAMES:
        try:
            info = os.stat(name, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            continue
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or (hasattr(os, 'geteuid') and info.st_uid != os.geteuid())):
            raise DataCorruptionError('gateway_receipt_staging_family_untrusted')
        family[name] = info
    return family


def _unlink_staging_family(directory, family):
    # 持同一封存锁。任一暂存 inode 在核验后改变时整族保留。
    if _staging_family(directory) != family:
        raise BlockingIOError(errno.EAGAIN, 'gateway_receipt_staging_identity_changed')
    for name in family:
        os.unlink(name, dir_fd=directory)
    os.fsync(directory)


def _prepare_receipt_locator_stage(paths, index, staging_time, *, stage_month=None):
    if staging_time is None:
        descriptor, temporary = tempfile.mkstemp(prefix=f'.{index.name}.rebuild-', dir=index.parent)
        os.close(descriptor)
        return Path(temporary)
    month = stage_month or datetime.fromtimestamp(staging_time, timezone.utc).strftime('%Y%m')
    parts = ('archive', _RECEIPT_STAGING_DIRECTORY, month)
    directory = open_directory_beneath(paths.root, parts, create=True, mode=0o700, require_dir_fd=True)
    try:
        family = _staging_family(directory)
        if _RECEIPT_STAGING_FILE not in family:
            if family:
                _unlink_staging_family(directory, family)
            descriptor = os.open(_RECEIPT_STAGING_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                                 0o600, dir_fd=directory)
            os.close(descriptor)
    finally:
        os.close(directory)
    return paths.root.joinpath(*parts, _RECEIPT_STAGING_FILE)


def prune_gateway_receipt_staging_slice(paths, policy, *, now, max_entries, max_ms, cursor=None, deadline=None):
    """在既有封存选举锁内，从最近月份起按配置保留从未发表的定位草稿。"""
    result = {'complete': True, 'cursor': {}, 'scanned_entries': 0, 'removed_entries': 0, 'removed_bytes': 0}
    if not policy.enabled:
        return result
    root = paths.root / 'archive' / _RECEIPT_STAGING_DIRECTORY
    if not root.exists():
        return result
    if (type(max_entries) is not int or max_entries < 1 or not math.isfinite(now)
            or not math.isfinite(max_ms) or max_ms <= 0):
        raise ValueError('invalid_gateway_receipt_staging_budget')
    current = datetime.fromtimestamp(now, timezone.utc)
    latest = current.year * 12 + current.month - 1
    policy_key = [policy.days, policy.max_entries, policy.max_bytes, latest]
    position = cursor if isinstance(cursor, dict) and cursor.get('policy') == policy_key else {}
    month = position.get('month', latest)
    kept = position.get('kept', 0)
    size = position.get('bytes', 0)
    if (type(month) is not int or not _FIRST_STAGING_MONTH - 1 <= month <= latest
            or type(kept) is not int or kept < 0 or type(size) is not int or size < 0):
        raise ValueError('invalid_gateway_receipt_staging_cursor')
    max_age = policy.days * 86400
    local_deadline = time.monotonic() + max_ms / 1000
    deadline = local_deadline if deadline is None else min(local_deadline, deadline)
    with locked_json_path(paths.root / 'archive' / 'receipts-maintenance', blocking=False):
        check_io_deadline(deadline)
        # 发布前或 locator 失去覆盖时不清理草稿。这里不会代替原封存阶段重建。
        manifest = _read_receipt_manifest(paths)
        witness = manifest.get('last_segment', {}).get('locator_path')
        if not isinstance(witness, str) or not witness:
            return {**result, 'deferred_reason': 'committed_receipt_locator_witness_unavailable'}
        row = _sealed_receipt_row(paths, witness, deadline=deadline)
        if row is None or row[0] != manifest['last_segment']['name']:
            raise GatewayArchiveCoveragePending('committed tail lacks its validated locator witness')
        while month >= _FIRST_STAGING_MONTH and result['scanned_entries'] < max_entries:
            if time.monotonic() >= deadline:
                break
            year, offset = divmod(month, 12)
            name = f'{year:04d}{offset + 1:02d}'
            try:
                directory = open_directory_beneath(paths.root, ('archive', _RECEIPT_STAGING_DIRECTORY, name),
                                                   require_dir_fd=True)
            except FileNotFoundError:
                directory = None
            if directory is not None:
                try:
                    family = _staging_family(directory)
                    if family:
                        amount = sum(info.st_size for info in family.values())
                        newest = max(info.st_mtime for info in family.values())
                        expires = max_age > 0 and now - newest > max_age
                        exceeds = ((policy.max_entries > 0 and kept >= policy.max_entries)
                                   or (policy.max_bytes > 0 and size + amount > policy.max_bytes))
                        if expires or exceeds:
                            _unlink_staging_family(directory, family)
                            result['removed_entries'] += 1
                            result['removed_bytes'] += amount
                            parent = open_directory_beneath(paths.root, ('archive', _RECEIPT_STAGING_DIRECTORY),
                                                            require_dir_fd=True)
                            try:
                                if os.path.samestat(os.fstat(directory), os.stat(name, dir_fd=parent, follow_symlinks=False)):
                                    try:
                                        os.rmdir(name, dir_fd=parent)
                                    except OSError as error:
                                        if error.errno not in (errno.ENOTEMPTY, errno.EEXIST, errno.ENOENT):
                                            raise
                                    else:
                                        os.fsync(parent)
                            finally:
                                os.close(parent)
                        else:
                            kept += 1
                            size += amount
                finally:
                    os.close(directory)
            result['scanned_entries'] += 1
            month -= 1
    result['complete'] = month < _FIRST_STAGING_MONTH
    if not result['complete']:
        result['cursor'] = {'policy': policy_key, 'month': month, 'kept': kept, 'bytes': size}
    return result


def _receipt_segment_parts(segment):
    parts = tuple(segment.split('/')) if isinstance(segment, str) else ()
    if len(parts) == 1 and _RECEIPT_SEGMENT_NAME.fullmatch(parts[0]):
        return ('archive', *parts)
    if (len(parts) == 3 and parts[0] == _RECEIPT_MONTH_DIRECTORY
            and _RECEIPT_PARTITION_MONTH.fullmatch(parts[1]) and _RECEIPT_SEGMENT_NAME.fullmatch(parts[2])):
        return ('archive', *parts)
    raise DataCorruptionError('gateway_archive_segment_locator_invalid')


def _receipt_segment_name(sequence, month=''):
    filename = receipt_frames.receipt_segment_filename(sequence)
    return f'{_RECEIPT_MONTH_DIRECTORY}/{month}/{filename}' if month else filename


def _receipt_partition_ranges(manifest, sequence):
    ranges = manifest.get('partition_ranges', [])
    if not isinstance(ranges, list) or len(ranges) > 12000:
        raise DataCorruptionError('gateway_archive_partition_ranges_invalid')
    previous = 0
    for item in ranges:
        if (not isinstance(item, list) or len(item) != 2 or type(item[0]) is not int
                or not previous < item[0] < sequence or not isinstance(item[1], str)
                or item[1] and not _RECEIPT_PARTITION_MONTH.fullmatch(item[1])):
            raise DataCorruptionError('gateway_archive_partition_ranges_invalid')
        previous = item[0]
    return ranges


def _read_receipt_manifest(paths):
    raw = read_bytes_beneath(paths.root, ('archive', 'receipts-manifest.json'),
                             max_bytes=_RECEIPT_MAX_FILE_BYTES, require_dir_fd=True)
    manifest = json.loads(raw) if raw is not None else {}
    if not isinstance(manifest, dict):
        raise DataCorruptionError('gateway_archive_manifest_shape_invalid')
    if manifest:
        require_schema_generation(manifest)
    return manifest


def _locator_has_manifest_tail(connection, manifest):
    last = manifest.get('last_segment', {})
    path = last.get('locator_path')
    if path is None:
        return True  # 旧 manifest 未记录发表见证，沿原兼容语义。
    if not isinstance(path, str) or not path or not isinstance(last.get('name'), str):
        raise DataCorruptionError('gateway_archive_locator_witness_invalid')
    return connection.execute('SELECT segment FROM receipts WHERE path=?', (path,)).fetchone() == (last['name'],)


_RECEIPT_ROW_SQL = 'SELECT segment,offset,length,digest FROM receipts WHERE path=?'
_RECEIPT_COLUMNS = frozenset(('path', 'segment', 'offset', 'length', 'digest'))
_RECEIPT_TABLE_SQL = ('CREATE TABLE IF NOT EXISTS receipts(path TEXT PRIMARY KEY, segment TEXT NOT NULL, '
                      'offset INTEGER NOT NULL, length INTEGER NOT NULL, digest TEXT NOT NULL)')


def _receipt_segment_stamp(info):
    return f'{info.st_dev}:{info.st_ino}:{info.st_size}:{info.st_mtime_ns}:{info.st_ctime_ns}'


def _decode_receipt_frame(encoded, *, expected=None):
    """Keep the legacy corruption category at the gateway boundary, outside the physical codec."""
    try:
        return receipt_frames.decode_receipt_frame(encoded, expected=expected)
    except receipt_frames.InvalidReceiptFrame as exc:
        raise DataCorruptionError(str(exc)) from exc


def _append_rebuilt_segment(connection, paths, segment, *, byte_limit, offset, generation, deadline):
    """读取一个段内位置页；跨预算的单行以小片保存在原 locator 草稿。"""
    parts = _receipt_segment_parts(segment)
    directory = open_directory_beneath(paths.root, parts[:-1], require_dir_fd=True)
    try:
        fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(fd, 'rb') as source:
            before = os.fstat(source.fileno())
            current = _receipt_segment_stamp(before)
            if (not stat.S_ISREG(before.st_mode) or before.st_nlink != 1
                    or not 0 < before.st_size <= _RECEIPT_MAX_SEGMENT_BYTES or offset >= before.st_size
                    or generation and generation != current):
                raise DataCorruptionError('gateway_archive_segment_missing_or_invalid')
            source.seek(offset)
            prefix = connection.execute('SELECT MIN(offset) FROM rebuild_fragment').fetchone()[0]
            rows, consumed, fragment, clear_prefix = [], 0, b'', False
            while len(rows) < 128 and offset + consumed < before.st_size and consumed < byte_limit:
                # 调用方已准入本页，首条有界读取可以完成；时限只阻止开始下一条。
                if consumed and time.monotonic() >= deadline:
                    break
                start = offset + consumed
                line_start = start if prefix is None else prefix
                line_limit = min(2 * _RECEIPT_MAX_FILE_BYTES - (start - line_start), byte_limit - consumed)
                if line_limit <= 0:
                    raise DataCorruptionError('gateway_archive_record_size_invalid')
                line = source.readline(line_limit)
                if not line:
                    raise DataCorruptionError('gateway_archive_segment_missing_or_invalid')
                consumed += len(line)
                if not line.endswith(b'\n'):
                    if offset + consumed == before.st_size or len(line) < line_limit:
                        raise DataCorruptionError('gateway_archive_segment_missing_or_invalid')
                    fragment = line
                    break
                if prefix is not None:
                    chunks = connection.execute('SELECT raw FROM rebuild_fragment ORDER BY offset')
                    line = b''.join([*(row[0] for row in chunks), line])
                    prefix, clear_prefix = None, True
                frame = _decode_receipt_frame(line)
                rows.append((frame.path, segment, line_start, len(line), frame.digest))
            if (_receipt_segment_stamp(os.fstat(source.fileno())) != current
                    or _receipt_segment_stamp(os.stat(parts[-1], dir_fd=directory, follow_symlinks=False)) != current):
                raise DataCorruptionError('gateway_archive_segment_changed_during_read')
            end = offset + consumed
            return rows, end, current, end == before.st_size, fragment, clear_prefix
    finally:
        os.close(directory)


def _verify_rebuilt_manifest_tail(paths, manifest, segment, generation, length, records):
    from ..common.nofollow_fs import open_readonly_file_beneath

    parts = _receipt_segment_parts(segment)
    with os.fdopen(open_readonly_file_beneath(paths.root, parts), 'rb') as source:
        before = os.fstat(source.fileno())
        if _receipt_segment_stamp(before) != generation or before.st_size != length:
            raise DataCorruptionError('gateway_archive_segment_changed_during_read')
        # Manifest 的整段摘要只在原小段读完后复核一次，单段上限 8 MiB。
        digest = hashlib.file_digest(source, 'sha256').hexdigest()
        if (_receipt_segment_stamp(os.fstat(source.fileno())) != generation
                or _receipt_segment_stamp(paths.root.joinpath(*parts).lstat()) != generation):
            raise DataCorruptionError('gateway_archive_segment_changed_during_read')
    expected = {'name': segment, 'bytes': length, 'records': records, 'sha256': digest}
    if any(manifest['last_segment'].get(key) != value for key, value in expected.items()):
        raise DataCorruptionError('gateway_archive_segment_manifest_mismatch')



def _prepare_rebuild_progress(connection, fingerprint, sequence):
    with connection:
        connection.execute('BEGIN')
        connection.execute(_RECEIPT_TABLE_SQL)
        connection.execute(
            'CREATE TABLE IF NOT EXISTS rebuild_progress '
            '(id INTEGER PRIMARY KEY CHECK(id=1), fingerprint TEXT NOT NULL, next_seq INTEGER NOT NULL)',
        )
        connection.execute('CREATE TABLE IF NOT EXISTS rebuild_segment_progress '
                           '(id INTEGER PRIMARY KEY CHECK(id=1), next_offset INTEGER, generation TEXT, '
                           'records INTEGER, first_path TEXT)')
        connection.execute('CREATE TABLE IF NOT EXISTS rebuild_fragment (offset INTEGER PRIMARY KEY, raw BLOB)')
    row = connection.execute('SELECT fingerprint,next_seq FROM rebuild_progress WHERE id=1').fetchone()
    if row is not None and row[0] == fingerprint and type(row[1]) is int and 1 <= row[1] <= sequence:
        position = connection.execute(
            'SELECT next_offset,generation,records,first_path FROM rebuild_segment_progress WHERE id=1'
        ).fetchone()
        return row[1], position or (0, '', 0, '')
    if row is not None:
        raise DataCorruptionError('gateway_archive_draft_manifest_changed')
    return 1, (0, '', 0, '')


def _rebuild_receipt_index(paths, index, *, corrupt_identity=None, staging_time=None, rebuild_budget=None):
    """分段和段内字节位置共同续扫。每页只在原证据确认后短提交，全部覆盖才发表。"""
    from ..io.sqlite_pool import open_budgeted_sqlite

    manifest = _read_receipt_manifest(paths)
    require_schema_generation(manifest)
    sequence, count = manifest.get('next_seq'), manifest.get('segment_count')
    if type(sequence) is not int or type(count) is not int or count < 0 or sequence != count + 1:
        raise DataCorruptionError('gateway_archive_sequence_invalid')
    ranges = _receipt_partition_ranges(manifest, sequence)
    start_keys = [item[0] for item in ranges]
    stage_month = next((month for _, month in reversed(ranges) if month), None)
    max_segments, max_bytes, deadline = rebuild_budget or (sequence, math.inf, math.inf)
    explicit_stage = staging_time is not None or bool(ranges)
    if rebuild_budget is not None and staging_time is None:
        staging_time = (index.parent / 'receipts-manifest.json').stat().st_mtime
    check_io_deadline(deadline)
    temporary = _prepare_receipt_locator_stage(paths, index, staging_time, stage_month=stage_month)
    fingerprint = hashlib.sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest()
    retain_draft = False
    publish_legacy_witness = False
    try:
        # 私有草稿沿原维护锁单写；超过扫描时限后只收尾已验证的有界页，SQLite 不等待争用。
        connection = open_budgeted_sqlite(temporary, timeout=0.0)
        try:
            number, position = _prepare_rebuild_progress(connection, fingerprint, sequence)
            offset, generation, records, first_path = position
            examined = consumed = 0
            while number < sequence and examined < max_segments and consumed < max_bytes:
                if time.monotonic() >= deadline:
                    break
                selected = bisect_right(start_keys, number) - 1
                month = ranges[selected][1] if selected >= 0 else ''
                segment = _receipt_segment_name(number, month)
                rows, end, stamp, complete, fragment, clear_prefix = _append_rebuilt_segment(
                    connection, paths, segment, offset=offset, generation=generation,
                    byte_limit=min(max_bytes - consumed, _RECEIPT_MAX_SEGMENT_BYTES), deadline=deadline,
                )
                consumed += end - offset
                records += len(rows)
                if rows and not first_path:
                    first_path = rows[0][0]
                offset, generation = end, stamp
                if complete:
                    examined += 1
                    number += 1
                    if number < sequence:
                        offset, generation, records, first_path = 0, '', 0, ''
                with connection:
                    if clear_prefix:
                        connection.execute('DELETE FROM rebuild_fragment')
                    if fragment:
                        connection.execute('INSERT INTO rebuild_fragment VALUES (?,?)', (end - len(fragment), fragment))
                    connection.executemany('INSERT OR REPLACE INTO receipts VALUES(?,?,?,?,?)', rows)
                    connection.execute('INSERT OR REPLACE INTO rebuild_progress VALUES (1,?,?)', (fingerprint, number))
                    connection.execute('INSERT OR REPLACE INTO rebuild_segment_progress VALUES (1,?,?,?,?)',
                                       (offset, generation, records, first_path))
            retain_draft = number < sequence or time.monotonic() >= deadline
            if not retain_draft:
                # 最后一段的 SHA 校验是单独准入的有界工作，校验完沿原发表流程收尾。
                if count:
                    selected = bisect_right(start_keys, count) - 1
                    month = ranges[selected][1] if selected >= 0 else ''
                    segment = _receipt_segment_name(count, month)
                    _verify_rebuilt_manifest_tail(paths, manifest, segment, generation, offset, records)
                if explicit_stage and first_path and 'locator_path' not in manifest['last_segment']:
                    manifest['last_segment']['locator_path'] = first_path
                    publish_legacy_witness = True
                if not _locator_has_manifest_tail(connection, manifest):
                    raise DataCorruptionError('gateway_archive_locator_witness_invalid')
                current = _read_receipt_manifest(paths)
                if hashlib.sha256(json.dumps(current, sort_keys=True).encode()).hexdigest() != fingerprint:
                    raise DataCorruptionError('gateway_archive_draft_manifest_changed')
                with connection:
                    connection.execute('BEGIN')
                    connection.execute('DROP TABLE rebuild_fragment')
                    connection.execute('DROP TABLE rebuild_segment_progress')
                    connection.execute('DROP TABLE rebuild_progress')
        finally:
            connection.close()
        if retain_draft:
            raise GatewayArchiveCoveragePending(
                'archive locator rebuild awaits a complete source page or publication',
                scanned_entries=examined, consumed_bytes=consumed,
            )
        if index.is_symlink() or index.parent.is_symlink():
            raise DataCorruptionError('gateway_archive_index_symlink')
        if corrupt_identity is not None:
            _quarantine_receipt_index(paths, index, corrupt_identity)
        os.replace(temporary, index)
        directory = open_directory_beneath(paths.root, ('archive',), require_dir_fd=True)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
        if publish_legacy_witness:
            write_bytes_atomic_beneath(paths.root, ('archive', 'receipts-manifest.json'),
                                       json.dumps(manifest, sort_keys=True).encode())
        return examined, consumed
    except FileNotFoundError as exc:
        raise DataCorruptionError('gateway_archive_segment_missing_or_invalid') from exc
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise DataCorruptionError('gateway_archive_segment_invalid') from exc
    except BlockingIOError as exc:
        # 源页检查到期时保留已提交的段内锚点。实际争用/I/O 保留原错误分类。
        retain_draft = True
        if not isinstance(exc, GatewayArchiveCoveragePending) and time.monotonic() >= deadline:
            raise GatewayArchiveCoveragePending('archive locator rebuild deadline expired') from exc
        raise
    finally:
        if not retain_draft:
            temporary.unlink(missing_ok=True)



def _quarantine_receipt_index(paths, index, expected_identity):
    """原维护锁内保留确认损坏的派生库族；不打开主库 FD，不碰规范分段。"""
    from ..io.sqlite_probe import _require_no_local_database_handles

    _require_no_local_database_handles(index)
    parent = open_directory_beneath(paths.root, ('archive',), require_dir_fd=True)
    day = destination = -1
    try:
        sources = []
        for suffix in ('-wal', '-shm', '-journal', ''):
            name = index.name + suffix
            try:
                info = os.stat(name, dir_fd=parent, follow_symlinks=False)
            except FileNotFoundError:
                if not suffix:
                    raise BlockingIOError('receipt index disappeared before quarantine') from None
                continue
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.geteuid():
                raise DataCorruptionError('GATEWAY_ARCHIVE_INDEX_QUARANTINE_UNSAFE: require owned single-link regular index family; effect_outcome=not_started; next_action=inspect index paths')
            identity = info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns
            if not suffix and identity != expected_identity:
                raise BlockingIOError('receipt index changed before quarantine')
            sources.append((name, identity))
        day = open_directory_beneath(paths.root, ('archive', 'receipts-index-quarantine',
            time.strftime('%Y-%m-%d', time.gmtime())), create=True, mode=0o700, require_dir_fd=True)
        token = uuid.uuid4().hex
        os.mkdir(token, mode=0o700, dir_fd=day)
        destination = os.open(token, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=day)
        for name, identity in sources:
            info = os.stat(name, dir_fd=parent, follow_symlinks=False)
            if (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns) != identity:
                raise BlockingIOError('receipt index family changed before quarantine')
            os.rename(name, name, src_dir_fd=parent, dst_dir_fd=destination)
        os.fsync(destination)
        os.fsync(parent)
    finally:
        for descriptor in (destination, day, parent):
            if descriptor >= 0:
                os.close(descriptor)


# LLM: 正常读不取维护锁；缺库/缺schema时非阻塞竞选，锁内重核，写者必须已持同一维护锁。
# 函数用途: 打开同一Gateway归档索引，必要时从已提交段一次性恢复定位投影。
def _receipt_index(paths, *, writable=False, staging_time=None, rebuild_budget=None, rebuild_stats=None):
    from ..io.sqlite_pool import close_sqlite_on_error, open_budgeted_sqlite
    if not writable:
        raise ValueError("gateway receipt index maintenance requires write authority")
    deadline = rebuild_budget[2] if rebuild_budget is not None else None

    def timeout():
        return 0.05 if deadline is None else min(0.05, max(0.0, deadline - time.monotonic()))

    check_io_deadline(deadline)
    connection = None
    index = paths.root / 'archive' / 'receipts-index.sqlite3'
    if index.is_symlink() or index.parent.is_symlink():
        raise DataCorruptionError('gateway_archive_index_symlink')
    if index.exists():
        from ..io.sqlite_probe import require_plain_sqlite_files
        require_plain_sqlite_files(index, beneath=paths.root)
        info = index.lstat()
        identity = info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns
        try:
            connection = open_budgeted_sqlite(index, index.absolute().as_uri() + '?mode=rw',
                                         uri=True, timeout=timeout())
            columns = {row[1] for row in connection.execute('PRAGMA table_info(receipts)')}
        except sqlite3.DatabaseError as error:
            if connection is not None:
                connection.close()
            code = getattr(error, 'sqlite_errorcode', None)
            if type(code) is not int or code & 0xFF not in {sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB}:
                raise
            if not (index.parent / 'receipts-manifest.json').exists():
                raise DataCorruptionError('GATEWAY_ARCHIVE_INDEX_REBUILD_SOURCE_UNAVAILABLE: committed manifest missing; effect_outcome=not_started; next_action=preserve index and inspect canonical archive') from error
            # 先完整核验并构建规范分段投影，再隔离坏库并发表；重建失败不动原坏证据。
            examined, consumed = _rebuild_receipt_index(paths, index, corrupt_identity=identity,
                                                       staging_time=staging_time, rebuild_budget=rebuild_budget)
            if rebuild_stats is not None:
                rebuild_stats.update(scanned_entries=examined, bytes=consumed)
            return open_budgeted_sqlite(index, index.absolute().as_uri() + '?mode=rw', uri=True, timeout=timeout())
        except BaseException:
            if connection is not None:
                connection.close()
            raise
        try:
            if (columns >= _RECEIPT_COLUMNS
                    and _locator_has_manifest_tail(connection, _read_receipt_manifest(paths))):
                return connection
        except BaseException:
            connection.close()
            raise
        connection.close()
    if (index.parent / 'receipts-manifest.json').exists():
        examined, consumed = _rebuild_receipt_index(paths, index, staging_time=staging_time,
                                                   rebuild_budget=rebuild_budget)
        if rebuild_stats is not None:
            rebuild_stats.update(scanned_entries=examined, bytes=consumed)
        return open_budgeted_sqlite(index, index.absolute().as_uri() + '?mode=rw', uri=True, timeout=timeout())
    if not index.exists():
        descriptor = os.open(index, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0), 0o600)
        os.close(descriptor)
    with close_sqlite_on_error(open_budgeted_sqlite(index, str(index), timeout=timeout())) as connection:
        connection.execute(_RECEIPT_TABLE_SQL)
        return connection


class GatewayArchiveCoveragePending(BlockingIOError):
    def __init__(self, reason: str, *, scanned_entries=0, consumed_bytes=0):
        self.scanned_entries = scanned_entries
        self.consumed_bytes = consumed_bytes
        state = 'staged_partial' if consumed_bytes else 'not_started'
        super().__init__(errno.EAGAIN, f'GATEWAY_ARCHIVE_INDEX_PENDING: {reason}; '
                         f'effect_outcome={state}; next_action=retry after archive maintenance')


class _ReceiptLocatorSchemaIncompatible(GatewayArchiveCoveragePending):
    def __init__(self):
        super().__init__('incompatible locator schema')


def _receipt_read_deadline(deadline=None):
    from .io import gateway_cleanup_deadline

    cleanup_deadline = gateway_cleanup_deadline()
    if cleanup_deadline is not None:
        return cleanup_deadline if deadline is None else min(deadline, cleanup_deadline)
    return deadline


def _sealed_receipt_row(paths, relative: str, *, deadline=None, wait_for_index: bool = False):
    from ..io.readonly_sqlite import ProjectionReadUnavailableError, readonly_sqlite_connection

    parts = Path(relative).parts
    if not parts or any(part in ('..', '.') for part in parts) or Path(relative).is_absolute():
        raise ValueError('invalid_gateway_receipt_path')
    check_io_deadline(deadline)
    manifest = paths.root / 'archive' / 'receipts-manifest.json'
    try:
        manifest_info = manifest.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(manifest_info.st_mode) or manifest_info.st_nlink != 1:
        raise DataCorruptionError('gateway_archive_manifest_not_single_link_regular')
    index = manifest.with_name('receipts-index.sqlite3')
    # 规范投影使用 rollback journal。对异常 WAL 家族不打开 SQLite，避免只读连接创建共享内存旁车。
    for suffix in ('-wal', '-shm'):
        try:
            index.with_name(index.name + suffix).lstat()
        except FileNotFoundError:
            continue
        raise DataCorruptionError('GATEWAY_ARCHIVE_INDEX_CORRUPT: unexpected WAL sidecars; '
                                  'effect_outcome=not_started; next_action=inspect archive index in maintenance')
    from .runtime_file_retention import _archive_index_connection

    try:
        with _archive_index_connection(index, readonly_sqlite_connection, deadline=deadline,
                                       wait_for_index=wait_for_index) as connection:
            try:
                row = connection.execute(_RECEIPT_ROW_SQL, (relative,)).fetchone()
                if row is not None:
                    return row
                manifest = _read_receipt_manifest(paths)
                if manifest.get('last_segment', {}).get('locator_path') is None:
                    return None
                # 缺主键时，在同一 SQLite 读代复核尾段发表，避免跨写者代次把未覆盖当作真缺失。
                connection.execute('BEGIN')
                row = connection.execute(_RECEIPT_ROW_SQL, (relative,)).fetchone()
                if row is None and not _locator_has_manifest_tail(connection, manifest):
                    raise GatewayArchiveCoveragePending('committed partition awaits locator publication')
                return row
            except sqlite3.OperationalError as exc:
                if getattr(exc, 'sqlite_errorcode', None) == sqlite3.SQLITE_ERROR:
                    columns = {row[1] for row in connection.execute('PRAGMA table_info(receipts)')}
                    if not columns >= _RECEIPT_COLUMNS:
                        raise _ReceiptLocatorSchemaIncompatible() from exc
                raise
    except ProjectionReadUnavailableError as exc:
        if isinstance(exc.__cause__, FileNotFoundError):
            raise GatewayArchiveCoveragePending('committed manifest has no locator') from exc
        raise
    except sqlite3.DatabaseError as exc:
        code = getattr(exc, 'sqlite_errorcode', None)
        if type(code) is int and code & 0xFF in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            raise BlockingIOError(errno.EAGAIN, 'gateway_archive_index_busy') from exc
        raise DataCorruptionError('GATEWAY_ARCHIVE_INDEX_CORRUPT: invalid locator; '
                                  'effect_outcome=not_started; next_action=inspect archive index in maintenance') from exc


def _packed_terminal_bytes(paths, relative, deadline, *, wait_for_index: bool = False):
    directory, _, name = relative.rpartition("/")
    from .runtime_file_retention import (
        is_gateway_terminal_segment_key,
        lookup_gateway_terminal_segment,
    )

    if directory == "input_receipts" or not is_gateway_terminal_segment_key(directory, name):
        return None
    return lookup_gateway_terminal_segment(paths, directory, name, deadline=deadline,
                                           wait_for_index=wait_for_index)


def lookup_sealed_terminal_stamp(paths, directory, name, *, deadline):
    """新段明确无此键才查旧回执；正文读口允许的损坏回退不能用于确认指纹。"""
    from .runtime_file_retention import lookup_gateway_terminal_segment

    stamp = lookup_gateway_terminal_segment(paths, directory, name, deadline=deadline, stamp_only=True)
    if stamp is not None:
        return stamp
    relative = f'{directory}/{name}'
    row = _sealed_receipt_row(paths, relative, deadline=deadline)
    return _read_sealed_receipt_row(paths, relative, row, deadline=deadline, stamp_only=True)


def _lookup_legacy_sealed_receipt(paths, relative, *, deadline):
    row = _sealed_receipt_row(paths, relative, deadline=deadline)
    return _read_sealed_receipt_row(paths, relative, row, deadline=deadline)


def lookup_sealed_receipt(paths, relative: str, *, no_repair: bool = True, deadline=None,
                          wait_for_index: bool = False) -> bytes | None:
    """从已提交封存段读取原回执，不初始化或修复定位器。"""
    from ..user_space import kept_files

    deadline = _receipt_read_deadline(deadline)
    check_io_deadline(deadline)
    if kept_files.is_enabled(paths.root, scope="gateway") and not kept_files.has_archive(paths.root):
        return None
    wait_options = {"wait_for_index": True} if wait_for_index else {}
    try:
        packed = _packed_terminal_bytes(paths, relative, deadline, **wait_options)
    except (DataCorruptionError, FileNotFoundError):
        row = _sealed_receipt_row(paths, relative, deadline=deadline, **wait_options)
        if row is None:
            raise
        # 旧段读取失败时保留触发回退的新段异常上下文。
        return _read_sealed_receipt_row(paths, relative, row, deadline=deadline)
    if packed is not None:
        return packed
    row = _sealed_receipt_row(paths, relative, deadline=deadline, **wait_options)
    return _read_sealed_receipt_row(paths, relative, row, deadline=deadline)


def _read_sealed_receipt_row(paths, relative, row, *, deadline, isolate_permission=False, stamp_only=False):
    if row is None:
        return None
    segment, offset, length, digest = row
    parts = _receipt_segment_parts(segment)
    if (not isinstance(digest, str)
            or type(offset) is not int or offset < 0 or type(length) is not int
            or not 0 < length <= 2 * _RECEIPT_MAX_FILE_BYTES):
        raise DataCorruptionError('gateway_archive_index_invalid')
    check_io_deadline(deadline)
    parents = [] if stamp_only else None
    directory = open_directory_beneath(paths.root, parts[:-1], require_dir_fd=True, observations=parents)
    descriptor = -1
    try:
        descriptor = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        before = os.fstat(descriptor)
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
            raise DataCorruptionError('gateway_archive_segment_not_single_link_regular')
        os.lseek(descriptor, offset, os.SEEK_SET)
        encoded = bytearray()
        while len(encoded) < length:
            check_io_deadline(deadline)
            block = os.read(descriptor, length - len(encoded))
            if not block:
                break
            encoded.extend(block)
        after = os.fstat(descriptor)
        if (after.st_nlink != 1 or (after.st_size, after.st_mtime_ns, after.st_ctime_ns)
                != (before.st_size, before.st_mtime_ns, before.st_ctime_ns)):
            raise _ReceiptArchiveRecordChanged('gateway_archive_segment_changed_during_read')
        if len(encoded) != length:
            raise DataCorruptionError('gateway_archive_segment_record_truncated')
        body = _decode_receipt_frame(encoded, expected=(relative, digest)).body
        check_io_deadline(deadline)
        if stamp_only:
            # 旧段不含原件 mtime。只在路径仍指向刚核过摘要的已提交段时，用段时间提示投影新鲜度。
            try:
                current = _committed_receipt_segment_generation(paths, relative, segment)
            except _ReceiptArchiveRecordUnreadable as exc:
                raise DataCorruptionError("gateway_archive_segment_stamp_unreadable") from exc
            if current != (tuple(parents), _receipt_segment_stamp(after), after.st_ctime_ns):
                raise _ReceiptArchiveRecordChanged("gateway_archive_segment_changed_during_read")
            check_io_deadline(deadline)
            return {"size": len(body), "mtime_ns": after.st_mtime_ns}
        return body
    except PermissionError as error:
        if isolate_permission:
            raise _ReceiptArchiveRecordUnreadable(relative, error) from error
        raise
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        os.close(directory)


def sealed_receipt_exists(paths, relative: str, *, probe_seconds: float | None = None,
                          archive_wait_deadline: float | None = None) -> bool:
    """只核对现有定位器的主键，缺覆盖按原只读诊断上报。"""
    deadline = _receipt_read_deadline(archive_wait_deadline)
    # 先给旧定位器一次主键探针，避免新版分段读取大帧耗完本拍。
    now = time.monotonic()
    if probe_seconds is not None and deadline is not None:
        legacy_deadline = max((now + deadline) / 2, now + probe_seconds)
    else:
        check_io_deadline(deadline)
        legacy_deadline = (now + deadline) / 2 if deadline is not None else None
    legacy_error = None
    try:
        if _sealed_receipt_row(paths, relative, deadline=legacy_deadline) is not None:
            return True
    except (DataCorruptionError, OSError, StoreSchemaNewerError, ValueError) as exc:
        legacy_error = exc
    check_io_deadline(deadline)
    archive_options = {} if archive_wait_deadline is None else {"wait_for_index": True}
    if _packed_terminal_bytes(paths, relative, deadline, **archive_options) is not None:
        return True
    if legacy_error is not None:
        raise legacy_error
    return False


def gateway_terminal_exists(
    paths, name: str, *, include_sealed: bool = True, probe_seconds: float | None = None,
    archive_wait_deadline: float | None = None,
) -> bool:
    """优先检查热终态；活领取的恢复扫描可以跳过封存索引。"""
    from ..user_space import kept_files

    if include_sealed and probe_seconds is None:
        check_io_deadline(_receipt_read_deadline(archive_wait_deadline))
    canonical = paths.terminal / name
    if kept_files.active_ref(canonical) is not None:
        if kept_files.exists(canonical):
            return True
        if not include_sealed or not kept_files.has_archive(paths.root):
            return False
        archive_options = {} if archive_wait_deadline is None else {"archive_wait_deadline": archive_wait_deadline}
        return sealed_receipt_exists(
            paths, str(canonical.relative_to(paths.root)), probe_seconds=probe_seconds, **archive_options,
        )
    try:
        info = canonical.lstat()
    except FileNotFoundError:
        archive_options = {} if archive_wait_deadline is None else {"archive_wait_deadline": archive_wait_deadline}
        return include_sealed and sealed_receipt_exists(
            paths, str(canonical.relative_to(paths.root)), probe_seconds=probe_seconds, **archive_options,
        )
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise DataCorruptionError("规范终态存在性要求原单链接普通文件")
    return True


def _loose_terminal_chunks(paths, request_id):
    return (folder / f'{request_id}.chunks.jsonl' for folder in (paths.done, paths.failed, paths.responses))


class _ReceiptArchiveRecordUnreadable(Exception):
    def __init__(self, relative, error):
        super().__init__(relative)
        self.relative = relative
        self.error_type = type(error).__name__


class _ReceiptArchiveRecordChanged(DataCorruptionError):
    """读取期间归档段发生变化，维护需要重新确认。"""


def _record_receipt_archive_isolation(result, error):
    errors = result['isolated_errors']
    if len(errors) < STORAGE_LANE_SLICE_ENTRIES:
        errors.append({'path': error.relative, 'error_type': error.error_type, 'effect_outcome': 'not_started',
                       'reason': 'receipt_archive_record_unreadable'})


def _materialize_maintenance_receipt(relative, load):
    try:
        return load()
    except _ReceiptArchiveRecordChanged as error:
        raise BlockingIOError(errno.EAGAIN, 'gateway_archive_segment_changed_during_read') from error
    except (DataCorruptionError, FileNotFoundError, ValueError) as error:
        raise _ReceiptArchiveRecordUnreadable(relative, error) from error


def _read_maintenance_receipt_record(paths, relative, row, *, deadline):
    return _materialize_maintenance_receipt(
        relative, lambda: _read_sealed_receipt_row(paths, relative, row, deadline=deadline, isolate_permission=True))


def _read_packed_maintenance_receipt(paths, relative, deadline):
    from .runtime_file_retention import (
        _ROW,
        _read_row,
        _segment_index,
        _segment_lookup,
        is_gateway_terminal_segment_key,
    )

    directory, _, name = relative.rpartition('/')
    if not is_gateway_terminal_segment_key(directory, name):
        return None
    with _segment_index(paths, deadline=deadline) as index:
        row = _segment_lookup(paths, index, _ROW, (directory, name))
    check_io_deadline(deadline)
    if row is not None:
        return _materialize_maintenance_receipt(relative, lambda: _read_row(paths, row, relative, deadline=deadline))
    return None


def _matching_reconciled_archived_chunks(paths, chunks, deadline):
    for candidate in chunks:
        parts = candidate.relative_to(paths.root).parts
        loose = read_bytes_beneath(paths.root, parts, max_bytes=_RECEIPT_MAX_FILE_BYTES, require_dir_fd=True)
        if loose is not None:
            relative = '/'.join(parts)
            sealed = _read_packed_maintenance_receipt(paths, relative, deadline)
            if sealed is None:
                locator_row = _sealed_receipt_row(paths, relative, deadline=deadline)
                sealed = _read_maintenance_receipt_record(paths, relative, locator_row, deadline=deadline)
            if sealed == loose:
                yield parts


def _retire_archived_turn_record(paths, relative, request_id, before, deadline, result):
    from ..user_space import kept_files
    from .io import (
        gateway_terminal_references_drained,
        retire_gateway_turn_transition,
        try_gateway_turn_transition,
    )

    deadline = _receipt_read_deadline(deadline)
    chunks = tuple(candidate for candidate in _loose_terminal_chunks(paths, request_id)
                   if os.path.lexists(candidate))
    kept_chunks = tuple(candidate for candidate in _loose_terminal_chunks(paths, request_id)
                        if kept_files.active_ref(candidate) is not None and kept_files.exists(candidate))

    def read_terminal():
        # 定位器故障仍由车道重试。只隔离明确行的物化或正文解码错误。
        packed = _read_packed_maintenance_receipt(paths, relative, deadline)
        raw = packed
        if raw is None:
            locator_row = _sealed_receipt_row(paths, relative, deadline=deadline)
            if locator_row is None:
                raise BlockingIOError(errno.EAGAIN, 'gateway_archive_terminal_locator_row_changed')
            raw = _read_maintenance_receipt_record(paths, relative, locator_row, deadline=deadline)
        row = _materialize_maintenance_receipt(relative, lambda: json.loads(raw))
        return row, raw, packed is not None

    def retire_chunks(row, packed):
        if (not (chunks or kept_chunks) or packed or not supports_sealed_chunk_replay(row)
                or not gateway_terminal_references_drained(paths, request_id, row)):
            return
        # 先核完本行关联段。任何一份归档证明未决时保留整行的锁与原件。
        if chunks:
            matching = tuple(_matching_reconciled_archived_chunks(paths, chunks, deadline))
            check_io_deadline(deadline)
            for parts in matching:
                directory = open_directory_beneath(paths.root, parts[:-1], require_dir_fd=True)
                try:
                    os.unlink(parts[-1], dir_fd=directory)
                finally:
                    os.close(directory)
                result['retired_chunks'] += 1
        if kept_chunks:
            kept_refs = []
            for candidate in kept_chunks:
                ref = kept_files.active_ref(candidate)
                if ref is not None:
                    kept_refs.append((candidate, ref))
            snapshot = kept_files.read_batch(
                paths.root, [(ref.family.name, ref.key) for _, ref in kept_refs], scope='gateway',
            )
            cas_items = []
            for candidate, ref in kept_refs:
                entry = snapshot.get((ref.family.name, ref.key))
                if entry is None:
                    continue
                chunk_relative = candidate.relative_to(paths.root).as_posix()
                sealed = _read_packed_maintenance_receipt(paths, chunk_relative, deadline)
                if sealed is None:
                    locator_row = _sealed_receipt_row(paths, chunk_relative, deadline=deadline)
                    if locator_row is None:
                        continue
                    sealed = _read_maintenance_receipt_record(paths, chunk_relative, locator_row, deadline=deadline)
                if sealed == entry[0]:
                    cas_items.append((ref.family.name, ref.key, entry[2]))
            check_io_deadline(deadline)
            if cas_items:
                deleted = kept_files.delete_batch_cas(paths.root, cas_items, scope='gateway', durable=True)
                result['retired_chunks'] += len(deleted)

    with try_gateway_turn_transition(paths, request_id, create=False) as existing:
        if existing:
            row, _, packed = read_terminal()
            if _aged_archived_terminal(row, request_id, before):
                check_io_deadline(deadline)
                retire_chunks(row, packed)
                if retire_gateway_turn_transition(paths, request_id):
                    result['retired_locks'] += 1
            return
    if not (chunks or kept_chunks):
        return
    # 未取到的原门也可能持线程锁，离开后才能尝试固定回放门。
    row, raw, packed = read_terminal()
    if packed or not _aged_archived_terminal(row, request_id, before) or not supports_sealed_chunk_replay(row):
        return
    with try_gateway_turn_transition(paths, request_id) as replay:
        if replay:
            _, current_raw, current_packed = read_terminal()
            if current_raw == raw and not current_packed:
                retire_chunks(row, current_packed)


def retire_archived_gateway_turn_locks_slice(paths, *, before, max_entries, max_ms, resume_after='', deadline=None):
    """只从现有归档主键续读，按确切原终态持有原 inode 后逐个清退。"""
    from ..io.readonly_sqlite import ProjectionReadUnavailableError, readonly_sqlite_connection
    from .io import gateway_lock_writers_drained

    result = {'scanned_entries': 0, 'retired_locks': 0, 'retired_chunks': 0, 'complete': False,
              'resume_after': resume_after, 'errors': [], 'isolated_errors': []}
    archive = paths.root / 'archive'
    if not gateway_lock_writers_drained(paths) or not (archive / 'receipts-manifest.json').exists():
        return {**result, 'complete': True, 'resume_after': ''}
    if max_entries <= 0 or max_ms <= 0:
        return result
    local_deadline = time.monotonic() + max_ms / 1000
    deadline = local_deadline if deadline is None else min(local_deadline, deadline)
    if time.monotonic() >= deadline:
        return result
    prefix = paths.terminal.relative_to(paths.root).as_posix() + '/'
    upper = prefix[:-1] + '0'
    start = resume_after if resume_after.startswith(prefix) else prefix
    loaded_locator = False
    try:
        with readonly_sqlite_connection(archive / 'receipts-index.sqlite3', blocking=False, deadline=deadline,
                                        require_private_directory=False) as connection:
            connection.execute('BEGIN')
            columns = {row[1] for row in connection.execute('PRAGMA table_info(receipts)')}
            if not columns >= _RECEIPT_COLUMNS:
                raise _ReceiptLocatorSchemaIncompatible()
            entries = connection.execute(
                'SELECT path FROM receipts WHERE path > ? AND path < ? ORDER BY path LIMIT ?',
                (start, upper, max_entries + 1),
            ).fetchall()
        loaded_locator = True
        for (relative,) in entries[:max_entries]:
            if time.monotonic() >= deadline:
                return result
            result['scanned_entries'] += 1
            filename = relative[len(prefix):]
            if not filename.endswith('.json') or Path(filename).name != filename:
                result['resume_after'] = relative
                continue
            request_id = filename.removesuffix('.json')
            try:
                _retire_archived_turn_record(paths, relative, request_id, before, deadline, result)
            except _ReceiptArchiveRecordUnreadable as error:
                _record_receipt_archive_isolation(result, error)
            result['resume_after'] = relative
        if len(entries) <= max_entries:
            result.update(complete=True, resume_after='')
    except (OSError, ValueError, sqlite3.DatabaseError, DataCorruptionError) as exc:
        incompatible = isinstance(exc, _ReceiptLocatorSchemaIncompatible)
        budget_expired = (isinstance(exc, BlockingIOError) and not incompatible
                          or isinstance(exc, ProjectionReadUnavailableError)
                          and exc.reason == 'projection_read_deadline')
        if budget_expired and time.monotonic() >= deadline:
            return result
        result['errors'].append({'error_type': type(exc).__name__, 'reason': 'archived_turn_lock_proof_unavailable'})
        result['locator_unavailable'] = incompatible or not loaded_locator
    return result


def _aged_archived_terminal(row, request_id, before):
    if not isinstance(row, dict):
        return False
    completed = row.get('completed_at')
    return (row.get('id') == request_id and row.get('schema_version') == 'gateway_terminal_request.v1'
            and row.get('turn_phase') == 'closed'
            and row.get('status') in ('done', 'completed', 'work_pending', 'failed', 'cancelled', 'interrupted')
            and type(completed) in (int, float) and math.isfinite(completed) and 0 < completed < before
            and not any(row.get(key) for key in _RECEIPT_PENDING_TERMINAL_FIELDS))


# 仅供发布前按单条记录隔离超大源文件，不得用于掩盖段发表、索引或系统调用错误。
class _ReceiptSourceDeferred(Exception):
    def __init__(self, request_id: str, reason: str, relative: str) -> None:
        super().__init__(reason)
        self.request_id = request_id
        self.reason = reason
        self.relative = relative


class _ReceiptRetirementConflict(Exception):
    """已发表删除意图与当前来源或定位不再一致。"""


class _ReceiptCaptureChanged(DataCorruptionError):
    """派生暂存正文已丢失或换代，规范源仍可重新捕获。"""


def _optional_receipt_paths(paths, canonical):
    from .recovery import _terminal_projection_marker_path

    key = canonical.stem
    return (paths.done / canonical.name, paths.failed / canonical.name,
            paths.responses / canonical.name, _terminal_projection_marker_path(paths, key),
            *_loose_terminal_chunks(paths, key))


def _snapshot_generation(snapshot):
    if snapshot is None:
        return None
    return snapshot.parents, _receipt_segment_stamp(snapshot.stat), snapshot.changed_ns


def _receipt_generation(paths, parts, *, archive_relative=None):
    return _receipt_generation_at(paths.root, parts, archive_relative=archive_relative)


def _receipt_generation_at(root, parts, *, archive_relative=None):
    parents = []
    try:
        directory = open_directory_beneath(root, parts[:-1], require_dir_fd=True, observations=parents)
    except FileNotFoundError:
        return None
    try:
        return _receipt_leaf_generation(directory, parts[-1], tuple(parents))
    except PermissionError as error:
        if archive_relative is not None:
            raise _ReceiptArchiveRecordUnreadable(archive_relative, error) from error
        raise
    finally:
        os.close(directory)


def _receipt_leaf_generation(directory, name, parents):
    try:
        info = os.stat(name, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise DataCorruptionError('gateway_archive_member_not_single_link_regular')
    return parents, _receipt_segment_stamp(info), info.st_ctime_ns


def _read_receipt_source(paths, key, relative):
    try:
        return read_bytes_snapshot_beneath(paths.root, Path(relative).parts, max_bytes=_RECEIPT_MAX_FILE_BYTES,
                                         require_dir_fd=True)
    except ManagedFileReadLimitExceeded as exc:
        raise _ReceiptSourceDeferred(key, 'source_exceeds_read_limit', relative) from exc


@dataclass
class _ReceiptBundle:
    canonical: Path
    row: dict | None = None
    members: dict = field(default_factory=dict)
    captured: dict = field(default_factory=dict)
    archive_generation: tuple | None = None
    records: dict = field(default_factory=dict)
    segments: dict = field(default_factory=dict)
    retirement: dict | None = None
    partial: bool = False

    @property
    def key(self):
        return self.canonical.stem

    @property
    def weight(self):
        return sum(map(len, self.captured.values()))

    def discard_archive_proof(self):
        self.archive_generation = None
        self.records.clear()
        self.segments.clear()


def _receipt_source_in_flight(paths, canonical):
    from .io import gateway_record_exists

    return gateway_record_exists(paths.inbox / canonical.name) or gateway_record_exists(paths.processing / canonical.name)


def _receipt_source_eligible(paths, bundle, before):
    from .recovery import _terminal_projection_marker_matches

    canonical = bundle.canonical
    return (_aged_archived_terminal(bundle.row, bundle.key, before)
            and not _receipt_source_in_flight(paths, canonical)
            and (bundle.partial or _terminal_projection_marker_matches(paths, canonical)))


def _receipt_members(paths, canonical):
    # 同时登记缺席成员，后续出现新投影或流文件即使主件没变也要丢弃旧证明。
    members, parents = {}, {}
    with ExitStack() as resources:
        for path in (canonical, *_optional_receipt_paths(paths, canonical)):
            relative = path.relative_to(paths.root)
            parent = relative.parts[:-1]
            if parent not in parents:
                identities = []
                try:
                    directory = open_directory_beneath(paths.root, parent, require_dir_fd=True, observations=identities)
                except FileNotFoundError:
                    parents[parent] = None
                else:
                    resources.callback(os.close, directory)
                    parents[parent] = directory, tuple(identities)
            opened = parents[parent]
            members[relative.as_posix()] = (None if opened is None
                                            else _receipt_leaf_generation(opened[0], relative.name, opened[1]))
    return members


def _receipt_generation_from_json(value):
    return (tuple(map(tuple, value[0])), value[1], value[2]) if value is not None else None


def _write_receipt_capture_leaf(directory, name, body):
    # 固定临时名。中断最多留下一个可回收草稿，下一次仍沿同一目录 FD 处理。
    descriptor = os.open(_RECEIPT_CAPTURE_TEMP, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW,
                         0o600, dir_fd=directory)
    with os.fdopen(descriptor, 'wb') as stream:
        stream.write(body)
        stream.flush()
        os.fsync(stream.fileno())
    _receipt_leaf_generation(directory, name, ())
    os.replace(_RECEIPT_CAPTURE_TEMP, name, src_dir_fd=directory, dst_dir_fd=directory)


@dataclass(frozen=True)
class _StagedReceiptBody:
    root: Path
    parts: tuple[str, ...]
    size: int
    digest: str
    generation: tuple

    def __len__(self):
        return self.size

    def read(self):
        try:
            snapshot = read_bytes_snapshot_beneath(self.root, self.parts, max_bytes=_RECEIPT_MAX_FILE_BYTES,
                                                   require_dir_fd=True)
        except (FileNotFoundError, ManagedFileReadLimitExceeded) as error:
            raise _ReceiptCaptureChanged('gateway_archive_capture_body_changed') from error
        if (snapshot is None or _snapshot_generation(snapshot) != self.generation
                or len(snapshot.content) != self.size or hashlib.sha256(snapshot.content).hexdigest() != self.digest):
            raise _ReceiptCaptureChanged('gateway_archive_capture_body_changed')
        return snapshot.content


def _captured_receipt_bytes(body):
    return body.read() if isinstance(body, _StagedReceiptBody) else body


def _captured_receipt_digest(body):
    return body.digest if isinstance(body, _StagedReceiptBody) else hashlib.sha256(body).hexdigest()


class _ReceiptCaptureCheckpoint:
    """原归档锁下一个 owner 保留一个请求。成员正文按叶追加，进度页仅写小型身份与证明。"""

    def __init__(self, paths, owner_root, config):
        self.paths, self.owner_root, self.config = paths, owner_root, config
        self.state = {}
        self.generation = None

    def load(self):
        try:
            snapshot = read_bytes_snapshot_beneath(self.owner_root, (*_RECEIPT_CAPTURE_DIRECTORY, _RECEIPT_CAPTURE_PLAN),
                                                   max_bytes=_RECEIPT_MAX_FILE_BYTES, require_dir_fd=True)
        except (FileNotFoundError, ManagedFileReadLimitExceeded):
            return
        self.generation = _snapshot_generation(snapshot)
        if snapshot is not None:
            try:
                state = json.loads(snapshot.content)
                if isinstance(state, dict) and require_schema_generation(state) == 1:
                    self.state = state
            except (ValueError, UnicodeDecodeError):
                return

    def _root_identity(self):
        gateway = directory_generation(self.paths.root)
        owner = directory_generation(self.owner_root)
        return [list(owner[:2]), list(gateway[:2])] if gateway is not None and owner is not None else None

    def progress(self):
        request, bodies = self.state.get('request'), self.state.get('bodies')
        proof = self.state.get('archive_proof', {})
        records = proof.get('records', {}) if isinstance(proof, dict) else None
        if not isinstance(request, str) or not isinstance(bodies, dict) or not isinstance(records, dict):
            return None
        return {'request': request, 'captured_members': len(bodies),
                'verified_members': len(records),
                'fingerprint': hashlib.sha256(json.dumps(self.state, sort_keys=True).encode()).hexdigest()}

    def restore(self, locator, retirements, before):
        state = self.state
        name = state.get('request')
        if (state.get('roots') != self._root_identity() or not isinstance(name, str)
                or not name.endswith('.json') or Path(name).name != name):
            return None, None
        canonical = self.paths.terminal / name
        try:
            observed = _receipt_members(self.paths, canonical)
            bundle = (_read_receipt_retirement(self.paths, retirements, canonical)
                      if state.get('retirement') else _ReceiptBundle(canonical, members=observed))
            members = {relative: _receipt_generation_from_json(value)
                       for relative, value in state['members'].items()}
            if (bundle is None or bundle.members != members or not _receipt_retirement_current(bundle, observed)
                    or observed[canonical.relative_to(self.paths.root).as_posix()] is None):
                return canonical, None
            bundle.row = state.get('terminal')
            if bundle.retirement is None:
                for relative, leaf in zip(members, _RECEIPT_CAPTURE_MEMBERS):
                    body = state['bodies'].get(relative)
                    if body is not None and members[relative] is not None:
                        size, digest = body
                        parts = (*_RECEIPT_CAPTURE_DIRECTORY, leaf)
                        generation = _receipt_generation_at(self.owner_root, parts)
                        if (generation is None or type(size) is not int or not 0 <= size <= _RECEIPT_MAX_FILE_BYTES
                                or not isinstance(digest, str) or not re.fullmatch(r'[a-f0-9]{64}', digest)):
                            return canonical, None
                        bundle.captured[relative] = _StagedReceiptBody(self.owner_root, parts, size, digest, generation)
                if bundle.weight > _RECEIPT_MAX_SEGMENT_BYTES // 2:
                    return canonical, None
                if canonical.relative_to(self.paths.root).as_posix() not in bundle.captured:
                    return canonical, None
                if not _receipt_source_eligible(self.paths, bundle, before):
                    return canonical, None
            proof = state.get('archive_proof')
            if locator is not None and proof:
                bundle.archive_generation = tuple(map(_receipt_generation_from_json, proof['generation']))
                bundle.records = {relative: tuple(row) for relative, row in proof['records'].items()
                                  if relative in members and members[relative] is not None}
                bundle.segments = {segment: _receipt_generation_from_json(generation)
                                   for segment, generation in proof['segments'].items()}
                if not self._proof_matches_sources(bundle) or not _receipt_archive_proof_current(
                        self.paths, locator, bundle, _receipt_archive_generation(self.paths)):
                    bundle.discard_archive_proof()
        except (AttributeError, DataCorruptionError, IndexError, KeyError, TypeError, ValueError):
            # 暂存是可再建的前像，格式损坏时保留原件并让后续扫描重新读取。
            return canonical, None
        return canonical, bundle

    @staticmethod
    def _proof_matches_sources(bundle):
        if {row[0] for row in bundle.records.values()} != set(bundle.segments):
            return False
        if bundle.retirement is not None:
            return all(bundle.retirement['records'].get(relative) == list(row)
                       for relative, row in bundle.records.items())
        return all(relative in bundle.captured and _captured_receipt_digest(bundle.captured[relative]) == row[3]
                   for relative, row in bundle.records.items())

    def save(self, bundle):
        from ..user_space.owner_quota import (
            OwnerQuotaChange,
            OwnerQuotaLockContention,
            OwnerQuotaUnavailable,
            RetainedCopyHeadroom,
            owner_quota_enforcer_from_policy,
        )

        state, writes, keep = {}, {}, set()
        if bundle is not None:
            members = json.loads(json.dumps(bundle.members))
            prefix = {'schema_generation': 1, 'request': bundle.canonical.name, 'roots': self._root_identity(),
                      'members': members, 'retirement': bundle.retirement is not None}
            same_source = all(self.state.get(key) == value for key, value in prefix.items())
            prior = self.state.get('bodies', {}) if same_source else {}
            bodies = {}
            if bundle.retirement is None:
                for relative, leaf in zip(members, _RECEIPT_CAPTURE_MEMBERS):
                    if relative in bundle.captured:
                        keep.add(leaf)
                        body_info = prior.get(relative)
                        if body_info is None:
                            body = bundle.captured[relative]
                            body_info = [len(body), _captured_receipt_digest(body)]
                            writes[leaf] = _captured_receipt_bytes(body)
                        bodies[relative] = body_info
            state = {**prefix, 'bodies': bodies}
            if bundle.row is not None:
                # 只保留准入需要的小型结构字段，冷恢复不反复打开大型终态正文。
                state['terminal'] = {field: bundle.row.get(field) for field in (
                    'id', 'schema_version', 'turn_phase', 'status', 'completed_at',
                )}
                state['terminal'].update((field, bool(bundle.row.get(field)))
                                         for field in _RECEIPT_PENDING_TERMINAL_FIELDS)
                if supports_sealed_chunk_replay(bundle.row):
                    state['terminal']['client_capabilities'] = {
                        'chunk_replay_protocol': bundle.row['client_capabilities']['chunk_replay_protocol'],
                    }
            if bundle.archive_generation and bundle.records:
                state['archive_proof'] = json.loads(json.dumps({'generation': bundle.archive_generation,
                                                               'records': bundle.records, 'segments': bundle.segments}))
            keep.add(_RECEIPT_CAPTURE_PLAN)
            if state != self.state:
                writes[_RECEIPT_CAPTURE_PLAN] = json.dumps(state, separators=(',', ':')).encode()
        directory_path = self.owner_root.joinpath(*_RECEIPT_CAPTURE_DIRECTORY)
        removals = []
        try:
            directory = open_directory_beneath(self.owner_root, _RECEIPT_CAPTURE_DIRECTORY, require_dir_fd=True)
        except FileNotFoundError:
            pass
        else:
            try:
                removals = [name for name in (_RECEIPT_CAPTURE_TEMP, _RECEIPT_CAPTURE_PLAN, *_RECEIPT_CAPTURE_MEMBERS)
                            if name not in keep and _receipt_leaf_generation(directory, name, ()) is not None]
            finally:
                os.close(directory)
        if not (writes or removals):
            return None
        changes = [OwnerQuotaChange(directory_path / name, None) for name in removals]
        if writes and _RECEIPT_CAPTURE_TEMP not in removals:
            changes.append(OwnerQuotaChange(directory_path / _RECEIPT_CAPTURE_TEMP, None))
        changes.extend(OwnerQuotaChange(directory_path / name, len(body)) for name, body in writes.items())
        try:
            gate = owner_quota_enforcer_from_policy(self.owner_root, config=self.config)
            with gate.admission(blocking=False) as admission:
                admission.check(changes, retained_copy=bool(writes), reclaimable=not writes,
                                staging_bytes=sum(map(len, writes.values())))
                self._commit(writes, removals)
        except RetainedCopyHeadroom:
            return 'retained_copy_headroom'
        except OwnerQuotaLockContention:
            return 'owner_quota_busy'
        except OwnerQuotaUnavailable as error:
            return error.reason_code or 'owner_quota_unavailable'
        self.state = state
        self.generation = _receipt_generation_at(self.owner_root, (*_RECEIPT_CAPTURE_DIRECTORY, _RECEIPT_CAPTURE_PLAN))
        return None

    def _commit(self, writes, removals):
        directory = open_directory_beneath(self.owner_root, _RECEIPT_CAPTURE_DIRECTORY, create=bool(writes),
                                           mode=0o700, require_dir_fd=True)
        try:
            plan = writes.get(_RECEIPT_CAPTURE_PLAN)
            bodies = {name: body for name, body in writes.items() if name != _RECEIPT_CAPTURE_PLAN}
            # 改写任何旧成员前先取消旧检查点的可见性。热原件及段仍由原归档协议保留。
            if any(_receipt_leaf_generation(directory, name, ()) is not None for name in bodies):
                if _receipt_leaf_generation(directory, _RECEIPT_CAPTURE_PLAN, ()) is not None:
                    os.unlink(_RECEIPT_CAPTURE_PLAN, dir_fd=directory)
                    os.fsync(directory)
            for name in removals:
                if _receipt_leaf_generation(directory, name, ()) is not None:
                    os.unlink(name, dir_fd=directory)
            for name, body in bodies.items():
                _write_receipt_capture_leaf(directory, name, body)
            if bodies:
                os.fsync(directory)
            if plan is not None:
                _write_receipt_capture_leaf(directory, _RECEIPT_CAPTURE_PLAN, plan)
            os.fsync(directory)
        finally:
            os.close(directory)


def _capture_receipt_bundle(paths, bundle, before, deadline):
    from .io import validated_gateway_request_fingerprint

    check_io_deadline(deadline)
    canonical = bundle.canonical
    if not bundle.members:
        if _receipt_source_in_flight(paths, canonical):
            return False
        relative = canonical.relative_to(paths.root).as_posix()
        snapshot = _read_receipt_source(paths, bundle.key, relative)
        if snapshot is None:
            return False
        try:
            bundle.row = json.loads(snapshot.content)
        except (ValueError, UnicodeDecodeError):
            return False
        if not _receipt_source_eligible(paths, bundle, before):
            return False
        validated_gateway_request_fingerprint(bundle.row, bundle.key)
        bundle.members = _receipt_members(paths, canonical)
        if bundle.members[relative] != _snapshot_generation(snapshot):
            return False
        bundle.captured[relative] = snapshot.content
    elif (not _receipt_source_eligible(paths, bundle, before)
          or _receipt_members(paths, canonical) != bundle.members):
        return False
    for relative, generation in bundle.members.items():
        if generation is None or relative in bundle.captured:
            continue
        check_io_deadline(deadline)
        snapshot = _read_receipt_source(paths, bundle.key, relative)
        if _snapshot_generation(snapshot) != generation:
            return False
        bundle.captured[relative] = snapshot.content
        if bundle.weight > _RECEIPT_MAX_SEGMENT_BYTES // 2:
            raise _ReceiptSourceDeferred(bundle.key, 'bundle_exceeds_segment_budget',
                                         canonical.relative_to(paths.root).as_posix())
    return True


# LLM: 段先fsync发布，再manifest，最后一次SQLite事务发布全部定位；任何失败之前不删原件。
# 函数用途: 将本拍多请求准确前像合并为一份不可变私有段。
def _publish_first_flat_locator(paths, rows):
    from ..io.sqlite_pool import open_budgeted_sqlite

    index = paths.root / 'archive' / 'receipts-index.sqlite3'
    temporary = _prepare_receipt_locator_stage(paths, index, None)
    try:
        with closing(open_budgeted_sqlite(temporary, timeout=0.0)) as connection:
            connection.execute(_RECEIPT_TABLE_SQL)
            with connection:
                connection.executemany('INSERT OR REPLACE INTO receipts VALUES(?,?,?,?,?)', rows)
        os.replace(temporary, index)
        directory = open_directory_beneath(paths.root, ('archive',), require_dir_fd=True)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        temporary.unlink(missing_ok=True)


def _recover_unpublished_receipt_rows(existing, encoded, groups):
    """只认当前热前像逐字节完整覆盖的悬空请求组，保留原段物理位置。"""
    offset, recovered, seen = 0, [], set()
    while offset < len(existing):
        first_end = existing.find(b'\n', offset, offset + 2 * _RECEIPT_MAX_FILE_BYTES)
        try:
            key = json.loads(existing[offset:first_end])['request_id'] if first_end != -1 else None
            start, end, rows = groups[key]
        except (KeyError, TypeError, ValueError) as error:
            raise DataCorruptionError('gateway_archive_unindexed_segment_source_unconfirmed') from error
        if key in seen or not existing.startswith(encoded[start:end], offset):
            raise DataCorruptionError('gateway_archive_unindexed_segment_source_unconfirmed')
        seen.add(key)
        recovered.extend((relative, segment, position - start + offset, length, digest)
                         for relative, segment, position, length, digest in rows)
        offset += end - start
    if not recovered:
        raise DataCorruptionError('gateway_archive_unindexed_segment_empty')
    return recovered


def _read_receipt_publication_intent(paths, sequence):
    raw = read_bytes_beneath(paths.root, _RECEIPT_PUBLICATION_INTENT, max_bytes=_RECEIPT_MAX_FILE_BYTES,
                             require_dir_fd=True)
    if raw is None:
        return None
    intent = json.loads(raw)
    require_schema_generation(intent)
    if intent['sequence'] != sequence:
        return None
    name = _receipt_segment_parts(intent['segment'])[-1]
    if int(_RECEIPT_SEGMENT_NAME.fullmatch(name)[1]) != sequence:
        raise DataCorruptionError('gateway_archive_publication_intent_sequence_conflict')
    return intent


def _recover_planned_receipt_rows(paths, existing, intent, source_proof):
    from .io import try_gateway_turn_transition

    before, guarded_sources, publication_turns = source_proof
    if hashlib.sha256(existing).hexdigest() != intent['sha256']:
        raise DataCorruptionError('gateway_archive_unindexed_segment_digest_changed')
    rows, members_seen, terminal_rows = [], {}, {}
    offset = 0
    for line in existing.splitlines(keepends=True):
        if not line.endswith(b'\n') or len(line) > 2 * _RECEIPT_MAX_FILE_BYTES:
            raise DataCorruptionError('gateway_archive_unindexed_segment_record_invalid')
        record = receipt_frames.receipt_fields(line)
        key, relative, digest = record['request_id'], record['path'], record['digest']
        if not isinstance(key, str) or not key or Path(key).name != key or key in ('.', '..'):
            raise DataCorruptionError('gateway_archive_unindexed_segment_request_invalid')
        members = members_seen.setdefault(key, set())
        if relative in members:
            raise DataCorruptionError('gateway_archive_unindexed_segment_member_repeated')
        members.add(relative)
        terminal = paths.terminal / f'{key}.json'
        if relative == terminal.relative_to(paths.root).as_posix():
            terminal_rows[key] = json.loads(receipt_frames.receipt_body(record))
        rows.append((relative, intent['segment'], offset, len(line), digest))
        offset += len(line)
    if not rows or not (set(members_seen) == set(terminal_rows) == set(intent['sources'])):
        raise DataCorruptionError('gateway_archive_unindexed_segment_members_incomplete')
    # 这一页在第一次发表时已受原件条数与段上限约束。重试沿原来的精确分区和页边界收尾。
    for key, saved in intent['sources'].items():
        members = {relative: _receipt_generation_from_json(value) for relative, value in saved.items()}
        bundle = _ReceiptBundle(paths.terminal / f'{key}.json', row=terminal_rows[key], members=members)
        if key not in guarded_sources and not publication_turns.enter_context(try_gateway_turn_transition(paths, key)):
            raise BlockingIOError(errno.EAGAIN, 'gateway_archive_unindexed_segment_source_busy')
        if (members_seen[key] != {relative for relative, value in members.items() if value is not None}
                or _receipt_members(paths, bundle.canonical) != members
                or not _receipt_source_eligible(paths, bundle, before)):
            raise DataCorruptionError('gateway_archive_unindexed_segment_source_changed')
    return rows


def _publish_receipt_segment(paths, bundles, source_proof=None, *, partition_time=None, certify_locator=False,
                             rebuild_budget=None):
    manifest_path = paths.root / 'archive' / 'receipts-manifest.json'
    manifest = _read_receipt_manifest(paths) or {'schema_generation': 1, 'next_seq': 1, 'segment_count': 0}
    sequence = manifest['next_seq']
    if type(sequence) is not int or sequence < 1:
        raise DataCorruptionError('gateway_archive_sequence_invalid')
    month = datetime.fromtimestamp(partition_time, timezone.utc).strftime('%Y%m') if partition_time is not None else ''
    ranges = _receipt_partition_ranges(manifest, sequence)
    segment = _receipt_segment_name(sequence, month)
    parts = _receipt_segment_parts(segment)
    intent = _read_receipt_publication_intent(paths, sequence)
    existing = None
    if intent is not None:
        original_parts = _receipt_segment_parts(intent['segment'])
        existing = read_bytes_beneath(paths.root, original_parts, max_bytes=_RECEIPT_MAX_SEGMENT_BYTES,
                                      require_dir_fd=True)
        if existing is not None:
            segment, parts = intent['segment'], original_parts
            month = parts[-2] if len(parts) > 2 else ''
        else:
            intent = None
    if existing is None:
        existing = read_bytes_beneath(paths.root, parts, max_bytes=_RECEIPT_MAX_SEGMENT_BYTES, require_dir_fd=True)
    if month != (ranges[-1][1] if ranges else ''):
        manifest['partition_ranges'] = [*ranges, [sequence, month]]
    encoded, index_rows, groups = bytearray(), [], {}
    for key, bundle in bundles:
        start, first_row = len(encoded), len(index_rows)
        for relative, body in bundle:
            line, digest = receipt_frames.encode_receipt_frame(relative, key, body)
            index_rows.append((relative, segment, len(encoded), len(line), digest))
            encoded.extend(line)
        groups[key] = (start, len(encoded), index_rows[first_row:])
    if len(encoded) > _RECEIPT_MAX_SEGMENT_BYTES:
        raise ValueError('gateway_receipt_segment_budget_exceeded')
    recovering = existing is not None
    if existing is not None and existing != bytes(encoded):
        if intent is not None and source_proof is not None:
            index_rows = _recover_planned_receipt_rows(paths, existing, intent, source_proof)
        else:
            index_rows = _recover_unpublished_receipt_rows(existing, encoded, groups)
        encoded = existing
    if existing is None:
        if source_proof is not None:
            intent = {'schema_generation': 1, 'sequence': sequence, 'segment': segment,
                      'sha256': hashlib.sha256(encoded).hexdigest(), 'sources': source_proof[1]}
            ledger = json.dumps(intent, separators=(',', ':')).encode()
            if len(ledger) > _RECEIPT_MAX_FILE_BYTES:
                raise ValueError('gateway_archive_publication_intent_budget_exceeded')
            write_bytes_atomic_beneath(paths.root, _RECEIPT_PUBLICATION_INTENT, ledger)
        write_bytes_atomic_beneath(paths.root, parts, bytes(encoded))
    published = read_bytes_snapshot_beneath(paths.root, parts, max_bytes=_RECEIPT_MAX_SEGMENT_BYTES, require_dir_fd=True)
    if published is None or published.content != encoded:
        raise DataCorruptionError('gateway_archive_published_segment_changed')
    # 新版发表见证需要保留上一代 locator；未启用时保持原旧格式的先 manifest、后 locator 顺序。
    witnessed = certify_locator or partition_time is not None or 'partition_ranges' in manifest
    # 旧平铺首段仍先发表 manifest。首次索引直接物化本栈已核的准确行，不重扫刚写完的段。
    first_flat = not witnessed and sequence == 1
    connection = None if first_flat else _receipt_index(paths, writable=True, rebuild_budget=rebuild_budget)
    try:
        if recovering and connection is not None and any(_receipt_locator_row(connection, relative) is not None
                                                         for relative, *_ in index_rows):
            raise DataCorruptionError('gateway_archive_unindexed_segment_locator_conflict')
        manifest['segment_count'] = manifest.get('segment_count', 0) + 1
        manifest['last_segment'] = {'name': segment, 'bytes': len(encoded), 'records': len(index_rows),
                                   'sha256': hashlib.sha256(encoded).hexdigest()}
        if witnessed:
            manifest['last_segment']['locator_path'] = index_rows[0][0]
        manifest['next_seq'] = sequence + 1
        write_bytes_atomic_beneath(paths.root, ('archive', manifest_path.name), json.dumps(manifest, sort_keys=True).encode())
        if connection is None:
            _publish_first_flat_locator(paths, index_rows)
        else:
            with connection:
                connection.executemany('INSERT OR REPLACE INTO receipts VALUES(?,?,?,?,?)', index_rows)
    finally:
        if connection is not None:
            connection.close()
    # 只保留最后一份固定位置的发表意图。manifest 前移后旧意图自然失效，下次发表原子替换。
    return _receipt_archive_generation(paths), segment, _snapshot_generation(published), index_rows


def _publish_packed_chunk_replay_slice(paths, bundles, *, now, rebuild_budget):
    """使用既有回执写口给只懂 sealed_v1 定位器的客户端保留回放。"""
    anchor = paths.root / 'archive' / 'receipts-maintenance'
    deadline = rebuild_budget[2]
    with locked_json_path(anchor, blocking=False), ExitStack() as held:
        locator = None
        if os.path.lexists(anchor.parent / 'receipts-manifest.json'):
            locator = held.enter_context(closing(_receipt_index(paths, writable=True, rebuild_budget=rebuild_budget)))
        pending, missing_by_request, verified = [], {}, []
        for request_id, members in bundles:
            missing = []
            for relative, raw in members:
                check_io_deadline(deadline)
                if len(raw) > _RECEIPT_MAX_FILE_BYTES:
                    raise ValueError('gateway_legacy_chunk_replay_body_exceeds_1203_limit')
                row = _receipt_locator_row(locator, relative) if locator is not None else None
                sealed = _read_sealed_receipt_row(paths, relative, row, deadline=deadline)
                if sealed is None:
                    missing.append((relative, raw))
                elif sealed != raw:
                    raise DataCorruptionError('gateway_legacy_chunk_replay_conflict')
            if missing:
                pending.append((request_id, missing))
                missing_by_request[request_id] = {relative for relative, _ in missing}
            else:
                verified.append(request_id)
        if not pending:
            return 0, verified
        check_io_deadline(deadline)
        published = _publish_receipt_segment(paths, pending, partition_time=now, rebuild_budget=rebuild_budget)
        # 启动恢复可能只补完磁盘上已存在的上一批。仅返回所有成员均有定位证明的请求。
        published_paths = {row[0] for row in published[3]}
        verified.extend(request_id for request_id, missing in missing_by_request.items()
                        if missing <= published_paths)
        return len(published[3]), verified


def _receipt_archive_generation(paths):
    return (_receipt_generation(paths, ('archive', 'receipts-manifest.json')),
            _receipt_generation(paths, ('archive', 'receipts-index.sqlite3')))


def _receipt_locator_row(locator, relative):
    with closing(locator.execute(_RECEIPT_ROW_SQL, (relative,))) as cursor:
        return cursor.fetchone()


def _receipt_has_locator_rows(locator, bundle):
    return locator is not None and any(_receipt_locator_row(locator, relative) is not None
                                       for relative in bundle.captured)


def _receipt_archive_proof_current(paths, locator, bundle, archive_generation):
    if bundle.archive_generation != archive_generation:
        return False
    try:
        relative = bundle.canonical.relative_to(paths.root).as_posix()
        if any(_receipt_generation(paths, _receipt_segment_parts(segment), archive_relative=relative) != generation
               for segment, generation in bundle.segments.items()):
            return False
    except DataCorruptionError:
        # 已缓存证明失效，下一次从准确 locator 行重新物化并诊断。
        return False
    return all(_receipt_locator_row(locator, relative) == row for relative, row in bundle.records.items())


def _open_receipt_retirements(paths):
    from ..io.sqlite_pool import open_budgeted_sqlite
    from ..io.sqlite_probe import require_plain_sqlite_files

    database = paths.root / 'archive' / _RECEIPT_RETIREMENT_DB
    if not os.path.lexists(database):
        parent = open_directory_beneath(paths.root, ('archive',), require_dir_fd=True)
        try:
            descriptor = os.open(database.name, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW,
                                 0o600, dir_fd=parent)
            os.close(descriptor)
            os.fsync(parent)
        finally:
            os.close(parent)
    require_plain_sqlite_files(database, beneath=paths.root)
    connection = open_budgeted_sqlite(database, timeout=0.0)
    try:
        connection.execute('CREATE TABLE IF NOT EXISTS retirements(request_id TEXT PRIMARY KEY, plan BLOB NOT NULL)')
    except BaseException:
        connection.close()
        raise
    return connection


def _read_receipt_retirement(paths, retirements, canonical):
    if retirements is None:
        return None
    with closing(retirements.execute('SELECT plan FROM retirements WHERE request_id=?', (canonical.stem,))) as cursor:
        row = cursor.fetchone()
    if row is None:
        return None
    plan = json.loads(row[0])
    require_schema_generation(plan)
    terminal = canonical.relative_to(paths.root).as_posix()
    paths_allowed = {path.relative_to(paths.root).as_posix()
                     for path in (canonical, *_optional_receipt_paths(paths, canonical))}
    members, records, targets = plan['members'], plan['records'], plan['targets']
    present = {relative for relative, generation in members.items() if generation is not None}
    if (set(members) != paths_allowed or set(records) != present or terminal not in present
            or not targets or targets[-1] != terminal or not set(targets) <= present):
        raise DataCorruptionError('gateway_archive_retirement_members_invalid')
    generations = {relative: _receipt_generation_from_json(value)
                   for relative, value in members.items()}
    return _ReceiptBundle(canonical, members=generations, retirement=plan)


def _publish_receipt_retirements(paths, locator, retirements, cleanup):
    plans = []
    for bundle in cleanup:
        if bundle.retirement is not None:
            continue
        records = {relative: _receipt_locator_row(locator, relative) for relative in bundle.captured}
        if any(row is None or _captured_receipt_digest(bundle.captured[relative]) != row[3]
               for relative, row in records.items()):
            raise DataCorruptionError('gateway_archive_retirement_source_not_committed')
        terminal = bundle.canonical.relative_to(paths.root).as_posix()
        targets = [*(relative for relative in records if relative != terminal), terminal]
        plan = {'schema_generation': 1, 'members': bundle.members, 'records': records, 'targets': targets}
        plans.append((bundle.key, json.dumps(plan, separators=(',', ':'))))
    if plans:
        # 发稳整页意图后才准入任何原件清退，避免逐回执重复刷盘。
        with retirements:
            retirements.executemany('INSERT OR IGNORE INTO retirements VALUES(?,?)', plans)
    updated = deque()
    for bundle in cleanup:
        if bundle.retirement is None:
            current = _read_receipt_retirement(paths, retirements, bundle.canonical)
            if current.members == bundle.members:
                current.row = bundle.row
                current.archive_generation, current.records, current.segments = (bundle.archive_generation,
                                                                                bundle.records, bundle.segments)
            bundle = current
        updated.append(bundle)
    cleanup.clear()
    cleanup.extend(updated)


def _receipt_retirement_current(bundle, observed):
    allowed_missing = set(bundle.retirement['targets'][:-1]) if bundle.retirement is not None else set()
    return all(observed[relative] == generation or (relative in allowed_missing and observed[relative] is None)
               for relative, generation in bundle.members.items())


def _committed_receipt_segment_generation(paths, relative, segment):
    manifest = _read_receipt_manifest(paths)
    next_seq = manifest.get('next_seq')
    if type(next_seq) is not int or next_seq < 1:
        raise DataCorruptionError('gateway_archive_sequence_invalid')
    ranges = _receipt_partition_ranges(manifest, next_seq)

    def verify_segment():
        parts = _receipt_segment_parts(segment)
        segment_seq = int(_RECEIPT_SEGMENT_NAME.fullmatch(parts[-1])[1])
        if not 0 < segment_seq < next_seq:
            raise DataCorruptionError('gateway_archive_record_segment_not_committed')
        position = bisect_right(ranges, segment_seq, key=lambda entry: entry[0])
        if segment != _receipt_segment_name(segment_seq, ranges[position - 1][1] if position else ''):
            raise DataCorruptionError('gateway_archive_record_segment_partition_conflict')
        return _receipt_generation(paths, parts, archive_relative=relative)

    return _materialize_maintenance_receipt(relative, verify_segment)


def _bundle_already_sealed(paths, locator, bundle, deadline):
    """每条记录独立准入；让一条已完成的摘要核验跨截止点保留。"""
    if locator is None:
        return False
    archive_generation = _receipt_archive_generation(paths)
    if not _receipt_archive_proof_current(paths, locator, bundle, archive_generation):
        bundle.discard_archive_proof()
        bundle.archive_generation = archive_generation
    if None in bundle.archive_generation:
        return False
    expected = bundle.retirement['records'] if bundle.retirement is not None else bundle.captured
    for relative, value in expected.items():
        if relative in bundle.records:
            continue
        check_io_deadline(deadline)
        row = _receipt_locator_row(locator, relative)
        if bundle.retirement is not None and row != tuple(value):
            raise _ReceiptRetirementConflict('gateway_archive_retirement_locator_changed')
        if row is None:
            return False
        if row[0] not in bundle.segments:
            bundle.segments[row[0]] = _committed_receipt_segment_generation(paths, relative, row[0])
        # 单条记录有既定 2 MiB 上限；本拍已准入，不在摘要算完后丢掉工作。
        sealed = _read_maintenance_receipt_record(paths, relative, row, deadline=None)
        if (bundle.retirement is None
                and (len(sealed) != len(value) or _captured_receipt_digest(value) != row[3])):
            return False
        bundle.records[relative] = row
    return True


def _remove_sealed_bundle(paths, locator, bundle, before, *, deadline):
    from .io import gateway_lock_writers_drained, gateway_terminal_references_drained
    from .runtime_file_retention import gateway_terminal_packing_policy

    # 老车道仍可发表完整 bundle 和流；已启用新车道时由其统一决定原件删除时间。
    if gateway_terminal_packing_policy(paths) is not None:
        return False, None
    check_io_deadline(deadline)
    observed = _receipt_members(paths, bundle.canonical)
    if not _receipt_retirement_current(bundle, observed):
        if bundle.retirement is not None:
            raise _ReceiptRetirementConflict('gateway_archive_retirement_source_changed')
        return False, None
    bundle.partial = any(generation is not None and observed[relative] is None
                         for relative, generation in bundle.members.items())
    if bundle.row is None and bundle.retirement is not None:
        terminal = bundle.canonical.relative_to(paths.root).as_posix()
        snapshot = _read_receipt_source(paths, bundle.key, terminal)
        if _snapshot_generation(snapshot) != observed[terminal]:
            return False, None
        bundle.row = json.loads(snapshot.content)
    if not _receipt_source_eligible(paths, bundle, before):
        return False, None
    if not _bundle_already_sealed(paths, locator, bundle, deadline):
        if bundle.retirement is not None:
            raise BlockingIOError(errno.EAGAIN, 'gateway_archive_retirement_proof_unavailable')
        return False, None
    chunk_deferred = None
    if any(relative.endswith('.chunks.jsonl') for relative, generation in bundle.members.items() if generation is not None):
        if not supports_sealed_chunk_replay(bundle.row):
            chunk_deferred = 'chunk_reader_drain_unconfirmed'
        elif not gateway_lock_writers_drained(paths):
            chunk_deferred = 'chunk_writer_drain_unconfirmed'
        elif not gateway_terminal_references_drained(paths, bundle.key, bundle.row):
            chunk_deferred = 'chunk_reference_drain_unconfirmed'
    check_io_deadline(deadline)
    # 当前原件证明以同一轮 T 内的准确源代次为界，不能仅凭旧段摘要 unlink。
    if not _receipt_archive_proof_current(paths, locator, bundle, _receipt_archive_generation(paths)):
        raise BlockingIOError(errno.EAGAIN, 'gateway_archive_retirement_proof_changed')
    with ExitStack() as directories:
        targets = []
        opened = {}
        terminal = bundle.canonical.relative_to(paths.root).as_posix()
        originals = (*[relative for relative in bundle.members if relative != terminal], terminal)
        current = {}
        for relative in originals:
            # 旧 CLI/TUI 可能仍按松散路径打开流。
            parts = Path(relative).parts
            if parts[:-1] not in opened:
                parents = []
                try:
                    parent = open_directory_beneath(paths.root, parts[:-1], require_dir_fd=True, observations=parents)
                except FileNotFoundError:
                    opened[parts[:-1]] = None
                else:
                    directories.callback(os.close, parent)
                    opened[parts[:-1]] = parent, tuple(parents)
            directory = opened[parts[:-1]]
            current[relative] = (None if directory is None
                                 else _receipt_leaf_generation(directory[0], parts[-1], directory[1]))
            allowed = bundle.retirement is None or relative in bundle.retirement['targets']
            chunk_protected = chunk_deferred is not None and relative.endswith('.chunks.jsonl')
            if current[relative] is not None and allowed and not chunk_protected:
                targets.append((relative, directory, parts[-1]))
        if not _receipt_source_eligible(paths, bundle, before) or not _receipt_retirement_current(bundle, current):
            return False, None
        for relative, (parent, parents), name in targets:
            if _receipt_leaf_generation(parent, name, parents) != current[relative]:
                raise DataCorruptionError('gateway_archive_retirement_source_changed_before_unlink')
            os.unlink(name, dir_fd=parent)
    return True, chunk_deferred


def _receipt_deferral(result, key, relative, reason):
    result['deferred_requests'].append({
        'request_id': key, 'entry': f'{key}.json', 'path': relative, 'reason': reason,
    })


def _defer_unreadable_receipt_bundle(paths, bundle, result, error):
    if len(result['isolated_errors']) < STORAGE_LANE_SLICE_ENTRIES:
        _record_receipt_archive_isolation(result, error)
        _receipt_deferral(result, bundle.key, bundle.canonical.relative_to(paths.root).as_posix(),
                          'receipt_archive_record_unreadable')


def _drain_receipt_cleanup(paths, locator, retirements, scan, before, deadline, result, removed):
    from .io import retire_gateway_turn_transition, try_gateway_turn_transition

    finalized = []
    try:
        while scan.cleanup:
            bundle = scan.cleanup[0]
            try:
                check_io_deadline(deadline)
                with try_gateway_turn_transition(paths, bundle.key) as acquired:
                    if acquired:
                        retired, deferred = _remove_sealed_bundle(paths, locator, bundle, before, deadline=deadline)
                        if retired:
                            finalized.append(bundle.key)
                            result['sealed_requests'] += 1
                            removed.add(bundle.canonical.name)
                            retire_gateway_turn_transition(paths, bundle.key)
                            if deferred is not None:
                                _receipt_deferral(result, bundle.key, bundle.canonical.relative_to(paths.root).as_posix(),
                                                  deferred)
                        elif bundle.partial:
                            _receipt_deferral(result, bundle.key, bundle.canonical.relative_to(paths.root).as_posix(),
                                              'receipt_retirement_protection_pending')
                        else:
                            finalized.append(bundle.key)
            except _ReceiptArchiveRecordUnreadable as error:
                _defer_unreadable_receipt_bundle(paths, bundle, result, error)
            except _ReceiptRetirementConflict as exc:
                finalized.append(bundle.key)
                _receipt_deferral(result, bundle.key, bundle.canonical.relative_to(paths.root).as_posix(), str(exc))
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    return
                raise
            scan.cleanup.popleft()
    finally:
        if finalized:
            with retirements:
                retirements.executemany('DELETE FROM retirements WHERE request_id=?', ((key,) for key in finalized))


def _receipt_publishable_prefix(paths, locator, scan, before, deadline, remove_loose, result, publication_turns,
                                *, fresh):
    from .io import try_gateway_turn_transition

    ready, examined = [], 0
    for bundle in scan.staged:
        if time.monotonic() >= deadline:
            break
        try:
            with ExitStack() as source_turn:
                acquired = source_turn.enter_context(try_gateway_turn_transition(paths, bundle.key))
                if not acquired:
                    reason = 'receipt_publication_turn_busy'
                elif (_receipt_source_in_flight(paths, bundle.canonical)
                      or _receipt_members(paths, bundle.canonical) != bundle.members):
                    reason = 'receipt_publication_source_changed'
                else:
                    reason = None
                if reason is not None:
                    # 原游标已越过此条，不能让被替换的热原件落在下一拍锚点之前。
                    scan.publication_recheck = True
                    _receipt_deferral(result, bundle.key, bundle.canonical.relative_to(paths.root).as_posix(), reason)
                elif fresh or _receipt_source_eligible(paths, bundle, before):
                    # 本片 locator 证明仍受同一个归档锁保护。跨片候选按当前归档覆盖重新裁决。
                    if fresh or not _receipt_has_locator_rows(locator, bundle):
                        ready.append(bundle)
                        publication_turns.enter_context(source_turn.pop_all())
                    elif _bundle_already_sealed(paths, locator, bundle, deadline):
                        if remove_loose:
                            scan.cleanup.append(bundle)
                    else:
                        _receipt_deferral(result, bundle.key, bundle.canonical.relative_to(paths.root).as_posix(),
                                          'receipt_archive_coverage_conflict')
        except _ReceiptArchiveRecordUnreadable as error:
            _defer_unreadable_receipt_bundle(paths, bundle, result, error)
        except BlockingIOError:
            if time.monotonic() >= deadline:
                break
            raise
        examined += 1
    del scan.staged[:examined]
    return ready


def _bind_published_receipt_proof(publishing, publication):
    if publication is None:
        return
    archive_generation, segment, segment_generation, index_rows = publication
    rows = {relative: (name, offset, length, digest) for relative, name, offset, length, digest in index_rows}
    for bundle in publishing:
        bundle.archive_generation = archive_generation
        bundle.segments = {segment: segment_generation}
        bundle.records = {relative: rows[relative] for relative in bundle.captured}


def _kept_terminal_marker_valid(marker, request_id, t_raw, t_mtime, snapshot, key):
    if not isinstance(marker, dict):
        return False
    if (marker.get('schema_version') != 'gateway_terminal_projection_complete.v1'
            or marker.get('display_derivation_version') != 1
            or marker.get('settlement_pending', False) is not False
            or marker.get('capability_closeout_pending', False) is not False
            or str(marker.get('request_id') or '').strip() != request_id):
        return False
    folder = str(marker.get('projection_folder') or '').strip()
    proj_fam = 'gateway_request_done' if folder == 'done' else 'gateway_request_failed' if folder == 'failed' else None
    if proj_fam is None:
        return False
    proj_entry = snapshot.get((proj_fam, key))
    resp_entry = snapshot.get(('gateway_response', key))
    if proj_entry is None or resp_entry is None:
        return False
    return (marker.get('canonical_stamp') == {'size': len(t_raw), 'mtime_ns': t_mtime}
            and marker.get('projection_stamp') == {'size': len(proj_entry[0]), 'mtime_ns': proj_entry[1]}
            and marker.get('response_stamp') == {'size': len(resp_entry[0]), 'mtime_ns': resp_entry[1]})


def _kept_input_receipt_aged(raw, before):
    try:
        payload = json.loads(raw)
    except (ValueError, TypeError):
        return False
    if not isinstance(payload, dict) or payload.get('state') != 'consumed' or payload.get('reconcile_error'):
        return False
    updated = payload.get('updated_at')
    return type(updated) in (int, float) and math.isfinite(updated) and 0 < updated < before


def _seal_kept_gateway_receipts_slice(paths, *, locator, before, max_entries, max_bytes, deadline, remove_loose,
                                      resume_after, partition_time, staging_time, result):
    from ..user_space import kept_files
    from .io import (
        gateway_lock_writers_drained,
        gateway_terminal_references_drained,
        validated_gateway_request_fingerprint,
    )
    from .runtime_file_retention import gateway_terminal_packing_policy

    after_mtime_ns, after_key = -1, ''
    if resume_after.startswith('kept:'):
        parts = resume_after.split(':', 2)
        if len(parts) == 3 and parts[1].lstrip('-').isdigit():
            after_mtime_ns, after_key = int(parts[1]), parts[2]
    before_ns = int(before * 1_000_000_000)
    byte_budget = min(max_bytes, _RECEIPT_MAX_SEGMENT_BYTES // 2)
    packing_policy = gateway_terminal_packing_policy(paths) if remove_loose else None
    writers_drained = None
    last_mtime_ns, last_key = after_mtime_ns, after_key
    reached_end = False
    hit_budget = False
    while result['scanned_entries'] < max_entries and time.monotonic() < deadline:
        page_limit = min(max_entries - result['scanned_entries'], 64)
        page, page_reached_end = kept_files.older_than_page(
            paths.terminal, before_ns, after_mtime_ns=last_mtime_ns, after_key=last_key,
            limit=page_limit, pattern='*.json',
        )
        if not page:
            reached_end = True
            break
        read_items = []
        for key, _, _ in page:
            req_id = key[:-5]
            chunk_key = f'{req_id}.chunks.jsonl'
            for fam in ('gateway_request_terminal', 'gateway_request_done', 'gateway_request_failed',
                        'gateway_response', 'gateway_terminal_complete', 'gateway_input_receipt',
                        'gateway_request_pending', 'gateway_request_processing'):
                read_items.append((fam, key))
            read_items.append(('gateway_chunk_done', chunk_key))
            read_items.append(('gateway_chunk_failed', chunk_key))
        snapshot = kept_files.read_batch(paths.root, read_items, scope='gateway')
        to_publish = []
        to_publish_meta = []
        to_delete_only = []
        batch_bytes = 0
        for key, mtime_ns, _ in page:
            if time.monotonic() >= deadline:
                hit_budget = True
                break
            req_id = key[:-5]
            chunk_key = f'{req_id}.chunks.jsonl'
            if ('gateway_request_pending', key) in snapshot or ('gateway_request_processing', key) in snapshot:
                result['scanned_entries'] += 1
                last_mtime_ns, last_key = mtime_ns, key
                continue
            t_entry = snapshot.get(('gateway_request_terminal', key))
            if t_entry is None:
                result['scanned_entries'] += 1
                last_mtime_ns, last_key = mtime_ns, key
                continue
            t_raw, t_mtime, t_rev = t_entry
            try:
                row = json.loads(t_raw)
                validated_gateway_request_fingerprint(row, req_id)
            except (ValueError, TypeError, DataCorruptionError):
                _receipt_deferral(result, req_id, f'requests/terminal/{key}', 'receipt_source_unreadable')
                result['scanned_entries'] += 1
                last_mtime_ns, last_key = mtime_ns, key
                continue
            if not _aged_archived_terminal(row, req_id, before):
                result['scanned_entries'] += 1
                last_mtime_ns, last_key = mtime_ns, key
                continue
            m_entry = snapshot.get(('gateway_terminal_complete', key))
            if m_entry is None:
                result['scanned_entries'] += 1
                last_mtime_ns, last_key = mtime_ns, key
                continue
            try:
                marker = json.loads(m_entry[0])
            except (ValueError, TypeError):
                result['scanned_entries'] += 1
                last_mtime_ns, last_key = mtime_ns, key
                continue
            if not _kept_terminal_marker_valid(marker, req_id, t_raw, t_mtime, snapshot, key):
                result['scanned_entries'] += 1
                last_mtime_ns, last_key = mtime_ns, key
                continue
            members = [(f'requests/terminal/{key}', t_raw)]
            cas = [('gateway_request_terminal', key, t_rev)]
            for fam, rel in (('gateway_request_done', f'requests/done/{key}'),
                             ('gateway_request_failed', f'requests/failed/{key}'),
                             ('gateway_response', f'responses/{key}'),
                             ('gateway_terminal_complete', f'projection_state/terminal_complete/{key}')):
                entry = snapshot.get((fam, key))
                if entry is not None:
                    members.append((rel, entry[0]))
                    cas.append((fam, key, entry[2]))
            chunk_cas = []
            for fam, rel in (('gateway_chunk_done', f'requests/done/{chunk_key}'),
                             ('gateway_chunk_failed', f'requests/failed/{chunk_key}')):
                entry = snapshot.get((fam, chunk_key))
                if entry is not None:
                    members.append((rel, entry[0]))
                    chunk_cas.append((fam, chunk_key, entry[2], rel))
            ir_entry = snapshot.get(('gateway_input_receipt', key))
            if ir_entry is not None and _kept_input_receipt_aged(ir_entry[0], before):
                members.append((f'input_receipts/{key}', ir_entry[0]))
                cas.append(('gateway_input_receipt', key, ir_entry[2]))
            if any(len(body) > _RECEIPT_MAX_FILE_BYTES for _, body in members):
                _receipt_deferral(result, req_id, f'requests/terminal/{key}', 'receipt_member_exceeds_limit')
                result['scanned_entries'] += 1
                last_mtime_ns, last_key = mtime_ns, key
                continue
            bundle_bytes = sum(len(body) for _, body in members)
            if to_publish and batch_bytes + bundle_bytes > byte_budget:
                hit_budget = True
                break
            result['scanned_entries'] += 1
            last_mtime_ns, last_key = mtime_ns, key
            existing_matches = 0
            conflict = False
            if locator is not None:
                for rel, body in members:
                    loc_row = _receipt_locator_row(locator, rel)
                    if loc_row is None:
                        continue
                    if loc_row[3] == hashlib.sha256(body).hexdigest():
                        existing_matches += 1
                    else:
                        conflict = True
                        break
            if conflict or (0 < existing_matches < len(members)):
                _receipt_deferral(result, req_id, f'requests/terminal/{key}', 'receipt_archive_coverage_conflict')
                continue
            if existing_matches == len(members):
                to_delete_only.append((req_id, row, cas, chunk_cas))
            else:
                to_publish.append((req_id, members))
                to_publish_meta.append((req_id, row, cas, chunk_cas, bundle_bytes))
                batch_bytes += bundle_bytes
                if result['bytes'] + batch_bytes >= byte_budget:
                    hit_budget = True
                    break
        published_ok = []
        if to_publish:
            _publish_receipt_segment(
                paths, to_publish, partition_time=partition_time, certify_locator=staging_time is not None,
                rebuild_budget=(max_entries, max_bytes, deadline),
            )
            result['archived_requests'] += len(to_publish)
            result['bytes'] += batch_bytes
            published_ok = [(req_id, row, cas, chunk_cas) for req_id, row, cas, chunk_cas, _ in to_publish_meta]
        delete_candidates = [*to_delete_only, *published_ok]
        if remove_loose and packing_policy is None and delete_candidates:
            cas_items = []
            for req_id, row, cas, chunk_cas in delete_candidates:
                cas_items.extend(cas)
                if chunk_cas:
                    if writers_drained is None:
                        writers_drained = gateway_lock_writers_drained(paths)
                    if (writers_drained and supports_sealed_chunk_replay(row)
                            and gateway_terminal_references_drained(paths, req_id, row)):
                        cas_items.extend((fam, ck, rev) for fam, ck, rev, _ in chunk_cas)
                    else:
                        for _, _, _, rel in chunk_cas:
                            _receipt_deferral(result, req_id, rel, 'receipt_chunk_replay_not_ready')
            deleted = kept_files.delete_batch_cas(paths.root, cas_items, scope='gateway', durable=True)
            result['sealed_requests'] += sum(1 for fam, _ in deleted if fam == 'gateway_request_terminal')
        if hit_budget or page_reached_end:
            if not hit_budget:
                reached_end = True
            break
    result['complete'] = reached_end and not hit_budget
    result['resume_after'] = '' if result['complete'] else f'kept:{last_mtime_ns}:{last_key}'


def seal_gateway_receipts_slice(paths, *, before: float, max_entries: int = 128, max_ms: float = 50,
                                max_bytes: int = 4 * 1_048_576, remove_loose: bool = True, rebuild_only: bool = False,
                                resume_after: str = '', partition_time: float | None = None,
                                staging_time: float | None = None, deadline: float | None = None,
                                owner_root: Path | None = None, quota_config=None) -> dict:
    """先恢复已提交段的索引，再按原目录锚点发现、封存及退休有界回执页。"""
    from ..user_space import kept_files

    if (type(max_entries) is not int or max_entries < 1 or type(max_bytes) is not int or max_bytes < 1
            or type(max_ms) not in (int, float) or not math.isfinite(max_ms) or max_ms <= 0
            or type(before) not in (int, float) or not math.isfinite(before) or type(resume_after) is not str):
        raise ValueError('invalid_gateway_receipt_budget')
    result = {'sealed_requests': 0, 'archived_requests': 0, 'scanned_entries': 0, 'bytes': 0,
              'deferred_requests': [], 'errors': [], 'isolated_errors': [], 'complete': False,
              'resume_after': resume_after}
    local_deadline = time.monotonic() + max_ms / 1000
    deadline = local_deadline if deadline is None else min(local_deadline, deadline)
    if time.monotonic() >= deadline:
        return result
    owner_root = paths.root if owner_root is None else Path(owner_root)
    if not paths.root.absolute().is_relative_to(owner_root.absolute()):
        raise ValueError('gateway_archive_capture_owner_root_mismatch')
    kept_enabled = kept_files.is_enabled(paths.root, scope='gateway')
    checkpoint = _ReceiptCaptureCheckpoint(paths, owner_root, quota_config)
    if (not paths.terminal.is_dir() and not kept_enabled
            and not (paths.root / 'archive' / 'receipts-manifest.json').exists()
            and not os.path.lexists(owner_root.joinpath(*_RECEIPT_CAPTURE_DIRECTORY))):
        return {**result, 'complete': True, 'resume_after': ''}
    anchor = paths.root / 'archive' / 'receipts-maintenance'
    with locked_json_path(anchor, blocking=False), ExitStack() as resources:
        locator = None
        if (anchor.parent / 'receipts-manifest.json').exists():
            try:
                locator = resources.enter_context(closing(_receipt_index(
                    paths, writable=True, staging_time=staging_time, rebuild_budget=(max_entries, max_bytes, deadline),
                    rebuild_stats=result,
                )))
            except GatewayArchiveCoveragePending:
                raise
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    return result
                raise
        if not rebuild_only and kept_enabled:
            _seal_kept_gateway_receipts_slice(
                paths, locator=locator, before=before, max_entries=max_entries, max_bytes=max_bytes,
                deadline=deadline, remove_loose=remove_loose, resume_after=resume_after,
                partition_time=partition_time, staging_time=staging_time, result=result,
            )
            if not result['complete']:
                return result
            if not paths.terminal.is_dir():
                reason = checkpoint.save(None)
                if reason:
                    return {**result, 'continuation_deferred_reason': reason}
                return {**result, 'complete': True, 'resume_after': ''}
            result['complete'] = False
            if resume_after.startswith('kept:'):
                resume_after = ''
        if rebuild_only or not paths.terminal.is_dir():
            if not paths.terminal.is_dir():
                reason = checkpoint.save(None)
                if reason:
                    return {**result, 'continuation_deferred_reason': reason}
            return {**result, 'complete': True, 'resume_after': ''}
        identity = str(paths.root.absolute())
        with _RECEIPT_SCANS_LOCK:
            scan = _RECEIPT_SCANS.pop(identity, None)
        examined, removed = [], set()
        try:
            checkpoint.load()
            if scan is not None and scan.checkpoint_generation != checkpoint.generation:
                scan.close()
                scan = None
            retirements = None
            retirement_exists = os.path.lexists(anchor.parent / _RECEIPT_RETIREMENT_DB)
            if remove_loose and retirement_exists:
                retirements = resources.enter_context(closing(_open_receipt_retirements(paths)))
            if scan is None:
                scan = _ReceiptScan(_receipt_scan_entries(paths.terminal), resume_after)
                canonical, bundle = checkpoint.restore(locator, retirements, before)
                if bundle is not None:
                    scan.reopened = canonical.name
                    if bundle.retirement is not None:
                        scan.cleanup.append(bundle)
                    else:
                        scan.pending, scan.source = canonical, bundle
                else:
                    # 重捕获时必须重写失效叶，不能凭旧进度页跳过原已记账的成员。
                    checkpoint.state = {}
            if not remove_loose:
                scan.cleanup.clear()
            if scan.cleanup and not scan.staged and scan.cleanup[0].retirement is not None:
                _drain_receipt_cleanup(paths, locator, retirements, scan, before, deadline, result, removed)
            resumed_publication = bool(scan.staged)
            if not (scan.cleanup or scan.staged or scan.finished):
                _discover_receipt_bundles(paths, locator, retirements, scan, before, max_entries, max_bytes, deadline,
                                          remove_loose, result, examined)
            with ExitStack() as publication_turns:
                publishing = (_receipt_publishable_prefix(
                    paths, locator, scan, before, deadline, remove_loose, result, publication_turns,
                    fresh=not resumed_publication,
                ) if scan.staged and time.monotonic() < deadline else [])
                if publishing:
                    bundles = [(bundle.key, [(relative, _captured_receipt_bytes(body))
                                             for relative, body in bundle.captured.items()]) for bundle in publishing]
                    source_proof = before, {bundle.key: bundle.members for bundle in publishing}, publication_turns
                    if partition_time is None and staging_time is None:
                        publication = _publish_receipt_segment(paths, bundles, source_proof)
                    else:
                        publication = _publish_receipt_segment(paths, bundles, source_proof, partition_time=partition_time,
                                                               certify_locator=staging_time is not None)
            published_now = set()
            if publishing:
                result['archived_requests'] = len(publishing)
                if publication is not None:
                    published_paths = {row[0] for row in publication[3]}
                    terminal_parent = paths.terminal.relative_to(paths.root)
                    result['archived_requests'] = sum(Path(relative).parent == terminal_parent
                                                      for relative in published_paths)
                    committed, deferred = [], []
                    for bundle in publishing:
                        terminal = bundle.canonical.relative_to(paths.root).as_posix()
                        (committed if terminal in published_paths else deferred).append(bundle)
                    scan.staged[:0] = deferred
                    publishing = committed
                if remove_loose:
                    _bind_published_receipt_proof(publishing, publication)
                    scan.cleanup.extend(publishing)
                    if publication is not None:
                        published_now = {bundle.key for bundle in publishing}
            if scan.cleanup and (published_now or not scan.staged and time.monotonic() < deadline):
                if locator is None:
                    locator = resources.enter_context(closing(_receipt_index(paths, writable=True)))
                if retirements is None:
                    retirements = resources.enter_context(closing(_open_receipt_retirements(paths)))
                # 发表已准入这一有界页。立即发稳原退役账，避免到期时再为已发表回执写一套副本。
                _publish_receipt_retirements(paths, locator, retirements, scan.cleanup)
                if not scan.staged and time.monotonic() < deadline:
                    _drain_receipt_cleanup(paths, locator, retirements, scan, before, deadline, result, removed)
            pending = bool(scan.staged or scan.cleanup or scan.pending is not None)
            scan.retired_in_pass |= bool(removed)
            if scan.publication_recheck or (scan.finished and scan.confirm_directory_end and scan.retired_in_pass):
                # 源换代或 APFS 退役后的提前 EOF 都可能让旧游标越过热原件。确认一律从目录头重新分片。
                result['directory_confirmation_pending'] = True
                if not pending:
                    scan = _ReceiptScan(_receipt_scan_entries(paths.terminal), '')
            elif not pending:
                scan.anchor = next((name for name in reversed(examined) if name not in removed), scan.anchor)
            result['complete'] = scan.finished and not scan.seeking and not pending
            result['resume_after'] = ('' if scan.publication_recheck or scan.finished and not pending
                                      else scan.seeking or scan.anchor)
            unfinished = next((bundle for bundle in (
                scan.cleanup[0] if scan.cleanup else None,
                scan.staged[0] if scan.staged else None,
                scan.source,
            ) if bundle is not None and bundle.key not in published_now
                               and (bundle.captured or bundle.retirement is not None)), None)
            reason = checkpoint.save(unfinished)
            progress = checkpoint.progress()
            if progress is not None:
                result['continuation'] = progress
            if reason:
                result.update(complete=False, continuation_deferred_reason=reason)
                # 未准入的内存高水位不能成为下一拍的恢复权威。
                scan.close()
                return result
            scan.checkpoint_generation = checkpoint.generation
            if not scan.finished or pending:
                with _RECEIPT_SCANS_LOCK:
                    _RECEIPT_SCANS[identity] = scan
                    while len(_RECEIPT_SCANS) > 32:
                        _key, old = _RECEIPT_SCANS.popitem(last=False)
                        old.close()
            else:
                scan.close()
        except (ToolWriteContextUnavailable, BoundedCallExitUnconfirmedError):
            if scan is not None:
                scan.close()
            raise
        except _ReceiptCaptureChanged:
            if scan is not None:
                scan.close()
            reason = checkpoint.save(None)
            result.update(complete=False, resume_after='' if scan is not None and scan.publication_recheck else resume_after,
                          continuation_deferred_reason=reason or 'receipt_capture_body_changed')
        except Exception as exc:
            if scan is not None:
                scan.close()
            error = {'error_type': type(exc).__name__, 'side_effects_unknown': True,
                     'next_action': 'check receipt source and archive publication before retrying maintenance'}
            if isinstance(exc, DataCorruptionError):
                error['reason'] = str(exc)
            elif isinstance(exc, OSError):
                error['errno'] = exc.errno
            result['errors'].append(error)
            result.update(complete=False, resume_after='' if scan is not None and scan.publication_recheck else resume_after)
    return result


def _discover_receipt_bundles(paths, locator, retirements, scan, before, max_entries, max_bytes, deadline,
                              remove_loose, result, examined):
    from .io import try_gateway_turn_transition

    started = time.monotonic()
    discovery_deadline = started + (deadline - started) * 0.5
    resume_entries = seen_entries = 0
    while (result['scanned_entries'] < max_entries and seen_entries < max_entries + 256
           and resume_entries < max_entries + 1024 and time.monotonic() < deadline):
        if (scan.staged or scan.cleanup) and time.monotonic() >= discovery_deadline:
            break
        try:
            pending = scan.pending is not None
            entry = next(scan)
        except StopIteration as exhausted:
            scan.finished = True
            scan.confirm_directory_end = exhausted.value is True
            scan.close()
            break
        if scan.seeking and not pending:
            resume_entries += 1
            if entry.name == scan.seeking:
                scan.seeking = ''
            continue
        seen_entries += 1
        if not pending and entry.name == scan.reopened:
            scan.reopened = None
            examined.append(entry.name)
            continue
        if not entry.name.endswith('.json'):
            examined.append(entry.name)
            continue
        canonical = entry if isinstance(entry, Path) else Path(entry.path)
        try:
            regular = stat.S_ISREG(canonical.lstat().st_mode)
        except FileNotFoundError:
            regular = False
        if not regular:
            examined.append(entry.name)
            continue
        result['scanned_entries'] += 1
        bundle = scan.source or _ReceiptBundle(canonical)
        scan.source = None
        verifying_archive = False
        try:
            with try_gateway_turn_transition(paths, bundle.key) as acquired:
                if not acquired:
                    examined.append(entry.name)
                    continue
                retirement = _read_receipt_retirement(paths, retirements, canonical)
                if retirement is not None:
                    scan.cleanup.append(retirement)
                    examined.append(entry.name)
                    continue
                if (not _capture_receipt_bundle(paths, bundle, before, deadline)
                        or _receipt_members(paths, canonical) != bundle.members):
                    examined.append(entry.name)
                    continue
                verifying_archive = True
                has_locator_rows = _receipt_has_locator_rows(locator, bundle)
                already_sealed = has_locator_rows and _bundle_already_sealed(paths, locator, bundle, deadline)
                if has_locator_rows and not already_sealed:
                    _receipt_deferral(result, bundle.key, canonical.relative_to(paths.root).as_posix(),
                                      'receipt_archive_coverage_conflict')
                    examined.append(entry.name)
                    continue
        except _ReceiptArchiveRecordUnreadable as error:
            _defer_unreadable_receipt_bundle(paths, bundle, result, error)
            examined.append(entry.name)
            continue
        except _ReceiptSourceDeferred as deferred:
            _receipt_deferral(result, deferred.request_id, deferred.relative, deferred.reason)
            examined.append(entry.name)
            continue
        except BlockingIOError:
            if time.monotonic() < deadline:
                if verifying_archive:
                    raise
                examined.append(entry.name)
                continue
            scan.pending, scan.source = entry, bundle
            break
        if not already_sealed or remove_loose:
            weight = bundle.weight
            if weight + result['bytes'] > min(max_bytes, _RECEIPT_MAX_SEGMENT_BYTES // 2):
                scan.pending, scan.source = entry, bundle
                break
            result['bytes'] += weight
            if already_sealed:
                scan.cleanup.append(bundle)
            else:
                scan.staged.append(bundle)
        examined.append(entry.name)
