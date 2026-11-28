"""S1 遗留提案的可丢弃排序投影。原生 JSON 仍是详情、状态及确认的唯一权威。"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
import stat
import time
from collections import OrderedDict, deque
from contextlib import contextmanager
from dataclasses import dataclass, field
from itertools import islice
from pathlib import Path
from threading import Lock
from weakref import WeakValueDictionary, ref

from ..common.cancellation import raise_if_cancelled
from ..common.nofollow_fs import file_identity_snapshot
from ..concurrency.retry import retry_remaining_seconds
from ..conversation.input_resource_retry import (
    INPUT_RESOURCE_RETRY_INTERVAL_SECONDS,
    input_resource_deadline,
)
from ..io.sqlite_connection import SQLITE_JOURNAL_SIZE_LIMIT_BYTES
from ..io.sqlite_pool import sqlite_capacity_limits
from ..settings.defaults import resident_owner_capacity
from ..user_space.directory_paging import directory_page
from .skill_proposal_cache import (
    proposal_changes_stamp,
    proposal_projection_pool,
    proposal_writer_active,
    read_proposal_publication,
)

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


@dataclass(frozen=True, slots=True)
class _PageWitness:
    source: tuple
    journal_position: tuple | None
    pending_name: str | None
    version: tuple
    keys: tuple
    status: str | None
    before: tuple | None
    inclusive: bool
    limit: int
    scan_limit: int

    def verify(self, directory, read, records=()):
        previous, position = self.source, self.journal_position
        remaining = self.scan_limit
        pending_name = self.pending_name
        while True:
            if proposal_source_stamp(directory) == previous:
                if not pending_name:
                    return previous, None
                if remaining <= 0:
                    raise ProposalIndexUnavailable("SKILL_PROPOSAL_INDEX_CHANGED")
                # 在同一文件系统时间刻度内，未结清的原件仍可实际改变；不以写者存活作为读证据。
                self._verify_names(directory, read, records, (pending_name,))
                remaining -= 1
                if proposal_source_stamp(directory) == previous:
                    return previous, pending_name
            if remaining <= 0:
                raise ProposalIndexUnavailable("SKILL_PROPOSAL_INDEX_CHANGED")
            current, journal, writing = _publication_at(directory, self.scan_limit)
            if (current[0] is None or current[0][:2] != self.source[0][:2] or journal is None):
                raise ProposalIndexUnavailable("SKILL_PROPOSAL_INDEX_CHANGED")
            lineage, end, names, pending = journal
            first = end - len(names)
            if position is None:
                if previous[1] is not None or first:
                    raise ProposalIndexUnavailable("SKILL_PROPOSAL_INDEX_CHANGED")
                after = 0
            else:
                origin, after = position
                if origin != lineage or not first <= after <= end:
                    raise ProposalIndexUnavailable("SKILL_PROPOSAL_INDEX_CHANGED")
            delta = dict.fromkeys(names[after-first:])
            if pending and writing:
                delta[names[-1]] = None
            if not delta and previous[:2] == current[:2] and previous[2] != current[2]:
                # 同进程正式写可在侧车结清后才通知本地读者；只认两次采样间完整保留的实名变动。
                with _INDEX_LOCK:
                    active = _ACTIVE.get(directory)
                if active is not None:
                    with active.hint_lock:
                        last = active.write_serial
                        count = current[2] - previous[2]
                        if last == current[2] and 0 < count <= len(active.changes):
                            delta = dict.fromkeys(item[2] for item in islice(active.changes, len(active.changes) - count, None))
            if not delta:
                raise ProposalIndexUnavailable("SKILL_PROPOSAL_INDEX_CHANGED")
            if pending:
                delta[names[-1]] = None
            if len(delta) > remaining:
                raise ProposalIndexUnavailable("SKILL_PROPOSAL_INDEX_CHANGED")
            self._verify_names(directory, read, records, delta)
            remaining -= len(delta)
            previous, position = current, (lineage, end)
            pending_name = names[-1] if pending else None
            if proposal_source_stamp(directory) == current:
                return current, pending_name

    def _verify_names(self, directory, read, records, names):
        changed = ProposalIndexUnavailable("SKILL_PROPOSAL_INDEX_CHANGED")
        visible = {key[0]: key for key in self.keys}
        bodies = {row.proposal_id: row for row in records}
        floor = (self.keys[-1][2], self.keys[-1][0]) if self.keys and len(self.keys) == self.limit else None
        for name in names:
            raise_if_cancelled()
            path = directory / name
            try:
                leaf = path.lstat()
            except FileNotFoundError:
                if path.stem in visible:
                    raise changed from None
                continue
            if not stat.S_ISREG(leaf.st_mode):
                raise changed
            row = read(path)
            key = (row.created_at, row.proposal_id)
            if row.proposal_id in visible:
                if (visible[row.proposal_id] != (row.proposal_id, row.status, row.created_at)
                        or row.proposal_id in bodies and row != bodies[row.proposal_id]):
                    raise changed
                continue
            if self.status is not None and row.status != self.status:
                continue
            if self.before is not None and (key > self.before or key == self.before and not self.inclusive):
                continue
            if floor is None or key >= floor:
                raise changed


def _publication_at(directory, limit, cached=None):
    # 跨进程快照只采信与提示文件身份对齐的序列。正在归还的写门只对其点名的叶提供证据。
    for _ in range(limit):
        raise_if_cancelled()
        source = proposal_source_stamp(directory)
        if source[0] is None or source[1] is None:
            return source, None, False
        journal = cached[1] if cached is not None and cached[0] == source[1] else read_proposal_publication(directory, limit)
        writing = bool(journal and journal[3] and proposal_writer_active(directory))
        after = proposal_source_stamp(directory)
        if source[1] == after[1] and source[0] is not None and after[0] is not None and source[0][:2] == after[0][:2]:
            return after, journal, writing
    raise ProposalIndexUnavailable("SKILL_PROPOSAL_INDEX_CHANGED")


@dataclass
class _Sweep:
    cursor: dict = field(default_factory=dict)
    enumerated: bool = False


@dataclass
class _Progress:
    generation: tuple | None = None
    epoch: int = 0
    build: _Sweep = field(default_factory=_Sweep)
    complete: bool = False
    key_digest: int = 0
    status_digests: dict = field(default_factory=dict)
    snapshot: tuple | None = None
    publication_cache: tuple | None = None
    journal_stamp: tuple | None = None
    journal_position: tuple | None = None
    verify_through: int = 0
    local_overflow: int = 0
    verification_due: bool = False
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


def _toggle_key(progress, name, keys):
    # 只对筛选、排序和成员身份作摘要。同一组原档在物理缓存退役、重建后仍生成相同游标。
    data = json.dumps((name, *keys), ensure_ascii=True, separators=(",", ":")).encode()
    value = int.from_bytes(hashlib.sha256(data).digest(), "big")
    progress.key_digest ^= value
    status = keys[1]
    same_status = progress.status_digests.get(status, 0) ^ value
    if same_status:
        progress.status_digests[status] = same_status
    else:
        progress.status_digests.pop(status, None)


def _refresh(db, path, read, epoch):
    cached = db.execute("SELECT signature,id,status,stamp FROM proposals WHERE name=?", (path.name,)).fetchone()
    try:
        info, changed = file_identity_snapshot(path)
    except FileNotFoundError:
        if cached:
            db.execute("DELETE FROM proposals WHERE name=?", (path.name,))
            _toggle_key(db.proposal_progress, path.name, cached[1:])
        return
    if not stat.S_ISREG(info.st_mode):
        raise ProposalIndexUnavailable("SKILL_PROPOSAL_INDEX_SCAN_FAILED")
    signature = str((info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, changed))
    if cached and changed is not None and cached[0] == signature:
        db.execute("UPDATE proposals SET seen=? WHERE name=? AND seen!=?", (epoch, path.name, epoch))
        return
    proposal = read(path)
    keys = (proposal.proposal_id, proposal.status, proposal.created_at)
    db.execute("INSERT OR REPLACE INTO proposals VALUES (?, ?, ?, ?, ?, ?)",
               (path.name, *keys, signature, epoch))
    if cached is None or cached[1:] != keys:
        if cached:
            _toggle_key(db.proposal_progress, path.name, cached[1:])
        _toggle_key(db.proposal_progress, path.name, keys)


@contextmanager
def proposal_change(path: Path):
    """记录原写者成功提交的 ID。无已订阅读者时不打开数据库或建立索引。"""
    directory = path.parent
    with _INDEX_LOCK:
        index = _ACTIVE.get(directory)
    try:
        before = directory_generation(directory) if index is not None else None
    except (OSError, ProposalIndexUnavailable):
        before = None

    def publish(_proposal):
        # 写者进入时可能还没有读者；只有规范发布后存在的投影需要收到该叶。
        with _INDEX_LOCK:
            active = _ACTIVE.get(directory)
        if active is None:
            return
        try:
            after = directory_generation(directory)
        except (OSError, ProposalIndexUnavailable):
            after = None
        with active.hint_lock:
            if not active.changes.maxlen:
                return
            active.write_serial += 1
            active.changes.append((before, after, path.name))
            active._mark_stale_locked(path.name, after)
            active.unverified_write = True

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
        self.local_overflow = 0

    def tracked_limit(self):
        with self.hint_lock:
            if self.warm_progress is None or self.warm_progress() is None:
                return 0
            return self.changes.maxlen

    def warm(self, generation):
        with self.hint_lock:
            progress = self.warm_progress() if self.warm_progress is not None else None
            return (progress is not None and progress.complete and generation is not None
                    and progress.generation[:2] == generation[:2] and not progress.verify_through)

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
        source, journal, writing = _publication_at(directory, scan_limit, progress.publication_cache)
        if source[0] is None or source[0][:2] != start[:2]:
            raise ProposalIndexUnavailable("SKILL_PROPOSAL_INDEX_CHANGED")
        start, stamp = source[:2]
        progress.snapshot, progress.publication_cache = source, (stamp, journal)
        local = self._changes(progress.generation, start, scan_limit)
        position, replay, gap = progress.journal_position, (), False
        pending_name = journal[2][-1] if journal and journal[3] else None
        if stamp != progress.journal_stamp:
            if journal is None:
                position, gap = None, True
            else:
                lineage, end, names, _ = journal
                first = end - len(names)
                if progress.generation is None:
                    position = (lineage, end)
                elif position is not None and position[0] == lineage and first <= position[1] <= end:
                    replay = names[position[1] - first:]
                else:
                    gap = first != 0 or position is not None
                    position, replay = (lineage, first), names
        # 一拍的实名叶和扫目录共用预算。预算为一时交替推进，读者不会因连续写入饿死。
        direct_limit = max(1, scan_limit - 1)
        if scan_limit == 1 and progress.verification_due:
            direct_limit = 0
        requested = dict.fromkeys(replay[:direct_limit])
        if pending_name and len(requested) < direct_limit:
            requested[pending_name] = None
        with self.hint_lock:
            stale = dict(islice(self.stale_names.items(), direct_limit))
        for name in stale:
            if len(requested) < direct_limit:
                requested[name] = None

        for name in requested:
            raise_if_cancelled()
            db.execute("UPDATE proposals SET signature=NULL WHERE name=?", (name,))
            _refresh(db, directory / name, read, progress.epoch)
        # 失效通知只在成功读取规范叶后消费；异常让连接池丢弃整个匿名投影，下一拍从规范源重建。
        with self.hint_lock:
            for name, token in stale.items():
                if name in requested and self.stale_names.get(name) is token:
                    del self.stale_names[name]
            pending_local = bool(self.stale_names)
            overflow = self.local_overflow
        if replay:
            processed = 0
            for name in replay:
                if name not in requested:
                    break
                processed += 1
            position = (position[0], position[1] + processed)
        else:
            processed = 0
        pending_journal = processed < len(replay)
        if progress.generation is not None and (
            gap or overflow != progress.local_overflow or local is None and not (replay or writing)
        ):
            # 完成一轮在缺口之后才启动的核验。已有续点照常走到底，后来的写也不把它拨回开头。
            progress.verify_through = progress.epoch + 1
        progress.local_overflow = overflow
        if not pending_journal:
            progress.journal_stamp = stamp
        progress.journal_position = position
        progress.generation = start
        budget = scan_limit - len(requested)
        progress.verification_due = bool(requested) and not budget
        if budget:
            if not progress.complete:
                progress.complete = self._sweep_slice(db, directory, read, budget, progress.epoch, progress.build)
            else:
                if progress.verification is None:
                    progress.epoch += 1
                    progress.verification = _Sweep()
                if self._sweep_slice(db, directory, read, budget, progress.epoch, progress.verification):
                    progress.verification = None
                    if progress.epoch >= progress.verify_through:
                        progress.verify_through = 0
        return progress.complete and not (progress.verify_through or pending_journal or pending_local
                                          or pending_name and pending_name not in requested)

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
                if complete:
                    progress = db.proposal_progress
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
                    digest = progress.key_digest if status is None else progress.status_digests.get(status, 0)
                    version = (*start[:2], format(digest, "064x"))
                    journal = progress.publication_cache[1]
                    pending_name = journal[2][-1] if journal and journal[3] else None
                    witness = _PageWitness(progress.snapshot, progress.journal_position, pending_name,
                                           version, rows, status, before, inclusive, limit, scan_limit)
        finally:
            self.lock.release()
        if not complete:
            raise ProposalIndexUnavailable("SKILL_PROPOSAL_INDEX_WARMING")
        witness.verify(directory, read)
        return rows, witness

    def _mark_stale_locked(self, name, generation):
        if name not in self.stale_names and len(self.stale_names) >= self.changes.maxlen:
            self.invalid_generation = generation
            self.local_overflow += 1
            self.stale_names.clear()
        self.stale_names[name] = object()

    def stale(self, name, generation):
        with self.hint_lock:
            if self.changes.maxlen:
                self._mark_stale_locked(name, generation)

    def invalidate(self, generation):
        with self.hint_lock:
            self.invalid_generation = generation


def proposal_source_stamp(directory):
    # singleflight 的跟随者也须在返回前核对已完成的写，包括目录时间未变、本机提示未落盘的情形。
    with _INDEX_LOCK:
        active = _ACTIVE.get(directory)
    if active is None:
        serial = 0
    else:
        with active.hint_lock:
            serial = active.write_serial
    return directory_generation(directory), proposal_changes_stamp(directory), serial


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
