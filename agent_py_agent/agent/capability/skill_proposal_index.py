"""S1 遗留提案的可丢弃排序投影。原生 JSON 仍是详情、状态及确认的唯一权威。"""
from __future__ import annotations

import logging
import os
import sqlite3
import stat
import time
from collections import OrderedDict, deque
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from threading import Lock
from weakref import WeakValueDictionary, ref

from ..common.cancellation import raise_if_cancelled
from ..concurrency.retry import retry_remaining_seconds
from ..conversation.input_resource_retry import (
    INPUT_RESOURCE_RETRY_INTERVAL_SECONDS,
    input_resource_deadline,
)
from ..io.sqlite_connection import SQLITE_JOURNAL_SIZE_LIMIT_BYTES
from ..io.sqlite_pool import sqlite_capacity_limits
from ..settings.defaults import resident_owner_capacity
from ..user_space.directory_paging import directory_page
from .skill_proposal_cache import proposal_projection_pool

_INDEXES: OrderedDict[Path, ProposalIndex] = OrderedDict()
_ACTIVE: WeakValueDictionary[Path, ProposalIndex] = WeakValueDictionary()
_INDEX_LOCK = Lock()


def _after_fork():
    global _INDEXES, _ACTIVE, _INDEX_LOCK
    _INDEXES, _ACTIVE, _INDEX_LOCK = OrderedDict(), WeakValueDictionary(), Lock()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork)


class ProposalIndexUnavailable(RuntimeError):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def directory_generation(directory: Path) -> tuple[int, int, int, int] | None:
    try:
        info = directory.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISDIR(info.st_mode):
        raise ProposalIndexUnavailable("SKILL_PROPOSAL_INDEX_INVALID_ROOT")
    return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns


@dataclass
class _Sweep:
    cursor: dict = field(default_factory=dict)
    enumerated: bool = False
    write_serial: int = 0


@dataclass
class _Progress:
    generation: tuple | None = None
    epoch: int = 0
    build: _Sweep = field(default_factory=_Sweep)
    complete: bool = False
    verified_serial: int = 0
    verification: _Sweep | None = None


def _initialize(db):
    db.executescript(f"""
        PRAGMA temp_store = FILE;
        PRAGMA auto_vacuum = INCREMENTAL;
        PRAGMA journal_size_limit = {SQLITE_JOURNAL_SIZE_LIMIT_BYTES};
        CREATE TABLE proposals (name TEXT PRIMARY KEY, id TEXT, status TEXT, stamp TEXT, signature TEXT, seen INTEGER);
        CREATE INDEX order_all ON proposals(stamp DESC, id DESC);
        CREATE INDEX order_status ON proposals(status, stamp DESC, id DESC);
        CREATE INDEX by_pass ON proposals(seen);
    """)
    # 进度挂在物理连接本身；空闲驱逐、目录换 inode 或 fork 后必从新库开始。
    db.proposal_progress = _Progress()


def _refresh(db, path, read, epoch):
    try:
        info = path.lstat()
    except FileNotFoundError:
        db.execute("DELETE FROM proposals WHERE name=?", (path.name,))
        return
    if not stat.S_ISREG(info.st_mode):
        raise ProposalIndexUnavailable("SKILL_PROPOSAL_INDEX_SCAN_FAILED")
    signature = str((info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns))
    cached = db.execute("SELECT signature FROM proposals WHERE name=?", (path.name,)).fetchone()
    if cached and cached[0] == signature:
        db.execute("UPDATE proposals SET seen=? WHERE name=? AND seen!=?", (epoch, path.name, epoch))
        return
    proposal = read(path)
    db.execute("INSERT OR REPLACE INTO proposals VALUES (?, ?, ?, ?, ?, ?)",
               (path.name, proposal.proposal_id, proposal.status, proposal.created_at, signature, epoch))


@contextmanager
def proposal_change(path: Path):
    """记录原写者成功提交的 ID。无已订阅读者时不打开数据库或建立索引。"""
    directory = path.parent
    with _INDEX_LOCK:
        index = _ACTIVE.get(directory)
    limit = 0 if index is None else index.tracked_limit()
    if not limit:
        yield lambda _proposal: None
        return
    try:
        before = directory_generation(directory)
    except (OSError, ProposalIndexUnavailable):
        before = None

    def publish(_proposal):
        try:
            after = directory_generation(directory)
        except (OSError, ProposalIndexUnavailable):
            return
        if before is not None and after is not None and before[:2] == after[:2] and before != after:
            # 只采信同一 owner 文件锁内被写者提交的单叶；断代交由目录切片重验。
            with index.hint_lock:
                index.changes.append((before, after, path.name))
                index.write_serial += 1
                index.unverified_write = True

    yield publish


def advance_unverified(directory, read, scan_limit, *, read_error):
    """权威写锁归还后，给已存在的投影一个非阻塞修复片；读取仍负责最终完整性核验。"""
    with _INDEX_LOCK:
        index = _ACTIVE.get(directory)
    if index is None or not index.lock.acquire(blocking=False):
        return
    try:
        with index.hint_lock:
            if not index.unverified_write:
                return
            index.unverified_write = False
        if index.tracked_limit():
            start = directory_generation(directory)
            if start is not None:
                with index.pool.checkout() as db:
                    index._scan(db, directory, read, scan_limit, start)
    except (OSError, ValueError, RuntimeError, sqlite3.Error, read_error) as exc:
        # 正式变更已提交。后续页面沿常规未就绪或来源损坏合同返回。
        logging.getLogger(__name__).debug("skill proposal projection deferred after commit", exc_info=exc)
    finally:
        index.lock.release()


class ProposalIndex:
    def __init__(self, directory):
        self.pid = os.getpid()
        self.pool = proposal_projection_pool(directory, _initialize)
        self.lock = Lock()
        self.hint_lock = Lock()
        self.changes = deque(maxlen=0)
        self.invalid_generation = None
        self.stale_names = {}
        self.warm_progress = None
        self.unverified_write = False
        self.write_serial = 0

    def tracked_limit(self):
        with self.hint_lock:
            if self.warm_progress is None or self.warm_progress() is None:
                return 0
            return self.changes.maxlen

    def warm(self, generation):
        with self.hint_lock:
            progress = self.warm_progress() if self.warm_progress is not None else None
            return (progress is not None and progress.complete and progress.generation == generation
                    and self.invalid_generation != generation)

    def _changes(self, version, start, limit):
        with self.hint_lock:
            if self.changes.maxlen != limit:
                self.changes = deque(self.changes, maxlen=limit)
            invalid = self.invalid_generation
            tainted = invalid is not None and invalid in (version, start)
            if version == start and not tainted:
                return {}
            changed = {}
            for before, after, name in self.changes:
                if version == before:
                    changed[name] = None
                    version = after
                    tainted |= invalid is not None and invalid == after
            if tainted:
                self.invalid_generation = None
                return None
            return changed if version == start else None

    @staticmethod
    def _sweep_slice(db, directory, read, budget, epoch, sweep):
        if not sweep.enumerated:
            try:
                names, cursor, exhausted = directory_page(directory, (), sweep.cursor, budget, require_dir_fd=False)
            except (OSError, TypeError, ValueError) as exc:
                raise ProposalIndexUnavailable("SKILL_PROPOSAL_INDEX_SCAN_FAILED") from exc
            for name in names:
                raise_if_cancelled()
                if not name.startswith(".") and name.endswith(".json"):
                    _refresh(db, directory / name, read, epoch)
            sweep.cursor, sweep.enumerated = cursor, exhausted
            if not exhausted:
                return False
            budget -= cursor.get("last_scanned", len(names))
        # 文件在遍历期间移动时，目录续点可能跳过存量行。以当前原文件确认删改。
        stale = db.execute("SELECT name FROM proposals WHERE seen < ? LIMIT ?", (epoch, budget)).fetchall()
        for (name,) in stale:
            raise_if_cancelled()
            _refresh(db, directory / name, read, epoch)
        return not db.execute("SELECT 1 FROM proposals WHERE seen < ? LIMIT 1", (epoch,)).fetchone()

    def _scan(self, db, directory, read, scan_limit, start):
        progress = db.proposal_progress
        with self.hint_lock:
            self.warm_progress = ref(progress)
            serial = self.write_serial
            stale, self.stale_names = self.stale_names, {}
        # 正文已证实排序键失效；即使文件系统时间戳未变，该叶也必须重新解码。
        if stale:
            db.executemany("UPDATE proposals SET signature=NULL WHERE name=?", ((name,) for name in stale))
        changes = self._changes(progress.generation, start, scan_limit)
        if changes is None:
            # 目录身份、未通知的代次或已失效行发生变化，按原合同重新有界建表。
            progress.build, progress.complete, progress.verification = _Sweep(write_serial=serial), False, None
            progress.epoch += 1
        else:
            changes.update(stale)
            for name in changes:
                raise_if_cancelled()
                if not name.startswith(".") and name.endswith(".json"):
                    _refresh(db, directory / name, read, progress.epoch)
        progress.generation = start
        if not progress.complete:
            progress.complete = self._sweep_slice(db, directory, read, scan_limit, progress.epoch, progress.build)
            if progress.complete:
                progress.verified_serial = progress.build.write_serial
        elif progress.verified_serial != serial:
            # 写者只证明该叶已提交。同一窗口的旁路写由独立续点校核；后来的写不倒退续点。
            if progress.verification is None:
                progress.epoch += 1
                progress.verification = _Sweep(write_serial=serial)
            sweep = progress.verification
            if self._sweep_slice(db, directory, read, scan_limit, progress.epoch, sweep):
                progress.verified_serial = sweep.write_serial
                progress.verification = None
        return progress.complete

    def page(self, directory, *, read, scan_limit, status, before, inclusive, limit):
        if self.pid != os.getpid():
            return index_for(directory).page(directory, read=read, scan_limit=scan_limit, status=status,
                                             before=before, inclusive=inclusive, limit=limit)
        raise_if_cancelled()
        deadline = input_resource_deadline()
        remaining = retry_remaining_seconds()
        if remaining is not None:
            deadline = min(deadline, time.monotonic() + remaining)
        if not self.lock.acquire(blocking=False):
            # 冷建只占一个工位；暖 SELECT 短暂争用才在原请求预算内等待。
            if not self.warm(directory_generation(directory)):
                raise ProposalIndexUnavailable("SKILL_PROPOSAL_INDEX_BUSY")
            while not self.lock.acquire(timeout=max(0, min(INPUT_RESOURCE_RETRY_INTERVAL_SECONDS, deadline - time.monotonic()))):
                raise_if_cancelled()
                if time.monotonic() >= deadline or not self.warm(directory_generation(directory)):
                    raise ProposalIndexUnavailable("SKILL_PROPOSAL_INDEX_BUSY")
        try:
            raise_if_cancelled()
            start = directory_generation(directory)
            if start is None:
                return (), None
            with self.pool.checkout() as db:
                complete = self._scan(db, directory, read, scan_limit, start)
                changed = directory_generation(directory) != start
                if complete and not changed:
                    clauses, params = [], []
                    if status is not None:
                        clauses.append("status = ?")
                        params.append(status)
                    if before is not None:
                        comparator = "<=" if inclusive else "<"
                        clauses.append(f"(stamp, id) {comparator} (?, ?)")
                        params.extend(before)
                    where = " WHERE " + " AND ".join(clauses) if clauses else ""
                    rows = tuple(db.execute(
                        "SELECT id, status, stamp FROM proposals" + where + " ORDER BY stamp DESC, id DESC LIMIT ?",
                        (*params, limit),
                    ))
        finally:
            self.lock.release()
        if changed or directory_generation(directory) != start:
            raise ProposalIndexUnavailable("SKILL_PROPOSAL_INDEX_CHANGED")
        if not complete:
            raise ProposalIndexUnavailable("SKILL_PROPOSAL_INDEX_WARMING")
        return rows, start

    def stale(self, name, generation):
        # show 定位的单叶下次重查。若异常叶超过有界保留量，保留整代失效证据。
        with self.hint_lock:
            if name in self.stale_names or not self.changes.maxlen:
                return
            if len(self.stale_names) >= self.changes.maxlen:
                self.invalid_generation = generation
                self.stale_names.clear()
            self.stale_names[name] = None
            self.write_serial += 1

    def invalidate(self, generation):
        with self.hint_lock:
            self.invalid_generation = generation


def has_warm_projection(directory: Path) -> bool:
    with _INDEX_LOCK:
        index = _ACTIVE.get(directory)
    return index is not None and index.warm(directory_generation(directory))


def index_for(directory: Path) -> ProposalIndex:
    with _INDEX_LOCK:
        index = _ACTIVE.get(directory)
        if index is None:
            index = ProposalIndex(directory)
            _ACTIVE[directory] = index
        _INDEXES[directory] = index
        _INDEXES.move_to_end(directory)
        capacity = min(resident_owner_capacity(), sqlite_capacity_limits()["cache_per_process"])
        if len(_INDEXES) > capacity:
            _INDEXES.popitem(last=False)
        return index
