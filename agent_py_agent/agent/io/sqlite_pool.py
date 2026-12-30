"""跨线程复用已核验的 SQLite 连接，由进程级登记表回收闲置连接，并为续租与控制面保留 FD 余量。"""

from __future__ import annotations

import ctypes
import errno
import logging
import os
import queue
import sqlite3
import stat
import sys
import threading
import time
from collections import Counter, OrderedDict, deque
from collections.abc import Callable, Hashable, Iterator
from concurrent.futures import Future
from contextlib import (
    AbstractContextManager,
    ExitStack,
    closing,
    contextmanager,
    nullcontext,
    suppress,
)
from contextvars import Context, ContextVar
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import ClassVar
from weakref import WeakSet, WeakValueDictionary, finalize, ref

from ..common.capacity_profile import SQLITE_FDS_PER_CONNECTION_COUNT
from ..concurrency.lock_order import held_locks
from ..observability import health_metrics
from ..observability.gateway_exec_stall import mark_wait, restore_wait
from .history_maintenance import (
    HISTORY_REPAIR_LOCK,
    HISTORY_REPAIR_PARALLELISM,
    HISTORY_REPAIR_RUNNING,
    HISTORY_REPAIR_WORKERS,
)
from .sqlite_connection import SQLITE_JOURNAL_SIZE_LIMIT_BYTES, TrackedSQLiteConnection
from .sqlite_gauges import GaugeFeed, PoolGauges

# 空闲达到此时长后即可由任意线程关闭连接，持续借用的连接不计入空闲。
SQLITE_POOL_IDLE_TIMEOUT_SECONDS = 60
# 借用触发的后台清退片的墙钟预算（毫秒），常规维护仍使用已配置的留存分片预算。
SQLITE_CHECKOUT_RETIREMENT_SLICE_MS = 75
# 为续租与控制面保留的 FD 余量：普通新连接在余量低于此数时先回收闲置连接，仍不足则延后，最后这些 FD 只给续租/控制。
SQLITE_FD_RESERVE_COUNT = 64
# 进程内普通 SQLite 连接准入容量的默认下界。
SQLITE_CONNECTIONS_PER_PROCESS_COUNT = 128
# 普通 SQLite 连接单库准入容量的默认下界。
SQLITE_CONNECTIONS_PER_DB_COUNT = 24
# 启用固定默认配置时进程留给 SQLite 保留车道的连接数。
SQLITE_RESERVED_CONNECTIONS_PER_PROCESS_COUNT = 8
# 启用固定默认配置时每库留给 SQLite 保留车道的连接数。
SQLITE_RESERVED_CONNECTIONS_PER_DB_COUNT = 2
# 进程内 SQLite 空闲连接缓存的默认容量下界。
SQLITE_CACHE_PER_PROCESS_COUNT = 96
# 单个 SQLite 数据库可保留的空闲连接数的默认容量下界。
SQLITE_CACHE_PER_DB_COUNT = 16
# SQLite 普通通道的默认准入等待上限，同库没有进展时也用此上限。
SQLITE_POOLED_CAPACITY_WAIT_SECONDS = 0.5
# 进程重复采样可用文件描述符容量的最短间隔。
FD_SAMPLE_INTERVAL_SECONDS = 0.25

# 4.1：当前执行段的容量类别；renewal/control 可动用保留的 FD 余量，ordinary 不能。
_CAPACITY_CLASS: ContextVar[str] = ContextVar("sqlite_capacity_class", default="ordinary")
_CAPACITY_CLASSES = frozenset({"ordinary", "renewal", "control"})
_EXTERNAL_POOL_LOCK = threading.Lock()
_EXTERNAL_POOLS = WeakSet()
_ACTIVE_EXTERNAL_POOLS = OrderedDict()
_EXTERNAL_IDLE_CLOCK = None
_EXTERNAL_IDLE_TICKET = None
# S3-4：本线程正借出的池写连接层数（BEGIN IMMEDIATE 之后到归还之前），供“事务内不等待”判定。
_POOLED_WRITE_DEPTH = threading.local()
# S3 复审 D-P1-4：本线程正借出的池连接（读写都算，只由本线程增删），供“事务内不等待”判定逐条看 in_transaction。
_POOLED_LEASED = threading.local()
_CHECKOUT_POLICY = threading.local()
# S3-4b：本线程经 open_budgeted_sqlite 打开的独立连接（弱引用列表，只由本线程增删），供“事务内不等待”判定。
_BUDGETED_OPENED = threading.local()
# S3-4b：上面的列表长到这么多条时，先清掉已关闭或已回收的连接再追加。
_BUDGETED_PRUNE_AT_COUNT = 64


# LLM: S3-6：生效上限 = max(常数, 容量画像派生值)，常数即现值下限（总方案 §2.2 规则 2）。默认全 0：没有 apply 的进程
#   （CLI、runner、测试）只按常数；只有 Gateway 启动时 apply 一次。
@dataclass(frozen=True)
class _AppliedSqliteLimits:
    per_db: int = 0
    per_process: int = 0
    cache_per_db: int = 0
    cache_per_process: int = 0
    fd_reserve: int = 0
    source: str = "constants"
    reasons: tuple[str, ...] = ()


_APPLIED_LIMITS = _AppliedSqliteLimits()


# 函数用途: 返回本进程生效的 SQLite 连接、缓存与 FD 预留上限及来源，供 /status 公布。
def sqlite_capacity_limits() -> dict[str, object]:
    applied = _APPLIED_LIMITS
    return {"per_db": max(SQLITE_CONNECTIONS_PER_DB_COUNT, applied.per_db),
            "per_process": max(SQLITE_CONNECTIONS_PER_PROCESS_COUNT, applied.per_process),
            "cache_per_db": max(SQLITE_CACHE_PER_DB_COUNT, applied.cache_per_db),
            "cache_per_process": max(SQLITE_CACHE_PER_PROCESS_COUNT, applied.cache_per_process),
            "fd_reserve": max(SQLITE_FD_RESERVE_COUNT, applied.fd_reserve),
            "source": applied.source, "reasons": list(applied.reasons)}


# LLM: 只在 Gateway 启动、容量画像就绪之后调用一次；派生值低于常数时常数胜出，生效值永不低于今天。
#   SQLite 未含 WAL-reset 修复时，连接与缓存上限保持常数（总方案 §2.4-1：S0-1 先于任何提高每库连接数的改动），
#   原因写入 reasons；FD 预留与该缺陷无关，照常取派生值（画像已按 FD 预算截断）。
#   60TUI-W1：per_db 是配置键 sqlite_connections_per_db 解析后的生效值（auto 已取 max(现值, 派生值)、显式值已按 FD
#   预算截断）；给出时取代派生的每库上限，每库缓存沿派生同一口径取其 1/4。WAL-reset 未修复时同样不生效。
# 函数用途: 按容量画像派生值（及运维配置的每库上限）设置本进程生效的 SQLite 上限，返回生效值。
def apply_sqlite_capacity_profile(derived: dict, *, wal_reset_fixed: bool, per_db: int | None = None) -> dict[str, object]:
    global _APPLIED_LIMITS

    def value(name):
        row = derived.get(name)
        return max(0, int(row.get("value") or 0)) if isinstance(row, dict) else 0

    connections = {"per_db": value("sqlite_db_max"), "per_process": value("sqlite_process_max"),
                   "cache_per_db": value("sqlite_db_cache"), "cache_per_process": value("sqlite_process_cache")}
    if type(per_db) is int and per_db > 0:
        connections.update(per_db=per_db, cache_per_db=max(1, per_db // 4))
    _APPLIED_LIMITS = _AppliedSqliteLimits(
        **(connections if wal_reset_fixed else {}), fd_reserve=value("fd_reserve"), source="capacity_profile",
        reasons=() if wal_reset_fixed else ("sqlite_wal_reset_affected",))
    return sqlite_capacity_limits()


@dataclass(eq=False)
class _PathState:
    path: Path
    writer: threading.RLock = field(default_factory=threading.RLock)
    generation: int = 0
    file_binding: tuple | None = None
    lock: threading.Lock = field(default_factory=threading.Lock)

    def current_generation(self) -> int:
        with self.lock:
            return self.generation


@dataclass(eq=False)
class _Entry:
    state: _PathState
    conn: sqlite3.Connection
    identity: tuple
    generation: int
    leased: bool = True
    closed: bool = False
    idle_since: float = 0.0
    # S0-5：本次借出的单调时刻，供 /status 报告每库最久未归还的借出时长；不参与任何回收判定。
    leased_since: float = field(default_factory=health_metrics.monotonic)
    capacity: _ConnectionTicket | None = None
    cache_kind: object = None
    # S3-7：打开时的行/文本工厂，归还到共享空闲栈前恢复。
    factories: tuple = (None, str)
    lock: threading.Lock = field(default_factory=threading.Lock)
    prepare_close: Callable[[sqlite3.Connection], None] | None = None
    # 只排清退优先级；绝不作为连接身份或授权依据。
    last_owner: Path | None = None


class _Registry:
    def __init__(self):
        self.lock = threading.Lock()
        self.pool_feed = GaugeFeed()
        self.engine_feed = GaugeFeed()
        self.gauges = PoolGauges()
        self.paths: WeakValueDictionary[Path, _PathState] = WeakValueDictionary()
        self.entries: dict[Path, set[_Entry]] = {}
        # S3-7：每个 (库路径, 池种类) 一个跨线程共享的空闲栈（后进先出），只放已缓存、未借出的条目。
        self.idle: dict[tuple, list[_Entry]] = {}
        # 每个栈仍按后进先出借用。跨栈按实际归还次序回收，与后台轮转游标无关。
        self.idle_lru: OrderedDict[_Entry, None] = OrderedDict()
        # 按车道所在 owner 分组。仅空闲条目入组，活跃 owner 暂离候选队列。
        self.active_owners: Counter[Path] = Counter()
        self.owner_idle: dict[Path, OrderedDict[_Entry, None]] = {}
        self.owner_lru: OrderedDict[Path, None] = OrderedDict()
        self.next_retirement = float("-inf")
        self.retirement_order = OrderedDict()
        self.retirement_slice_lock = threading.Lock()
        self.retirement_request_lock = threading.Lock()
        self.retirement_future = None
        self.retirement_failure: BaseException | None = None
        self.retirement_source = 0
        # 只登记尚未收完的库。同一库在复制中收到新通知，仍只排下一份。
        self.checkpoints: OrderedDict[Path, Callable[[Path], bool | None]] = OrderedDict()
        self.checkpoint_turns = 0
        self.checkpoints_deferred = False
        self.checkpoint_active: Path | None = None

    def state(self, path: Path) -> _PathState:
        with self.lock:
            state = self.paths.get(path)
            if state is None:
                self.paths[path] = state = _PathState(path)
            return state

    def _note_locked(self, entry):
        self.pool_feed.set(id(entry.conn), (entry.state.path, entry.leased, entry.closed, entry.leased_since))

    def add(self, entry: _Entry) -> None:
        with self.lock:
            self.entries.setdefault(entry.state.path, set()).add(entry)
            self._note_locked(entry)
            self.retirement_order[entry] = None

    @contextmanager
    def owner_lane(self, owner: Path):
        with self.lock:
            self.active_owners[owner] += 1
            self.owner_lru.pop(owner, None)
        try:
            yield
        finally:
            if self is _REGISTRY:
                with self.lock:
                    self.active_owners[owner] -= 1
                    if not self.active_owners[owner]:
                        del self.active_owners[owner]
                        if owner in self.owner_idle:
                            self.owner_lru[owner] = None

    def owner_share(self, owner: Path) -> int:
        # 先按活跃 owner 平分，再分给同一 owner 的并发车道；已占用项不强退。
        limit = max(SQLITE_CACHE_PER_PROCESS_COUNT, _APPLIED_LIMITS.cache_per_process)
        with self.lock:
            return max(1, limit // max(1, len(self.active_owners)) // max(1, self.active_owners[owner]))

    def _unlink_idle_locked(self, entry: _Entry) -> None:
        self.idle_lru.pop(entry, None)
        owner = entry.last_owner
        if owner is not None:
            group = self.owner_idle.get(owner)
            if group is not None:
                group.pop(entry, None)
                if not group:
                    del self.owner_idle[owner]
                    self.owner_lru.pop(owner, None)

    def push_idle(self, entry: _Entry) -> None:
        from .sqlite_scope import current_sqlite_owner

        owner = current_sqlite_owner()
        with self.lock:
            entry.idle_since = _now()
            self._note_locked(entry)
            self.idle.setdefault((entry.state.path, entry.cache_kind), []).append(entry)
            self.idle_lru[entry] = None
            entry.last_owner = owner
            if owner is not None:
                self.owner_idle.setdefault(owner, OrderedDict())[entry] = None
                if owner not in self.active_owners:
                    self.owner_lru[owner] = None
                    self.owner_lru.move_to_end(owner)

    # 函数用途: 取该池种类最近归还的一条空闲条目；栈空返回 None（取到的条目仍须由调用方在条目锁下确认可借）。
    def pop_idle(self, key: tuple) -> _Entry | None:
        with self.lock:
            stack = self.idle.get(key)
            if not stack:
                return None
            entry = stack.pop()
            self._unlink_idle_locked(entry)
            if not stack:
                del self.idle[key]
            return entry

    def close(self, entry: _Entry) -> None:
        # 调用方已独占租期或已标记关闭。保留登记直到物理关闭完成。
        with self.lock:
            self._note_locked(entry)
        try:
            if entry.prepare_close is not None:
                entry.prepare_close(entry.conn)
            entry.conn.close()
        except BaseException:
            with entry.lock:
                entry.generation = -1
                entry.closed = False
                with self.lock:
                    self._note_locked(entry)
                    self._unlink_idle_locked(entry)
            raise
        if entry.capacity is not None:
            entry.capacity.release()
        with self.lock:
            path = entry.state.path
            group = self.entries[path]
            group.remove(entry)
            self.pool_feed.set(id(entry.conn), None)
            del self.retirement_order[entry]
            self._unlink_idle_locked(entry)
            if not group:
                del self.entries[path]
            key = path, entry.cache_kind
            stack = self.idle.get(key)
            if stack is not None and entry in stack:
                stack.remove(entry)
                if not stack:
                    del self.idle[key]

    def retire_idle(self, now: float, *, path: Path | None = None) -> int:
        with self.lock:
            groups = self.entries.values() if path is None else (self.entries.get(path, ()),)
            entries = [entry for group in groups for entry in group]
        retired = 0
        for entry in entries:
            with entry.lock:
                if entry.closed or entry.leased or now - entry.idle_since < SQLITE_POOL_IDLE_TIMEOUT_SECONDS:
                    continue
                entry.closed = True
            self.close(entry)
            retired += 1
        return retired

    def idle_candidates(self, now, deadline):
        if not self.lock.acquire(blocking=False):
            return
        try:
            remaining = len(self.retirement_order)
        finally:
            self.lock.release()
        for _ in range(remaining):
            if _now() >= deadline or not self.lock.acquire(blocking=False):
                return
            try:
                if not self.retirement_order:
                    return
                entry = next(iter(self.retirement_order))
                self.retirement_order.move_to_end(entry)
            finally:
                self.lock.release()
            retired = 0
            if entry.lock.acquire(blocking=False):
                try:
                    eligible = (not entry.closed and not entry.leased and
                                (entry.generation < 0 or now - entry.idle_since >= SQLITE_POOL_IDLE_TIMEOUT_SECONDS))
                    if eligible and _now() < deadline:
                        entry.closed = True
                    else:
                        eligible = False
                finally:
                    entry.lock.release()
                if eligible:
                    try:
                        self.close(entry)
                    except Exception:
                        _log_idle_close_failure(entry)
                        raise
                    retired = 1
            yield retired

    def _oldest_idle_locked(self, by_owner):
        if by_owner:
            owner = next(iter(self.owner_lru), None)
            if owner is not None:
                return next(iter(self.owner_idle[owner]))
        item = next(iter(self.idle_lru), None)
        if by_owner and item is not None and item.last_owner in self.active_owners:
            return None
        return item

    def reclaim_oldest_idle(self, *, by_owner=False) -> bool:
        from ..runtime_db.recovery_guard import evict_parked_runtime_connection

        # 两处空闲登记锁不嵌套。若候选已借出或归还过，放弃本次可选回收。
        with self.lock:
            entry = self._oldest_idle_locked(by_owner)
            since = entry.idle_since if entry is not None else None
        if evict_parked_runtime_connection(before=since):
            return True
        if entry is None:
            return False
        with entry.lock:
            if (entry.closed or entry.leased or entry.generation < 0 or entry.capacity.lane != "ordinary"
                    or entry.idle_since != since):
                return False
            with self.lock:
                if entry not in self.idle_lru or (by_owner and self._oldest_idle_locked(True) is not entry):
                    return False
                self._unlink_idle_locked(entry)
                entry.closed = True
        try:
            self.close(entry)
        except Exception:
            _log_idle_close_failure(entry)
            return False
        return True

    def evict_idle(self, *, lane, requester, path=None):
        """压力下只退一条同车道的空闲实体；在全局登记锁外关闭。"""
        with self.lock:
            groups = self.entries.values() if path is None else (self.entries.get(path, ()),)
            candidates = tuple(entry for group in groups for entry in group)
        for entry in candidates:
            with entry.lock:
                if entry.closed or entry.leased or entry.generation < 0 or entry.capacity.lane != lane:
                    continue
                entry.closed = True
            try:
                self.close(entry)
            except Exception:
                if entry.state.path == requester:
                    raise
                _log_idle_close_failure(entry)
                return False
            return True
        return False

    def invalidate(self, state: _PathState, *, before_close: Callable[[sqlite3.Connection], None] | None = None) -> int:
        with state.lock:
            state.generation += 1
            generation = state.generation
        with self.lock:
            entries = tuple(self.entries.get(state.path, ()))
        for entry in entries:
            with entry.lock:
                if entry.closed or entry.generation >= generation:
                    continue
                # 损坏退役时以保留日志的关闭方式为准，借出中的连接也在归还时执行。
                if before_close is not None:
                    entry.prepare_close = before_close
                if entry.leased:
                    continue
                entry.closed = True
            self.close(entry)
        return generation


def _log_idle_close_failure(entry: _Entry) -> None:
    logging.getLogger(__name__).warning(
        "SQLITE_IDLE_CLOSE_FAILED database=%s physical_close=unconfirmed 下一步由存储退役工位重试",
        entry.state.path,
        exc_info=True,
    )


_REGISTRY = _Registry()
_INHERITED_REGISTRIES: list[_Registry] = []


def _after_fork() -> None:
    global _REGISTRY, _CAPACITY, _EXTERNAL_POOL_LOCK, _EXTERNAL_POOLS, _ACTIVE_EXTERNAL_POOLS
    global _EXTERNAL_IDLE_CLOCK, _EXTERNAL_IDLE_TICKET, _COLLECTED_RELEASES
    global _BUDGETED_OPENED, _POOLED_LEASED, _POOLED_WRITE_DEPTH, _CHECKOUT_POLICY
    # 子进程不借用继承的 SQLite 连接或锁，也不从 fork 回调调用 SQLite C 接口。
    _INHERITED_REGISTRIES.append(_REGISTRY)
    # 网关队列和条件变量也持有这把锁，原地重置才能继续共用。
    HISTORY_REPAIR_LOCK._at_fork_reinit()
    HISTORY_REPAIR_RUNNING.clear()
    _REGISTRY = _Registry()
    _CAPACITY = _CapacityLedger()
    _EXTERNAL_POOL_LOCK = threading.Lock()
    _EXTERNAL_POOLS = WeakSet()
    _ACTIVE_EXTERNAL_POOLS = OrderedDict()
    _EXTERNAL_IDLE_CLOCK = None
    _EXTERNAL_IDLE_TICKET = None
    _COLLECTED_RELEASES = queue.SimpleQueue()
    _BUDGETED_OPENED = threading.local()
    _POOLED_LEASED = threading.local()
    _CHECKOUT_POLICY = threading.local()
    _POOLED_WRITE_DEPTH = threading.local()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork)


def _now() -> float:
    return time.monotonic()


def _absolute(path: Path) -> Path:
    return Path(os.path.abspath(path))


def invalidate(path: Path, *, before_close: Callable[[sqlite3.Connection], None] | None = None) -> None:
    """使该库的连接换代。仍在租期内的连接由归还者关闭。"""
    registry = _REGISTRY
    with registry.lock:
        state = registry.paths.get(_absolute(path))
    if state is not None:
        registry.invalidate(state, before_close=before_close)


# LLM: 由 Gateway 退役段定期调用；S3-11a 起也清理跨线程停放栈（到期的、库已有恢复意图的）。只关闲置项，不碰借出中的连接。
# 函数用途: 回收达到空闲期限的物理连接，返回实际关闭数。
def retire_idle_connections(
    *, now: float | None = None, path: Path | None = None, max_entries: int | None = None, deadline: float | None = None,
) -> int:
    """回收空闲连接；Gateway 可给全进程巡检传入每片条数和单调钟截止时间。"""
    cutoff = _now() if now is None else now
    if path is not None:
        from ..runtime_db.recovery_guard import sweep_parked_runtime_connections

        target = _absolute(path)
        return _REGISTRY.retire_idle(cutoff, path=target) + sweep_parked_runtime_connections(cutoff, path=target)
    if max_entries is not None and deadline is not None:
        return _retire_idle_slice(cutoff, max_entries, deadline)

    from ..runtime_db.recovery_guard import sweep_parked_runtime_connections

    drain_collected_releases()
    return (_REGISTRY.retire_idle(cutoff) + sum(pool.retire_idle(cutoff) for pool in _external_pools())
            + sweep_parked_runtime_connections(cutoff))


def schedule_idle_retirement(*, max_entries: int, max_ms: int) -> bool:
    """在原存储清退工位提交至多一片；物理关闭可能进入不可抢占的 fsync。"""
    _dispatch_checkpoint(_REGISTRY, maintenance=True)
    return _schedule_idle_retirement(_REGISTRY, max_entries=max_entries, max_ms=max_ms)


def schedule_owner_reclaim(path: Path) -> None:
    """只为一次已发生的满缓存借用请求一个名额；沿用异步清退工位与其在途合并。"""
    try:
        _schedule_idle_retirement(_REGISTRY, max_entries=1, max_ms=SQLITE_CHECKOUT_RETIREMENT_SLICE_MS,
                                  checkout_at=_now(), owner_pressure=path)
    except Exception:
        logging.getLogger(__name__).warning("SQLITE_IDLE_RETIREMENT_SUBMIT_FAILED 将在后续维护重试", exc_info=True)


def _schedule_idle_retirement(registry: _Registry, *, max_entries: int, max_ms: int,
                              checkout_at: float | None = None, owner_pressure: Path | None = None) -> bool:
    from ..concurrency.daemon_executor import DeferredCall
    from ..runtime_db.recovery_guard import parked_runtime_connections_present

    if not registry.retirement_request_lock.acquire(blocking=False):
        return True
    try:
        if checkout_at is not None and owner_pressure is None:
            if checkout_at < registry.next_retirement:
                return False
            registry.next_retirement = checkout_at + SQLITE_POOL_IDLE_TIMEOUT_SECONDS
        elif checkout_at is None and registry.retirement_failure is not None:
            failure, registry.retirement_failure = registry.retirement_failure, None
            raise failure
        previous = registry.retirement_future
        if previous is not None:
            if not previous.done():
                return False
            registry.retirement_future = None
            if checkout_at is not None:
                # 借用仍可请求下一片，留一份失败回执给原维护段退避。
                if registry.retirement_failure is None:
                    registry.retirement_failure = previous.exception()
            elif not previous.result() and _COLLECTED_RELEASES.empty():
                return False
        if (not registry.retirement_order and not _ACTIVE_EXTERNAL_POOLS
                and not parked_runtime_connections_present() and _COLLECTED_RELEASES.empty()):
            return False
        if not _EXTERNAL_POOL_LOCK.acquire(blocking=False):
            return True
        try:
            clock = _storage_retirement_clock_locked()
        finally:
            _EXTERNAL_POOL_LOCK.release()
        future = Future()

        def retire():
            try:
                if owner_pressure is None:
                    closed = retire_idle_connections(max_entries=max_entries, deadline=_now() + max_ms / 1000)
                else:
                    # 只在空上下文清退。此时若已释放名额、单库已满或候选重新活跃，放弃本次。
                    closed = int(registry is _REGISTRY and reclaim_scope_cache_slot(owner_pressure, by_owner=True))
            except BaseException as exc:
                future.set_exception(exc)
            else:
                future.set_result(closed)

        call = Context().run(DeferredCall, retire)
        try:
            clock.start(call, 0)
        except BaseException:
            call.cancel()
            raise
        registry.retirement_future = future
        return True
    finally:
        registry.retirement_request_lock.release()


def _retire_idle_slice(now, max_entries, deadline):
    from ..runtime_db.recovery_guard import (
        parked_retirement_candidates,
        unclosed_parked_retirement_candidates,
    )

    registry = _REGISTRY
    if _now() >= deadline or not registry.retirement_slice_lock.acquire(blocking=False):
        return 0
    try:
        sources = [
            registry.idle_candidates(now, deadline),
            parked_retirement_candidates(now, deadline),
            unclosed_parked_retirement_candidates(deadline),
            _external_retirement_candidates(now, deadline),
            _collected_retirement_candidates(deadline),
        ]
        active = len(sources)
        retired = 0
        while active and max_entries > 0 and _now() < deadline:
            index = registry.retirement_source
            registry.retirement_source = (index + 1) % len(sources)
            source = sources[index]
            if source is None:
                continue
            count = next(source, None)
            if count is None:
                sources[index] = None
                active -= 1
            else:
                retired += count
                max_entries -= 1
        return retired
    finally:
        registry.retirement_slice_lock.release()


# LLM: 只在本执行段内生效、退出即还原；类别不授予任何数据库权限，只决定能否动用保留的 FD 余量。
# 函数用途: 标记续租（renewal）或控制面（control）执行段，普通连接被延后时它们仍能新开连接。
@contextmanager
def sqlite_capacity_class(kind: str) -> Iterator[None]:
    if kind not in _CAPACITY_CLASSES:
        raise ValueError(f"unknown sqlite capacity class: {kind}")
    token = _CAPACITY_CLASS.set(kind)
    try:
        yield
    finally:
        _CAPACITY_CLASS.reset(token)


def capacity_class() -> str:
    return _CAPACITY_CLASS.get()


@contextmanager
def sqlite_fd_sampling_slice(deadline: float | None) -> Iterator[None]:
    """只给可续读的维护片使用：不排队等别人的 FD 校准，不改变容量车道和写锁策略。"""
    previous = getattr(_CHECKOUT_POLICY, "fd_sample_deadline", None)
    if previous is not None:
        deadline = previous if deadline is None else min(previous, deadline)
    _CHECKOUT_POLICY.fd_sample_deadline = deadline
    try:
        yield
    finally:
        _CHECKOUT_POLICY.fd_sample_deadline = previous


# LLM: S3-5：账本只有一把锁，锁内只做常数时间的计数，不列目录、不做系统调用。
#   - FD 校准（列 /dev/fd，3k 个 FD 约 0.5–1 ms）在锁外进行，同一时刻只有一个线程测量，并发请求复用足够新的结果。
#     两次校准之间，按 SQLite 连接 FD 的增量估算（只加不减，偏保守）。离软限过近时，以本次请求之后的一次测量为准。
#   - 定向唤醒：等待者按被拒原因登记。每库上限只等同库的归还，进程级与 FD 原因等任意归还。
#     归还只唤醒这两类相关的等待者，不再 notify_all 所有队头。
#   - 不按库拆计数锁：CPython 没有原子 CAS，进程级计数每次预约都要加锁，按库再拆一把锁只会多加一次锁。
#   - S3 复审 D-P1-3：入睡前的"尝试之后有没有进展"也按范围判断。每库原因只看该库所在格的进展序号，不再看全局序号：
#     否则多库高频归还时，尝试与入睡之间几乎总有别的库归还，队头每次都不睡，空转着反复抢这把锁直到等待上限。
#   - S3-11e（锁内尾延迟）：锁内不分配会计入回收阈值的对象（集合、生成器、迭代器、deque、条件变量），也不做 Path 的
#     首次哈希（要解析并格式化路径）。计数键在票据构造时算好并先哈希一次（3.14 起元组缓存哈希）；唤醒与 FIFO 移交
#     在放锁之后：进展等待者的条件变量挂在单独的 wake_lock 上，推进序号与登记/注销等待者都在 self.lock 内，所以
#     推进的一方在锁内就取到了要唤醒的等待格，放锁后再 notify，被唤醒者不再回头挤账本锁。
#     两把锁从不嵌套：持 self.lock 时不取 wake_lock，持 wake_lock 时不取 self.lock。
#   - 锁内持有时长按墙钟每次都记（ledger_hold）；同一窗口的本线程 CPU 时长按 1/N 采样（ledger_hold_cpu），
#     两者相差大说明持锁时被抢占或被别的线程的 STW 回收停住，相近说明是锁内工作本身。
_ANY_DATABASE = None
# 按库进展序号的分格数（个）：固定大小，不随库的数量增长；不同库落在同一格只会多一次无害的重试。
_PROGRESS_STRIPES_COUNT = 1024
# thread_time_ns 在 macOS 上是一次 mach 调用（实测单线程约 0.2 µs、16 线程并发约 0.35–0.7 µs），每次持锁都测会拉长锁内时长。
# 账本锁内 CPU 时长的采样间隔（次）：预约与归还各自每这么多次持锁测一次本线程 CPU 时间，摊到每次持锁约几十纳秒。
_LEDGER_CPU_SAMPLE_EVERY_COUNT = 16


# 函数用途: 库在按库进展序号里的格号（在锁外算好再进锁）。
def _progress_stripe(database) -> int:
    return hash(database) % _PROGRESS_STRIPES_COUNT


class _CapacityLedger:
    def __init__(self):
        self.lock = threading.Lock()
        self.sampling = threading.Lock()
        # S3-11e：进展等待者的条件变量用的锁；只在 notify 与入睡/醒来复查时持有，与 self.lock 从不嵌套。
        self.wake_lock = threading.Lock()
        # S3-11e：预约与归还各自距下一次 CPU 时长采样还剩的持锁次数（在 self.lock 内递减）。分开计数：两者常成对交替，
        #   合用一个计数且间隔为偶数时会只采到其中一种。
        self.reserve_cpu_countdown = _LEDGER_CPU_SAMPLE_EVERY_COUNT
        self.release_cpu_countdown = _LEDGER_CPU_SAMPLE_EVERY_COUNT
        self.sequence = 0
        self.db_sequences = [0] * _PROGRESS_STRIPES_COUNT
        self.wakeups = {}
        self.cached = Counter()
        self.waiters = {}
        self.reserved_feed = GaugeFeed()
        self.queued_feed = GaugeFeed()
        self.queued_total = 0
        self.cache_total = 0
        self.by_type = Counter()
        self.by_db = Counter()
        self.by_source = Counter()
        self.fd_by_lane = Counter()
        self.pending_fd = 0
        self.live_fd = 0
        self.fd_sample = None

    # LLM: S3-11e：计数键用票据构造时算好的（哈希也已在锁外算过），不在锁内拼元组；两条保留车道的 FD 余量逐条相加，
    #   不用生成器（生成器与迭代器都会计入回收阈值，可能让一次 STW 回收落在锁内）。判定结果与旧写法相同。
    # 函数用途: 锁内判定（调用方持 self.lock）。返回 (拒绝原因, 是否离 FD 软限过近)；过近时由调用方在锁外重新测量后复判。
    def _refusal(self, ticket, db_limit, process_limit, source_limit, soft):
        backend, lane = ticket.backend, ticket.lane
        if self.by_type[ticket.type_key] >= process_limit:
            return backend + "_connection_capacity_process", False
        if self.by_db[ticket.db_key] >= db_limit:
            return backend + "_connection_capacity_database", False
        if ticket.source_key is not None and self.by_source[ticket.source_key] >= source_limit:
            return backend + "_pool_capacity", False
        if not ticket.fds:
            return "", False
        reserved_per_lane = max(SQLITE_FD_RESERVE_COUNT, _APPLIED_LIMITS.fd_reserve) // 2
        if lane != "ordinary" and self.fd_by_lane[lane] + ticket.fds > reserved_per_lane:
            return lane + "_fd_capacity", False
        sample = self.fd_sample
        if soft is None or sample is None:
            return "", False
        keep = 0
        if lane != "renewal":
            keep += max(0, reserved_per_lane - self.fd_by_lane["renewal"])
        if lane != "control":
            keep += max(0, reserved_per_lane - self.fd_by_lane["control"])
        estimate = sample[1] + max(0, self.live_fd - sample[2])
        near = soft - estimate - self.pending_fd < 2 * (keep + ticket.fds)
        return ("fd_reserve_exhausted" if estimate + self.pending_fd + ticket.fds + keep > soft else ""), near

    # LLM: 锁外采样一次（Darwin 原生查询或 /dev/fd）。样本时间和 live_fd 取自采样前，这期间打开的连接可能被重复计入，
    #   估算只会偏保守。新样本与旧估算相差超过 FD 预留时计 fd_estimate_drift，并以实数为准。
    #   S3-11e：新样本元组在锁外建好，锁内只交换引用。
    # 函数用途: 普通预约仍排队复用测量；可续读的限时片遇忙直接退让，不跳过复测。平台无法计数时沿用原估算。
    def calibrate(self, stale_before) -> str | None:
        sample = self.fd_sample
        if sample is not None and sample[0] >= stale_before:
            return None
        deadline = getattr(_CHECKOUT_POLICY, "fd_sample_deadline", None)
        if not self.sampling.acquire(blocking=deadline is None):
            return "fd_sampling_busy"
        try:
            sample = self.fd_sample
            if sample is not None and sample[0] >= stale_before:
                return None
            with self.lock:
                live = self.live_fd
            started = _now()
            if deadline is not None and started >= deadline:
                return "fd_sampling_deadline"
            fds = _open_fds()
            # 系统调用本身不可抢占。超片返回时既不发票也不发布迟到的采样。
            if deadline is not None and _now() >= deadline:
                return "fd_sampling_deadline"
            if fds is None:
                return None
            fd_count = len(fds)
            sample = (started, fd_count, live)
            with self.lock:
                previous, self.fd_sample = self.fd_sample, sample
        finally:
            self.sampling.release()
        if previous is not None:
            drift = abs(fd_count - (previous[1] + max(0, live - previous[2])))
            if drift > max(SQLITE_FD_RESERVE_COUNT, _APPLIED_LIMITS.fd_reserve):
                health_metrics.SQLITE_ADMISSION.add("fd_estimate_drift")
        return None

    # LLM: S3-11e：记账用票据上现成的计数键（锁内不分配）。墙钟窗口（ledger_hold）每次都记，语义不变：取锁之后到
    #   放锁之前；每 _LEDGER_CPU_SAMPLE_EVERY_COUNT 次预约持锁在同一窗口内再测一次本线程 CPU 时长（ledger_hold_cpu），
    #   两个直方图都在放锁后写入。
    # 函数用途: 一次锁内判定与记账，返回 (拒绝原因, 是否需要重新测量后复判)。
    #   离软限过近时（FD 拒绝必然过近），decide 为假就不记账、不拒绝，交给调用方在锁外重新测量后复判。
    def _admit(self, ticket, db_limit, process_limit, source_limit, soft, *, decide):
        with self.lock:
            held = health_metrics.monotonic()
            self.reserve_cpu_countdown -= 1
            cpu = health_metrics.thread_time_ns() if self.reserve_cpu_countdown <= 0 else None
            refusal, near = self._refusal(ticket, db_limit, process_limit, source_limit, soft)
            recheck = near and not decide
            if recheck:
                refusal = ""
            elif not refusal:
                self.by_type[ticket.type_key] += 1
                self.by_db[ticket.db_key] += 1
                if ticket.backend == "sqlite":
                    self.reserved_feed.set(ticket.db_key, self.by_db[ticket.db_key])
                if ticket.source_key is not None:
                    self.by_source[ticket.source_key] += 1
                self.pending_fd += ticket.fds
                self.fd_by_lane[ticket.lane] += ticket.fds
                ticket.state = "pending"
            if cpu is not None:
                self.reserve_cpu_countdown = _LEDGER_CPU_SAMPLE_EVERY_COUNT
                cpu = health_metrics.thread_time_ns() - cpu
            hold = health_metrics.monotonic() - held
        health_metrics.SQLITE_LEDGER_HOLD.observe(hold, "reserve")
        if cpu is not None:
            health_metrics.SQLITE_LEDGER_HOLD_CPU.observe(cpu / 1e9, "reserve")
        return refusal, recheck

    def reserve(self, ticket, db_limit, process_limit, source_limit):
        soft = _fd_soft_limit() if ticket.fds else None
        requested = _now()
        if soft is not None and (refusal := self.calibrate(requested - FD_SAMPLE_INTERVAL_SECONDS)):
            return refusal
        refusal, recheck = self._admit(ticket, db_limit, process_limit, source_limit, soft, decide=False)
        if recheck:
            if refusal := self.calibrate(requested):
                return refusal
            refusal, _ = self._admit(ticket, db_limit, process_limit, source_limit, soft, decide=True)
        return refusal

    def opened(self, ticket):
        with self.lock:
            if ticket.state == "pending":
                self.pending_fd -= ticket.fds
                self.live_fd += ticket.fds
                ticket.state = "open"

    def offer_cache(self, ticket, *, replace_idle=False):
        with self.lock:
            if ticket.cached:
                return True
            limits = _APPLIED_LIMITS
            if ticket.state != "open" or ticket.lane != "ordinary":
                return False
            db_full = self.cached[ticket.database] >= max(SQLITE_CACHE_PER_DB_COUNT, limits.cache_per_db)
            if not db_full and self.cache_total < max(SQLITE_CACHE_PER_PROCESS_COUNT, limits.cache_per_process):
                ticket.cached = True
                self.cached[ticket.database] += 1
                self.cache_total += 1
                return True
        # 匿名库保存跨租期扫描进度：只替换一条空闲连接，再按原两项额度竞争，不等待或超卖。
        if replace_idle and _evict_for_refusal(ticket.database,
                "sqlite_connection_capacity_database" if db_full else "sqlite_connection_capacity_process"):
            return self.offer_cache(ticket)
        return False

    # LLM: S3-11e：调用方不持 self.lock。两个等待格由调用方在推进序号的同一段 self.lock 内取出（等待者的登记/注销也在
    #   self.lock 内），所以取到的就是推进那一刻在等的全部等待者；之后才来的等待者登记时已能看到新序号，不会入睡。
    #   notify 在 wake_lock 下进行，被唤醒者在 wake_lock 下复查，不再回头挤账本锁。取到的格可能已被注销：notify 一个
    #   没人等的条件变量无害。两格都为空时不取任何锁。
    # 函数用途: 放锁后唤醒归还/进展时取出的两类等待格（等该库的与等任意归还的）。
    def _wake(self, waiting, any_waiting):
        if waiting is None and any_waiting is None:
            return
        with self.wake_lock:
            if waiting is not None:
                waiting[0].notify_all()
            if any_waiting is not None and any_waiting is not waiting:
                any_waiting[0].notify_all()

    # LLM: S3-11e：推进序号与取出等待格在同一段 self.lock 内，notify 在放锁之后（见 _wake）。没有任何等待者时（常态）
    #   不算库路径的哈希。
    # 函数用途: 记一次与 database 相关的进展（池归还空闲连接、取消或中断），只唤醒相关等待者。
    def note_progress(self, database):
        stripe = _progress_stripe(database)
        with self.lock:
            self.sequence += 1
            self.db_sequences[stripe] += 1
            waiting = any_waiting = None
            if self.wakeups:
                waiting = self.wakeups.get(database)
                any_waiting = self.wakeups.get(_ANY_DATABASE)
        self._wake(waiting, any_waiting)

    # LLM: S3-11e：锁内只读两个整数，结果元组在放锁后组装。
    # 函数用途: 尝试前的进展快照：(全局序号, database 所在格的序号)。
    def progress(self, database=_ANY_DATABASE):
        stripe = _progress_stripe(database)
        with self.lock:
            sequence, db_sequence = self.sequence, self.db_sequences[stripe]
        return sequence, db_sequence

    # LLM: previous 为 (库, 尝试前的 progress(库) 快照)。库为 _ANY_DATABASE 时看全局序号，任意归还都算进展（进程级与 FD
    #   原因）；否则只看该库所在格的序号，只有该库（或同格的库）的归还与进展通知才算。入睡前已经有相关进展就立即返回真，
    #   由调用方重试，不会漏掉唤醒。
    #   S3-11e：条件变量挂在 wake_lock 上。"复查进展 + 登记"在同一段 self.lock 内：推进序号的一方（也在 self.lock 内）
    #   要么排在登记之前（登记时的复查已看到新序号，立即返回），要么排在之后（它取到这个等待格，放锁后在 wake_lock 下
    #   notify：本线程若已入睡就被唤醒；若还没入睡，入睡前在 wake_lock 下的复查已能看到新序号）。所以不会漏唤醒。
    #   等待格在锁外预先建好，锁内只挂上去；注销在放开 wake_lock 之后另取 self.lock，两把锁从不嵌套。
    # 函数用途: 等到 previous 之后的相关进展；返回是否有进展（超时为假）。
    def wait_for_progress(self, previous, timeout):
        database, (sequence, db_sequence) = previous
        if database is _ANY_DATABASE:
            def moved():
                return self.sequence != sequence
        else:
            stripe = _progress_stripe(database)

            def moved():
                return self.db_sequences[stripe] != db_sequence
        fresh = [threading.Condition(self.wake_lock), 0]
        with self.lock:
            if moved():
                return True
            slot = self.wakeups.get(database)
            if slot is None:
                slot = self.wakeups[database] = fresh
            slot[1] += 1
        try:
            with self.wake_lock:
                return slot[0].wait_for(moved, timeout=timeout)
        finally:
            with self.lock:
                slot[1] -= 1
                if not slot[1]:
                    del self.wakeups[database]

    def waiter_refusal(self, database):
        with self.lock:
            queue = self.waiters.get(database)
            return queue[0][1] if queue else None

    # LLM: ready 有两种唤醒来源：队头移交（离队者在 self.lock 下摘除自己、放锁后置位，S3-11e）与取消（中断/取消令牌
    #   回调）。只凭"被唤醒"进入会在唤醒与取消判断不一致时越过队头（例如收尾屏蔽了取消判断），所以醒来后在锁下确认
    #   自己是队头（S1-2）：是就进入；不是就清零，再查一次取消（清零前到达的取消靠持久的中断/取消标志看见，之后到达的
    #   会重新置位），然后按原 deadline 的剩余时间重等；超时仍按原拒绝退出。清零必须留在 self.lock 内：移交方的摘除
    #   也在 self.lock 内，于是"不是队头 → 清零"总排在使本线程成为队头的那次摘除之前，放锁后的置位不会被清掉。
    # 函数用途: 等到自己成为该键 FIFO 的队头；超时抛出原拒绝，可取消时取消即抛出。
    def _wait_for_head(self, queue, ready, deadline, refusal, *, cancellable, check=None):
        check = check or check_read_cancelled
        while True:
            acquired = ready.wait(max(0.0, deadline - _now()))
            if cancellable:
                check()
            if not acquired:
                raise refusal
            with self.lock:
                if queue[0][0] is ready:
                    return
                ready.clear()
            if cancellable:
                check()

    # LLM: S3-11e：入队用的 deque 与条目元组在锁外建好，等待键也在锁外先哈希一次；锁内只挂上去、摘下来（摘除按同一
    #   条目对象的身份命中）。置位都在放锁之后：入队即队头的置位自己的 ready（只有本线程等它）；离队者在锁内摘除自己
    #   并取出新队头，放锁后再置位它。新队头若在置位前因别的原因醒来，它在锁下看到自己已是队头就进入，迟到的置位落在
    #   不再等待的 Event 上；它若在置位前离队，离队时会把队头继续移交下去。清零与摘除的先后见 _wait_for_head。
    # 函数用途: 按等待键排 FIFO，只有队头进入；离队时把队头移交给下一位。
    @contextmanager
    def fifo_turn(self, database, deadline, refusal, *, cancellable=False, check=None):
        from ..common.cancellation import register_cancellation_callback
        from ..concurrency.interrupt import register_interrupt_wakeup

        if thread_holds_sqlite_transaction():
            # S3-4 断言：事务内不进入容量等待；普通路径已在入队前拒绝，计数只应来自尚未收口的路径。
            health_metrics.SQLITE_ADMISSION.add("wait_in_transaction")
        ready = threading.Event()
        entry = (ready, refusal.reason)
        fresh = deque()
        hash(database)
        waited_from = health_metrics.monotonic()
        with self.lock:
            queue = self.waiters.get(database)
            if queue is None:
                queue = self.waiters[database] = fresh
            head = not queue
            queue.append(entry)
            self.queued_total += 1
            self.queued_feed.set(database, len(queue))
        try:
            if head:
                ready.set()
            with ExitStack() as wakeups:
                if cancellable:
                    wakeups.enter_context(register_interrupt_wakeup(ready))
                    wakeups.enter_context(register_cancellation_callback(ready.set))
                self._wait_for_head(queue, ready, deadline, refusal, cancellable=cancellable, check=check)
            yield
        finally:
            health_metrics.SQLITE_WAIT.observe(health_metrics.monotonic() - waited_from, _wait_label(database))
            successor = None
            with self.lock:
                first = queue[0][0] is ready
                queue.remove(entry)
                self.queued_total -= 1
                self.queued_feed.set(database, len(queue) or None)
                if not queue:
                    del self.waiters[database]
                elif first:
                    successor = queue[0][0]
            if successor is not None:
                successor.set()

    # LLM: S3-11e：计数键与进展格号都取票据上现成的（锁内不拼元组、不算 Path 哈希）。锁内只记账、推进序号并取出要唤醒
    #   的等待格；notify 在放锁之后（见 _wake），所以墙钟窗口（ledger_hold，语义不变：取锁之后到放锁之前）不再含唤醒
    #   的系统调用。CPU 时长每 _LEDGER_CPU_SAMPLE_EVERY_COUNT 次归还在同一窗口内测一次（计数与预约分开）。
    # 函数用途: 归还一张票据的额度（待开或已开），推进进展序号并唤醒相关等待者；重复归还什么也不做。
    def release(self, ticket):
        with self.lock:
            if ticket.state not in {"pending", "open"}:
                return
            held = health_metrics.monotonic()
            self.release_cpu_countdown -= 1
            cpu = health_metrics.thread_time_ns() if self.release_cpu_countdown <= 0 else None
            if ticket.state == "pending":
                self.pending_fd -= ticket.fds
            else:
                self.live_fd -= ticket.fds
            ticket.state = "released"
            if ticket.cached:
                self._decrement(self.cached, ticket.database)
                self.cache_total -= 1
            self._decrement(self.by_type, ticket.type_key)
            self._decrement(self.by_db, ticket.db_key)
            if ticket.backend == "sqlite":
                self.reserved_feed.set(ticket.db_key, self.by_db.get(ticket.db_key))
            if ticket.source_key is not None:
                self._decrement(self.by_source, ticket.source_key)
            if ticket.fds:
                self._decrement(self.fd_by_lane, ticket.lane, ticket.fds)
            self.sequence += 1
            self.db_sequences[ticket.stripe] += 1
            waiting = any_waiting = None
            if self.wakeups:
                waiting = self.wakeups.get(ticket.database)
                any_waiting = self.wakeups.get(_ANY_DATABASE)
            if cpu is not None:
                self.release_cpu_countdown = _LEDGER_CPU_SAMPLE_EVERY_COUNT
                cpu = health_metrics.thread_time_ns() - cpu
            hold = health_metrics.monotonic() - held
        self._wake(waiting, any_waiting)
        health_metrics.SQLITE_LEDGER_HOLD.observe(hold, "release")
        if cpu is not None:
            health_metrics.SQLITE_LEDGER_HOLD_CPU.observe(cpu / 1e9, "release")

    @staticmethod
    def _decrement(counter, key, amount=1):
        counter[key] -= amount
        if not counter[key]:
            del counter[key]

    def snapshot(self, *, compact=False):
        with self.lock:
            return {"pending_open_fds": self.pending_fd, "tracked_fds": self.live_fd,
                    "sqlite_queued": self.queued_total if compact else sum(len(queue) for queue in self.waiters.values()),
                    "fds_by_lane": {lane: self.fd_by_lane[lane] for lane in sorted(_CAPACITY_CLASSES)},
                    "sqlite_by_lane": {lane: self.by_type["sqlite", lane] for lane in sorted(_CAPACITY_CLASSES)},
                    "sqlite_cached": self.cache_total,
                    **({} if compact else {"sqlite_cached_by_db": {str(path): count for path, count in self.cached.items()}})}


# LLM: S3-11e：backend / database / lane / source 构造后不再改；账本按这几个字段计数用的键与进展格号在构造时（账本锁外）
#   算好，锁内的判定、记账与归还只用这些现成的键。
@dataclass
class _ConnectionTicket:
    ledger: _CapacityLedger
    backend: str
    database: Hashable
    lane: str
    fds: int
    source: Hashable | None = None
    state: str = ""
    cached: bool = False
    type_key: tuple = field(init=False, repr=False, compare=False)
    db_key: tuple = field(init=False, repr=False, compare=False)
    source_key: tuple | None = field(init=False, repr=False, compare=False)
    stripe: int = field(init=False, repr=False, compare=False)

    # LLM: 先各哈希一次只为在锁外完成两件事：Path 的首次哈希（解析并格式化路径，会分配列表与字符串）；3.14 起元组缓存
    #   自己的哈希，锁内查表不再调用元素的 __hash__。哈希值本身不用；不可哈希的库或来源在这里就报错（旧实现在锁内报）。
    # 函数用途: 在账本锁外算好本票据的计数键 (backend, lane)、(backend, database, lane)、(source, lane) 与进展格号。
    def __post_init__(self):
        self.type_key = (self.backend, self.lane)
        self.db_key = (self.backend, self.database, self.lane)
        self.source_key = None if self.source is None else (self.source, self.lane)
        self.stripe = _progress_stripe(self.database)
        for key in (self.type_key, self.db_key, self.source_key):
            hash(key)

    def offer_cache(self, *, replace_idle=False):
        return self.ledger.offer_cache(self, replace_idle=replace_idle)

    def opened(self):
        self.ledger.opened(self)

    def release(self):
        self.ledger.release(self)


_CAPACITY = _CapacityLedger()


# LLM: T4-03：仍占着额度票据的连接进入可回收处（跨线程停放栈）时由停放方调用，与池把连接放回空闲栈同型（S3 复审
#   D-P1-2）：推进进展序号并唤醒等该库与等任意库的准入者，它们醒来先回收闲置连接再重试。只取账本锁，不做 IO。
# 函数用途: 通知容量账本有一条可回收的闲置连接。
def note_sqlite_capacity_progress(path) -> None:
    _CAPACITY.note_progress(path)


def reserve_connection(backend, database, *, db_limit, process_limit, fds, source=None, source_limit=None):
    """在真实打开前计入待开和保留责任；调用者必须在确认物理关闭后归还。"""
    drain_collected_releases()
    ticket = _ConnectionTicket(_CAPACITY, backend, database, capacity_class(), fds, source)
    refusal = _CAPACITY.reserve(ticket, db_limit, process_limit, source_limit)
    if refusal:
        # S3-4：按次计数（等待中的重试也各算一次）；一次准入最终的结局另见 waited_admitted / waited_refused。
        health_metrics.SQLITE_ADMISSION.add("attempt_refused:" + refusal)
        from ..runtime_db.recovery_guard import RuntimeDatabaseDeferred

        raise RuntimeDatabaseDeferred(refusal, effect_scope="database_connection_admission",
                                      effect_outcome="not_started")
    return ticket


SQLITE_CONNECTION_CAPACITY_REASONS = frozenset({
    "sqlite_connection_capacity_process", "sqlite_connection_capacity_database",
})
SQLITE_READ_CAPACITY_REASONS = SQLITE_CONNECTION_CAPACITY_REASONS | {
    "fd_reserve_exhausted", "control_fd_capacity", "renewal_fd_capacity",
}


def check_read_cancelled():
    from ..common.cancellation import raise_if_cancelled
    from ..concurrency.interrupt import is_interrupted

    raise_if_cancelled()
    if is_interrupted():
        raise InterruptedError("SQLite projection read interrupted")


def reserve_readonly_sqlite_connection(path, *, deadline, directory_fds=0):
    """沿原物理预算等真实归还；先试一次，零预算读保持非阻塞。"""
    path = _absolute(path)

    def reserve():
        check_read_cancelled()
        if directory_fds:
            return reserve_connection("projection_directory", path, fds=directory_fds,
                                      db_limit=float("inf"), process_limit=float("inf"))
        return reserve_sqlite_connection(path)

    lane = capacity_class()
    wait_key = (path, lane, "projection_directory") if directory_fds else (path, lane)
    return _reserve_waiting(path, reserve, deadline=deadline, wait_key=wait_key,
                            check=lambda refusal: check_read_cancelled())


# LLM: 先试一次；按容量原因被拒时先回收本线程一条闲置连接（作用域项优先，其次本车道池内闲置），有进展立刻重试；
#   仍不足且未到期则按 wait_key 排 FIFO，只有队头重试，每次归还/取消/中断都唤醒重查；到期以最近一次原因拒绝。
#   may_wait 返回假时不排队、直接拒绝；check 在每次醒来后调用，决定取消/中断时抛什么。
# 函数用途: 只读投影与普通连接共用的“回收 + 有界 FIFO 等待”容量预约。
def _reserve_waiting(path, reserve, *, deadline, wait_key, check, may_wait=None, database_deadline=None):
    from ..runtime_db.recovery_guard import RuntimeDatabaseDeferred

    sequence = _CAPACITY.progress(path)
    try:
        return reserve()
    except RuntimeDatabaseDeferred as initial:
        if initial.reason not in SQLITE_READ_CAPACITY_REASONS:
            raise
        _evict_for_refusal(path, initial.reason)
        if _CAPACITY.progress(path) != sequence:
            try:
                return reserve()
            except RuntimeDatabaseDeferred as refreshed:
                if refreshed.reason not in SQLITE_READ_CAPACITY_REASONS:
                    raise
                refusal = refreshed
        else:
            refusal = initial
        queue_deadline = deadline
        if database_deadline is not None and refusal.reason == "sqlite_connection_capacity_database":
            queue_deadline = database_deadline
            deadline = min(deadline, queue_deadline)
        # 回收闲置项本身可能已经用掉短预算。入队前看本次排队截止，进展由队头按最初的序号核对。
        if queue_deadline <= _now() or (may_wait is not None and not may_wait(refusal)):
            raise refusal from None
    admitted = False
    try:
        ticket = _reserve_in_fifo(path, reserve, deadline=deadline, wait_key=wait_key, check=check, refusal=refusal,
                                  queue_deadline=queue_deadline, initial_db_sequence=sequence[1])
        admitted = True
        return ticket
    finally:
        health_metrics.SQLITE_ADMISSION.add("waited_admitted" if admitted else "waited_refused")


# LLM: S3 复审 D-P1-2：排队期间别人归还的池连接留在共享空闲栈里，仍占着额度；所以 FIFO 里每次被拒都先回收一条
#   闲置连接，回收到了就立即重试，回收不到才睡。每库上限只回收该库的闲置项，进程级与 FD 原因回收任意库的。
# 函数用途: 按被拒原因回收一条闲置连接（本线程作用域项优先，其次本车道池内闲置）；返回是否回收了。
def _evict_for_refusal(path, reason) -> bool:
    from ..runtime_db.recovery_guard import evict_parked_runtime_connection
    from .sqlite_scope import evict_idle_scope_connection

    pressured = path if reason == "sqlite_connection_capacity_database" else None
    # S3-11a：跨线程停放的连接不属于任何线程，最先回收；它们只占 ordinary 车道额度，FD 原因则任何车道都受益。
    if (capacity_class() == "ordinary" or reason == "fd_reserve_exhausted") and evict_parked_runtime_connection(pressured):
        return True
    return evict_idle_scope_connection(pressured) or _REGISTRY.evict_idle(
        lane=capacity_class(), requester=path, path=pressured,
    )


# 函数用途: 被拒原因对应的等待范围（S3-5）：每库上限只等同库的归还，进程级与 FD 原因等任意归还。
def _progress_scope(path, reason):
    return path if reason == "sqlite_connection_capacity_database" else _ANY_DATABASE


def _reserve_in_fifo(path, reserve, *, deadline, wait_key, check, refusal, queue_deadline, initial_db_sequence):
    from ..common.cancellation import register_cancellation_callback
    from ..concurrency.interrupt import register_interrupt_callback
    from ..runtime_db.recovery_guard import RuntimeDatabaseDeferred

    ledger = _CAPACITY

    def wake():
        ledger.note_progress(path)

    with (ledger.fifo_turn(wait_key, queue_deadline, refusal, cancellable=True, check=lambda: check(refusal)),
          register_interrupt_callback(wake), register_cancellation_callback(wake)):
        while True:
            sequence = ledger.progress(path)
            try:
                return reserve()
            except RuntimeDatabaseDeferred as error:
                # 队尾可等前面的借用者依次通过。队头若从申请起一直没看到同库进展，或改为
                # 进程/FD 紧张，仍受原短截止约束。进展不重置开启方给的绝对截止。
                moving = error.reason == "sqlite_connection_capacity_database" and sequence[1] != initial_db_sequence
                remaining = (queue_deadline if moving else deadline) - _now()
                if error.reason not in SQLITE_READ_CAPACITY_REASONS or remaining <= 0:
                    raise
                if _evict_for_refusal(path, error.reason):
                    continue
                ready = ledger.wait_for_progress((_progress_scope(path, error.reason), sequence), remaining)
                check(error)
                if not ready:
                    raise


# LLM: S3-4：本线程借出着处在事务中的受管连接时不得进入容量等待：持锁等待可能与容量持有者互等。
#   受管连接 = 运行库/作用域连接、池的写借出，以及本线程经 open_budgeted_sqlite 打开的独立连接（S3-4b 直连普查已把
#   直连收进预算）。
# 函数用途: 判断当前线程是否持有未结束事务的受管 SQLite 连接。
def thread_holds_sqlite_transaction() -> bool:
    from ..runtime_db.recovery_guard import thread_holds_runtime_transaction

    return (getattr(_POOLED_WRITE_DEPTH, "depth", 0) > 0 or thread_holds_runtime_transaction()
            or _budgeted_transaction_open() or _pooled_lease_in_transaction())


# 函数用途: 本线程借出中的池连接里是否有未结束的事务（S3 复审 D-P1-4：读借出里显式 BEGIN 或延迟写入的也算）。
def _pooled_lease_in_transaction() -> bool:
    for connection in getattr(_POOLED_LEASED, "connections", ()):
        try:
            if sqlite3.Connection.in_transaction.__get__(connection):
                return True
        except sqlite3.ProgrammingError:
            continue
    return False


# 函数用途: 本线程打开的预算连接里是否有未结束的事务；顺手移除已关闭或已回收的。只在本线程调用。
def _budgeted_transaction_open() -> bool:
    opened = getattr(_BUDGETED_OPENED, "refs", None)
    if not opened:
        return False
    held, alive = False, []
    for entry in opened:
        connection = entry()
        if connection is None:
            continue
        try:
            held = sqlite3.Connection.in_transaction.__get__(connection) or held
        except sqlite3.ProgrammingError:
            continue
        alive.append(entry)
    opened[:] = alive
    return held


def _may_wait_outside_transaction(refusal) -> bool:
    if not thread_holds_sqlite_transaction():
        return True
    refusal.admission_wait = "skipped_in_transaction"
    health_metrics.SQLITE_ADMISSION.add("skipped_in_transaction")
    return False


def _refuse_if_stopped(refusal) -> None:
    from ..common.cancellation import cancellation_requested
    from ..concurrency.interrupt import is_interrupted

    if cancellation_requested() or is_interrupted():
        raise refusal


# LLM: S3-4：普通车道不再一碰上限就拒绝，与只读路径同一流程（先试 → 回收本线程闲置连接 → 按库有界 FIFO 等待）。
#   默认等待上限 = min(wait_seconds, SQLITE_POOLED_CAPACITY_WAIT_SECONDS)，单库可由开启方传入原操作的绝对截止
#   （busy_timeout=0 的非阻塞打开就不等）。到期、取消或中断都以最近一次原因拒绝（not_started），调用方看到的
#   仍只有 RuntimeDatabaseDeferred；本线程持有事务时不等待，拒绝上标 admission_wait=skipped_in_transaction。
#   续租/控制车道有自己的保留额度，保持立即判定。
# 函数用途: 预约一条普通 SQLite 连接，容量不足时有界等待。
def reserve_sqlite_connection_waiting(path, *, wait_seconds=None, database_deadline=None):
    path = _absolute(path)
    limit = SQLITE_POOLED_CAPACITY_WAIT_SECONDS
    wait = limit if wait_seconds is None else min(max(0.0, float(wait_seconds)), limit)
    if capacity_class() != "ordinary":
        return reserve_sqlite_connection(path)
    # S3 复审 D-P2-5：不等待（wait=0）的打开也先回收一条本线程/本车道的闲置连接再试一次，只是不排队。
    return _reserve_waiting(path, lambda: reserve_sqlite_connection(path), deadline=_now() + wait,
                            wait_key=(path, "ordinary"), check=_refuse_if_stopped,
                            may_wait=_may_wait_outside_transaction, database_deadline=database_deadline if wait else None)


def reserve_sqlite_connection(path, *, fds=None):
    ordinary = capacity_class() == "ordinary"
    limits = _APPLIED_LIMITS
    return reserve_connection(
        "sqlite", _absolute(path), fds=SQLITE_FDS_PER_CONNECTION_COUNT if fds is None else fds,
        db_limit=(max(SQLITE_CONNECTIONS_PER_DB_COUNT, limits.per_db) if ordinary
                  else SQLITE_RESERVED_CONNECTIONS_PER_DB_COUNT),
        process_limit=(max(SQLITE_CONNECTIONS_PER_PROCESS_COUNT, limits.per_process) if ordinary
                       else SQLITE_RESERVED_CONNECTIONS_PER_PROCESS_COUNT),
    )


def begin_queued_sqlite_write(path: Path, conn, *, deadline: float) -> None:
    """只排 BEGIN IMMEDIATE，取得 SQLite 写事务后马上移交队头。"""
    from ..runtime_db.recovery_guard import (
        SQLiteWriteAdmissionDeferred,
        sqlite_attempt_busy_timeout,
    )

    def _begin_with_remaining() -> None:
        remaining = deadline - _now()
        if remaining <= 0:
            raise SQLiteWriteAdmissionDeferred()
        with sqlite_attempt_busy_timeout(conn, int(remaining * 1000)):
            conn.execute("BEGIN IMMEDIATE")

    if capacity_class() != "ordinary" or not sqlite_checkout_may_wait() or thread_holds_sqlite_transaction():
        _begin_with_remaining()
        return
    # 写入方已经持有连接，不能排在等待连接归还的队头后面。
    with _CAPACITY.fifo_turn((_absolute(path), "ordinary", "write"), deadline, SQLiteWriteAdmissionDeferred):
        _begin_with_remaining()


def physical_sqlite_close_confirmed(connection) -> bool:
    try:
        sqlite3.Connection.in_transaction.__get__(connection)
    except sqlite3.ProgrammingError:
        return True
    return False


class _CapacityBoundSqlite:
    def close(self):
        try:
            super().close()
        finally:
            ticket = getattr(self, "_capacity_ticket", None)
            if ticket is not None and physical_sqlite_close_confirmed(self):
                ticket.release()
                self._capacity_ticket = None
                finalizer = getattr(self, "_capacity_finalizer", None)
                if finalizer is not None:
                    finalizer.detach()


class _BudgetedSQLiteConnection(_CapacityBoundSqlite, sqlite3.Connection):
    pass


class _BudgetedTrackedSQLiteConnection(_CapacityBoundSqlite, TrackedSQLiteConnection):
    pass


_BUDGETED_FACTORIES = {sqlite3.Connection: _BudgetedSQLiteConnection,
                       TrackedSQLiteConnection: _BudgetedTrackedSQLiteConnection}
_BUDGETED_FACTORIES_LOCK = threading.Lock()


# LLM: S3-4b：调用方自己的 sqlite3.Connection 子类（例如退出 with 即关闭的连接）按需派生一个关闭时归还额度的子类并缓存；
#   非 sqlite3.Connection 子类仍拒绝。
# 函数用途: 返回给定连接类的预算版本。
def _budgeted_factory(factory):
    concrete = _BUDGETED_FACTORIES.get(factory)
    if concrete is not None:
        return concrete
    if not (isinstance(factory, type) and issubclass(factory, sqlite3.Connection)):
        raise TypeError("unsupported SQLite factory for an independent capacity-managed connection")
    with _BUDGETED_FACTORIES_LOCK:
        concrete = _BUDGETED_FACTORIES.get(factory)
        if concrete is None:
            concrete = type(f"_Budgeted{factory.__name__}", (_CapacityBoundSqlite, factory), {"__module__": __name__})
            _BUDGETED_FACTORIES[factory] = concrete
    return concrete


# LLM: S3 复审 D-P1-1：回收兜底（weakref.finalize、weakref 回调）在释放最后一个引用的线程上、任意求值检查点同步运行
#   （循环 GC；3.14t 偏置引用计数在属主线程合并时也会就地析构），那一刻该线程可能正持有账本锁或指标登记锁，
#   两者都不可重入。所以回收现场只把归还动作放进 SimpleQueue（C 实现，可在析构与弱引用回调里重入），不取锁、
#   不记指标；下一次预约、闲置回收或预算快照在锁外执行。
_COLLECTED_RELEASES: queue.SimpleQueue = queue.SimpleQueue()


# 函数用途: 回收现场登记一个锁外执行的归还动作：只入队，不取锁、不记指标。
def defer_collected_release(release: Callable[[], object]) -> None:
    _COLLECTED_RELEASES.put(release)


# 函数用途: 执行回收兜底排队的归还动作。调用方不得持账本锁、登记锁或指标锁；单个动作失败只记日志。
def drain_collected_releases() -> None:
    while not _COLLECTED_RELEASES.empty():
        try:
            release = _COLLECTED_RELEASES.get_nowait()
        except queue.Empty:
            return
        _run_collected_release(release)


def _run_collected_release(release):
    try:
        release()
    except Exception:
        logging.getLogger(__name__).warning("SQLITE_COLLECTED_RELEASE_FAILED", exc_info=True)


def _collected_retirement_candidates(deadline):
    # 仅处理进入本片时已登记的工作，回调新增的义务留给后续片。
    for _ in range(_COLLECTED_RELEASES.qsize()):
        if _now() >= deadline:
            return
        try:
            release = _COLLECTED_RELEASES.get_nowait()
        except queue.Empty:
            return
        _run_collected_release(release)
        yield 0


# LLM: S3-4b：预算连接没有 close 就被回收时（调用方异常路径漏关），由回收兜底归还额度并计数，额度不会永久泄漏；
#   正常关闭已归还时什么也不做。回收现场只排队（见上），归还与计数在锁外进行。
# 函数用途: 回收时把仍未归还的预算连接额度交给锁外归还。
def _release_collected(ticket) -> None:
    _COLLECTED_RELEASES.put(partial(_release_collected_ticket, ticket))


# 函数用途: 锁外归还回收兜底交来的预算额度；仍未归还的才计数。
def _release_collected_ticket(ticket) -> None:
    if ticket.state in {"pending", "open"}:
        health_metrics.SQLITE_ADMISSION.add("budgeted_collected_unclosed")
    ticket.release()


_UNSET_SQLITE_OPTION = object()


@contextmanager
def close_sqlite_on_error(connection: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """初始化成功时把打开的连接交给调用方。失败时先关闭连接，再传播原异常。"""
    try:
        yield connection
    except BaseException:
        with suppress(BaseException):
            connection.close()
        raise


def open_budgeted_sqlite(
    path,
    target=None,
    *,
    factory=sqlite3.Connection,
    before_connect=None,
    timeout: float | object = _UNSET_SQLITE_OPTION,
    detect_types: int | object = _UNSET_SQLITE_OPTION,
    isolation_level: str | None | object = _UNSET_SQLITE_OPTION,
    check_same_thread: bool | object = _UNSET_SQLITE_OPTION,
    cached_statements: int | object = _UNSET_SQLITE_OPTION,
    uri: bool | object = _UNSET_SQLITE_OPTION,
):
    """打开独立短连接，延续原 URI/事务选项，关闭时凭原物理对象归还容量。

    before_connect（S3 复审 D-P2-1）在准入之后、真正打开之前调用：调用方在这里取"打开前"的快照（例如 FD 表），
    快照与打开之间不再夹着可能长达等待上限的准入等待。
    """
    options: dict[str, object] = {}
    if timeout is not _UNSET_SQLITE_OPTION:
        options["timeout"] = timeout
    if detect_types is not _UNSET_SQLITE_OPTION:
        options["detect_types"] = detect_types
    if isolation_level is not _UNSET_SQLITE_OPTION:
        options["isolation_level"] = isolation_level
    if check_same_thread is not _UNSET_SQLITE_OPTION:
        options["check_same_thread"] = check_same_thread
    if cached_statements is not _UNSET_SQLITE_OPTION:
        options["cached_statements"] = cached_statements
    if uri is not _UNSET_SQLITE_OPTION:
        options["uri"] = uri
    from ..runtime_db.recovery_guard import ungated_opening

    concrete_factory = _budgeted_factory(factory)
    # S3-4：准入等待不超过调用方给 SQLite 的忙等上限（sqlite3 默认 5 秒；timeout=0 的非阻塞打开不等）。
    wait_seconds = 5.0 if timeout is _UNSET_SQLITE_OPTION else float(timeout)
    capacity = reserve_sqlite_connection_waiting(path, wait_seconds=wait_seconds)
    try:
        with ungated_opening(path):
            if before_connect is not None:
                before_connect()
            connection = sqlite3.connect(path if target is None else target, factory=concrete_factory, **options)
    except BaseException:
        capacity.release()
        raise
    connection._capacity_ticket = capacity
    connection._capacity_finalizer = finalize(connection, _release_collected, capacity)
    connection._capacity_finalizer.atexit = False  # 退出时不碰账本锁：守护线程可能停在锁内
    capacity.opened()
    _remember_budgeted(connection)
    return connection


def discard_budgeted_writer(path: Path) -> None:
    """退休当前路径的投影写连接，已借出的物理连接留给借用者归还。"""
    from ..runtime_db.recovery_guard import retire_idle_runtime_connections

    # 同一投影还可能经代次门借出。清退时两处都要收回，防止旧页留在 SQLite 页缓存里。
    retire_idle_runtime_connections(path)
    registry = _REGISTRY
    with registry.lock:
        entries = tuple(registry.entries.get(_absolute(path), ()))
    for entry in entries:
        if entry.cache_kind is not checkout_budgeted_writer:
            continue
        with entry.lock:
            if entry.closed:
                continue
            if entry.leased:
                # 无须递增路径代次。未拿到文件锁的竞争者不取消另一个正在打开的连接。
                entry.generation = -1
                continue
            entry.closed = True
        registry.close(entry)


# 独立预算连接交由路径锁保护的写租期后，原打开线程不得再观察其他线程的事务。
@contextmanager
def checkout_budgeted_writer(path: Path, identity: tuple, *,
                             open_connection: Callable[[], sqlite3.Connection],
                             prepare_close: Callable[[sqlite3.Connection], None] | None = None,
                             retain_connection: Callable[[sqlite3.Connection], bool] | None = None,
                             ) -> Iterator[sqlite3.Connection]:
    """在调用方持有的同路径跨进程锁内，独占借用已验证的预算写连接。"""
    path = _absolute(path)
    registry = _REGISTRY
    state = registry.state(path)
    entry = registry.pop_idle((path, checkout_budgeted_writer))
    if entry is not None:
        with entry.lock:
            can_close = not entry.closed and not entry.leased
            reusable = can_close and entry.identity == identity and entry.generation == state.current_generation()
            if reusable:
                entry.leased = True
                entry.leased_since = health_metrics.monotonic()
                with registry.lock:
                    registry._note_locked(entry)
            elif can_close:
                entry.closed = True
        if not reusable:
            if can_close:
                registry.close(entry)
            entry = None

    if entry is None:
        # 空闲清扫可能已认领旧连接，但尚未核验代次或关闭。不能抢先打开新库。
        with registry.lock:
            remaining = tuple(item for item in registry.entries.get(path, ())
                              if item.cache_kind is checkout_budgeted_writer)
        if remaining:
            if all(item.identity == identity and item.generation >= 0 for item in remaining):
                raise BlockingIOError(errno.EAGAIN, "previous projection writer retirement is in progress", str(path))
            from ..runtime_db.recovery_guard import RuntimeDatabaseRecoveryRequired

            error = RuntimeDatabaseRecoveryRequired(
                "connection_generation_conflict", effect_scope="projection_write", effect_outcome="not_started",
            )
            error.next_action = "wait for previous writer retirement and verify the database generation before retrying"
            raise error
        generation = state.current_generation()
        db = open_connection()
        try:
            capacity = db._capacity_ticket
            # 托管租期由实际借用线程记账，此处移除初次打开线程的观察。
            refs = _BUDGETED_OPENED.refs
            if refs and refs[-1]() is db:
                refs.pop()
            else:
                refs[:] = [opened for opened in refs if opened() is not db]
            with state.lock:
                if generation != state.generation:
                    raise sqlite3.OperationalError("SQLite writer generation changed during open")
                entry = _Entry(state, db, identity, generation, capacity=capacity, cache_kind=checkout_budgeted_writer,
                               factories=(db.row_factory, db.text_factory), prepare_close=prepare_close)
                registry.add(entry)
        except BaseException:
            db.close()
            raise

    db = entry.conn
    leased = getattr(_POOLED_LEASED, "connections", None)
    if leased is None:
        leased = _POOLED_LEASED.connections = []
    leased.append(db)
    keep = False
    try:
        yield db
        if registry is _REGISTRY:
            if isinstance(db, TrackedSQLiteConnection):
                db.close_lease_cursors()
            keep = ((retain_connection is None or retain_connection(db))
                    and PooledSqlite._reset_for_reuse(entry) and entry.capacity.offer_cache())
    finally:
        leased.remove(db)
        # fork 子进程不接触父进程借出的 SQLite 连接、登记锁或容量账本。
        if registry is _REGISTRY:
            PooledSqlite._release(registry, entry, keep=keep)


# 函数用途: 记下本线程打开的预算连接；列表过长时先清掉已关闭或已回收的。
def _remember_budgeted(connection) -> None:
    opened = getattr(_BUDGETED_OPENED, "refs", None)
    if opened is None:
        opened = _BUDGETED_OPENED.refs = []
    if len(opened) >= _BUDGETED_PRUNE_AT_COUNT:
        _budgeted_transaction_open()
    opened.append(ref(connection))


# LLM: S3-11e：_absolute() 每次新建 Path，它的首次哈希要解析并格式化路径；两者都在取账本锁之前做完，两个上限也在锁外
#   算好，锁内只读两个计数。只读判断，不记账：真正记为已缓存的是 offer_cache。
# 函数用途: 判断普通车道还能否再缓存一条该库的连接（进程级与每库缓存额度都未满）。
def sqlite_cache_has_room(path):
    if capacity_class() != "ordinary":
        return False
    limits = _APPLIED_LIMITS
    database = _absolute(path)
    hash(database)
    process_room = max(SQLITE_CACHE_PER_PROCESS_COUNT, limits.cache_per_process)
    database_room = max(SQLITE_CACHE_PER_DB_COUNT, limits.cache_per_db)
    ledger = _CAPACITY
    with ledger.lock:
        return ledger.cache_total < process_room and ledger.cached[database] < database_room


def reclaim_scope_cache_slot(path, *, by_owner=False):
    """进程缓存被空闲池占满时让出一个位置，实际归属仍由原票据竞争。"""
    if (capacity_class() != "ordinary" or not sqlite_checkout_may_wait() or held_locks()
            or thread_holds_sqlite_transaction()):
        return False
    database = _absolute(path)
    hash(database)
    limits = _APPLIED_LIMITS
    process_room = max(SQLITE_CACHE_PER_PROCESS_COUNT, limits.cache_per_process)
    database_room = max(SQLITE_CACHE_PER_DB_COUNT, limits.cache_per_db)
    ledger = _CAPACITY
    with ledger.lock:
        if ledger.cached[database] >= database_room or ledger.cache_total < process_room:
            return False
    from .sqlite_scope import evict_idle_scope_connection

    if by_owner:
        return _REGISTRY.reclaim_oldest_idle(by_owner=True)
    return evict_idle_scope_connection(None) or _REGISTRY.reclaim_oldest_idle()


def note_engine_budget(pool, row):
    # The engine's own lock serializes its changes. Never enter it from a reader.
    with _EXTERNAL_POOL_LOCK:
        _REGISTRY.engine_feed.set(id(pool), (pool.database, row) if row else None)


def register_connection_pool(pool) -> None:
    with _EXTERNAL_POOL_LOCK:
        _EXTERNAL_POOLS.add(pool)


def retain_connection_pool(pool, *, active: bool) -> None:
    global _EXTERNAL_IDLE_TICKET
    canceled = None
    with _EXTERNAL_POOL_LOCK:
        if active:
            _ACTIVE_EXTERNAL_POOLS.setdefault(pool, None)
        else:
            _ACTIVE_EXTERNAL_POOLS.pop(pool, None)
            if not _ACTIVE_EXTERNAL_POOLS and _EXTERNAL_IDLE_TICKET is not None:
                canceled, _EXTERNAL_IDLE_TICKET = _EXTERNAL_IDLE_TICKET[2], None
    if canceled is not None:
        canceled.cancel()


def _external_pools():
    with _EXTERNAL_POOL_LOCK:
        return tuple(_EXTERNAL_POOLS)


def _external_retirement_candidates(now, deadline):
    if not _EXTERNAL_POOL_LOCK.acquire(blocking=False):
        return
    try:
        remaining = len(_ACTIVE_EXTERNAL_POOLS)
    finally:
        _EXTERNAL_POOL_LOCK.release()
    for _ in range(remaining):
        if _now() >= deadline or not _EXTERNAL_POOL_LOCK.acquire(blocking=False):
            return
        try:
            if not _ACTIVE_EXTERNAL_POOLS:
                return
            pool = next(iter(_ACTIVE_EXTERNAL_POOLS))
            _ACTIVE_EXTERNAL_POOLS.move_to_end(pool)
        finally:
            _EXTERNAL_POOL_LOCK.release()
        yield pool.retire_idle_candidate(now, deadline)


def _storage_retirement_clock_locked():
    from ..concurrency.daemon_executor import SharedDeferredCalls

    global _EXTERNAL_IDLE_CLOCK
    if _EXTERNAL_IDLE_CLOCK is None:
        _EXTERNAL_IDLE_CLOCK = SharedDeferredCalls("storage-idle-retirement", resident=True)
    return _EXTERNAL_IDLE_CLOCK


@dataclass(frozen=True)
class WalCheckpoint:
    busy: int
    frames: int
    copied: int
    truncated: bool


def checkpoint_wal(conn: sqlite3.Connection) -> WalCheckpoint:
    """保留 PASSIVE 的帧数。成功截短时 SQLite 返回的两个零不能代替实际工作量。"""
    busy, frames, copied = conn.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
    if busy or frames != copied or frames < 0:
        return WalCheckpoint(busy, frames, copied, False)
    busy, remaining, written = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    if busy:
        return WalCheckpoint(busy, remaining, written, False)
    return WalCheckpoint(busy, frames, copied, remaining == written == 0)


def _wal_bytes(path: Path) -> int:
    try:
        return os.stat(f"{path}-wal").st_size
    except FileNotFoundError:  # absent: 尚未切换到 WAL 或最后一个连接已经收完日志。
        return 0


def wal_checkpoint_due(path: Path) -> bool:
    return _wal_bytes(path) >= SQLITE_JOURNAL_SIZE_LIMIT_BYTES


def committed_wal_frames(conn) -> int | None:
    # 本机 3.51.0 会把 NOOP 当成 PASSIVE 并回填全部页。只对验证过的 3.53.1 及以上走只查帧数的入口。
    if sqlite3.sqlite_version_info < (3, 53, 1) or conn.in_transaction:
        return None
    with closing(conn.execute("PRAGMA main.wal_checkpoint(NOOP)")) as cursor:
        cursor.row_factory = None
        busy, frames, _ = cursor.fetchone()
    return frames if not busy and frames >= 0 else None


def _committed_wal_due(path: Path, conn) -> bool:
    frames = committed_wal_frames(conn) if conn is not None else None
    if frames is None:
        return wal_checkpoint_due(path)
    # 回绕后上代留下的空位不用再次回填。按 SQLite 最大页长仍不到线时，连页长也不必查。
    if 32 + frames * (65536 + 24) < SQLITE_JOURNAL_SIZE_LIMIT_BYTES:
        return False
    with closing(conn.execute("PRAGMA main.page_size")) as cursor:
        cursor.row_factory = None
        return 32 + frames * (cursor.fetchone()[0] + 24) >= SQLITE_JOURNAL_SIZE_LIMIT_BYTES


def _run_checkpoint(registry: _Registry, maintain: Callable[[Path], bool | None], path: Path) -> None:
    complete = False
    try:
        # 排队期间另一连接可能已经回填、关库或退役。
        complete = not _wal_bytes(path) or maintain(path)
    except (sqlite3.Error, OSError, RuntimeError, ValueError) as exc:  # keep: 本库留在队尾，等待后续写入或维护。
        logging.getLogger(__name__).warning("SQLITE_WAL_CHECKPOINT_DEFERRED path=%s 已提交，保留日志待下次维护：%s", path, exc)
    finally:
        with HISTORY_REPAIR_LOCK:
            registry.checkpoint_active = None
            if not complete:
                # 受阻的库放回队尾，不增加本轮次数，也不覆盖复制期间新来的提交。
                registry.checkpoints.setdefault(path, maintain)
        _dispatch_checkpoint(registry)


def wal_checkpoint_active() -> bool:
    return _REGISTRY.checkpoint_active is not None


def dispatch_waiting_checkpoint() -> None:
    _dispatch_checkpoint(_REGISTRY)


@contextmanager
def defer_wal_checkpoints():
    """启动期间后台维护也会唤醒队列，监听之前只登记已提交的库。"""
    registry = _REGISTRY
    registry.checkpoints_deferred = True
    try:
        yield
    finally:
        registry.checkpoints_deferred = False


def _dispatch_checkpoint(registry: _Registry, *, maintenance: bool = False) -> None:
    if not registry.checkpoints or registry.checkpoints_deferred:
        return
    with HISTORY_REPAIR_LOCK:
        if registry.checkpoint_active is not None or not registry.checkpoints:
            return
        if maintenance and not registry.checkpoint_turns:
            registry.checkpoint_turns = 1
        if not registry.checkpoint_turns or len(HISTORY_REPAIR_RUNNING) >= HISTORY_REPAIR_PARALLELISM:
            return
        registry.checkpoint_turns -= 1
        path, maintain = registry.checkpoints.popitem(last=False)
        registry.checkpoint_active = path
    try:
        # 不把本次问答的连接租约、身份或权限带给维护工位。
        HISTORY_REPAIR_WORKERS.submit(Context().run, _run_checkpoint, registry, maintain, path)
    except (OSError, RuntimeError) as exc:  # keep: 调度失败保留待办，不能让调用方重做已提交的业务。
        with HISTORY_REPAIR_LOCK:
            registry.checkpoint_active = None
            registry.checkpoints.setdefault(path, maintain)
        logging.getLogger(__name__).warning("SQLITE_WAL_SUBMIT_DEFERRED path=%s 已提交，保留日志待下次维护：%s", path, exc)


def request_wal_checkpoint(path: Path, maintain: Callable[[Path], bool | None], *, conn=None) -> None:
    """只登记库路径和入口。工位满时保留先后次序，不占连接名额。"""
    try:
        if not _committed_wal_due(path, conn):
            return
    except (OSError, sqlite3.Error) as exc:  # keep: 本次提交已成功，大小不明也必须交给后台核对。
        logging.getLogger(__name__).warning("SQLITE_WAL_STAT_FAILED path=%s 已提交，交后台核对日志：%s", path, exc)
    schedule_wal_checkpoint(path, maintain)


def schedule_wal_checkpoint(path: Path, maintain: Callable[[Path], bool | None]) -> None:
    """调用方已核对本库的回填条件。"""
    registry = _REGISTRY
    with HISTORY_REPAIR_LOCK:
        registry.checkpoints[path] = maintain
        # 空闲时直接接手提交的库。工位忙时按队列现有长度接续，受阻归队的库不能自行触发下一轮。
        if registry.checkpoint_active is None and not registry.checkpoint_turns:
            registry.checkpoints.move_to_end(path, last=False)
            registry.checkpoint_turns = 1
        else:
            registry.checkpoint_turns = len(registry.checkpoints)
    _dispatch_checkpoint(registry)


def schedule_external_pool_retirement(deadline: float) -> None:
    """所有规模池共用一个到期任务，独立 worker 没有 Gateway 时也能回收。"""
    from ..concurrency.daemon_executor import DeferredCall

    global _EXTERNAL_IDLE_TICKET
    with _EXTERNAL_POOL_LOCK:
        pending = _EXTERNAL_IDLE_TICKET
        if pending is not None and pending[0] <= deadline:
            return
        clock = _storage_retirement_clock_locked()
        marker = object()
        call = Context().run(DeferredCall, lambda: _retire_external_pools_due(marker))
        _EXTERNAL_IDLE_TICKET = deadline, marker, call
    if pending is not None:
        pending[2].cancel()
    clock.start(call, max(0.0, deadline - _now()))


def _retire_external_pools_due(marker) -> None:
    global _EXTERNAL_IDLE_TICKET
    with _EXTERNAL_POOL_LOCK:
        if _EXTERNAL_IDLE_TICKET is None or _EXTERNAL_IDLE_TICKET[1] is not marker:
            return
        _EXTERNAL_IDLE_TICKET = None
    now = _now()
    for pool in _external_pools():
        pool.retire_idle(now)
        deadline = pool.next_idle_deadline()
        if deadline is not None:
            # checkin 通知可能早于 SQLAlchemy 把连接放回空闲队列。
            schedule_external_pool_retirement(max(deadline, now + FD_SAMPLE_INTERVAL_SECONDS))


# 函数用途: 返回进程 FD 软上限；无上限或平台不支持时返回 None。
def _fd_soft_limit() -> int | None:
    try:
        import resource
    except ImportError:
        return None
    soft = resource.getrlimit(resource.RLIMIT_NOFILE)[0]
    return None if soft == resource.RLIM_INFINITY or soft <= 0 else int(soft)


# Darwin 的 proc_pidinfo 枚举本进程文件描述符时使用的查询操作编号。
_PROC_PIDLISTFDS = 1
# Darwin 返回的每条 proc_fdinfo 记录占用的字节数，用于分配缓冲区和校验结果。
_PROC_FDINFO_BYTES = 8


def _load_darwin_proc_pidinfo():
    if sys.platform != "darwin":
        return None
    try:
        lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
        fn = lib.proc_pidinfo
        fn.argtypes = [
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_uint64,
            ctypes.c_void_p,
            ctypes.c_int,
        ]
        fn.restype = ctypes.c_int
        return fn
    except (AttributeError, OSError):
        return None


_DARWIN_PROC_PIDINFO = _load_darwin_proc_pidinfo()


def _darwin_proc_fd_buffer():
    if _DARWIN_PROC_PIDINFO is None:
        return None
    pid = os.getpid()
    needed = _DARWIN_PROC_PIDINFO(pid, _PROC_PIDLISTFDS, 0, None, 0)
    if needed <= 0:
        return None
    capacity = max(needed, 64 * _PROC_FDINFO_BYTES)
    for _ in range(4):
        buf = ctypes.create_string_buffer(capacity)
        used = _DARWIN_PROC_PIDINFO(pid, _PROC_PIDLISTFDS, 0, buf, capacity)
        if used <= 0 or used % _PROC_FDINFO_BYTES:
            return None
        if used < capacity:
            return buf, used
        capacity *= 2
    return None


# 函数用途: 返回本进程打开的 FD 编号；Darwin 优先经 proc_pidinfo(PROC_PIDLISTFDS) 无目录扫描读取，其它平台回退 /dev/fd。
def _open_fds() -> list[int] | None:
    darwin_fds = _darwin_proc_fd_buffer()
    if darwin_fds is not None:
        buf, used = darwin_fds
        words = (ctypes.c_int32 * (used // 4)).from_buffer(buf)
        return words[::2]  # 每条记录由 32 位的 fd 和 fdtype 组成。
    try:
        return [int(name) for name in os.listdir("/dev/fd") if name.isdigit()]
    except OSError:
        return None


# LLM: 受管连接 = 代次门登记的运行库连接（只算本 PID；fork 继承的父进程记录不算）加本池登记的连接，按连接对象去重。
# 函数用途: 返回本进程按库分组的受管 SQLite 连接计数 {路径: {"in_use": n, "idle": n}}。
def held_connections_by_db() -> dict[str, dict[str, int]]:
    from ..runtime_db import recovery_guard

    pid = os.getpid()
    with recovery_guard._HELD_LOCK:
        guarded = [(record["conn"], str(record["path"]), bool(record["idle"]))
                   for (owner, _), record in recovery_guard._HELD_CONNECTIONS.items() if owner == pid]
    registry = _REGISTRY
    with registry.lock:
        pooled = [(entry.conn, str(path), not entry.leased) for path, group in registry.entries.items() for entry in group]
    seen: set[int] = set()
    groups: dict[str, dict[str, int]] = {}
    for conn, path, idle in (*guarded, *pooled):
        if id(conn) in seen:
            continue
        seen.add(id(conn))
        group = groups.setdefault(path, {"in_use": 0, "idle": 0})
        group["idle" if idle else "in_use"] += 1
    return groups


# 函数用途: 读出 FD 指向的文件路径（macOS F_GETPATH、Linux /proc）；拿不到时返回空串。
def _fd_path(fd: int) -> str:
    try:
        import fcntl

        if hasattr(fcntl, "F_GETPATH"):
            return fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024)).split(b"\0", 1)[0].decode("utf-8", "replace")
        return os.readlink(f"/proc/self/fd/{fd}")
    except (ImportError, OSError):
        return ""


# 函数用途: 只凭路径认出数据库的句柄：日志、共享内存、代次锁，或登记在册的库本身；别的返回 None。
def _database_handle_kind(path: str, db_paths) -> str | None:
    if not path.startswith("/"):
        return None
    if path.endswith("-wal"):
        return "sqlite_wal"
    if path.endswith("-shm"):
        return "sqlite_shm"
    if path.endswith(".generation.lock"):
        return "sqlite_guard"
    return "sqlite_db" if path in db_paths else None


# LLM: 诊断只读：逐个 fstat 本进程 FD 归类；常规文件按路径识别 SQLite 库/-wal/-shm/代次锁，管道与 socket 单列。
#   每 FD 约十余微秒，只供低频清点和探针，不进热路径。S3-9：socket 只按 fstat 归类、不 dup 裸 FD 读对端
#   （fstat 与 dup 之间 FD 可被关闭复用；对普通文件 dup 后 socket() 报 ENOTSOCK 会泄漏副本）；PG 连接数由
#   已登记的外部池回调报告（快照的 pools）。
# 函数用途: 返回本进程 FD 总数、软上限、余量、保留数与按类型计数。
def _fd_breakdown(db_paths: set[str] | dict) -> dict[str, object]:
    fds = _open_fds()
    if fds is None:
        return {"total": None}
    kinds: dict[str, int] = {}
    ordinary: Counter[str] = Counter()
    linux = sys.platform == "linux"
    for fd in fds:
        if linux and (kind := _database_handle_kind(name := _fd_path(fd), db_paths)):
            # 内核给的名字已经说明它是数据库的哪一种句柄，不用再问它是不是普通文件
            if kind == "sqlite_db":
                ordinary[name] += 1
            else:
                kinds[kind] = kinds.get(kind, 0) + 1
            continue
        try:
            mode = os.fstat(fd).st_mode
        except OSError:
            continue
        if stat.S_ISFIFO(mode):
            kind = "pipe"
        elif stat.S_ISSOCK(mode):
            kind = "socket"
        elif stat.S_ISREG(mode):
            path = _fd_path(fd)
            if (known := _database_handle_kind(path, ())) is not None:
                kind = known
            elif path and db_paths:
                ordinary[path] += 1
                continue
            else:
                kind = "file"
        else:
            kind = "other"
        kinds[kind] = kinds.get(kind, 0) + 1
    # 只用于本次诊断归类：内核给出的路径已精确命中时，不再逐层解析库名。
    # 还剩未归类的 FD 时，才对未匹配的登记路径（如相对路径）沿用 realpath。
    matched = {path for path in ordinary if path in db_paths}
    if isinstance(db_paths, set) and len(matched) < len(ordinary):
        matched.update(os.path.realpath(path) for path in db_paths - matched)
    for path, count in ordinary.items():
        kind = "sqlite_db" if path in matched else "file"
        kinds[kind] = kinds.get(kind, 0) + count
    total = sum(kinds.values())
    soft = _fd_soft_limit()
    return {"total": total, "soft_limit": soft, "headroom": None if soft is None else soft - total,
            "reserve": max(SQLITE_FD_RESERVE_COUNT, _APPLIED_LIMITS.fd_reserve),
            "by_kind": dict(sorted(kinds.items()))}


def _refresh_gauges():
    """Called under the gateway health projection lock; writer locks never nest."""
    from ..runtime_db import recovery_guard

    registry = _REGISTRY
    with registry.lock:
        pooled = registry.pool_feed.take()
    with recovery_guard._HELD_LOCK:
        guarded = recovery_guard._HELD_FEED.take()
    with _CAPACITY.lock:
        reserved = _CAPACITY.reserved_feed.take()
        queued = _CAPACITY.queued_feed.take()
    with _EXTERNAL_POOL_LOCK:
        external = registry.engine_feed.take()
    registry.gauges.update(pooled, guarded, reserved, queued, external)
    return registry.gauges


def periodic_health_snapshot(limit):
    rows, totals, oldest = _refresh_gauges().health(health_metrics.monotonic(), limit)
    return dict(by_db=rows, totals=totals, oldest=oldest, ledger=_CAPACITY.snapshot(compact=True),
                limits=sqlite_capacity_limits())


# Periodic publishers need only the leaders; explicit diagnostic calls retain the full contract.
_PERIODIC_BUDGET = ContextVar("periodic_connection_budget", default=None)


def periodic_budget_snapshot(view_lock, *, limit, wal_limit=0):
    token = _PERIODIC_BUDGET.set((view_lock, limit, wal_limit))
    try:
        return connection_budget_snapshot()
    finally:
        _PERIODIC_BUDGET.reset(token)


def _periodic_budget(view_lock, limit, wal_limit):
    with view_lock:
        gauges = _refresh_gauges()
        sqlite, engines = gauges.budget_top(limit)
        batch = gauges.wal_batch(limit) if wal_limit else {}
    # FD and WAL inspection stay off the publication lock and off the request thread.
    if wal_limit:
        for path in batch:
            try:
                batch[path] = os.stat(path + "-wal").st_size
            except OSError:
                pass
        with view_lock:
            sqlite["wal"] = gauges.wal_result(batch, wal_limit)
    return {"pid": os.getpid(), "sqlite": sqlite, "pools": engines,
            "fds": {**_fd_breakdown(gauges.budget), **_CAPACITY.snapshot(compact=True)}}


# LLM: 进程级清点：受管 SQLite 连接按库分在用/闲置，外部池（PG）按登记回调汇报，FD 按类型（含管道、socket、PG socket）计数。
#   只读，不回收也不新开连接；成本与 FD 数成正比，调用方须限频。
# 函数用途: 返回本进程 SQLite/PG 连接、FD 与管道的预算快照，供 Gateway 定期日志与排空探针使用。
def connection_budget_snapshot() -> dict[str, object]:
    drain_collected_releases()
    if (periodic := _PERIODIC_BUDGET.get()) is not None:
        return _periodic_budget(*periodic)
    by_db = held_connections_by_db()
    pools: dict[str, dict] = {}
    for pool in _external_pools():
        row = pool.budget_snapshot()
        group = pools.setdefault(row["database"], {"backend": row["backend"], "in_use": 0, "idle": 0, "engines": []})
        group["in_use"] += row["in_use"]
        group["idle"] += row["idle"]
        group["engines"].append(row)
        if row["backend"] == "sqlite" and row["in_use"] + row["idle"]:
            sqlite_group = by_db.setdefault(str(pool.database), {"in_use": 0, "idle": 0})
            sqlite_group["in_use"] += row["in_use"]
            sqlite_group["idle"] += row["idle"]
    totals = {"in_use": sum(group["in_use"] for group in by_db.values()),
              "idle": sum(group["idle"] for group in by_db.values()), "databases": len(by_db)}
    return {"pid": os.getpid(), "sqlite": {"total": totals, "by_db": by_db}, "pools": pools,
            "fds": {**_fd_breakdown(set(by_db)), **_CAPACITY.snapshot()}}


# 函数用途: 由准入等待键（库路径, 车道[, 目录投影]）生成直方图标签“车道:库文件名”。
def _wait_label(wait_key) -> str:
    if isinstance(wait_key, tuple) and len(wait_key) >= 2:
        return f"{wait_key[1]}:{health_metrics.db_kind(wait_key[0])}"
    return health_metrics.db_kind(wait_key)


# LLM: 只读登记表与容量账本，不扫 FD、不开连接；各锁内只复制最小元组，成本与连接数成正比。
#   reserved 取容量账本（准入实际看到的占用，含池外受管连接与尚未打开的预约），按车道细分；
#   in_use / idle 合并池内条目与 runtime 受管连接（同一连接只计一次），idle 只算“已缓存且未借出”；
#   池内已标记关闭、物理关闭尚未完成的单列为 closing，不冒充空闲；queued 按准入等待键（库路径, 车道）汇总。
#   最久借出时长是读事务年龄的上界（借出期间可能持有读快照）：池内按条目借出起点，池外受管连接按登记的借出起点（S2-8）。
# 函数用途: 返回 /status 每次可读的 SQLite 轻快照：账本计数与每库预约、在用、空闲、关闭中、排队和最久借出秒数。
def sqlite_health_snapshot() -> dict[str, object]:
    from ..runtime_db import recovery_guard

    now = health_metrics.monotonic()
    pid = os.getpid()
    with recovery_guard._HELD_LOCK:
        guarded = [(id(record["conn"]), str(record["path"]), bool(record["idle"]), record.get("leased_since"))
                   for (owner, _), record in recovery_guard._HELD_CONNECTIONS.items() if owner == pid]
    registry = _REGISTRY
    with registry.lock:
        pooled = [(id(entry.conn), str(path), entry.leased, entry.closed, entry.leased_since)
                  for path, group in registry.entries.items() for entry in group]
    with _CAPACITY.lock:
        reserved = [(str(database), lane, count) for (backend, database, lane), count in _CAPACITY.by_db.items()
                    if backend == "sqlite" and count]
        queued = [(str(key[0] if isinstance(key, tuple) else key), len(queue))
                  for key, queue in _CAPACITY.waiters.items()]
    by_db: dict[str, dict] = {}

    def row_for(path):
        return by_db.setdefault(path, {"reserved": 0, "reserved_by_lane": {}, "in_use": 0, "idle": 0, "closing": 0,
                                       "queued": 0, "oldest_lease_seconds": 0.0})

    seen = set()
    for conn_id, path, leased, closed, since in pooled:
        seen.add(conn_id)
        row = row_for(path)
        if closed:
            row["closing"] += 1
        elif leased:
            row["in_use"] += 1
            row["oldest_lease_seconds"] = max(row["oldest_lease_seconds"], round(max(0.0, now - since), 3))
        else:
            row["idle"] += 1
    for conn_id, path, idle, since in guarded:
        if conn_id not in seen:
            seen.add(conn_id)
            row = row_for(path)
            row["idle" if idle else "in_use"] += 1
            if not idle and since is not None:
                row["oldest_lease_seconds"] = max(row["oldest_lease_seconds"], round(max(0.0, now - since), 3))
    for path, lane, count in reserved:
        row = row_for(path)
        row["reserved"] += count
        row["reserved_by_lane"][lane] = count
    for path, count in queued:
        row_for(path)["queued"] += count
    return {"ledger": _CAPACITY.snapshot(), "by_db": by_db, "limits": sqlite_capacity_limits()}


def sqlite_checkout_may_wait() -> bool:
    return getattr(_CHECKOUT_POLICY, "may_wait", True)


@contextmanager
def nonblocking_sqlite_checkout():
    """同步短提交不排容量或写锁队，不继承到另一线程。"""
    previous = sqlite_checkout_may_wait()
    _CHECKOUT_POLICY.may_wait = False
    try:
        yield
    finally:
        _CHECKOUT_POLICY.may_wait = previous


@contextmanager
def _without_busy_wait(db):
    with closing(db.execute("PRAGMA busy_timeout")) as cursor:
        previous, = cursor.fetchone()
    db.execute("PRAGMA busy_timeout=0").close()
    try:
        yield
    finally:
        db.execute(f"PRAGMA busy_timeout={previous:d}").close()


# LLM: 一个库同一时刻只有一个写者，跨进程也是。SQLite 不排队：几十个线程都直接去抢它的锁时，刚写完的马上又抢到，老等的人总赶不上。
#   所以先用按库的这把写锁在进程里排好，每个进程只有排头的那一个去和别的进程抢。同一线程可以重入；没排到的由调用方决定怎么办。
# 函数用途: 排进一个库的写者队伍，最多等 patience 秒（None 为一直等）；给出有没有排到，离开时让下一位上。
@contextmanager
def _writer_turn(state: _PathState, patience: float | None) -> Iterator[bool]:
    label = str(state.path)
    asked = health_metrics.monotonic()
    token = mark_wait("sqlite.writer", "SQLITE", state.path, context_manager=True)
    try:
        acquired = state.writer.acquire(timeout=-1 if patience is None else patience)
    finally:
        restore_wait(token)
    granted = health_metrics.monotonic()
    if not acquired:
        health_metrics.SQLITE_WRITER_GUARD_REFUSED.observe(granted - asked, label)
        yield False
        return
    try:
        yield True
    finally:
        try:
            ended = health_metrics.monotonic()
        finally:
            state.writer.release()
        health_metrics.SQLITE_WRITER_GUARD_WAIT.observe(granted - asked, label)
        health_metrics.SQLITE_WRITER_GUARD_HOLD.observe(ended - granted, label)


# 函数用途: 不经这个池子写库的模块也排同一支队伍。
def sqlite_writer_turn(path: Path, patience: float) -> AbstractContextManager[bool]:
    return _writer_turn(_REGISTRY.state(_absolute(path)), patience)


class PooledSqlite:
    """工厂须使用 check_same_thread=False 和 cached_statements=0，允许异线程复用与及时回收。"""

    _replace_idle_cache: ClassVar[bool] = False

    def __init__(self, path: Path, *, verify_open: Callable[[], sqlite3.Connection],
                 ensure_schema: Callable[[sqlite3.Connection], None]) -> None:
        self.path = _absolute(path)
        self._verify_open = verify_open
        self._ensure_schema = ensure_schema
        self._cache_kind = object()
        self._binding = _REGISTRY, _REGISTRY.state(self.path)

    def _state(self) -> tuple[_Registry, _PathState]:
        registry, state = self._binding
        if registry is not _REGISTRY:
            registry = _REGISTRY
            state = registry.state(self.path)
            self._binding = registry, state
        return registry, state

    def bump_generation(self) -> int:
        registry, state = self._state()
        return registry.invalidate(state)

    def _identity(self) -> tuple | None:
        try:
            root, db = self.path.parent.lstat(), self.path.lstat()
            if stat.S_ISDIR(root.st_mode) and stat.S_ISREG(db.st_mode) and db.st_nlink == 1:
                return self._fingerprint(root, db)
        except OSError:
            # 轻量比较失败后，冷开负责复核并保留具体的文件错误。
            return None
        return None

    def _fingerprint(self, root: os.stat_result, db: os.stat_result) -> tuple | None:
        return (root.st_dev, root.st_ino), (db.st_dev, db.st_ino)

    # 函数用途: 借出、归还时核对的身份。开库前后那两眼一律现看，不走这里；子类可以让同一步里只看一次。
    def _known_identity(self) -> tuple | None:
        return self._identity()

    @contextmanager
    def _writer_guard(self, state: _PathState):
        with _writer_turn(state, None if sqlite_checkout_may_wait() else 0) as acquired:
            if not acquired:
                raise BlockingIOError(errno.EWOULDBLOCK, "SQLite pool writer is busy", str(self.path))
            yield

    def _open_guard(self, state: _PathState):
        return nullcontext()

    def _cached_schema_current(self, db: sqlite3.Connection) -> bool:
        return True

    def _initialize(self, db: sqlite3.Connection) -> bool:
        self._ensure_schema(db)
        return False

    def _validate_before_return(self, db: sqlite3.Connection, identity: tuple) -> None:
        pass

    def _open(self, registry: _Registry, state: _PathState) -> _Entry:
        with self._open_guard(state):
            generation = state.current_generation()
            before = self._identity()
            capacity = reserve_sqlite_connection(self.path)
            try:
                conn = self._verify_open()
            except BaseException:
                capacity.release()
                raise
            capacity.opened()
            try:
                identity = self._identity()
                if identity is None or (before is not None and before != identity):
                    raise OSError("SQLite file or directory identity changed during open")
                with (nullcontext() if sqlite_checkout_may_wait() else _without_busy_wait(conn)), conn:
                    migrated = self._initialize(conn)
                    self._validate_before_return(conn, identity)
                if migrated:
                    generation = registry.invalidate(state)
                with state.lock:
                    if generation != state.generation:
                        raise sqlite3.OperationalError("SQLite pool generation changed during open")
                    entry = _Entry(state, conn, identity, generation, capacity=capacity, cache_kind=self._cache_kind,
                                   factories=(conn.row_factory, conn.text_factory))
                    registry.add(entry)
                return entry
            except BaseException:
                conn.close()
                capacity.release()
                raise

    def _reuse(self, registry: _Registry, state: _PathState, entry: _Entry) -> bool:
        with entry.lock:
            if entry.leased or entry.closed:
                return False
            reusable = entry.identity == self._known_identity() and entry.generation == state.current_generation()
            entry.leased = reusable
            entry.closed = not reusable
            if reusable:
                entry.leased_since = health_metrics.monotonic()
                with registry.lock:
                    registry._note_locked(entry)
        if not reusable:
            registry.close(entry)
            return False
        try:
            with nullcontext() if sqlite_checkout_may_wait() else _without_busy_wait(entry.conn):
                if self._cached_schema_current(entry.conn):
                    return True
        except BaseException:
            self._release(registry, entry, keep=False)
            raise
        self._release(registry, entry, keep=False)
        return False

    # 函数用途: 从共享空闲栈取一条可借的条目（后进先出）；不可复用的由 _reuse 关闭，继续取下一条。
    def _take_idle(self, registry: _Registry, state: _PathState, key: tuple) -> _Entry | None:
        while (entry := registry.pop_idle(key)) is not None:
            if self._reuse(registry, state, entry):
                return entry
        return None

    # LLM: S3-7：先复用共享空闲栈里同种类的条目，栈空才新开；容量被拒时再看一次栈（打开尝试期间可能有人归还）。
    #   新开的连接拿到缓存额度才会在归还时放回栈中，否则归还即关闭。
    # 函数用途: 取得一条借出的条目，返回 (条目, 归还时是否放回空闲栈)。
    def _open_or_share(self, registry: _Registry, state: _PathState, key: tuple) -> tuple[_Entry, bool]:
        from ..runtime_db.recovery_guard import RuntimeDatabaseDeferred

        shared = self._take_idle(registry, state, key)
        if shared is not None:
            return shared, True
        try:
            fresh = self._open(registry, state)
        except RuntimeDatabaseDeferred as error:
            if error.reason in SQLITE_CONNECTION_CAPACITY_REASONS:
                shared = self._take_idle(registry, state, key)
                if shared is not None:
                    return shared, True
            raise
        try:
            return fresh, fresh.capacity.offer_cache(replace_idle=self._replace_idle_cache)
        except BaseException:
            self._release(registry, fresh, keep=False)
            raise

    def _acquire(self, registry: _Registry, state: _PathState) -> tuple[_Entry, bool]:
        from ..runtime_db.recovery_guard import RuntimeDatabaseDeferred

        key = self.path, self._cache_kind
        wait_key = self.path, capacity_class()
        queued_reason = _CAPACITY.waiter_refusal(wait_key)
        if queued_reason is None:
            try:
                return self._open_or_share(registry, state, key)
            except RuntimeDatabaseDeferred as error:
                if error.reason not in SQLITE_CONNECTION_CAPACITY_REASONS:
                    raise
                refusal = error
        else:
            refusal = RuntimeDatabaseDeferred(queued_reason, effect_scope="database_connection_admission",
                                              effect_outcome="not_started")
        # S3 复审 D-P1-4：本线程借出着处在事务中的受管连接时（例如运行索引的写事务里再借投影库的池连接）不进入
        #   容量等待，直接拒绝，拒绝上标 skipped_in_transaction；与 open_budgeted_sqlite 等普通路径一致。
        if not sqlite_checkout_may_wait() or not _may_wait_outside_transaction(refusal):
            raise refusal
        deadline = _now() + SQLITE_POOLED_CAPACITY_WAIT_SECONDS
        with _CAPACITY.fifo_turn(wait_key, deadline, refusal):
            while True:
                sequence = _CAPACITY.progress(self.path)
                try:
                    return self._open_or_share(registry, state, key)
                except RuntimeDatabaseDeferred as error:
                    remaining = deadline - _now()
                    if error.reason not in SQLITE_CONNECTION_CAPACITY_REASONS or remaining <= 0:
                        raise
                    if _evict_for_refusal(self.path, error.reason):
                        continue
                    if not _CAPACITY.wait_for_progress((_progress_scope(self.path, error.reason), sequence), remaining):
                        raise

    # LLM: 放回空闲栈与置“未借出”在同一把条目锁下完成：并发的代次失效要么先关掉它（这里看到代次变化就不放回），
    #   要么在放回之后关掉它（关闭时从栈中摘除），栈里不会留下已关闭的条目。
    @staticmethod
    def _release(registry: _Registry, entry: _Entry, *, keep: bool) -> None:
        with entry.lock:
            entry.leased = False
            entry.closed = not keep or entry.generation != entry.state.current_generation()
            closed = entry.closed
            if not closed:
                registry.push_idle(entry)
        if closed:
            registry.close(entry)
        else:
            _CAPACITY.note_progress(entry.state.path)

    # LLM: S3-7：放回跨线程共享的空闲栈之前，清掉上一个借用者可能留下的连接状态：
    #   - 未结束的事务回滚；
    #   - 行工厂与文本工厂恢复为打开时的值；
    #   - 授权、进度与跟踪回调清空（池连接不得依赖打开时安装的回调）。
    #   借用期间的游标已由 checkout 关闭。任何一步失败都不放回：调用方按 keep=False 物理关闭，关闭之后才归还额度。
    # 函数用途: 把借出的连接复位成可以交给任意线程的状态；成功返回真。
    @staticmethod
    def _reset_for_reuse(entry: _Entry) -> bool:
        db = entry.conn
        # S3 复审 D-P2-6：借用期间记过语句错误的连接不放回共享栈（与作用域连接一致），也不让错误的回溯随连接留存。
        if getattr(db, "_lease_error", None) is not None:
            return False
        try:
            if db.in_transaction:
                db.rollback()
            db.row_factory, db.text_factory = entry.factories
            db.set_authorizer(None)
            db.set_progress_handler(None, 0)
            db.set_trace_callback(None)
            return not db.in_transaction
        except sqlite3.Error:
            return False

    # LLM: 写借用的等待（进程内写锁 + 借连接 + BEGIN IMMEDIATE，含失败）按库种类累计，S5-10 起再按物理库记最近窗口。
    # 函数用途: 借出一条池化连接；write=True 时在进程内写锁下开启 IMMEDIATE 写事务。
    @contextmanager
    def checkout(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        registry, state = self._state()
        now = _now()
        may_wait = sqlite_checkout_may_wait()
        if may_wait and now >= registry.next_retirement:
            try:
                _schedule_idle_retirement(
                    registry, max_entries=max(SQLITE_CACHE_PER_PROCESS_COUNT, _APPLIED_LIMITS.cache_per_process),
                    max_ms=SQLITE_CHECKOUT_RETIREMENT_SLICE_MS, checkout_at=now,
                )
            except Exception:
                logging.getLogger(__name__).warning("SQLITE_IDLE_RETIREMENT_SUBMIT_FAILED 将在后续维护重试", exc_info=True)
        write_from = health_metrics.monotonic() if write else 0.0
        with self._writer_guard(state) if write else nullcontext():
            entry, cacheable = self._acquire(registry, state)
            db = entry.conn
            leased = getattr(_POOLED_LEASED, "connections", None)
            if leased is None:
                leased = _POOLED_LEASED.connections = []
            leased.append(db)
            keep = False
            try:
                with (nullcontext() if may_wait else _without_busy_wait(db)), db:
                    if write:
                        try:
                            self._validate_before_return(db, entry.identity)
                            if may_wait:
                                db.execute("PRAGMA busy_timeout=5000").close()
                            db.execute("BEGIN IMMEDIATE").close()
                        finally:
                            # S0-5：写事务开启等待（进程内写锁 + 借连接 + BEGIN IMMEDIATE，含失败），按库文件名分组。
                            waited = health_metrics.monotonic() - write_from
                            health_metrics.SQLITE_WRITE_WAIT.observe(waited, health_metrics.db_kind(self.path))
                            # S5-10：同一写等待再按物理库记入最近窗口。
                            health_metrics.SQLITE_DB_WRITE_WAIT.observe(waited, str(self.path))
                        _POOLED_WRITE_DEPTH.depth = getattr(_POOLED_WRITE_DEPTH, "depth", 0) + 1
                        try:
                            yield db
                        finally:
                            _POOLED_WRITE_DEPTH.depth -= 1
                    else:
                        yield db
                    self._validate_before_return(db, entry.identity)
                if isinstance(db, TrackedSQLiteConnection):
                    db.close_lease_cursors()
                keep = cacheable and self._reset_for_reuse(entry)
            finally:
                leased.remove(db)
                self._release(registry, entry, keep=keep)
