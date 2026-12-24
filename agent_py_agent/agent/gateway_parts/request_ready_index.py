"""可重建的待派发索引。权威请求和领取资格仍在原队列文件。"""

from __future__ import annotations

import errno
import json
import logging
import math
import os
import sqlite3
import stat
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from itertools import islice
from pathlib import Path
from typing import Literal

from ..io.sqlite_connection import sqlite_error_details
from ..user_space import kept_files
from ._due_waker_index import register_ordered_waker
from .gateway_state_bounds import GATEWAY_RECORD_MAX_BYTES
from .loop_health import segment_stage
from .paths import GatewayPaths, gateway_paths_from_root
from .recovery_pending_index import (
    ProjectionReadUnavailableError,
    directory_page,
    private_projection_connection,
    projection_file_stamp,
    projection_key,
    projection_uses_wal,
)
from .request_active_index import (
    adopt_active_request,
    adopt_active_requests,
    register_active_intent,
    resolve_active_intent,
    wake_active_index,
    wake_active_index_after_failure,
)
from .request_ready_schema import (
    advance_backoff_migration,
    ready_backoff_state,
)
from .request_ready_schema import (
    has_backoff_extension as _has_backoff_extension,
)
from .request_ready_schema import (
    initialize_ready_index as _initialize,
)
from .request_ready_schema import (
    ready_index_database as _database,
)

_log = logging.getLogger(__name__)
_managed_writer_process = uuid.uuid4().hex
# 就绪请求索引的候选查询、队列补录及等待记录分页的单页条目上限。
_PAGE = 128
# 重排、认领搬运等尚待后台修复的文件名提示共用八页预算。
READY_HINT_LIMIT = _PAGE * 8
# 单次发表的候选条数上限，也限制进程内保留的延期观察。
_READY_WRITE_BATCH_ENTRIES = 16
# 读原件不持写锁，留出短 CAS、提交及发表后复核的时间。
_READY_PUBLISH_RESERVE_SECONDS = 0.005
_RETRYABLE = (OSError, ValueError, sqlite3.Error)
# S4-5d：本进程就绪索引留下脏行（确认失败、搬运没登记上）时的唤醒钩子，按待派发目录登记；维护车道空载退避时靠它立即醒来。
_DIRTY_WAKERS: dict[str, tuple[Callable[[], None], ...]] = {}
_DIRTY_WAKERS_LOCK = threading.Lock()
# R5-F04：跨重排浪潮合并就绪索引通知，避免每次重排逐行争抢 request-ready.sqlite3 写锁。
_COALESCED_LOCK = threading.Lock()
_COALESCED_NAMES: dict[str, dict[str, _ReadyHint]] = {}
_COALESCED_WAKE_PENDING: set[str] = set()
_COALESCE_SCOPE = threading.local()
# 只保留一次短批容量的越时观察。取出时仍要核对行快照、原件版本和当前终态。
_DEFERRED_OBSERVATIONS: OrderedDict[tuple[str, str], _DeferredObservation] = OrderedDict()
# 进程内已受管提交的待派发目录 (mtime_ns, 库核身份, 完整目录戳)、脏标记与已结清审计到期时间及库/目录身份，共用 _COALESCED_LOCK。
_INPROC_READY_MANAGED_MTIME: dict[str, tuple[int, tuple[int, int], str]] = {}
_INPROC_READY_DIRTY: set[str] = set()
_INPROC_READY_SETTLED_AUDIT: dict[str, tuple[float, tuple | None, str]] = {}
_INPROC_READY_ACTIVE_WRITERS: dict[str, int] = {}


@dataclass(frozen=True, eq=False)
class _ReadyHint:
    retry_publication: bool = False
    retry_admission: bool = False


@dataclass(frozen=True)
class _DeferredObservation:
    row: tuple | None
    stamp: str
    payload: dict | None


def _retain_deferred_observations(inbox: Path, observations: dict[str, _DeferredObservation]) -> None:
    if not observations:
        return
    with _COALESCED_LOCK:
        for name, observation in observations.items():
            key = (str(inbox), name)
            _DEFERRED_OBSERVATIONS[key] = observation
            _DEFERRED_OBSERVATIONS.move_to_end(key)
        while len(_DEFERRED_OBSERVATIONS) > _READY_WRITE_BATCH_ENTRIES:
            _DEFERRED_OBSERVATIONS.popitem(last=False)
    enqueue_coalesced_ready_names(inbox, tuple(observations), wake=False)


def _take_deferred_observation(inbox: Path, name: str, row: tuple | None, stamp: str) -> _DeferredObservation | None:
    with _COALESCED_LOCK:
        observation = _DEFERRED_OBSERVATIONS.pop((str(inbox), name), None)
    if observation is not None and observation.row == row and observation.stamp == stamp:
        return observation
    return None


def _has_ready_waker(inbox: Path) -> bool:
    key = str(Path(inbox))
    with _DIRTY_WAKERS_LOCK:
        return bool(_DIRTY_WAKERS.get(key))


def _coalesce_scopes() -> dict[str, list[object]]:
    scopes = getattr(_COALESCE_SCOPE, "scopes", None)
    if scopes is None:
        scopes = {}
        _COALESCE_SCOPE.scopes = scopes
    return scopes


def _in_coalesce_scope(inbox: Path) -> bool:
    return str(Path(inbox)) in _coalesce_scopes()


def _record_in_coalesce_scope(inbox: Path, name: str) -> bool:
    entry = _coalesce_scopes().get(str(Path(inbox)))
    if entry is None:
        return False
    pending = entry[1]
    if isinstance(pending, dict) and len(pending) < READY_HINT_LIMIT:
        pending[name] = None
    return True


# 函数用途: 登记一批待合并对账的重排文件名，整波只唤醒就绪索引维护车道一次。
def enqueue_coalesced_ready_names(inbox: Path, names: Sequence[str], *, wake: bool = True) -> bool:
    valid = {name: _ReadyHint() for name in names
             if isinstance(name, str) and name.endswith(".json") and _valid_leaf(name)}
    return _enqueue_ready_hints(inbox, valid, wake=wake)


def _enqueue_ready_hints(inbox: Path, hints: dict[str, _ReadyHint], *, wake: bool = False) -> bool:
    key = str(Path(inbox))
    should_wake = False
    with _COALESCED_LOCK:
        bucket = _COALESCED_NAMES.setdefault(key, {})
        for name, hint in hints.items():
            previous = bucket.get(name)
            if previous is not None:
                hint = _ReadyHint(hint.retry_publication or previous.retry_publication,
                                  hint.retry_admission or previous.retry_admission)
            if previous is not None or len(bucket) < READY_HINT_LIMIT:
                bucket[name] = hint
        if not bucket:
            _COALESCED_NAMES.pop(key, None)
            _COALESCED_WAKE_PENDING.discard(key)
        elif wake and key not in _COALESCED_WAKE_PENDING:
            _COALESCED_WAKE_PENDING.add(key)
            should_wake = True
    if should_wake:
        _wake_ready_dirty(inbox)
    return bool(hints)


# 函数用途: 窥视一批待合并对账的文件名（不提前移除，遵守 PAT-HITS-01 防失败丢件）。
def _peek_coalesced_ready_names(inbox: Path, *, limit: int = _PAGE) -> tuple[str, ...]:
    return tuple(_peek_ready_hints(inbox, limit=limit))


def _peek_ready_hints(inbox: Path, *, limit: int) -> dict[str, _ReadyHint]:
    key = str(Path(inbox))
    with _COALESCED_LOCK:
        return dict(islice(_COALESCED_NAMES.get(key, {}).items(), limit))


# 函数用途: 仅移除本片已提交的合并文件名，返回该目录是否仍有剩余待对账项。
def _ack_coalesced_ready_names(inbox: Path, hints: dict[str, _ReadyHint], acknowledged: set[str]) -> bool:
    key = str(Path(inbox))
    with _COALESCED_LOCK:
        bucket = _COALESCED_NAMES.get(key)
        if not bucket:
            _COALESCED_WAKE_PENDING.discard(key)
            return False
        for name, observed in hints.items():
            if bucket.get(name) is observed:
                del bucket[name]
                if name not in acknowledged:
                    # 忙的旧提示让出页首，后到提示按自己的版本继续保留。
                    bucket[name] = observed
        if not bucket:
            _COALESCED_NAMES.pop(key, None)
            _COALESCED_WAKE_PENDING.discard(key)
            return False
        return True


# 函数用途: 在同一恢复/重排批次内合并就绪索引通知，退出作用域时一次唤醒或切片对账。
@contextmanager
def coalesce_ready_notifications(inbox: Path):
    key = str(Path(inbox))
    scopes = _coalesce_scopes()
    entry = scopes.get(key)
    if entry is not None:
        entry[0] = int(entry[0]) + 1
        try:
            yield
        finally:
            entry[0] = int(entry[0]) - 1
        return
    collected: dict[str, None] = {}
    scopes[key] = [1, collected]
    try:
        yield
    finally:
        scopes.pop(key, None)
        if collected:
            names = tuple(collected)
            if _has_ready_waker(inbox):
                enqueue_coalesced_ready_names(inbox, names, wake=True)
            else:
                enqueue_coalesced_ready_names(inbox, names, wake=False)
                try:
                    reconcile_ready_slice(inbox)
                except _RETRYABLE:
                    _log.debug("Gateway coalesced ready reconciliation deferred for %s", inbox, exc_info=True)
                    _wake_ready_dirty(inbox)


# LLM: 钩子只能做常数时间、不抛异常的事（如 Event.set）；目录按调用方给的路径字面比较，与写者拼写不同时不唤醒，
#   由派发侧目录戳唤醒与车道空载封顶兜底。
# 函数用途: 登记一个本进程就绪索引脏行的唤醒钩子，返回注销函数（可重复调用）。
def register_ready_dirty_waker(inbox: Path, waker: Callable[[], None]) -> Callable[[], None]:
    key = str(Path(inbox))
    base_unregister = register_ordered_waker(_DIRTY_WAKERS_LOCK, _DIRTY_WAKERS, key, waker)

    def _unregister() -> None:
        base_unregister()
        with _DIRTY_WAKERS_LOCK:
            still_active = bool(_DIRTY_WAKERS.get(key))
        if not still_active:
            with _COALESCED_LOCK:
                _INPROC_READY_MANAGED_MTIME.pop(key, None)
                _INPROC_READY_SETTLED_AUDIT.pop(key, None)
                _INPROC_READY_DIRTY.discard(key)
                _INPROC_READY_ACTIVE_WRITERS.pop(key, None)

    return _unregister


# 函数用途: 唤醒登记在该待派发目录上的就绪索引维护车道（没有登记时什么也不做）。
def _ready_db_file_identity(db_path: Path) -> tuple | None:
    try:
        info = db_path.stat()
    # absent: 库读不到就没有身份，调用方不走快速路径，照旧完整核对
    except OSError:
        return None
    if db_path.with_name(f"{db_path.name}.recovery-intent.json").exists():
        return None
    try:
        wal = db_path.with_name(f"{db_path.name}-wal").stat()
        wal_id = (wal.st_dev, wal.st_ino, wal.st_mtime_ns, wal.st_size)
    # absent: 没有 -wal 是正常状态，身份里记成 None
    except OSError:
        wal_id = None
    return (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size, wal_id)


def _ready_db_core_id(db_path: Path) -> tuple[int, int] | None:
    try:
        info = db_path.stat()
    # absent: 库读不到就没有身份，无法建立受管链
    except OSError:
        return None
    return (info.st_dev, info.st_ino)


def _note_inbox_managed_mtime(
    inbox: Path,
    before: tuple[str, str] | None,
    after: tuple[str, str] | None,
) -> None:
    key = str(inbox)
    if not before or not after or before[1] != after[1]:
        with _COALESCED_LOCK:
            _INPROC_READY_MANAGED_MTIME.pop(key, None)
            _INPROC_READY_SETTLED_AUDIT.pop(key, None)
        return
    before_parts = before[0].split(":")
    after_parts = after[0].split(":")
    if len(before_parts) < 3 or len(after_parts) < 3 or before_parts[:2] != after_parts[:2]:
        with _COALESCED_LOCK:
            _INPROC_READY_MANAGED_MTIME.pop(key, None)
            _INPROC_READY_SETTLED_AUDIT.pop(key, None)
        return
    db_core_id = _ready_db_core_id(_database(inbox))
    if db_core_id is None:
        with _COALESCED_LOCK:
            _INPROC_READY_MANAGED_MTIME.pop(key, None)
            _INPROC_READY_SETTLED_AUDIT.pop(key, None)
        return
    with _COALESCED_LOCK:
        managed = _INPROC_READY_MANAGED_MTIME.get(key)
        settled = _INPROC_READY_SETTLED_AUDIT.get(key)
        continuous = (
            (managed is not None and managed[1] == db_core_id and managed[2] == before[0])
            or (settled is not None and settled[1] is not None and settled[1][:2] == db_core_id and settled[2] == before[0])
        )
        if continuous:
            _INPROC_READY_MANAGED_MTIME[key] = (int(after_parts[2]), db_core_id, after[0])
            _INPROC_READY_SETTLED_AUDIT.pop(key, None)
        else:
            _INPROC_READY_MANAGED_MTIME.pop(key, None)
            _INPROC_READY_SETTLED_AUDIT.pop(key, None)


def note_external_inbox_change(inbox: Path) -> None:
    key = str(inbox)
    with _COALESCED_LOCK:
        _INPROC_READY_MANAGED_MTIME.pop(key, None)
        _INPROC_READY_SETTLED_AUDIT.pop(key, None)


def is_inbox_writer_active(inbox: Path) -> bool:
    with _COALESCED_LOCK:
        return _INPROC_READY_ACTIVE_WRITERS.get(str(inbox), 0) > 0


def _enter_inbox_writer(inbox: Path) -> None:
    key = str(inbox)
    with _COALESCED_LOCK:
        _INPROC_READY_ACTIVE_WRITERS[key] = _INPROC_READY_ACTIVE_WRITERS.get(key, 0) + 1


def _exit_inbox_writer(inbox: Path) -> None:
    key = str(inbox)
    with _COALESCED_LOCK:
        count = _INPROC_READY_ACTIVE_WRITERS.get(key, 0) - 1
        if count <= 0:
            _INPROC_READY_ACTIVE_WRITERS.pop(key, None)
        else:
            _INPROC_READY_ACTIVE_WRITERS[key] = count


def is_inbox_managed_clean(inbox: Path, mtime_ns: int | None) -> bool:
    if mtime_ns is None:
        return False
    key = str(inbox)
    with _COALESCED_LOCK:
        managed = _INPROC_READY_MANAGED_MTIME.get(key)
        return (
            managed is not None
            and managed[0] == mtime_ns
            and key not in _INPROC_READY_DIRTY
            and not _COALESCED_NAMES.get(key)
        )


def _wake_ready_dirty(inbox: Path) -> None:
    key = str(inbox)
    with _COALESCED_LOCK:
        _INPROC_READY_DIRTY.add(key)
        _INPROC_READY_MANAGED_MTIME.pop(key, None)
        _INPROC_READY_SETTLED_AUDIT.pop(key, None)
    for waker in _DIRTY_WAKERS.get(key, ()):
        waker()


def _inbox_stamp(inbox: Path) -> str:
    info = inbox.lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError(f"invalid Gateway pending directory: {inbox}")
    return f"{info.st_dev}:{info.st_ino}:{info.st_mtime_ns}:{info.st_ctime_ns}"


def _ready_requeue_witness(inbox: Path) -> Path:
    return inbox.with_name("processing") / ".request-ready.requeue"


class _PendingDirectorySample(tuple[str, str]):
    earliest: int
    latest: int

    def __new__(cls, stamp: str, witness: str, earliest: int, latest: int):
        sample = super().__new__(cls, (stamp, witness))
        sample.earliest, sample.latest = earliest, latest
        return sample


def pending_ready_directory_stamp(path: Path) -> _PendingDirectorySample | None:
    """在创建原请求的锁文件之前取得已管理写入的起点。"""
    if path.suffix == ".json" and path.parent.name == "pending" and path.parent.parent.name == "requests":
        if kept_files.active_dir(path.parent) is not None:
            return None
        return _pending_ready_directory_stamp(path.parent)
    return None


def _pending_ready_directory_stamp(inbox: Path) -> _PendingDirectorySample | None:
    from .io import try_locked_file_transition

    try:
        witness = _ready_requeue_witness(inbox)
        processing = tuple(_inbox_stamp(witness.parent).split(":", 2)[:2])
        lock = witness.with_name(witness.name + ".lock")
        with try_locked_file_transition(witness, create=False) as acquired:
            generation = projection_file_stamp(witness)
            if generation == "invalid" or (
                not acquired and (generation != "missing" or projection_file_stamp(lock) != "missing")
            ):
                return None
            earliest = time.monotonic_ns()
            stamp = _inbox_stamp(inbox)
            latest = time.monotonic_ns()
            if processing == tuple(_inbox_stamp(witness.parent).split(":", 2)[:2]):
                return _PendingDirectorySample(stamp, ":".join((*processing, generation)), earliest, latest)
    except (OSError, ValueError):
        return None
    return None


@dataclass(frozen=True)
class _ManagedDirectoryChain:
    head: str = ""
    origin: str = ""
    expires: float = 0.0
    process: str = ""
    process_start: int = 0
    process_end: int = 0
    witness: str = ""


def _managed_directory_chains(db: sqlite3.Connection) -> tuple[_ManagedDirectoryChain, ...]:
    row = db.execute("SELECT stamp, expires_at FROM ready_managed_coverage WHERE id=1").fetchone()
    if row is None:
        return ()
    head, delimiter, encoded = row[0].partition("|")
    if not delimiter:
        return (_ManagedDirectoryChain(head, head, row[1]),)
    if len(encoded) > 2048:
        return ()
    try:
        spans = json.loads(encoded)
        if not isinstance(spans, list) or not 1 <= len(spans) <= 2:
            return ()
        chains = tuple(_ManagedDirectoryChain(*span) for span in spans)
        if chains[0].head != head or chains[0].expires != row[1]:
            return ()
        if not all(isinstance(chain.head, str) and isinstance(chain.origin, str)
                   and isinstance(chain.process, str) and isinstance(chain.witness, str)
                   and isinstance(chain.expires, (float, int)) and type(chain.process_start) is int
                   and type(chain.process_end) is int and 0 <= chain.process_start <= chain.process_end
                   for chain in chains):
            return ()
    except (TypeError, ValueError):
        return ()
    return chains


def _same_managed_clock(left: _ManagedDirectoryChain, right: _ManagedDirectoryChain) -> bool:
    return (bool(left.process) and left.process == right.process and left.witness == right.witness
            and left.head.split(":", 2)[:2] == right.head.split(":", 2)[:2])


def _join_managed_chains(left: _ManagedDirectoryChain, right: _ManagedDirectoryChain) -> _ManagedDirectoryChain | None:
    expires = max(left.expires, right.expires)
    if _same_managed_clock(left, right):
        first, second = sorted((left, right), key=lambda span: span.process_start)
        if first.process_end >= second.process_start:
            last = max((first, second), key=lambda span: span.process_end)
            return _ManagedDirectoryChain(last.head, first.origin, expires, last.process, first.process_start,
                                          last.process_end, last.witness)
    if left.head == right.origin and (not left.witness or left.witness == right.witness):
        return _ManagedDirectoryChain(right.head, left.origin, expires, right.process, right.process_start,
                                      right.process_end, right.witness)
    return None


def _advance_managed_directory_stamp(
    db: sqlite3.Connection, before: tuple[str, str] | None, after: tuple[str, str] | None,
) -> None:
    # 审计截止限制快速放行。过期链只证明目录变化由规范写者连接，仍须实际扫描到 EOF。
    if before is None or after is None:
        return
    start, witness_before = before
    end, witness_after = after
    if (start != end and start.split(":", 2)[:2] == end.split(":", 2)[:2]
            and witness_before == witness_after):
        process, process_start, process_end = "", 0, 0
        if isinstance(before, _PendingDirectorySample) and isinstance(after, _PendingDirectorySample):
            process = f"{os.getpid()}:{_managed_writer_process}"
            process_start, process_end = before.latest, after.earliest
        baseline = db.execute("""SELECT audit.next_at FROM sweep JOIN audit USING(id)
                                WHERE sweep.id=1 AND sweep.complete=1 AND sweep.stamp=?""", (start,)).fetchone()
        span = _ManagedDirectoryChain(end, start, baseline[0] if baseline is not None else 0.0,
                                      process, process_start, process_end, witness_after)
        remaining = []
        # 逆序确认时保留一个断点前的区间；后来的规范写入可补足断点，未补足前不能跨越。
        for prior in _managed_directory_chains(db):
            joined = _join_managed_chains(prior, span) or _join_managed_chains(span, prior)
            if joined is None:
                remaining.append(prior)
            else:
                span = joined
        if remaining and _same_managed_clock(remaining[0], span) and remaining[0].process_end > span.process_end:
            span, remaining[0] = remaining[0], span
        spans = [span, *remaining[:1]]
        encoded = json.dumps([[item.head, item.origin, item.expires, item.process, item.process_start,
                               item.process_end, item.witness] for item in spans], separators=(",", ":"))
        db.execute("""INSERT INTO ready_managed_coverage(id, stamp, expires_at) VALUES(1, ?, ?)
                      ON CONFLICT(id) DO UPDATE SET stamp=excluded.stamp, expires_at=excluded.expires_at""",
                   (f"{span.head}|{encoded}", span.expires))


def _ready_scan_start(inbox: Path, stamp: str, deadline: float | None, *, chains=None) -> str:
    sample = _pending_ready_directory_stamp(inbox)
    if sample is None or sample[0] != stamp:
        return stamp
    origin = stamp
    if chains is not None:
        for chain in chains:
            if chain.head == stamp:
                origin = chain.origin
                break
        return f"{stamp}|{sample[1]}|{origin}"
    try:
        with private_projection_connection(_database(inbox), blocking=False, read_only=True, deadline=deadline) as db:
            for chain in _managed_directory_chains(db):
                if chain.head == stamp:
                    origin = chain.origin
                    break
    except _RETRYABLE:
        origin = stamp
    return f"{stamp}|{sample[1]}|{origin}"


def _matches_pending_sample(inbox: Path, latest: str, witness: str) -> bool:
    return _pending_ready_directory_stamp(inbox) == (latest, witness)


def _managed_scan_covered(db: sqlite3.Connection, inbox: Path, scan: str, latest: str) -> bool:
    start, _, proof = scan.partition("|")
    witness, _, origin = proof.partition("|")
    if not witness or start.split(":", 2)[:2] != latest.split(":", 2)[:2]:
        return False
    return (any(chain.head == latest and chain.origin in (start, origin) for chain in _managed_directory_chains(db))
            and db.execute("SELECT NOT EXISTS (SELECT 1 FROM requests WHERE dirty=1)").fetchone() == (1,)
            and _matches_pending_sample(inbox, latest, witness))


def _move_requeue_with_witness(source: Path, target: Path) -> None:
    from ..common.json_io import (
        shared_json_file_lock,
        write_private_json_file_atomic_no_newline_unlocked,
    )
    from ..concurrency.lock_order import LockLevel
    from .io import _armed_request_deadline, _effective_request_lock_deadline

    # 合并重排保留零逐行 SQLite 写入。跨进程写者只能在重排见证版本不变时延续覆盖。
    witness = _ready_requeue_witness(target.parent)
    armed = _armed_request_deadline()
    deadline = _effective_request_lock_deadline(armed) if armed is not None else None
    with shared_json_file_lock(witness, category=LockLevel.SQLITE, deadline_s=deadline):
        write_private_json_file_atomic_no_newline_unlocked(
            witness, {"generation": uuid.uuid4().hex}, deadline=deadline, replace_once=True,
        )
        source.replace(target)


def _number(value: object) -> float:
    try:
        number = float(value or 0)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return 0.0 if math.isnan(number) else number


def _owner_lane(db: sqlite3.Connection, name: str) -> tuple[str, int] | None:
    return db.execute("SELECT owner, rank FROM requests WHERE name=?", (name,)).fetchone()


@dataclass
class _ReadyBatch:
    lanes: set = field(default_factory=set)
    adopted: list = field(default_factory=list)


def _refresh_owner_heads(
    db: sqlite3.Connection,
    lanes: Sequence[tuple[str, int] | None],
    *,
    batch=None,
) -> None:
    if batch is not None:
        batch.lanes.update(lanes)
        return
    for lane in dict.fromkeys(lanes):
        if lane is None or not lane[0]:
            continue
        head = db.execute("""SELECT name, due, queued FROM requests WHERE dirty=0 AND owner=? AND rank=?
                           ORDER BY due, queued, name LIMIT 1""", lane).fetchone()
        if head is None:
            db.execute("DELETE FROM owner_heads WHERE owner=? AND rank=?", lane)
        else:
            db.execute("""INSERT INTO owner_heads VALUES(?,?,?,?,?)
                       ON CONFLICT(owner,rank) DO UPDATE SET name=excluded.name,due=excluded.due,queued=excluded.queued""",
                       (*lane, *head))


def _forget(db: sqlite3.Connection, name: str, revision: str, *, batch=None) -> bool:
    previous = _owner_lane(db, name)
    deleted = db.execute("DELETE FROM requests WHERE name=? AND revision=?", (name, revision))
    if deleted.rowcount:
        _refresh_owner_heads(db, (previous,), batch=batch)
    return bool(deleted.rowcount)


# 函数用途: 从待派发请求正文提取供应商退避线路与期限事实（已取消或非规范标记一律返回空，绝不阻断停止）。
def payload_provider_backoff_fields(payload: dict) -> tuple[str, int, int, float]:
    if not isinstance(payload, dict) or payload.get("cancel_requested") is True:
        return "", 0, 0, 0.0
    marker = payload.get("active_turn_recovery")
    if (not isinstance(marker, dict)
            or marker.get("schema_version") != "gateway_active_turn_recovery.v1"
            or marker.get("request_id") != payload.get("id")):
        return "", 0, 0, 0.0
    raw_key = marker.get("provider_backoff_key")
    backoff_key = raw_key if isinstance(raw_key, str) and len(raw_key) <= 128 else ""
    raw_gen = marker.get("provider_backoff_generation")
    backoff_gen = raw_gen if type(raw_gen) is int and raw_gen > 0 else 0
    backoff_deferred = 1 if marker.get("provider_admission_deferred") is True else 0
    retry_deadline = _number(marker.get("provider_retry_deadline_at"))
    if not math.isfinite(retry_deadline) or retry_deadline < 0:
        retry_deadline = 0.0
    return backoff_key, backoff_gen, backoff_deferred, retry_deadline


def _history_dependency_waiting(payload: dict) -> bool:
    from .recovery import history_preparation_waiting

    return payload.get("cancel_requested") is not True and history_preparation_waiting(payload)


def _ready_order(path: Path, payload: dict, stamp: str) -> tuple[int, float, str]:
    from .recovery import GATEWAY_SAFE_RESTART_CAUSE

    is_recovery = str(payload.get("priority") or "").strip().lower() == "recovery" or bool(payload.get("requeued_at"))
    marker = payload.get("active_turn_recovery")
    planned = isinstance(marker, dict) and marker.get("cause") == GATEWAY_SAFE_RESTART_CAUSE
    rank = (0 if planned else 2) if is_recovery else 1
    queued = next((value for key in ("created_at", "submitted_at", "requeued_at")
                   if (value := _number(payload.get(key)))), 0.0)
    if not queued and stamp not in {"missing", "invalid"}:
        queued = int(stamp.split(":")[3]) / 1e9
    return rank, queued, path.name


def _ready_conversation_pin(path: Path, payload: dict, conversation: str) -> ReadyConversationPin | None:
    from .request_worker import (
        _pending_admission_attempt_id,
        gateway_conversation_execution_identity,
    )

    if not conversation:
        return None
    binding = payload.get("conversation_claim")
    claimed = (isinstance(binding, dict) and binding.get("schema_version") == "gateway_conversation_claim.v1"
               and binding.get("request_id") == path.stem and binding.get("task_id") == f"gateway:{path.stem}")
    if not claimed and not (payload.get("id") == path.stem and _pending_admission_attempt_id(payload)):
        return None
    identity = gateway_conversation_execution_identity(payload)
    return ReadyConversationPin(
        conversation, path.stem, str(binding.get("thread_id") or "") if claimed else "",
        str(identity["execution_attempt_id"]), int(identity["lease_epoch"]),
    )


def _ready_due(payload: dict, stamp: str, *, terminal: bool):
    history_wait = not terminal and _history_dependency_waiting(payload)
    if stamp == "invalid" or history_wait:
        return math.inf, history_wait, ("", 0, 0, 0.0)
    if terminal or payload.get("cancel_requested") is True:
        return 0.0, False, ("", 0, 0, 0.0)
    due = _number(payload.get("not_before_at"))
    backoff = payload_provider_backoff_fields(payload)
    if backoff[3] > 0:
        due = min(due, backoff[3])
    return due, False, backoff


def _publish(db: sqlite3.Connection, path: Path, payload: dict, revision: str, stamp: str, *, terminal: bool, batch=None) -> float | None:
    """按原件代次发表就绪行及 owner 成员，返回到期时间。"""
    from .inbox_fairness import gateway_inbox_owner
    from .request_worker import request_conversation_key

    rank, queued, _ = _ready_order(path, payload, stamp)
    due, history_wait, backoff = _ready_due(payload, stamp, terminal=terminal)
    backoff_key, backoff_generation, backoff_deferred, retry_deadline = backoff
    conversation = request_conversation_key(payload)
    pin = _ready_conversation_pin(path, payload, conversation)
    owner = json.dumps(gateway_inbox_owner(payload), ensure_ascii=False, separators=(",", ":"))
    previous = _owner_lane(db, path.name)
    updated = db.execute("""UPDATE requests SET stamp=?, due=?, rank=?, queued=?, conversation=?, pin=?,
                    pin_thread=?, pin_attempt=?, pin_epoch=?, owner=?, history_wait=?,
                    backoff_key=?, backoff_generation=?, backoff_deferred=?, retry_deadline=?,
                    backoff_revision=?, dirty=0
                    WHERE name=? AND revision=?""",
               (stamp, due, rank, queued, conversation, pin is not None, pin.thread_id if pin else "",
                pin.execution_attempt_id if pin else "", str(pin.lease_epoch) if pin else "0",
                owner, history_wait, backoff_key, backoff_generation, backoff_deferred, retry_deadline,
                revision, path.name, revision))
    if updated.rowcount:
        _refresh_owner_heads(db, (previous, (owner, rank)), batch=batch)
        if batch is None:
            adopt_active_request(db, path, payload)
        else:
            batch.adopted.append((path, payload))
        return due
    return None


def _defer_changed_sources(inbox: Path, applied: dict, *, deadline=None,
                           budget: _ReadyDeadline | None = None) -> set[str]:
    # 领取方始终独立核原件。外部直接投递者可不经 SQLite，二次锁外核对将变动叶留给下一拍。
    stale = set()
    for name, (_revision, observed_stamp, terminal) in applied.items():
        if budget is not None:
            budget.check()
        if (projection_file_stamp(inbox / name) != observed_stamp
                or (terminal is not None and
                    (projection_file_stamp(inbox.parent / "terminal" / name) != "missing") != terminal)):
            stale.add(name)
    if stale:
        if budget is not None:
            budget.check("validation_write")
        with private_projection_connection(_database(inbox), blocking=False, deadline=deadline) as db:
            lanes = set()
            for name in stale:
                if budget is not None:
                    budget.check()
                revision, observed_stamp, _terminal = applied[name]
                if observed_stamp == "missing":
                    db.execute("INSERT OR IGNORE INTO requests(name,revision) VALUES(?,?)", (name, uuid.uuid4().hex))
                else:
                    lane = _owner_lane(db, name)
                    if db.execute("""UPDATE requests SET dirty=1 WHERE name=? AND revision=? AND stamp=?""",
                                  (name, revision, observed_stamp)).rowcount:
                        lanes.add(lane)
            _refresh_owner_heads(db, tuple(lanes))
    return stale


def _register_pending_change(db: sqlite3.Connection, path: Path, revision: str,
                             *, observe_readiness: bool = False):
    _initialize(db)
    previous_readiness = None
    if observe_readiness:
        previous = db.execute(
            "SELECT owner, rank, due, dirty FROM requests WHERE name=?", (path.name,),
        ).fetchone()
        if previous is not None:
            previous_readiness, previous = previous[2:], previous[:2]
    else:
        previous = _owner_lane(db, path.name)
    db.execute("""INSERT INTO requests(name, revision) VALUES(?, ?)
        ON CONFLICT(name) DO UPDATE SET dirty=1, revision=excluded.revision""", (path.name, revision))
    _refresh_owner_heads(db, (previous,))
    return previous_readiness


# LLM: S4-5d：确认失败时脏行对派发不可见，除原持久脏登记补偿外立即唤醒本进程就绪索引维护车道；其余语义不变。
#   T4-01：原写入本身抛错时脏行同样已提交、同样不可见，也立即唤醒，再原样上抛。
#   S5-1：带正文的 pending 写在同一登记事务里推进 owner 分片的规范提交前沿（登记失败原写入不进行），
#   在同一确认事务里应用（并入成员、推进已应用前沿）；确认失败时意图留下，另唤醒活动索引后台重建。
# 函数用途: 先登记变更，再执行原写入，写入后确认就绪索引并在转为就绪时通知派发。
@contextmanager
def pending_ready_change(path: Path, payload: dict | None, *, blocking: bool = True,
                         deadline: float | None = None, after_ready=None,
                         directory_before: tuple[str, str] | None = None):
    """先登记变更，再执行原写入。异常或进程退出留下可恢复的登记。"""
    if path.suffix != ".json" or path.parent.parent.name != "requests" or path.parent.name not in {"pending", "terminal"}:
        yield
        return
    if kept_files.active_ref(path) is not None:
        observe_readiness = after_ready is not None and payload is not None and path.parent.name == "pending"
        previous_due = None
        if observe_readiness:
            existing = kept_files.read_with_stat(path)
            if existing is not None:
                try:
                    prev_payload = json.loads(existing[0])
                except (ValueError, UnicodeDecodeError):  # keep: malformed previous payload treated as not ready
                    prev_payload = None
                if isinstance(prev_payload, dict):
                    prev_terminal = kept_files.exists(path.parent.parent / "terminal" / path.name)
                    previous_due, _, _ = _ready_due(prev_payload, "kept", terminal=prev_terminal)
        yield
        if observe_readiness:
            now = time.time()
            terminal_present = kept_files.exists(path.parent.parent / "terminal" / path.name)
            published_due, _, _ = _ready_due(payload, "kept", terminal=terminal_present)
            previously_ready = previous_due is not None and previous_due <= now
            if not previously_ready and published_due <= now:
                from .request_event_hub import notify_dispatch_ready

                root = path.parents[2]
                after_ready(kept_files.after_commit, root, lambda: notify_dispatch_ready(root))
        return
    terminal = path.parent.name == "terminal"
    if terminal:
        path = path.parent.with_name("pending") / path.name
        payload = None
        if not path.exists():
            yield
            return
    elif directory_before is None:
        directory_before = pending_ready_directory_stamp(path)
    # 原写入者在释放规范 JSON 锁后通知。仅从不可见或退避状态转为就绪才需要唤醒。
    observe_readiness = after_ready is not None and payload is not None
    db_path = _database(path.parent)
    revision = uuid.uuid4().hex
    try:
        with private_projection_connection(db_path, blocking=blocking and not terminal, deadline=deadline) as db:
            previous_readiness = _register_pending_change(
                db, path, revision, observe_readiness=observe_readiness,
            )
            intent = register_active_intent(db, path, payload) if payload is not None else None
    except _RETRYABLE:
        if not terminal:
            raise
        # 原终态的可靠写前登记由 P0 处理；派发提示失败不能阻止原终态提交。
        yield
        return
    _enter_inbox_writer(path.parent)
    try:
        try:
            yield
        except BaseException:
            _wake_ready_dirty(path.parent)
            raise
        # 原 canonical 结果已经提交。确认失败由持久 dirty 登记负责补偿。
        try:
            published_due = None
            stamp = projection_file_stamp(path)
            directory_after = pending_ready_directory_stamp(path)
            terminal_present = (projection_file_stamp(path.parent.parent / "terminal" / path.name) != "missing"
                                if payload is not None and stamp != "missing" else None)
            with private_projection_connection(db_path, blocking=blocking, deadline=deadline) as db:
                if intent is not None:
                    resolve_active_intent(db, path, intent, payload)
                if stamp == "missing":
                    _forget(db, path.name, revision)
                    _advance_managed_directory_stamp(db, directory_before, directory_after)
                elif payload is not None:
                    db.execute("INSERT OR IGNORE INTO requests(name, revision) VALUES(?,?)", (path.name, revision))
                    published_due = _publish(db, path, payload, revision, stamp, terminal=bool(terminal_present))
                    if published_due is not None:
                        _advance_managed_directory_stamp(db, directory_before, directory_after)
            if _defer_changed_sources(path.parent, {path.name: (revision, stamp, terminal_present)}, deadline=deadline):
                published_due = None
                _wake_ready_dirty(path.parent)
            elif stamp == "missing" or published_due is not None:
                _note_inbox_managed_mtime(path.parent, directory_before, directory_after)
        except _RETRYABLE:
            _log.debug("Gateway pending ready confirmation deferred for %s", path.name, exc_info=True)
            # 原件已经提交，保留精确名字并在原锁释放后同时唤醒派发器。
            enqueue_coalesced_ready_names(path.parent, (path.name,), wake=True)
            if observe_readiness:
                from .request_event_hub import notify_dispatch_ready

                after_ready(notify_dispatch_ready, path.parents[2])
            if intent is not None:
                wake_active_index(path.parent)
        else:
            now = time.time()
            previously_ready = previous_readiness is not None and not previous_readiness[1] and previous_readiness[0] <= now
            if observe_readiness and not previously_ready and published_due is not None and published_due <= now:
                from .request_event_hub import notify_dispatch_ready

                after_ready(notify_dispatch_ready, path.parents[2])
    finally:
        _exit_inbox_writer(path.parent)


# LLM: S4-5d：登记失败时原样搬运，随后唤醒就绪索引维护车道补偿；登记已提交而搬运失败仍上抛，不重试搬运。
#   T4-01：登记已提交而搬运没完成（任何异常）时，请求仍在待派发目录里、它的索引行却是脏的（对派发不可见），只有维护
#   车道能补：上抛之前立即唤醒它。搬运已完成后的异常不唤醒（请求已离开待派发目录，脏行隐藏它正是对的）。
# 函数用途: 认领搬运 pending→processing：先提交脏行，再在投影写锁内 rename。
def _move_claimed_pending_request(source: Path, target: Path, payload: dict | None = None) -> bool:
    """提交脏行后只持原投影写锁完成 rename，防止维护方重新发布旧正文。

    返回 False 表示投影锁忙、索引留给维护车道补登（陈旧行），派发窗口据此收缩。"""
    if kept_files.active_ref(source) is not None:
        kept_files.move(source, target, durable=False)
        return True
    from .io import release_moved_lock_sidecar

    committed = moved = False
    revision = uuid.uuid4().hex
    directory_before = pending_ready_directory_stamp(source)
    directory_after = None
    _enter_inbox_writer(source.parent)
    try:
        with private_projection_connection(_database(source.parent), blocking=False) as db:
            _register_pending_change(db, source, revision)
            if payload is not None:
                adopt_active_request(db, source, payload)
            db.commit()
            committed = True
            source.replace(target)
            moved = True
            release_moved_lock_sidecar(source)
            _forget(db, source.name, revision)
            directory_after = pending_ready_directory_stamp(source)
            _advance_managed_directory_stamp(db, directory_before, directory_after)
    except _RETRYABLE:
        if moved:
            _wake_ready_dirty(source.parent)
            return False
        if committed:
            raise  # 规范 rename 失败沿原调用方恢复，不能重试搬运。
        _log.debug("Gateway pending move deferred ready indexing for %s", source.name, exc_info=True)
        source.replace(target)
        _wake_ready_dirty(source.parent)
        if payload is not None:
            wake_active_index_after_failure(source.parent)
        return False
    finally:
        if committed and not moved:
            _wake_ready_dirty(source.parent)
        elif directory_after is not None:
            _note_inbox_managed_mtime(source.parent, directory_before, directory_after)
        _exit_inbox_writer(source.parent)
    return True


# LLM: 磁盘满时见证文件和索引都写不下，改名却不需要空间；目录代次变了，维护车道会把这个名字重新登记。只给领取没写成、正文仍是
#   原样的请求用。
# 函数用途: 领取失败后不留登记地把请求放回排队目录。
def put_back_unclaimed_request(processing: Path, pending: Path) -> None:
    if kept_files.active_ref(processing) is not None:
        kept_files.move(processing, pending, durable=False)
        return
    processing.replace(pending)
    _wake_ready_dirty(pending.parent)


# LLM: S4-5d：登记失败时搬运照常进行，搬运后唤醒就绪索引维护车道补偿；认领搬运走专用路径。
#   R5-F04：processing→pending 的重排在开启合并（coalesce=True）且处于合并批或后台维护车道运行中时，
#   只做规范 rename 并入队合并通知，不逐行争抢 request-ready.sqlite3 写锁（active_members 成员在原入队时已登记）。
# 函数用途: 搬运一个待派发请求并登记就绪索引变化，重排队时记公平性。
def move_pending_request(
    source: Path,
    target: Path,
    payload: dict | None = None,
    *,
    coalesce: bool = False,
    inbox_paths: GatewayPaths | None = None,
) -> bool | None:
    if (source.suffix == ".json" and source.parent.name == "pending"
            and source.parent.parent.name == "requests"
            and target == source.parent.with_name("processing") / source.name):
        # 认领搬运把“索引已同步登记”与否交回调用方；其余搬运不返回结果。
        return _move_claimed_pending_request(source, target, payload)
    is_requeue = (
        target.suffix == ".json"
        and target.parent.name == "pending"
        and target.parent.parent.name == "requests"
        and source.parent == target.parent.with_name("processing")
    )
    if kept_files.active_ref(source) is not None or kept_files.active_ref(target) is not None:
        kept_files.move(source, target, durable=False)
        if payload is not None and payload.get("id") == target.stem and is_requeue:
            from .inbox_fairness import track_gateway_inbox_requeue

            root = target.parents[2]
            policy = inbox_paths.inbox_policy if inbox_paths is not None and inbox_paths.root == root else None
            track_gateway_inbox_requeue(gateway_paths_from_root(root, inbox_policy=policy), payload)
        return None
    if coalesce and is_requeue and (_in_coalesce_scope(target.parent) or _has_ready_waker(target.parent)):
        _move_requeue_with_witness(source, target)
        if not _record_in_coalesce_scope(target.parent, target.name):
            enqueue_coalesced_ready_names(target.parent, (target.name,), wake=True)
    else:
        path = target if target.parent.name == "pending" else source
        deferred = False
        with ExitStack() as recorded:
            try:
                recorded.enter_context(pending_ready_change(path, payload if path == target else None, blocking=False))
            except _RETRYABLE:
                deferred = True
                _log.debug("Gateway pending move deferred ready indexing for %s", path.name, exc_info=True)
            # 规范移动仍由原 T/claim 驱动；目录代次让未登记的移动可被重新发现。
            if is_requeue:
                _move_requeue_with_witness(source, target)
            else:
                source.replace(target)
        if deferred:
            _wake_ready_dirty(path.parent)
    if payload is not None and payload.get("id") == target.stem and is_requeue:
        from .inbox_fairness import track_gateway_inbox_requeue

        root = target.parents[2]
        policy = inbox_paths.inbox_policy if inbox_paths is not None and inbox_paths.root == root else None
        track_gateway_inbox_requeue(gateway_paths_from_root(root, inbox_policy=policy), payload)


def _observe(inbox: Path, path: Path, stamp: str, *, deadline: float | None = None) -> tuple[str, dict] | None:
    """复用调用方刚取得的读前版本，完整校验读后版本。"""
    from .io import read_json_snapshot

    if stamp in {"invalid", "missing"}:
        return stamp, {}
    report = read_json_snapshot(
        path, context="gateway.ready.snapshot", trusted_root=inbox.parent.parent, deadline=deadline,
    )
    if projection_file_stamp(path) != stamp or report.lock_busy or report.transient:
        return None
    return stamp, report.payload


def _valid_leaf(name: str) -> bool:
    try:
        projection_key(name)
    except ValueError:
        return False
    return True


@dataclass(frozen=True)
class ReadyReconcileDeferral:
    """供维护车道在释放锁后安排下一次尝试的结构化证据。"""

    phase: str
    reason: Literal["contention", "deadline"]
    sqlite_errorcode: int | None = None


class _ReadyDeadlineExpired(BlockingIOError):
    pass


@dataclass
class _ReadyDeadline:
    deadline: float | None
    phase: str = "snapshot"
    interrupted: bool = False
    observations: dict[str, _DeferredObservation] = field(default_factory=dict)

    def expired(self) -> bool:
        return self.deadline is not None and time.monotonic() >= self.deadline

    def check(self, phase: str | None = None) -> None:
        if phase is not None:
            self.phase = phase
        if self.expired():
            raise _ReadyDeadlineExpired

    @contextmanager
    def sql(self, db: sqlite3.Connection):
        if self.deadline is None:
            yield
            return

        def interrupt() -> int:
            self.interrupted = self.expired()
            return int(self.interrupted)

        db.set_progress_handler(interrupt, 256)
        try:
            yield
        finally:
            db.set_progress_handler(None, 0)

    def deferral(self, error: Exception) -> ReadyReconcileDeferral | None:
        if isinstance(error, _ReadyDeadlineExpired):
            return ReadyReconcileDeferral(self.phase, "deadline")
        read_interrupted = False
        while isinstance(error, (ProjectionReadUnavailableError, BlockingIOError)) and isinstance(
                error.__cause__, Exception):
            # 读门的进度回调独立于写事务 sql()；拆开异常链前保留其明确的截止证据。
            if (isinstance(error, ProjectionReadUnavailableError) and error.retryable
                    and error.reason == "projection_read_deadline" and error.sqlite_errorcode == sqlite3.SQLITE_INTERRUPT):
                read_interrupted = True
            error = error.__cause__
        if isinstance(error, sqlite3.Error):
            details = sqlite_error_details(error)
            raw_code = details.get("sqlite_errorcode")
            code = raw_code if type(raw_code) is int else None
            category = details.get("category")
            if (self.interrupted or read_interrupted) and code == sqlite3.SQLITE_INTERRUPT and category != "structural":
                return ReadyReconcileDeferral(self.phase, "deadline", code)
            if code == sqlite3.SQLITE_READONLY_ROLLBACK and category != "structural":
                return ReadyReconcileDeferral(self.phase, "contention", code)
            if category in {"busy", "locked"} and getattr(error, "retryable", True):
                return ReadyReconcileDeferral(self.phase, "contention", code)
        elif isinstance(error, BlockingIOError):
            if error.errno is None and self.expired():
                return ReadyReconcileDeferral(self.phase, "deadline")
            if error.errno in (None, errno.EAGAIN, errno.EWOULDBLOCK, errno.EBUSY):
                return ReadyReconcileDeferral(self.phase, "contention")
        return None


def reconcile_ready_slice(inbox: Path, *, stale_names: tuple[str, ...] = (),
                          discovered_future=None, on_change=None, on_ready=None, on_settled=None,
                          deadline: float | None = None,
                          on_deferred: Callable[[ReadyReconcileDeferral], None] | None = None) -> bool:
    """返回是否尚有工作。车道可给出单调时钟截止点和锁外延期回执。"""
    if kept_files.active_dir(inbox) is not None:
        if on_settled is not None:
            on_settled(time.time() + 300.0)
        return False
    if stale_names:
        enqueue_coalesced_ready_names(inbox, stale_names, wake=False)
    else:
        key = str(inbox)
        with _COALESCED_LOCK:
            settled_entry = (
                _INPROC_READY_SETTLED_AUDIT.get(key)
                if key not in _INPROC_READY_DIRTY and not _COALESCED_NAMES.get(key)
                else None
            )
        if settled_entry is not None:
            settled_until, saved_identity, saved_inbox_stamp = settled_entry
            try:
                current_inbox_stamp = _inbox_stamp(inbox)
            # absent: 目录戳取不到就不等于已保存的戳，下面作废并走完整核对
            except (OSError, ValueError):
                current_inbox_stamp = ""
            if (settled_until > time.time() and saved_identity is not None
                    and current_inbox_stamp == saved_inbox_stamp
                    and _ready_db_file_identity(_database(inbox)) == saved_identity):
                if on_settled is not None:
                    on_settled(settled_until)
                return False
            with _COALESCED_LOCK:
                if _INPROC_READY_SETTLED_AUDIT.get(key) == settled_entry:
                    _INPROC_READY_SETTLED_AUDIT.pop(key, None)
    budget = _ReadyDeadline(deadline)
    try:
        return _reconcile_ready_page(inbox, budget, discovered_future, on_change, on_ready, on_settled)
    except Exception as error:
        deferred = budget.deferral(error)
        if deferred is None:
            raise
        _retain_deferred_observations(inbox, budget.observations)
        if on_deferred is not None:
            on_deferred(deferred)
        elif deadline is None and deferred.reason == "contention" and budget.phase != "initialize":
            # 直接调用者原有异常合同由自己处理；维护车道使用结构化回执。
            raise
        return True


class _ReadyPageBypass(Exception):
    __slots__ = ("result",)

    def __init__(self, result):
        self.result = result


def _query_ready_rows(db: sqlite3.Connection, names: tuple[str, ...]) -> dict:
    return {row[0]: row[1:] for row in db.execute(
        f"""SELECT name, revision, stamp, dirty, history_wait, backoff_revision FROM requests
            WHERE name IN ({','.join('?' for _ in names)})""", names)}


def _needs_ready_scan_start(sweep: tuple, audit: tuple, current: str, now: float) -> bool:
    scan, cookie, complete = sweep
    stamp = scan.partition("|")[0]
    rescan = complete and cookie == "managed" and audit[1] <= now and not audit[0]
    return bool((complete and (stamp != current or rescan)) or (not complete and not cookie))


@contextmanager
def _ready_page_snapshot(db_path: Path, budget: _ReadyDeadline):
    # 同一只读连接并不固定多条 SELECT 的版本。页和预取共用短读事务，目录遍历前即释放。
    with private_projection_connection(db_path, blocking=False, read_only=True, deadline=budget.deadline) as db:
        db.execute("BEGIN").close()
        try:
            yield db
        finally:
            db.rollback()


def _read_ready_page_open(db_path: Path, budget: _ReadyDeadline, current: str, now: float,
                          hint_names: tuple[str, ...], limit: int):
    has_hints = bool(hint_names)
    page = None
    chains = None
    prefetched_rows = None
    if db_path.exists():
        try:
            with _ready_page_snapshot(db_path, budget) as db:
                if db.execute("PRAGMA user_version").fetchone() == (3,):
                    page = _ready_page_rows(db, current, now, has_hints, limit)
                    sweep, audit, dirty, audit_names, settled = page
                    scan_start = not settled and _needs_ready_scan_start(sweep, audit, current, now)
                    if _has_backoff_extension(db) and projection_uses_wal(db):
                        if not scan_start:
                            if not settled and sweep[2]:
                                names = tuple(dict.fromkeys((*hint_names, *dirty, *audit_names)))
                                if names:
                                    with segment_stage("row_lookup"):
                                        prefetched_rows = _query_ready_rows(db, names)
                                else:
                                    prefetched_rows = {}
                            return (*page, False, None, prefetched_rows)
                        # 旧 v3 已有退避扩展却没有覆盖表，仅在需要预取链时才核对。
                        if db.execute(
                            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='ready_managed_coverage'"
                        ).fetchone() is not None:
                            return (*page, False, _managed_directory_chains(db), None)
                    if scan_start:
                        # 经原维护写门补表后，页和链必须一起重读。
                        page = None
        except ProjectionReadUnavailableError as exc:
            if exc.reason != "sqlite_hot_journal":
                raise

    # 未建表、旧日志模式或热回滚日志仅通过原维护写门处理。
    budget.check("initialize")
    with private_projection_connection(db_path, blocking=False, deadline=budget.deadline) as db:
        with budget.sql(db):
            budget.check("migration")
            _initialize(db)
            migrating = advance_backoff_migration(db)
    budget.check("snapshot")
    if page is not None:
        return (*page, migrating, None, None)
    with _ready_page_snapshot(db_path, budget) as db:
        page = _ready_page_rows(db, current, now, has_hints, limit)
        sweep, audit, _dirty, _audit_names, settled = page
        if not settled and _needs_ready_scan_start(sweep, audit, current, now):
            chains = _managed_directory_chains(db)
        return (*page, migrating, chains, None)


def _read_ready_page(db_path: Path, budget: _ReadyDeadline, current: str, now: float,
                     has_hints: bool, limit: int, *, hint_names: tuple[str, ...] = ()):
    if not has_hints and not hint_names:
        from ..io.verified_read_cache import read_verified_projection_keys

        # R5-D：本进程未写过就绪库、库与目录戳未变、审计未到期时沿用上次读库的已结论，不开库。
        proof = _ready_settled_proof(db_path, current, now)
        if proof is not None and proof[0] is None:
            sweep, audit = proof[1]
            return sweep, audit, (), (), True, False, None, None

        def probe(_key):
            result = _read_ready_page_open(db_path, budget, current, now, (), limit)
            sweep, audit, _dirty, _audit_names, settled, migrating, _chains, _rows = result
            if settled and not migrating:
                return (sweep, audit)
            raise _ReadyPageBypass(result)

        try:
            cached = read_verified_projection_keys(
                db_path, ("ready_settled",), probe, scope=str(db_path.parent),
            )["ready_settled"]
        except _ReadyPageBypass as bypassed:
            return bypassed.result
        sweep, audit = cached
        if sweep[2] and sweep[0] == current and audit[1] > now:
            _remember_ready_settled(proof, current, sweep, audit)
            return sweep, audit, (), (), True, False, None, None
    return _read_ready_page_open(db_path, budget, current, now, hint_names, limit)


# LLM: R5-D：就绪库已结论的进程内沿用。可沿用的前提：本进程没有就绪库写事务（private_projection_connection 写退出即
#   换令牌，含写前登记脏行、发表、领取、活跃成员与审计检查点）、库文件戳（任何进程的提交都会改）与读库前相同、待派发
#   目录戳仍是证明时的戳、下一次审计未到期、没有恢复意图、证明未超龄。返回 (None, (sweep, audit)) 表示可沿用；
#   (读库前前提, None) 供读后登记；库不可观测时返回 None。
# 函数用途: 不开库地判断就绪索引是否仍已结论，或为本次读库准备证明前提。
def _ready_settled_proof(db_path: Path, current: str, now: float):
    from ..runtime_db.recovery_guard import runtime_db_recovery_pending
    from .recovery_pending_index import database_files_stamp, idle_proof

    stamp = database_files_stamp(db_path)
    if stamp is None:
        return None
    identity = stamp[0][:2]
    key = ("ready_settled", *identity)
    proof, basis = idle_proof(key, identity, stamp)
    if proof is not None and proof[2] == current and proof[4][1] > now and not runtime_db_recovery_pending(db_path):
        return None, (proof[3], proof[4])
    return (key, basis), None


# 函数用途: 读库确认就绪索引已结论后，按读库前取到的前提登记进程内证明。
def _remember_ready_settled(proof, current: str, sweep: tuple, audit: tuple) -> None:
    from .recovery_pending_index import remember_idle_proof

    if proof is None or proof[0] is None:
        return
    remember_idle_proof(*proof[0], (current, tuple(sweep), tuple(audit)))


def _ready_page_rows(db: sqlite3.Connection, current: str, now: float, has_hints: bool, limit: int):
    sweep = db.execute("SELECT stamp, cookie, complete FROM sweep WHERE id=1").fetchone()
    audit = db.execute("SELECT name, next_at, dirty_after FROM audit WHERE id=1").fetchone()
    if not has_hints and sweep[2] and sweep[0] == current and audit[1] > now:
        if db.execute("SELECT 1 FROM requests WHERE dirty=1 LIMIT 1").fetchone() is None:
            return sweep, audit, (), (), True
    dirty = tuple(name for name, in db.execute(
        "SELECT name FROM requests WHERE dirty=1 AND name>? ORDER BY name LIMIT ?", (audit[2], limit)))
    audit_names = tuple(name for name, in db.execute(
        "SELECT name FROM requests WHERE name>? ORDER BY name LIMIT ?", (audit[0], limit))) if audit[1] <= now else ()
    return sweep, audit, dirty, audit_names, False


def _write_ready_checkpoint(db: sqlite3.Connection, sweep: tuple, next_sweep: tuple,
                            audit: tuple, next_audit: tuple) -> bool:
    if next_sweep != sweep:
        db.execute("""UPDATE sweep SET stamp=?, cookie=?, complete=?
           WHERE id=1 AND stamp=? AND cookie=? AND complete=?""", (*next_sweep, *sweep))
    next_name, next_at, dirty_after = next_audit
    audit_advanced = False
    if (next_name, next_at) != audit[:2]:
        audit_advanced = bool(db.execute(
            "UPDATE audit SET name=?, next_at=? WHERE id=1 AND name=? AND next_at=?",
            (next_name, next_at, *audit[:2])).rowcount)
    if dirty_after != audit[2]:
        db.execute("UPDATE audit SET dirty_after=? WHERE id=1 AND dirty_after=?", (dirty_after, audit[2]))
    return audit_advanced


def _publish_ready_batch(db: sqlite3.Connection, inbox: Path, budget: _ReadyDeadline,
                         rows: dict, observations: dict, hints: dict[str, _ReadyHint], now: float):
    from .io import try_locked_file_transition

    batch = _ReadyBatch()
    applied = {}
    ready_names = set()
    deferred = {}
    raced = set()
    for name, observed in observations.items():
        budget.check()
        path = inbox / name
        old = rows.get(name)
        if old is None:
            if observed is not None and observed[0] == "missing":
                continue
            revision = uuid.uuid4().hex
            won = db.execute("INSERT OR IGNORE INTO requests(name, revision) VALUES(?,?)", (name, revision)).rowcount
        else:
            revision = old[0]
            if old[2] and observed is not None and projection_file_stamp(path.with_suffix(".json.lock")) not in (
                    "missing", "invalid"):
                # 原写者持有请求锁直到确认，维护不能先抹掉其脏登记。
                with try_locked_file_transition(path, create=False) as acquired:
                    if not acquired:
                        raced.add(name)
                        continue
            # 已登记的写者可保留 revision 完成发表，因此同时核 stamp、dirty 和扩展版本。
            won = db.execute("""UPDATE requests SET dirty=1 WHERE name=? AND revision=?
                              AND stamp IS ? AND dirty=? AND history_wait IS ?
                              AND backoff_revision IS ?""", (name, *old)).rowcount
        if not won:
            raced.add(name)
            continue
        if observed is None:
            # 目录游标可跨过临时读不到的原件；持久脏行保留该名字以便重启后补偿。
            _refresh_owner_heads(db, (_owner_lane(db, name),), batch=batch)
            continue
        observed_stamp, payload, terminal = observed
        applied[name] = (revision, observed_stamp, terminal)
        if observed_stamp == "missing":
            _forget(db, name, revision, batch=batch)
        else:
            due = _publish(db, path, payload, revision, observed_stamp, batch=batch, terminal=terminal)
            if due is not None and due <= now:
                ready_names.add(name)
            hint = hints.get(name)
            if (due is not None and (old is None or old[1] is None or (hint and hint.retry_admission))
                    and _number(payload.get("not_before_at")) > now):
                deferred[name] = payload
    if batch.lanes:
        _refresh_owner_heads(db, tuple(batch.lanes))
    if batch.adopted:
        adopt_active_requests(db, batch.adopted)
    return applied, ready_names, deferred, raced


def _observe_ready_batch(inbox: Path, budget: _ReadyDeadline, names: tuple[str, ...], rows: dict,
                         hints: dict[str, _ReadyHint]):
    observations = {}
    unobserved = set()
    slowest = 0.0
    for count, name in enumerate(names):
        budget.check("observe")
        started = time.monotonic() if budget.deadline is not None else None
        if started is not None and started + slowest + _READY_PUBLISH_RESERVE_SECONDS >= budget.deadline:
            return observations, unobserved, count
        path = inbox / projection_key(name)
        row = rows.get(name)
        before = projection_file_stamp(path)
        hint = hints.get(name)
        unchanged = (row is not None and not row[2] and row[3] is not None and row[4] == row[0]
                     and row[1] == before and not (hint and hint.retry_publication))
        if not unchanged:
            budget.check()
            deferred = _take_deferred_observation(inbox, name, row, before) if started is not None else None
            if deferred is None:
                try:
                    options = {} if budget.deadline is None else {"deadline": budget.deadline}
                    observed = _observe(inbox, path, before, **options)
                except BlockingIOError as error:
                    if started is None or budget.expired() or budget.deferral(error) is None:
                        raise
                    observed = None
                deferred = _DeferredObservation(row, before, observed[1] if observed is not None else None)
            if started is not None:
                budget.observations[name] = deferred
            if deferred.payload is None:
                unobserved.add(name)
                observations[name] = None
            else:
                budget.check()
                terminal = projection_file_stamp(inbox.parent / "terminal" / name) != "missing"
                observations[name] = (deferred.stamp, deferred.payload, terminal)
        if started is not None:
            slowest = max(slowest, time.monotonic() - started)
    return observations, unobserved, len(names)


def _checkpoint_prefix(names: tuple[str, ...], processed: set[str], previous: str, limit: int) -> tuple[str, bool]:
    for name in names:
        if name not in processed:
            return previous, False
        previous = name
    return (previous, False) if len(names) == limit else ("", True)


def _next_ready_checkpoints(sweep, discovered, directory_names, audit, audit_names, dirty, processed, limit, now):
    # 目录 cookie 是整页的内核位置。半页先提交行，下拍按已发表的版本略过前缀再续读。
    next_sweep = discovered if all(name in processed for name in directory_names) else sweep
    next_name, next_at, dirty_after = audit
    if next_at <= now:
        next_name, completed = _checkpoint_prefix(audit_names, processed, next_name, limit)
        if completed:
            next_at = now + 30
    dirty_after, _ = _checkpoint_prefix(dirty, processed, dirty_after, limit)
    return next_sweep, (next_name, next_at, dirty_after)


def _confirm_ready_batch(inbox: Path, budget: _ReadyDeadline, applied: dict, ready_names: set,
                         deferred: dict, discovered_future, on_change, on_ready) -> set[str]:
    # 事务提交后才复核原件。若复核或通知来不及，保留本次尚未通知的进程内提示。
    if not applied:
        return set()
    pending_publication = set(applied)
    try:
        budget.check("validate")
        stale = _defer_changed_sources(inbox, applied, deadline=budget.deadline, budget=budget)
        pending_publication -= stale
        for name in stale:
            deferred.pop(name, None)
        budget.check("notify")
        if on_change is not None and applied:
            on_change()
        if on_ready is not None and ready_names - stale:
            on_ready()
        pending_publication.clear()
        if discovered_future is not None:
            for name, payload in tuple(deferred.items()):
                budget.check()
                discovered_future(inbox / name, payload)
                del deferred[name]
        return stale
    finally:
        retry_admission = deferred if discovered_future is not None else {}
        if pending_publication or retry_admission:
            _enqueue_ready_hints(inbox, {
                name: _ReadyHint(retry_publication=True, retry_admission=name in retry_admission)
                for name in pending_publication.union(retry_admission)
            })


def _reconcile_ready_page(inbox: Path, budget: _ReadyDeadline, discovered_future,
                          on_change, on_ready, on_settled) -> bool:
    db_path = _database(inbox)
    budget.check()
    current = _inbox_stamp(inbox)
    now = time.time()
    # 同一写批容纳一个来源的候选。观察按剩余预算提前停页，保留未访问游标。
    limit = _PAGE if budget.deadline is None else _READY_WRITE_BATCH_ENTRIES
    hints = _peek_ready_hints(inbox, limit=limit)
    budget.check()
    with segment_stage("snapshot"):
        sweep, audit, dirty, audit_names, settled, migrating, chains, prefetched_rows = _read_ready_page(
            db_path, budget, current, now, bool(hints), limit, hint_names=tuple(hints),
        )
    if settled:
        if not migrating:
            key = str(inbox)
            db_identity = _ready_db_file_identity(db_path)
            current_parts = current.split(":")
            with _COALESCED_LOCK:
                _INPROC_READY_DIRTY.discard(key)
                if db_identity is not None:
                    _INPROC_READY_SETTLED_AUDIT[key] = (float(audit[1]), db_identity, current)
                    if len(current_parts) >= 3:
                        _INPROC_READY_MANAGED_MTIME[key] = (int(current_parts[2]), db_identity[:2], current)
            if on_settled is not None:
                on_settled(float(audit[1]))
        return migrating

    scan, cookie, complete = sweep
    stamp = scan.partition("|")[0]
    # 受管链无法区分恰好夹在规范写入采样窗口内的外部写入，下一轮审计重扫原目录。
    if _needs_ready_scan_start(sweep, audit, current, now):
        scan, cookie, complete = _ready_scan_start(inbox, current, budget.deadline, chains=chains), "", False
        stamp = current
    budget.check("discover")
    with segment_stage("directory"):
        found, next_cookie, eof = directory_page(inbox, cookie, limit=limit) if not complete else ((), cookie, True)
    directory_names = tuple(name for name in found if name.endswith(".json") and _valid_leaf(name))
    names = tuple(dict.fromkeys((*hints, *dirty, *audit_names, *directory_names)))
    rows = {}
    if names:
        if prefetched_rows is not None and not directory_names:
            rows = prefetched_rows
        else:
            budget.check("snapshot")
            with segment_stage("row_lookup"), private_projection_connection(
                    db_path, blocking=False, read_only=True, deadline=budget.deadline) as db:
                rows = _query_ready_rows(db, names)
    acknowledged = set()
    unresolved = set()
    processed = set()
    changed = False
    vacuum_due = False
    next_sweep = sweep
    next_audit_at = audit[1]
    try:
        for offset in range(0, max(1, len(names)), _READY_WRITE_BATCH_ENTRIES):
            batch_names = names[offset:offset + _READY_WRITE_BATCH_ENTRIES]
            with segment_stage("observe"):
                observations, unobserved, count = _observe_ready_batch(inbox, budget, batch_names, rows, hints)
            visited = batch_names[:count]
            partial = count < len(batch_names)
            processed.update(visited)
            budget.check("discover")
            latest = _inbox_stamp(inbox)
            covered = eof and latest == stamp
            discovered = (latest, cookie if complete and covered else "", covered) if eof else (scan, next_cookie, False)
            final_batch = partial or offset + _READY_WRITE_BATCH_ENTRIES >= len(names)
            # 暂不可读的条目可随发表事务登记为 dirty；未访问和 CAS 失败的条目仍留在原游标之后。
            unresolved.update(unobserved)
            if unobserved:
                enqueue_coalesced_ready_names(inbox, tuple(unobserved), wake=False)
            next_audit = audit
            if final_batch:
                next_sweep, next_audit = _next_ready_checkpoints(
                    sweep, discovered, directory_names, audit, audit_names, dirty, processed, limit, now,
                )
                next_audit_at = next_audit[1]
            managed_eof = (final_batch and eof and not complete and not covered and not partial and not unresolved
                           and len(processed) == len(names) and "|" in scan)
            if observations or next_sweep != sweep or next_audit != audit or managed_eof:
                budget.check("publish")
                with segment_stage("publish"), private_projection_connection(
                        db_path, blocking=False, deadline=budget.deadline) as db:
                    with budget.sql(db):
                        db.execute("BEGIN IMMEDIATE")
                        applied, ready_names, deferred, raced = _publish_ready_batch(
                            db, inbox, budget, rows, observations, hints, now)
                        processed.difference_update(raced)
                        if final_batch:
                            if managed_eof and not raced and _managed_scan_covered(db, inbox, scan, latest):
                                discovered = latest, "managed", True
                            if raced or managed_eof:
                                next_sweep, next_audit = _next_ready_checkpoints(
                                    sweep, discovered, directory_names, audit, audit_names, dirty, processed, limit, now,
                                )
                                next_audit_at = next_audit[1]
                            budget.check("checkpoint")
                            audit_advanced = _write_ready_checkpoint(db, sweep, next_sweep, audit, next_audit)
                            vacuum_due = audit_advanced and next_sweep[2] and next_audit_at > now
                budget.observations.clear()
                if raced:
                    enqueue_coalesced_ready_names(inbox, tuple(raced), wake=False)
                stale = _confirm_ready_batch(inbox, budget, applied, ready_names, deferred,
                                             discovered_future, on_change, on_ready)
                if stale:
                    enqueue_coalesced_ready_names(inbox, tuple(stale), wake=False)
                unresolved.update(stale | raced)
                changed |= bool(applied)
            acknowledged.update(name for name in visited if name not in unresolved)
            if partial:
                break
    finally:
        coalesced_remain = _ack_coalesced_ready_names(inbox, hints, acknowledged)

    if vacuum_due:
        # 只有原 30 秒审计结束的提交者才会尝试维护，和页发布分开借用写门。
        budget.check("vacuum")
        with private_projection_connection(db_path, blocking=False, deadline=budget.deadline) as db:
            with budget.sql(db):
                db.execute("BEGIN IMMEDIATE")
                db.execute("PRAGMA incremental_vacuum(8)").fetchall()

    remaining = (migrating or partial or not next_sweep[2] or bool(dirty or audit[2] or audit_names or unresolved)
                 or coalesced_remain)
    if not remaining and not changed and not hints:
        key = str(inbox)
        db_identity = _ready_db_file_identity(db_path)
        current_parts = current.split(":")
        with _COALESCED_LOCK:
            _INPROC_READY_DIRTY.discard(key)
            if db_identity is not None:
                _INPROC_READY_SETTLED_AUDIT[key] = (float(next_audit_at), db_identity, current)
                if len(current_parts) >= 3:
                    _INPROC_READY_MANAGED_MTIME[key] = (int(current_parts[2]), db_identity[:2], current)
        if on_settled is not None:
            on_settled(float(next_audit_at))
    return remaining


@dataclass(frozen=True)
class ReadyCursor:
    queue: tuple[float, int, float, str] | None
    owners: tuple[float, int, float, str] | None
    route_after: tuple[str, float, int, float, str] | None = None
    deadline_after: tuple[float, float, int, float, str] | None = None


@dataclass(frozen=True)
class ReadyConversationPin:
    conversation: str
    request_id: str
    thread_id: str
    execution_attempt_id: str
    lease_epoch: int


@dataclass(frozen=True)
class ReadySelection:
    candidates: tuple[tuple[Path, dict], ...]
    more: bool
    next_due: float | None
    cursor: ReadyCursor | None = None
    stale_names: tuple[str, ...] = ()
    blocked_names: frozenset[str] = frozenset()
    pins: tuple[ReadyConversationPin, ...] = ()
    dirty_names: tuple[str, ...] = ()


@dataclass(frozen=True)
class _RankedReadyPin:
    order: tuple[int, float, str]
    stamp: str
    pin: ReadyConversationPin


class PendingReadyRecheck:
    """用固定大小的原件页补核尚未进入就绪索引的请求。

    每一步只按条数设限，不按时间：钉住核对没有续点，机器慢时按时间半途放弃等于每次从头再来，
    所有人的消息都会停在队列里。读页在就绪工位上执行，不占派发线程。"""

    def __init__(self) -> None:
        self._cookie = ""
        self._scan_stamp = ""
        self._complete_stamp = ""
        self._complete_requires_clean = False
        self._unvisited: tuple[str, ...] = ()
        self._pins: dict[str, _RankedReadyPin] = {}
        self._pin_overflow = False

    def step(self, inbox: Path, page: ReadySelection, *, now: float,
             include_pins: bool, moved: frozenset[str] = frozenset()) -> ReadySelection:
        if kept_files.active_dir(inbox) is not None:
            return page
        from .request_worker import request_conversation_key

        stamp = _inbox_stamp(inbox)
        hints = (*page.stale_names, *page.dirty_names, *_peek_coalesced_ready_names(
            inbox, limit=_READY_WRITE_BATCH_ENTRIES,
        ))
        if moved:
            # 调用方自己认领移走、投影锁忙未登记的名字：原件确已不在待派发目录即算核对过（与下面逐条补核的
            #   missing 同义），不占每步补核额度；同名回队后原件重现，仍按普通提示补核。
            kept = []
            for name in hints:
                if name in moved and projection_file_stamp(inbox / name) == "missing":
                    self._pins.pop(name, None)
                else:
                    kept.append(name)
            hints = tuple(kept)
        proof = 0
        # 后台已核实当前目录代次且无待补条目时，直接沿权威索引放行，不在前台重扫大目录。
        if self._complete_stamp != stamp and not hints:
            prev_parts = self._complete_stamp.split(":")
            curr_parts = stamp.split(":")
            if (len(prev_parts) >= 3 and len(curr_parts) >= 3
                    and prev_parts[:2] == curr_parts[:2]
                    and is_inbox_managed_clean(inbox, int(curr_parts[2]))):
                proof = 2
                self._cookie, self._unvisited, self._scan_stamp = "", (), stamp
                self._pins.clear()
                self._pin_overflow = False
        if self._complete_stamp != stamp and not hints and not proof:
            try:
                with private_projection_connection(_database(inbox), blocking=False, read_only=True) as db:
                    proof, = db.execute("""SELECT CASE
                        WHEN EXISTS (SELECT 1 FROM requests WHERE dirty=1) THEN 0
                        WHEN EXISTS (SELECT 1 FROM sweep WHERE id=1 AND complete=1 AND stamp=?) THEN 1
                        ELSE 2 END""", (stamp,)).fetchone()
                    if proof == 2:
                        proof = 2 if any(chain.head == stamp and chain.expires > now
                                         for chain in _managed_directory_chains(db)) else 0
                if proof:
                    self._cookie, self._unvisited, self._scan_stamp = "", (), stamp
                    self._pins.clear()
                    self._pin_overflow = False
            except _RETRYABLE:
                proof = 0

        eof = self._complete_stamp == stamp or bool(proof) or bool(self._unvisited and not self._cookie)
        if (not proof and not self._unvisited
                and (self._cookie or self._scan_stamp != stamp or self._complete_stamp != stamp)):
            if not self._cookie:
                self._scan_stamp = _ready_scan_start(inbox, stamp, None)
                self._pins.clear()
                self._pin_overflow = False
            try:
                found, cookie, eof = directory_page(inbox, self._cookie, limit=_READY_WRITE_BATCH_ENTRIES)
                if not eof and len(found) < _READY_WRITE_BATCH_ENTRIES:
                    tail, cookie, eof = directory_page(inbox, cookie, limit=_READY_WRITE_BATCH_ENTRIES - len(found))
                    found += tail
            except OSError as exc:
                if exc.errno != errno.ENOTSUP:
                    raise
                found, cookie, eof = (), "", False
            self._cookie = "" if eof else cookie
            self._unvisited = tuple(name for name in found if name.endswith(".json") and _valid_leaf(name))

        chosen = {path.name for path, _ in page.candidates}
        names = tuple(islice(dict.fromkeys((*self._unvisited, *hints)), _READY_WRITE_BATCH_ENTRIES))
        known = {}
        if names:
            try:
                with private_projection_connection(_database(inbox), blocking=False, read_only=True) as db:
                    known = dict(db.execute(
                        f"SELECT name, stamp FROM requests WHERE dirty=0 AND name IN ({','.join('?' for _ in names)})",
                        names,
                    ))
            except _RETRYABLE:
                # 库缺失或写锁占用时仍核实原件；会话钉住另外读取，读不到时保留候选待重查。
                pass

        candidates = []
        visited = set()
        retry = set()
        unpublished = set()
        next_due = math.inf
        for name in names:
            if name in chosen:
                self._pins.pop(name, None)
                visited.add(name)
                continue
            path = inbox / name
            try:
                current_stamp = projection_file_stamp(path)
                if current_stamp in {"missing", "invalid"} or known.get(name) == current_stamp:
                    self._pins.pop(name, None)
                    visited.add(name)
                    continue
                observed = _observe(inbox, path, current_stamp)
            except _RETRYABLE:
                _log.debug("Gateway pending ID recheck deferred for %s", name, exc_info=True)
                observed = None
            if observed is None:
                retry.add(name)
                continue
            visited.add(name)
            unpublished.add(name)
            self._pins.pop(name, None)
            if observed[1].get("id") != path.stem:
                continue
            payload = observed[1]
            terminal = projection_file_stamp(inbox.parent / "terminal" / name) != "missing"
            if not terminal:
                pin = _ready_conversation_pin(path, payload, request_conversation_key(payload))
                if pin is not None:
                    if len(self._pins) < _PAGE:
                        self._pins[name] = _RankedReadyPin(_ready_order(path, payload, current_stamp), current_stamp, pin)
                    else:
                        self._pin_overflow = True
            if not terminal and payload.get("cancel_requested") is not True:
                if _history_dependency_waiting(payload):
                    continue
                _key, _gen, _deferred, retry_deadline = payload_provider_backoff_fields(payload)
                due = _number(payload.get("not_before_at"))
                if retry_deadline > 0:
                    due = min(due, retry_deadline)
                if due > now:
                    next_due = min(next_due, due)
                    continue
            candidates.append((path, payload))

        self._unvisited = tuple(name for name in self._unvisited if name not in visited)
        eof_stamp = _inbox_stamp(inbox)
        stable = self._scan_stamp.partition("|")[0] == eof_stamp
        covered = (eof and not self._unvisited and not retry and not self._pin_overflow
                   and all(name in visited for name in hints))
        managed = False
        if covered and not stable:
            try:
                with private_projection_connection(_database(inbox), blocking=False, read_only=True) as db:
                    managed = _managed_scan_covered(db, inbox, self._scan_stamp, eof_stamp)
            except _RETRYABLE:
                managed = False
        covered = covered and (stable or managed)
        require_clean = (managed or bool(proof) or
                         (self._complete_stamp == eof_stamp and self._complete_requires_clean))

        combined = (*page.candidates, *candidates)
        pins = ()
        retry_pins = False
        if include_pins and combined:
            conversations = {key for _, payload in combined if (key := request_conversation_key(payload))}
            pending_conversations = conversations if not covered else set()
            if covered and conversations:
                try:
                    published = _rechecked_conversation_pins(inbox, conversations, require_clean=require_clean)
                    earliest = {}
                    for row in (*self._pins.values(), *published):
                        conversation = row.pin.conversation
                        if conversation not in conversations:
                            continue
                        name = row.order[2]
                        if projection_file_stamp(inbox / name) != row.stamp:
                            if name not in self._pins or self._pins[name] is row:
                                pending_conversations.add(conversation)
                                retry.add(name)
                            continue
                        if conversation not in earliest or row.order < earliest[conversation].order:
                            earliest[conversation] = row
                    if (_inbox_stamp(inbox) != eof_stamp or (managed and not _matches_pending_sample(
                            inbox, eof_stamp, self._scan_stamp.split("|")[1]))):
                        pending_conversations = conversations
                    pins = tuple(row.pin for key, row in earliest.items() if key not in pending_conversations)
                except _RETRYABLE:
                    pending_conversations = conversations
            combined = tuple((path, payload) for path, payload in combined
                             if request_conversation_key(payload) not in pending_conversations)
            retry.update(path.name for path, payload in candidates
                         if request_conversation_key(payload) in pending_conversations)
            # 目录读完只证明原件已枚举。已发表行不在补核的 candidates 里，前驱未核实也须保留下拍重查，
            # 不能让派发门把过滤后的空页当成空闲，等到下次索引审计。
            retry_pins = bool(pending_conversations)
            if require_clean and retry_pins:
                covered = False
        if covered and proof != 2:
            self._complete_stamp = eof_stamp
            self._scan_stamp = eof_stamp
            self._complete_requires_clean = require_clean
        elif require_clean and not covered:
            self._complete_stamp = ""
            self._complete_requires_clean = False
        if retry or unpublished:
            enqueue_coalesced_ready_names(inbox, tuple(dict.fromkeys((*retry, *unpublished))), wake=True)
        return ReadySelection(combined, not covered or bool(retry) or retry_pins,
                              next_due if math.isfinite(next_due) else None, pins=pins)


def _rechecked_conversation_pins(inbox: Path, conversations: set[str], *,
                                require_clean: bool = False) -> tuple[_RankedReadyPin, ...]:
    values = ",".join("(?)" for _ in conversations)
    with private_projection_connection(_database(inbox), blocking=False, read_only=True) as db:
        if require_clean:
            db.execute("BEGIN")
            if db.execute("SELECT 1 FROM requests WHERE dirty=1 LIMIT 1").fetchone() is not None:
                raise BlockingIOError("Gateway pending publication in progress")
        rows = db.execute(f"""
            WITH selected(conversation) AS (VALUES {values})
            SELECT pin.name, pin.stamp, pin.rank, pin.queued, pin.conversation, pin.pin_thread, pin.pin_attempt, pin.pin_epoch
            FROM selected JOIN requests AS pin
            ON pin.name=(SELECT name FROM requests WHERE dirty=0 AND pin=1
              AND conversation=selected.conversation ORDER BY rank,queued,name LIMIT 1)
        """, tuple(conversations)).fetchall()
    return tuple(_RankedReadyPin(
        (rank, queued, projection_key(name)), stamp,
        ReadyConversationPin(conversation, Path(name).stem, thread, attempt, int(epoch)),
    ) for name, stamp, rank, queued, conversation, thread, attempt, epoch in rows)


# 只投影现有调度/可见性字段，不是领取、身份、取消或结算的授权来源。
_KEPT_FACT_COLUMNS = ("shard", "owner", "rank", "queued", "source_due", "source_wait", "due",
                      "history_wait", "conversation", "pin_thread", "pin_attempt", "pin_epoch")


def _kept_record_facts(family, name, mtime_ns, payload, terminal):
    from .inbox_fairness import gateway_inbox_owner
    from .request_active_index import active_request_shard
    from .request_worker import request_conversation_key

    shard = active_request_shard(payload)
    if family != "gateway_request_pending":
        return (shard, *(None for _ in _KEPT_FACT_COLUMNS[1:]))
    if shard in ("unreadable:", "corrupt:"):
        payload = {}  # 读不懂的请求也排队：领取时由它封存并给出原因，不然会一直留在队里
    path = Path(name)
    stamp = f"kept:0:0:{mtime_ns}"
    rank, queued, _ = _ready_order(path, payload, stamp)
    base_due, waiting, _ = _ready_due(payload, stamp, terminal=False)
    conversation = request_conversation_key(payload)
    pin = _ready_conversation_pin(path, payload, conversation)
    owner = json.dumps(gateway_inbox_owner(payload), ensure_ascii=False, separators=(",", ":"))
    return (shard, owner, rank, queued, None if waiting else base_due, int(waiting),
            0.0 if terminal else None if waiting else base_due, int(waiting and not terminal),
            conversation, pin.thread_id if pin else None, pin.execution_attempt_id if pin else None,
            str(pin.lease_epoch) if pin else None)


def _kept_lookup_exists(db):
    return db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='gateway_record_lookup'").fetchone() is not None


def _publish_kept_facts(db, family, name, payload, mtime_ns, terminal):
    document = None
    if payload is not None and len(payload) <= GATEWAY_RECORD_MAX_BYTES:
        try:
            document = json.loads(payload)
        except (ValueError, UnicodeDecodeError):  # keep: malformed canonical stays stored and counts as unreadable activity
            document = None
    facts = _kept_record_facts(family, name, mtime_ns, document, terminal)
    columns = ",".join(_KEPT_FACT_COLUMNS)
    updates = ",".join(f"{column}=excluded.{column}" for column in _KEPT_FACT_COLUMNS)
    binds = ",".join("?" for _ in facts)
    db.execute(f"""INSERT INTO gateway_record_lookup(family,key,{columns}) VALUES(?,?,{binds})
                   ON CONFLICT(family,key) DO UPDATE SET {updates}""", (family, name, *facts))


def _install_kept_lookup(db):
    db.execute("""CREATE TABLE gateway_record_lookup(
        family TEXT, key TEXT, shard TEXT, owner TEXT, rank INTEGER, queued REAL,
        source_due REAL, source_wait INTEGER, due REAL, history_wait INTEGER, conversation TEXT,
        pin_thread TEXT, pin_attempt TEXT, pin_epoch TEXT, PRIMARY KEY(family,key),
        FOREIGN KEY(family,key) REFERENCES kept_files(family,key) ON DELETE CASCADE)""")
    db.execute("""CREATE TABLE gateway_ready_heads(owner TEXT,rank INTEGER,key TEXT,due REAL,queued REAL,
                                                    PRIMARY KEY(owner,rank))""")
    for statement in (
        "CREATE INDEX gateway_ready_queue_order ON gateway_record_lookup(family,history_wait,due,rank,queued,key)",
        "CREATE INDEX gateway_ready_lane_order ON gateway_record_lookup(owner,rank,history_wait,due,queued,key)",
        "CREATE INDEX gateway_waiting_names ON gateway_record_lookup(family,history_wait,key)",
        "CREATE INDEX gateway_active_names ON gateway_record_lookup(shard,key)",
        "CREATE INDEX gateway_unindexed_records ON gateway_record_lookup(family,key) WHERE shard IS NULL",
        "CREATE INDEX gateway_pinned_order ON gateway_record_lookup(conversation,rank,queued,key) WHERE pin_epoch IS NOT NULL",
        "CREATE INDEX gateway_ready_heads_order ON gateway_ready_heads(due,rank,queued,key)",
        "CREATE INDEX gateway_recovery_heads_order ON gateway_ready_heads(rank,due,queued,key)",
    ):
        db.execute(statement)
    # ba663bf8a 的写者不发表索引。每个新逻辑版本先标未投影，让只读进程绝不沿旧分片或旧顺序判定。
    for event, suffix in (("INSERT", "insert"), ("UPDATE OF body,revision,mtime_ns", "update")):
        db.execute(f"""CREATE TRIGGER gateway_record_source_{suffix} AFTER {event} ON kept_files
            WHEN NEW.family IN (\'gateway_request_pending\',\'gateway_request_processing\') BEGIN
            INSERT INTO gateway_record_lookup(family,key) VALUES(NEW.family,NEW.key)
            ON CONFLICT(family,key) DO UPDATE SET shard=NULL; END""")
    for action, ref, condition in (
        ("insert", "NEW", "NEW.owner IS NOT NULL"),
        ("delete", "OLD", "OLD.owner IS NOT NULL"),
        ("update", "NEW", "NEW.owner IS NOT NULL"),
        ("update", "OLD", "OLD.owner IS NOT NULL AND (OLD.owner,OLD.rank) IS NOT (NEW.owner,NEW.rank)"),
    ):
        event = "update of owner,rank,due,queued,history_wait" if action == "update" else action
        db.execute(f"""CREATE TRIGGER gateway_head_{action}_{ref} AFTER {event} ON gateway_record_lookup
            WHEN {condition} BEGIN
            DELETE FROM gateway_ready_heads WHERE owner={ref}.owner AND rank={ref}.rank;
            INSERT INTO gateway_ready_heads(owner,rank,key,due,queued)
              SELECT owner,rank,key,due,queued FROM gateway_record_lookup
              WHERE owner={ref}.owner AND rank={ref}.rank AND history_wait=0 ORDER BY due,queued,key LIMIT 1;
            END""")
    for action, ref, due, waiting in (("insert", "NEW", "0.0", "0"), ("delete", "OLD", "source_due", "source_wait")):
        db.execute(f"""CREATE TRIGGER gateway_ready_terminal_{action} AFTER {action} ON kept_files
            WHEN {ref}.family='gateway_request_terminal' BEGIN
            UPDATE gateway_record_lookup SET due={due},history_wait={waiting}
            WHERE family='gateway_request_pending' AND key={ref}.key AND owner IS NOT NULL; END""")
    # ba663bf8a 的旧行只有原件。第一次安装仅登记键；正常写入每次迁一页，不在一笔事务读完整个存量正文。
    db.execute("""INSERT INTO gateway_record_lookup(family,key) SELECT family,key FROM kept_files
                  WHERE family IN ('gateway_request_pending','gateway_request_processing')""")


def publish_kept_request_index(db, family, key, payload):
    if not _kept_lookup_exists(db):
        _install_kept_lookup(db)
    mtime_ns, terminal = db.execute("""SELECT k.mtime_ns,
        EXISTS(SELECT 1 FROM kept_files t WHERE t.family='gateway_request_terminal' AND t.key=k.key)
        FROM kept_files k WHERE k.family=? AND k.key=?""", (family, key)).fetchone()
    _publish_kept_facts(db, family, key, payload, mtime_ns, terminal)
    prior = db.execute("""SELECT s.family,s.key,CASE WHEN length(k.body)<=? THEN k.body END,k.mtime_ns,
           EXISTS(SELECT 1 FROM kept_files t WHERE t.family='gateway_request_terminal' AND t.key=s.key)
           FROM gateway_record_lookup s JOIN kept_files k ON k.family=s.family AND k.key=s.key
           WHERE s.shard IS NULL ORDER BY s.family,s.key LIMIT ?""", (GATEWAY_RECORD_MAX_BYTES, _PAGE)).fetchall()
    for old_family, old_key, raw, mtime, has_terminal in prior:
        _publish_kept_facts(db, old_family, old_key, raw, mtime, has_terminal)


def _legacy_fact_sql(indexed: bool):
    # 旧库首次写入之前不为只读查看建表。SQL 只传调度所需字段，正文仍只点读最终候选页。
    fields = ("id", "user_id", "channel", "created_at", "submitted_at", "requeued_at", "priority",
              "not_before_at", "cancel_requested", "lease_epoch", "execution_attempt_id", "host_request_owner.v1")
    nested = {
        "conversation": ("channel", "canonical_user_id", "channel_user_id", "channel_conversation_id"),
        "metadata": ("user_id",), "history_preparation_episode": ("status",),
        "active_turn_recovery": ("cause", "schema_version", "request_id", "provider_backoff_key",
                                 "provider_backoff_generation", "provider_admission_deferred", "provider_retry_deadline_at",
                                 "dead_execution_attempt_id"),
        "pending_admission_attempt": ("request_id", "lease_epoch", "execution_attempt_id"),
        "conversation_claim": ("schema_version", "request_id", "task_id", "thread_id"),
    }

    def pairs(keys, prefix="$"):
        return ",".join(f"""'{key}', CAST(k.body AS TEXT)->'{prefix}."{key}"'""" for key in keys)

    fragments = [pairs(fields), *(f"'{key}',json_object({pairs(keys, '$.' + key)})" for key, keys in nested.items())]
    metadata = "json_object(" + ",".join(fragments) + ")"
    unindexed = ("JOIN main.gateway_record_lookup d ON d.family=k.family AND d.key=k.key AND d.shard IS NULL"
                 if indexed else "")
    known = (f"SELECT family,key,{','.join(_KEPT_FACT_COLUMNS)} FROM main.gateway_record_lookup "
             "WHERE shard IS NOT NULL UNION ALL " if indexed else "")
    return f"""WITH compact AS MATERIALIZED (
      SELECT k.family,k.key,gw_record_facts(k.family,k.key,k.mtime_ns,
         CASE WHEN length(k.body)<={GATEWAY_RECORD_MAX_BYTES} AND json_valid(CAST(k.body AS TEXT),2) THEN CASE WHEN json_type(CAST(k.body AS TEXT))='object'
              AND EXISTS(SELECT 1 FROM json_each(CAST(k.body AS TEXT))) THEN {metadata} END END,
         EXISTS(SELECT 1 FROM kept_files t WHERE t.family='gateway_request_terminal' AND t.key=k.key)) AS f
      FROM kept_files k {unindexed} WHERE k.family IN ('gateway_request_pending','gateway_request_processing')),
      gateway_record_lookup AS MATERIALIZED ({known}SELECT family,key,
         {','.join(f"json_extract(f,'$[{i}]') AS {col}" for i, col in enumerate(_KEPT_FACT_COLUMNS))}
         FROM compact),
      gateway_ready_heads AS (SELECT owner,rank,key,due,queued FROM (
         SELECT owner,rank,key,due,queued,row_number() OVER(PARTITION BY owner,rank ORDER BY due,queued,key) AS slot
         FROM gateway_record_lookup WHERE owner IS NOT NULL AND history_wait=0) WHERE slot=1) """


@contextmanager
def kept_lookup_snapshot(root):
    from ..runtime_db.recovery_guard import sqlite_attempt_busy_timeout

    with kept_files.read_connection(root, scope="gateway") as db, sqlite_attempt_busy_timeout(db, 0):
        own_read = not db.in_transaction
        if own_read:
            db.execute("BEGIN")
        try:
            indexed = _kept_lookup_exists(db)
            if (indexed and db.execute(
                    "SELECT 1 FROM gateway_record_lookup WHERE shard IS NULL LIMIT 1").fetchone() is None):
                yield db, ""
            else:
                def facts(family, key, mtime_ns, raw, terminal):
                    return json.dumps(_kept_record_facts(family, key, mtime_ns, json.loads(raw) if raw else None, terminal))

                db.create_function("gw_record_facts", 5, facts)
                try:
                    yield db, _legacy_fact_sql(indexed)
                finally:
                    db.create_function("gw_record_facts", 5, None)
        finally:
            if own_read:
                db.rollback()


# 函数用途: 候选请求的正文；坏的交一份空的，领取时会重读原件、封存并说明原因，不让一条坏记录挡住整队。
def _claimable_document(raw) -> dict:
    try:
        document = json.loads(raw)
    except (ValueError, UnicodeDecodeError):  # absent: malformed canonical goes to claim_request, which seals it with a reason
        return {}
    return document if isinstance(document, dict) else {}


def _select_ready_requests_kept(
    inbox: Path, *, current: float, after: ReadyCursor | None, include_pins: bool,
) -> ReadySelection:
    initial = (-math.inf, -1, -math.inf, "")
    queue_bound = after.queue if after is not None else initial
    owner_bound = after.owners if after is not None else initial
    with kept_lookup_snapshot(inbox.parents[1]) as (db, source):
        def query(sql, values=()):
            return db.execute(source + sql, values)

        queue = "gateway_record_lookup WHERE family='gateway_request_pending' AND history_wait=0"
        future, = query(f"SELECT MIN(due) FROM {queue} AND due>?", (current,)).fetchone()
        cols = "key,NULL,due,rank,queued"
        ordered = " AND (due,rank,queued,key)>(?,?,?,?) ORDER BY due,rank,queued,key LIMIT ?"
        rows = query(f"SELECT {cols} FROM {queue} AND due<=?" + ordered,
                     (current, *queue_bound, _PAGE + 1)).fetchall() if queue_bound is not None else []
        heads = query(f"SELECT {cols} FROM gateway_ready_heads WHERE due<=?" + ordered,
                      (current, *owner_bound, _PAGE + 1)).fetchall() if owner_bound is not None else []
        selected = {}
        for rank in (0, 2):
            priority = query(f"""SELECT {cols} FROM gateway_ready_heads WHERE rank=? AND due<=?
                                ORDER BY due,queued,key LIMIT 1""", (rank, current)).fetchone()
            if priority is not None:
                selected[priority[0]] = priority
        owners_next = _include_ready_prefix(heads, selected, capacity=_PAGE // 2)
        queue_next = _include_ready_prefix(rows, selected, capacity=_PAGE)
        blocked, pins, candidates = set(), {}, []
        if selected:
            names = tuple(selected)
            binds = ",".join("?" for _ in names)
            if include_pins:
                for name, previous, conv, thread, attempt, epoch in query(f"""
                    SELECT s.key,p.key,p.conversation,p.pin_thread,p.pin_attempt,p.pin_epoch
                    FROM gateway_record_lookup s JOIN gateway_record_lookup p
                    ON p.family='gateway_request_pending' AND p.key=(SELECT key FROM gateway_record_lookup
                       WHERE conversation=s.conversation AND conversation<>'' AND pin_epoch IS NOT NULL
                       ORDER BY rank,queued,key LIMIT 1)
                    WHERE s.family='gateway_request_pending' AND p.key<>s.key AND s.key IN ({binds})""", names):
                    blocked.add(name)
                    pins[conv] = ReadyConversationPin(conv, Path(previous).stem, thread, attempt, int(epoch))
            docs = dict(db.execute(f"""SELECT key,body FROM kept_files WHERE family='gateway_request_pending'
                                       AND key IN ({binds})""", names))
            for name, _, _, _, _ in sorted(selected.values(), key=lambda row: (row[3], row[4], row[0])):
                candidates.append((inbox / projection_key(name), _claimable_document(docs[name])))
    cursor = ReadyCursor(queue_next, owners_next) if queue_next is not None or owners_next is not None else None
    return ReadySelection(tuple(candidates), cursor is not None, future, cursor,
                          blocked_names=frozenset(blocked), pins=tuple(pins.values()))


def select_ready_requests(inbox: Path, *, now: float | None = None,
                          after: ReadyCursor | None = None,
                          include_pins: bool = False, include_dirty: bool = False) -> ReadySelection:
    """只读就绪页。不再跨会话共享供应商退避延迟，仅依据各自请求的到期时间放行。"""
    current = time.time() if now is None else now
    if kept_files.active_dir(inbox) is not None:
        return _select_ready_requests_kept(inbox, current=current, after=after, include_pins=include_pins)
    initial = (-math.inf, -1, -math.inf, "")
    bound = after.queue if after is not None else initial
    owner_bound = after.owners if after is not None else initial
    rows = []
    heads = []
    priority = []
    blocked = set()
    pins = {}
    with private_projection_connection(_database(inbox), blocking=False, read_only=True) as db:
        if db.execute("PRAGMA user_version").fetchone() == (0,):
            # 主文件可先出生；没有已提交 schema 时保留待对账状态。
            return ReadySelection((), True, None)
        dirty_names = tuple(name for name, in db.execute(
            "SELECT name FROM requests WHERE dirty=1 ORDER BY name LIMIT ?", (_READY_WRITE_BATCH_ENTRIES,),
        )) if include_dirty else ()
        state = ready_backoff_state(db)
        backoff_source = state if state in ("requests", "ready_backoff_rows") else None
        has_backoff_cols = backoff_source is not None
        extra_cols = ", backoff_key, retry_deadline, backoff_revision, revision" if has_backoff_cols else ""
        join_extra_cols = (
            ", request.backoff_key, request.retry_deadline, request.backoff_revision, request.revision"
            if has_backoff_cols else ""
        )
        future, = db.execute("SELECT MIN(due) FROM requests WHERE dirty=0 AND due>?", (current,)).fetchone()
        audit_at, = db.execute("SELECT next_at FROM audit WHERE id=1").fetchone()
        wake_at = audit_at if future is None else min(future, audit_at)
        if bound is not None:
            rows = db.execute(f"""SELECT name, stamp, due, rank, queued{extra_cols} FROM requests
              WHERE dirty=0 AND due<=? AND (due, rank, queued, name)>(?,?,?,?)
              ORDER BY due, rank, queued, name LIMIT ?""",
              (current, *bound, _PAGE + 1)).fetchall()
        if owner_bound is not None:
            heads = db.execute(f"""SELECT head.name, request.stamp, head.due, head.rank, head.queued{join_extra_cols}
            FROM owner_heads AS head JOIN requests AS request ON request.name=head.name
            WHERE head.due<=? AND (head.due, head.rank, head.queued, head.name)>(?,?,?,?)
            ORDER BY head.due, head.rank, head.queued, head.name LIMIT ?""",
            (current, *owner_bound, _PAGE + 1)).fetchall()
        for rank in (0, 2):
            priority.extend(db.execute(f"""SELECT head.name, request.stamp, head.due, head.rank, head.queued{join_extra_cols}
                FROM owner_heads AS head JOIN requests AS request ON request.name=head.name
                WHERE head.rank=? AND head.due<=? ORDER BY head.due, head.queued, head.name LIMIT 1""",
                (rank, current)))
        selected_by_name = {row[0]: row for row in priority}
        owners_next = _include_ready_prefix(heads, selected_by_name, capacity=_PAGE // 2)
        queue_next = _include_ready_prefix(rows, selected_by_name, capacity=_PAGE)
        selected = selected_by_name.values()
        if include_pins and selected:
            names = tuple(row[0] for row in selected)
            placeholders = ",".join("?" for _ in names)
            for name, previous, stamp, conversation, thread, attempt, epoch in db.execute(f"""
               SELECT selected.name, pin.name, pin.stamp, pin.conversation, pin.pin_thread, pin.pin_attempt, pin.pin_epoch
               FROM requests AS selected JOIN requests AS pin
               ON pin.name=(SELECT name FROM requests WHERE dirty=0 AND pin=1
                 AND conversation=selected.conversation AND conversation<>'' ORDER BY rank,queued,name LIMIT 1)
               WHERE pin.name<>selected.name AND selected.name IN ({placeholders})""", names):
                path = inbox / projection_key(previous)
                if projection_file_stamp(path) == stamp:
                    blocked.add(name)
                    pins[conversation] = ReadyConversationPin(conversation, path.stem, thread, attempt, int(epoch))
    candidates = []
    stale = []
    for row in sorted(selected, key=lambda item: (item[3], item[4], item[0])):
        name, stamp = row[0], row[1]
        path = inbox / projection_key(name)
        before = projection_file_stamp(path)
        if before != stamp:
            stale.append(name)
            continue
        observed = _observe(inbox, path, before)
        if observed is None:
            stale.append(name)
            continue
        payload = observed[1]
        terminal_missing = projection_file_stamp(inbox.parent / "terminal" / name) == "missing"
        # 兼容尚在审计迁移的旧投影回执，仅 canonical 同代请求决定是否仍在等待。
        if _history_dependency_waiting(payload) and terminal_missing:
            continue
        candidates.append((path, payload))
    has_cursor = queue_next is not None or owners_next is not None
    cursor = ReadyCursor(queue_next, owners_next) if has_cursor else None
    return ReadySelection(
        tuple(candidates),
        cursor is not None or bool(stale),
        wake_at,
        cursor,
        tuple(stale),
        frozenset(blocked),
        tuple(pins.values()),
        dirty_names,
    )


def waiting_history_page(inbox: Path, *, after: str = "", limit: int = 8) -> tuple[tuple[tuple[Path, dict], ...], str]:
    """只读已发表的等待区。缺库等待原写者建立投影，下轮仍重查。"""
    from ..io.verified_read_cache import read_verified_projection_keys

    if type(limit) is not int or not 1 <= limit <= _PAGE:
        raise ValueError(f"等待历史的页大小必须在 1 到 {_PAGE} 之间")
    if kept_files.active_dir(inbox) is not None:
        with kept_lookup_snapshot(inbox.parents[1]) as (db, source):
            names = [name for name, in db.execute(source + """SELECT key FROM gateway_record_lookup
                WHERE family='gateway_request_pending' AND history_wait=1 AND key>? ORDER BY key LIMIT ?""",
                (after, limit + 1))]
            page = names[:limit]
            if not page:
                return (), ""
            binds = ",".join("?" for _ in page)
            rows = db.execute(f"""SELECT key,body FROM kept_files WHERE family='gateway_request_pending'
                                  AND key IN ({binds}) ORDER BY key""", page)
            return tuple((inbox / name, json.loads(body)) for name, body in rows), (page[-1] if len(names) > limit else "")
    db_path = _database(inbox)

    def _read_waiting_rows(_key):
        with private_projection_connection(db_path, blocking=False, read_only=True) as db:
            version_row = db.execute("PRAGMA user_version").fetchone()
            if version_row is None or version_row[0] < 3:
                return None
            return tuple(db.execute("""SELECT name, stamp FROM requests
                WHERE dirty=0 AND history_wait=1 AND name>? ORDER BY name LIMIT ?""",
                                    (after, limit + 1)).fetchall())

    cache_key = ("waiting_history", after, limit)
    try:
        rows = read_verified_projection_keys(
            db_path, (cache_key,), _read_waiting_rows, scope=str(db_path.parent),
        )[cache_key]
    except (FileNotFoundError, ProjectionReadUnavailableError) as error:
        if (isinstance(error, FileNotFoundError)
                or getattr(error, "reason", "") == "projection_file_missing"
                or isinstance(error.__cause__, FileNotFoundError)):
            return (), ""
        raise
    if not rows:
        return (), ""
    candidates = []
    for name, stamp in rows[:limit]:
        path = inbox / projection_key(name)
        observed = _observe(inbox, path, stamp)
        if observed is not None and _history_dependency_waiting(observed[1]):
            candidates.append((path, observed[1]))
    return tuple(candidates), rows[limit - 1][0] if len(rows) > limit else ""


def _include_ready_prefix(
    rows: list[tuple],
    selected: dict,
    *,
    capacity: int,
    predicate: Callable[[tuple], bool] | None = None,
) -> tuple[float, int, float, str] | None:
    """只越过本页实际选中的前缀，给队列与 owner 首项都预留扫描位。"""
    previous = None
    for row in rows:
        name, _, due, rank, queued = row[:5]
        if name not in selected:
            if predicate is not None and not predicate(row):
                previous = due, rank, queued, name
                continue
            if len(selected) >= capacity:
                return previous
            selected[name] = row
        previous = due, rank, queued, name
    return None
