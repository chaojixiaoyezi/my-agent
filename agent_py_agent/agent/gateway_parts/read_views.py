"""有界的 Gateway 读视图。请求读取已发布数据，后台独立构建和原子导出。"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import threading
import time
from collections import OrderedDict, deque
from collections.abc import Callable, Sequence
from concurrent.futures import Future
from contextvars import Context
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from weakref import WeakValueDictionary

from ..common import json_io
from ..common.nofollow_fs import read_bytes_beneath
from .io import gateway_request_remaining_seconds

# 首次读取（无快照也无导出）时最多等待首个发布的秒数，超过即返回 initializing。
READ_VIEW_FIRST_WAIT_SECONDS = 0.05
# 写者自己随后的读最多等其写入被发布的秒数（读己之写）；超过仍返回旧快照。
READ_VIEW_WRITE_WAIT_SECONDS = 1.0
# 每个视图导出目录最多保留的 scope 文件数，超过按最旧修改时间删除。
READ_VIEW_EXPORT_MAX_FILES = 256
# 读取视图的持久导出目录可累计占用的总字节预算。
READ_VIEW_EXPORT_MAX_BYTES = 32 * 1024 * 1024
# 单个所有者的读取视图持久导出可占用的字节预算。
READ_VIEW_EXPORT_OWNER_MAX_BYTES = 4 * 1024 * 1024
# 每个视图最多记住的写者序号条数（读己之写），超过按最久未写淘汰。
READ_VIEW_WRITER_MAX_ENTRIES = 4096
# 刷新线程空闲时的唤醒周期秒数；只影响空转检查，不影响读取。
READ_VIEW_IDLE_WAKE_SECONDS = 30.0
# 每个视图最多保留的 scope 快照条数（按单条记录取值的读取每条一个 scope）；超过按最久未读淘汰，
#   构建中或排队中的不淘汰；被淘汰的 scope 下次读取按冷 scope 重新开始。
READ_VIEW_SCOPE_MAX_ENTRIES = 1024
# 仅保留每个 scope 最新一代；独立读者获取独立解码数据。
READ_VIEW_OWNER_MAX_BYTES = 4 * 1024 * 1024
# 单个读取视图可在进程内保留的快照字节预算。
READ_VIEW_MAX_BYTES = 32 * 1024 * 1024
_LOGGER = logging.getLogger(__name__)
_NEVER = float("-inf")


# 类用途: 一次发布的不可变快照；data 由构建函数产出，发布后不得再修改（调用方返回前自行复制）。
@dataclass(frozen=True)
class ViewSnapshot:
    encoded: bytes
    owner: str
    generation: int
    applied_seq: int
    published_at: float
    built_monotonic: float
    published_monotonic: float
    coverage: str = "complete"
    stamp: object = None

    @property
    def data(self) -> Any:
        return json.loads(self.encoded)

    # 函数用途: 生成视图元数据。
    def meta(self, state: str) -> dict[str, object]:
        return {"generation": self.generation, "applied_seq": self.applied_seq,
                "published_at": round(self.published_at, 3), "coverage": self.coverage, "state": state}


@dataclass(frozen=True)
class _RefreshFailure:
    code: str
    delay: float
    retry_at: float


@dataclass
class _Scope:
    key: str
    owner: str
    build: Callable[[], tuple[Any, str]]
    stamp: Callable[[], object] | None = None
    snapshot: ViewSnapshot | None = None
    write_seq: int = 0
    building: bool = False
    queued: bool = False
    failure: _RefreshFailure | None = None
    last_outcome: int = 0
    started_attempts: int = 0
    attempts: int = 0
    failed_attempts: int = 0
    seeded: bool = False
    last_access: float = _NEVER
    requested_after: float = _NEVER
    _watch_lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)
    _wakers: set[Callable] = field(default_factory=set, repr=False, compare=False)

    @property
    def last_error(self) -> str:
        failure = self.failure
        return failure.code if failure is not None else ""

    @property
    def retry_at(self) -> float:
        failure = self.failure
        return failure.retry_at if failure is not None else _NEVER

    def subscribe_published(self, wake: Callable) -> None:
        with self._watch_lock:
            self._wakers.add(wake)

    def unsubscribe_published(self, wake: Callable) -> None:
        with self._watch_lock:
            self._wakers.discard(wake)

    def notify_published(self) -> None:
        with self._watch_lock:
            wakers = tuple(self._wakers)
        for wake in wakers:
            try:
                wake(None)
            except Exception as exc:
                _LOGGER.warning("read view publication callback failed: %s", type(exc).__name__)


# LLM: 一个 ReadView 管一类读取的多个 scope；按配置的并发工位上限执行，同一 scope 同时最多一个后台构建。
#   build 返回 (data, coverage)；后台构建抛异常时保留旧快照并记 last_error（读元数据带 error，调用方可改为内联构建以暴露真实错误）。
# 类用途: 管理某一类只读数据的快照发布、刷新调度、读己之写与导出。
@dataclass(eq=False)
class _CurrentRead:
    future: Future
    build: Callable

    def run(self):
        if self.future.set_running_or_notify_cancel():
            try:
                result = self.build()
            except Exception as exc:
                self.future.set_exception(exc)
            else:
                self.future.set_result(result)


@dataclass
class _OwnerQueue:
    client: deque[_Scope | _CurrentRead] = field(default_factory=deque)
    background: deque[_Scope | _CurrentRead] = field(default_factory=deque)

    def append(self, item: _Scope | _CurrentRead, *, background: bool = False) -> None:
        (self.background if background else self.client).append(item)

    def pop_next(self) -> _Scope | _CurrentRead:
        return self.client.popleft() if self.client else self.background.popleft()

    def remove_future(self, future: Future) -> bool:
        for entry in self.client:
            if isinstance(entry, _CurrentRead) and entry.future is future:
                self.client.remove(entry)
                return True
        return False

    def __bool__(self) -> bool:
        return bool(self.client or self.background)


class ReadView:
    def __init__(
        self,
        name: str,
        *,
        refresh_interval_seconds: float,
        export_dir: Path | None = None,
        max_workers: int = 1,
        stamp_covers_build: bool = False,
    ) -> None:
        self.name = name
        self.refresh_interval_seconds = float(refresh_interval_seconds)
        # 只有 stamp 覆盖构建全部输入的视图，才能以未变 stamp 推迟定期重建（另有 60 s 粗复查）。
        self.stamp_covers_build = bool(stamp_covers_build)
        self.export_dir = Path(export_dir) / name if export_dir is not None else None
        self._max_workers = max(1, int(max_workers))
        self._dirty: OrderedDict[str, None] = OrderedDict()
        self._exporting: set[str] = set()
        self._maintenance: OrderedDict[str, None] = OrderedDict()
        self._maintenance_lock = threading.Lock()
        self._lock = threading.Lock()
        self._published = threading.Condition(self._lock)
        self._work = threading.Condition(self._lock)
        self._scopes: OrderedDict[str, _Scope] = OrderedDict()
        self._evicted_failures: OrderedDict[tuple[str, str], _RefreshFailure] = OrderedDict()
        self._queue: OrderedDict[str, _OwnerQueue] = OrderedDict()
        self._pending_jobs = 0
        self._owner_bytes: dict[str, int] = {}
        self._total_bytes = 0
        self._workers: set[threading.Thread] = set()
        self._busy_workers = 0
        self._worker_seq = 0
        self._thread: threading.Thread | None = None
        self._generation = 0
        self._seq = 0
        self._writers: OrderedDict[tuple[str, str], tuple[int, tuple[str, ...]]] = OrderedDict()

    @property
    def max_workers(self) -> int:
        return self._max_workers

    # LLM: 读者入口：只拿当前快照引用；过期就踢刷新线程并在很短上限内等新发布。reader 是读者身份（例如来源会话），
    #   仅用于读己之写；None 表示不需要读己之写。
    # 函数用途: 返回 (快照或 None, 视图元数据)。
    def read(self, scope: str, build: Callable[[], tuple[Any, str]], *, stamp: Callable[[], object] | None = None,
             reader: str | None = None, owner: str = '', wait_first: bool = True,
             wait_fresh_seconds: float = 0.0,
             first_wait_seconds: float = READ_VIEW_FIRST_WAIT_SECONDS) -> tuple[ViewSnapshot | None, dict[str, object]]:
        entry = self._scope(scope, build, stamp, owner=owner)
        snapshot = entry.snapshot if entry is not None else None
        if snapshot is None:
            if entry is not None:
                snapshot = self._kick_and_wait(entry, lambda current: current is not None,
                                               first_wait_seconds if wait_first else 0.0)
            if snapshot is None:
                error = entry.last_error if entry is not None else ""
                state = "unavailable" if error else "initializing"
                meta = {"generation": 0, "applied_seq": 0, "published_at": 0.0, "coverage": "unknown", "state": state}
                if error:
                    meta["error"] = error
                return None, meta
        required = self._writer_seq(entry.owner, reader)
        stale = self._stale(entry, snapshot)
        if snapshot.applied_seq < required:
            snapshot = self._kick_and_wait(entry, lambda current: current.applied_seq >= required,
                                           READ_VIEW_WRITE_WAIT_SECONDS)
            stale = self._stale(entry, snapshot) or snapshot.applied_seq < required
        elif stale:
            if wait_fresh_seconds > 0:
                seen = snapshot
                snapshot = self._kick_and_wait(entry, lambda current: current is not seen, wait_fresh_seconds)
                stale = self._stale(entry, snapshot)
            else:
                self._kick(entry)
        state = "stale" if stale else "ready"
        if snapshot.coverage != "complete":
            state = snapshot.coverage if snapshot.coverage in {"initializing", "unavailable"} else "stale"
        meta = snapshot.meta(state)
        if error := entry.last_error:
            meta["error"] = error
            if meta["state"] == "ready":
                meta["state"] = "stale"
        return snapshot, meta

    def watch_complete_after(
        self, scope: str, previous: ViewSnapshot | None, wake: Callable[[], None],
    ) -> Callable[[], None]:
        """通知原 scope 的较新完整快照，登记后复核以封住发布竞态。"""
        def check(_):
            snapshot = entry.snapshot
            if (snapshot is None or snapshot.coverage != "complete" or entry.last_error
                    or snapshot is previous
                    or previous is not None and snapshot.built_monotonic <= previous.built_monotonic
                    or self._stale(entry, snapshot)):
                return
            if entry.snapshot is snapshot and self._scopes.get(scope) is entry:
                wake()

        entry = self._scopes.get(scope)
        if entry is None or not self.subscribe_published(entry, check):
            return lambda: None
        check(None)
        return lambda: entry.unsubscribe_published(check)

    def subscribe_published(self, entry: _Scope, wake: Callable) -> bool:
        """订阅与恢复轮转一起登记；已换代的条目由原读者重新读取。"""
        # 停泊 reactor 不能等待视图锁。驱逐在同一条目锁内复核订阅再移除。
        with entry._watch_lock:
            if self._scopes.get(entry.key) is not entry:
                return False
            entry._wakers.add(wake)
            self._arm_maintenance(entry.key)
            return True

    def published_sequence(self, owner: str, reader: str) -> int:
        """写者在确认变更时整项替换元组，读端只取一次已发表的水位。"""
        return self._writers.get((owner, reader), (0, ()))[0]

    def scope_write_watermark(self, scope: str, *, owner: str = "") -> int:
        """返回该 scope 当前已知最高写序号，供长询到期复核写水位是否未推进。"""
        entry = self._scopes.get(scope)
        entry_seq = entry.write_seq if entry is not None else 0
        writer_seq = self._writers.get((owner, scope), (0, ()))[0] if owner else 0
        return max(entry_seq, writer_seq)

    def peek_published(self, scope: str) -> ViewSnapshot | None:
        entry = self._scopes.get(scope)
        return entry.snapshot if entry is not None else None

    def request_published(self, scope, build, *, owner, stamp, requested_after=_NEVER) -> _Scope | None:
        """热读只取当前条目；首读、已确认新写与到期刷新都由原有界构建器处理。"""
        entry = self._scopes.get(scope)
        if entry is None:
            # 此口只供纯内存视图。已启用磁盘导出的读者仍走原 read 接口。
            if self.export_dir is not None:
                raise ValueError("published_only_view_requires_memory_store")
            entry = self._scope(scope, build, stamp, owner=owner, blocking=False)
            if entry is None:
                return None
        elif self._lock.acquire(blocking=False):
            try:
                if self._scopes.get(scope) is not entry:
                    return None
                self._touch_locked(entry)
            finally:
                self._lock.release()
        snapshot = entry.snapshot
        required = max(entry.write_seq, self.published_sequence(owner, scope))
        if snapshot is None or snapshot.applied_seq < required or snapshot.built_monotonic < requested_after:
            # 已登记的数据仍在后台维护轮中；竞争时让本次 HTTP 立即返回真实未追平的水位。
            if not self._kick(entry, build=build, requested_after=requested_after, blocking=False):
                return None
        elif entry.last_error or time.monotonic() - snapshot.published_monotonic >= self.refresh_interval_seconds:
            self._kick(entry, build=build, blocking=False)
        return entry

    def submit_owner_read(self, owner: str, build: Callable, *, blocking: bool = True) -> Future | None:
        """同一已准入连接的一次读取；不跨请求缓存、导出或保留正文。"""
        future = Future()
        job = _CurrentRead(future, build)
        if not self._lock.acquire(blocking=blocking):
            return None
        try:
            launch = self._reserve_worker_locked()
            self._enqueue_locked(owner, job, background=False)
            self._work.notify()
        finally:
            self._lock.release()
        self._start_reserved_worker(launch)

        def discard(cancelled):
            if cancelled.cancelled():
                with self._lock:
                    owner_queue = self._queue.get(owner)
                    if owner_queue is not None and owner_queue.remove_future(cancelled):
                        self._pending_jobs -= 1
                        if not owner_queue:
                            del self._queue[owner]

        future.add_done_callback(discard)
        return future

    def generation(self, scope: str) -> int | None:
        with self._lock:
            entry = self._scopes.get(scope)
            snapshot = entry.snapshot if entry is not None else None
            return snapshot.generation if snapshot is not None else None

    # LLM: 写者完成一次变更后调用；prefix 匹配的所有 scope 推进写序号（下一次读即重建）。writer 为写者身份时，
    #   记下本次序号，同一写者随后的读会等到包含本次写入的发布（上限 READ_VIEW_WRITE_WAIT_SECONDS）。
    # 函数用途: 宣告 prefix 下的数据已变化。
    def note_write(self, prefix: str, *, writer: str | None = None, owner: str = '', reference: str = '') -> None:
        with self._lock:
            self._seq += 1
            for key, entry in self._scopes.items():
                if key.startswith(prefix):
                    entry.write_seq = self._seq
                    self._arm_maintenance(key)
            self._record_writer_locked(owner, writer, reference)

    def note_scope_write(self, scope: str, *, owner: str = '', reference: str = '',
                         related_scopes: tuple[str, ...] = ()) -> None:
        """推进权威写水位并安排已登记的关联投影；确认引用只记入原 scope。"""
        with self._lock:
            if reference and reference in self._writers.get((owner, scope), (0, ()))[1]:
                return
            self._seq += 1
            for key in (scope, *related_scopes):
                if (entry := self._scopes.get(key)) is not None:
                    entry.write_seq = self._seq
                    self._arm_maintenance(key)
            self._record_writer_locked(owner, scope, reference)

    def _record_writer_locked(self, owner, writer, reference):
        if writer:
            _, references = self._writers.get((owner, writer), (0, ()))
            if reference and reference not in references:
                references = (*references[-99:], reference)
            self._writers[owner, writer] = self._seq, references
            self._writers.move_to_end((owner, writer))
            while len(self._writers) > READ_VIEW_WRITER_MAX_ENTRIES:
                self._writers.popitem(last=False)

    # 函数用途: 读者需要看到的最小写序号（读己之写）；未知读者为 0。
    def _writer_seq(self, owner: str, reader: str | None) -> int:
        if not reader:
            return 0
        with self._lock:
            return self._writers.get((owner, reader), (0, ()))[0]

    def write_references(self, owner: str, reader: str) -> tuple[int, tuple[str, ...]]:
        with self._lock:
            return self._writers.get((owner, reader), (0, ()))

    # 函数用途: 判断快照相对写序号、源 stamp 与刷新间隔是否已过期。
    def _stale(self, entry: _Scope, snapshot: ViewSnapshot) -> bool:
        if entry.last_error or snapshot.applied_seq < entry.write_seq:
            return True
        age = time.monotonic() - snapshot.published_monotonic
        stamp = entry.stamp
        # 未声明 stamp 覆盖全部输入的视图（如 conversation_status 只看 inbox/processing）沿用原刷新节拍；
        # 声明覆盖的完整快照只按 stamp 变化重建，另留 60 s 粗复查。缺口与冷启动沿用原节拍。
        gated = (self.stamp_covers_build and stamp is not None and snapshot.coverage == "complete"
                 and snapshot.stamp is not None and age < 60.0)
        if age >= self.refresh_interval_seconds and not gated:
            return True
        return stamp is not None and _safe_stamp(stamp) != snapshot.stamp

    # 函数用途: 踢刷新线程并在上限内等待满足 done 的发布（或一次失败的构建），返回当时的快照。
    def _kick_and_wait(self, entry: _Scope, done: Callable[[ViewSnapshot], bool], timeout: float):

        remaining = gateway_request_remaining_seconds()
        if remaining is not None:
            timeout = min(timeout, remaining)
        with self._lock:
            if entry.snapshot is not None and done(entry.snapshot):
                return entry.snapshot
            failed_attempts = entry.failed_attempts
        if not self._kick(entry, skip_if_done=done):
            return entry.snapshot
        deadline = time.monotonic() + timeout
        with self._published:
            while not (entry.snapshot is not None and done(entry.snapshot)) and entry.failed_attempts == failed_attempts:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or (not entry.queued and not entry.building):
                    break
                self._published.wait(remaining)
            return entry.snapshot

    # 函数用途: 取得或登记一个 scope；构建与 stamp 函数总以最新一次读取提供的为准；首次登记时尝试用导出播种。
    def _scope(self, scope: str, build: Callable[[], tuple[Any, str]], stamp=None, *, owner='', blocking=True):
        if not self._lock.acquire(blocking):
            return None
        try:
            entry = self._scopes.get(scope)
            if entry is None:
                if not self._reserve_scope_locked():
                    return None
                write_seq = self._writers.get((owner, scope), (0, ()))[0]
                failure = self._evicted_failures.pop((owner, scope), None)
                if failure is not None and failure.retry_at <= time.monotonic():
                    failure = None
                entry = self._scopes[scope] = _Scope(scope, owner, build, stamp, write_seq=write_seq, failure=failure)
            else:
                entry.build, entry.stamp = build, stamp
            self._touch_locked(entry)
            seed = not entry.seeded and entry.snapshot is None
            entry.seeded = True
        finally:
            self._lock.release()
        if seed:
            self._seed_from_export(entry)
        return entry

    def _touch_locked(self, entry: _Scope) -> None:
        entry.last_access = time.monotonic()
        self._scopes.move_to_end(entry.key)
        self._arm_maintenance(entry.key)

    def _arm_maintenance(self, key: str) -> None:
        with self._maintenance_lock:
            self._maintenance[key] = None

    def _disarm_maintenance(self, key: str) -> None:
        with self._maintenance_lock:
            self._maintenance.pop(key, None)

    def _can_retire_locked(self, entry: _Scope) -> bool:
        """调用方同时持有视图锁和条目的订阅锁。"""
        snapshot = entry.snapshot
        return (not (entry.building or entry.queued)
                and (snapshot.applied_seq if snapshot is not None else 0) >= entry.write_seq
                and not entry._wakers)

    def _reserve_scope_locked(self) -> bool:
        if len(self._scopes) < READ_VIEW_SCOPE_MAX_ENTRIES:
            return True
        for entry in self._scopes.values():
            if self._try_drop_scope_locked(entry):
                return True
        return False

    def _enqueue_locked(self, owner: str, item: _Scope | _CurrentRead, *, background: bool = False) -> None:
        queue = self._queue.get(owner)
        if queue is None:
            queue = self._queue[owner] = _OwnerQueue()
        queue.append(item, background=background)
        self._pending_jobs += 1

    # 函数用途: 把 scope 排进刷新队列（已在构建或已排队则忽略），必要时启动刷新线程。
    def _kick(self, entry: _Scope, *, build=None, requested_after=_NEVER, blocking=True, background: bool = False,
              skip_if_done: Callable[[ViewSnapshot], bool] | None = None) -> bool:
        if not self._lock.acquire(blocking=blocking):
            return False
        try:
            if self._scopes.get(entry.key) is not entry:
                return False
            if background:
                # stamp 检查在锁外执行。入队前再核对读取、订阅和写水位。
                with entry._watch_lock:
                    if self._idle_locked(entry, time.monotonic()):
                        self._disarm_maintenance(entry.key)
                        return False
            else:
                self._touch_locked(entry)
            if build is not None:
                entry.build = build
            entry.requested_after = max(entry.requested_after, requested_after)
            if skip_if_done is not None and entry.snapshot is not None and skip_if_done(entry.snapshot):
                return False
            if entry.building or entry.queued or time.monotonic() < entry.retry_at:
                return True
            launch = self._reserve_worker_locked()
            entry.queued = True
            self._enqueue_locked(entry.owner, entry, background=background)
            self._work.notify()
        finally:
            self._lock.release()
        self._start_reserved_worker(launch)
        return True

    def _reserve_worker_locked(self) -> threading.Thread | None:
        # 尚未启动的工位也占容量。空闲退出和异常退出均由工位自身注销。
        count = len(self._workers)
        if count >= self._max_workers or self._pending_jobs < count - self._busy_workers:
            return None
        self._worker_seq += 1
        name = (f"read-view-{self.name}"
                if self._max_workers == 1 else f"read-view-{self.name}-{self._worker_seq}")
        thread = threading.Thread(target=self._run, name=name, daemon=True)
        self._workers.add(thread)
        self._thread = thread
        return thread

    def _start_reserved_worker(self, thread: threading.Thread | None) -> None:
        if thread is None:
            return
        try:
            # Thread.start 等待新线程完成启动握手。握手期间写者和已启动读者仍可推进。
            # 3.14t 后台视图不继承提交方的截止、授权或运输票据。
            Context().run(thread.start)
        except BaseException as exc:
            abandoned = self._remove_unstarted_worker(thread, exc)
            if abandoned is None:
                if not isinstance(exc, Exception):
                    raise
                _LOGGER.debug("read view worker scale-up failed view=%s", self.name)
                return
            for job in abandoned:
                if isinstance(job, _CurrentRead) and job.future.set_running_or_notify_cancel():
                    job.future.set_exception(exc)
                elif isinstance(job, _Scope):
                    job.notify_published()
            raise

    def _remove_unstarted_worker(
        self, thread: threading.Thread, exc: BaseException,
    ) -> list[_Scope | _CurrentRead] | None:
        with self._published:
            self._workers.discard(thread)
            self._thread = next(iter(self._workers), None)
            if self._workers:
                return None
            abandoned = []
            for queue in self._queue.values():
                for job in (*queue.background, *queue.client):
                    abandoned.append(job)
                    if isinstance(job, _Scope):
                        job.queued = False
                        job.started_attempts += 1
                        self._record_failure_locked(job, job.started_attempts, type(exc).__name__)
                        job.attempts += 1
            self._queue.clear()
            self._pending_jobs = 0
            self._published.notify_all()
            return abandoned

    def _continue_build_locked(self, entry: _Scope) -> bool:
        """分片构建可在原工位队尾续读；默认仍按新写或读者水位调度。"""
        return False

    # LLM: 构建期间又有写入时（写序号前进）自动再排一次，保证读己之写最终收敛，不依赖下一次读取。
    # 函数用途: 刷新线程主循环：按 owner 轮转调度，同一 scope 严格单飞重建并发布。
    def _run(self) -> None:
        current = threading.current_thread()
        try:
            while True:
                with self._work:
                    if not self._queue:
                        deadline = time.monotonic() + READ_VIEW_IDLE_WAKE_SECONDS
                        while not self._queue:
                            remaining = deadline - time.monotonic()
                            if remaining <= 0:
                                self._workers.discard(current)
                                self._thread = next(iter(self._workers), None)
                                return
                            self._work.wait(remaining)
                    owner, waiting = self._queue.popitem(last=False)
                    entry = waiting.pop_next()
                    self._pending_jobs -= 1
                    if waiting:
                        self._queue[owner] = waiting
                    if isinstance(entry, _Scope):
                        entry.queued = False
                        entry.building = True
                    self._busy_workers += 1
                try:
                    if isinstance(entry, _CurrentRead):
                        entry.run()
                    else:
                        snapshot = None
                        try:
                            snapshot = self._build_and_publish(entry, raise_errors=False, export=True)
                        finally:
                            with self._work:
                                entry.building = False
                                again = (
                                    snapshot is not None and not entry.queued and time.monotonic() >= entry.retry_at
                                    and (self._continue_build_locked(entry)
                                         or entry.write_seq > snapshot.applied_seq
                                         or entry.requested_after > snapshot.built_monotonic)
                                )
                                if again:
                                    entry.queued = True
                                    self._enqueue_locked(entry.owner, entry, background=False)
                                    self._work.notify()
                                else:
                                    self._published.notify_all()
                finally:
                    entry = None
                    with self._work:
                        self._busy_workers -= 1
        except BaseException:
            with self._work:
                self._workers.discard(current)
                self._thread = next(iter(self._workers), None)
            raise

    def _build_from_stamp(self, build, stamp_fn, stamp):
        return build()

    # LLM: 构建在锁外执行；applied_seq、stamp 与时间都取构建开始前的值，构建期间的写会让新快照立即被视为 stale。
    #   发布只是一处引用赋值，且只接受比当前快照更晚开始的构建（后台与内联构建交错时不回退）。
    # 函数用途: 构建并发布一个 scope 的快照，返回发布后的当前快照；后台失败返回 None。
    def _build_and_publish(self, entry: _Scope, *, raise_errors: bool, export: bool) -> ViewSnapshot | None:
        with self._lock:
            seq = self._seq
            # 内联与后台可交错完成，较老的结果不能覆盖较新的故障状态。
            entry.started_attempts += 1
            attempt = entry.started_attempts
            build, stamp_fn = entry.build, entry.stamp
            started = time.monotonic()
        stamp = _safe_stamp(stamp_fn) if stamp_fn is not None else None
        try:
            data, coverage = self._build_from_stamp(build, stamp_fn, stamp)
            encoded = json.dumps(data, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
        except Exception as exc:
            error = type(exc).__name__
            with self._published:
                failure = self._record_failure_locked(entry, attempt, error)
                entry.attempts += 1
                self._published.notify_all()
            entry.notify_published()
            if raise_errors:
                raise
            self._log_failure(failure)
            return None
        failure = None
        with self._published:
            current = entry.snapshot
            if self._scopes.get(entry.key) is not entry:
                return current
            replaces = current is None or started >= current.built_monotonic
            if replaces and not self._reserve_snapshot_locked(entry, len(encoded)):
                current = None
                failure = self._record_failure_locked(entry, attempt, "READ_VIEW_BYTE_LIMIT")
            else:
                if replaces:
                    changed = current is None or current.generation == 0 or current.coverage != coverage or current.encoded != encoded
                    if changed:
                        self._generation += 1
                    generation = self._generation if changed else current.generation
                    current = entry.snapshot = ViewSnapshot(
                        encoded=encoded, owner=entry.owner, generation=generation, applied_seq=seq, published_at=time.time(),
                        built_monotonic=started, published_monotonic=time.monotonic(), coverage=str(coverage or "complete"), stamp=stamp)
                    if export and self._has_export_target() and changed and current.coverage == "complete":
                        self._dirty[entry.key] = None
                if attempt >= entry.last_outcome:
                    entry.last_outcome = attempt
                    entry.failure = None
            entry.attempts += 1
            self._published.notify_all()
        entry.notify_published()
        self._log_failure(failure)
        return current

    def _record_failure_locked(self, entry: _Scope, attempt: int, code: str) -> _RefreshFailure | None:
        if self._scopes.get(entry.key) is not entry or attempt < entry.last_outcome:
            return None
        previous = entry.failure
        # 退避沿用刷新周期，零周期时仍遵守写等待预算，最迟在空闲周期后可重试。
        initial = max(READ_VIEW_WRITE_WAIT_SECONDS, self.refresh_interval_seconds)
        delay = min(READ_VIEW_IDLE_WAKE_SECONDS, initial if previous is None else 2 * previous.delay)
        entry.last_outcome = attempt
        entry.failed_attempts += 1
        entry.failure = failure = _RefreshFailure(code, delay, time.monotonic() + delay)
        return failure

    def _log_failure(self, failure: _RefreshFailure | None) -> None:
        if failure is not None:
            _LOGGER.warning("READ_VIEW_BUILD_FAILED view=%s error=%s retry_delay_seconds=%g",
                            self.name, failure.code, failure.delay)

    def _reserve_snapshot_locked(self, entry: _Scope, size: int) -> bool:
        if size > min(READ_VIEW_OWNER_MAX_BYTES, READ_VIEW_MAX_BYTES):
            return False
        old_size = len(entry.snapshot.encoded) if entry.snapshot is not None else 0
        delta = size - old_size
        for owner_only, limit in ((True, READ_VIEW_OWNER_MAX_BYTES), (False, READ_VIEW_MAX_BYTES)):
            for candidate in tuple(self._scopes.values()):
                used = self._owner_bytes.get(entry.owner, 0) if owner_only else self._total_bytes
                if used + delta <= limit:
                    break
                if candidate is not entry and (not owner_only or candidate.owner == entry.owner):
                    self._try_drop_scope_locked(candidate)
            used = self._owner_bytes.get(entry.owner, 0) if owner_only else self._total_bytes
            if used + delta > limit:
                return False
        self._account_locked(entry.owner, delta)
        return True

    def _account_locked(self, owner: str, delta: int) -> None:
        self._total_bytes += delta
        remaining = self._owner_bytes.get(owner, 0) + delta
        if remaining:
            self._owner_bytes[owner] = remaining
        else:
            self._owner_bytes.pop(owner, None)

    def _try_drop_scope_locked(self, entry: _Scope) -> bool:
        key = entry.key
        if key in self._dirty or key in self._exporting:
            return False
        with entry._watch_lock:
            if not self._can_retire_locked(entry):
                return False
            del self._scopes[key]
            self._disarm_maintenance(key)
            failure = entry.failure
            if failure is not None and failure.retry_at > time.monotonic():
                # 同一 scope 被逐出后仍遵守原退避。只保留诊断和期限，容量沿用 scope 上限。
                failure_key = (entry.owner, key)
                self._evicted_failures[failure_key] = failure
                self._evicted_failures.move_to_end(failure_key)
                while len(self._evicted_failures) > READ_VIEW_SCOPE_MAX_ENTRIES:
                    self._evicted_failures.popitem(last=False)
            if entry.snapshot is not None:
                self._account_locked(entry.owner, -len(entry.snapshot.encoded))
            return True

    def _idle_locked(self, entry: _Scope, now: float) -> bool:
        return now - entry.last_access >= READ_VIEW_IDLE_WAKE_SECONDS and self._can_retire_locked(entry)

    def maintain(self, *, limit: int) -> None:
        """时钟维护单独推进已登记范围和持久导出。"""
        with self._lock:
            due, exports = [], []
            now = time.monotonic()
            with self._maintenance_lock:
                keys = [self._maintenance.popitem(last=False)[0] for _ in range(min(limit, len(self._maintenance)))]
            for key in keys:
                entry = self._scopes[key]
                with entry._watch_lock:
                    if self._idle_locked(entry, now):
                        self._disarm_maintenance(key)
                        continue
                    self._arm_maintenance(key)
                if not (entry.building or entry.queued) and now >= entry.retry_at:
                    due.append(entry)
            for _ in range(min(limit, len(self._dirty))):
                key, _ = self._dirty.popitem(last=False)
                snapshot = self._scopes[key].snapshot
                if key in self._exporting:
                    self._dirty[key] = None
                elif snapshot is not None and snapshot.coverage == "complete":
                    exports.append((key, snapshot))
                    self._exporting.add(key)
        for entry in due:
            snapshot = entry.snapshot
            if snapshot is None or self._stale(entry, snapshot):
                self._kick(entry, background=True)
        for key, snapshot in exports:
            completed = False
            try:
                completed = self._export(key, snapshot)
            finally:
                with self._lock:
                    self._exporting.discard(key)
                    current = self._scopes.get(key)
                    if not completed and current is not None and current.snapshot is not None:
                        if current.snapshot.coverage == "complete":
                            self._dirty[key] = None

    def _has_export_target(self) -> bool:
        return self.export_dir is not None

    # 函数用途: 计算某 scope 的导出文件路径。
    def _export_path(self, scope: str, *, owner: str = "") -> Path | None:
        if self.export_dir is None:
            return None
        scope_tag = hashlib.sha256(scope.encode("utf-8")).hexdigest()[:24]
        filename = scope_tag + ".json"
        if owner:
            owner_tag = hashlib.sha256(owner.encode("utf-8")).hexdigest()[:24]
            filename = f"{owner_tag}.{filename}"
        return self.export_dir / filename

    # LLM: 导出只在后台刷新线程里做，绝不在请求线程里做；目录文件数有上限。失败只记日志，不影响内存快照。
    # 函数用途: 把一份快照原子替换写到导出目录。
    def _export(self, scope: str, snapshot: ViewSnapshot) -> bool:
        path = self._export_path(scope, owner=snapshot.owner)
        if path is None:
            return True

        try:
            payload = {"view": self.name, "scope": scope, **snapshot.meta("ready"), "data": snapshot.data}
            content = json.dumps(payload, ensure_ascii=False, separators=(',', ':'))
            maximum = READ_VIEW_EXPORT_OWNER_MAX_BYTES if snapshot.owner else READ_VIEW_EXPORT_MAX_BYTES
            if len(content.encode('utf-8')) > maximum:
                return True  # 当前内存视图完整，超过持久投影预算时保留上一份更旧的种子。
            # 维护发布由本进程 per-scope 单飞负责；跨进程读只接受原子替换的完整文件。
            # 普通持久状态锁与本投影无关，不制造随 scope 数量增长的锁侧车。
            json_io.write_private_text_file_atomic_unlocked(path, content, replace_once=True)
            with os.scandir(path.parent) as entries:
                others = []
                for item in entries:
                    if item.name.endswith(".json") and item.name != path.name and item.is_file(follow_symlinks=False):
                        info = item.stat(follow_symlinks=False)
                        others.append((info.st_mtime_ns, item.name, item.path, info.st_size))
            current_bytes = path.stat().st_size
            owner_prefix = path.name.split(".", 1)[0] + "." if snapshot.owner else None
            owner_bytes = current_bytes + (
                sum(size for _, name, _, size in others if name.startswith(owner_prefix)) if owner_prefix else 0)
            remaining_files = len(others) + 1
            remaining_bytes = sum(item[-1] for item in others) + current_bytes
            for _, name, archived, size in sorted(others):
                same_owner = owner_prefix is not None and name.startswith(owner_prefix)
                if (remaining_files > READ_VIEW_EXPORT_MAX_FILES or remaining_bytes > READ_VIEW_EXPORT_MAX_BYTES
                        or same_owner and owner_bytes > READ_VIEW_EXPORT_OWNER_MAX_BYTES):
                    os.unlink(archived)
                    remaining_files -= 1
                    remaining_bytes -= size
                    if same_owner:
                        owner_bytes -= size
            return True
        except (OSError, TypeError, ValueError) as exc:
            _LOGGER.debug("read view export failed view=%s error=%s", self.name, type(exc).__name__)
            return False

    # LLM: 重启后的冷 scope 先用上次导出（无锁二进制读）播种，标为立即过期并踢重建；导出缺失、损坏或 scope 不符一律忽略。
    # 函数用途: 尝试用导出文件给冷 scope 播种一份旧快照。
    def _seed_from_export(self, entry: _Scope) -> None:
        path = self._export_path(entry.key, owner=entry.owner)
        if path is None:
            return
        try:
            maximum = READ_VIEW_EXPORT_OWNER_MAX_BYTES if entry.owner else READ_VIEW_EXPORT_MAX_BYTES
            raw = read_bytes_beneath(path.parent, (path.name,), max_bytes=maximum + 4096)
            if raw is None:
                return
            payload = json.loads(raw)
            if not isinstance(payload, dict) or payload.get("view") != self.name or payload.get("scope") != entry.key:
                return
            encoded = json.dumps(payload["data"], ensure_ascii=False, separators=(',', ':')).encode('utf-8')
            published_at = float(payload["published_at"])
            if not math.isfinite(published_at) or published_at < 0:
                return
        except (OSError, ValueError, KeyError, TypeError, RecursionError):
            return
        with self._published:
            if entry.snapshot is not None or self._scopes.get(entry.key) is not entry:
                return
            if not self._reserve_snapshot_locked(entry, len(encoded)):
                return
            entry.snapshot = ViewSnapshot(
                encoded=encoded, owner=entry.owner, generation=0, applied_seq=0,
                published_at=published_at, built_monotonic=_NEVER, published_monotonic=_NEVER,
                coverage=str(payload.get("coverage") or "complete"), stamp=None)
            self._published.notify_all()
        entry.notify_published()


_GATEWAY_VIEWS: WeakValueDictionary[tuple[str, str], ReadView] = WeakValueDictionary()
_GATEWAY_VIEWS_LOCK = threading.Lock()


def register_gateway_read_view(paths, view: ReadView) -> ReadView:
    with _GATEWAY_VIEWS_LOCK:
        _GATEWAY_VIEWS[str(paths.root), view.name] = view
    return view


def get_gateway_read_view(paths, name: str) -> ReadView | None:
    with _GATEWAY_VIEWS_LOCK:
        return _GATEWAY_VIEWS.get((str(paths.root), name))


def maintain_gateway_read_views(paths, *, limit: int = 8) -> None:
    root = str(paths.root)
    with _GATEWAY_VIEWS_LOCK:
        views = tuple(_GATEWAY_VIEWS.get((root, name)) for name in (
            "status_request_counts", "business_roster", "conversation_status",
        ))
    for view in views:
        if view is not None:
            view.maintain(limit=max(1, limit // len(views)))


# 函数用途: 计算源 stamp；stamp 函数自身失败时返回一个永不相等的哨兵，让快照按过期处理。
def _safe_stamp(stamp: Callable[[], object]) -> object:
    try:
        return stamp()
    except Exception:
        return object()


# LLM: 只 stat 目录本身（条目增删与原子替换都会改目录 mtime/size），不列目录、不打开文件、不取锁。
# 函数用途: 计算一组目录的廉价源 stamp。
def directory_stamp(folders: Sequence[Path | str] | Path | str) -> tuple:
    targets = (folders,) if isinstance(folders, (str, bytes, os.PathLike)) else folders
    stamps = []
    for folder in targets:
        try:
            info = os.stat(folder)
        except (OSError, TypeError, ValueError):
            stamps.append(None)
            continue
        stamps.append((info.st_ino, info.st_size, info.st_mtime_ns))
    return tuple(stamps)
